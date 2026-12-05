"""Тесты разбора параметров и значений перечислений справки платформы.

HTML синтетический: смоделирован по разметке shcntx (rubric-дивы параметров с телом
в голых текстовых узлах), реальный .hbk здесь не используется.
Запуск из python-services: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from bs4 import BeautifulSoup
    from platform_docs.html_parser import HTMLParser
    from platform_docs.doc_models import Documentation, DocumentType
except ImportError as e:  # bs4 не установлен в окружении
    BeautifulSoup = None
    _IMPORT_ERROR = str(e)


PARAMS_HTML = """
<html><body>
<p class="V8SH_title">Сообщить</p>
<div class="V8SH_chapter">Вариант синтаксиса: Сообщить(&lt;Текст сообщения&gt;, &lt;Статус&gt;) с параметрами</div>
<div class="V8SH_chapter">Параметры:</div>
<div class="V8SH_rubric">&lt;Текст сообщения&gt; (обязательный)</div>
Тип: <a href="def_String">Строка</a>.<br>Текст сообщения.<br>
<div class="V8SH_rubric">&lt;Статус&gt; (необязательный)</div>
Тип: <a href="def_Status">СтатусСообщения</a>.<br>Статус сообщения.<br>
<div class="V8SH_chapter">Описание:</div>
Выводит сообщение.
</body></html>
"""

ENUM_HTML = """
<html><body>
<div class="V8SH_chapter">Значения:</div>
<a href="x">Равно</a><br><a href="y">НеРавно</a><br>
<div class="V8SH_chapter">Описание:</div>
</body></html>
"""


@unittest.skipIf(BeautifulSoup is None, "bs4 не установлен")
class HtmlParserTest(unittest.TestCase):
    def setUp(self):
        self.parser = HTMLParser()

    def _doc(self):
        return Documentation(id="t", type=DocumentType.GLOBAL_PROCEDURE, name="t")

    def test_find_section_prefers_exact_header(self):
        soup = BeautifulSoup(PARAMS_HTML, "html.parser")
        header = self.parser._find_section(soup, ["параметр", "parameter"])
        self.assertEqual(header.get_text(strip=True), "Параметры:")

    def test_parameters_collected_across_rubric_groups(self):
        soup = BeautifulSoup(PARAMS_HTML, "html.parser")
        doc = self._doc()
        self.parser._extract_parameters(soup, doc)
        self.assertEqual([p.name for p in doc.parameters], ["Текст сообщения", "Статус"])
        self.assertTrue(doc.parameters[0].required)
        self.assertFalse(doc.parameters[1].required)
        self.assertEqual(doc.parameters[0].type, "Строка")
        self.assertEqual(doc.parameters[1].type, "СтатусСообщения")
        self.assertIn("Текст сообщения.", doc.parameters[0].description)

    def test_enum_values_from_bare_links(self):
        soup = BeautifulSoup(ENUM_HTML, "html.parser")
        doc = self._doc()
        self.parser._extract_enumeration_values(soup, doc)
        self.assertEqual([v.name for v in doc.enum_values], ["Равно", "НеРавно"])


if __name__ == "__main__":
    unittest.main()
