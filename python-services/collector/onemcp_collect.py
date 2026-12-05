#!/usr/bin/env python3
"""
OneMCP: сборщик справочника БСП и кандидатов в паттерны кода из XML-выгрузки конфигурации 1С.

Запускается на машине пользователя (нужен только Python 3.9+, сторонние пакеты не нужны). Сервер OneMCP
исходный код пользователя не видит; обобщение кода в паттерны выполняет ИИ-агент пользователя
(Claude Code, Cursor и т.п.), сам скрипт LLM не вызывает.

Подкоманды:

  extract  --src <XML-выгрузка> --out <каталог>
      bsp_common_modules.zip   общие модули (+ Configuration.xml) для POST /api/references/bsp_docs
      candidates/index.json    типы кандидатов, сколько найдено, тип модуля, путь-шаблон
      candidates/<тип>.md      лучшие примеры кода одного типа (по файлу на тип)

  validate <code_patterns.json>
      проверка формата файла паттернов теми же правилами, что на сервере
      (indexing_api/code_patterns.py::parse_code_patterns); код возврата 0 — файл годится

  upload   --url <адрес веб-интерфейса> --kind bsp_docs|code_patterns --file <путь> [--token ...]
      загрузка на сервер и ожидание конца индексации; токен — из --token или переменной ONEMCP_TOKEN

Загрузка заменяет справочник соответствующего вида целиком.
"""

import argparse
import datetime as dt
import json
import mimetypes
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

# ============================================================================
# Ограничения сервера (indexing_api/archive.py, indexing_api/code_patterns.py)
# ============================================================================

COMMON_MODULE_NAME_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)
COMMON_MODULE_MAX_BYTES = 32 * 1024 * 1024
COMMON_MODULES_MAX_COUNT = 20_000
COMMON_MODULES_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
CONFIGURATION_XML_MAX_BYTES = 8 * 1024 * 1024

MAX_CODE_PATTERNS_BYTES = 10 * 1024 * 1024
TASK_TYPE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_TASK_TYPE_LEN = 255
STRING_FIELDS = ("skeleton", "example", "module_type", "module_path")
LIST_FIELDS = ("key_points", "common_mistakes")
OPTIONAL_LIST_FIELDS = ("related_patterns", "api_calls")

ZIP_NAME = "bsp_common_modules.zip"

# ============================================================================
# Разбор модулей BSL
# ============================================================================

# Комментарий `//...` и строка "..." (с удвоенной кавычкой, возможно многострочная: продолжение
# строки начинается с `|`). Что начинается раньше, то и забирает текст: `//` внутри строки — часть строки.
_MASK_RE = re.compile(r'//[^\n]*|"(?:[^"]|"")*"')
# Начало процедуры/функции в замаскированном тексте или слово конца
_TOKEN_RE = re.compile(
    r"^[ \t]*(?P<kw>Процедура|Функция|Procedure|Function)[ \t]+(?P<name>\w+)[ \t]*\("
    r"|\b(?P<end>КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b",
    re.IGNORECASE | re.MULTILINE | re.UNICODE,
)
_EXPORT_RE = re.compile(r"[ \t]*(Экспорт|Export)\b", re.IGNORECASE | re.UNICODE)


def mask_comments_and_strings(text: str) -> str:
    """Текст той же длины, где комментарии и строки заменены пробелами (переводы строк сохранены)."""
    return _MASK_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def parse_procedures(text: str) -> List[Dict[str, Any]]:
    """Процедуры и функции модуля: имя, параметры, признак экспорта, директивы, исходный текст.

    Ключевые слова ищутся в тексте без комментариев и строк, поэтому `// Процедура Х(` и
    `"КонецПроцедуры"` в запросе не считаются границами. Вложенных процедур в BSL нет."""
    masked = mask_comments_and_strings(text)
    lines_start = None  # ленивый индекс начала строк
    result: List[Dict[str, Any]] = []
    current = None
    for m in _TOKEN_RE.finditer(masked):
        if m.group("kw"):
            if current is not None:
                continue   # вторая «Процедура» до конца первой — искажённый модуль, берём внешнюю
            header_start = m.start()
            while header_start < len(masked) and masked[header_start] in " \t":
                header_start += 1
            close = masked.find(")", m.end())
            if close < 0:
                break
            params = " ".join(text[m.end():close].split())
            exp = _EXPORT_RE.match(masked, close + 1)
            header_end = exp.end() if exp else close + 1
            current = {
                "kind": "function" if m.group("kw").lower() in ("функция", "function") else "procedure",
                "name": m.group("name"),
                "params": params,
                "export": bool(exp),
                "header_start": header_start,
                "header_end": header_end,
            }
        elif current is not None:
            end_kw = m.group("end").lower()
            expected = "конецфункции" if current["kind"] == "function" else "конецпроцедуры"
            expected_en = "endfunction" if current["kind"] == "function" else "endprocedure"
            if end_kw not in (expected, expected_en):
                continue
            if lines_start is None:
                lines_start = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
            start, end = current["header_start"], m.end()
            body = text[current["header_end"]:m.start()]
            current.update({
                "directives": _directives_before(text, start),
                "body": body,
                "code": text[start:end],
                "line_number": _line_of(lines_start, start),
                "lines": _code_lines(body),
            })
            result.append(current)
            current = None
    return result


def _line_of(lines_start: List[int], pos: int) -> int:
    lo, hi = 0, len(lines_start)
    while lo < hi:
        mid = (lo + hi) // 2
        if lines_start[mid] <= pos:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _directives_before(text: str, pos: int) -> List[str]:
    """Директивы компиляции (`&НаСервере`, `&AtServer`, ...) в строках непосредственно над процедурой."""
    lines = text[:pos].split("\n")
    found: List[str] = []
    # последняя строка — часть заголовка до первого символа, отбрасываем её
    for line in reversed(lines[:-1]):
        s = line.strip()
        if s.startswith("&"):
            found.append(s)
        elif s == "" or s.startswith("//") or s.startswith("#"):
            if s == "":
                break
            continue
        else:
            break
    found.reverse()
    return found


def _code_lines(body: str) -> int:
    """Сколько в теле непустых строк, не считая строк-комментариев."""
    return sum(1 for line in body.split("\n") if line.strip() and not line.strip().startswith("//"))


# ============================================================================
# Классификация по событиям платформы
# ============================================================================

# Виды объектов -> ключ типа. Имена каталогов — как в XML-выгрузке.
OBJECT_KINDS = {
    "Documents": "document",
    "Catalogs": "catalog",
    "DataProcessors": "data_processor",
    "Reports": "report",
    "ExchangePlans": "exchange_plan",
    "BusinessProcesses": "business_process",
    "Tasks": "task",
    "ChartsOfCharacteristicTypes": "chart_of_characteristic_types",
    "ChartsOfAccounts": "chart_of_accounts",
    "ChartsOfCalculationTypes": "chart_of_calculation_types",
}
REGISTER_DIRS = ("InformationRegisters", "AccumulationRegisters", "AccountingRegisters", "CalculationRegisters")
KIND_TITLES = {
    "document": "Документ", "catalog": "Справочник", "data_processor": "Обработка", "report": "Отчёт",
    "exchange_plan": "План обмена", "business_process": "Бизнес-процесс", "task": "Задача",
    "chart_of_characteristic_types": "План видов характеристик", "chart_of_accounts": "План счетов",
    "chart_of_calculation_types": "План видов расчёта", "enum": "Перечисление", "register": "Регистр",
    "constant": "Константа", "form": "Форма", "command": "Команда",
}

# Объекты, которые записываются в базу (у обработок и отчётов нет событий записи)
_PERSISTENT = {k for k in OBJECT_KINDS.values() if k not in ("data_processor", "report")}
_DOCUMENT = {"document"}
_NUMBERED = {"document", "business_process", "task"}
_CODED = {"catalog", "chart_of_characteristic_types", "chart_of_accounts", "chart_of_calculation_types", "exchange_plan"}
_REPORT = {"report"}

# (русское имя, английское имя, суффикс ключа, для каких видов или None — для всех)
_OBJECT_EVENTS = [
    ("ОбработкаПроведения", "Posting", "posting", _DOCUMENT),
    ("ОбработкаУдаленияПроведения", "UndoPosting", "undo_posting", _DOCUMENT),
    ("ПередЗаписью", "BeforeWrite", "before_write", _PERSISTENT),
    ("ПриЗаписи", "OnWrite", "on_write", _PERSISTENT),
    ("ОбработкаЗаполнения", "Filling", "filling", _PERSISTENT),
    ("ОбработкаПроверкиЗаполнения", "FillCheckProcessing", "fill_check", None),
    ("ПередУдалением", "BeforeDelete", "before_delete", _PERSISTENT),
    ("ПриКопировании", "OnCopy", "on_copy", _PERSISTENT),
    ("ПриУстановкеНовогоНомера", "OnSetNewNumber", "on_set_new_number", _NUMBERED),
    ("ПриУстановкеНовогоКода", "OnSetNewCode", "on_set_new_code", _CODED),
    ("ПриКомпоновкеРезультата", "OnComposeResult", "on_compose_result", _REPORT),
    ("ПередЗагрузкойВариантаНаСервере", "BeforeLoadVariantAtServer", "before_load_variant_at_server", _REPORT),
]
_MANAGER_EVENTS = [
    ("ОбработкаПолученияДанныхВыбора", "ChoiceDataGetProcessing", "choice_data_get_processing"),
    ("ОбработкаПолученияФормы", "FormGetProcessing", "form_get_processing"),
    ("ОбработкаПолученияПредставления", "PresentationGetProcessing", "presentation_get_processing"),
    ("ОбработкаПолученияПолейПредставления", "PresentationFieldsGetProcessing", "presentation_fields_get_processing"),
]
_RECORD_SET_EVENTS = [
    ("ПередЗаписью", "BeforeWrite", "before_write"),
    ("ПриЗаписи", "OnWrite", "on_write"),
    ("ОбработкаПроверкиЗаполнения", "FillCheckProcessing", "fill_check"),
]
_VALUE_MANAGER_EVENTS = [
    ("ПередЗаписью", "BeforeWrite", "before_write"),
    ("ПриЗаписи", "OnWrite", "on_write"),
    ("ПередУдалением", "BeforeDelete", "before_delete"),
    ("ОбработкаПроверкиЗаполнения", "FillCheckProcessing", "fill_check"),
]
_FORM_EVENTS = [
    ("ПриСозданииНаСервере", "OnCreateAtServer", "on_create_at_server"),
    ("ПриЧтенииНаСервере", "OnReadAtServer", "on_read_at_server"),
    ("ПередЗаписьюНаСервере", "BeforeWriteAtServer", "before_write_at_server"),
    ("ПриЗаписиНаСервере", "OnWriteAtServer", "on_write_at_server"),
    ("ПослеЗаписиНаСервере", "AfterWriteAtServer", "after_write_at_server"),
    ("ОбработкаПроверкиЗаполненияНаСервере", "FillCheckProcessingAtServer", "fill_check_at_server"),
    ("ПриЗагрузкеДанныхИзНастроекНаСервере", "OnLoadDataFromSettingsAtServer", "on_load_settings_at_server"),
    ("ПередЗагрузкойДанныхИзНастроекНаСервере", "BeforeLoadDataFromSettingsAtServer", "before_load_settings_at_server"),
    ("ПриПолученииДанныхНаСервере", "OnGetDataAtServer", "on_get_data_at_server"),
    ("ПриОткрытии", "OnOpen", "on_open"),
    ("ПередЗакрытием", "BeforeClose", "before_close"),
    ("ПриЗакрытии", "OnClose", "on_close"),
    ("ПередЗаписью", "BeforeWrite", "before_write"),
    ("ПослеЗаписи", "AfterWrite", "after_write"),
    ("ОбработкаОповещения", "NotificationProcessing", "notification_processing"),
    ("ОбработкаВыбора", "ChoiceProcessing", "choice_processing"),
]
_COMMAND_EVENTS = [("ОбработкаКоманды", "CommandProcessing", "processing")]


def _lookup(table) -> Dict[str, Tuple[str, str]]:
    """{имя в нижнем регистре (рус. и англ.): (суффикс, русское имя)}"""
    result = {}
    for item in table:
        ru, en, suffix = item[0], item[1], item[2]
        result[ru.lower()] = (suffix, ru)
        result[en.lower()] = (suffix, ru)
    return result


_OBJECT_LOOKUP = {}
for _ru, _en, _suffix, _kinds in _OBJECT_EVENTS:
    for _name in (_ru, _en):
        _OBJECT_LOOKUP[_name.lower()] = (_suffix, _ru, _kinds)
_MANAGER_LOOKUP = _lookup(_MANAGER_EVENTS)
_RECORD_SET_LOOKUP = _lookup(_RECORD_SET_EVENTS)
_VALUE_MANAGER_LOOKUP = _lookup(_VALUE_MANAGER_EVENTS)
_FORM_LOOKUP = _lookup(_FORM_EVENTS)
_COMMAND_LOOKUP = _lookup(_COMMAND_EVENTS)

# Типы модулей в терминах сервера (module_type паттерна)
MODULE_TYPES = {
    "object": "ObjectModule", "manager": "ManagerModule", "record_set": "RecordSetModule",
    "value_manager": "ValueManagerModule", "form": "FormModule", "command": "CommandModule",
    "common": "CommonModule",
}


class ModuleRef:
    """Модуль конфигурации: где лежит и что это за модуль."""

    def __init__(self, module_kind: str, object_kind: Optional[str], directory: str, object_name: str, rel_path: str,
                 form_name: str = ""):
        self.module_kind = module_kind     # object, manager, record_set, value_manager, form, command, common
        self.object_kind = object_kind     # document, catalog, register, ... (None для общих модулей/форм/команд)
        self.directory = directory         # Documents, CommonForms, ...
        self.object_name = object_name
        self.rel_path = rel_path           # относительно корня выгрузки, через "/"
        self.form_name = form_name

    @property
    def path_template(self) -> str:
        parts = self.rel_path.split("/")
        parts[1] = "<Имя>"
        if "Forms" in parts:
            parts[parts.index("Forms") + 1] = "<Форма>"
        if "Commands" in parts:
            parts[parts.index("Commands") + 1] = "<Команда>"
        return "/".join(parts)


def locate_module(rel_path: str) -> Optional[ModuleRef]:
    """Описание модуля по пути внутри выгрузки или None, если это не интересующий модуль."""
    parts = rel_path.split("/")
    n = len(parts)
    if n < 4:
        return None
    directory, name = parts[0], parts[1]
    if directory == "CommonModules" and n == 4 and parts[2:] == ["Ext", "Module.bsl"]:
        return ModuleRef("common", None, directory, name, rel_path)
    if directory == "CommonForms" and n == 5 and parts[2:] == ["Ext", "Form", "Module.bsl"]:
        return ModuleRef("form", "form", directory, name, rel_path)
    if directory == "CommonCommands" and n == 4 and parts[2:] == ["Ext", "CommandModule.bsl"]:
        return ModuleRef("command", "command", directory, name, rel_path)

    if directory in OBJECT_KINDS:
        kind = OBJECT_KINDS[directory]
    elif directory in REGISTER_DIRS:
        kind = "register"
    elif directory == "Constants":
        kind = "constant"
    elif directory == "Enums":
        kind = "enum"
    elif directory in ("DocumentJournals", "SettingsStorages"):
        kind = "other"      # свои обработчики только у форм и команд
    else:
        return None

    if n == 4 and parts[2] == "Ext":
        file_name = parts[3]
        if file_name == "ObjectModule.bsl" and kind in OBJECT_KINDS.values():
            return ModuleRef("object", kind, directory, name, rel_path)
        if file_name == "ManagerModule.bsl" and kind not in ("register", "other"):
            return ModuleRef("manager", kind, directory, name, rel_path)
        if file_name == "RecordSetModule.bsl" and kind == "register":
            return ModuleRef("record_set", kind, directory, name, rel_path)
        if file_name == "ValueManagerModule.bsl" and kind == "constant":
            return ModuleRef("value_manager", kind, directory, name, rel_path)
    elif n == 7 and parts[2] == "Forms" and parts[4:] == ["Ext", "Form", "Module.bsl"]:
        return ModuleRef("form", "form", directory, name, rel_path, form_name=parts[3])
    elif n == 6 and parts[2] == "Commands" and parts[4:] == ["Ext", "CommandModule.bsl"]:
        return ModuleRef("command", "command", directory, name, rel_path)
    return None


def classify(module: ModuleRef, proc_name: str, handlers: Optional[Dict[Tuple[str, str], str]] = None
             ) -> Optional[Tuple[str, str]]:
    """(ключ типа, название типа) или None. Классификация — только по стандартным именам обработчиков
    событий платформы (рус. и англ.); у общих модулей — по подпискам на события и регламентным заданиям."""
    key = proc_name.lower()
    kind = module.object_kind
    if module.module_kind == "object":
        entry = _OBJECT_LOOKUP.get(key)
        if entry and (entry[2] is None or kind in entry[2]):
            return f"{kind}_{entry[0]}", f"{KIND_TITLES[kind]}: {entry[1]}"
    elif module.module_kind == "manager":
        entry = _MANAGER_LOOKUP.get(key)
        if entry:
            return f"{kind}_manager_{entry[0]}", f"{KIND_TITLES[kind]}, модуль менеджера: {entry[1]}"
    elif module.module_kind == "record_set":
        entry = _RECORD_SET_LOOKUP.get(key)
        if entry:
            return f"register_record_set_{entry[0]}", f"Набор записей регистра: {entry[1]}"
    elif module.module_kind == "value_manager":
        entry = _VALUE_MANAGER_LOOKUP.get(key)
        if entry:
            return f"constant_value_manager_{entry[0]}", f"Менеджер значения константы: {entry[1]}"
    elif module.module_kind == "form":
        entry = _FORM_LOOKUP.get(key)
        if entry:
            return f"form_{entry[0]}", f"Форма: {entry[1]}"
    elif module.module_kind == "command":
        entry = _COMMAND_LOOKUP.get(key)
        if entry:
            return f"command_{entry[0]}", f"Команда: {entry[1]}"
    elif module.module_kind == "common" and handlers:
        handler = handlers.get((module.object_name.lower(), key))
        if handler:
            return handler
    return None


def _snake(event: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def load_common_module_handlers(src: Path) -> Dict[Tuple[str, str], Tuple[str, str]]:
    """Процедуры общих модулей, назначенные обработчиками подписок на события и регламентных заданий:
    {(модуль, процедура) в нижнем регистре: (ключ типа, название)}. Событие берётся из XML выгрузки."""
    result: Dict[Tuple[str, str], Tuple[str, str]] = {}
    sub_dir = src / "EventSubscriptions"
    if sub_dir.is_dir():
        for xml_file in sorted(sub_dir.glob("*.xml")):
            text = _read_text(xml_file)
            event = re.search(r"<Event>\s*(\w+)\s*</Event>", text)
            handler = re.search(r"<Handler>\s*CommonModule\.([\w.\-]+)\.(\w+)\s*</Handler>", text)
            if event and handler:
                suffix = _snake(event.group(1))
                result.setdefault((handler.group(1).lower(), handler.group(2).lower()),
                                  (f"subscription_{suffix}", f"Подписка на событие {event.group(1)}"))
    job_dir = src / "ScheduledJobs"
    if job_dir.is_dir():
        for xml_file in sorted(job_dir.glob("*.xml")):
            text = _read_text(xml_file)
            method = re.search(r"<MethodName>\s*CommonModule\.([\w.\-]+)\.(\w+)\s*</MethodName>", text)
            if method:
                result.setdefault((method.group(1).lower(), method.group(2).lower()),
                                  ("scheduled_job", "Регламентное задание"))
    return result


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8-sig", errors="replace")


# ============================================================================
# extract
# ============================================================================

def iter_bsl_files(src: Path) -> Iterator[Tuple[str, Path]]:
    """(путь относительно корня через «/», файл) для всех .bsl основной конфигурации.
    Каталог Extensions (расширения) пропускается: это не код самой конфигурации."""
    for path in sorted(src.rglob("*.bsl")):
        rel = path.relative_to(src).as_posix()
        if rel.split("/")[0] == "Extensions":
            continue
        yield rel, path


def pack_common_modules(src: Path, zip_path: Path) -> Dict[str, Any]:
    """Пишет ZIP для /api/references/bsp_docs: CommonModules/<Имя>/Ext/Module.bsl и Configuration.xml в корне.
    Модули копируются как есть (байты, с BOM). Слишком большие и с недопустимым именем пропускаются."""
    modules_dir = src / "CommonModules"
    stats = {"modules": 0, "skipped": [], "total_bytes": 0, "configuration": False}
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        config_xml = src / "Configuration.xml"
        if config_xml.is_file() and config_xml.stat().st_size <= CONFIGURATION_XML_MAX_BYTES:
            archive.write(config_xml, "Configuration.xml")
            stats["configuration"] = True
        if modules_dir.is_dir():
            for module_dir in sorted(modules_dir.iterdir()):
                module_file = module_dir / "Ext" / "Module.bsl"
                if not module_file.is_file():
                    continue
                name = module_dir.name
                if not COMMON_MODULE_NAME_RE.match(name):
                    stats["skipped"].append(f"{name}: недопустимое имя для сервера")
                    continue
                size = module_file.stat().st_size
                if size > COMMON_MODULE_MAX_BYTES:
                    stats["skipped"].append(f"{name}: больше {COMMON_MODULE_MAX_BYTES // (1024 * 1024)} МБ")
                    continue
                if stats["modules"] >= COMMON_MODULES_MAX_COUNT:
                    stats["skipped"].append(f"{name}: превышен лимит {COMMON_MODULES_MAX_COUNT} модулей")
                    continue
                if stats["total_bytes"] + size > COMMON_MODULES_MAX_TOTAL_BYTES:
                    stats["skipped"].append(f"{name}: превышен общий лимит размера")
                    continue
                archive.write(module_file, f"CommonModules/{name}/Ext/Module.bsl")
                stats["modules"] += 1
                stats["total_bytes"] += size
    return stats


def select_examples(items: List[Dict[str, Any]], per_type: int) -> List[Dict[str, Any]]:
    """Лучшие примеры типа: ближе всего к медианному размеру, сначала из разных модулей."""
    if not items:
        return []
    target = statistics.median(i["lines"] for i in items)
    ranked = sorted(items, key=lambda i: (abs(i["lines"] - target), i["file"], i["line_number"]))
    chosen: List[Dict[str, Any]] = []
    seen_files = set()
    for item in ranked:
        if len(chosen) >= per_type:
            break
        if item["file"] not in seen_files:
            seen_files.add(item["file"])
            chosen.append(item)
    for item in ranked:
        if len(chosen) >= per_type:
            break
        if item not in chosen:
            chosen.append(item)
    return chosen


def collect_candidates(src: Path, min_lines: int, max_lines: int) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """Обходит модули и группирует подходящие процедуры по типам.

    Возвращает ({тип: {title, module_kind, modules(set), items}}, счётчики)."""
    handlers = load_common_module_handlers(src)
    types: Dict[str, Dict[str, Any]] = {}
    counters = {"modules": 0, "procedures": 0, "classified": 0, "filtered_by_size": 0}
    for rel, path in iter_bsl_files(src):
        module = locate_module(rel)
        if module is None:
            continue
        counters["modules"] += 1
        procs = parse_procedures(_read_text(path))
        counters["procedures"] += len(procs)
        for proc in procs:
            found = classify(module, proc["name"], handlers)
            if found is None:
                continue
            counters["classified"] += 1
            if not (min_lines <= proc["lines"] <= max_lines):
                counters["filtered_by_size"] += 1
                continue
            key, title = found
            entry = types.setdefault(key, {"title": title, "module_kind": module.module_kind, "templates": {},
                                           "items": []})
            entry["templates"][module.path_template] = entry["templates"].get(module.path_template, 0) + 1
            entry["items"].append({
                "type": key,
                "name": proc["name"],
                "kind": proc["kind"],
                "params": proc["params"],
                "export": proc["export"],
                "directives": proc["directives"],
                "lines": proc["lines"],
                "line_number": proc["line_number"],
                "file": rel,
                "object": f"{module.directory}/{module.object_name}",
                "code": proc["code"],
            })
    return types, counters


def render_type_markdown(key: str, entry: Dict[str, Any], examples: List[Dict[str, Any]], found: int) -> str:
    templates = sorted(entry["templates"], key=lambda t: -entry["templates"][t])
    out = [
        f"# {key}: {entry['title']}",
        "",
        f"- Тип модуля (module_type): `{MODULE_TYPES[entry['module_kind']]}`",
        f"- Путь-шаблон (module_path): `{templates[0]}`" + (
            f" (встречается и в других: {', '.join('`%s`' % t for t in templates[1:4])})" if len(templates) > 1 else ""),
        f"- Найдено процедур этого типа: {found}, ниже примеров: {len(examples)}",
        "",
        "Примеры — реальный код конфигурации. Обобщите их в паттерн: уберите бизнес-логику конкретной "
        "конфигурации, оставьте структуру и типовые вызовы платформы. Не копируйте код дословно.",
        "",
    ]
    for i, ex in enumerate(examples, 1):
        flags = []
        if ex["export"]:
            flags.append("Экспорт")
        flags.extend(ex["directives"])
        out += [
            f"## Пример {i}: {ex['name']}",
            "",
            f"Объект: `{ex['object']}`, файл: `{ex['file']}`, строка {ex['line_number']}, "
            f"{ex['lines']} строк кода" + (f", {', '.join(flags)}" if flags else ""),
            "",
            "```bsl",
            *(d for d in ex["directives"]),
            ex["code"],
            "```",
            "",
        ]
    return "\n".join(out)


def cmd_extract(args: argparse.Namespace) -> int:
    src = Path(args.src)
    out = Path(args.out)
    if not src.is_dir():
        print(f"Ошибка: каталог выгрузки не найден: {src}", file=sys.stderr)
        return 2
    if not (src / "CommonModules").is_dir() and not (src / "Configuration.xml").is_file():
        print(f"Ошибка: {src} не похож на XML-выгрузку конфигурации (нет CommonModules и Configuration.xml). "
              "Выгрузка: Конфигуратор → Конфигурация → Выгрузить конфигурацию в файлы.", file=sys.stderr)
        return 2
    if args.per_type < 1 or args.min_lines < 1 or args.max_lines < args.min_lines:
        print("Ошибка: --per-type и --min-lines должны быть >= 1, --max-lines >= --min-lines", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)

    print(f"Выгрузка: {src}")
    zip_path = out / ZIP_NAME
    pack = pack_common_modules(src, zip_path)
    print(f"  общих модулей в архиве: {pack['modules']}, размер ZIP: {zip_path.stat().st_size / 1024 / 1024:.1f} МБ"
          + ("" if pack["configuration"] else ", Configuration.xml не найден (название и версия в статусе не покажутся)"))
    for note in pack["skipped"]:
        print(f"  пропущен общий модуль {note}")
    if pack["modules"] == 0:
        print("Ошибка: в выгрузке нет CommonModules/*/Ext/Module.bsl — сервер такой архив не примет.", file=sys.stderr)
        return 1

    types, counters = collect_candidates(src, args.min_lines, args.max_lines)
    cand_dir = out / "candidates"
    cand_dir.mkdir(exist_ok=True)
    for old in cand_dir.glob("*.md"):   # от прошлого запуска не должно оставаться типов, которых теперь нет
        old.unlink()
    index_types: Dict[str, Any] = {}
    selected_total = 0
    for key in sorted(types, key=lambda k: -len(types[k]["items"])):
        entry = types[key]
        examples = select_examples(entry["items"], args.per_type)
        selected_total += len(examples)
        templates = sorted(entry["templates"], key=lambda t: -entry["templates"][t])
        (cand_dir / f"{key}.md").write_text(render_type_markdown(key, entry, examples, len(entry["items"])),
                                            encoding="utf-8")
        index_types[key] = {
            "title": entry["title"],
            "module_type": MODULE_TYPES[entry["module_kind"]],
            "module_path": templates[0],
            "module_paths": templates,
            "found": len(entry["items"]),
            "selected": len(examples),
            "file": f"{key}.md",
        }
    index = {
        "generated_at": dt.datetime.now().replace(microsecond=0).isoformat(),
        "source": str(src),
        "options": {"per_type": args.per_type, "min_lines": args.min_lines, "max_lines": args.max_lines},
        "counters": counters,
        "types": index_types,
    }
    (cand_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Модулей просмотрено (с обработчиками): {counters['modules']}")
    print(f"Процедур и функций: {counters['procedures']}, классифицировано: {counters['classified']}, "
          f"отброшено по размеру ({args.min_lines}-{args.max_lines} строк): {counters['filtered_by_size']}")
    print(f"Типов: {len(index_types)}, кандидатов: {sum(t['found'] for t in index_types.values())}, "
          f"выбрано примеров: {selected_total}")
    for key, info in index_types.items():
        print(f"  {key}: найдено {info['found']}, примеров {info['selected']} ({info['module_type']})")
    print(f"Готово: {zip_path}, {cand_dir / 'index.json'}, {cand_dir}/<тип>.md")
    return 0


# ============================================================================
# validate: дублирует indexing_api/code_patterns.py::parse_code_patterns
# (скрипт автономен и серверный код не импортирует; сверку держит тест tests/test_collector.py)
# ============================================================================

class CodePatternsFormatError(ValueError):
    """Файл не соответствует формату; message — готовый текст для пользователя."""


def _string_list(value: Any, where: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CodePatternsFormatError(f"{where}: ожидается список строк")
    return value


def check_code_patterns(content: bytes) -> int:
    """Проверяет файл так же, как parse_code_patterns. Возвращает число паттернов или бросает CodePatternsFormatError."""
    if not content:
        raise CodePatternsFormatError("Файл пустой")
    if len(content) > MAX_CODE_PATTERNS_BYTES:
        raise CodePatternsFormatError(f"Файл слишком большой: максимум {MAX_CODE_PATTERNS_BYTES // (1024 * 1024)} МБ")
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise CodePatternsFormatError("Файл не в кодировке UTF-8") from None
    except json.JSONDecodeError as e:
        raise CodePatternsFormatError(f"Некорректный JSON: {e}") from None

    if not isinstance(data, dict) or "metadata" not in data or "patterns" not in data:
        raise CodePatternsFormatError("Неверная структура: в корне JSON должны быть поля «metadata» и «patterns»")
    metadata, patterns = data["metadata"], data["patterns"]
    if not isinstance(metadata, dict):
        raise CodePatternsFormatError("«metadata» должно быть объектом")
    if not isinstance(patterns, dict) or not patterns:
        raise CodePatternsFormatError("«patterns» должно быть непустым объектом {task_type: паттерн}")

    total = metadata.get("total_patterns")
    if total is not None and total != len(patterns):
        raise CodePatternsFormatError(
            f"metadata.total_patterns ({total}) не совпадает с числом паттернов ({len(patterns)})")

    generated_at = metadata.get("generated_at")
    if generated_at is not None:
        try:
            dt.datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
        except ValueError:
            raise CodePatternsFormatError(
                f"metadata.generated_at: «{generated_at}» — не дата в формате ISO 8601") from None

    for task_type, pattern in patterns.items():
        where = f"patterns.{task_type}"
        if not TASK_TYPE_RE.match(task_type) or len(task_type) > MAX_TASK_TYPE_LEN:
            raise CodePatternsFormatError(
                f"{where}: имя паттерна может содержать только латиницу, цифры, «_» и «-» "
                f"(до {MAX_TASK_TYPE_LEN} символов): по нему паттерн запрашивает get_1c_code_pattern")
        if not isinstance(pattern, dict):
            raise CodePatternsFormatError(f"{where}: ожидается объект")
        title = pattern.get("title", task_type)
        if not isinstance(title, str) or not title.strip():
            raise CodePatternsFormatError(f"{where}.title: ожидается непустая строка")

        when = pattern.get("when_to_use")
        if isinstance(when, list):
            when = " ".join(_string_list(when, f"{where}.when_to_use"))
        if not isinstance(when, str) or not when.strip():
            raise CodePatternsFormatError(f"{where}.when_to_use: нужна непустая строка или список строк")

        for name in STRING_FIELDS:
            value = pattern.get(name)
            if not isinstance(value, str) or not value.strip():
                raise CodePatternsFormatError(f"{where}.{name}: нужна непустая строка")
            if name in ("module_type", "module_path") and len(value) > 255:
                raise CodePatternsFormatError(f"{where}.{name}: длиннее 255 символов")
        for name in LIST_FIELDS:
            if name not in pattern:
                raise CodePatternsFormatError(f"{where}.{name}: поле обязательно (список строк)")
            _string_list(pattern[name], f"{where}.{name}")
        for name in OPTIONAL_LIST_FIELDS:
            _string_list(pattern.get(name, []), f"{where}.{name}")
    return len(patterns)


def cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.file)
    try:
        content = path.read_bytes()
    except OSError as e:
        print(f"Ошибка: не удалось прочитать {path}: {e}", file=sys.stderr)
        return 2
    try:
        count = check_code_patterns(content)
    except CodePatternsFormatError as e:
        print(f"Файл не годится: {e}", file=sys.stderr)
        return 1
    print(f"Файл годится: паттернов {count}")
    if sys.version_info < (3, 11):
        print("Примечание: поле metadata.generated_at проверено Python < 3.11, он понимает не все варианты "
              "ISO 8601; сервер (Python 3.13) принимает больше форматов.")
    return 0


# ============================================================================
# upload
# ============================================================================

KIND_FILE_SUFFIX = {"bsp_docs": ".zip", "code_patterns": ".json"}
JOB_POLL_SECONDS = 3
HTTP_TIMEOUT = 600


class _MultipartBody:
    """Тело multipart/form-data, читаемое порциями: ZIP на сотни мегабайт не загружается в память целиком."""

    def __init__(self, fields: Dict[str, str], file_field: str, path: Path):
        self.boundary = uuid.uuid4().hex
        parts = []
        for name, value in fields.items():
            parts.append(
                (f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode("utf-8"))
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        # имя файла в UTF-8: сервер берёт его только для проверки расширения и записи об источнике
        safe_name = path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        parts.append((f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                      f"filename=\"{safe_name}\"\r\nContent-Type: {mime}\r\n\r\n").encode("utf-8"))
        self._head = b"".join(parts)
        self._tail = f"\r\n--{self.boundary}--\r\n".encode("utf-8")
        self._path = path
        self.length = len(self._head) + path.stat().st_size + len(self._tail)
        self._file = None
        self._stage = 0

    @property
    def content_type(self) -> str:
        return f"multipart/form-data; boundary={self.boundary}"

    def read(self, size: int = -1) -> bytes:
        if self._stage == 0:
            self._stage = 1
            self._file = open(self._path, "rb")
            return self._head
        if self._stage == 1:
            chunk = self._file.read(size if size and size > 0 else 1024 * 1024)
            if chunk:
                return chunk
            self._file.close()
            self._stage = 2
            return self._tail
        return b""

    def close(self) -> None:
        if self._file and not self._file.closed:
            self._file.close()


def _error_detail(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read().decode("utf-8", errors="replace")
    except Exception:
        return ""
    try:
        data = json.loads(raw)
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list):
            return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    except ValueError:
        pass
    return raw[:300]


def _explain_http_error(e: urllib.error.HTTPError, token_given: bool) -> str:
    detail = _error_detail(e)
    if e.code == 401:
        return ("Сервер ответил 401: нужен токен. " + (
            "Переданный токен не принят: проверьте --token / ONEMCP_TOKEN (тот же, что в ACCESS_TOKENS сервера)."
            if token_given else "Задайте его через --token или переменную окружения ONEMCP_TOKEN."))
    if e.code == 409:
        return f"Сервер ответил 409: загрузка отклонена, идёт другая индексация. {detail}".strip()
    if e.code == 413:
        return f"Сервер ответил 413: файл слишком большой. {detail}".strip()
    if e.code == 400:
        return f"Сервер ответил 400: файл не принят. {detail}".strip()
    return f"Сервер ответил {e.code}: {detail}".strip()


def _request(url: str, token: str, data=None, headers: Optional[Dict[str, str]] = None, method: str = "GET"):
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)


def cmd_upload(args: argparse.Namespace) -> int:
    base = args.url.strip().rstrip("/")
    if not re.match(r"^https?://", base):
        print("Ошибка: --url должен начинаться с http:// или https:// (адрес веб-интерфейса OneMCP, "
              "например http://onemcp.lan:8001)", file=sys.stderr)
        return 2
    path = Path(args.file)
    if not path.is_file():
        print(f"Ошибка: файл не найден: {path}", file=sys.stderr)
        return 2
    if path.suffix.lower() != KIND_FILE_SUFFIX[args.kind]:
        print(f"Ошибка: для {args.kind} нужен файл {KIND_FILE_SUFFIX[args.kind]}", file=sys.stderr)
        return 2
    if args.kind == "code_patterns":
        try:
            check_code_patterns(path.read_bytes())
        except CodePatternsFormatError as e:
            print(f"Файл не годится, на сервер не отправляю: {e}", file=sys.stderr)
            return 1
    token = args.token or os.environ.get("ONEMCP_TOKEN", "")
    try:
        token.encode("latin-1")
    except UnicodeEncodeError:
        print("Ошибка: токен содержит символы вне Latin-1 и не может быть передан в заголовке HTTP", file=sys.stderr)
        return 2
    fields = {}
    if args.kind == "bsp_docs" and args.bsp_version:
        fields["bsp_version"] = args.bsp_version
    body = _MultipartBody(fields, "file", path)
    print(f"Загрузка {path.name} ({path.stat().st_size / 1024 / 1024:.1f} МБ) → {base}/api/references/{args.kind}"
          + ("" if token else " (без токена)"))
    print("Внимание: загрузка заменяет текущий справочник этого вида целиком.")
    try:
        with _request(f"{base}/api/references/{args.kind}", token, data=body, method="POST", headers={
            "Content-Type": body.content_type, "Content-Length": str(body.length),
        }) as resp:
            job = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(_explain_http_error(e, bool(token)), file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as e:
        print(f"Не удалось связаться с сервером {base}: {e}", file=sys.stderr)
        return 1
    finally:
        body.close()
    job_id = job.get("job_id")
    if not job_id:
        print(f"Неожиданный ответ сервера: {job}", file=sys.stderr)
        return 1
    print(f"Принято, задача {job_id}. Ожидание индексации...")

    last = None
    while True:
        time.sleep(JOB_POLL_SECONDS)
        try:
            with _request(f"{base}/api/jobs/{job_id}", token) as resp:
                state = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            print(_explain_http_error(e, bool(token)), file=sys.stderr)
            return 1
        except (urllib.error.URLError, OSError) as e:
            print(f"Потеряна связь с сервером: {e}. Состояние смотрите на странице «Справочники».", file=sys.stderr)
            return 1
        status = state.get("status")
        progress = (status, state.get("documents_processed"), state.get("total_documents"))
        if progress != last:
            last = progress
            total = state.get("total_documents")
            print(f"  {status}: {state.get('documents_processed') or 0}/{total or '?'} "
                  f"({state.get('progress_percent') or 0}%)")
        if status == "completed":
            print(f"Готово: справочник загружен, документов {state.get('documents_processed')}.")
            return 0
        if status in ("failed", "cancelled"):
            print(f"Загрузка не удалась ({status}): {state.get('error_message') or 'без сообщения'}", file=sys.stderr)
            return 1


# ============================================================================
# CLI
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onemcp_collect.py",
        description="Сборка справочника БСП и кандидатов в паттерны кода из XML-выгрузки конфигурации 1С для OneMCP.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("extract", help="упаковать общие модули и извлечь кандидатов в паттерны")
    p.add_argument("--src", required=True, help="каталог XML-выгрузки конфигурации")
    p.add_argument("--out", required=True, help="каталог результата")
    p.add_argument("--per-type", type=int, default=5, help="примеров на тип (по умолчанию 5)")
    p.add_argument("--min-lines", type=int, default=5, help="минимум строк кода в процедуре (по умолчанию 5)")
    p.add_argument("--max-lines", type=int, default=120,
                   help="максимум строк кода в процедуре; более длинные не берутся (по умолчанию 120)")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("validate", help="проверить файл code_patterns.json")
    p.add_argument("file", help="путь к code_patterns.json")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("upload", help="загрузить файл на сервер OneMCP")
    p.add_argument("--url", required=True, help="адрес веб-интерфейса OneMCP, например http://onemcp.lan:8001")
    p.add_argument("--kind", required=True, choices=sorted(KIND_FILE_SUFFIX), help="вид справочника")
    p.add_argument("--file", required=True, help="bsp_common_modules.zip или code_patterns.json")
    p.add_argument("--token", default="", help="токен доступа (по умолчанию из переменной ONEMCP_TOKEN)")
    p.add_argument("--bsp-version", default="", help="версия БСП для bsp_docs (необязательно)")
    p.set_defaults(func=cmd_upload)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):   # консоль Windows: русский текст не должен ронять вывод
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
