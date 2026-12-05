"""Тесты этапа 4: справочники — загрузка через API, безопасная распаковка ZIP, формат паттернов,
сообщения «не загружено» в MCP.

Оркестрация проверяется на настоящих IndexingService и FastAPI-приложениях; БД, Qdrant и индексаторы —
двойники (граница с внешними системами). Тесты, которым нужен PostgreSQL, читают TEST_DATABASE_URL.

Запуск из корня репозитория: pytest python-services/tests
"""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)

try:
    import asyncpg
    import httpx
    from common.auth import AuthConfig
    from common.embedding import CollectionGuard
    from common.references import not_loaded_message
    from indexing_api import archive, main as api_main
    from indexing_api.code_patterns import CodePatternsFormatError, parse_code_patterns
    from indexing_api.jobs import IndexingService
    from indexing_api.migrations import apply_migrations
    from indexing_api.state import state
    from database_client import DatabaseClient
    from mcp_server import tools as mcp_tools
    from mcp_server.protocol.tools import ToolsProtocol, _build_tools
    from mcp_server.v8std_lookup import V8StdLookup
    from test_embeddings import E5, USER2, EmbeddingTransport, FakeQdrant, make_hybrid
    from test_indexing_api import FakeDB, FakeIndexer, FakeParser, wait_for
except ImportError:  # нет зависимостей indexing_api / mcp_server
    api_main = None

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
MIGRATIONS_DIR = Path(PYTHON_SERVICES) / "migrations"

BSL = (
    "// Возвращает текущую дату.\n//\n// Возвращаемое значение:\n//  Дата - дата\n//\n"
    "Функция ТекущаяДата() Экспорт\n\tВозврат Дата(2020, 1, 1);\nКонецФункции\n"
)
NO_MODULES = ("В архиве нет общих модулей (CommonModules/*/Ext/Module.bsl). "
              "Нужна XML-выгрузка конфигурации, а не отчёт по конфигурации")


def make_zip(path, members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


# ---------------------------------------------------------------------------
# Безопасная распаковка ZIP
# ---------------------------------------------------------------------------

@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class ExtractCommonModulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dest = self.root / "dest"
        self.dest.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def extract(self, members):
        z = make_zip(self.root / "a.zip", members)
        return archive.extract_common_modules(str(z), str(self.dest))

    def written(self):
        return sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*") if p.is_file())

    def test_only_common_modules_are_extracted_from_full_export(self):
        count, cfg = self.extract({
            "Configuration.xml": '<Properties><Name>БухгалтерияПредприятия</Name><Version>3.0.1</Version></Properties>',
            "CommonModules/Модуль1/Ext/Module.bsl": BSL,
            "CommonModules/Модуль1.xml": "<x/>",
            "Catalogs/Товары/Ext/ObjectModule.bsl": "Процедура А() Экспорт КонецПроцедуры",
            "Documents/Д/Forms/Ф/Ext/Form/Module.bsl": "x",
        })
        self.assertEqual(count, 1)
        self.assertEqual(self.written(), ["CommonModules/Модуль1/Ext/Module.bsl"])
        self.assertEqual(cfg, {"name": "БухгалтерияПредприятия", "version": "3.0.1"})

    def test_archive_with_only_common_modules_folder_and_with_wrapper_folder(self):
        self.assertEqual(self.extract({"CommonModules/А/Ext/Module.bsl": BSL})[0], 1)
        (self.root / "a.zip").unlink()
        self.assertEqual(self.extract({"scr/CommonModules/Б/Ext/Module.bsl": BSL, "scr/Configuration.xml": "<a/>"})[0], 1)
        self.assertIn("CommonModules/Б/Ext/Module.bsl", self.written())

    def test_extension_modules_and_backslashes(self):
        count, _ = self.extract({
            "Extensions/Расш/CommonModules/Лишний/Ext/Module.bsl": BSL,
            "CommonModules\\ВинПуть\\Ext\\Module.bsl": BSL,
        })
        self.assertEqual((count, self.written()), (1, ["CommonModules/ВинПуть/Ext/Module.bsl"]))

    def test_zip_slip_names_never_leave_destination(self):
        evil = self.root / "evil"
        z = make_zip(self.root / "a.zip", {
            "CommonModules/../Ext/Module.bsl": "x",
            "CommonModules/../../evil/Ext/Module.bsl": "x",
            "../CommonModules/Х/Ext/Module.bsl": BSL,
            "/abs/CommonModules/Y/Ext/Module.bsl": "x",
            "CommonModules/Нормальный/Ext/Module.bsl": BSL,
        })
        count, _ = archive.extract_common_modules(str(z), str(self.dest))
        self.assertFalse(evil.exists())
        self.assertFalse((self.root / "CommonModules").exists())
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix == ".bsl":
                self.assertTrue(self.dest in path.parents, f"файл вне каталога назначения: {path}")
        self.assertIn("CommonModules/Нормальный/Ext/Module.bsl", self.written())
        self.assertEqual(count, len(self.written()))

    def test_no_common_modules_gives_readable_error(self):
        for members in ({"Configuration.xml": "<a/>", "Catalogs/А.xml": "<a/>"}, {"отчёт.txt": "Справочник.А"}):
            with self.subTest(members=list(members)):
                with self.assertRaises(archive.NoCommonModules) as ctx:
                    self.extract(members)
                self.assertEqual(str(ctx.exception), NO_MODULES)
                (self.root / "a.zip").unlink()
        self.assertEqual(archive.count_common_modules(str(make_zip(self.root / "b.zip", {"a.txt": "x"}))), 0)

    def test_size_limits_use_actual_bytes_not_headers(self):
        old = (archive.COMMON_MODULE_MAX_BYTES, archive.COMMON_MODULES_MAX_TOTAL_BYTES, archive.COMMON_MODULES_MAX_COUNT)
        try:
            archive.COMMON_MODULE_MAX_BYTES = 100
            with self.assertRaisesRegex(archive.ConfigParserError, "слишком большой"):
                self.extract({"CommonModules/А/Ext/Module.bsl": "я" * 500})
            archive.COMMON_MODULE_MAX_BYTES = 10_000
            archive.COMMON_MODULES_MAX_TOTAL_BYTES = 1500
            (self.root / "a.zip").unlink()
            with self.assertRaisesRegex(archive.ConfigParserError, "слишком велики"):
                self.extract({f"CommonModules/М{i}/Ext/Module.bsl": "a" * 1000 for i in range(3)})
            archive.COMMON_MODULES_MAX_TOTAL_BYTES = 10**9
            archive.COMMON_MODULES_MAX_COUNT = 2
            (self.root / "a.zip").unlink()
            with self.assertRaisesRegex(archive.ConfigParserError, "больше 2 общих модулей"):
                self.extract({f"CommonModules/М{i}/Ext/Module.bsl": "a" for i in range(3)})
        finally:
            (archive.COMMON_MODULE_MAX_BYTES, archive.COMMON_MODULES_MAX_TOTAL_BYTES,
             archive.COMMON_MODULES_MAX_COUNT) = old

    def test_cp866_names_without_utf8_flag_are_decoded(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("CommonModules/XXXX/Ext/Module.bsl", BSL)
        raw = buf.getvalue().replace(b"XXXX", "Тест".encode("cp866"))
        path = self.root / "dos.zip"
        path.write_bytes(raw)
        count, _ = archive.extract_common_modules(str(path), str(self.dest))
        self.assertEqual((count, self.written()), (1, ["CommonModules/Тест/Ext/Module.bsl"]))

    def test_bad_zip(self):
        bad = self.root / "bad.zip"
        bad.write_bytes(b"not a zip")
        with self.assertRaises(archive.ConfigParserError):
            archive.extract_common_modules(str(bad), str(self.dest))


# ---------------------------------------------------------------------------
# Формат паттернов
# ---------------------------------------------------------------------------

def pattern(**over):
    p = {"title": "Заголовок", "when_to_use": "Когда нужно", "skeleton": "Процедура А()\nКонецПроцедуры",
         "example": "Пример", "key_points": ["a"], "common_mistakes": ["b"], "module_type": "ObjectModule",
         "module_path": "Documents/X/ObjectModule.bsl"}
    p.update(over)
    return p


def patterns_file(patterns=None, metadata=None):
    patterns = patterns if patterns is not None else {"check_fill": pattern()}
    meta = {"total_patterns": len(patterns), "generated_at": "2026-01-01T10:00:00", "generator": "test",
            "source": "synthetic", "description": "синтетика"}
    meta.update(metadata or {})
    return json.dumps({"metadata": meta, "patterns": patterns}, ensure_ascii=False).encode("utf-8")


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class CodePatternsFormatTest(unittest.TestCase):
    def bad(self, content, fragment):
        with self.assertRaises(CodePatternsFormatError) as ctx:
            parse_code_patterns(content)
        self.assertIn(fragment, str(ctx.exception))

    def test_valid_file_is_normalized(self):
        meta, patterns = parse_code_patterns(patterns_file({"a": pattern(when_to_use=["раз", "два"], extra="сохраняется")}))
        self.assertEqual(patterns["a"]["when_to_use"], "раз два")
        self.assertEqual(patterns["a"]["related_patterns"], [])
        self.assertEqual(patterns["a"]["extra"], "сохраняется")
        self.assertEqual(meta["generator"], "test")

    def test_title_defaults_to_task_type_and_metadata_is_lenient(self):
        p = pattern()
        del p["title"]
        raw = json.dumps({"metadata": {}, "patterns": {"p1": p}}, ensure_ascii=False).encode()
        meta, patterns = parse_code_patterns(raw)
        self.assertEqual(patterns["p1"]["title"], "p1")
        self.assertEqual(meta["generator"], "user")

    def test_rejects_with_readable_messages(self):
        self.bad(b"{not json", "Некорректный JSON")
        self.bad("а".encode("cp1251") * 3, "UTF-8")
        self.bad(b'{"patterns": {}}', "«metadata» и «patterns»")
        self.bad(b'[]', "«metadata» и «patterns»")
        self.bad(b'{"metadata": {}, "patterns": {}}', "непустым объектом")
        self.bad(patterns_file({"a": pattern()}, {"total_patterns": 5}), "не совпадает")
        self.bad(patterns_file({"плохое имя": pattern()}), "латиницу")
        self.bad(patterns_file({"a": pattern(skeleton="")}), "patterns.a.skeleton")
        self.bad(patterns_file({"a": pattern(key_points="строка")}), "patterns.a.key_points")
        self.bad(patterns_file({"a": pattern(module_path="x" * 300)}), "255")
        self.bad(patterns_file(metadata={"generated_at": "вчера"}), "ISO 8601")
        p = pattern()
        del p["common_mistakes"]
        self.bad(patterns_file({"a": p}), "patterns.a.common_mistakes")


# ---------------------------------------------------------------------------
# Двойники
# ---------------------------------------------------------------------------

class RefDB(FakeDB):
    """FakeDB + таблицы справочников в памяти."""

    def __init__(self):
        super().__init__()
        self.sources = {}
        self.patterns = {}
        self.fail_patterns = False

    async def create_reference_job(self, kind):
        job_id = await self.create_indexing_job(None)
        self.jobs[job_id]["reference_kind"] = kind
        return job_id

    async def last_reference_jobs(self):
        result = {}
        for job in self.jobs.values():
            if job.get("reference_kind"):
                result[job["reference_kind"]] = job
        return result

    async def save_reference_source(self, kind, source_name, source_size_bytes, label, documents_count, details,
                                    uploaded_by):
        self.sources[kind] = dict(kind=kind, source_name=source_name, source_size_bytes=source_size_bytes,
                                  label=label, documents_count=documents_count, details=details,
                                  uploaded_by=uploaded_by, loaded_at="2026-01-01T00:00:00")

    async def list_reference_sources(self):
        return dict(self.sources)

    async def delete_reference_source(self, kind):
        self.sources.pop(kind, None)

    async def replace_code_patterns(self, metadata, patterns, uploaded_by, file_size_bytes):
        if self.fail_patterns:
            raise RuntimeError("БД недоступна")
        self.patterns = dict(patterns)

    async def clear_code_patterns(self):
        self.patterns = {}


class FakeRefIndexer:
    """Индексатор справочника с тем же контрактом, что у настоящих (recreate/progress/on_recreate)."""

    PLATFORM_DOCS_COLLECTION = "platform_docs"
    BSP_DOCS_COLLECTION = "bsp_docs"
    V8STD_COLLECTION = "v8std_docs"

    def __init__(self, qdrant, collection, info=USER2):
        self.qdrant_client = qdrant
        self.embedding_info = info
        self.guard = CollectionGuard(qdrant, info)
        self.collection = collection
        self.gate = None             # asyncio.Event: ждать после каждого батча
        self.fail_before = None      # исключение до замены прежних данных (разбор файла)
        self.fail_after = None       # исключение после замены
        self.docs = 3
        self.calls = []
        self.download_error = None

    async def _index(self, recreate, progress, on_recreate, **call):
        self.calls.append(call)
        if self.fail_before:
            raise self.fail_before
        if recreate:
            self.qdrant_client.delete_collection(self.collection)
            if on_recreate:
                on_recreate()
        self.qdrant_client.create_collection(self.collection, metadata=self.embedding_info.to_metadata())
        for i in range(1, self.docs + 1):
            self.qdrant_client.upsert(self.collection, [object()])
            if progress:
                await progress(i, self.docs)
            if self.gate is not None:
                await self.gate.wait()   # после первого батча: прогресс уже виден
            if self.fail_after and i == 2:
                raise self.fail_after
        return {"indexed": self.docs, "errors": 0, "stats": {"files": 1}, "modules_count": 1,
                "methods_count": self.docs, "pages": 2, "chunks": self.docs}

    async def index_hbk_file(self, hbk_file_path, platform_version, file_id=None, batch_size=100, recreate=False,
                             progress=None, on_recreate=None):
        return await self._index(recreate, progress, on_recreate, path=hbk_file_path, version=platform_version)

    async def index_bsp_json(self, json_file_path, bsp_version, file_id=None, batch_size=100, recreate=False,
                             progress=None, on_recreate=None):
        data = json.loads(Path(json_file_path).read_text(encoding="utf-8"))   # файл виден только во время вызова
        return await self._index(recreate, progress, on_recreate, data=data, version=bsp_version)

    async def index_pages_jsonl(self, jsonl_path, batch_size=32, recreate=True, progress=None, on_recreate=None):
        return await self._index(recreate, progress, on_recreate, path=jsonl_path)

    def _download_jsonl(self, url, dest):
        if self.download_error:
            raise self.download_error
        Path(dest).write_text('{"id": "std1"}\n', encoding="utf-8")


class RefApiBase(unittest.IsolatedAsyncioTestCase):
    """Публичное приложение без авторизации, справочники на двойниках."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uploads = Path(self.tmp.name)
        self.qdrant = FakeQdrant()
        self.db = RefDB()
        self.hybrid = make_hybrid(USER2, self.qdrant)
        self.hybrid._http_client = EmbeddingTransport(384).client()
        self.platform = FakeRefIndexer(self.qdrant, "platform_docs")
        self.bsp = FakeRefIndexer(self.qdrant, "bsp_docs")
        self.v8std = FakeRefIndexer(self.qdrant, "v8std_docs")
        self.service = IndexingService(self.db, FakeIndexer(), FakeParser(), "ws", self.uploads, False, 30, 100)
        self.saved_state = dict(vars(state))
        state.db, state.service, state.hybrid_indexer = self.db, self.service, self.hybrid
        state.platform_indexer, state.bsp_indexer, state.v8std_indexer = self.platform, self.bsp, self.v8std
        state.workspace_id, state.ready = "ws", True
        from indexing_api import settings
        self.old_uploads, settings.UPLOADS_DIR = settings.UPLOADS_DIR, self.uploads
        self.settings = settings
        self.public = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.build_public_app(AuthConfig(mode="none"))), base_url="http://t")

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.public.aclose()
        self.settings.UPLOADS_DIR = self.old_uploads
        state.ready = False
        self.tmp.cleanup()

    def job(self, response):
        return self.db.jobs[response.json()["job_id"]]

    async def finished(self, response):
        job = self.job(response)
        await wait_for(lambda: job["status"] in ("completed", "failed", "cancelled"))
        await wait_for(lambda: not self.service._lock.locked())
        return job

    async def upload_hbk(self, version="8.3.24", name="shcntx_ru.hbk"):
        return await self.public.post("/api/references/platform_docs", files={"file": (name, b"hbk-bytes")},
                                      data={"platform_version": version} if version else {})

    async def upload_bsp(self, members, name="bsp.zip", version=None):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n, d in members.items():
                z.writestr(n, d)
        return await self.public.post("/api/references/bsp_docs", files={"file": (name, buf.getvalue())},
                                      data={"bsp_version": version} if version else {})

    async def references(self):
        body = (await self.public.get("/api/references")).json()
        return {r["kind"]: r for r in body["references"]}


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class ReferencesApiTest(RefApiBase):
    async def test_status_when_nothing_is_loaded(self):
        refs = await self.references()
        self.assertEqual(list(refs), ["platform_docs", "bsp_docs", "v8std_docs", "code_patterns"])
        for ref in refs.values():
            self.assertFalse(ref["loaded"])
            self.assertFalse(ref["reindex_required"])
            self.assertIsNone(ref["documents_count"])
            self.assertIsNone(ref["current_job"])

    async def test_platform_upload_replaces_old_collection_and_records_source(self):
        self.qdrant.collections["platform_docs"] = USER2.to_metadata()
        r = await self.upload_hbk()
        self.assertEqual(r.status_code, 202, r.text)
        job = await self.finished(r)
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["reference_kind"], "platform_docs")
        self.assertEqual((job["documents_processed"], job["total_documents"]), (3, 3))
        self.assertIn("platform_docs", self.qdrant.deleted, "прежняя коллекция заменена")
        self.assertEqual(self.platform.calls[0]["version"], "8.3.24")
        ref = (await self.references())["platform_docs"]
        self.assertTrue(ref["loaded"])
        self.assertEqual((ref["source_name"], ref["label"], ref["uploaded_by"]), ("shcntx_ru.hbk", "8.3.24", "local"))
        self.assertEqual((ref["documents_count"], ref["embedding_model"], ref["embedding_dimension"]),
                         (3, "deepvk/USER2-base", 384))
        self.assertEqual(ref["loaded_at"], "2026-01-01T00:00:00")
        self.assertFalse(ref["reindex_required"])
        self.assertEqual(ref["last_job"]["status"], "completed")
        self.assertEqual(list((self.uploads / "_references").iterdir()), [], "загруженный файл удалён")

    async def test_version_is_optional_and_extensions_are_checked(self):
        r = await self.upload_hbk(version=None)
        self.assertEqual(r.status_code, 202)
        await self.finished(r)
        self.assertEqual(self.platform.calls[0]["version"], "")
        bad = await self.upload_hbk(name="help.txt")
        self.assertEqual(bad.status_code, 400)
        self.assertIsNone(self.service.busy_message(), "после отказа слот свободен")
        self.assertEqual(list((self.uploads / "_references").iterdir()), [])

    async def test_busy_gives_409_for_every_kind_and_for_configurations(self):
        self.platform.gate = asyncio.Event()
        first = await self.upload_hbk()
        await wait_for(lambda: self.job(first)["status"] == "processing" and self.service.active.processed >= 1)
        for path, kwargs in (
            ("/api/references/platform_docs", {"files": {"file": ("a.hbk", b"x")}}),
            ("/api/references/v8std_docs", {}),
            ("/api/references/code_patterns", {"files": {"file": ("p.json", patterns_file())}}),
            ("/api/configurations", {"files": {"file": ("c.txt", b"x")}, "data": {"name": "c"}}),
        ):
            r = await self.public.post(path, **kwargs)
            self.assertEqual(r.status_code, 409, path)
            self.assertIn("идёт индексация Справка платформы (33 %)", r.json()["detail"])
        ref = (await self.references())["platform_docs"]
        self.assertEqual(ref["current_job"]["status"], "processing")
        self.assertEqual(ref["current_job"]["progress_percent"], 33)
        self.platform.gate.set()
        self.assertEqual((await self.finished(first))["status"], "completed")

    async def test_cancel_removes_partial_data_and_frees_the_slot(self):
        self.qdrant.collections["platform_docs"] = USER2.to_metadata()
        self.platform.gate = asyncio.Event()
        r = await self.upload_hbk()
        await wait_for(lambda: self.service.active is not None and self.service.active.cancel_hook is not None)
        await wait_for(lambda: "platform_docs" in self.qdrant.deleted)
        c = await self.public.post(f"/api/jobs/{r.json()['job_id']}/cancel")
        self.assertEqual(c.status_code, 202)
        job = await self.finished(r)
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("Отменено пользователем", job["error_message"])
        self.assertIn("загрузите его заново", job["error_message"])
        self.assertNotIn("platform_docs", self.qdrant.collections, "частичная коллекция удалена")
        self.assertNotIn("platform_docs", self.db.sources)
        self.assertIsNone(self.service.busy_message())

    async def test_failure_before_replacement_keeps_the_working_reference(self):
        self.qdrant.collections["platform_docs"] = USER2.to_metadata()
        self.qdrant.points["platform_docs"] = [object()] * 7
        self.db.sources["platform_docs"] = dict(kind="platform_docs", source_name="old.hbk", label="8.3.20",
                                                documents_count=7, details={}, uploaded_by="x", loaded_at="t",
                                                source_size_bytes=1)
        self.platform.fail_before = RuntimeError("не удалось разобрать файл")
        job = await self.finished(await self.upload_hbk())
        self.assertEqual((job["status"], job["error_message"]), ("failed", "не удалось разобрать файл"))
        self.assertIn("platform_docs", self.qdrant.collections)
        self.assertEqual(self.db.sources["platform_docs"]["source_name"], "old.hbk")
        self.assertNotIn("platform_docs", self.qdrant.deleted)

    async def test_failure_after_replacement_removes_partial_reference(self):
        self.platform.fail_after = RuntimeError("embedding_service недоступен")
        self.qdrant.collections["platform_docs"] = USER2.to_metadata()
        job = await self.finished(await self.upload_hbk())
        self.assertEqual(job["status"], "failed")
        self.assertIn("embedding_service недоступен", job["error_message"])
        self.assertIn("заменён", job["error_message"])
        self.assertNotIn("platform_docs", self.qdrant.collections)
        self.assertFalse((await self.references())["platform_docs"]["loaded"])

    async def test_empty_hbk_result_is_an_error(self):
        self.platform.docs = 0
        job = await self.finished(await self.upload_hbk())
        self.assertEqual(job["status"], "failed")
        self.assertIn("shcntx_ru.hbk", job["error_message"])

    # --- БСП ----------------------------------------------------------------

    async def test_bsp_from_full_export_builds_json_by_script_and_indexes(self):
        r = await self.upload_bsp({
            "Configuration.xml": "<Name>БП</Name><Version>3.0.1/3.1.2</Version>",
            "CommonModules/ОбщегоНазначения/Ext/Module.bsl": BSL,
            "CommonModules/ОбщегоНазначения.xml": "<x/>",
            "Catalogs/Т.xml": "<x/>",
        }, version="3.1.67")
        self.assertEqual(r.status_code, 202, r.text)
        job = await self.finished(r)
        self.assertEqual(job["status"], "completed", job)
        data = self.bsp.calls[0]["data"]
        self.assertEqual([m["moduleName"] for m in data["modules"]], ["ОбщегоНазначения"])
        self.assertEqual(data["modules"][0]["methods"][0]["name"], "ТекущаяДата")
        self.assertEqual(self.bsp.calls[0]["version"], "3.1.67")
        ref = (await self.references())["bsp_docs"]
        self.assertEqual(ref["label"], "3.1.67")
        self.assertEqual(ref["details"]["configuration"], {"name": "БП", "version": "3.0.1/3.1.2"})
        self.assertEqual(ref["details"]["common_modules_in_archive"], 1)

    async def test_bsp_from_common_modules_folder_only(self):
        r = await self.upload_bsp({"CommonModules/М/Ext/Module.bsl": BSL})
        self.assertEqual((await self.finished(r))["status"], "completed")

    async def test_bsp_without_modules_is_rejected_at_upload_with_the_required_text(self):
        r = await self.upload_bsp({"Configuration.xml": "<a/>", "Catalogs/А.xml": "<a/>"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"], NO_MODULES)
        self.assertIsNone(self.service.busy_message())
        self.assertEqual(self.bsp.calls, [])
        self.assertEqual(list((self.uploads / "_references").iterdir()), [])

    async def test_bsp_modules_without_exports_fail_the_job_and_keep_old_reference(self):
        self.qdrant.collections["bsp_docs"] = USER2.to_metadata()
        r = await self.upload_bsp({"CommonModules/М/Ext/Module.bsl": "Процедура Внутренняя()\nКонецПроцедуры\n"})
        job = await self.finished(r)
        self.assertEqual(job["status"], "failed")
        self.assertIn("нет экспортных", job["error_message"])
        self.assertIn("bsp_docs", self.qdrant.collections)
        self.assertEqual(self.bsp.calls, [])

    async def test_bsp_not_a_zip(self):
        r = await self.public.post("/api/references/bsp_docs", files={"file": ("a.zip", "плохой".encode())})
        self.assertEqual(r.status_code, 400)
        r = await self.public.post("/api/references/bsp_docs", files={"file": ("a.txt", b"x")})
        self.assertEqual(r.status_code, 400)

    # --- v8std --------------------------------------------------------------

    async def test_v8std_downloads_and_indexes_without_file(self):
        r = await self.public.post("/api/references/v8std_docs")
        self.assertEqual(r.status_code, 202, r.text)
        job = await self.finished(r)
        self.assertEqual(job["status"], "completed", job)
        ref = (await self.references())["v8std_docs"]
        self.assertTrue(ref["loaded"])
        self.assertEqual(ref["source_name"], "https://v8std.ru/ai/pages.jsonl")
        self.assertEqual(ref["details"]["pages"], 2)

    async def test_v8std_without_network_has_readable_error_and_keeps_old(self):
        self.qdrant.collections["v8std_docs"] = USER2.to_metadata()
        self.v8std.download_error = urllib.error.URLError("[Errno 8] nodename nor servname provided")
        job = await self.finished(await self.public.post("/api/references/v8std_docs"))
        self.assertEqual(job["status"], "failed")
        self.assertIn("Не удалось скачать https://v8std.ru/ai/pages.jsonl", job["error_message"])
        self.assertIn("доступ в интернет", job["error_message"])
        self.assertIn("v8std_docs", self.qdrant.collections)

    # --- паттерны -----------------------------------------------------------

    async def upload_patterns(self, content):
        return await self.public.post("/api/references/code_patterns", files={"file": ("p.json", content)})

    async def test_patterns_upload_writes_postgres_and_qdrant(self):
        r = await self.upload_patterns(patterns_file({"a": pattern(), "b": pattern(title="Б")}))
        self.assertEqual(r.status_code, 202, r.text)
        job = await self.finished(r)
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(set(self.db.patterns), {"a", "b"})
        self.assertEqual(len(self.qdrant.points["code_patterns"]), 2)
        self.assertEqual(self.qdrant.collections["code_patterns"], USER2.to_metadata())
        payload = self.qdrant.points["code_patterns"][0].payload
        self.assertEqual((payload["task_type"], payload["module_type"]), ("a", "ObjectModule"))
        ref = (await self.references())["code_patterns"]
        self.assertEqual((ref["loaded"], ref["documents_count"], ref["source_name"]), (True, 2, "p.json"))

    async def test_patterns_bad_format_is_400_and_changes_nothing(self):
        self.db.patterns = {"old": pattern()}
        for content, fragment in ((b"{", "Некорректный JSON"), (patterns_file({"a": pattern(skeleton="")}), "skeleton")):
            r = await self.upload_patterns(content)
            self.assertEqual(r.status_code, 400)
            self.assertIn(fragment, r.json()["detail"])
        self.assertEqual(set(self.db.patterns), {"old"})
        self.assertIsNone(self.service.busy_message())
        big = await self.upload_patterns(b" " * (10 * 1024 * 1024 + 1))
        self.assertEqual(big.status_code, 413)

    async def test_patterns_failure_removes_both_stores(self):
        self.hybrid._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500, text="boom")))
        job = await self.finished(await self.upload_patterns(patterns_file()))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(self.db.patterns, {}, "частичного набора в PostgreSQL нет")
        self.assertNotIn("code_patterns", self.qdrant.collections)

    async def test_patterns_database_failure_keeps_old_patterns(self):
        self.db.patterns = {"old": pattern()}
        self.db.fail_patterns = True
        job = await self.finished(await self.upload_patterns(patterns_file()))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(set(self.db.patterns), {"old"})

    # --- удаление -----------------------------------------------------------

    async def test_delete_clears_collection_source_and_patterns_in_postgres(self):
        await self.finished(await self.upload_patterns(patterns_file()))
        self.assertTrue((await self.references())["code_patterns"]["loaded"])
        r = await self.public.delete("/api/references/code_patterns")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("code_patterns", self.qdrant.collections)
        self.assertEqual(self.db.patterns, {})
        self.assertNotIn("code_patterns", self.db.sources)
        self.assertFalse((await self.references())["code_patterns"]["loaded"])
        # повторное удаление несуществующего справочника не падает
        self.assertEqual((await self.public.delete("/api/references/code_patterns")).status_code, 200)

    async def test_delete_unknown_kind_404_and_loading_reference_409(self):
        self.assertEqual((await self.public.delete("/api/references/nope")).status_code, 404)
        self.platform.gate = asyncio.Event()
        await self.upload_hbk()
        await wait_for(lambda: self.service.active is not None and self.service.active.reference_kind)
        r = await self.public.delete("/api/references/platform_docs")
        self.assertEqual(r.status_code, 409)
        self.platform.gate.set()

    # --- модель эмбеддингов -------------------------------------------------

    async def test_status_flags_reference_built_by_another_model(self):
        self.qdrant.collections["bsp_docs"] = E5.to_metadata()
        self.qdrant.points["bsp_docs"] = [object()] * 4
        ref = (await self.references())["bsp_docs"]
        self.assertTrue(ref["loaded"])
        self.assertTrue(ref["reindex_required"])
        self.assertIn("multilingual-e5-base", ref["reindex_reason"])
        self.assertEqual((ref["embedding_model"], ref["embedding_dimension"], ref["documents_count"]),
                         ("intfloat/multilingual-e5-base", 768, 4))

    async def test_reupload_over_mismatched_collection_replaces_it(self):
        self.qdrant.collections["platform_docs"] = E5.to_metadata()
        job = await self.finished(await self.upload_hbk())
        self.assertEqual(job["status"], "completed")
        self.assertEqual(self.qdrant.collections["platform_docs"], USER2.to_metadata())

    async def test_reindex_all_tells_how_to_reload_each_reference(self):
        self.qdrant.collections.update({"v8std_docs": E5.to_metadata(), "bsp_docs": None})
        r = await self.public.post("/api/reindex-all")
        self.assertEqual(r.status_code, 202, r.text)
        refs = {x["collection"]: x for x in r.json()["upload_again"]["references"]}
        self.assertEqual(refs["v8std_docs"]["reload"], "POST /api/references/v8std_docs")
        self.assertFalse(refs["v8std_docs"]["needs_file"])
        self.assertTrue(refs["bsp_docs"]["needs_file"])


# ---------------------------------------------------------------------------
# MCP: сообщения «не загружено» и «нужна переиндексация»
# ---------------------------------------------------------------------------

class FakePool:
    """db_pool для get_1c_code_pattern: таблица code_patterns в памяти."""

    def __init__(self, rows=None):
        self.rows = rows or []

    def acquire(self):
        pool = self

        class Ctx:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            async def fetchval(self_inner, sql, *args):
                return bool(pool.rows)

            async def fetch(self_inner, sql, *args):
                return pool.rows

            async def fetchrow(self_inner, sql, *args):
                # прямой доступ по task_type: строка с full_json, как в таблице code_patterns
                for row in pool.rows:
                    if args and row.get("task_type") == args[0] and "full_json" in row:
                        return {"full_json": row["full_json"]}
                return None

        return Ctx()


# Вызовы каждого инструмента справочников с минимально допустимыми аргументами
REFERENCE_TOOL_CALLS = {
    "search_platform_docs": ("platform_docs", {"query": "строки"}),
    "get_platform_method": ("platform_docs", {"method_name": "Сообщить"}),
    "get_type_methods": ("platform_docs", {"type_name": "Массив"}),
    "get_platform_enumeration": ("platform_docs", {"enum_name": "КодировкаТекста"}),
    "get_platform_constant": ("platform_docs", {"constant_name": "Истина"}),
    "search_bsp_methods": ("bsp_docs", {"query": "файлы"}),
    "search_1c_code_patterns": ("code_patterns", {"query": "проверка заполнения"}),
    "get_1c_code_pattern": ("code_patterns", {}),
}


DEFERRED_TOOLS = ("search_bsp_methods", "search_1c_code_patterns", "get_1c_code_pattern")


@unittest.skipIf(api_main is None, "зависимости indexing_api / mcp_server не установлены")
class McpReferenceMessagesTest(unittest.IsolatedAsyncioTestCase):
    """Инструменты MCP -> настоящее внутреннее приложение indexing_api -> двойник Qdrant."""

    async def asyncSetUp(self):
        self.qdrant = FakeQdrant()
        self.saved_state = dict(vars(state))
        self.saved_globals = {n: getattr(api_main, n) for n in
                              ("hybrid_indexer", "platform_indexer", "bsp_indexer", "v8std_indexer")}
        self.hybrid = make_hybrid(USER2, self.qdrant)
        self.hybrid._http_client = EmbeddingTransport(384).client()
        indexers = {
            "hybrid_indexer": self.hybrid,
            "platform_indexer": FakeRefIndexer(self.qdrant, "platform_docs"),
            "bsp_indexer": FakeRefIndexer(self.qdrant, "bsp_docs"),
            "v8std_indexer": FakeRefIndexer(self.qdrant, "v8std_docs"),
        }
        for name, indexer in indexers.items():
            setattr(api_main, name, indexer)
            setattr(state, name, indexer)
        state.ready = True
        internal = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_main.build_internal_app()),
                                     base_url="http://indexing")
        self.pool = FakePool()
        self.tools = mcp_tools.MCPTools(self.pool, "http://indexing")
        await self.tools.http_client.aclose()
        self.tools.http_client = internal
        self.tools.set_v8std_lookup(V8StdLookup("http://indexing", internal, rules=None))
        self.protocol = ToolsProtocol(self.tools)
        self.old_url = os.environ.get("PUBLIC_WEB_URL")
        os.environ["PUBLIC_WEB_URL"] = "http://onemcp.example:8080"

    async def asyncTearDown(self):
        await self.tools.http_client.aclose()
        for name, value in self.saved_globals.items():
            setattr(api_main, name, value)
        state.__dict__.update(self.saved_state)
        if self.old_url is None:
            os.environ.pop("PUBLIC_WEB_URL", None)
        else:
            os.environ["PUBLIC_WEB_URL"] = self.old_url

    async def call(self, name, arguments):
        result = await self.protocol.handle_tools_call({"name": name, "arguments": arguments}, "ws")
        text = "\n".join(c["text"] for c in result["content"])
        return result["isError"], text

    async def test_not_loaded_message_for_every_reference_tool(self):
        for tool, (kind, args) in REFERENCE_TOOL_CALLS.items():
            if tool in DEFERRED_TOOLS:
                continue
            with self.subTest(tool):
                is_error, text = await self.call(tool, args)
                self.assertEqual(text, not_loaded_message(kind, "http://onemcp.example:8080"))
                self.assertTrue(text.startswith("Справочник «"))
                self.assertTrue(text.endswith("/#/references"), text)  # hash-маршрут веб-интерфейса
                self.assertNotIn("Traceback", text)
                self.assertNotIn("Error:", text)

    async def test_deferred_tools_return_empty_result_without_data(self):
        # БСП и паттерны отложены (PLAN.md, п. 12): нет данных — пустой ответ, а не «загрузите»
        expected = {
            "search_bsp_methods": "No BSP methods found",
            "search_1c_code_patterns": "No patterns found",
            "get_1c_code_pattern": "(0 patterns)",
        }
        for tool in DEFERRED_TOOLS:
            kind, args = REFERENCE_TOOL_CALLS[tool]
            with self.subTest(tool):
                is_error, text = await self.call(tool, args)
                self.assertFalse(is_error, text)
                self.assertIn(expected[tool], text)
                self.assertNotIn("/references", text)
                self.assertNotIn("Справочник «", text)

    async def test_message_without_public_web_url_does_not_invent_a_host(self):
        os.environ.pop("PUBLIC_WEB_URL")
        _, text = await self.call("search_platform_docs", {"query": "массив"})
        self.assertIn("/references", text)
        self.assertNotIn("http", text)
        self.assertIn("PUBLIC_WEB_URL", text)

    async def test_reindex_message_for_every_reference_tool_when_model_differs(self):
        for name in ("platform_docs", "bsp_docs", "v8std_docs", "code_patterns"):
            self.qdrant.collections[name] = E5.to_metadata()
            self.qdrant.points[name] = [object()]
        self.pool.rows = [{"task_type": "a", "title": "t", "when_to_use": "w", "module_type": "m"}]
        for tool, (kind, args) in REFERENCE_TOOL_CALLS.items():
            if tool == "get_1c_code_pattern":
                continue   # читает PostgreSQL: векторы ему не нужны
            with self.subTest(tool):
                is_error, text = await self.call(tool, args)
                self.assertTrue(is_error)
                self.assertIn(f"«{kind}»", text)
                self.assertIn("Переиндексируйте", text)
                self.assertIn("multilingual-e5-base", text)

    async def test_reference_being_replaced_is_reported_as_loading_not_searched_half_built(self):
        self.qdrant.collections["bsp_docs"] = USER2.to_metadata()
        self.qdrant.points["bsp_docs"] = [object()]
        state.service = SimpleNamespace(active=SimpleNamespace(reference_kind="bsp_docs", percent=40))
        is_error, text = await self.call("search_bsp_methods", {"query": "файлы"})
        self.assertTrue(is_error)
        self.assertIn("сейчас загружается (40 %)", text)
        is_error, text = await self.call("search_platform_docs", {"query": "строки"})
        self.assertIn("не загружен", text, "загрузка другого справочника не мешает")

    async def test_get_code_pattern_works_when_patterns_exist(self):
        self.pool.rows = [{"task_type": "a", "title": "Заголовок", "when_to_use": "w", "module_type": "ObjectModule"}]
        is_error, text = await self.call("get_1c_code_pattern", {})
        self.assertFalse(is_error)
        self.assertIn("Заголовок", text)

    async def test_get_code_pattern_by_task_type_shows_task_type(self):
        # full_json — тело паттерна без ключа task_type (формат {"patterns": {task_type: {...}}})
        body = {"title": "Проверка заполнения", "when_to_use": "w", "module_type": "ObjectModule",
                "module_path": "Документ.Модуль", "skeleton": "Процедура А()\nКонецПроцедуры"}
        self.pool.rows = [{"task_type": "fill_check", "title": "Проверка заполнения", "when_to_use": "w",
                           "module_type": "ObjectModule", "full_json": json.dumps(body, ensure_ascii=False)}]
        is_error, text = await self.call("get_1c_code_pattern", {"task_type": "fill_check"})
        self.assertFalse(is_error)
        self.assertIn("**Task Type:** `fill_check`", text)
        self.assertNotIn("None", text.split("**Module Path:**")[0])

    async def test_check_1c_code_works_without_standards_but_says_so(self):
        is_error, text = await self.call("check_1c_code", {"code": "Процедура А()\n\tСообщить(1);\nКонецПроцедуры"})
        self.assertFalse(is_error)
        self.assertIn("# Результат проверки кода 1С", text)
        self.assertIn("Справочник «Стандарты v8std» не загружен", text)
        self.assertIn("http://onemcp.example:8080/#/references", text)
        self.assertIn("Статический анализ", text, "остальной анализ выполнен")

    async def test_check_1c_code_says_reindex_when_standards_built_by_another_model(self):
        self.qdrant.collections["v8std_docs"] = E5.to_metadata()
        self.qdrant.points["v8std_docs"] = [object()]
        is_error, text = await self.call("check_1c_code", {"code": "Процедура А()\nКонецПроцедуры"})
        self.assertFalse(is_error)
        self.assertIn("Переиндексируйте", text)
        self.assertIn("v8std_docs", text)

    async def test_all_reference_tools_are_declared(self):
        declared = {t.name for t in _build_tools()}
        self.assertLessEqual(set(REFERENCE_TOOL_CALLS) | {"check_1c_code"}, declared)
        self.assertEqual(len(declared), 22)


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

@unittest.skipIf(api_main is None or not TEST_DATABASE_URL, "нужен PostgreSQL: задайте TEST_DATABASE_URL")
class ReferencesPostgresTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import uuid
        self.dbname = "onemcp_test_" + uuid.uuid4().hex[:10]
        admin = await asyncpg.connect(TEST_DATABASE_URL)
        await admin.execute(f'CREATE DATABASE "{self.dbname}"')
        await admin.close()
        base, _, _ = TEST_DATABASE_URL.rpartition("/")
        self.url = f"{base}/{self.dbname}"
        await apply_migrations(self.url, MIGRATIONS_DIR)
        self.db = DatabaseClient(self.url)
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        admin = await asyncpg.connect(TEST_DATABASE_URL)
        await admin.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')
        await admin.close()

    async def test_reference_source_is_replaced_not_duplicated(self):
        await self.db.save_reference_source("bsp_docs", "a.zip", 10, "3.1", 5, {"x": 1}, "ivanov")
        await self.db.save_reference_source("bsp_docs", "b.zip", 20, "3.2", 7, {"y": [1]}, "petrov")
        sources = await self.db.list_reference_sources()
        self.assertEqual(list(sources), ["bsp_docs"])
        row = sources["bsp_docs"]
        self.assertEqual((row["source_name"], row["documents_count"], row["uploaded_by"]), ("b.zip", 7, "petrov"))
        self.assertEqual(row["details"], {"y": [1]})
        self.assertIsNotNone(row["loaded_at"])
        await self.db.delete_reference_source("bsp_docs")
        self.assertEqual(await self.db.list_reference_sources(), {})
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.db.save_reference_source("unknown", None, None, None, 0, {}, None)

    async def test_reference_jobs_share_statuses_and_stale_recovery(self):
        job_id = await self.db.create_reference_job("platform_docs")
        await self.db.mark_job_processing(job_id)
        await self.db.update_indexing_progress(job_id, 5, 10)
        last = await self.db.last_reference_jobs()
        self.assertEqual((last["platform_docs"]["status"], last["platform_docs"]["config_id"]), ("processing", None))
        service = IndexingService(self.db, FakeIndexer(), FakeParser(), "ws", Path(tempfile.gettempdir()), False, 30)
        self.assertEqual(await service.recover_after_restart(), 1)
        self.assertEqual((await self.db.get_job(job_id))["status"], "failed")
        with self.assertRaises(asyncpg.CheckViolationError):
            async with self.db.pool.acquire() as conn:
                await conn.execute("INSERT INTO indexing_jobs (id, status) VALUES ('x', 'pending')")

    async def test_code_patterns_are_replaced_in_one_transaction(self):
        meta, patterns = parse_code_patterns(patterns_file({"a": pattern(), "b": pattern(extra="x")}))
        await self.db.replace_code_patterns(meta, patterns, "ivanov", 100)
        self.assertEqual(await self.db.count_code_patterns(), 2)
        async with self.db.pool.acquire() as conn:
            full = json.loads(await conn.fetchval("SELECT full_json FROM code_patterns WHERE task_type='b'"))
        self.assertEqual(full["extra"], "x")
        meta2, patterns2 = parse_code_patterns(patterns_file({"c": pattern()}))
        await self.db.replace_code_patterns(meta2, patterns2, "petrov", 50)
        self.assertEqual(await self.db.count_code_patterns(), 1)
        # сбой посреди вставки откатывает всю замену
        broken = {"d": dict(pattern(), related_patterns=[], api_calls=[], key_points=object())}
        with self.assertRaises(Exception):
            await self.db.replace_code_patterns(meta2, broken, "x", 1)
        self.assertEqual(await self.db.count_code_patterns(), 1)
        await self.db.clear_code_patterns()
        self.assertEqual(await self.db.count_code_patterns(), 0)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Отмена разбора hbk: поток разбора нельзя прервать, поэтому задача ждёт его окончания,
# а параллельные разборы не делят один HBKParser (раньше cleanup() одного ломал другой)
# ---------------------------------------------------------------------------
try:
    from platform_docs import platform_indexer as platform_indexer_module
except Exception:   # зависимости индексатора не установлены
    platform_indexer_module = None


@unittest.skipIf(platform_indexer_module is None, "зависимости platform_indexer не установлены")
class HbkParseCancelTest(unittest.IsolatedAsyncioTestCase):
    def make_indexer(self):
        indexer = object.__new__(platform_indexer_module.PlatformDocumentationIndexer)
        indexer.calls = []

        async def update_status(**kwargs):
            indexer.calls.append(("status", kwargs.get("status")))

        async def ensure():
            indexer.calls.append(("ensure", None))

        indexer._update_file_status = update_status
        indexer.ensure_platform_collection = ensure
        indexer._drop_collection = lambda: indexer.calls.append(("drop", None))
        return indexer

    async def test_cancel_waits_for_parse_thread_and_parsers_are_not_shared(self):
        import threading
        started, release = threading.Event(), threading.Event()
        instances, finished = [], []

        class SlowParser:
            def __init__(self):
                instances.append(self)

            def parse_hbk_file(self, path, version="8.3"):
                started.set()
                release.wait(5)
                finished.append(self)
                return SimpleNamespace(documentation=[], errors=[], stats={})

        indexer = self.make_indexer()
        with mock.patch.object(platform_indexer_module, "HBKParser", SlowParser):
            task = asyncio.ensure_future(indexer.index_hbk_file(Path("x.hbk"), "8.3", recreate=True))
            await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0.2)
            # поток разбора ещё работает — задача не должна завершиться и освободить слот
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(len(finished), 1)

            # второй разбор получает собственный экземпляр парсера
            await indexer.index_hbk_file(Path("y.hbk"), "8.3", recreate=True)
        self.assertEqual(len(instances), 2)
        self.assertIsNot(instances[0], instances[1])

    async def test_file_without_documentation_does_not_create_or_drop_collection(self):
        class EmptyParser:
            def parse_hbk_file(self, path, version="8.3"):
                return SimpleNamespace(documentation=[], errors=["нет справки"], stats={})

        indexer = self.make_indexer()
        with mock.patch.object(platform_indexer_module, "HBKParser", EmptyParser):
            result = await indexer.index_hbk_file(Path("x.hbk"), "8.3", recreate=True)
        self.assertEqual(result["indexed"], 0)
        self.assertNotIn(("ensure", None), indexer.calls)
        self.assertNotIn(("drop", None), indexer.calls)
