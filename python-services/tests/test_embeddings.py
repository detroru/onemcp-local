"""Тесты этапа 3: префиксы query/document, размер вектора из сервиса, защита от смены модели.

Сервис эмбеддингов проверяется с двойником модели (SentenceTransformer не нужен), индексаторы —
с двойниками Qdrant и HTTP-транспортом. Тесты с живым Qdrant читают TEST_QDRANT_URL
(например http://127.0.0.1:6333) и пропускаются без неё.

Запуск из корня репозитория: pytest python-services/tests
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)
sys.path.insert(0, os.path.join(PYTHON_SERVICES, "embedding_service"))

import embedding_profiles as profiles  # noqa: E402  (плоский импорт, как в контейнере embedding_service)

try:
    import httpx
    from common.embedding import (
        CollectionGuard, EmbeddingInfo, EmbeddingModelMismatch, EmbeddingServiceUnavailable, fetch_embedding_info,
    )
    from indexers.hybrid_indexer import HybridIndexer
    from platform_docs.platform_indexer import PlatformDocumentationIndexer
    from bsp_docs.bsp_indexer import BspDocumentationIndexer
    from v8std_docs.v8std_indexer import V8StdDocumentationIndexer
    from indexing_api import main as api_main
    from indexing_api.jobs import IndexingService
    from indexing_api.state import state
    from common.auth import AuthConfig
    from mcp_server import tools as mcp_tools
    from test_indexing_api import FakeDB, FakeParser
except ImportError:  # нет зависимостей indexing_api / mcp_server
    HybridIndexer = None

E5 = EmbeddingInfo(model="intfloat/multilingual-e5-base", dimension=768, max_seq_length=512, prefix_profile="e5@1")
USER2 = EmbeddingInfo(model="deepvk/USER2-base", dimension=384, max_seq_length=8192, prefix_profile="user2@1")


def load_embedding_service():
    spec = importlib.util.spec_from_file_location(
        "embedding_service_main", os.path.join(PYTHON_SERVICES, "embedding_service", "main.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Профили моделей
# ---------------------------------------------------------------------------

class ProfilesTest(unittest.TestCase):
    def test_e5_prefixes_are_part_of_text(self):
        p = profiles.resolve_profile("intfloat/multilingual-e5-base")
        self.assertEqual(p.text_for("текст", "query"), "query: текст")
        self.assertEqual(p.text_for("текст", "document"), "passage: текст")
        self.assertIsNone(p.prompt_for("query"))
        self.assertEqual(p.profile_id, "e5@1")

    def test_user2_uses_prompt_names_for_all_three_models(self):
        for name in ("deepvk/USER2-base", "deepvk/USER2-small", "PruhaNLP/USER2-1C-code"):
            p = profiles.resolve_profile(name)
            self.assertEqual(p.prompt_for("query"), "search_query", name)
            self.assertEqual(p.prompt_for("document"), "search_document", name)
            self.assertEqual(p.text_for("т", "query"), "т", "текст не меняется: префикс ставит prompt_name")

    def test_unknown_model_has_no_prefixes_and_logs_warning(self):
        with self.assertLogs("embedding_profiles", level="WARNING") as logs:
            p = profiles.resolve_profile("someone/new-model")
        self.assertIn("someone/new-model", logs.output[0])
        self.assertEqual(p.text_for("т", "query"), "т")
        self.assertIsNone(p.prompt_for("document"))

    def test_default_dimension_is_384_for_user2_and_native_for_others(self):
        base, small, e5 = (profiles.resolve_profile(n) for n in
                           ("deepvk/USER2-base", "deepvk/USER2-small", "intfloat/multilingual-e5-base"))
        self.assertEqual(profiles.resolve_dimension(base, 768, None, "b"), 384)
        self.assertEqual(profiles.resolve_dimension(small, 384, None, "s"), 384)
        self.assertEqual(profiles.resolve_dimension(e5, 768, None, "e"), 768)
        self.assertEqual(profiles.resolve_dimension(base, 768, 768, "b"), 768)
        self.assertEqual(profiles.resolve_dimension(base, 768, 256, "b"), 256)

    def test_unsupported_dimension_is_an_error(self):
        base = profiles.resolve_profile("deepvk/USER2-base")
        e5 = profiles.resolve_profile("intfloat/multilingual-e5-base")
        with self.assertRaisesRegex(ValueError, "не поддерживает урезание"):
            profiles.resolve_dimension(e5, 768, 384, "e5")
        with self.assertRaisesRegex(ValueError, "обучена на размерах"):
            profiles.resolve_dimension(base, 768, 300, "b")
        with self.assertRaisesRegex(ValueError, "больше размера"):
            profiles.resolve_dimension(base, 768, 1024, "b")
        with self.assertRaisesRegex(ValueError, "не поддерживает урезание"):
            profiles.resolve_dimension(profiles.UNKNOWN, 768, 384, "x")


# ---------------------------------------------------------------------------
# Сервис эмбеддингов с двойником модели
# ---------------------------------------------------------------------------

class FakeModel:
    def __init__(self, native_dim=768, prompts=None, max_seq_length=8192):
        self.native_dim = native_dim
        self.prompts = prompts or {}
        self.max_seq_length = max_seq_length
        self.truncate_dim = None
        self.calls = []

    def get_embedding_dimension(self):
        return min(self.native_dim, self.truncate_dim or self.native_dim)

    def encode(self, texts, prompt_name=None, **kwargs):
        import numpy as np
        self.calls.append({"texts": list(texts), "prompt_name": prompt_name, **kwargs})
        return np.ones((len(texts), self.get_embedding_dimension()), dtype="float32")


class EmbeddingServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = load_embedding_service()

    def use(self, model_name, model, dim=None):
        self.svc.MODEL_NAME = model_name
        profile, native, target = self.svc.configure_model(model, model_name, dim)
        if target != native:
            model.truncate_dim = target
        self.svc.model, self.svc.profile, self.svc.dimension = model, profile, target

    async def post(self, payload):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.svc.app), base_url="http://t") as c:
            return await c.post("/v1/embeddings", json=payload)

    async def test_e5_query_and_document_prefixes(self):
        model = FakeModel(native_dim=768, max_seq_length=512)
        self.use("intfloat/multilingual-e5-base", model)
        await self.post({"input": ["найти документ"], "input_type": "query"})
        await self.post({"input": ["Документ реализация"], "input_type": "document"})
        await self.post({"input": ["по умолчанию"]})  # обратная совместимость: document
        self.assertEqual(model.calls[0]["texts"], ["query: найти документ"])
        self.assertEqual(model.calls[1]["texts"], ["passage: Документ реализация"])
        self.assertEqual(model.calls[2]["texts"], ["passage: по умолчанию"])
        self.assertTrue(all(c["prompt_name"] is None for c in model.calls))

    async def test_query_is_not_prefixed_with_passage(self):
        """Исправляемая ошибка: раньше запрос получал префикс passage."""
        model = FakeModel(native_dim=768, max_seq_length=512)
        self.use("intfloat/multilingual-e5-base", model)
        await self.post({"input": "запрос", "input_type": "query"})
        self.assertNotIn("passage", model.calls[0]["texts"][0])

    async def test_user2_uses_prompt_name_and_keeps_text(self):
        prompts = {"search_query": "search_query: ", "search_document": "search_document: "}
        model = FakeModel(native_dim=768, prompts=prompts)
        self.use("deepvk/USER2-base", model)
        await self.post({"input": ["запрос"], "input_type": "query"})
        await self.post({"input": ["документ"], "input_type": "document"})
        self.assertEqual((model.calls[0]["texts"], model.calls[0]["prompt_name"]), (["запрос"], "search_query"))
        self.assertEqual((model.calls[1]["texts"], model.calls[1]["prompt_name"]), (["документ"], "search_document"))
        self.assertTrue(model.calls[0]["normalize_embeddings"])

    async def test_user2_default_dim_384_and_health_reports_it(self):
        prompts = {"search_query": "q", "search_document": "d"}
        model = FakeModel(native_dim=768, prompts=prompts)
        self.use("deepvk/USER2-base", model)
        r = await self.post({"input": ["т"], "input_type": "query"})
        self.assertEqual(len(r.json()["data"][0]["embedding"]), 384)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.svc.app), base_url="http://t") as c:
            health = (await c.get("/health")).json()
        self.assertEqual((health["dimension"], health["max_seq_length"], health["prefix_profile"]),
                         (384, 8192, "user2@1"))
        info = EmbeddingInfo.from_health(health)
        self.assertEqual((info.model, info.dimension, info.max_text_chars), ("deepvk/USER2-base", 384, 8192 * 3))

    async def test_explicit_embedding_dim_truncates_and_is_validated(self):
        prompts = {"search_query": "q", "search_document": "d"}
        model = FakeModel(native_dim=768, prompts=prompts)
        self.use("deepvk/USER2-base", model, dim=768)
        self.assertEqual(model.truncate_dim, None)
        with self.assertRaisesRegex(ValueError, "не поддерживает урезание"):
            self.svc.configure_model(FakeModel(native_dim=768), "intfloat/multilingual-e5-base", 384)

    def test_missing_prompt_in_model_config_fails_startup(self):
        with self.assertRaisesRegex(ValueError, "нет prompt"):
            self.svc.configure_model(FakeModel(prompts={"classification": "c"}), "deepvk/USER2-base", None)

    def test_default_model_is_e5_small(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EMBEDDING_MODEL", None)
            os.environ.pop("MODEL_NAME", None)
            self.assertEqual(load_embedding_service().MODEL_NAME, "intfloat/multilingual-e5-small")


# ---------------------------------------------------------------------------
# EmbeddingInfo, fetch_embedding_info, CollectionGuard
# ---------------------------------------------------------------------------

class FakeQdrant:
    """Минимальный двойник QdrantClient: коллекции с метаданными."""

    def __init__(self, collections=None):
        self.collections = dict(collections or {})  # имя -> metadata | None
        self.broken = set()  # имена, на которых get_collection падает как при обрыве связи
        self.created = []
        self.deleted = []
        self.queries = []
        self.points = {}

    def upsert(self, collection_name, points):
        self.points.setdefault(collection_name, []).extend(points)

    def get_collections(self):
        return SimpleNamespace(collections=[SimpleNamespace(name=n) for n in self.collections])

    def collection_exists(self, name):
        return name in self.collections

    def count(self, name, exact=True):
        return SimpleNamespace(count=len(self.points.get(name, [])))

    def get_collection(self, name):
        if name not in self.collections:
            # как настоящий клиент: 404 на отсутствующую коллекцию
            raise UnexpectedResponse(404, "Not Found", b"", httpx.Headers())
        if name in self.broken:
            raise ResponseHandlingException(ConnectionError("Qdrant недоступен"))
        meta = self.collections[name]
        params = SimpleNamespace(vectors={"dense": object()}, sparse_vectors={"bm25": object()})
        return SimpleNamespace(config=SimpleNamespace(metadata=meta, params=params))

    def create_collection(self, collection_name, metadata=None, **kwargs):
        self.collections[collection_name] = metadata
        self.created.append((collection_name, kwargs))

    def delete_collection(self, name):
        self.collections.pop(name, None)
        self.deleted.append(name)

    def query_points(self, **kwargs):
        self.queries.append(kwargs)
        return SimpleNamespace(points=[])

    def create_payload_index(self, *a, **kw):
        pass


@unittest.skipIf(HybridIndexer is None, "зависимости indexing_api/mcp_server не установлены")
class GuardTest(unittest.IsolatedAsyncioTestCase):
    def test_metadata_roundtrip_and_mismatch_reasons(self):
        self.assertIsNone(USER2.mismatch(USER2.to_metadata()))
        self.assertIn("не записана", USER2.mismatch(None))
        self.assertIn("не записана", USER2.mismatch({}))
        other_model = E5.to_metadata()
        self.assertIn("intfloat/multilingual-e5-base", USER2.mismatch(other_model))
        other_dim = {**USER2.to_metadata(), "embedding_dim": 768}
        self.assertIn("768", USER2.mismatch(other_dim))
        other_profile = {**USER2.to_metadata(), "prefix_profile": "user2@2"}
        self.assertIn("user2@2", USER2.mismatch(other_profile))

    def test_guard_check_scan_and_cache(self):
        q = FakeQdrant({"ok": USER2.to_metadata(), "old": E5.to_metadata(), "legacy": None})
        guard = CollectionGuard(q, USER2)
        guard.check("ok")
        guard.check("missing")  # коллекции нет — проверять нечего
        with self.assertRaises(EmbeddingModelMismatch) as ctx:
            guard.check("old")
        self.assertIn("«old»", ctx.exception.message)
        self.assertIn("reindex-all", ctx.exception.message)
        self.assertEqual({i["collection"] for i in guard.scan()}, {"old", "legacy"})
        # после пересоздания коллекции кэш сбрасывается
        q.collections["old"] = USER2.to_metadata()
        with self.assertRaises(EmbeddingModelMismatch):
            guard.check("old")  # старый вердикт из кэша
        guard.invalidate("old")
        guard.check("old")

    def test_guard_does_not_treat_connection_error_as_missing_collection(self):
        # Раньше любая ошибка Qdrant считалась «коллекции нет», и проверка модели молча пропускалась
        q = FakeQdrant({"old": E5.to_metadata()})
        q.broken.add("old")
        guard = CollectionGuard(q, USER2)
        with self.assertRaises(ResponseHandlingException):
            guard.reason("old")
        q.broken.clear()
        self.assertIn("multilingual-e5-base", guard.reason("old"))  # сбой не закэширован

    def test_drop_if_mismatched(self):
        q = FakeQdrant({"ref": E5.to_metadata(), "fine": USER2.to_metadata()})
        guard = CollectionGuard(q, USER2)
        self.assertFalse(guard.drop_if_mismatched("fine"))
        self.assertTrue(guard.drop_if_mismatched("ref"))
        self.assertEqual(q.deleted, ["ref"])
        self.assertFalse(guard.drop_if_mismatched("ref"))

    async def test_fetch_info_waits_for_model(self):
        answers = iter([
            httpx.Response(503),
            httpx.Response(200, json={"status": "model_not_loaded", "dimension": None}),
            httpx.Response(200, json={"status": "ok", "model": "m", "dimension": 384, "max_seq_length": 8192,
                                      "prefix_profile": "user2@1"}),
        ])
        real = httpx.AsyncClient

        def client(**kw):
            return real(transport=httpx.MockTransport(lambda request: next(answers)), **kw)

        with mock.patch("common.embedding.httpx.AsyncClient", client):
            info = await fetch_embedding_info("http://emb:8000", timeout=5, interval=0.01)
        self.assertEqual((info.model, info.dimension, info.max_seq_length), ("m", 384, 8192))

    async def test_fetch_info_times_out(self):
        real = httpx.AsyncClient

        def client(**kw):
            return real(transport=httpx.MockTransport(lambda request: httpx.Response(503)), **kw)

        with mock.patch("common.embedding.httpx.AsyncClient", client):
            with self.assertRaises(EmbeddingServiceUnavailable):
                await fetch_embedding_info("http://emb:8000", timeout=0.05, interval=0.01)


# ---------------------------------------------------------------------------
# Индексаторы: input_type, размер вектора, отказ поиска
# ---------------------------------------------------------------------------

class EmbeddingTransport:
    """HTTP-двойник embedding_service: запоминает запросы и отвечает векторами нужного размера."""

    def __init__(self, dim):
        self.dim = dim
        self.requests = []

    def handler(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return httpx.Response(200, json={"data": [{"embedding": [0.1] * self.dim, "index": i}
                                                  for i in range(len(texts))]})

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def make_hybrid(info, qdrant):
    with mock.patch.object(HybridIndexer, "_init_bm25", lambda self: None):
        indexer = HybridIndexer("http://qdrant:6333", "http://emb:8000", embedding_info=info)
    indexer.qdrant_client = qdrant
    indexer.guard = CollectionGuard(qdrant, info)
    return indexer


@unittest.skipIf(HybridIndexer is None, "зависимости indexing_api/mcp_server не установлены")
class IndexersTest(unittest.IsolatedAsyncioTestCase):
    async def test_hybrid_indexer_sends_input_type_and_raw_text(self):
        transport = EmbeddingTransport(384)
        indexer = make_hybrid(USER2, FakeQdrant())
        indexer._http_client = transport.client()
        await indexer.generate_embeddings(["Справочник Номенклатура"], input_type="document")
        await indexer.generate_embeddings(["номенклатура"], input_type="query")
        self.assertEqual(transport.requests, [
            {"input": ["Справочник Номенклатура"], "input_type": "document"},
            {"input": ["номенклатура"], "input_type": "query"},
        ])

    async def test_vector_size_comes_from_info_not_a_constant(self):
        for info in (E5, USER2):
            q = FakeQdrant()
            indexer = make_hybrid(info, q)
            indexer._hybrid_enabled = False
            await indexer.create_team_collection("00000000-0000-0000-0000-000000000001")
            name, kwargs = q.created[0]
            self.assertEqual(kwargs["vectors_config"].size, info.dimension)
            self.assertEqual(q.collections[name], info.to_metadata())
        # вектор не того размера, который объявил сервис, отвергается
        transport = EmbeddingTransport(768)
        indexer = make_hybrid(USER2, FakeQdrant())
        indexer._http_client = transport.client()
        with self.assertRaises(Exception):
            await indexer.generate_embeddings(["x"], input_type="document")

    async def test_search_on_mismatched_collection_is_refused_without_embedding(self):
        name = "team_00000000000000000000000000000001"[:21]
        q = FakeQdrant()
        indexer = make_hybrid(USER2, q)
        name = indexer.get_collection_name("00000000-0000-0000-0000-000000000001")
        q.collections[name] = E5.to_metadata()
        transport = EmbeddingTransport(384)
        indexer._http_client = transport.client()
        with self.assertRaises(EmbeddingModelMismatch) as ctx:
            await indexer.search("00000000-0000-0000-0000-000000000001", "номенклатура")
        self.assertIn("multilingual-e5-base", ctx.exception.message)
        self.assertEqual(transport.requests, [], "запрос в сервис эмбеддингов не уходил")
        self.assertEqual(q.queries, [])

    async def test_indexing_into_mismatched_collection_is_refused(self):
        q = FakeQdrant()
        indexer = make_hybrid(USER2, q)
        name = indexer.get_collection_name("ws")
        q.collections[name] = E5.to_metadata()
        with self.assertRaises(EmbeddingModelMismatch):
            await indexer.create_team_collection("ws")
        self.assertEqual(q.created, [])

    async def test_search_mode_dense_skips_bm25_prefetch(self):
        q = FakeQdrant()
        indexer = make_hybrid(USER2, q)
        team = "00000000-0000-0000-0000-000000000001"
        q.collections[indexer.get_collection_name(team)] = USER2.to_metadata()
        indexer._http_client = EmbeddingTransport(384).client()
        indexer._hybrid_enabled = True
        indexer._bm25_model = SimpleNamespace(query_embed=lambda texts: [SimpleNamespace(
            indices=SimpleNamespace(tolist=lambda: [1]), values=SimpleNamespace(tolist=lambda: [1.0]))])
        await indexer.search(team, "запрос", search_mode="dense")
        await indexer.search(team, "запрос")  # по умолчанию — гибрид
        dense, hybrid = q.queries
        self.assertNotIn("prefetch", dense)
        self.assertEqual(dense["using"], "dense")
        self.assertEqual(len(hybrid["prefetch"]), 2)
        with self.assertRaises(ValueError):
            await indexer.search(team, "запрос", search_mode="bm25")

    async def test_reference_indexers_send_query_type_and_refuse_mismatch(self):
        cases = [
            (PlatformDocumentationIndexer, "platform_docs", lambda i: i.search_documentation("запрос")),
            (BspDocumentationIndexer, "bsp_docs", lambda i: i.search_bsp_methods("запрос")),
            (V8StdDocumentationIndexer, "v8std_docs", lambda i: i.search("запрос")),
        ]
        for cls, collection, call in cases:
            with self.subTest(cls.__name__):
                q = FakeQdrant({collection: USER2.to_metadata()})
                with mock.patch("qdrant_client.QdrantClient", lambda **kw: q):
                    indexer = cls("http://qdrant:6333", "http://emb:8000", embedding_info=USER2)
                indexer.qdrant_client = q
                indexer.guard = CollectionGuard(q, USER2)
                transport = EmbeddingTransport(384)
                indexer.http_client = transport.client()
                await call(indexer)
                self.assertEqual(transport.requests[0]["input_type"], "query")
                self.assertEqual(indexer.embedding_dimension, 384)
                # несовпадающая коллекция: ошибка до обращения к сервису эмбеддингов
                q.collections[collection] = E5.to_metadata()
                indexer.guard.invalidate()
                transport.requests.clear()
                with self.assertRaises(EmbeddingModelMismatch):
                    await call(indexer)
                self.assertEqual(transport.requests, [])

    async def test_reference_collection_is_recreated_when_model_changed(self):
        q = FakeQdrant({"bsp_docs": E5.to_metadata()})
        with mock.patch("qdrant_client.QdrantClient", lambda **kw: q):
            indexer = BspDocumentationIndexer("http://qdrant:6333", "http://emb:8000", embedding_info=USER2)
        indexer.qdrant_client = q
        indexer.guard = CollectionGuard(q, USER2)
        await indexer.ensure_bsp_collection()
        self.assertEqual(q.deleted, ["bsp_docs"])
        self.assertEqual(q.collections["bsp_docs"], USER2.to_metadata())
        self.assertEqual(q.created[0][1]["vectors_config"].size, 384)


# ---------------------------------------------------------------------------
# indexing_api: внутреннее приложение (409), /api/status, /api/reindex-all, паттерны кода
# ---------------------------------------------------------------------------

@unittest.skipIf(HybridIndexer is None, "зависимости indexing_api/mcp_server не установлены")
class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uploads = Path(self.tmp.name)
        self.qdrant = FakeQdrant()
        self.indexer = make_hybrid(USER2, self.qdrant)
        self.team_collection = self.indexer.get_collection_name("ws")
        self.indexed = []

        async def fake_index(team_id, config_id, config_name, metadata_objects, db_pool, relations=None,
                             progress_callback=None):
            self.indexed.append(config_name)
            return SimpleNamespace(indexed_count=len(metadata_objects), collection_name=self.team_collection,
                                   embedding_tokens=0)

        self.indexer.index_configuration_detailed = fake_index

        async def fake_delete(team_id, config_id):
            return 0

        self.indexer.delete_configuration = fake_delete
        self.db = FakeDB()
        self.db.unindexed = []

        async def mark_unindexed(config_id):
            self.db.unindexed.append(config_id)

        self.db.mark_configuration_unindexed = mark_unindexed
        self.service = IndexingService(self.db, self.indexer, FakeParser(3), "ws", self.uploads, True, 30, 100)
        state.db, state.service, state.hybrid_indexer = self.db, self.service, self.indexer
        state.workspace_id, state.ready = "ws", True
        self.old_indexer = api_main.hybrid_indexer
        api_main.hybrid_indexer = self.indexer
        self.public = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.build_public_app(AuthConfig(mode="none"))),
            base_url="http://t")
        self.internal = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.build_internal_app()), base_url="http://t")

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.public.aclose()
        await self.internal.aclose()
        api_main.hybrid_indexer = self.old_indexer
        state.ready = False
        self.tmp.cleanup()

    def add_config(self, name, with_file):
        cid = str(uuid.uuid4())
        self.db.configs[cid] = dict(id=cid, team_id="ws", uploaded_by="local", name=name, display_name=name,
                                    version=None, vendor=None, is_extension=False, file_size_bytes=None,
                                    objects_count=3, indexed_at="x", created_at=None)
        if with_file:
            (self.uploads / cid).mkdir()
            (self.uploads / cid / "dump.txt").write_text("x")
        return cid

    async def test_status_without_mismatch(self):
        self.qdrant.collections[self.team_collection] = USER2.to_metadata()
        body = (await self.public.get("/api/status")).json()
        self.assertFalse(body["reindex_required"])
        self.assertEqual(body["collections"], [])
        self.assertEqual(body["embedding"]["model"], "deepvk/USER2-base")
        self.assertEqual(body["embedding"]["dimension"], 384)

    async def test_status_reports_mismatched_collections(self):
        self.qdrant.collections.update({
            self.team_collection: E5.to_metadata(), "bsp_docs": None, "platform_docs": USER2.to_metadata()})
        body = (await self.public.get("/api/status")).json()
        self.assertTrue(body["reindex_required"])
        by_name = {c["collection"]: c for c in body["collections"]}
        self.assertEqual(set(by_name), {self.team_collection, "bsp_docs"})
        self.assertEqual(by_name[self.team_collection]["kind"], "configurations")
        self.assertEqual(by_name["bsp_docs"]["kind"], "БСП")
        self.assertIn("multilingual-e5-base", by_name[self.team_collection]["reason"])

    async def test_status_is_under_token(self):
        from common.auth import parse_access_tokens
        app = api_main.build_public_app(AuthConfig(mode="token", token_hashes=parse_access_tokens("a:" + "a" * 64)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            for method, path in (("GET", "/api/status"), ("POST", "/api/reindex-all")):
                self.assertEqual((await c.request(method, path)).status_code, 401)
            ok = await c.get("/api/status", headers={"Authorization": "Bearer " + "a" * 64})
            self.assertEqual(ok.status_code, 200)

    async def test_internal_search_returns_409_with_readable_message(self):
        self.qdrant.collections[self.team_collection] = E5.to_metadata()
        self.indexer._http_client = EmbeddingTransport(384).client()
        r = await self.internal.post("/search", json={"team_id": "ws", "query": "номенклатура"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("отключён", r.json()["detail"])
        self.assertIn("reindex-all", r.json()["detail"])

    async def test_internal_reference_searches_return_409(self):
        info = USER2
        for cls, collection, path, body in (
            (PlatformDocumentationIndexer, "platform_docs", "/platform-docs/search", {"query": "q"}),
            (BspDocumentationIndexer, "bsp_docs", "/bsp-docs/search", {"query": "q"}),
            (V8StdDocumentationIndexer, "v8std_docs", "/v8std/search", {"query": "q"}),
        ):
            with self.subTest(path):
                q = FakeQdrant({collection: E5.to_metadata()})
                with mock.patch("qdrant_client.QdrantClient", lambda **kw: q):
                    indexer = cls("http://qdrant:6333", "http://emb:8000", embedding_info=info)
                indexer.qdrant_client, indexer.guard = q, CollectionGuard(q, info)
                attr = {"platform_docs": "platform_indexer", "bsp_docs": "bsp_indexer", "v8std_docs": "v8std_indexer"}[collection]
                old, old_state = getattr(api_main, attr), getattr(state, attr)
                setattr(api_main, attr, indexer)
                setattr(state, attr, indexer)
                try:
                    r = await self.internal.post(path, json=body)
                finally:
                    setattr(api_main, attr, old)
                    setattr(state, attr, old_state)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn(collection, r.json()["detail"])

    async def test_code_patterns_search_uses_query_type_and_refuses_mismatch(self):
        transport = EmbeddingTransport(384)
        self.indexer._http_client = transport.client()
        self.qdrant.collections["code_patterns"] = USER2.to_metadata()
        r = await self.internal.post("/code-patterns/search", json={"query": "запрос"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(transport.requests[0]["input_type"], "query")
        self.qdrant.collections["code_patterns"] = E5.to_metadata()
        self.indexer.guard.invalidate()
        transport.requests.clear()
        r = await self.internal.post("/code-patterns/search", json={"query": "запрос"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(transport.requests, [])

    async def test_upload_into_mismatched_collection_is_409(self):
        self.qdrant.collections[self.team_collection] = E5.to_metadata()
        r = await self.public.post("/api/configurations", files={"file": ("c.txt", b"x")}, data={"name": "c"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("reindex-all", r.json()["detail"])
        self.assertEqual(self.db.configs, {})

    async def test_reindex_all_not_needed_without_mismatch(self):
        self.qdrant.collections[self.team_collection] = USER2.to_metadata()
        r = await self.public.post("/api/reindex-all")
        self.assertEqual(r.status_code, 409)
        self.assertIn("не нужна", r.json()["detail"])

    async def test_reindex_all_reindexes_configs_with_files_and_lists_the_rest(self):
        with_file = self.add_config("С файлом", True)
        without_file = self.add_config("Без файла", False)
        self.qdrant.collections.update({self.team_collection: E5.to_metadata(), "v8std_docs": E5.to_metadata()})
        r = await self.public.post("/api/reindex-all")
        self.assertEqual(r.status_code, 202, r.text)
        body = r.json()
        self.assertEqual([i["configuration_id"] for i in body["reindexing"]], [with_file])
        self.assertEqual([c["configuration_id"] for c in body["upload_again"]["configurations"]], [without_file])
        self.assertEqual([c["collection"] for c in body["upload_again"]["references"]], ["v8std_docs"])
        self.assertIn(self.team_collection, self.qdrant.deleted, "старая коллекция конфигураций удалена")
        self.assertNotIn("v8std_docs", self.qdrant.deleted, "справочник пересоздаётся при загрузке, а не здесь")
        self.assertEqual(self.db.unindexed, [without_file])
        await self.service.wait_idle()
        self.assertEqual(self.indexed, ["С файлом"])
        job = self.db.jobs[body["reindexing"][0]["job_id"]]
        self.assertEqual(job["status"], "completed")
        self.assertIsNone(self.service.busy_message(), "слот освобождён")

    async def test_reindex_all_runs_configs_one_by_one(self):
        ids = [self.add_config(f"К{i}", True) for i in range(3)]
        self.qdrant.collections[self.team_collection] = E5.to_metadata()
        r = await self.public.post("/api/reindex-all")
        self.assertEqual(len(r.json()["reindexing"]), 3)
        await self.service.wait_idle()
        self.assertEqual(sorted(self.indexed), ["К0", "К1", "К2"])
        self.assertTrue(all(j["status"] == "completed" for j in self.db.jobs.values()))
        self.assertEqual(len(ids), len(self.db.jobs))

    async def test_reindex_all_busy_gets_409(self):
        self.qdrant.collections[self.team_collection] = E5.to_metadata()
        await self.service.reserve("другая")
        try:
            r = await self.public.post("/api/reindex-all")
        finally:
            self.service.release()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.qdrant.deleted, [], "ничего не удалено, пока идёт другая индексация")

    async def test_cancel_marks_remaining_jobs_cancelled(self):
        gate = asyncio.Event()
        original = self.indexer.index_configuration_detailed

        async def slow(*args, **kwargs):
            await gate.wait()
            return await original(*args, **kwargs)

        self.indexer.index_configuration_detailed = slow
        self.service.batch_size = 1  # отмена проверяется между батчами: у первой конфигурации их 3
        for i in range(3):
            self.add_config(f"К{i}", True)
        self.qdrant.collections[self.team_collection] = E5.to_metadata()
        body = (await self.public.post("/api/reindex-all")).json()
        first = body["reindexing"][0]["job_id"]
        for _ in range(200):
            if self.service.active and self.service.active.job_id == first and self.db.jobs[first]["status"] == "processing":
                break
            await asyncio.sleep(0.01)
        self.assertTrue(self.service.request_cancel(first))
        gate.set()
        await self.service.wait_idle()
        self.assertEqual(sorted(j["status"] for j in self.db.jobs.values()), ["cancelled"] * 3)


# ---------------------------------------------------------------------------
# mcp_server передаёт пользователю причину отказа
# ---------------------------------------------------------------------------

@unittest.skipIf(HybridIndexer is None, "зависимости indexing_api/mcp_server не установлены")
class McpServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_409_detail_reaches_tool_caller(self):
        message = "Поиск по коллекции «x» отключён: она проиндексирована другой моделью"

        def handler(request):
            return httpx.Response(409, json={"detail": message, "error": "embedding_model_mismatch"})

        tools = mcp_tools.MCPTools.__new__(mcp_tools.MCPTools)
        tools.indexing_api_url = "http://indexing_api:8011"
        tools.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with self.assertRaises(mcp_tools.IndexUnavailableError) as ctx:
            await tools.search_configuration_metadata(team_id="ws", query="номенклатура")
        self.assertEqual(str(ctx.exception), message)
        with self.assertRaises(mcp_tools.IndexUnavailableError):
            await tools.search_bsp_methods(query="проверка")
        with self.assertRaises(mcp_tools.IndexUnavailableError):
            await tools.search_platform_docs(query="сообщить")

    def test_other_errors_keep_old_behaviour(self):
        response = httpx.Response(500, request=httpx.Request("POST", "http://x"))
        with self.assertRaises(httpx.HTTPStatusError):
            mcp_tools.raise_for_status(response)


# ---------------------------------------------------------------------------
# Живой Qdrant (TEST_QDRANT_URL)
# ---------------------------------------------------------------------------

TEST_QDRANT_URL = os.getenv("TEST_QDRANT_URL")


@unittest.skipUnless(TEST_QDRANT_URL and HybridIndexer is not None, "нужен TEST_QDRANT_URL (Qdrant 1.16+)")
class LiveQdrantTest(unittest.IsolatedAsyncioTestCase):
    async def test_collection_metadata_survives_roundtrip_and_detects_model_change(self):
        from qdrant_client import QdrantClient
        suffix = uuid.uuid4().hex[:8]
        team = f"00000000-0000-0000-0000-{suffix:0>12}"
        with mock.patch.object(HybridIndexer, "_init_bm25", lambda self: None):
            indexer = HybridIndexer(TEST_QDRANT_URL, "http://emb:8000", embedding_info=USER2)
        name = indexer.get_collection_name(team)
        try:
            await indexer.create_team_collection(team)
            info = indexer.qdrant_client.get_collection(name)
            self.assertEqual(info.config.metadata, USER2.to_metadata())
            self.assertEqual(info.config.params.vectors.size, 384)
            self.assertIsNone(indexer.guard.reason(name))
            # тот же Qdrant, другая модель
            with mock.patch.object(HybridIndexer, "_init_bm25", lambda self: None):
                other = HybridIndexer(TEST_QDRANT_URL, "http://emb:8000", embedding_info=E5)
            self.assertIn("deepvk/USER2-base", other.guard.reason(name))
            with self.assertRaises(EmbeddingModelMismatch):
                await other.create_team_collection(team)
            self.assertIn(name, {i["collection"] for i in other.guard.scan()})
        finally:
            QdrantClient(url=TEST_QDRANT_URL).delete_collection(name)


if __name__ == "__main__":
    unittest.main()
