"""Тесты связей через ОпределяемыеТипы, реквизитов ТЧ и разбора блока «Тип:».

Запуск из python-services: python -m unittest discover -s tests
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parsers.config_parser import (  # noqa: E402
    ReferenceExtractor,
    RelationBuilder,
    TextToJSONConverter,
    JSONMetadataParser,
    EncodingType,
)
from parsers.metadata import MetadataObject, Attribute, TabularSection, NAME_PATTERN  # noqa: E402

import re  # noqa: E402


def attr(name, type_description):
    return Attribute(name=name, type_description=type_description)


def defined_type(name, composition):
    return MetadataObject(
        object_type="ОпределяемыеТипы", name=name,
        full_name=f"ОпределяемыеТипы.{name}", type_composition=composition,
    )


class NamePatternTest(unittest.TestCase):
    def test_yo_in_names(self):
        self.assertTrue(re.match(NAME_PATTERN, "ЗачётАванса"))
        self.assertTrue(re.match(NAME_PATTERN, "Ёлка"))
        self.assertFalse(re.match(NAME_PATTERN, "Имя с пробелом"))


class UnknownObjectTypeTest(unittest.TestCase):
    def test_unknown_type_does_not_fail(self):
        obj = MetadataObject(object_type="НовыйТип1С", name="Х", full_name="НовыйТип1С.Х")
        self.assertEqual(obj.object_type, "НовыйТип1С")

    def test_migration_pattern_accepts_types_and_rejects_garbage(self):
        pattern = r'^[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*$'
        for ok in ("Справочники", "HTTPСервисы", "ПакетыXDTO", "НовыйТип1С"):
            self.assertTrue(re.match(pattern, ok), ok)
        for bad in ("", "с пробелом", "Тип.Имя", "1Тип"):
            self.assertFalse(re.match(pattern, bad), bad)


class ReferenceExtractorTest(unittest.TestCase):
    def test_targets_are_plural(self):
        self.assertEqual(
            ReferenceExtractor.extract_referenced_objects("СправочникСсылка.Номенклатура, РегистрНакопления"),
            ["Справочники.Номенклатура"],
        )
        self.assertEqual(
            ReferenceExtractor.extract_referenced_objects("ДокументСсылка.Заказ"),
            ["Документы.Заказ"],
        )

    def test_extract_defined_types(self):
        self.assertEqual(
            ReferenceExtractor.extract_defined_types(["ОпределяемыйТип.A", "Строка", "ОпределяемыйТип.B"]),
            ["A", "B"],
        )


class DefinedTypeMapTest(unittest.TestCase):
    def test_nested_and_cycle(self):
        objs = [
            defined_type("A", ["СправочникСсылка.X", "ОпределяемыйТип.B"]),
            defined_type("B", ["ДокументСсылка.Y", "ОпределяемыйТип.A"]),  # цикл A<->B
            defined_type("C", ["ОпределяемыйТип.Missing"]),
        ]
        result = RelationBuilder.build_defined_type_map(objs)
        self.assertEqual(set(result["A"]), {"Справочники.X", "Документы.Y"})
        self.assertEqual(set(result["B"]), {"Справочники.X", "Документы.Y"})
        self.assertEqual(result["C"], [])


class BuildRelationsTest(unittest.TestCase):
    def test_tabular_section_attributes_and_dt_and_dedup(self):
        doc = MetadataObject(
            object_type="Документы", name="Заказ", full_name="Документы.Заказ",
            attributes={
                "Контрагент": attr("Контрагент", "СправочникСсылка.Контрагенты"),
                "Владелец": attr("Владелец", "ОпределяемыйТип.Owner"),
            },
            tabular_sections={
                "Товары": TabularSection(name="Товары", attributes={
                    "Номенклатура": attr("Номенклатура", "СправочникСсылка.Номенклатура"),
                    # дубль прямой связи через DT — должен схлопнуться
                    "Контрагент2": attr("Контрагент2", "ОпределяемыйТип.Owner"),
                }),
            },
        )
        dt = defined_type("Owner", ["СправочникСсылка.Контрагенты", "СправочникСсылка.Организации"])
        rels = RelationBuilder.build_relations([doc, dt])
        pairs = {(r.source_object, r.target_object): r.description for r in rels}
        self.assertIn(("Документы.Заказ", "Справочники.Номенклатура"), pairs)  # реквизит ТЧ
        self.assertIn(("Документы.Заказ", "Справочники.Организации"), pairs)   # через DT
        self.assertEqual(len([k for k in pairs if k[1] == "Справочники.Контрагенты"]), 1)
        # приоритет прямой связи над связью через DT
        self.assertEqual(pairs[("Документы.Заказ", "Справочники.Контрагенты")], "Реквизит Контрагент")


class BaseObjectTypeBlockTest(unittest.TestCase):
    LINES = [
        '- ОпределяемыеТипы.Owner\n',
        '\tСиноним: "Владелец"\n',
        '\tТип:\n',
        '\t\t"СправочникСсылка.Контрагенты,"\n',
        '\t\t"СправочникСсылка.Организации"\n',
        '\tКомментарий: ""\n',
        '- ОпределяемыеТипы.Next\n',
    ]

    def test_composition(self):
        self.assertEqual(
            TextToJSONConverter.parse_base_object_type_block(self.LINES, 1),
            ["СправочникСсылка.Контрагенты", "СправочникСсылка.Организации"],
        )

    def test_next_object_stops_search(self):
        lines = ['- ОпределяемыеТипы.A\n', '- ОпределяемыеТипы.B\n', '\tТип:\n', '\t\t"Строка"\n']
        self.assertEqual(TextToJSONConverter.parse_base_object_type_block(lines, 1), [])

    def test_split_respects_brackets(self):
        self.assertEqual(
            TextToJSONConverter._split_composite_type("Строка(10, Переменная), Число(15, 2)"),
            ["Строка(10, Переменная)", "Число(15, 2)"],
        )


class ConvertTextTest(unittest.TestCase):
    def test_defined_type_composition_and_junk_filtered(self):
        text = (
            '- ОпределяемыеТипы.Owner\n'
            '\tСиноним: "Владелец"\n'
            '\tТип:\n'
            '\t\t"СправочникСсылка.Контрагенты,"\n'
            '\t\t"СправочникСсылка.Организации"\n'
            '- Отключается запрос пароля в приложении 1С:Предприятие.\n'
            '- Справочники.Номенклатура\n'
            '\tСиноним: "Номенклатура"\n'
        )
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write(text)
            path = f.name
        try:
            structure = TextToJSONConverter.convert_text_to_json(path, EncodingType.UTF8)
        finally:
            os.unlink(path)
        self.assertEqual(
            structure["ОпределяемыеТипы.Owner"]["Тип"],
            ["СправочникСсылка.Контрагенты", "СправочникСсылка.Организации"],
        )
        self.assertEqual(
            sorted(structure), ["ОпределяемыеТипы.Owner", "Справочники.Номенклатура"]
        )
        translated = JSONMetadataParser.translate_keys(structure["ОпределяемыеТипы.Owner"])
        obj = JSONMetadataParser.parse_metadata_object("ОпределяемыеТипы.Owner", translated)
        self.assertEqual(
            obj.type_composition,
            ["СправочникСсылка.Контрагенты", "СправочникСсылка.Организации"],
        )


if __name__ == "__main__":
    unittest.main()
