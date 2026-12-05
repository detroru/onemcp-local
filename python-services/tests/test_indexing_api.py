"""Тесты indexing_api: оркестрация индексации, 409, отмена, авторизация /api/*, внутреннее приложение.

Оркестрация проверяется на реальных объектах IndexingService и FastAPI-приложений, а БД,
парсер и индексатор — тестовые двойники (это граница с внешними системами). Тесты, которым нужен
настоящий PostgreSQL (миграции, перевод processing -> failed при старте), читают TEST_DATABASE_URL
(строка подключения к серверу, база создаётся и удаляется самим тестом) и пропускаются без неё.

Запуск из корня репозитория: pytest python-services/tests
"""
import asyncio
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)

try:
    import asyncpg
    import httpx
    from common.auth import AuthConfig, parse_access_tokens
    from indexing_api import main as api_main
    from indexing_api.jobs import ActiveJob, IndexingService, STALE_JOB_REASON
    from indexing_api.migrations import apply_migrations
    from indexing_api.state import state
    from database_client import ConfigurationExists, DatabaseClient
except ImportError:  # нет зависимостей indexing_api
    api_main = None

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
MIGRATIONS_DIR = Path(PYTHON_SERVICES) / "migrations"
TOKEN_A = "a" * 64
TOKEN_B = "b" * 64


def route_methods(app):
    """{путь: {методы}} по схеме OpenAPI (FastAPI оборачивает включённые роутеры, app.routes их не раскрывает)."""
    return {path: {m.upper() for m in ops} for path, ops in app.openapi()["paths"].items()}


class FakeDB:
    """Минимальная замена DatabaseClient: хранит строки в памяти."""

    def __init__(self):
        self.configs = {}
        self.jobs = {}
        self.pool = None
        self.purged = []

    async def create_configuration(self, config_id, team_id, uploaded_by, name, display_name, version,
                                   is_extension, qdrant_collection_name):
        if any(c["name"] == name for c in self.configs.values()):
            raise ConfigurationExists(name)
        self.configs[config_id] = dict(id=config_id, team_id=team_id, uploaded_by=uploaded_by, name=name,
                                       display_name=display_name, version=version, vendor=None,
                                       is_extension=is_extension, file_size_bytes=None, objects_count=None,
                                       indexed_at=None, created_at=None)
        return self.configs[config_id]

    async def create_indexing_job(self, config_id):
        job_id = str(uuid.uuid4())
        self.jobs[job_id] = dict(id=job_id, config_id=config_id, status="pending", documents_processed=0,
                                 total_documents=None, error_message=None, created_at=None, started_at=None,
                                 completed_at=None)
        return job_id

    async def get_job(self, job_id):
        return self.jobs.get(job_id)

    async def get_configuration(self, config_id, team_id):
        return self.configs.get(config_id)

    async def list_configurations(self, team_id):
        return list(self.configs.values())

    async def mark_job_processing(self, job_id):
        self.jobs[job_id]["status"] = "processing"

    async def update_indexing_progress(self, job_id, processed, total):
        self.jobs[job_id]["documents_processed"] = processed
        self.jobs[job_id]["total_documents"] = total

    async def finish_job(self, job_id, status, error_message=None):
        self.jobs[job_id]["status"] = status
        self.jobs[job_id]["error_message"] = error_message

    async def update_configuration_indexed(self, config_id, objects_count, collection_name, file_size_bytes):
        self.configs[config_id]["objects_count"] = objects_count

    async def delete_configuration_rows(self, config_id):
        self.configs.pop(config_id, None)
        self.jobs = {k: v for k, v in self.jobs.items() if v["config_id"] != config_id}

    async def delete_metadata_rows(self, config_id):
        self.purged.append(config_id)


class FakeIndexer:
    """Индексатор: каждый батч ждёт разрешения от теста (gate), пока тот не откроет его."""

    def __init__(self, gate=None):
        self.gate = gate
        self.batches = []
        self.deleted = []
        # защита от смены модели (common/embedding.py): здесь коллекции всегда совпадают с моделью
        self.guard = SimpleNamespace(reason=lambda name: None, invalidate=lambda name=None: None)

    def get_collection_name(self, team_id):
        return "team_test"

    async def delete_configuration(self, team_id, config_id):
        self.deleted.append(config_id)
        return 0

    async def index_configuration_detailed(self, team_id, config_id, config_name, metadata_objects, db_pool,
                                           relations=None, progress_callback=None):
        self.batches.append((len(metadata_objects), len(relations or [])))
        if self.gate is not None:
            await self.gate.wait()
        return SimpleNamespace(indexed_count=len(metadata_objects), collection_name="team_test", embedding_tokens=0)


def make_objects(n):
    return [SimpleNamespace(full_name=f"Справочник.О{i}", object_type="Справочник") for i in range(n)]


class FakeParser:
    def __init__(self, n_objects=250):
        self.n = n_objects

    def parse_file(self, path):
        rel = SimpleNamespace(source_object="Справочник.О0", target_object="Справочник.О1", relation_type="x")
        return None, make_objects(self.n), [rel], []


async def wait_for(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("условие не выполнилось за отведённое время")
        await asyncio.sleep(0.01)


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class IndexingApiTest(unittest.IsolatedAsyncioTestCase):
    """Публичное приложение с AUTH_MODE=token, оркестрация на двойниках."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uploads = Path(self.tmp.name)
        self.gate = asyncio.Event()
        self.db = FakeDB()
        self.indexer = FakeIndexer(self.gate)
        self.service = IndexingService(
            db=self.db, indexer=self.indexer, parser=FakeParser(), workspace_id="ws", uploads_dir=self.uploads,
            keep_uploads=False, parsing_timeout=30, batch_size=100)
        state.db, state.service, state.hybrid_indexer = self.db, self.service, self.indexer
        state.workspace_id, state.ready = "ws", True
        auth = AuthConfig(mode="token", token_hashes=parse_access_tokens(f"ivanov:{TOKEN_A},petrov:{TOKEN_B}"))
        self.app = api_main.build_public_app(auth)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.headers = {"Authorization": f"Bearer {TOKEN_A}"}

    async def asyncTearDown(self):
        self.gate.set()
        await self.service.shutdown()
        await self.client.aclose()
        state.ready = False
        self.tmp.cleanup()

    async def upload(self, name="cfg1", headers=None, content=b"data"):
        return await self.client.post(
            "/api/configurations", files={"file": (f"{name}.txt", content)}, data={"name": name},
            headers=self.headers if headers is None else headers)

    # --- авторизация -----------------------------------------------------

    async def test_api_requires_token_but_health_does_not(self):
        self.assertEqual((await self.client.get("/health")).status_code, 200)
        for method, path in (("GET", "/api/configurations"), ("POST", "/api/configurations"),
                             ("GET", "/api/jobs/x"), ("POST", "/api/jobs/x/cancel"),
                             ("DELETE", "/api/configurations/x"), ("POST", "/api/references/code_patterns"),
                             ("GET", "/api/references"), ("POST", "/api/references/platform_docs"),
                             ("POST", "/api/references/bsp_docs"), ("POST", "/api/references/v8std_docs"),
                             ("DELETE", "/api/references/bsp_docs")):
            r = await self.client.request(method, path)
            self.assertEqual(r.status_code, 401, f"{method} {path}")
            self.assertEqual(r.headers["www-authenticate"], "Bearer")
        r = await self.client.get("/api/configurations", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(r.status_code, 401)
        r = await self.client.get("/api/configurations", headers=self.headers)
        self.assertEqual(r.status_code, 200)

    async def test_uploaded_by_is_token_name(self):
        self.gate.set()
        r = await self.upload("cfg1", headers={"Authorization": f"Bearer {TOKEN_B}"})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(self.db.configs[r.json()["configuration_id"]]["uploaded_by"], "petrov")

    async def test_objects_count_is_number_of_metadata_objects_not_documents(self):
        # индексатор кладёт по 3 документа на объект (объект + реквизиты и т.п.)
        async def three_docs_per_object(team_id, config_id, config_name, metadata_objects, db_pool,
                                        relations=None, progress_callback=None):
            return SimpleNamespace(indexed_count=3 * len(metadata_objects), collection_name="team_test",
                                   embedding_tokens=0)
        self.indexer.index_configuration_detailed = three_docs_per_object
        r = await self.upload("cfg1")
        self.assertEqual(r.status_code, 202, r.text)
        config_id, job_id = r.json()["configuration_id"], r.json()["job_id"]
        await wait_for(lambda: self.db.jobs[job_id]["status"] == "completed")
        self.assertEqual(self.db.configs[config_id]["objects_count"], 250)
        self.assertEqual(self.db.jobs[job_id]["documents_processed"], 250)
        self.assertEqual(self.db.jobs[job_id]["total_documents"], 250)

    async def test_none_mode_uploaded_by_local(self):
        self.gate.set()
        app = api_main.build_public_app(AuthConfig(mode="none"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post("/api/configurations", files={"file": ("c.txt", b"x")}, data={"name": "c"})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(self.db.configs[r.json()["configuration_id"]]["uploaded_by"], "local")

    # --- 409 и прогресс -------------------------------------------------

    async def test_second_upload_during_indexing_gets_409(self):
        r = await self.upload("first")
        self.assertEqual(r.status_code, 202, r.text)
        job_id = r.json()["job_id"]
        await wait_for(lambda: len(self.indexer.batches) == 1)  # первый батч стоит на gate
        r2 = await self.upload("second")
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(r2.json()["detail"], "идёт индексация first (0 %)")
        # вторая конфигурация не создана, её файл не остался
        self.assertEqual([c["name"] for c in self.db.configs.values()], ["first"])
        self.assertEqual(len(list(self.uploads.iterdir())), 1)

        self.gate.set()
        await self.service.wait_idle()
        job = (await self.client.get(f"/api/jobs/{job_id}", headers=self.headers)).json()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["documents_processed"], 250)
        self.assertEqual(job["progress_percent"], 100)
        self.assertEqual([b[0] for b in self.indexer.batches], [100, 100, 50])
        # после успеха слот свободен, файл удалён (KEEP_UPLOADS=false)
        self.assertIsNone(self.service.busy_message())
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertEqual((await self.upload("second")).status_code, 202)

    async def test_progress_percent_in_409_message(self):
        await self.service.reserve("БП")
        self.service.active = ActiveJob(job_id="j", config_id="c", config_name="БП", processed=40, total=100)
        r = await self.upload("another")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"], "идёт индексация БП (40 %)")
        self.service.active = None
        self.service.release()

    async def test_busy_message_names_configuration_while_file_is_being_received(self):
        await self.service.reserve("БП")
        self.assertEqual(self.service.busy_message(), "идёт индексация БП (0 %)")
        self.service.release()
        self.assertIsNone(self.service.busy_message())

    async def test_duplicate_name_is_409_and_does_not_hold_slot(self):
        self.gate.set()
        self.assertEqual((await self.upload("dup")).status_code, 202)
        await self.service.wait_idle()
        r = await self.upload("dup")
        self.assertEqual(r.status_code, 409)
        self.assertIn("уже существует", r.json()["detail"])
        self.assertIsNone(self.service.busy_message())

    async def test_bad_extension_rejected(self):
        r = await self.client.post("/api/configurations", files={"file": ("x.exe", b"x")}, headers=self.headers)
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.service.busy_message())

    # --- отмена и ошибки ---------------------------------------------------

    async def test_cancel_between_batches(self):
        r = await self.upload("cfg")
        job_id = r.json()["job_id"]
        await wait_for(lambda: len(self.indexer.batches) == 1)
        c = await self.client.post(f"/api/jobs/{job_id}/cancel", headers=self.headers)
        self.assertEqual(c.status_code, 202)
        self.gate.set()
        await self.service.wait_idle()
        self.assertEqual(self.db.jobs[job_id]["status"], "cancelled")
        self.assertEqual(len(self.indexer.batches), 1, "после отмены новые батчи не стартуют")
        self.assertTrue(self.db.purged, "частичные данные убраны")
        self.assertIsNone(self.service.busy_message())

    async def test_cancel_finished_job_is_409(self):
        self.gate.set()
        r = await self.upload("cfg")
        await self.service.wait_idle()
        c = await self.client.post(f"/api/jobs/{r.json()['job_id']}/cancel", headers=self.headers)
        self.assertEqual(c.status_code, 409)

    async def test_empty_parse_result_marks_job_failed_with_reason(self):
        self.service.parser = SimpleNamespace(parse_file=lambda p: (None, [], [], []))
        r = await self.upload("cfg")
        await self.service.wait_idle()
        job = self.db.jobs[r.json()["job_id"]]
        self.assertEqual(job["status"], "failed")
        self.assertIn("не нашёл объектов", job["error_message"])
        self.assertIsNone(self.service.busy_message())

    async def test_delete_configuration_during_its_indexing_is_409(self):
        r = await self.upload("cfg")
        await wait_for(lambda: len(self.indexer.batches) == 1)
        config_id = r.json()["configuration_id"]
        d = await self.client.delete(f"/api/configurations/{config_id}", headers=self.headers)
        self.assertEqual(d.status_code, 409)
        self.gate.set()
        await self.service.wait_idle()
        d = await self.client.delete(f"/api/configurations/{config_id}", headers=self.headers)
        self.assertEqual(d.status_code, 200)
        self.assertEqual(self.db.configs, {})

    async def test_keep_uploads_keeps_file_and_reindex_uses_it(self):
        self.gate.set()
        self.service.keep_uploads = True
        r = await self.upload("cfg")
        await self.service.wait_idle()
        config_id = r.json()["configuration_id"]
        self.assertEqual(len(list((self.uploads / config_id).iterdir())), 1)
        again = await self.client.post(f"/api/configurations/{config_id}/reindex", headers=self.headers)
        self.assertEqual(again.status_code, 202, again.text)
        await self.service.wait_idle()
        self.assertEqual(self.db.jobs[again.json()["job_id"]]["status"], "completed")

    async def test_reindex_without_stored_file_explains(self):
        self.gate.set()
        r = await self.upload("cfg")
        await self.service.wait_idle()
        again = await self.client.post(f"/api/configurations/{r.json()['configuration_id']}/reindex",
                                       headers=self.headers)
        self.assertEqual(again.status_code, 409)
        self.assertIn("KEEP_UPLOADS", again.json()["detail"])


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class InternalAppTest(unittest.TestCase):
    """Внутреннее приложение (порт 8011) не содержит публичных маршрутов загрузки и удаления."""

    # то, что вызывает mcp_server
    EXPECTED = {
        "/health", "/search", "/bsp-docs/search", "/v8std/search", "/v8std/diagnostics", "/code-patterns/search",
        "/platform-docs/search", "/platform-docs/find", "/platform-docs/object-methods",
        "/platform-docs/type-methods", "/platform-docs/enumeration", "/platform-docs/constant",
    }

    def test_internal_routes_are_search_only(self):
        app = api_main.build_internal_app()
        routes = route_methods(app)
        self.assertEqual(set(routes), self.EXPECTED)
        for path, methods in routes.items():
            self.assertFalse(methods & {"DELETE", "PUT", "PATCH"}, path)

    def test_public_app_has_no_legacy_or_search_routes(self):
        app = api_main.build_public_app(AuthConfig(mode="none"))
        paths = set(route_methods(app))
        for legacy in ("/parse", "/parse/upload", "/parse/async", "/index", "/delete-configuration", "/search"):
            self.assertNotIn(legacy, paths)
        api_paths = {p for p in paths if p.startswith("/api/")}
        self.assertIn("/api/configurations", api_paths)
        self.assertIn("/api/configurations/{config_id}/reindex", api_paths)
        self.assertIn("/api/jobs/{job_id}/cancel", api_paths)
        # вне /api/ — только /health и /web-config (режим авторизации для веб-интерфейса)
        self.assertEqual(paths - api_paths, {"/health", "/web-config", "/collector/onemcp_collect.py"})

    def test_mcp_server_urls_are_served_by_internal_app(self):
        """Каждый путь, по которому mcp_server ходит в indexing_api, есть во внутреннем приложении."""
        import re
        called = set()
        for fname in ("tools.py", "resources.py", "v8std_lookup.py"):
            text = (Path(PYTHON_SERVICES) / "mcp_server" / fname).read_text(encoding="utf-8")
            called |= set(re.findall(r'\{(?:self\.)?indexing_api_url\}(/[a-z0-9/\-]+)', text))
        self.assertTrue(called)
        self.assertLessEqual(called, self.EXPECTED)


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class WebUiTest(unittest.IsolatedAsyncioTestCase):
    """Статика веб-интерфейса: раздача на `/`, заголовки безопасности, /web-config без токена."""

    def make_client(self, mode="token", public_mcp_url=""):
        from indexing_api import settings
        self._old = (settings.PUBLIC_MCP_URL, settings.MCP_PORT)
        settings.PUBLIC_MCP_URL, settings.MCP_PORT = public_mcp_url, 8123
        self.addCleanup(lambda: (setattr(settings, "PUBLIC_MCP_URL", self._old[0]),
                                 setattr(settings, "MCP_PORT", self._old[1])))
        auth = (AuthConfig(mode="token", token_hashes=parse_access_tokens(f"ivanov:{TOKEN_A}"))
                if mode == "token" else AuthConfig(mode="none"))
        app = api_main.build_public_app(auth)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def test_static_files_served_without_token(self):
        async with self.make_client() as client:
            for path, kind in (("/", "text/html"), ("/index.html", "text/html"), ("/app.js", "javascript"),
                               ("/app.css", "text/css")):
                r = await client.get(path)
                self.assertEqual(r.status_code, 200, path)
                self.assertIn(kind, r.headers["content-type"], path)
            self.assertIn("OneMCP", (await client.get("/")).text)

    async def test_static_security_headers(self):
        async with self.make_client() as client:
            for path in ("/", "/app.js", "/app.css"):
                r = await client.get(path)
                csp = r.headers["content-security-policy"]
                self.assertIn("default-src 'none'", csp, path)
                self.assertIn("script-src 'self'", csp, path)
                self.assertNotIn("http", csp.replace("http-equiv", ""), path)   # внешних источников нет
                self.assertNotIn("unsafe-inline", csp, path)
                self.assertEqual(r.headers["x-content-type-options"], "nosniff", path)
                self.assertEqual(r.headers["x-frame-options"], "DENY", path)

    async def test_html_has_no_inline_scripts_or_external_resources(self):
        import re
        async with self.make_client() as client:
            html = (await client.get("/")).text
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(html, r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""")
        self.assertNotRegex(html, r"\sstyle\s*=")
        for js in (Path(PYTHON_SERVICES) / "indexing_api" / "web").glob("*.js"):
            text = js.read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", text, js.name)
            self.assertNotIn("insertAdjacentHTML", text, js.name)
            self.assertNotIn("eval(", text, js.name)
            self.assertIsNone(re.search(r"""from\s+["']https?://""", text), js.name)

    async def test_api_still_protected_and_unknown_api_path_not_html(self):
        async with self.make_client() as client:
            self.assertEqual((await client.get("/api/configurations")).status_code, 401)
            self.assertEqual((await client.get("/health")).status_code, 200)
            r = await client.get("/no-such-file.js")
            self.assertEqual(r.status_code, 404)

    async def test_web_config_token_mode_needs_no_token_and_has_no_secrets(self):
        async with self.make_client("token") as client:
            r = await client.get("/web-config")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"auth_mode": "token", "mcp_url": None, "mcp_port": 8123})
        self.assertNotIn(TOKEN_A, r.text)
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    async def test_web_config_none_mode_and_public_mcp_url(self):
        async with self.make_client("none", "http://onemcp.lan:8002") as client:
            self.assertEqual((await client.get("/web-config")).json()["auth_mode"], "none")
            self.assertEqual((await client.get("/web-config")).json()["mcp_url"], "http://onemcp.lan:8002/mcp")
        async with self.make_client("none", "https://mcp.example.com/mcp") as client:
            self.assertEqual((await client.get("/web-config")).json()["mcp_url"], "https://mcp.example.com/mcp")


@unittest.skipIf(api_main is None or not TEST_DATABASE_URL, "нужен PostgreSQL: задайте TEST_DATABASE_URL")
class PostgresTest(unittest.IsolatedAsyncioTestCase):
    """Миграции и перевод зависших задач на реальном PostgreSQL (временная база)."""

    async def asyncSetUp(self):
        self.dbname = "onemcp_test_" + uuid.uuid4().hex[:10]
        admin = await asyncpg.connect(TEST_DATABASE_URL)
        await admin.execute(f'CREATE DATABASE "{self.dbname}"')
        await admin.close()
        base, _, _ = TEST_DATABASE_URL.rpartition("/")
        self.url = f"{base}/{self.dbname}"

    async def asyncTearDown(self):
        admin = await asyncpg.connect(TEST_DATABASE_URL)
        await admin.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')
        await admin.close()

    async def test_runner_applies_once_and_is_idempotent(self):
        self.assertEqual(await apply_migrations(self.url, MIGRATIONS_DIR), ["001_init.sql", "002_references.sql"])
        self.assertEqual(await apply_migrations(self.url, MIGRATIONS_DIR), [])
        conn = await asyncpg.connect(self.url)
        try:
            tables = {r["tablename"] for r in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname='public'")}
            names = [r["migration_name"] for r in await conn.fetch("SELECT migration_name FROM schema_migrations")]
        finally:
            await conn.close()
        self.assertEqual(tables, {
            "configurations", "indexing_jobs", "metadata_objects", "metadata_details", "metadata_relations",
            "platform_doc_versions", "platform_doc_files", "bsp_doc_versions", "bsp_doc_files",
            "code_patterns", "code_pattern_metadata", "schema_migrations", "reference_sources"})
        self.assertEqual(names, ["001_init.sql", "002_references.sql"])

    async def test_concurrent_runners_apply_each_migration_once(self):
        results = await asyncio.gather(*(apply_migrations(self.url, MIGRATIONS_DIR) for _ in range(4)))
        self.assertEqual(sorted(len(r) for r in results), [0, 0, 0, 2])

    async def test_migrations_apply_in_name_order_and_failed_one_rolls_back(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "002_b.sql").write_text("CREATE TABLE t_b (x int);")
            (d / "001_a.sql").write_text("CREATE TABLE t_a (x int);")
            self.assertEqual(await apply_migrations(self.url, d), ["001_a.sql", "002_b.sql"])
            (d / "003_bad.sql").write_text("CREATE TABLE t_c (x int); SELECT broken_syntax FROM;")
            with self.assertRaises(asyncpg.PostgresError):
                await apply_migrations(self.url, d)
        conn = await asyncpg.connect(self.url)
        try:
            self.assertIsNone(await conn.fetchval("SELECT to_regclass('t_c')"), "транзакция миграции откатилась")
            names = [r["migration_name"] for r in await conn.fetch("SELECT migration_name FROM schema_migrations ORDER BY 1")]
        finally:
            await conn.close()
        self.assertEqual(names, ["001_a.sql", "002_b.sql"])

    async def test_processing_jobs_become_failed_on_start(self):
        await apply_migrations(self.url, MIGRATIONS_DIR)
        db = DatabaseClient(self.url)
        await db.connect()
        try:
            ids = {}
            for status in ("pending", "processing", "completed", "failed", "cancelled"):
                cid = str(uuid.uuid4())
                await db.create_configuration(cid, "ws", "local", f"cfg-{status}", None, None, False, "team_x")
                ids[status] = await db.create_indexing_job(cid)
                async with db.pool.acquire() as conn:
                    await conn.execute("UPDATE indexing_jobs SET status=$2 WHERE id=$1", ids[status], status)
            service = IndexingService(db, FakeIndexer(), FakeParser(), "ws", Path(tempfile.gettempdir()), False, 30)
            self.assertEqual(await service.recover_after_restart(), 2)
            statuses = {s: (await db.get_job(j))["status"] for s, j in ids.items()}
            self.assertEqual(statuses, {"pending": "failed", "processing": "failed", "completed": "completed",
                                        "failed": "failed", "cancelled": "cancelled"})
            self.assertEqual((await db.get_job(ids["processing"]))["error_message"], STALE_JOB_REASON)
            self.assertEqual(await service.recover_after_restart(), 0)  # повторный запуск ничего не меняет
        finally:
            await db.close()

    async def test_configuration_lifecycle_with_real_sql(self):
        await apply_migrations(self.url, MIGRATIONS_DIR)
        db = DatabaseClient(self.url)
        await db.connect()
        try:
            cid = str(uuid.uuid4())
            await db.create_configuration(cid, "ws", "ivanov", "БП", "БП 3", "3.0", False, "team_ws")
            with self.assertRaises(ConfigurationExists):
                await db.create_configuration(str(uuid.uuid4()), "ws", "x", "БП", None, None, False, "team_ws")
            job_id = await db.create_indexing_job(cid)
            await db.update_indexing_progress(job_id, 50, 200)
            row = await db.get_configuration(cid, "ws")
            self.assertEqual((row["uploaded_by"], row["job_status"], row["job_documents_processed"]),
                             ("ivanov", "pending", 50))
            self.assertIsNone(await db.get_configuration(cid, "other-workspace"))
            await db.update_configuration_indexed(cid, 10, "team_ws", 100)
            self.assertIsNotNone((await db.get_configuration(cid, "ws"))["indexed_at"])
            await db.mark_configuration_unindexed(cid)  # коллекция пересоздана под другую модель
            row = await db.get_configuration(cid, "ws")
            self.assertEqual((row["indexed_at"], row["objects_count"]), (None, None))
            await db.delete_configuration_rows(cid)
            self.assertIsNone(await db.get_job(job_id), "задача удалена каскадом")
        finally:
            await db.close()


if __name__ == "__main__":
    unittest.main()
