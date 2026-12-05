"""Тесты сборщика справочника БСП и паттернов (collector/onemcp_collect.py), его раздачи сервером и
инструмента MCP collect_bsp_and_patterns.

Код 1С в фикстурах синтетический, создаётся во временном каталоге. Запуск из python-services:
python -m unittest tests.test_collector
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)
COLLECTOR_PATH = Path(PYTHON_SERVICES) / "collector" / "onemcp_collect.py"

_spec = importlib.util.spec_from_file_location("onemcp_collect", COLLECTOR_PATH)
collect = importlib.util.module_from_spec(_spec)
sys.modules["onemcp_collect"] = collect
_spec.loader.exec_module(collect)

try:
    import httpx
    from common.auth import AuthConfig
    from indexing_api import archive, main as api_main
    from indexing_api.code_patterns import CodePatternsFormatError, parse_code_patterns
    from mcp_server import tools as mcp_tools
    from mcp_server.protocol.tools import ToolsProtocol, _build_tools
except ImportError:  # нет зависимостей сервера
    api_main = None

BOM = "﻿"

OBJECT_MODULE = BOM + """
// Процедура ПередЗаписью(Отказ) - закомментирована и не должна считаться
#Область ОбработчикиСобытий

Процедура ОбработкаПроведения(Отказ, РежимПроведения)
	Запрос = Новый Запрос;
	Запрос.Текст = "ВЫБРАТЬ 1
	|// это часть запроса, а не комментарий
	|КонецПроцедуры";
	Результат = Запрос.Выполнить();
	Если Результат.Пустой() Тогда
		Отказ = Истина;
	КонецЕсли;
	Движения.Записать();
КонецПроцедуры

Процедура ПередЗаписью(Отказ, РежимЗаписи, РежимПроведения) Экспорт
	Если ПометкаУдаления Тогда
		Возврат;
	КонецЕсли;
	Сумма = 0;
	Для Каждого Строка Из Товары Цикл
		Сумма = Сумма + Строка.Сумма;
	КонецЦикла;
	СуммаДокумента = Сумма;
КонецПроцедуры

Процедура Коротышка()
	А = 1;
КонецПроцедуры

Процедура ПриЗаписи(Отказ)
	А = 1;
КонецПроцедуры

#КонецОбласти
"""

ENGLISH_OBJECT_MODULE = BOM + """
Procedure BeforeWrite(Cancel, WriteMode, PostingMode)
	If DeletionMark Then
		Return;
	EndIf;
	Total = 0;
	For Each Row In Items Do
		Total = Total + Row.Amount;
	EndDo;
	DocTotal = Total;
EndProcedure

Function Helper()
	Return 1;
EndFunction
"""

FORM_MODULE = BOM + """
&НаСервере
Процедура ПриСозданииНаСервере(Отказ, СтандартнаяОбработка)
	Если Параметры.Свойство("Ключ") Тогда
		Объект.Код = Параметры.Ключ;
	КонецЕсли;
	ЭтаФорма.Заголовок = "Тест";
	Элементы.Группа.Видимость = Ложь;
КонецПроцедуры

&НаКлиенте
Процедура ПриОткрытии(Отказ)
	ОбновитьДанные();
	ОбновитьИтоги();
	ОбновитьОтображение();
	ПоказатьОповещение();
	Закрыть();
КонецПроцедуры
"""

RECORD_SET_MODULE = BOM + """
Процедура ПередЗаписью(Отказ, Замещение)
	Для Каждого Запись Из ЭтотОбъект Цикл
		Запись.Период = ТекущаяДата();
	КонецЦикла;
	Если Количество() = 0 Тогда
		Возврат;
	КонецЕсли;
	Отказ = Ложь;
КонецПроцедуры
"""

COMMON_MODULE = BOM + """
Процедура ПриЗаписиДокумента(Источник, Отказ) Экспорт
	Если Источник.ПометкаУдаления Тогда
		Возврат;
	КонецЕсли;
	Результат = 1;
	Результат = Результат + 1;
	Результат = Результат + 2;
КонецПроцедуры

Процедура Служебная()
	А = 1;
КонецПроцедуры
"""

SUBSCRIPTION_XML = BOM + """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject><EventSubscription><Properties><Name>Х</Name>
<Event>OnWrite</Event><Handler>CommonModule.ОбщийМодуль1.ПриЗаписиДокумента</Handler>
</Properties></EventSubscription></MetaDataObject>"""

CONFIGURATION_XML = BOM + """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject><Configuration><Properties><Name>ТестоваяКонфигурация</Name><Version>1.2.3</Version>
</Properties></Configuration></MetaDataObject>"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def make_export(root: Path) -> Path:
    write(root / "Configuration.xml", CONFIGURATION_XML)
    write(root / "CommonModules/ОбщийМодуль1/Ext/Module.bsl", COMMON_MODULE)
    write(root / "CommonModules/ОбщийМодуль2/Ext/Module.bsl", BOM + "Процедура П()\nКонецПроцедуры\n")
    write(root / "Documents/Док1/Ext/ObjectModule.bsl", OBJECT_MODULE)
    write(root / "Documents/Док2/Ext/ObjectModule.bsl", OBJECT_MODULE)
    write(root / "Catalogs/Спр1/Ext/ObjectModule.bsl", ENGLISH_OBJECT_MODULE)
    write(root / "Catalogs/Спр1/Forms/ФормаЭлемента/Ext/Form/Module.bsl", FORM_MODULE)
    write(root / "InformationRegisters/Рег1/Ext/RecordSetModule.bsl", RECORD_SET_MODULE)
    write(root / "EventSubscriptions/Х.xml", SUBSCRIPTION_XML)
    # расширения не входят в конфигурацию
    write(root / "Extensions/Расш/Documents/Док9/Ext/ObjectModule.bsl", OBJECT_MODULE)
    return root


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = collect.main(list(argv))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class ParseProceduresTest(unittest.TestCase):
    def test_comments_and_strings_are_not_code(self):
        procs = collect.parse_procedures(OBJECT_MODULE)
        self.assertEqual([p["name"] for p in procs], ["ОбработкаПроведения", "ПередЗаписью", "Коротышка", "ПриЗаписи"])

    def test_export_params_and_line_count(self):
        procs = {p["name"]: p for p in collect.parse_procedures(OBJECT_MODULE)}
        before = procs["ПередЗаписью"]
        self.assertTrue(before["export"])
        self.assertEqual(before["params"], "Отказ, РежимЗаписи, РежимПроведения")
        self.assertFalse(procs["ОбработкаПроведения"]["export"])
        self.assertEqual(before["lines"], 8)
        self.assertTrue(before["code"].startswith("Процедура ПередЗаписью"))
        self.assertTrue(before["code"].endswith("КонецПроцедуры"))

    def test_english_syntax_and_functions(self):
        procs = collect.parse_procedures(ENGLISH_OBJECT_MODULE)
        self.assertEqual([(p["kind"], p["name"]) for p in procs], [("procedure", "BeforeWrite"), ("function", "Helper")])

    def test_directives(self):
        procs = collect.parse_procedures(FORM_MODULE)
        self.assertEqual(procs[0]["directives"], ["&НаСервере"])
        self.assertEqual(procs[1]["directives"], ["&НаКлиенте"])

    def test_multiline_parameters(self):
        procs = collect.parse_procedures("Процедура П(А,\n\tБ = \"x)\") Экспорт\n\tА = 1;\nКонецПроцедуры\n")
        self.assertEqual(len(procs), 1)
        self.assertTrue(procs[0]["export"])


class ClassifyTest(unittest.TestCase):
    def locate(self, path):
        return collect.locate_module(path)

    def test_locate(self):
        self.assertEqual(self.locate("Documents/Д/Ext/ObjectModule.bsl").module_kind, "object")
        self.assertEqual(self.locate("Catalogs/С/Forms/Ф/Ext/Form/Module.bsl").module_kind, "form")
        self.assertEqual(self.locate("InformationRegisters/Р/Ext/RecordSetModule.bsl").module_kind, "record_set")
        self.assertEqual(self.locate("Constants/К/Ext/ValueManagerModule.bsl").module_kind, "value_manager")
        self.assertEqual(self.locate("Documents/Д/Commands/К/Ext/CommandModule.bsl").module_kind, "command")
        self.assertIsNone(self.locate("Extensions/Р/Documents/Д/Ext/ObjectModule.bsl"))
        self.assertIsNone(self.locate("DataProcessors/О/Ext/RecordSetModule.bsl"))

    def test_type_keys(self):
        cases = [
            ("Documents/Д/Ext/ObjectModule.bsl", "ОбработкаПроведения", "document_posting"),
            ("Documents/Д/Ext/ObjectModule.bsl", "Posting", "document_posting"),
            ("Catalogs/С/Ext/ObjectModule.bsl", "ПередЗаписью", "catalog_before_write"),
            ("Catalogs/С/Ext/ObjectModule.bsl", "BeforeWrite", "catalog_before_write"),
            ("InformationRegisters/Р/Ext/RecordSetModule.bsl", "ПередЗаписью", "register_record_set_before_write"),
            ("Catalogs/С/Forms/Ф/Ext/Form/Module.bsl", "ПриСозданииНаСервере", "form_on_create_at_server"),
            ("CommonForms/Ф/Ext/Form/Module.bsl", "OnOpen", "form_on_open"),
            ("Documents/Д/Ext/ManagerModule.bsl", "ОбработкаПолученияФормы", "document_manager_form_get_processing"),
            ("Reports/О/Ext/ObjectModule.bsl", "ПриКомпоновкеРезультата", "report_on_compose_result"),
        ]
        for path, name, expected in cases:
            with self.subTest(path=path, name=name):
                result = collect.classify(self.locate(path), name)
                self.assertEqual(result[0], expected)
                self.assertRegex(result[0], r"^[A-Za-z0-9_-]+$")

    def test_unclassified_and_wrong_kind(self):
        self.assertIsNone(collect.classify(self.locate("Documents/Д/Ext/ObjectModule.bsl"), "МояПроцедура"))
        # у обработки нет проведения и записи
        self.assertIsNone(collect.classify(self.locate("DataProcessors/О/Ext/ObjectModule.bsl"), "ОбработкаПроведения"))
        self.assertIsNone(collect.classify(self.locate("DataProcessors/О/Ext/ObjectModule.bsl"), "ПередЗаписью"))
        self.assertIsNone(collect.classify(self.locate("CommonModules/М/Ext/Module.bsl"), "ПередЗаписью"))


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = make_export(self.root / "src")
        self.out = self.root / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def index(self):
        return json.loads((self.out / "candidates" / "index.json").read_text(encoding="utf-8"))

    def test_zip_has_common_modules_and_configuration(self):
        code, out, err = run_cli("extract", "--src", str(self.src), "--out", str(self.out))
        self.assertEqual(code, 0, err)
        with zipfile.ZipFile(self.out / "bsp_common_modules.zip") as z:
            self.assertEqual(sorted(z.namelist()), [
                "CommonModules/ОбщийМодуль1/Ext/Module.bsl",
                "CommonModules/ОбщийМодуль2/Ext/Module.bsl",
                "Configuration.xml",
            ])
            self.assertEqual(z.read("CommonModules/ОбщийМодуль1/Ext/Module.bsl"), COMMON_MODULE.encode("utf-8"))
        self.assertIn("общих модулей в архиве: 2", out)

    @unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
    def test_zip_is_accepted_by_server_archive_code(self):
        run_cli("extract", "--src", str(self.src), "--out", str(self.out))
        zip_path = str(self.out / "bsp_common_modules.zip")
        self.assertEqual(archive.count_common_modules(zip_path), 2)
        dest = self.root / "dest"
        dest.mkdir()
        count, configuration = archive.extract_common_modules(zip_path, str(dest))
        self.assertEqual(count, 2)
        self.assertEqual(configuration, {"name": "ТестоваяКонфигурация", "version": "1.2.3"})

    def test_candidates_classification_and_index(self):
        code, out, err = run_cli("extract", "--src", str(self.src), "--out", str(self.out))
        self.assertEqual(code, 0, err)
        types = self.index()["types"]
        self.assertEqual(set(types), {
            "document_posting", "document_before_write", "catalog_before_write", "form_on_create_at_server",
            "form_on_open", "register_record_set_before_write", "subscription_on_write",
        })
        # Док1 и Док2 — по одной процедуре каждого типа; Extensions не считается
        self.assertEqual(types["document_posting"]["found"], 2)
        self.assertEqual(types["document_posting"]["module_type"], "ObjectModule")
        self.assertEqual(types["document_posting"]["module_path"], "Documents/<Имя>/Ext/ObjectModule.bsl")
        self.assertEqual(types["form_on_create_at_server"]["module_type"], "FormModule")
        self.assertEqual(types["form_on_create_at_server"]["module_path"],
                         "Catalogs/<Имя>/Forms/<Форма>/Ext/Form/Module.bsl")
        self.assertEqual(types["subscription_on_write"]["module_type"], "CommonModule")
        # короткие процедуры отброшены по размеру: ПриЗаписи из 1 строки не попала
        self.assertNotIn("document_on_write", types)
        md = (self.out / "candidates" / "document_posting.md").read_text(encoding="utf-8")
        self.assertIn("Процедура ОбработкаПроведения(Отказ, РежимПроведения)", md)
        self.assertIn("```bsl", md)
        self.assertNotIn("ПередЗаписью(Отказ)\n", md.split("```bsl")[1])   # закомментированное не попало
        self.assertIn("document_posting", out)

    def test_per_type_limit_and_one_per_module_first(self):
        run_cli("extract", "--src", str(self.src), "--out", str(self.out), "--per-type", "1")
        types = self.index()["types"]
        self.assertEqual(types["document_posting"]["found"], 2)
        self.assertEqual(types["document_posting"]["selected"], 1)
        md = (self.out / "candidates" / "document_posting.md").read_text(encoding="utf-8")
        self.assertEqual(md.count("## Пример "), 1)

    def test_size_limits(self):
        run_cli("extract", "--src", str(self.src), "--out", str(self.out), "--min-lines", "9", "--max-lines", "9")
        types = self.index()["types"]
        # ПередЗаписью — 8 строк кода, ОбработкаПроведения — 9: при 9..9 остаётся только проведение
        self.assertEqual(set(types), {"document_posting"})

    def test_rerun_removes_stale_types(self):
        run_cli("extract", "--src", str(self.src), "--out", str(self.out))
        self.assertTrue((self.out / "candidates" / "form_on_open.md").exists())
        run_cli("extract", "--src", str(self.src), "--out", str(self.out), "--min-lines", "9", "--max-lines", "9")
        self.assertFalse((self.out / "candidates" / "form_on_open.md").exists())

    def test_not_a_configuration_export(self):
        empty = self.root / "empty"
        empty.mkdir()
        code, out, err = run_cli("extract", "--src", str(empty), "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("не похож на XML-выгрузку", err)
        code, out, err = run_cli("extract", "--src", str(self.root / "нет"), "--out", str(self.out))
        self.assertEqual(code, 2)

    def test_no_common_modules_is_error(self):
        src = self.root / "src2"
        write(src / "Configuration.xml", CONFIGURATION_XML)
        write(src / "Documents/Д/Ext/ObjectModule.bsl", OBJECT_MODULE)
        code, out, err = run_cli("extract", "--src", str(src), "--out", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("нет CommonModules", err)


# ---------------------------------------------------------------------------
# validate: вердикты сборщика совпадают с parse_code_patterns сервера
# ---------------------------------------------------------------------------

def good_pattern(**overrides):
    pattern = {
        "title": "Проведение", "when_to_use": "При проведении", "skeleton": "Процедура А()\nКонецПроцедуры",
        "example": "Процедура Б()\nКонецПроцедуры", "key_points": ["а"], "common_mistakes": ["б"],
        "module_type": "ObjectModule", "module_path": "Documents/<Имя>/Ext/ObjectModule.bsl",
    }
    pattern.update(overrides)
    return pattern


def doc(patterns=None, metadata=None, **extra):
    data = {"metadata": {"total_patterns": 1} if metadata is None else metadata,
            "patterns": {"document_posting": good_pattern()} if patterns is None else patterns}
    data.update(extra)
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


VALIDATE_CASES = {
    "ok": doc(),
    "ok_bom": BOM.encode("utf-8") + doc(),
    "ok_when_list": doc({"p": good_pattern(when_to_use=["а", "б"])}, {}),
    "ok_optional_lists": doc({"p": good_pattern(related_patterns=["x"], api_calls=["y"])}, {"total_patterns": 1}),
    "ok_generated_at": doc(metadata={"generated_at": "2026-01-31T12:00:00"}),
    "ok_generated_at_z": doc(metadata={"generated_at": "2026-01-31T12:00:00Z"}),
    "empty": b"",
    "not_utf8": "{}".encode("utf-16"),
    "bad_json": b"{not json",
    "not_object": b"[]",
    "no_patterns_key": b'{"metadata": {}}',
    "metadata_not_object": b'{"metadata": [], "patterns": {"a": {}}}',
    "patterns_empty": b'{"metadata": {}, "patterns": {}}',
    "total_mismatch": doc(metadata={"total_patterns": 5}),
    "bad_date": doc(metadata={"generated_at": "вчера"}),
    "bad_name": doc({"док проведение": good_pattern()}, {}),
    "long_name": doc({"a" * 256: good_pattern()}, {}),
    "pattern_not_object": doc({"a": "строка"}, {}),
    "title_empty": doc({"a": good_pattern(title="  ")}, {}),
    "title_not_str": doc({"a": good_pattern(title=5)}, {}),
    "when_missing": doc({"a": {k: v for k, v in good_pattern().items() if k != "when_to_use"}}, {}),
    "when_list_bad": doc({"a": good_pattern(when_to_use=["а", 1])}, {}),
    "skeleton_empty": doc({"a": good_pattern(skeleton="")}, {}),
    "example_missing": doc({"a": {k: v for k, v in good_pattern().items() if k != "example"}}, {}),
    "module_type_missing": doc({"a": {k: v for k, v in good_pattern().items() if k != "module_type"}}, {}),
    "module_path_long": doc({"a": good_pattern(module_path="x" * 256)}, {}),
    "key_points_missing": doc({"a": {k: v for k, v in good_pattern().items() if k != "key_points"}}, {}),
    "key_points_bad": doc({"a": good_pattern(key_points="строка")}, {}),
    "mistakes_bad": doc({"a": good_pattern(common_mistakes=[1])}, {}),
    "related_bad": doc({"a": good_pattern(related_patterns="x")}, {}),
    "api_calls_bad": doc({"a": good_pattern(api_calls=[None])}, {}),
}


@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class ValidateParityTest(unittest.TestCase):
    def test_same_verdicts_and_messages_as_server(self):
        for name, content in VALIDATE_CASES.items():
            with self.subTest(case=name):
                try:
                    parse_code_patterns(content)
                    server = None
                except CodePatternsFormatError as e:
                    server = str(e)
                try:
                    collect.check_code_patterns(content)
                    local = None
                except collect.CodePatternsFormatError as e:
                    local = str(e)
                if name == "empty":
                    # пустой файл сервер отклоняет в эндпоинте раньше разбора (references_api.py)
                    self.assertEqual(local, "Файл пустой")
                    continue
                self.assertEqual(local, server)

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = Path(tmp) / "good.json", Path(tmp) / "bad.json"
            good.write_bytes(VALIDATE_CASES["ok"])
            bad.write_bytes(VALIDATE_CASES["bad_name"])
            code, out, err = run_cli("validate", str(good))
            self.assertEqual(code, 0)
            self.assertIn("паттернов 1", out)
            code, out, err = run_cli("validate", str(bad))
            self.assertEqual(code, 1)
            self.assertIn("имя паттерна", err)
            code, out, err = run_cli("validate", str(Path(tmp) / "нет.json"))
            self.assertEqual(code, 2)


class ValidateOfflineTest(unittest.TestCase):
    """Без серверных зависимостей: известные корректные и некорректные входы."""

    def test_verdicts(self):
        for name, content in VALIDATE_CASES.items():
            with self.subTest(case=name):
                if name.startswith("ok"):
                    collect.check_code_patterns(content)
                else:
                    with self.assertRaises(collect.CodePatternsFormatError):
                        collect.check_code_patterns(content)


# ---------------------------------------------------------------------------
# upload: против локального HTTP-сервера, повторяющего контракт /api/references и /api/jobs
# ---------------------------------------------------------------------------

class _FakeOneMcp(http.server.BaseHTTPRequestHandler):
    token = "tok-secret-123"
    post_status = 202
    post_detail = ""
    job_states = []
    received = {}

    def log_message(self, *args):
        pass

    def _send(self, status, payload, extra=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        return self.token is None or self.headers.get("Authorization") == f"Bearer {self.token}"

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = self.rfile.read(length)
        type(self).received = {"path": self.path, "body": body, "content_type": self.headers["Content-Type"]}
        if not self._authorized():
            return self._send(401, {"detail": "Unauthorized"})
        if self.post_status != 202:
            return self._send(self.post_status, {"detail": self.post_detail})
        self._send(202, {"job_id": "job-1", "kind": "x", "status": "pending"})

    def do_GET(self):
        if not self._authorized():
            return self._send(401, {"detail": "Unauthorized"})
        state = type(self).job_states.pop(0) if len(type(self).job_states) > 1 else type(self).job_states[0]
        self._send(200, dict(state, id="job-1"))


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "bsp_common_modules.zip"
        self.file.write_bytes("PK-тест-содержимое".encode("utf-8"))
        self.handler = type("Handler", (_FakeOneMcp,), {"job_states": [], "received": {}})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        patcher = mock.patch.object(collect, "JOB_POLL_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ONEMCP_TOKEN", None)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def upload(self, *extra, kind="bsp_docs", file=None):
        return run_cli("upload", "--url", self.url, "--kind", kind, "--file", str(file or self.file), *extra)

    def test_success_with_token_from_environment_and_progress(self):
        self.handler.job_states = [
            {"status": "processing", "documents_processed": 10, "total_documents": 100, "progress_percent": 10},
            {"status": "completed", "documents_processed": 100, "total_documents": 100, "progress_percent": 100},
        ]
        os.environ["ONEMCP_TOKEN"] = self.handler.token
        code, out, err = self.upload("--bsp-version", "3.1")
        self.assertEqual(code, 0, err)
        self.assertIn("processing: 10/100", out)
        self.assertIn("Готово", out)
        self.assertNotIn(self.handler.token, out + err)       # токен не печатается
        received = self.handler.received
        self.assertEqual(received["path"], "/api/references/bsp_docs")
        self.assertIn("multipart/form-data; boundary=", received["content_type"])
        self.assertIn("PK-тест-содержимое".encode("utf-8"), received["body"])
        self.assertIn(b'name="bsp_version"', received["body"])
        self.assertIn(b'filename="bsp_common_modules.zip"', received["body"])

    def test_no_token_is_401_with_hint(self):
        code, out, err = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("401", err)
        self.assertIn("ONEMCP_TOKEN", err)

    def test_wrong_token_is_401(self):
        code, out, err = self.upload("--token", "wrong-token")
        self.assertEqual(code, 1)
        self.assertIn("не принят", err)

    def test_status_codes(self):
        self.handler.token = None
        for status, fragment in ((409, "идёт другая индексация"), (413, "слишком большой"), (400, "не принят")):
            with self.subTest(status=status):
                self.handler.post_status, self.handler.post_detail = status, "подробности"
                code, out, err = self.upload()
                self.assertEqual(code, 1)
                self.assertIn(str(status), err)
                self.assertIn(fragment, err)
                self.assertIn("подробности", err)

    def test_failed_job(self):
        self.handler.token = None
        self.handler.job_states = [{"status": "failed", "error_message": "сломалось", "documents_processed": 0,
                                    "total_documents": 0}]
        code, out, err = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("сломалось", err)

    def test_invalid_patterns_file_is_not_sent(self):
        bad = Path(self.tmp.name) / "p.json"
        bad.write_text("{}", encoding="utf-8")
        code, out, err = self.upload(kind="code_patterns", file=bad)
        self.assertEqual(code, 1)
        self.assertEqual(self.handler.received, {})

    def test_wrong_extension_and_url(self):
        code, out, err = self.upload(kind="code_patterns")
        self.assertEqual(code, 2)
        code, out, err = run_cli("upload", "--url", "onemcp.lan", "--kind", "bsp_docs", "--file", str(self.file))
        self.assertEqual(code, 2)


# ---------------------------------------------------------------------------
# Раздача скрипта и инструмент MCP
# ---------------------------------------------------------------------------

@unittest.skipIf(api_main is None, "зависимости indexing_api не установлены")
class CollectorEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_script_served_without_token_when_auth_enabled(self):
        auth = AuthConfig(mode="token", token_hashes=__import__("common.auth", fromlist=["x"]).parse_access_tokens("a:tok"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_main.build_public_app(auth)),
                                     base_url="http://t") as client:
            r = await client.get("/collector/onemcp_collect.py")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-type"], "text/x-python; charset=utf-8")
            self.assertEqual(r.content, COLLECTOR_PATH.read_bytes())
            # /api/* остаётся под токеном
            self.assertEqual((await client.get("/api/references")).status_code, 401)

    async def test_missing_script_is_404_not_silent(self):
        from indexing_api import settings
        auth = AuthConfig(mode="none")
        with mock.patch.object(settings, "COLLECTOR_SCRIPT", Path(tempfile.gettempdir()) / "нет-такого-скрипта.py"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_main.build_public_app(auth)),
                                         base_url="http://t") as client:
                self.assertEqual((await client.get("/collector/onemcp_collect.py")).status_code, 404)

    def test_dockerfile_copies_collector(self):
        dockerfile = (Path(PYTHON_SERVICES) / "indexing_api" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("collector /app/collector/", dockerfile)
        dockerignore = (Path(PYTHON_SERVICES) / ".dockerignore").read_text(encoding="utf-8").split("\n")
        self.assertNotIn("collector", [line.strip() for line in dockerignore])


@unittest.skipIf(api_main is None, "зависимости mcp_server не установлены")
class CollectToolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old = os.environ.get("PUBLIC_WEB_URL")

    def tearDown(self):
        if self.old is None:
            os.environ.pop("PUBLIC_WEB_URL", None)
        else:
            os.environ["PUBLIC_WEB_URL"] = self.old

    async def call(self):
        tools = mcp_tools.MCPTools.__new__(mcp_tools.MCPTools)   # инструменту не нужны БД и HTTP-клиент
        result = await ToolsProtocol(tools).handle_tools_call({"name": "collect_bsp_and_patterns", "arguments": {}}, "ws")
        return result["isError"], "\n".join(c["text"] for c in result["content"])

    async def test_with_public_web_url(self):
        os.environ["PUBLIC_WEB_URL"] = "http://onemcp.example:8080/"
        is_error, text = await self.call()
        self.assertFalse(is_error)
        self.assertIn("http://onemcp.example:8080/collector/onemcp_collect.py", text)
        self.assertIn("ЗАМЕНЯЕТ", text)
        for fragment in ("extract", "validate", "upload", "ONEMCP_TOKEN", "index.json", "страниц"):
            self.assertIn(fragment, text)
        self.assertNotIn("спросите у пользователя адрес", text.lower().split("## шаги")[0])

    async def test_without_public_web_url_asks_user(self):
        os.environ.pop("PUBLIC_WEB_URL", None)
        is_error, text = await self.call()
        self.assertFalse(is_error)
        self.assertIn("спросите у пользователя адрес веб-интерфейса", text)
        self.assertNotIn("http://onemcp.example", text)
        self.assertNotIn("localhost", text)

    def test_listed_without_required_arguments_and_mentioned_in_search_tools(self):
        tools = {t.name: t for t in _build_tools()}
        self.assertIn("collect_bsp_and_patterns", tools)
        self.assertEqual(tools["collect_bsp_and_patterns"].inputSchema.required, [])
        for name in ("search_bsp_methods", "get_1c_code_pattern", "search_1c_code_patterns"):
            self.assertIn("collect_bsp_and_patterns", tools[name].description)


if __name__ == "__main__":
    unittest.main()
