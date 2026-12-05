"""Тесты mcp_server/protocol/resources.py (без БД).

Ресурсов конфигураций команды нет: метаданные конфигурации отдаются инструментами,
а как MCP-вложение они не помещаются в контекст модели.

Запуск из python-services: python -m unittest tests.test_resources_protocol
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from mcp_server.protocol.resources import ResourcesProtocol
    from mcp_server.resources import ConfigMetadataResource
except ImportError:  # нет зависимостей mcp_server
    ResourcesProtocol = None


@unittest.skipIf(ResourcesProtocol is None, "зависимости mcp_server не установлены")
class ResourcesProtocolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.protocol = ResourcesProtocol(mcp_resources=None)

    async def test_list_contains_only_documentation(self):
        result = await self.protocol.handle_resources_list({}, "team-1")
        uris = [r["uri"] for r in result["resources"]]
        self.assertEqual(
            uris,
            ["onemcp://platform-docs/8.3.24", "onemcp://platform-docs/8.3.25", "onemcp://bsp-docs/latest"],
        )

    async def test_config_resource_uri_is_unknown(self):
        with self.assertRaisesRegex(ValueError, "Unknown resource URI"):
            await self.protocol.handle_resources_read({"uri": "onemcp://config/БП/metadata"}, "team-1")


@unittest.skipIf(ResourcesProtocol is None, "зависимости mcp_server не установлены")
class ConfigMetadataResourceTest(unittest.TestCase):
    def test_no_fake_subsystems_field(self):
        data = ConfigMetadataResource(config_name="БП", objects_by_type={}, total_objects=1).model_dump()
        self.assertNotIn("subsystems", data)


if __name__ == "__main__":
    unittest.main()
