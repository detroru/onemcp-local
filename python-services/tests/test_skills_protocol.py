"""Тесты расширения Skills over MCP (mcp_server/protocol/skills.py, регистрация в mcp_app.py), без БД.

Запуск из python-services: python -m unittest tests.test_skills_protocol
"""
import hashlib
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import httpx
    from mcp.shared.exceptions import MCPError
    from mcp_types.jsonrpc import INVALID_PARAMS
    from mcp_server import mcp_app
    from mcp_server import skills_catalog
    from mcp_server.protocol.resources import ResourcesProtocol
    from mcp_server.protocol import skills as sk
    from common.auth import AuthConfig, parse_access_tokens
    from tests.test_mcp_app import (
        FakeToolsProtocol, TOKEN_IVANOV, legacy_headers, modern_request, with_running_server)
except ImportError:  # нет зависимостей mcp_server (mcp, asyncpg, fastapi, ...)
    mcp_app = None

SKILLS = ["collect-bsp-and-patterns", "write-1c-code"]
URL = "http://onemcp.example:8080"
EXT = "io.modelcontextprotocol/skills"


def skill_md_uri(name):
    return f"skill://onemcp/{name}/SKILL.md"


@unittest.skipIf(mcp_app is None, "зависимости mcp_server не установлены")
class SkillsProtocolTest(unittest.TestCase):
    def setUp(self):
        self.protocol = sk.SkillsProtocol()

    def test_list_exact_skills(self):
        result = self.protocol.list_skills()
        self.assertEqual([s.uri for s in result.skills], [skill_md_uri(n) for n in SKILLS])
        self.assertIsNone(result.next_cursor)
        for skill in result.skills:
            sk.Skill.model_validate(skill.model_dump())  # манифест проходит проверки SEP-2640

    def test_list_rejects_cursor(self):
        with self.assertRaises(MCPError) as cm:
            self.protocol.list_skills(sk.ListSkillsParams(cursor="x"))
        self.assertEqual(cm.exception.error.code, INVALID_PARAMS)

    def test_get_by_uri(self):
        for name in SKILLS:
            result = self.protocol.get_skill(sk.GetSkillParams(uri=skill_md_uri(name)))
            self.assertEqual(result.skill.uri, skill_md_uri(name))
            self.assertEqual(result.skill.frontmatter["name"], name)
            uris = [r.uri for r in result.skill.resources]
            self.assertEqual(uris[0], skill_md_uri(name))
            self.assertEqual(uris, [f"skill://onemcp/{name}/{rel}" for rel in skills_catalog.list_skill_files(name)])

    def test_get_invalid(self):
        for uri in ("skill://onemcp/unknown-skill/SKILL.md",                       # нет такого навыка
                    "skill://onemcp/write-1c-code/references/x.md",                # не SKILL.md
                    "skill://onemcp/write-1c-code/",
                    "skill://other/write-1c-code/SKILL.md",                        # чужой authority
                    "skill://onemcp/a/b/write-1c-code/SKILL.md",                   # вложенный префикс
                    "write-1c-code"):
            with self.subTest(uri=uri):
                with self.assertRaises(MCPError) as cm:
                    self.protocol.get_skill(sk.GetSkillParams(uri=uri))
                self.assertEqual(cm.exception.error.code, INVALID_PARAMS)

    def test_read_matches_manifest_with_and_without_url(self):
        for env_url in (URL, ""):
            with self.subTest(public_web_url=env_url), mock.patch.dict(os.environ, {"PUBLIC_WEB_URL": env_url}):
                for name in SKILLS:
                    manifest = self.protocol.get_skill(sk.GetSkillParams(uri=skill_md_uri(name))).skill
                    for resource in manifest.resources:
                        text, _ = self.protocol.read_file(resource.uri)
                        data = text.encode("utf-8")
                        self.assertEqual(resource.size, len(data))
                        self.assertEqual(resource.digest, "sha256:" + hashlib.sha256(data).hexdigest())

    def test_read_substitutes_url(self):
        uri = skill_md_uri("collect-bsp-and-patterns")
        with mock.patch.dict(os.environ, {"PUBLIC_WEB_URL": URL}):
            text, mime = self.protocol.read_file(uri)
            frontmatter = self.protocol.get_skill(sk.GetSkillParams(uri=uri)).skill.frontmatter
        self.assertIn(URL + "/collector/onemcp_collect.py", text)
        self.assertEqual(mime, "text/markdown")
        self.assertEqual(frontmatter["name"], "collect-bsp-and-patterns")

    def test_read_reference_file(self):
        text, mime = self.protocol.read_file("skill://onemcp/collect-bsp-and-patterns/references/code_patterns_format.md")
        self.assertIn("code_patterns.json", text)
        self.assertEqual(mime, "text/markdown")

    def test_read_failures(self):
        for uri in ("skill://onemcp/collect-bsp-and-patterns/../../tools.py",
                    "skill://onemcp/collect-bsp-and-patterns/%2e%2e/%2e%2e/tools.py",
                    "skill://onemcp/collect-bsp-and-patterns/references/../../../tools.py",
                    "skill://onemcp/collect-bsp-and-patterns//etc/passwd",
                    "skill://onemcp/collect-bsp-and-patterns/references",
                    "skill://onemcp/collect-bsp-and-patterns/references/",
                    "skill://onemcp/collect-bsp-and-patterns/нет.md",
                    "skill://onemcp/unknown/SKILL.md",
                    "skill://onemcp/SKILL.md",
                    "skill://onemcp/",
                    "skill://other/collect-bsp-and-patterns/SKILL.md",
                    "skill://onemcp/collect-bsp-and-patterns/SKILL.md?x=1"):
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    self.protocol.read_file(uri)

    def test_non_text_mime(self):
        self.assertEqual(sk._mime_type("a/b.py"), "text/plain")
        self.assertEqual(sk._mime_type("a/B.MD"), "text/markdown")

    def test_ds_store_never_in_manifest(self):
        path = skills_catalog.SKILLS_DIR / "write-1c-code" / ".DS_Store"
        path.write_bytes(b"junk")
        try:
            result = self.protocol.get_skill(sk.GetSkillParams(uri=skill_md_uri("write-1c-code")))
            self.assertFalse(any(".DS_Store" in r.uri for r in result.skill.resources))
            with self.assertRaises(ValueError):
                self.protocol.read_file("skill://onemcp/write-1c-code/.DS_Store")
        finally:
            path.unlink()


@unittest.skipIf(mcp_app is None, "зависимости mcp_server не установлены")
@with_running_server
class SkillsEndToEndTest(unittest.IsolatedAsyncioTestCase):
    """Настоящее ASGI-приложение, AUTH_MODE=token; ресурсы — настоящий ResourcesProtocol."""

    def setUp(self):
        mcp_app.deps_holder.set(mcp_app.MCPDeps(
            tools_protocol=FakeToolsProtocol(), resources_protocol=ResourcesProtocol(mcp_resources=None)))
        auth_config = AuthConfig(mode="token", token_hashes=parse_access_tokens(f"ivanov:{TOKEN_IVANOV}"))
        self.app = mcp_app.build_mcp_app(auth_config)

    async def modern(self, method, params=None, name=None, status=200):
        body, headers = modern_request(method, params, name=name)
        r = await self.client.post("/mcp", json=body, headers=headers)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def legacy(self, method, params=None, version="2025-06-18"):
        r = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                 "params": params or {}},
                                   headers=legacy_headers(TOKEN_IVANOV, version=version))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def test_discover_declares_extension_and_resources(self):
        capabilities = (await self.modern("server/discover"))["result"]["capabilities"]
        self.assertEqual(capabilities["extensions"][EXT], {})
        self.assertIn("resources", capabilities)

    async def test_legacy_initialize_keeps_resources_capability(self):
        # SDK 2.3.0: поле capabilities.extensions есть только в схеме 2026-07-28, в ответе initialize
        # (ревизии 2024-2025) его вырезает сам SDK, поэтому здесь проверяется лишь resources;
        # методы skills/* при этом работают и на старых соединениях (test_legacy_skills_*).
        result = (await self.legacy("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "cursor", "version": "1"}}, version="2025-11-25"))["result"]
        self.assertIn("resources", result["capabilities"])

    async def test_modern_skills_list_and_get(self):
        result = (await self.modern("skills/list"))["result"]
        self.assertEqual([s["uri"] for s in result["skills"]], [skill_md_uri(n) for n in SKILLS])
        self.assertNotIn("nextCursor", result)
        self.assertEqual(result["cacheScope"], "private")
        self.assertIn("ttlMs", result)
        skill = result["skills"][1]
        self.assertEqual(skill["frontmatter"]["name"], "write-1c-code")
        self.assertEqual(set(skill["resources"][0]), {"uri", "digest", "size"})

        got = (await self.modern("skills/get", {"uri": skill["uri"]}))["result"]
        self.assertEqual(got["skill"], skill)

    async def test_legacy_skills_have_no_cache_fields(self):
        for method, params in (("skills/list", {}), ("skills/get", {"uri": skill_md_uri("write-1c-code")})):
            with self.subTest(method=method):
                result = (await self.legacy(method, params))["result"]
                self.assertNotIn("ttlMs", result)
                self.assertNotIn("cacheScope", result)
                self.assertIn("skills" if method == "skills/list" else "skill", result)

    async def test_get_unknown_is_invalid_params(self):
        for uri in ("skill://onemcp/unknown/SKILL.md", "skill://onemcp/write-1c-code/references/x.md"):
            with self.subTest(uri=uri):
                answer = await self.modern("skills/get", {"uri": uri}, status=400)
                self.assertEqual(answer["error"]["code"], INVALID_PARAMS)

    async def test_list_with_cursor_is_invalid_params(self):
        answer = await self.modern("skills/list", {"cursor": "abc"}, status=400)
        self.assertEqual(answer["error"]["code"], INVALID_PARAMS)

    async def test_resources_read_matches_manifest(self):
        with mock.patch.dict(os.environ, {"PUBLIC_WEB_URL": URL}):
            listing = (await self.modern("skills/list"))["result"]
            for skill in listing["skills"]:
                for resource in skill["resources"]:
                    answer = await self.modern("resources/read", {"uri": resource["uri"]}, name=resource["uri"])
                    content = answer["result"]["contents"][0]
                    self.assertEqual(content["uri"], resource["uri"])
                    data = content["text"].encode("utf-8")
                    self.assertEqual(len(data), resource["size"])
                    self.assertEqual("sha256:" + hashlib.sha256(data).hexdigest(), resource["digest"])
                    self.assertEqual(content["mimeType"], "text/markdown")

    async def test_resources_read_legacy_and_traversal(self):
        answer = await self.legacy("resources/read", {"uri": skill_md_uri("write-1c-code")})
        self.assertIn("write-1c-code", answer["result"]["contents"][0]["text"])
        uri = "skill://onemcp/collect-bsp-and-patterns/../../tools.py"
        body, headers = modern_request("resources/read", {"uri": uri}, name=uri)
        r = await self.client.post("/mcp", json=body, headers=headers)
        self.assertIn("error", r.json())

    async def test_resources_list_has_no_skills(self):
        for answer in (await self.modern("resources/list"), await self.legacy("resources/list")):
            uris = [r["uri"] for r in answer["result"]["resources"]]
            self.assertTrue(uris)
            self.assertFalse([u for u in uris if u.startswith("skill://")])

    async def test_no_token_401(self):
        for method, params in (("skills/list", {}), ("skills/get", {"uri": skill_md_uri("write-1c-code")}),
                               ("resources/read", {"uri": skill_md_uri("write-1c-code")})):
            with self.subTest(method=method):
                body, headers = modern_request(method, params)
                del headers["Authorization"]
                r = await self.client.post("/mcp", json=body, headers=headers)
                self.assertEqual(r.status_code, 401)
                r = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                         "params": params}, headers=legacy_headers())
                self.assertEqual(r.status_code, 401)

    async def test_skills_requests_logged_with_token_name(self):
        with self.assertLogs("mcp_server.mcp_app", level="INFO") as logs:
            await self.modern("skills/list")
            await self.modern("skills/get", {"uri": skill_md_uri("write-1c-code")})
        text = "\n".join(logs.output)
        self.assertIn("MCP skills/list: token=ivanov", text)
        self.assertIn("MCP skills/get: token=ivanov", text)


if __name__ == "__main__":
    unittest.main()
