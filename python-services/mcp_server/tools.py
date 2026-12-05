"""
MCP Tools Implementation
Инструменты для поиска и работы с конфигурациями 1С
"""

import asyncio
import logging
import json
import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
import asyncpg
import httpx

from common.references import loading_message, not_loaded_message

logger = logging.getLogger(__name__)


# ============================================================================
# Object type normalization (singular → plural, as stored in DB)
# ============================================================================

_SINGULAR_TO_PLURAL = {
    "Документ": "Документы",
    "Справочник": "Справочники",
    "РегистрСведений": "РегистрыСведений",
    "РегистрНакопления": "РегистрыНакопления",
    "РегистрБухгалтерии": "РегистрыБухгалтерии",
    "РегистрРасчета": "РегистрыРасчета",
    "Перечисление": "Перечисления",
    "Обработка": "Обработки",
    "Отчет": "Отчеты",
    "ПланОбмена": "ПланыОбмена",
    "ПланВидовХарактеристик": "ПланыВидовХарактеристик",
    "ПланВидовРасчета": "ПланыВидовРасчета",
    "ПланСчетов": "ПланыСчетов",
    "Константа": "Константы",
    "ЖурналДокументов": "ЖурналыДокументов",
    "Последовательность": "Последовательности",
    "КритерийОтбора": "КритерииОтбора",
    "Роль": "Роли",
    "ОбщийМодуль": "ОбщиеМодули",
    "ОбщаяФорма": "ОбщиеФормы",
    "ОбщийМакет": "ОбщиеМакеты",
    "ОбщаяКоманда": "ОбщиеКоманды",
    "ОбщийРеквизит": "ОбщиеРеквизиты",
    "ОбщаяКартинка": "ОбщиеКартинки",
    "ФункциональнаяОпция": "ФункциональныеОпции",
    "ПараметрСеанса": "ПараметрыСеанса",
    "ПодпискаНаСобытие": "ПодпискиНаСобытия",
    "РегламентноеЗадание": "РегламентныеЗадания",
    "ГруппаКоманд": "ГруппыКоманд",
    "ХранилищеНастроек": "ХранилищаНастроек",
    "ПакетXDTO": "ПакетыXDTO",
    "ЭлементСтиля": "ЭлементыСтиля",
    "ОпределяемыйТип": "ОпределяемыеТипы",
    "ПараметрФункциональнойОпции": "ПараметрыФункциональныхОпций",
    "WSСсылка": "WSСсылки",
    "HTTPСервис": "HTTPСервисы",
    "WebСервис": "WebСервисы",
    "НумераторДокументов": "НумераторыДокументов",
    "Язык": "Языки",
    "БизнесПроцесс": "БизнесПроцессы",
    "Задача": "Задачи",
    "Интерфейс": "Интерфейсы",
    "ВнешнийИсточникДанных": "ВнешниеИсточникиДанных",
    "СервисИнтеграции": "СервисыИнтеграции",
    "Стиль": "Стили",
    "Бот": "Боты",
}
# Plural forms (as stored in DB) map to themselves so they pass through unchanged
_OBJECT_TYPE_NORMALIZE = {**_SINGULAR_TO_PLURAL, **{v: v for v in _SINGULAR_TO_PLURAL.values()}}
# Reverse map: plural (as stored in DB) → singular
_PLURAL_TO_SINGULAR = {v: k for k, v in _SINGULAR_TO_PLURAL.items()}


def normalize_object_type(object_type: Optional[str]) -> str:
    """Normalizes a bare object type name to plural form as stored in DB.
    Accepts both 'Справочник' and 'Справочники'; also tolerates a full name
    ('Справочник.Номенклатура' → 'Справочники')."""
    if not object_type:
        return ""
    type_part = object_type.strip().split(".", 1)[0].strip()
    return _OBJECT_TYPE_NORMALIZE.get(type_part, type_part)


def _mentions_name(text: str, names) -> bool:
    """True, если text содержит одно из имён как целое (не как часть более длинного
    идентификатора: «Справочники.Номенклатура» не входит в «Справочники.НоменклатураГрупп»)."""
    return any(
        re.search(rf'(?<!\w){re.escape(name)}(?!\w)', text) for name in names
    )


def singular_object_full_name(name: Optional[str]) -> str:
    """'Справочники.X' → 'Справочник.X' (form used by incoming relations)."""
    if not name or "." not in name:
        return name or ""
    type_part, obj_part = name.split(".", 1)
    return f"{_PLURAL_TO_SINGULAR.get(type_part, type_part)}.{obj_part}"


def normalize_object_full_name(name: Optional[str]) -> str:
    """Normalizes object type prefix to plural form as stored in DB.

    Accepts both 'Документ.X' (singular) and 'Документы.X' (plural).
    Unknown types are returned unchanged.

    None and empty input return "" so that callers hit their own explicit
    validation instead of a TypeError from deep inside this function.
    """
    if not name:
        return ""
    if "." not in name:
        return name
    type_part, obj_part = name.split(".", 1)
    return f"{normalize_object_type(type_part)}.{obj_part}"


# Встроенные значения языка: в справке (shcntx) отдельных страниц у них нет,
# поэтому get_platform_constant отдает их из этой таблицы (ключ — имя в нижнем регистре)
_BUILTIN_GLOBAL_VALUES: Dict[str, Dict[str, Any]] = {
    "неопределено": {
        "name": "Неопределено", "name_en": "Undefined", "type": "Неопределено",
        "description": "Единственное значение типа Неопределено. Означает отсутствие значения "
                       "(например, у незаполненного параметра или результата поиска).",
    },
    "undefined": {
        "name": "Неопределено", "name_en": "Undefined", "type": "Неопределено",
        "description": "Единственное значение типа Неопределено. Означает отсутствие значения "
                       "(например, у незаполненного параметра или результата поиска).",
    },
    "истина": {
        "name": "Истина", "name_en": "True", "type": "Булево",
        "description": "Булево значение «истина».",
    },
    "true": {
        "name": "Истина", "name_en": "True", "type": "Булево",
        "description": "Булево значение «истина».",
    },
    "ложь": {
        "name": "Ложь", "name_en": "False", "type": "Булево",
        "description": "Булево значение «ложь».",
    },
    "false": {
        "name": "Ложь", "name_en": "False", "type": "Булево",
        "description": "Булево значение «ложь».",
    },
    "null": {
        "name": "NULL", "name_en": "Null", "type": "Null",
        "description": "Единственное значение типа Null. Используется в запросах и при работе "
                       "с базой данных для обозначения отсутствия данных (в отличие от Неопределено).",
    },
}


# ============================================================================
# Стандартные реквизиты (в выгрузке конфигурации их нет, поэтому в
# metadata_details они не индексируются). Имена и типы сверены со справкой
# платформы (shcntx_ru): свойства СправочникСсылка, ДокументСсылка,
# РегистрСведенийЗапись и т.д. Исключение — Перечисления: в справке для
# ПеречислениеСсылка этих свойств нет, они взяты из знания конфигуратора
# (стандартные реквизиты перечисления — Ссылка и Порядок) и помечены в описании.
# Типы-плейсхолдеры подставляются по контексту объекта (см. _resolve_standard_type):
#   auto_ref     → «{ЕдинственноеЧисло}Ссылка.{Имя}» текущего объекта
#   owner_ref    → допустимые владельцы справочника
#   document_ref → документ-регистратор
# ============================================================================

_STD = {
    "Ссылка": ("auto_ref", "Ссылка на объект"),
    "ПометкаУдаления": ("Булево", "Признак пометки на удаление"),
    "ВерсияДанных": ("Строка", "Версия данных объекта (служебный реквизит)"),
}
_STD_NUMBERED = {
    "Дата": ("Дата", "Дата документа"),
    "Номер": ("Число | Строка", "Номер (тип определяется длиной и типом номера в метаданных)"),
}
_STD_REGISTER_RECORD = {
    "Активность": ("Булево", "Признак активности записи"),
    "НомерСтроки": ("Число", "Номер строки в наборе записей"),
    "Регистратор": ("document_ref", "Документ-регистратор записи"),
}

_STANDARD_ATTRIBUTES: Dict[str, Dict[str, Dict[str, str]]] = {
    "Справочники": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD.items()},
        "Предопределенный": {"type": "Булево", "description": "Признак предопределенного элемента"},
        "ИмяПредопределенныхДанных": {"type": "Строка", "description": "Имя предопределенного элемента"},
        "Код": {"type": "Число | Строка", "description": "Код элемента (тип определяется метаданными)"},
        "Наименование": {"type": "Строка", "description": "Наименование элемента"},
        "Родитель": {"type": "auto_ref", "description": "Родитель в иерархии (для иерархических справочников)"},
        "Владелец": {"type": "owner_ref", "description": "Владелец элемента (для подчиненных справочников)"},
        "ЭтоГруппа": {"type": "Булево", "description": "Признак группы (для иерархии групп и элементов)"},
    },
    "Документы": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD.items()},
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_NUMBERED.items()},
        "Проведен": {"type": "Булево", "description": "Признак проведения документа"},
    },
    "РегистрыСведений": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_REGISTER_RECORD.items()},
        "Период": {"type": "Дата", "description": "Период записи (для периодических регистров)"},
    },
    "РегистрыНакопления": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_REGISTER_RECORD.items()},
        "Период": {"type": "Дата", "description": "Период записи"},
        "ВидДвижения": {"type": "ВидДвиженияНакопления", "description": "Вид движения (Приход/Расход, для остаточных регистров)"},
    },
    "РегистрыБухгалтерии": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_REGISTER_RECORD.items()},
        "Период": {"type": "Дата", "description": "Период записи"},
        "ВидДвижения": {"type": "ВидДвиженияБухгалтерии", "description": "Вид движения (Дебет/Кредит)"},
        "Счет": {"type": "ПланСчетовСсылка.<Имя плана счетов>", "description": "Счет (для регистров с одним счетом)"},
        "СчетДт": {"type": "ПланСчетовСсылка.<Имя плана счетов>", "description": "Счет дебета (для корреспондирующих регистров)"},
        "СчетКт": {"type": "ПланСчетовСсылка.<Имя плана счетов>", "description": "Счет кредита (для корреспондирующих регистров)"},
        "Субконто": {"type": "РегистрБухгалтерииСубконто.<Имя регистра бухгалтерии>", "description": "Субконто (для регистров с одним счетом)"},
        "СубконтоДт": {"type": "РегистрБухгалтерииСубконто.<Имя регистра бухгалтерии>", "description": "Субконто дебета"},
        "СубконтоКт": {"type": "РегистрБухгалтерииСубконто.<Имя регистра бухгалтерии>", "description": "Субконто кредита"},
        "УточнениеПериода": {"type": "Число", "description": "Уточнение периода записи"},
    },
    "РегистрыРасчета": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_REGISTER_RECORD.items()},
        "ВидРасчета": {"type": "ПланВидовРасчетаСсылка.<Имя плана видов расчета>", "description": "Вид расчета"},
        "ПериодРегистрации": {"type": "Дата", "description": "Период регистрации"},
        "ПериодДействия": {"type": "Дата", "description": "Период действия"},
        "ПериодДействияНачало": {"type": "Дата", "description": "Начало периода действия"},
        "ПериодДействияКонец": {"type": "Дата", "description": "Конец периода действия"},
        "БазовыйПериодНачало": {"type": "Дата", "description": "Начало базового периода"},
        "БазовыйПериодКонец": {"type": "Дата", "description": "Конец базового периода"},
        "ФактическийПериодДействия": {"type": "ФиксированныйМассив", "description": "Фактический период действия"},
        "Сторно": {"type": "Булево", "description": "Признак сторно"},
    },
    "Перечисления": {
        "Ссылка": {
            "type": "auto_ref",
            "description": "Ссылка на значение перечисления (в справке платформы не описан)",
        },
        "Порядок": {
            "type": "Число",
            "description": "Порядок значения в перечислении (в справке платформы не описан)",
        },
    },
    "БизнесПроцессы": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD.items()},
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_NUMBERED.items()},
        "Стартован": {"type": "Булево", "description": "Признак старта бизнес-процесса"},
        "Завершен": {"type": "Булево", "description": "Признак завершения бизнес-процесса"},
        "ВедущаяЗадача": {"type": "ЗадачаСсылка.<Имя задачи>", "description": "Ведущая задача"},
    },
    "Задачи": {
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD.items()},
        **{k: {"type": v[0], "description": v[1]} for k, v in _STD_NUMBERED.items()},
        "Наименование": {"type": "Строка", "description": "Наименование задачи"},
        "Выполнена": {"type": "Булево", "description": "Признак выполнения задачи"},
        "БизнесПроцесс": {"type": "БизнесПроцессСсылка.<Имя бизнес-процесса>", "description": "Бизнес-процесс задачи"},
        "ТочкаМаршрута": {"type": "ТочкаМаршрутаБизнесПроцессаСсылка.<Имя бизнес-процесса>", "description": "Точка маршрута"},
    },
}

_OWNER_REF_TYPE = (
    "СправочникСсылка.<Имя справочника> | ПланВидовХарактеристикСсылка.<Имя плана видов характеристик> | "
    "ПланСчетовСсылка.<Имя плана счетов> | ПланВидовРасчетаСсылка.<Имя плана видов расчета> | "
    "ПланОбменаСсылка.<Имя плана обмена> | Неопределено"
)


def _find_standard_attribute(object_full_name: str, attribute_name: str) -> Optional[Dict[str, Any]]:
    """Ищет стандартный реквизит по типу объекта и имени (без учета регистра).
    Возвращает {'name', 'type', 'description'} с подставленным контекстным типом."""
    if "." not in object_full_name:
        return None
    type_part, obj_part = object_full_name.split(".", 1)
    attributes = _STANDARD_ATTRIBUTES.get(type_part)
    if not attributes:
        return None
    wanted = attribute_name.strip().lower()
    for std_name, info in attributes.items():
        if std_name.lower() != wanted:
            continue
        attr_type = info["type"]
        if attr_type == "auto_ref":
            attr_type = f"{_PLURAL_TO_SINGULAR.get(type_part, type_part)}Ссылка.{obj_part}"
        elif attr_type == "owner_ref":
            attr_type = _OWNER_REF_TYPE
        elif attr_type == "document_ref":
            attr_type = "ДокументСсылка.<Имя документа>"
        return {"name": std_name, "type": attr_type, "description": info["description"]}
    return None


# ============================================================================
# Helper Functions
# ============================================================================

def parse_metadata(metadata_value: Any) -> Dict[str, Any]:
    """
    Safely parse metadata field which can be:
    - dict (expected)
    - str (JSON string from asyncpg)
    - None

    Returns dict
    """
    if metadata_value is None:
        return {}

    if isinstance(metadata_value, dict):
        return metadata_value

    if isinstance(metadata_value, str):
        try:
            return json.loads(metadata_value)
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"Failed to parse metadata JSON string: {e}")
            return {}

    logger.warning(f"Unexpected metadata type: {type(metadata_value)}")
    return {}


# ============================================================================
# Pydantic Models для Tools
# ============================================================================


class IndexUnavailableError(Exception):
    """Индекс нельзя использовать для поиска (например, проиндексирован другой моделью эмбеддингов).
    Текст исключения — готовое сообщение для пользователя инструмента."""


class ReferenceNotLoadedError(IndexUnavailableError):
    """Справочник не загружен. Текст — сообщение с адресом страницы «Справочники» (PUBLIC_WEB_URL)."""

    def __init__(self, kind: str, loading_percent=None):
        from .settings import get_public_web_url
        if loading_percent is None:
            super().__init__(not_loaded_message(kind, get_public_web_url()))
        else:
            super().__init__(loading_message(kind, loading_percent))
        self.kind = kind
        self.loading = loading_percent is not None


def raise_for_status(response: httpx.Response) -> None:
    """raise_for_status, но два ответа indexing_api передаются пользователю как есть: 404 с кодом
    reference_not_loaded (справочника нет) и 409 (коллекция проиндексирована другой моделью)."""
    if response.status_code == 404:
        try:
            body = response.json()
        except Exception:
            body = {}
        if isinstance(body, dict) and body.get("error") == "reference_not_loaded" and body.get("reference"):
            raise ReferenceNotLoadedError(body["reference"], body.get("loading_percent"))
    if response.status_code == 409:
        try:
            detail = response.json().get("detail")
        except Exception:
            detail = None
        raise IndexUnavailableError(detail or "Индекс поиска недоступен: требуется переиндексация")
    response.raise_for_status()


class MetadataSearchResult(BaseModel):
    """Результат поиска по метаданным"""
    object_type: str = Field(..., description="Тип объекта (Справочник, Документ, и т.д.)")
    object_name: str = Field(..., description="Имя объекта")
    full_name: str = Field(..., description="Полное имя (Справочник.Номенклатура)")
    synonym: Optional[str] = Field(None, description="Синоним объекта")
    comment: Optional[str] = Field(None, description="Комментарий")
    subsystems: List[str] = Field(default_factory=list, description="Подсистемы")
    score: float = Field(..., description="Релевантность (0-1)")
    config_name: str = Field(..., description="Имя конфигурации")


class ConfigurationInfo(BaseModel):
    """Информация о конфигурации"""
    id: str = Field(..., description="UUID конфигурации")
    name: str = Field(..., description="Имя конфигурации")
    display_name: Optional[str] = Field(None, description="Отображаемое имя")
    version: Optional[str] = Field(None, description="Версия")
    vendor: Optional[str] = Field(None, description="Поставщик")
    is_extension: bool = Field(False, description="Является расширением")
    objects_count: int = Field(0, description="Количество объектов метаданных")
    file_size_mb: float = Field(0.0, description="Размер файла в MB")
    indexed_at: Optional[str] = Field(None, description="Дата индексации")
    uploaded_by: Optional[str] = Field(None, description="Кто загрузил (имя пользователя)")


class ObjectDependency(BaseModel):
    """Зависимость объекта метаданных"""
    object_full_name: str = Field(..., description="Полное имя объекта")
    dependency_type: str = Field(..., description="Тип зависимости (uses, used_by, attribute, etc.)")
    target_object: str = Field(..., description="Целевой объект")
    description: Optional[str] = Field(None, description="Описание зависимости")


class ObjectDependencies(BaseModel):
    """Граф зависимостей объекта"""
    object_full_name: str = Field(..., description="Полное имя объекта")
    incoming: List[ObjectDependency] = Field(default_factory=list, description="Входящие зависимости")
    outgoing: List[ObjectDependency] = Field(default_factory=list, description="Исходящие зависимости")


class MethodParameter(BaseModel):
    """Параметр метода"""
    name: str = Field(..., description="Имя параметра")
    type: Optional[str] = Field(None, description="Тип параметра")
    description: Optional[str] = Field(None, description="Описание параметра")
    required: Optional[bool] = Field(None, description="Обязательный параметр")


class PlatformObjectMethod(BaseModel):
    """Метод или свойство объекта платформы"""
    name: str = Field(..., description="Имя метода/свойства")
    name_en: Optional[str] = Field(None, description="Английское имя")
    type: str = Field(..., description="Тип: object_method или object_property")
    syntax: Optional[str] = Field(None, description="Синтаксис")
    description: Optional[str] = Field(None, description="Описание")
    category: Optional[str] = Field(None, description="Категория")
    return_type: Optional[str] = Field(None, description="Возвращаемое значение")
    parameters: List[MethodParameter] = Field(default_factory=list, description="Параметры")
    examples: List[str] = Field(default_factory=list, description="Примеры кода")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


class PlatformObjectMethods(BaseModel):
    """Все методы и свойства объекта платформы"""
    object_name: str = Field(..., description="Имя объекта (например, ДокументОбъект)")
    total_count: int = Field(0, description="Общее количество методов и свойств")
    methods: List[PlatformObjectMethod] = Field(default_factory=list, description="Список методов")
    properties: List[PlatformObjectMethod] = Field(default_factory=list, description="Список свойств")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


class PlatformDocSearchResult(BaseModel):
    """Результат поиска по документации платформы"""
    title: str = Field(..., description="Заголовок")
    content: str = Field(..., description="Содержимое документа")
    category: Optional[str] = Field(None, description="Категория документа")
    platform_version: Optional[str] = Field(None, description="Версия платформы")
    score: float = Field(..., description="Релевантность (0-1)")
    object_name: Optional[str] = Field(None, description="Имя объекта (если применимо)")
    element_type: Optional[str] = Field(None, description="Тип элемента (method, property, object)")


class PlatformMethodInfo(BaseModel):
    """Информация о методе платформы"""
    found: bool = Field(..., description="Найден ли метод")
    method_name: Optional[str] = Field(None, description="Имя метода")
    name_en: Optional[str] = Field(None, description="Английское имя")
    object_name: Optional[str] = Field(None, description="Объект, к которому относится метод")
    syntax: Optional[str] = Field(None, description="Синтаксис вызова")
    description: Optional[str] = Field(None, description="Описание")
    parameters: List[MethodParameter] = Field(default_factory=list, description="Параметры метода")
    return_type: Optional[str] = Field(None, description="Возвращаемое значение")
    examples: List[str] = Field(default_factory=list, description="Примеры использования")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


# ============================================================================
# NEW: Platform Type, Enumeration, Constant Models
# ============================================================================


class PlatformTypeInfo(BaseModel):
    """Информация о типе данных платформы"""
    found: bool = Field(..., description="Найден ли тип")
    type_name: Optional[str] = Field(None, description="Имя типа")
    name_en: Optional[str] = Field(None, description="Английское имя")
    description: Optional[str] = Field(None, description="Описание типа")
    methods: List[str] = Field(default_factory=list, description="Методы типа")
    properties: List[Dict[str, Any]] = Field(default_factory=list, description="Свойства типа")
    examples: List[str] = Field(default_factory=list, description="Примеры использования")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


class PlatformEnumerationValue(BaseModel):
    """Значение перечисления платформы"""
    name: str = Field(..., description="Имя значения")
    name_en: Optional[str] = Field(None, description="Английское имя")
    description: Optional[str] = Field(None, description="Описание значения")


class PlatformEnumerationInfo(BaseModel):
    """Информация о перечислении платформы"""
    found: bool = Field(..., description="Найдено ли перечисление")
    enum_name: Optional[str] = Field(None, description="Имя перечисления")
    name_en: Optional[str] = Field(None, description="Английское имя")
    description: Optional[str] = Field(None, description="Описание перечисления")
    values: List[PlatformEnumerationValue] = Field(default_factory=list, description="Значения перечисления")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


class PlatformConstantInfo(BaseModel):
    """Информация о константе глобального контекста"""
    found: bool = Field(..., description="Найдена ли константа")
    constant_name: Optional[str] = Field(None, description="Имя константы")
    name_en: Optional[str] = Field(None, description="Английское имя")
    type: Optional[str] = Field(None, description="Тип константы")
    description: Optional[str] = Field(None, description="Описание")
    examples: List[str] = Field(default_factory=list, description="Примеры использования")
    platform_version: Optional[str] = Field(None, description="Версия платформы")


# ============================================================================
# Code Check Models
# ============================================================================


class CodeCheckLinterDiagnostic(BaseModel):
    """Diagnostic from BSL Language Server"""
    severity: str = Field(..., description="Error, Warning, or Information")
    message: str = Field(..., description="Diagnostic message")
    line: int = Field(..., description="Line number (1-based)")
    column: Optional[int] = Field(None, description="Column number")
    code: Optional[str] = Field(None, description="Diagnostic code")


class CodeCheckAIAnalysis(BaseModel):
    """AI analysis result from code.1c.ai"""
    available: bool = Field(..., description="Whether AI analysis was performed")
    summary: Optional[str] = Field(None, description="Brief summary")
    issues: List[str] = Field(default_factory=list, description="Found issues")
    recommendations: List[str] = Field(default_factory=list, description="Recommendations")
    severity: Optional[str] = Field(None, description="Overall severity")
    raw_response: Optional[str] = Field(None, description="Full AI response text")


class V8StdItem(BaseModel):
    """Standard/diagnostic page from v8std.ru"""
    page_id: str
    title: str
    url: str
    snippet: Optional[str] = None
    match_reason: Optional[str] = None


class V8StdResult(BaseModel):
    """Standards lookup result against v8std.ru"""
    available: bool = Field(True)
    items: List[V8StdItem] = Field(default_factory=list)
    diagnostic_links: List[V8StdItem] = Field(default_factory=list)
    skipped_reason: Optional[str] = Field(None)
    reference_notice: Optional[str] = Field(
        None, description="Справочник стандартов не загружен или требует переиндексации (текст для пользователя)")


class CodeCheckResult(BaseModel):
    """Complete code check result"""
    ai_analysis: CodeCheckAIAnalysis
    linter_diagnostics: List[CodeCheckLinterDiagnostic] = Field(default_factory=list)
    linter_available: bool = Field(False)
    ai_skipped_reason: Optional[str] = Field(None)
    linter_skipped_reason: Optional[str] = Field(None)
    v8std_result: Optional[V8StdResult] = Field(None)


# ============================================================================
# MCP Tools Implementation
# ============================================================================

CHECK_1C_CODE_TOTAL_TIMEOUT = 28.0  # Оставляем 2с запаса до MCP client timeout 30s


COLLECTOR_SCRIPT_PATH = "/collector/onemcp_collect.py"


def collector_instructions(public_web_url: str) -> str:
    """Инструкция агенту по сборке справочника БСП и паттернов из XML-выгрузки пользователя.

    Сервер исходный код пользователя не видит: сборку выполняет скрипт на машине пользователя, а
    обобщение кода в паттерны — сам агент. public_web_url — PUBLIC_WEB_URL; пустой — адрес
    неизвестен, и придумывать его нельзя: агент должен спросить пользователя."""
    base = (public_web_url or "").strip().rstrip("/")
    if base:
        address = (
            f"Адрес веб-интерфейса OneMCP: {base}\n"
            f"Скрипт: {base}{COLLECTOR_SCRIPT_PATH}")
        web = base
    else:
        address = (
            "Адрес веб-интерфейса OneMCP на сервере не задан (PUBLIC_WEB_URL), поэтому ссылку на скрипт "
            "построить нельзя. СНАЧАЛА спросите у пользователя адрес веб-интерфейса OneMCP (тот, что он "
            f"открывает в браузере, например http://onemcp.lan:8001). Скрипт лежит по адресу <адрес>{COLLECTOR_SCRIPT_PATH}. "
            "Адрес не угадывайте и не подставляйте по умолчанию.")
        web = "<адрес веб-интерфейса>"
    return f"""# Сбор методов БСП и паттернов кода из выгрузки конфигурации

Сервер не видит исходники пользователя. Справочник собирается на машине пользователя скриптом, а паттерны обобщаете вы сами: ваша работа заменяет LLM на сервере. Нужен Python 3.9+ (сторонние пакеты не нужны).

{address}

## Предупреждение
Загрузка ЗАМЕНЯЕТ текущий справочник соответствующего вида целиком (методы БСП или паттерны кода). Перед загрузкой получите подтверждение пользователя.

## Шаги

1. Спросите у пользователя путь к XML-выгрузке конфигурации. Выгрузка делается в Конфигураторе: Конфигурация → Выгрузить конфигурацию в файлы. В каталоге должны быть CommonModules, Configuration.xml и т.д. Текстовый «Отчёт по конфигурации» не подходит.

2. Скачайте скрипт в рабочий каталог (не в каталог выгрузки), например:
   curl -fsSL {web}{COLLECTOR_SCRIPT_PATH} -o onemcp_collect.py
   Скрипт открыт без токена. Прочитайте его при желании: он читает выгрузку и пишет файлы в --out, больше ничего не делает; в сеть ходит только подкоманда upload и только на адрес, который вы укажете.

3. Извлеките данные:
   python onemcp_collect.py extract --src "<каталог выгрузки>" --out ./onemcp_out
   (на Windows может понадобиться `py` вместо `python`). Параметры: --per-type (примеров на тип, по умолчанию 5), --min-lines/--max-lines (размер процедур). Скрипт создаст:
   - onemcp_out/bsp_common_modules.zip: общие модули для справочника БСП;
   - onemcp_out/candidates/index.json: типы кандидатов (task_type -> title, module_type, module_path, found, file);
   - onemcp_out/candidates/<task_type>.md: реальные примеры кода одного типа.
   Выгрузка большой: extract может идти минуту и дольше.

4. Паттерны кода. Читайте candidates/index.json, затем ПО ОДНОМУ файлу candidates/<task_type>.md (не загружайте все файлы в контекст сразу). Типов может быть несколько десятков: предложите пользователю начать с самых частых (поле found) и уточните, сколько типов обработать. Для каждого типа напишите обобщённый паттерн:
   - skeleton (10-25 строк): минимальный каркас без бизнес-логики, ключевые вызовы платформы, комментарии на местах бизнес-логики;
   - example (30-80 строк): полноценный рабочий пример с типовой логикой, обобщённые имена (Номенклатура, Контрагент, Организация), типовые проверки и обработка ошибок;
   - when_to_use: конкретные сценарии, в каких объектах и бизнес-процессах применяется;
   - key_points: список критичных моментов и используемых API платформы;
   - common_mistakes: список реальных ошибок и подводных камней;
   - related_patterns (необязательно): task_type других паттернов из этого же набора;
   - api_calls (необязательно): методы и объекты платформы, которые использует паттерн;
   - module_type и module_path: возьмите из index.json (module_type и module_path этого типа);
   - title: короткое название.
   Требования: без специфичной бизнес-логики конкретной конфигурации (названия её регистров, реквизитов, подсистем заменяйте обобщёнными); код не копируйте дословно: пишите обобщение; код на русском синтаксисе 1С, как в примерах.

5. Соберите code_patterns.json (UTF-8):
   {{"metadata": {{"total_patterns": <число паттернов>, "generated_at": "<ISO 8601, например 2026-01-31T12:00:00>", "generator": "<ваше имя, например Claude Code>", "source": "<название и версия конфигурации>", "description": "<одна строка>"}}, "patterns": {{"<task_type>": {{"title": "...", "when_to_use": "...", "skeleton": "...", "example": "...", "key_points": ["..."], "common_mistakes": ["..."], "related_patterns": ["..."], "api_calls": ["..."], "module_type": "...", "module_path": "..."}}}}}}
   Имя паттерна (task_type) — только латиница, цифры, _ и -; используйте ключи из index.json. total_patterns должно совпадать с числом паттернов.

6. Проверьте файл:
   python onemcp_collect.py validate code_patterns.json
   При ошибке исправьте файл по тексту сообщения и проверьте снова. Код возврата 0 — файл годится.

7. Загрузка. Покажите пользователю, что будет загружено (число модулей в bsp_common_modules.zip, число паттернов), напомните про замену справочника и предложите два варианта:
   а) Загрузите сами:
      python onemcp_collect.py upload --url {web} --kind bsp_docs --file onemcp_out/bsp_common_modules.zip
      python onemcp_collect.py upload --url {web} --kind code_patterns --file code_patterns.json
      Если сервер работает с токенами (AUTH_MODE=token), нужен токен доступа: тот же, что вы используете для подключения к MCP (ACCESS_TOKENS сервера), скрипт берёт его из переменной окружения ONEMCP_TOKEN. Если переменной нет, попросите пользователя задать её в своей оболочке. Токен не печатайте в выводе и не записывайте в файлы; ключ --token оставляйте на крайний случай, он виден в списке процессов. Без токена сервер ответит 401 (при AUTH_MODE=none токен не нужен). Загрузка БСП идёт долго (для крупной конфигурации десятки минут); скрипт ждёт и печатает прогресс. Если индексация уже идёт, сервер ответит 409: дождитесь её конца.
   б) Пользователь загружает вручную: на странице «Справочники» веб-интерфейса ({web}/#/references) загрузить bsp_common_modules.zip в «Справочник БСП» и code_patterns.json в «Паттерны кода». Скажите, где лежат файлы (абсолютные пути).

8. После загрузки проверьте результат вызовом search_bsp_methods и get_1c_code_pattern (без параметров показывает каталог паттернов).
"""


class MCPTools:
    """Реализация MCP инструментов для OneMCP"""

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        indexing_api_url: str = "http://indexing_api:8011"
    ):
        self.db_pool = db_pool
        self.indexing_api_url = indexing_api_url.rstrip('/')
        self.http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
        )
        # v8std_lookup инжектится извне после инициализации (см. set_v8std_lookup).
        # Если None — v8std-ветка в check_1c_code пропускается.
        self.v8std_lookup = None

    def set_v8std_lookup(self, lookup) -> None:
        """Внедряет V8StdLookup. Вынесено в отдельный метод, т.к.
        RetrievalRules.load() требует наличия файла retrieval-rules.yml
        и инициализируется в lifespan приложения отдельно от db_pool."""
        self.v8std_lookup = lookup

    async def close(self):
        """Закрытие HTTP клиента"""
        await self.http_client.aclose()

    async def search_configuration_metadata(
        self,
        team_id: str,
        query: str,
        config_name: Optional[str] = None,
        top_k: int = 5,
        filters: Optional[Dict[str, Any]] = None
    ) -> List[MetadataSearchResult]:
        """
        Семантический поиск по метаданным конфигурации 1С

        Args:
            team_id: UUID команды (получен из API ключа)
            query: Поисковый запрос (например: "Справочник Номенклатура")
            config_name: Фильтр по конкретной конфигурации (опционально)
            top_k: Количество результатов (по умолчанию 5)
            filters: Дополнительные фильтры (object_type, subsystem, и т.д.)

        Returns:
            Список найденных объектов метаданных с релевантностью

        Raises:
            HTTPException: При ошибках поиска
        """
        logger.info(
            f"MCP Tool: search_configuration_metadata - "
            f"team={team_id}, query='{query}', config={config_name}"
        )

        # Вызов Indexing API для поиска
        try:
            request_data = {
                "team_id": team_id,
                "query": query,
                "config_name": config_name,
                "top_k": top_k,
                "filters": filters or {}
            }
            logger.info(f"Sending to indexing API: {request_data}")

            response = await self.http_client.post(
                f"{self.indexing_api_url}/search",
                json=request_data
            )
            raise_for_status(response)
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Search failed: {data}")

            # Преобразуем результаты в Pydantic модели
            results = []
            for item in data.get('results', []):
                # Защита от None значений для обязательных полей
                # Важно: используем явное преобразование None -> '' для Pydantic validation
                object_type = item.get('object_type')
                object_name = item.get('object_name')
                full_name = item.get('full_name')
                config_name = item.get('config_name')
                subsystems = item.get('subsystems')

                results.append(MetadataSearchResult(
                    object_type=object_type if object_type is not None else '',
                    object_name=object_name if object_name is not None else '',
                    full_name=full_name if full_name is not None else '',
                    synonym=item.get('synonym'),
                    comment=item.get('comment'),
                    subsystems=subsystems if subsystems is not None else [],
                    score=item.get('score', 0.0),
                    config_name=config_name if config_name is not None else ''
                ))

            logger.info(f"Search completed: {len(results)} results found")
            return results

        except httpx.HTTPError as e:
            logger.error(f"HTTP error during search: {e}")
            raise Exception(f"Search service error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during search: {e}")
            raise

    async def list_team_configurations(
        self,
        team_id: str
    ) -> List[ConfigurationInfo]:
        """
        Список всех конфигураций команды

        Args:
            team_id: UUID команды

        Returns:
            Список конфигураций с метаданными
        """
        logger.info(f"MCP Tool: list_team_configurations - team={team_id}")

        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT
                    c.id,
                    c.name,
                    c.display_name,
                    c.version,
                    c.vendor,
                    c.is_extension,
                    c.objects_count,
                    c.file_size_bytes,
                    c.indexed_at,
                    c.uploaded_by
                FROM configurations c
                WHERE c.team_id = $1
                ORDER BY c.created_at DESC
            """, team_id)

            configs = []
            for row in rows:
                configs.append(ConfigurationInfo(
                    id=str(row['id']),
                    name=row['name'],
                    display_name=row['display_name'],
                    version=row['version'],
                    vendor=row['vendor'],
                    is_extension=row['is_extension'],
                    objects_count=row['objects_count'] or 0,
                    file_size_mb=round((row['file_size_bytes'] or 0) / 1024 / 1024, 2),
                    indexed_at=row['indexed_at'].isoformat() if row['indexed_at'] else None,
                    uploaded_by=row['uploaded_by']
                ))

            logger.info(f"Found {len(configs)} configurations for team {team_id}")
            return configs

    async def get_object_dependencies(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str,
        direction: str = "both"
    ) -> ObjectDependencies:
        """
        Получение зависимостей объекта метаданных

        Args:
            team_id: UUID команды
            config_name: Имя конфигурации
            object_full_name: Полное имя объекта (например: "Справочник.Номенклатура")
            direction: Направление ("incoming", "outgoing", "both")

        Returns:
            Граф зависимостей объекта
        """
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)
        logger.info(
            f"MCP Tool: get_object_dependencies - "
            f"team={team_id}, config={config_name}, object={object_full_name}"
        )

        async with self.db_pool.acquire() as conn:
            # Получаем конфигурацию
            config = await conn.fetchrow("""
                SELECT id, name
                FROM configurations
                WHERE team_id = $1 AND name = $2
                LIMIT 1
            """, team_id, config_name)

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team")

            config_id = config['id']

            # Связи хранятся в metadata_relations под разными формами имени:
            # исходящие — «Справочники.X», входящие — «Справочник.X»; берём обе
            singular_name = singular_object_full_name(object_full_name)
            name_variants = list(dict.fromkeys([object_full_name, singular_name]))

            relation_rows = await conn.fetch("""
                SELECT object_full_name, relations
                FROM metadata_relations
                WHERE team_id = $1 AND config_id = $2
                  AND object_full_name = ANY($3::text[])
            """, team_id, config_id, name_variants)

            incoming = []
            outgoing = []
            seen_incoming = set()
            seen_outgoing = set()

            for relations_row in relation_rows:
                if not relations_row['relations']:
                    continue
                # Парсим relations (JSONB может вернуться как строка или dict)
                relations_data = relations_row['relations']
                if isinstance(relations_data, str):
                    try:
                        relations_obj = json.loads(relations_data)
                    except (json.JSONDecodeError, ValueError):
                        logger.warning(
                            f"Failed to parse relations JSON for object {relations_row['object_full_name']}"
                        )
                        relations_obj = {}
                elif isinstance(relations_data, dict):
                    relations_obj = relations_data
                else:
                    relations_obj = {}

                # Новая структура: {"incoming": [...], "outgoing": [...]}
                if direction in ['incoming', 'both']:
                    for rel in relations_obj.get('incoming', []):
                        source = normalize_object_full_name(rel.get('source', ''))
                        key = (rel.get('type', ''), source, rel.get('description'))
                        if key in seen_incoming:
                            continue
                        seen_incoming.add(key)
                        incoming.append(ObjectDependency(
                            object_full_name=object_full_name,
                            dependency_type=rel.get('type', ''),
                            target_object=source,
                            description=rel.get('description')
                        ))

                if direction in ['outgoing', 'both']:
                    for rel in relations_obj.get('outgoing', []):
                        target = normalize_object_full_name(rel.get('target', ''))
                        key = (rel.get('type', ''), target, rel.get('description'))
                        if key in seen_outgoing:
                            continue
                        seen_outgoing.add(key)
                        outgoing.append(ObjectDependency(
                            object_full_name=object_full_name,
                            dependency_type=rel.get('type', ''),
                            target_object=target,
                            description=rel.get('description')
                        ))

            logger.info(
                f"Dependencies found: incoming={len(incoming)}, outgoing={len(outgoing)}"
            )

            return ObjectDependencies(
                object_full_name=object_full_name,
                incoming=incoming,
                outgoing=outgoing
            )

    async def get_configuration_stats(
        self,
        team_id: str,
        config_name: str
    ) -> Dict[str, Any]:
        """
        Получение статистики по конфигурации (вспомогательный метод)

        Args:
            team_id: UUID команды
            config_name: Имя конфигурации

        Returns:
            Статистика конфигурации
        """
        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT
                    name,
                    display_name,
                    version,
                    objects_count,
                    file_size_bytes,
                    indexed_at,
                    (
                        SELECT COUNT(*)
                        FROM metadata_relations mr
                        WHERE mr.config_id = c.id
                    ) as relations_count
                FROM configurations c
                WHERE c.team_id = $1 AND c.name = $2
                LIMIT 1
            """, team_id, config_name)

            if not row:
                raise Exception(f"Configuration '{config_name}' not found")

            return {
                'name': row['name'],
                'display_name': row['display_name'],
                'version': row['version'],
                'objects_count': row['objects_count'] or 0,
                'file_size_mb': round((row['file_size_bytes'] or 0) / 1024 / 1024, 2),
                'relations_count': row['relations_count'] or 0,
                'indexed_at': row['indexed_at'].isoformat() if row['indexed_at'] else None
            }

    # ========================================================================
    # NEW DETAILED METADATA METHODS
    # ========================================================================

    async def list_object_attributes(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> List[Dict[str, Any]]:
        """Get attributes (реквизиты) for a metadata object"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)

        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team '{team_id}'")

            rows = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'attribute'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            attributes = []
            for row in rows:
                # Парсим metadata (может быть dict, str или None)
                metadata = parse_metadata(row['metadata'])

                # Безопасное извлечение данных с значениями по умолчанию
                attributes.append({
                    'name': row['entity_name'] or '',
                    'synonym': metadata.get('synonym') or '',
                    'type': metadata.get('type_description') or '',
                    'comment': metadata.get('comment') or '',
                    'usage': metadata.get('usage') or '',
                    'indexing': metadata.get('indexing') or False,
                    'full_text_search': metadata.get('full_text_search') or False,
                    'check_filling': metadata.get('check_filling') or False,
                    'guid': row['guid'] or ''
                })

            return attributes

    async def list_tabular_sections(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> List[Dict[str, Any]]:
        """Get tabular sections for a metadata object"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)

        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team '{team_id}'")

            ts_rows = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'tabular_section'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            tabular_sections = []
            for ts_row in ts_rows:
                # Парсим metadata (может быть dict, str или None)
                metadata = parse_metadata(ts_row['metadata'])

                # Get attributes of this tabular section
                attr_rows = await conn.fetch("""
                    SELECT entity_name, metadata, guid
                    FROM metadata_details
                    WHERE config_id = $1
                      AND object_full_name = $2
                      AND entity_type = 'tabular_section_attribute'
                      AND parent_entity_name = $3
                    ORDER BY entity_name
                """, config['id'], object_full_name, ts_row['entity_name'])

                attributes = []
                for attr_row in attr_rows:
                    # Парсим metadata атрибутов табличной части
                    attr_metadata = parse_metadata(attr_row['metadata'])
                    attributes.append({
                        'name': attr_row['entity_name'] or '',
                        'synonym': attr_metadata.get('synonym') or '',
                        'type': attr_metadata.get('type_description') or '',
                        'guid': attr_row['guid'] or ''
                    })

                tabular_sections.append({
                    'name': ts_row['entity_name'] or '',
                    'synonym': metadata.get('synonym') or '',
                    'comment': metadata.get('comment') or '',
                    'usage': metadata.get('usage') or '',
                    'attributes': attributes,
                    'guid': ts_row['guid'] or ''
                })

            return tabular_sections

    async def get_object_structure(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> Dict[str, Any]:
        """Get complete structure of a metadata object"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)
        attributes = await self.list_object_attributes(team_id, config_name, object_full_name)
        tabular_sections = await self.list_tabular_sections(team_id, config_name, object_full_name)

        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            # Forms
            forms = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'form'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            # Commands
            commands = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'command'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            # Resources
            resources = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'resource'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            # Dimensions
            dimensions = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'dimension'
                ORDER BY entity_name
            """, config['id'], object_full_name)

        return {
            'object_full_name': object_full_name,
            'attributes': attributes,
            'tabular_sections': tabular_sections,
            'forms': [{'name': f['entity_name'], **parse_metadata(f['metadata'])} for f in forms],
            'commands': [{'name': c['entity_name'], **parse_metadata(c['metadata'])} for c in commands],
            'resources': [{'name': r['entity_name'], **parse_metadata(r['metadata'])} for r in resources],
            'dimensions': [{'name': d['entity_name'], **parse_metadata(d['metadata'])} for d in dimensions]
        }

    async def get_attribute_type(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str,
        attribute_name: str
    ) -> Dict[str, Any]:
        """Get type information for an attribute"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        if not attribute_name or not attribute_name.strip():
            raise ValueError("attribute_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)
        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found")

            row = await conn.fetchrow("""
                SELECT metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'attribute'
                  AND entity_name = $3
            """, config['id'], object_full_name, attribute_name)

            if not row:
                # Стандартные реквизиты (Код, Наименование, Дата, ...) в выгрузке
                # отсутствуют и не индексируются — отвечаем из справочной таблицы
                standard = _find_standard_attribute(object_full_name, attribute_name)
                if standard:
                    return {
                        'object_full_name': object_full_name,
                        'attribute_name': standard['name'],
                        'synonym': '',
                        'type_description': standard['type'],
                        'usage': None,
                        'indexing': None,
                        'full_text_search': None,
                        'check_filling': None,
                        'comment': (
                            f"Стандартный реквизит: {standard['description']}. "
                            "В выгрузке конфигурации не описывается, тип дан по справке платформы."
                        ),
                        'guid': '',
                        'standard': True,
                    }
                raise Exception(f"Attribute '{attribute_name}' not found in '{object_full_name}'")

            metadata = parse_metadata(row['metadata'])
            return {
                'object_full_name': object_full_name,
                'attribute_name': attribute_name,
                'synonym': metadata.get('synonym') or '',
                'type_description': metadata.get('type_description'),
                'usage': metadata.get('usage'),
                'indexing': metadata.get('indexing'),
                'full_text_search': metadata.get('full_text_search'),
                'check_filling': metadata.get('check_filling'),
                'comment': metadata.get('comment') or '',
                'guid': row['guid'] or ''
            }

    async def find_attributes_by_type(
        self,
        team_id: str,
        config_name: str,
        type_pattern: str
    ) -> List[Dict[str, Any]]:
        """Find all attributes with specified type"""
        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found")

            rows = await conn.fetch("""
                SELECT
                    object_full_name,
                    entity_name,
                    parent_entity_name,
                    metadata->>'type_description' as type_description
                FROM metadata_details
                WHERE config_id = $1
                  AND entity_type IN ('attribute', 'tabular_section_attribute')
                  AND metadata->>'type_description' LIKE $2
                ORDER BY object_full_name, entity_name
            """, config['id'], f'%{type_pattern}%')

            return [
                {
                    'object_full_name': row['object_full_name'],
                    'attribute_name': row['entity_name'],
                    'parent_entity': row['parent_entity_name'],
                    'type_description': row['type_description']
                }
                for row in rows
            ]

    async def find_objects_using_object(
        self,
        team_id: str,
        config_name: str,
        target_object: str
    ) -> List[Dict[str, Any]]:
        """Find all objects that use the target object"""
        target_object = normalize_object_full_name(target_object or "")
        if not target_object:
            raise ValueError("target_object cannot be empty")
        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found")

            # Тип в type_description может быть записан в любой форме:
            # «Справочники.X», «Справочник.X», «СправочникСсылка.X»
            canonical = target_object
            patterns = [f"%{canonical}%"]
            if "." in canonical:
                type_part, obj_part = canonical.split(".", 1)
                singular_type = _PLURAL_TO_SINGULAR.get(type_part, type_part)
                patterns.append(f"%{singular_type}.{obj_part}%")
                patterns.append(f"%{singular_type}Ссылка.{obj_part}%")

            # Определяемые типы, в состав которых входит цель
            defined_types = await self._defined_types_containing_target(
                conn, config['id'], canonical
            )
            for dt_name in defined_types:
                patterns.append(f"%ОпределяемыйТип.{dt_name}%")
            patterns = list(dict.fromkeys(patterns))

            rows = await conn.fetch("""
                SELECT DISTINCT
                    object_full_name,
                    entity_type,
                    entity_name,
                    parent_entity_name,
                    metadata->>'type_description' as type_description
                FROM metadata_details
                WHERE config_id = $1
                  AND entity_type IN ('attribute', 'tabular_section_attribute', 'dimension', 'resource')
                  AND metadata->>'type_description' LIKE ANY($2::text[])
                ORDER BY object_full_name, entity_type, entity_name
            """, config['id'], patterns)

            # LIKE ищет подстроку; отсекаем совпадения с более длинными именами
            exact_names = [p.strip('%') for p in patterns]
            rows = [
                row for row in rows
                if _mentions_name(row['type_description'] or '', exact_names)
            ]

            results = []
            for row in rows:
                usage_info = {
                    'object_full_name': row['object_full_name'],
                    'usage_type': row['entity_type'],
                    'entity_name': row['entity_name'],
                    'type_description': row['type_description']
                }

                if row['parent_entity_name']:
                    usage_info['description'] = f"Attribute '{row['entity_name']}' in tabular section '{row['parent_entity_name']}'"
                else:
                    usage_info['description'] = f"Attribute '{row['entity_name']}'"

                type_description = row['type_description'] or ""
                via = [dt for dt in defined_types if _mentions_name(type_description, [f"ОпределяемыйТип.{dt}"])]
                if via:
                    usage_info['description'] += " (через " + ", ".join(
                        f"ОпределяемыйТип.{dt}" for dt in via
                    ) + ")"

                results.append(usage_info)

            return results

    async def _defined_types_containing_target(
        self, conn, config_id: str, canonical: str
    ) -> List[str]:
        """Имена определяемых типов, в составе которых есть целевой объект.

        Состав хранится в metadata_objects.metadata->'type_composition'
        («СправочникСсылка.X», «ОпределяемыйТип.W», ...); сравнение — по всем
        формам имени цели (Справочники.X / Справочник.X / СправочникСсылка.X).
        Вложенные определяемые типы раскрываются транзитивно."""
        if "." not in canonical:
            return []
        type_part, obj_part = canonical.split(".", 1)
        singular_type = _PLURAL_TO_SINGULAR.get(type_part, type_part)
        target_forms = {
            canonical,
            f"{singular_type}.{obj_part}",
            f"{singular_type}Ссылка.{obj_part}",
        }
        rows = await conn.fetch("""
            SELECT object_name, metadata->'type_composition' AS composition
            FROM metadata_objects
            WHERE config_id = $1 AND object_type = 'ОпределяемыеТипы'
        """, config_id)

        compositions: Dict[str, List[str]] = {}
        for row in rows:
            composition = row['composition']
            if isinstance(composition, str):
                try:
                    composition = json.loads(composition)
                except (json.JSONDecodeError, ValueError):
                    composition = None
            if isinstance(composition, list):
                compositions[row['object_name']] = [str(c) for c in composition]

        def contains_target(name: str, visiting: set) -> bool:
            if name in visiting:
                return False
            visiting.add(name)
            for element in compositions.get(name, []):
                if _mentions_name(element, target_forms):
                    return True
                for nested in re.findall(r'ОпределяемыйТип\.(\w+)', element):
                    if nested in compositions and contains_target(nested, visiting):
                        return True
            return False

        return sorted(name for name in compositions if contains_target(name, set()))

    async def list_forms(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> List[Dict[str, Any]]:
        """Get forms for a metadata object"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)

        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team '{team_id}'")

            rows = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'form'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            forms = []
            for row in rows:
                # Парсим metadata (может быть dict, str или None)
                metadata = parse_metadata(row['metadata'])
                forms.append({
                    'name': row['entity_name'] or '',
                    'synonym': metadata.get('synonym') or '',
                    'comment': metadata.get('comment') or '',
                    'form_type': metadata.get('form_type') or '',
                    'guid': row['guid'] or ''
                })

            return forms

    async def list_commands(
        self,
        team_id: str,
        config_name: str,
        object_full_name: str
    ) -> List[Dict[str, Any]]:
        """Get commands for a metadata object"""
        # Валидация входных параметров
        if not team_id or not team_id.strip():
            raise ValueError("team_id cannot be empty")
        if not config_name or not config_name.strip():
            raise ValueError("config_name cannot be empty")
        if not object_full_name or not object_full_name.strip():
            raise ValueError("object_full_name cannot be empty")
        object_full_name = normalize_object_full_name(object_full_name)

        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found for team '{team_id}'")

            rows = await conn.fetch("""
                SELECT entity_name, metadata, guid
                FROM metadata_details
                WHERE config_id = $1
                  AND object_full_name = $2
                  AND entity_type = 'command'
                ORDER BY entity_name
            """, config['id'], object_full_name)

            commands = []
            for row in rows:
                # Парсим metadata (может быть dict, str или None)
                metadata = parse_metadata(row['metadata'])
                commands.append({
                    'name': row['entity_name'] or '',
                    'synonym': metadata.get('synonym') or '',
                    'comment': metadata.get('comment') or '',
                    'guid': row['guid'] or ''
                })

            return commands

    async def find_by_guid(
        self,
        team_id: str,
        config_name: str,
        guid: str
    ) -> Dict[str, Any]:
        """Find metadata object or entity by GUID"""
        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found")

            # Search in metadata_details
            row = await conn.fetchrow("""
                SELECT
                    object_full_name,
                    entity_type,
                    entity_name,
                    parent_entity_name,
                    metadata
                FROM metadata_details
                WHERE config_id = $1 AND guid = $2
            """, config['id'], guid)

            if row:
                return {
                    'found': True,
                    'source': 'metadata_details',
                    'object_full_name': row['object_full_name'],
                    'entity_type': row['entity_type'],
                    'entity_name': row['entity_name'],
                    'parent_entity_name': row['parent_entity_name'],
                    'metadata': parse_metadata(row['metadata'])
                }

            # Search in metadata_objects
            obj_row = await conn.fetchrow("""
                SELECT
                    object_type,
                    object_name,
                    full_name,
                    synonym,
                    comment,
                    subsystem_path,
                    metadata
                FROM metadata_objects
                WHERE config_id = $1 AND guid = $2
            """, config['id'], guid)

            if obj_row:
                return {
                    'found': True,
                    'source': 'metadata_objects',
                    'entity_type': 'metadata_object',
                    'object_full_name': obj_row['full_name'],
                    'object_name': obj_row['object_name'],
                    'object_type': obj_row['object_type'],
                    'synonym': obj_row['synonym'],
                    'comment': obj_row['comment'],
                    'subsystem_path': obj_row['subsystem_path'],
                    'metadata': parse_metadata(obj_row['metadata'])
                }

            return {'found': False, 'guid': guid}

    async def list_objects_by_type(
        self,
        team_id: str,
        config_name: str,
        object_type: str
    ) -> List[Dict[str, Any]]:
        """Get all objects of specific type"""
        async with self.db_pool.acquire() as conn:
            config = await conn.fetchrow(
                "SELECT id FROM configurations WHERE team_id = $1 AND name = $2",
                team_id, config_name
            )

            if not config:
                raise Exception(f"Configuration '{config_name}' not found")

            rows = await conn.fetch("""
                SELECT object_type, object_name, full_name, synonym, comment, guid
                FROM metadata_objects
                WHERE config_id = $1 AND object_type = $2
                ORDER BY object_name
            """, config['id'], normalize_object_type(object_type))

            return [
                {
                    'object_type': row['object_type'],
                    'object_name': row['object_name'],
                    'full_name': row['full_name'],
                    'synonym': row['synonym'],
                    'comment': row['comment'],
                    'guid': row['guid']
                }
                for row in rows
            ]

    async def search_bsp_methods(
        self,
        query: str,
        bsp_version: Optional[str] = None,
        module_type: Optional[str] = None,
        subsystem: Optional[str] = None,
        exclude_deprecated: bool = True,
        limit: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Поиск методов в БСП (Библиотека Стандартных Подсистем)

        Args:
            query: Поисковый запрос (например: "работа с файлами")
            bsp_version: Фильтр по версии БСП (опционально, например: "3.1")
            module_type: Фильтр по типу модуля (опционально: "Клиент", "Сервер", "Общий" и т.д.)
            subsystem: Фильтр по подсистеме БСП (опционально: "РаботаСФайлами", "Пользователи" и т.д.)
            exclude_deprecated: Исключить устаревшие методы (по умолчанию True)
            limit: Количество результатов (по умолчанию 5)

        Returns:
            Список найденных методов БСП
        """
        # Валидация входных параметров
        if not query or not query.strip():
            raise ValueError("query cannot be empty")

        if limit < 1 or limit > 50:
            raise ValueError("Result limit must be between 1 and 50")

        logger.info(
            f"MCP Tool: search_bsp_methods - query='{query}', "
            f"bsp_version={bsp_version}, module_type={module_type}, subsystem={subsystem}"
        )

        try:
            # Вызов Indexing API для поиска по БСП
            request_data = {
                "query": query,
                "bsp_version": bsp_version,
                "module_type": module_type,
                "subsystem": subsystem,
                "exclude_deprecated": exclude_deprecated,
                "limit": limit
            }
            logger.info(f"Sending to indexing API: {request_data}")

            response = await self.http_client.post(
                f"{self.indexing_api_url}/bsp-docs/search",
                json=request_data
            )
            try:
                raise_for_status(response)
            except ReferenceNotLoadedError as e:
                # Набор инструментов БСП отложен (PLAN.md, п. 12): нет данных — пустой результат
                if e.loading:
                    raise
                return []
            data = response.json()

            if not data.get('success'):
                raise Exception(f"BSP search failed: {data}")

            results = data.get('results', [])
            logger.info(f"BSP search completed: {len(results)} results found")

            return results

        except httpx.HTTPError as e:
            logger.error(f"HTTP error during BSP search: {e}")
            raise Exception(f"BSP search service error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during BSP search: {e}")
            raise

    def _validate_query_param(self, query: str, param_name: str = "query") -> str:
        """Валидация и санитизация поискового запроса"""
        if not query or not query.strip():
            raise ValueError(f"{param_name} cannot be empty")
        # Санитизация: удаление потенциально опасных символов
        sanitized = query.strip()
        return sanitized

    def _validate_limit(self, limit: int, min_val: int = 1, max_val: int = 50) -> int:
        """Валидация лимита результатов"""
        if limit < min_val or limit > max_val:
            raise ValueError(f"Result limit must be between {min_val} and {max_val}")
        return limit

    async def search_platform_docs(
        self,
        query: str,
        platform_version: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 10
    ) -> List[PlatformDocSearchResult]:
        """
        Семантический поиск по документации платформы 1С:Предприятие

        Args:
            query: Поисковый запрос (например: "работа со строками", "методы HTTPСоединение")
            platform_version: Фильтр по версии платформы (опционально, например: "8.3.24")
            category: Фильтр по категории документации (опционально)
            limit: Количество результатов (по умолчанию 10, макс 50)

        Returns:
            Список найденных документов с релевантностью
        """
        # Валидация и санитизация входных параметров
        query = self._validate_query_param(query, "Поисковый запрос (query)")
        limit = self._validate_limit(limit)

        logger.info(
            f"MCP Tool: search_platform_docs - query='{query}', "
            f"platform_version={platform_version}, category={category}, limit={limit}"
        )

        try:
            # Вызов Indexing API для поиска по документации платформы
            request_data = {
                "query": query,
                "platform_version": platform_version,
                "category": category,
                "limit": limit
            }
            logger.info(f"Sending to indexing API: {request_data}")

            response = await self.http_client.post(
                f"{self.indexing_api_url}/platform-docs/search",
                json=request_data
            )
            raise_for_status(response)
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Platform docs search failed: {data}")

            # Преобразуем результаты в Pydantic модели
            results = []
            for item in data.get('results', []):
                # Безопасное получение полей с проверкой на None
                name_ru = item.get('name', '').strip() if item.get('name') else ''
                name_en = item.get('name_en', '').strip() if item.get('name_en') else ''

                # Формируем заголовок из name (русского имени) или name_en
                title = name_ru or name_en or 'Untitled'

                # Контент - берем описание
                content = item.get('description', '').strip() if item.get('description') else ''

                # Добавляем синтаксис в контент если есть
                syntax = item.get('syntax', '').strip() if item.get('syntax') else ''
                if syntax:
                    content = f"Синтаксис: {syntax}\n\n{content}"

                results.append(PlatformDocSearchResult(
                    title=title,
                    content=content,
                    category=item.get('category'),
                    platform_version=item.get('platform_version'),
                    score=item.get('score', 0.0),
                    object_name=item.get('object_name'),  # Теперь берем из результата
                    element_type=item.get('element_type') or item.get('category')
                ))

            logger.info(f"Platform docs search completed: {len(results)} results found")
            return results

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                logger.warning("Platform docs search rate limited")
                raise Exception("RATE_LIMITED")
            logger.error(f"HTTP error during platform docs search: {e}")
            raise Exception(f"Platform docs search service error: {str(e)}")
        except httpx.HTTPError as e:
            logger.error(f"HTTP error during platform docs search: {e}")
            raise Exception(f"Platform docs search service error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during platform docs search: {e}")
            raise

    async def _find_platform_docs_by_name(
        self, name: str, platform_version: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Точный поиск по имени через /platform-docs/find.

        Не фатален: эндпоинта может не быть в смешанном деплое, тогда вызывающий
        код продолжает семантическим поиском."""
        try:
            response = await self.http_client.post(
                f"{self.indexing_api_url}/platform-docs/find",
                json={"name": name, "platform_version": platform_version, "limit": 20}
            )
            raise_for_status(response)
            data = response.json()
            if not data.get('success'):
                return []
            return data.get('results', []) or []
        except IndexUnavailableError:
            raise   # справочник не загружен / требует переиндексации — не «эндпоинта нет», прятать нельзя
        except Exception as e:
            logger.warning(f"Exact name lookup for '{name}' failed, falling back to semantic search: {e}")
            return []

    async def get_platform_method(
        self,
        method_name: str,
        object_name: Optional[str] = None,
        platform_version: Optional[str] = None
    ) -> PlatformMethodInfo:
        """
        Проверка существования метода платформы и получение его параметров

        Args:
            method_name: Имя метода (например: "Записать", "ПолучитьДанные", "HTTPGet")
            object_name: Имя объекта, к которому относится метод (опционально, например: "ДокументОбъект")
            platform_version: Фильтр по версии платформы (опционально)

        Returns:
            Информация о методе: существование, параметры, возвращаемое значение, примеры
        """
        # Валидация и санитизация входных параметров
        method_name = self._validate_query_param(method_name, "Имя метода (method_name)")

        logger.info(
            f"MCP Tool: get_platform_method - method_name='{method_name}', "
            f"object_name={object_name}, platform_version={platform_version}"
        )

        try:
            # Формируем поисковый запрос
            search_query = method_name
            if object_name:
                search_query = f"{object_name}.{method_name}"

            # Сначала точный поиск по имени: агенты зовут метод голым именем
            # («Сообщить»), а семантика с порогом релевантности его может не вернуть
            results = await self._find_platform_docs_by_name(search_query, platform_version)
            # Точный поиск не знает, что нужен именно метод (имя может совпасть с типом
            # данных или свойством) — оставляем только документы методов
            method_doc_types = {"global_function", "global_procedure", "object_method", "object_constructor"}
            results = [r for r in results if r.get('doc_type') in method_doc_types]

            if not results:
                # Фолбэк: семантический поиск
                request_data = {
                    "query": search_query,
                    "platform_version": platform_version,
                    "element_type": "method",  # Фильтруем только методы
                    "limit": 10  # Берем несколько результатов для точности
                }
                logger.info(f"Searching for method: {request_data}")

                response = await self.http_client.post(
                    f"{self.indexing_api_url}/platform-docs/search",
                    json=request_data
                )
                raise_for_status(response)
                data = response.json()

                if not data.get('success'):
                    raise Exception(f"Method search failed: {data}")

                results = data.get('results', [])

            # Квалификатор object_name: оставляем только методы этого объекта
            if object_name:
                obj_prefix = object_name.strip().lower().rstrip(".") + "."
                results = [
                    r for r in results
                    if (r.get('name') or '').strip().lower().startswith(obj_prefix)
                    or (r.get('name_en') or '').strip().lower().startswith(obj_prefix)
                ]
                if not results:
                    return PlatformMethodInfo(found=False, method_name=method_name, object_name=object_name)

            # Ищем наиболее подходящий результат
            best_match = None
            for result in results:
                # Безопасное получение имен методов
                name_ru = result.get('name', '').strip() if result.get('name') else ''
                name_en = result.get('name_en', '').strip() if result.get('name_en') else ''

                # Удаляем скобки для сравнения имени метода
                result_method_name_ru = name_ru.split('(')[0].strip()
                result_method_name_en = name_en.split('(')[0].strip()

                # Точное совпадение по имени метода (русское или английское)
                method_lower = method_name.lower()
                if (result_method_name_ru.lower() == method_lower or
                    result_method_name_en.lower() == method_lower):
                    best_match = result
                    break

            # Фолбэк на первый результат — только когда object_name не задан
            if not best_match and results and not object_name:
                best_match = results[0]

            if not best_match:
                return PlatformMethodInfo(
                    found=False,
                    method_name=method_name
                )

            # Парсим параметры с безопасной обработкой
            parameters = []
            params_data = best_match.get('parameters')
            if params_data:
                for param in params_data:
                    try:
                        # Параметры могут быть в разных форматах
                        if isinstance(param, dict):
                            parameters.append(MethodParameter(
                                name=param.get('name', '').strip() if param.get('name') else '',
                                type=param.get('type', '').strip() if param.get('type') else None,
                                description=param.get('description', '').strip() if param.get('description') else None,
                                required=param.get('required')
                            ))
                        elif isinstance(param, str):
                            # Простой формат - только имя параметра
                            parameters.append(MethodParameter(
                                name=param.strip(),
                                type=None,
                                description=None,
                                required=None
                            ))
                    except Exception as param_error:
                        logger.warning(f"Failed to parse parameter: {param_error}")
                        continue

            # Парсим примеры с безопасной обработкой
            examples = []
            examples_data = best_match.get('examples')
            if examples_data:
                try:
                    if isinstance(examples_data, list):
                        examples = [str(ex).strip() for ex in examples_data if ex]
                    elif isinstance(examples_data, str):
                        examples = [examples_data.strip()]
                except Exception as ex_error:
                    logger.warning(f"Failed to parse examples: {ex_error}")

            # Формируем результат с безопасным извлечением полей
            return PlatformMethodInfo(
                found=True,
                method_name=best_match.get('name', '').strip() if best_match.get('name') else '',
                name_en=best_match.get('name_en', '').strip() if best_match.get('name_en') else None,
                object_name=best_match.get('object_name', '').strip() if best_match.get('object_name') else None,
                syntax=best_match.get('syntax', '').strip() if best_match.get('syntax') else None,
                description=best_match.get('description', '').strip() if best_match.get('description') else '',
                parameters=parameters,
                return_type=best_match.get('return_type', '').strip() if best_match.get('return_type') else None,
                examples=examples,
                platform_version=best_match.get('platform_version', '').strip() if best_match.get('platform_version') else None
            )

        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during method search: {e.response.status_code} - {e.response.text}")
            raise Exception(f"Method search service error: {e.response.status_code}")
        except httpx.RequestError as e:
            logger.error(f"HTTP request error during method search: {e}")
            raise Exception(f"Method search connection error: {str(e)}")
        except ValueError as e:
            logger.error(f"Validation error during method search: {e}")
            raise
        except IndexUnavailableError:
            raise   # справочник не загружен / требует переиндексации: текст уже готов для пользователя
        except Exception as e:
            logger.error(f"Unexpected error during method search: {e}")
            raise Exception(f"Method search failed: {str(e)}")

    # ============================================================================
    # NEW: Platform Type, Enumeration, Constant Methods
    # ============================================================================

    async def get_type_methods(
        self,
        type_name: str,
        platform_version: Optional[str] = None,
        limit: int = 50
    ) -> PlatformTypeInfo:
        """
        Получение методов типа данных платформы

        Args:
            type_name: Имя типа данных (например: "ТаблицаЗначений", "Строка", "Массив")
            platform_version: Фильтр по версии платформы (опционально)
            limit: Максимальное количество результатов

        Returns:
            Информация о типе и его методах
        """
        # Валидация входных параметров
        type_name = self._validate_query_param(type_name, "Имя типа (type_name)")
        limit = self._validate_limit(limit, min_val=1, max_val=500)

        logger.info(
            f"MCP Tool: get_type_methods - type_name='{type_name}', "
            f"platform_version={platform_version}, limit={limit}"
        )

        try:
            request_data = {
                "type_name": type_name,
                "platform_version": platform_version,
                "limit": limit
            }

            response = await self.http_client.post(
                f"{self.indexing_api_url}/platform-docs/type-methods",
                json=request_data
            )
            raise_for_status(response)
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Type methods search failed: {data}")

            result = data.get('result', {})

            return PlatformTypeInfo(
                found=result.get('found', False),
                type_name=result.get('type_name'),
                name_en=result.get('name_en'),
                description=result.get('description'),
                methods=result.get('methods', []),
                properties=result.get('properties', []),
                examples=result.get('examples', []),
                platform_version=result.get('platform_version')
            )

        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during type methods search: {e.response.status_code} - {e.response.text}")
            raise Exception(f"Type methods service error: {e.response.status_code}")
        except httpx.RequestError as e:
            logger.error(f"HTTP request error during type methods search: {e}")
            raise Exception(f"Type methods connection error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during type methods search: {e}")
            raise

    async def get_platform_enumeration(
        self,
        enum_name: str,
        platform_version: Optional[str] = None
    ) -> PlatformEnumerationInfo:
        """
        Получение значений перечисления платформы

        Args:
            enum_name: Имя перечисления (например: "РежимЗаписиДокумента", "ВидСравнения")
            platform_version: Фильтр по версии платформы (опционально)

        Returns:
            Информация о перечислении и его значениях
        """
        # Валидация входных параметров
        enum_name = self._validate_query_param(enum_name, "Имя перечисления (enum_name)")

        logger.info(
            f"MCP Tool: get_platform_enumeration - enum_name='{enum_name}', "
            f"platform_version={platform_version}"
        )

        try:
            request_data = {
                "enum_name": enum_name,
                "platform_version": platform_version
            }

            response = await self.http_client.post(
                f"{self.indexing_api_url}/platform-docs/enumeration",
                json=request_data
            )
            raise_for_status(response)
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Enumeration search failed: {data}")

            result = data.get('result', {})

            # Парсим значения перечисления
            values = []
            for v in result.get('values', []):
                if isinstance(v, dict):
                    values.append(PlatformEnumerationValue(
                        name=v.get('name', ''),
                        name_en=v.get('name_en'),
                        description=v.get('description')
                    ))
                elif isinstance(v, str):
                    values.append(PlatformEnumerationValue(
                        name=v,
                        name_en=None,
                        description=None
                    ))

            return PlatformEnumerationInfo(
                found=result.get('found', False),
                enum_name=result.get('enum_name'),
                name_en=result.get('name_en'),
                description=result.get('description'),
                values=values,
                platform_version=result.get('platform_version')
            )

        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during enumeration search: {e.response.status_code} - {e.response.text}")
            raise Exception(f"Enumeration service error: {e.response.status_code}")
        except httpx.RequestError as e:
            logger.error(f"HTTP request error during enumeration search: {e}")
            raise Exception(f"Enumeration connection error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during enumeration search: {e}")
            raise

    async def _find_constant_exact(
        self, constant_name: str, platform_version: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Точный поиск константы по имени без фильтра doc_type.

        Выбирается кандидат с точным русским/английским именем; ошибки поиска не фатальны."""
        wanted = constant_name.strip().lower()
        for candidate in await self._find_platform_docs_by_name(constant_name, platform_version):
            if (candidate.get('name') or '').strip().lower() == wanted \
                    or (candidate.get('name_en') or '').strip().lower() == wanted:
                return {
                    'name': candidate.get('name'),
                    'name_en': candidate.get('name_en'),
                    'type': candidate.get('return_type'),
                    'description': candidate.get('description'),
                    'platform_version': candidate.get('platform_version'),
                }
        return None

    async def get_platform_constant(
        self,
        constant_name: str,
        platform_version: Optional[str] = None
    ) -> PlatformConstantInfo:
        """
        Получение информации о константе глобального контекста

        Args:
            constant_name: Имя константы (например: "Символы.ПС", "КодВозвратаДиалога.Да")
            platform_version: Фильтр по версии платформы (опционально)

        Returns:
            Информация о константе
        """
        # Валидация входных параметров
        constant_name = self._validate_query_param(constant_name, "Имя константы (constant_name)")

        logger.info(
            f"MCP Tool: get_platform_constant - constant_name='{constant_name}', "
            f"platform_version={platform_version}"
        )

        try:
            request_data = {
                "constant_name": constant_name,
                "platform_version": platform_version
            }

            response = await self.http_client.post(
                f"{self.indexing_api_url}/platform-docs/constant",
                json=request_data
            )
            raise_for_status(response)
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Constant search failed: {data}")

            result = data.get('result', {})

            if not result.get('found'):
                # Константы глобального контекста (Символы.ПС) лежат в индексе как
                # object_property/object, а не constant; Неопределено/Истина/Ложь/NULL
                # страниц в справке не имеют
                fallback = await self._find_constant_exact(constant_name, platform_version)
                if not fallback:
                    fallback = _BUILTIN_GLOBAL_VALUES.get(constant_name.strip().lower())
                if fallback:
                    return PlatformConstantInfo(
                        found=True,
                        constant_name=fallback.get('name'),
                        name_en=fallback.get('name_en'),
                        type=fallback.get('type'),
                        description=fallback.get('description'),
                        examples=[],
                        platform_version=fallback.get('platform_version')
                    )

            # Парсим примеры
            examples = []
            examples_data = result.get('examples')
            if examples_data:
                if isinstance(examples_data, list):
                    examples = [str(ex).strip() for ex in examples_data if ex]
                elif isinstance(examples_data, str):
                    examples = [examples_data.strip()]

            return PlatformConstantInfo(
                found=result.get('found', False),
                constant_name=result.get('constant_name'),
                name_en=result.get('name_en'),
                type=result.get('type'),
                description=result.get('description'),
                examples=examples,
                platform_version=result.get('platform_version')
            )

        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP status error during constant search: {e.response.status_code} - {e.response.text}")
            raise Exception(f"Constant service error: {e.response.status_code}")
        except httpx.RequestError as e:
            logger.error(f"HTTP request error during constant search: {e}")
            raise Exception(f"Constant connection error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during constant search: {e}")
            raise

    # ========================================================================
    # CODE PATTERNS TOOLS
    # ========================================================================

    async def collect_bsp_and_patterns(self) -> str:
        """Инструкция агенту: как собрать справочник БСП и паттерны кода из XML-выгрузки пользователя."""
        from .settings import get_public_web_url
        logger.info("MCP Tool: collect_bsp_and_patterns")
        return collector_instructions(get_public_web_url())

    async def get_1c_code_pattern(
        self,
        task_type: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Получение паттерна кода 1С по типу задачи или справочника всех паттернов.

        Args:
            task_type: Тип задачи (опционально). Если не указан - возвращает справочник всех паттернов.

        Returns:
            В режиме каталога: {"mode": "catalog", "total": N, "patterns": [...]}
            В режиме прямого доступа: полный паттерн с кодом
        """
        logger.info(f"MCP Tool: get_1c_code_pattern - task_type={task_type}")

        # Catalog mode - return all patterns summary
        if not task_type or task_type.strip() == "":
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch("""
                    SELECT task_type, title, when_to_use, module_type
                    FROM code_patterns
                    ORDER BY module_type, task_type
                """)

                catalog = [
                    {
                        "task_type": row["task_type"],
                        "title": row["title"],
                        "when_to_use": (row["when_to_use"][:200] + "... [truncated]") if len(row["when_to_use"]) > 200 else row["when_to_use"],
                        "module_type": row["module_type"]
                    }
                    for row in rows
                ]

                logger.info(f"Catalog mode: {len(catalog)} patterns")

                return {
                    "mode": "catalog",
                    "total": len(catalog),
                    "patterns": catalog
                }

        # Валидация task_type (защита от SQL injection и невалидных данных)
        if not task_type or not isinstance(task_type, str):
            return {
                "found": False,
                "message": "Invalid task_type parameter"
            }

        # Санитизация: разрешаем только буквы, цифры, underscore, dash
        import re
        if not re.match(r'^[a-zA-Z0-9_-]+$', task_type):
            return {
                "found": False,
                "message": f"Invalid task_type format: '{task_type}'"
            }

        # Direct access mode - return full pattern
        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT full_json
                FROM code_patterns
                WHERE task_type = $1
            """, task_type)

            if not row:
                logger.warning(f"Pattern not found: {task_type}")
                return {
                    "found": False,
                    "task_type": task_type,
                    "message": f"Pattern '{task_type}' not found. Call without parameters to see catalog."
                }

            # Parse full_json (может быть строкой или dict в зависимости от драйвера)
            pattern = row["full_json"]
            if isinstance(pattern, str):
                pattern = json.loads(pattern)

            logger.info(f"Pattern found: {task_type}")

            # full_json — тело паттерна из {"patterns": {task_type: {...}}}: самого task_type в нём нет
            return {
                "found": True,
                **pattern,
                "task_type": task_type,
            }

    async def search_1c_code_patterns(
        self,
        query: str,
        module_type: Optional[str] = None,
        top_k: int = 3
    ) -> List[Dict[str, Any]]:
        """
        Семантический поиск паттернов кода 1С через Qdrant.

        Args:
            query: Описание задачи (например: "как проверить заполнение документа")
            module_type: Фильтр по типу модуля (опционально: ObjectModule, FormModule, etc.)
            top_k: Количество результатов (1-10)

        Returns:
            Список найденных паттернов с релевантностью
        """
        logger.info(f"MCP Tool: search_1c_code_patterns - query='{query}', module_type={module_type}, top_k={top_k}")

        # Validation
        if not query or not query.strip():
            raise ValueError("Search query is required")

        if top_k < 1 or top_k > 10:
            raise ValueError("top_k must be between 1 and 10")

        # Используем indexing API для поиска
        try:
            request_data = {
                "query": query,
                "module_type": module_type,
                "top_k": top_k
            }

            logger.info(f"Sending search request to indexing API: {request_data}")

            response = await self.http_client.post(
                f"{self.indexing_api_url}/code-patterns/search",
                json=request_data
            )
            try:
                raise_for_status(response)
            except ReferenceNotLoadedError as e:
                # Набор инструментов паттернов отложен (PLAN.md, п. 12): нет данных — пустой результат
                if e.loading:
                    raise
                return []
            data = response.json()

            if not data.get('success'):
                raise Exception(f"Search failed: {data}")

            results = []
            for item in data.get('results', []):
                results.append({
                    "task_type": item.get("task_type"),
                    "title": item.get("title"),
                    "when_to_use": item.get("when_to_use"),
                    "skeleton": item.get("skeleton"),
                    "example": item.get("example", "")[:1000] + "..." if len(item.get("example", "")) > 1000 else item.get("example", ""),
                    "key_points": item.get("key_points", []),
                    "module_type": item.get("module_type"),
                    "score": item.get("score", 0.0)
                })

            logger.info(f"Search completed: {len(results)} results found")
            return results

        except httpx.HTTPError as e:
            logger.error(f"HTTP error during pattern search: {e}")
            raise Exception(f"Pattern search service error: {str(e)}")
        except Exception as e:
            logger.error(f"Error during pattern search: {e}")
            raise

    # ========================================================================
    # Code Quality Check Tool
    # ========================================================================

    async def check_1c_code(
        self,
        team_id: str,
        code: str,
        check_type: str = "all",
    ) -> Dict[str, Any]:
        """
        Check 1C code quality using AI analysis, BSL Language Server, and v8std standards.

        Всегда запускает статический анализ (BSL) и поиск стандартов v8std.
        AI-анализ выполняется тогда и только тогда, когда задан ONEC_AI_TOKEN
        (токен code.1c.ai) — иначе пропускается с честной причиной,
        а инструмент работает на BSL LS и v8std.

        Args:
            team_id: ID рабочей области (WORKSPACE_ID)
            code: 1C (BSL) code to check
            check_type: Type of check (syntax/logic/performance/all)

        Returns:
            Dict with ai_analysis, linter_diagnostics, v8std_result and status fields
        """
        from .bsl_linter import BSLLinter
        from .onec_ai_connector import OneCAiConnector
        from .settings import get_onec_ai_token

        logger.info(
            f"MCP Tool: check_1c_code - team={team_id}, "
            f"check_type={check_type}, code_length={len(code)}"
        )

        linter_diagnostics = []
        linter_available = False
        linter_skipped_reason = None
        ai_analysis = CodeCheckAIAnalysis(available=False)
        ai_skipped_reason = None

        # === Шаг 1: токен code.1c.ai из окружения (AI выполняется при наличии токена) ===
        user_token = get_onec_ai_token() or None
        if not user_token:
            ai_skipped_reason = "Токен code.1c.ai не задан (ONEC_AI_TOKEN)"

        # === Шаг 2: BSL и AI полностью параллельно ===
        async def _run_linter():
            linter = BSLLinter()
            if not linter.is_available():
                logger.info("BSL linter not available")
                return False, [], "BSL Language Server недоступен (Java или JAR не найдены)"
            result = await linter.analyze(code)
            if result.get("success"):
                return True, result.get("diagnostics", []), None
            logger.warning(f"BSL linter error: {result.get('error')}")
            return False, [], result.get("error", "Unknown linter error")

        async def _run_ai():
            # Возвращает (ответ AI | None, причина пропуска | None) — по аналогии с _run_linter,
            # чтобы причина была явной частью результата, а не побочным эффектом замыкания.
            if not user_token:
                return None, None  # ai_skipped_reason уже выставлен в Шаге 1
            prompt = self._build_code_check_prompt(code, check_type)
            connector = OneCAiConnector(token=user_token)
            try:
                response = await asyncio.wait_for(
                    connector.analyze_code(prompt),
                    timeout=CHECK_1C_CODE_TOTAL_TIMEOUT,
                )
                return response, None
            except asyncio.TimeoutError:
                logger.warning("AI analysis timed out after %.0fs", CHECK_1C_CODE_TOTAL_TIMEOUT)
                return None, (
                    f"AI-анализ не успел за {CHECK_1C_CODE_TOTAL_TIMEOUT:.0f}с. "
                    f"Код слишком большой для одного запроса — разбейте его на блоки "
                    f"(например, по процедурам/функциям) и проверьте по частям."
                )

        async def _run_v8std():
            if not self.v8std_lookup:
                return None
            try:
                return await asyncio.wait_for(
                    self.v8std_lookup.explain_snippet(code, top_k=8),
                    timeout=10.0,
                )
            except asyncio.TimeoutError:
                logger.warning("v8std lookup timed out")
                return "timeout"

        # Каждая задача управляет своим таймаутом, gather не прерывает остальные при ошибке одной
        linter_result, ai_result, v8std_raw = await asyncio.gather(
            _run_linter(), _run_ai(), _run_v8std(),
            return_exceptions=True,
        )

        # === Шаг 3: Обработка результатов независимо ===
        if isinstance(linter_result, Exception):
            logger.warning(f"BSL linter exception: {linter_result}")
            linter_available, linter_diagnostics, linter_skipped_reason = (
                False, [], f"Ошибка BSL: {linter_result}"
            )
        else:
            linter_available, linter_diagnostics, linter_skipped_reason = linter_result

        if isinstance(ai_result, Exception):
            logger.error(f"AI analysis error: {ai_result}")
            ai_skipped_reason = f"Ошибка AI-анализа: {str(ai_result)}"
        else:
            ai_response, ai_reason = ai_result
            if ai_response is not None:
                ai_analysis = self._parse_ai_response(ai_response)
            elif ai_reason is not None:
                # Таймаут: причина выставляется здесь, чтобы не перетереть причину из Шага 1
                ai_skipped_reason = ai_reason
            # else: причина (нет токена) уже выставлена в Шаге 1

        # --- v8std обработка ---
        v8std_payload: Optional[V8StdResult] = None
        if self.v8std_lookup:
            v8std_payload = await self._build_v8std_payload(
                v8std_raw=v8std_raw,
                linter_diagnostics=linter_diagnostics,
            )

        result = CodeCheckResult(
            ai_analysis=ai_analysis,
            linter_diagnostics=[
                CodeCheckLinterDiagnostic(**d) for d in linter_diagnostics
            ],
            linter_available=linter_available,
            ai_skipped_reason=ai_skipped_reason,
            linter_skipped_reason=linter_skipped_reason,
            v8std_result=v8std_payload,
        )

        return result.model_dump()

    async def _build_v8std_payload(
        self,
        v8std_raw: Any,
        linter_diagnostics: List[Dict[str, Any]],
    ) -> V8StdResult:
        """Сводит результат explain_snippet + explain_diagnostics в V8StdResult.

        v8std_raw — это либо V8StdLookupResult (success), либо строка-маркер,
        либо Exception (из asyncio.gather с return_exceptions=True).
        Метод гарантирует возврат корректной V8StdResult без мутаций после создания.
        """
        # 1. Обработка исключений и таймаута
        if isinstance(v8std_raw, Exception):
            logger.warning(f"v8std lookup exception: {v8std_raw}")
            return V8StdResult(
                available=False,
                skipped_reason=f"Ошибка v8std: {type(v8std_raw).__name__}",
            )
        if v8std_raw == "timeout":
            return V8StdResult(available=False, skipped_reason="v8std timeout")
        if v8std_raw is None:
            return V8StdResult(available=False, skipped_reason="v8std lookup пропущен")

        # 2. Преобразование dataclass → pydantic явным списком полей (устойчиво к изменениям)
        items = [
            V8StdItem(
                page_id=it.page_id,
                title=it.title,
                url=it.url,
                snippet=it.snippet,
                match_reason=it.match_reason,
            )
            for it in v8std_raw.items
        ]

        # 3. Дополнительно — explain_diagnostics для кодов линтера
        diagnostic_links: List[V8StdItem] = []
        linter_codes = [d.get("code") for d in linter_diagnostics if d.get("code")]
        if linter_codes:
            try:
                diag_items = await asyncio.wait_for(
                    self.v8std_lookup.explain_diagnostics(linter_codes),
                    timeout=5.0,
                )
                diagnostic_links = [
                    V8StdItem(
                        page_id=it.page_id,
                        title=it.title,
                        url=it.url,
                        snippet=it.snippet,
                        match_reason=it.match_reason,
                    )
                    for it in diag_items
                ]
            except asyncio.TimeoutError:
                logger.warning("v8std diagnostics lookup timed out")
            except Exception as e:
                logger.warning(f"v8std diagnostics lookup failed: {e}")

        return V8StdResult(
            available=v8std_raw.available,
            items=items,
            diagnostic_links=diagnostic_links,
            skipped_reason=v8std_raw.skipped_reason,
            reference_notice=v8std_raw.reference_notice,
        )

    def _build_code_check_prompt(
        self,
        code: str,
        check_type: str,
    ) -> str:
        """Build prompt for AI code analysis."""
        focus_map = {
            "syntax": "синтаксис и корректность конструкций языка",
            "logic": "логику и алгоритмы",
            "performance": "производительность и запросы в циклах",
            "all": "все аспекты: синтаксис, логику, производительность и стандарты",
        }
        focus_text = focus_map.get(check_type, focus_map["all"])

        prompt = (
            "ВАЖНО: ответь только текстом. НЕ вызывай инструменты (tools/MCP, "
            "включая syntax-checker) — модели аудита не нужна валидация. "
            f"Проведи глубокий аудит следующего кода 1С, фокусируясь на {focus_text}. "
        )

        prompt += f"Код для аудита:\n```1c\n{code}\n```\n\n"
        prompt += (
            "В ответе укажи:\n"
            "1. Краткое резюме (не более 2-3 предложений)\n"
            "2. Список обнаруженных проблем (если есть)\n"
            "3. Рекомендации по исправлению (если есть)\n"
            "4. Оцени уровень серьезности проблем: Error, Warning, Information"
        )

        return prompt

    @staticmethod
    def _is_list_item(line: str) -> bool:
        """Check if line is a list item (bullet or numbered)."""
        if line.startswith("-") or line.startswith("*"):
            return True
        # Handle multi-digit numbered items: "1.", "10.", "2)", "12)" etc.
        import re
        return bool(re.match(r"^\d+[.)]\s", line))

    def _parse_ai_response(self, response: str) -> CodeCheckAIAnalysis:
        """Parse AI response into structured analysis."""
        lines = response.split("\n")
        summary_lines = []
        recommendations = []
        issues = []
        severity = None

        current_section = None
        for line in lines:
            line = line.strip()
            if not line:
                continue

            lower = line.lower()
            if "резюме" in lower or "summary" in lower:
                current_section = "summary"
                continue
            elif "проблем" in lower or "issue" in lower:
                current_section = "issues"
                continue
            elif "рекомендац" in lower or "recommend" in lower:
                current_section = "recommendations"
                continue
            elif "серьезност" in lower or "severity" in lower:
                current_section = "severity"

            if "error" in lower and current_section == "severity":
                severity = "Error"
            elif "warning" in lower and current_section == "severity":
                severity = "Warning"
            elif "information" in lower and current_section == "severity":
                severity = "Information"

            if current_section == "summary":
                summary_lines.append(line)
            elif current_section == "issues" and self._is_list_item(line):
                cleaned = line.lstrip("-*0123456789.) ").strip()
                if cleaned:
                    issues.append(cleaned)
            elif current_section == "recommendations" and self._is_list_item(line):
                cleaned = line.lstrip("-*0123456789.) ").strip()
                if cleaned:
                    recommendations.append(cleaned)

        summary = " ".join(summary_lines) if summary_lines else response[:300]

        return CodeCheckAIAnalysis(
            available=True,
            summary=summary,
            issues=issues,
            recommendations=recommendations,
            severity=severity,
            raw_response=response,
        )
