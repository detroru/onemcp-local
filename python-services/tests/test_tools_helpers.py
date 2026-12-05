"""Тесты чистых хелперов mcp_server.tools (без БД и сети).

Запуск из python-services: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from mcp_server import tools
except ImportError as e:  # нет зависимостей mcp_server (asyncpg, httpx, ...)
    tools = None


@unittest.skipIf(tools is None, "зависимости mcp_server не установлены")
class ToolsHelpersTest(unittest.TestCase):
    def test_normalize_object_type(self):
        self.assertEqual(tools.normalize_object_type("Справочник"), "Справочники")
        self.assertEqual(tools.normalize_object_type("Справочники"), "Справочники")
        self.assertEqual(tools.normalize_object_type("Задача.Т"), "Задачи")
        self.assertEqual(tools.normalize_object_type(""), "")
        self.assertEqual(tools.normalize_object_type(None), "")

    def test_full_name_forms(self):
        self.assertEqual(tools.normalize_object_full_name("Интерфейс.ETL"), "Интерфейсы.ETL")
        self.assertEqual(tools.singular_object_full_name("Справочники.Н"), "Справочник.Н")
        self.assertEqual(tools.singular_object_full_name("Неизвестное.Н"), "Неизвестное.Н")

    def test_mentions_name_respects_identifier_boundary(self):
        names = ["Справочники.Номенклатура", "СправочникСсылка.Номенклатура"]
        self.assertFalse(tools._mentions_name("СправочникСсылка.НоменклатураГрупп", names))
        self.assertTrue(tools._mentions_name("Строка, СправочникСсылка.Номенклатура", names))
        self.assertFalse(tools._mentions_name("ОпределяемыйТип.Owner2", ["ОпределяемыйТип.Owner"]))

    def test_standard_attribute_context_types(self):
        code = tools._find_standard_attribute("Справочники.Номенклатура", "код")
        self.assertEqual(code["name"], "Код")
        parent = tools._find_standard_attribute("Справочники.Номенклатура", "Родитель")
        self.assertEqual(parent["type"], "СправочникСсылка.Номенклатура")
        ref = tools._find_standard_attribute("Документы.Заказ", "Ссылка")
        self.assertEqual(ref["type"], "ДокументСсылка.Заказ")
        self.assertIsNone(tools._find_standard_attribute("Справочники.Номенклатура", "Несуществует"))
        enum_ref = tools._find_standard_attribute("Перечисления.Х", "ссылка")
        self.assertEqual(enum_ref["type"], "ПеречислениеСсылка.Х")
        self.assertEqual(tools._find_standard_attribute("Перечисления.Х", "Порядок")["type"], "Число")
        self.assertIsNone(tools._find_standard_attribute("Перечисления.Х", "Код"))


if __name__ == "__main__":
    unittest.main()
