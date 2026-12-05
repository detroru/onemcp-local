"""Тесты MCP endpoint на SDK (mcp_server/mcp_app.py) через реальный ASGI-стек, без БД.

Проверяется: авторизация AUTH_MODE=token (простой 401 без ссылок на OAuth), режим none,
Host/Origin (DNS rebinding), клиенты ревизий 2025 (initialize) и 2026-07-28 (stateless).

Запуск из python-services: python -m unittest tests.test_mcp_app
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import httpx
    from mcp_server import mcp_app
    from common.auth import AuthConfig, parse_access_tokens, resolve_client_ip
    from common.workspace import WORKSPACE_ID
except ImportError:  # нет зависимостей mcp_server (mcp, asyncpg, fastapi, ...)
    mcp_app = None

TOKEN_IVANOV = "a" * 64
TOKEN_PETROV = "b" * 64


class FakeToolsProtocol:
    def __init__(self):
        self.calls = []

    async def handle_tools_call(self, params, team_id):
        self.calls.append((params, team_id))
        return {"content": [{"type": "text", "text": f"ok:{params['name']}", "uri": None, "mimeType": None}],
                "isError": False}


class FakeResourcesProtocol:
    async def handle_resources_list(self, params, team_id):
        return {"resources": [{"uri": "onemcp://bsp-docs/latest", "name": "BSP", "description": None,
                               "mimeType": "text/markdown"}], "nextCursor": None}

    async def handle_resources_read(self, params, team_id):
        return {"contents": [{"uri": params["uri"], "mimeType": "text/markdown", "text": "# BSP"}]}


def legacy_headers(token=None, version="2025-06-18", **extra):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "MCP-Protocol-Version": version}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    headers.update(extra)
    return headers


def modern_request(method, params=None, name=None, token=TOKEN_IVANOV):
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1.0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": meta}}
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method,
               "Authorization": f"Bearer {token}"}
    if name:
        headers["Mcp-Name"] = name
    return body, headers


def with_running_server(cls):
    """Каждый test_* выполняется внутри lifespan SDK (anyio требует вход/выход в одной задаче)."""
    import functools

    for attr, fn in list(vars(cls).items()):
        if attr.startswith("test_"):
            @functools.wraps(fn)
            async def wrapper(self, _fn=fn):
                async with mcp_app.mcp_server.session_manager.run():
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                                 base_url="http://localhost:8002") as client:
                        self.client = client
                        await _fn(self)
            setattr(cls, attr, wrapper)
    return cls


@unittest.skipIf(mcp_app is None, "зависимости mcp_server не установлены")
@with_running_server
class MCPEndpointTest(unittest.IsolatedAsyncioTestCase):
    """AUTH_MODE=token с двумя токенами."""

    def setUp(self):
        self.tools = FakeToolsProtocol()
        mcp_app.deps_holder.set(mcp_app.MCPDeps(
            tools_protocol=self.tools, resources_protocol=FakeResourcesProtocol()))
        auth_config = AuthConfig(mode="token", token_hashes=parse_access_tokens(
            f"ivanov:{TOKEN_IVANOV},petrov:{TOKEN_PETROV}"))
        self.app = mcp_app.build_mcp_app(auth_config)

    async def post(self, body, headers):
        return await self.client.post("/mcp", json=body, headers=headers)

    # --- авторизация -----------------------------------------------------

    async def test_no_token_returns_plain_401(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, legacy_headers())
        self.assertEqual(r.status_code, 401)
        # Никаких ссылок на OAuth-метаданные: клиент не должен уходить в OAuth-авторизацию
        self.assertEqual(r.headers["www-authenticate"], "Bearer")
        self.assertNotIn("resource_metadata", r.headers["www-authenticate"])

    async def test_wrong_token_returns_401(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, legacy_headers("c" * 64))
        self.assertEqual(r.status_code, 401)

    async def test_wrong_scheme_returns_401(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            legacy_headers(None, Authorization=f"Basic {TOKEN_IVANOV}"))
        self.assertEqual(r.status_code, 401)

    async def test_token_in_query_string_not_accepted(self):
        r = await self.client.post(f"/mcp?token={TOKEN_IVANOV}",
                                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                   headers=legacy_headers())
        self.assertEqual(r.status_code, 401)

    async def test_valid_token_returns_200(self):
        for token in (TOKEN_IVANOV, TOKEN_PETROV):
            r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, legacy_headers(token))
            self.assertEqual(r.status_code, 200, r.text)

    async def test_no_oauth_metadata_routes(self):
        r = await self.client.get("/.well-known/oauth-protected-resource/mcp",
                                  headers={"Authorization": f"Bearer {TOKEN_IVANOV}"})
        self.assertEqual(r.status_code, 404)

    async def test_request_logged_with_token_name(self):
        with self.assertLogs("mcp_server.mcp_app", level="INFO") as logs:
            await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "list_configurations", "arguments": {}}},
                            legacy_headers(TOKEN_PETROV))
        text = "\n".join(logs.output)
        self.assertIn("token=petrov", text)
        self.assertNotIn(TOKEN_PETROV, text)
        self.assertIn("tool=list_configurations", text)

    # --- Host / Origin -----------------------------------------------------

    async def test_foreign_origin_rejected_with_403(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            legacy_headers(TOKEN_IVANOV, Origin="https://evil.example"))
        self.assertEqual(r.status_code, 403)

    async def test_foreign_host_rejected(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            legacy_headers(TOKEN_IVANOV, Host="evil.example"))
        self.assertEqual(r.status_code, 421)

    # --- клиенты эпохи 2025 (initialize-handshake) ---------------------------

    async def test_legacy_initialize(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "cursor", "version": "1"}}}, legacy_headers(TOKEN_IVANOV))
        self.assertEqual(r.status_code, 200, r.text)
        result = r.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("resources", result["capabilities"])
        self.assertNotIn("mcp-session-id", r.headers)  # stateless

    async def test_old_client_tools_list_without_initialize(self):
        """Клиент шлёт tools/list сразу, с версией 2024-11-05 и без initialize."""
        r = await self.post({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
                            legacy_headers(TOKEN_IVANOV, version="2024-11-05", Accept="application/json"))
        self.assertEqual(r.status_code, 200, r.text)
        names = {t["name"] for t in r.json()["result"]["tools"]}
        self.assertGreaterEqual(len(names), 20)
        self.assertIn("search_metadata", names)

    async def test_legacy_notification_accepted(self):
        r = await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                            legacy_headers(TOKEN_IVANOV))
        self.assertEqual(r.status_code, 202)

    async def test_tool_call_uses_workspace_id(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "list_configurations", "arguments": {}}},
                            legacy_headers(TOKEN_IVANOV))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["result"]["content"][0]["text"], "ok:list_configurations")
        self.assertEqual(self.tools.calls[0][1], WORKSPACE_ID)

    async def test_resources(self):
        r = await self.post({"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
                            legacy_headers(TOKEN_IVANOV))
        self.assertEqual(r.json()["result"]["resources"][0]["uri"], "onemcp://bsp-docs/latest")
        r = await self.post({"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                             "params": {"uri": "onemcp://bsp-docs/latest"}}, legacy_headers(TOKEN_IVANOV))
        self.assertEqual(r.json()["result"]["contents"][0]["text"], "# BSP")

    # --- клиенты ревизии 2026-07-28 (stateless, без initialize) -------------

    async def test_modern_tools_list_and_call(self):
        body, headers = modern_request("tools/list")
        r = await self.post(body, headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("search_metadata", {t["name"] for t in r.json()["result"]["tools"]})

        body, headers = modern_request("tools/call", {"name": "list_configurations", "arguments": {}},
                                       name="list_configurations")
        r = await self.post(body, headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["result"]["content"][0]["text"], "ok:list_configurations")

    async def test_modern_without_token_401(self):
        body, headers = modern_request("tools/list")
        del headers["Authorization"]
        r = await self.post(body, headers)
        self.assertEqual(r.status_code, 401)

    async def test_modern_get_not_allowed(self):
        r = await self.client.get("/mcp", headers={"Authorization": f"Bearer {TOKEN_IVANOV}",
                                                   "MCP-Protocol-Version": "2026-07-28",
                                                   "Accept": "text/event-stream"})
        self.assertEqual(r.status_code, 405)


@unittest.skipIf(mcp_app is None, "зависимости mcp_server не установлены")
@with_running_server
class MCPEndpointNoAuthTest(unittest.IsolatedAsyncioTestCase):
    """AUTH_MODE=none: токен не нужен, Host/Origin проверяются по-прежнему."""

    def setUp(self):
        mcp_app.deps_holder.set(mcp_app.MCPDeps(
            tools_protocol=FakeToolsProtocol(), resources_protocol=FakeResourcesProtocol()))
        self.app = mcp_app.build_mcp_app(AuthConfig(mode="none"))

    async def test_no_token_ok(self):
        r = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                   headers=legacy_headers())
        self.assertEqual(r.status_code, 200, r.text)

    async def test_foreign_origin_rejected(self):
        r = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                   headers=legacy_headers(Origin="https://evil.example"))
        self.assertEqual(r.status_code, 403)


@unittest.skipIf(mcp_app is None, "зависимости mcp_server не установлены")
class ResolveClientIPTest(unittest.TestCase):
    def test_untrusted_peer_ignores_header(self):
        self.assertEqual(resolve_client_ip("8.8.8.8", "1.2.3.4"), "8.8.8.8")

    def test_trusted_peer_takes_rightmost(self):
        self.assertEqual(resolve_client_ip("172.18.0.5", "1.1.1.1, 9.9.9.9"), "9.9.9.9")

    def test_trusted_peer_without_header(self):
        self.assertEqual(resolve_client_ip("172.18.0.5", None), "172.18.0.5")

    def test_skips_trusted_proxies_on_the_right(self):
        # Ближайший прокси мог дописать собственный адрес после реального клиента
        self.assertEqual(resolve_client_ip("172.18.0.5", "6.6.6.6, 9.9.9.9, 172.18.0.2"), "9.9.9.9")

    def test_all_internal_chain(self):
        self.assertEqual(resolve_client_ip("172.18.0.5", "192.168.65.1, 172.18.0.2"), "192.168.65.1")

    def test_garbage_header(self):
        self.assertEqual(resolve_client_ip("172.18.0.5", "unknown"), "172.18.0.5")


if __name__ == "__main__":
    unittest.main()
