"""Модели данных для метаданных 1С (адаптировано для OneMCP)"""

from typing import Optional, List, Dict, Any, Union
from pydantic import BaseModel, Field, field_validator, model_validator
import re
import logging

logger = logging.getLogger(__name__)

# Константы для валидации
UUID_PATTERN = r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
# Ёё включены явно: в Unicode ё (U+0451) лежит ЗА пределами диапазона а-я (а-яА-Я),
# и имена 1С с «ё» (ЗачётАванса) отбраковывались валидатором вместе с объектом
NAME_PATTERN = r'^[a-zA-Zа-яА-ЯЁё_][a-zA-Zа-яА-ЯЁё0-9_]*$'

# Маппинг русских ключей JSON к английским полям моделей
JSON_KEY_MAPPING = {
    # Основные поля
    'Синоним': 'synonym',
    'Комментарий': 'comment',
    'Тип': 'type_description',
    'УИД': 'guid',
    'UUID': 'guid',
    'GUID': 'guid',

    # Дополнительные поля реквизитов
    'Использование': 'usage',
    'Индексирование': 'indexing',
    'ПолнотекстовыйПоиск': 'full_text_search',
    'ПроверкаЗаполнения': 'check_filling',

    # Структурные элементы
    'Реквизиты': 'attributes',
    'ТабличныеЧасти': 'tabular_sections',
    'Формы': 'forms',
    'Команды': 'commands',
    'Макеты': 'layouts',
    'Ресурсы': 'resources',
    'Измерения': 'dimensions',

    # Веб-сервисы
    'Операции': 'operations',
    'Параметры': 'parameters',
    'ШаблоныURL': 'url_templates',
    'Методы': 'methods',

    # Перечисления и предопределенные
    'ЗначенияПеречисления': 'enum_values',
    'Предопределенные': 'predefined_items',

    # Объектные типы (русский → английский)
    'Документы': 'Documents',
    'Справочники': 'Catalogs',
    'РегистрыСведений': 'InformationRegisters',
    'РегистрыНакопления': 'AccumulationRegisters',
    'РегистрыБухгалтерии': 'AccountingRegisters',
    'Перечисления': 'Enumerations',
    'HTTPСервисы': 'HTTPServices',
    'WebСервисы': 'WebServices',
    'ОбщиеМодули': 'CommonModules',
    'ОбщиеКоманды': 'CommonCommands',
    'ОбщиеФормы': 'CommonForms',
    'ОбщиеМакеты': 'CommonLayouts',
    'ОбщиеКартинки': 'CommonPictures',
    'Отчеты': 'Reports',
    'Обработки': 'DataProcessors',
    'Константы': 'Constants',
    'ПланыОбмена': 'ExchangePlans',
    'ФункциональныеОпции': 'FunctionalOptions',
    'Роли': 'Roles',
    'ПодпискиНаСобытия': 'EventSubscriptions',
    'ЖурналыДокументов': 'DocumentJournals',
    'ПакетыXDTO': 'XDTOPackages',
    'ЭлементыСтиля': 'StyleElements',
    'ОпределяемыеТипы': 'DefinedTypes',
    'ОпределяемыйТип': 'DefinedType',
    'РегламентныеЗадания': 'ScheduledJobs',
    'ПланыВидовХарактеристик': 'ChartsOfCharacteristicTypes',
    'ПланыВидовРасчета': 'ChartsOfCalculationTypes',
    'ПараметрыСеанса': 'SessionParameters',
    'ПланыСчетов': 'ChartsOfAccounts',
    'БизнесПроцессы': 'BusinessProcesses',
    'Задачи': 'Tasks',
    'Интерфейсы': 'Interfaces',
    'ВнешниеИсточникиДанных': 'ExternalDataSources',
    'ГруппыКоманд': 'CommandGroups',
    'ХранилищаНастроек': 'SettingsStorages',
    'Последовательности': 'Sequences',
    'КритерииОтбора': 'FilterCriteria',
    'ПараметрыФункциональныхОпций': 'FunctionalOptionParameters',
    'ОбщиеРеквизиты': 'CommonAttributes',
    'Языки': 'Languages',
    'WSСсылки': 'WSReferences',
    'НумераторыДокументов': 'DocumentNumerators'
}

# Базовые классы для валидации
class UUIDValidatorMixin:
    """Миксин для валидации UUID"""
    
    @field_validator('guid')
    @classmethod
    def validate_guid(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            if not re.match(UUID_PATTERN, v):
                raise ValueError(f'Неверный формат UUID: {v}')
        return v

class NameValidatorMixin:
    """Миксин для валидации имен"""
    
    @field_validator('name')
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError('Имя не может быть пустым')
        if not re.match(NAME_PATTERN, v):
            raise ValueError('Имя содержит недопустимые символы')
        return v.strip()


class MetadataObject(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Базовая модель объекта метаданных 1С"""

    # Базовые поля (существующие)
    name: str = Field(..., description="Имя объекта")
    synonym: Optional[str] = Field(default=None, description="Синоним (отображаемое имя)")
    comment: Optional[str] = Field(default=None, description="Комментарий разработчика")
    full_name: str = Field(..., description="Полное имя объекта (например: Справочник.Номенклатура)")
    object_type: str = Field(..., description="Тип объекта (Справочник, Документ, Регистр и т.д.)")
    ownership: Optional[str] = Field(default=None, description="Принадлежность (Собственный, Расширяемый)")
    properties: Dict[str, Any] = Field(default_factory=dict, description="Дополнительные свойства")
    subsystem_path: Optional[str] = Field(default=None, description="Путь к подсистеме")

    # НОВЫЕ ПОЛЯ - Структурные элементы (изменено с List на Dict)
    attributes: Dict[str, 'Attribute'] = Field(default_factory=dict, description="Реквизиты объекта")
    tabular_sections: Dict[str, 'TabularSection'] = Field(default_factory=dict, description="Табличные части объекта")
    resources: Dict[str, 'Resource'] = Field(default_factory=dict, description="Ресурсы регистра")
    dimensions: Dict[str, 'Dimension'] = Field(default_factory=dict, description="Измерения регистра")

    # НОВЫЕ ПОЛЯ - Формы, команды, макеты (изменено с List на Dict)
    forms: Dict[str, 'Form'] = Field(default_factory=dict, description="Формы объекта")
    commands: Dict[str, 'Command'] = Field(default_factory=dict, description="Команды объекта")
    layouts: Dict[str, 'Layout'] = Field(default_factory=dict, description="Макеты объекта")

    # НОВЫЕ ПОЛЯ - Веб-сервисы
    url_templates: Dict[str, 'HTTPServiceURLTemplate'] = Field(default_factory=dict, description="Шаблоны URL (для HTTP сервисов)")
    operations: Dict[str, 'WebServiceOperation'] = Field(default_factory=dict, description="Операции (для веб-сервисов)")

    # НОВЫЕ ПОЛЯ - Специальные элементы
    enum_values: Dict[str, Dict[str, Any]] = Field(default_factory=dict, description="Значения перечисления (для перечислений): {имя_значения: {Синоним, ...}}")
    predefined_items: Dict[str, Dict[str, Any]] = Field(default_factory=dict, description="Предопределенные элементы: {имя_элемента: {метаданные}}")

    # Состав определяемого типа (только для ОпределяемыеТипы): список типов,
    # из которых он собран («СправочникСсылка.Номенклатура», «ОпределяемыйТип.W», ...)
    type_composition: List[str] = Field(default_factory=list, description="Состав определяемого типа")

    # НОВЫЕ ПОЛЯ - Идентификаторы
    guid: Optional[str] = Field(default=None, description="UUID объекта метаданных")

    # НОВЫЕ ПОЛЯ - Ссылки на основные формы
    default_object_form: Optional[str] = Field(default=None, description="Основная форма объекта")
    default_list_form: Optional[str] = Field(default=None, description="Основная форма списка")
    default_choice_form: Optional[str] = Field(default=None, description="Основная форма выбора")

    @field_validator('full_name')
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError('Полное имя объекта не может быть пустым')
        return v.strip()

    @field_validator('object_type')
    @classmethod
    def validate_object_type(cls, v: str) -> str:
        # ВСЕ типы объектов метаданных 1С (без точек в конце)
        valid_types = [
            'Документы', 'Отчеты', 'Справочники', 'РегистрыСведений', 'Перечисления',
            'Обработки', 'ОбщиеМодули', 'РегистрыНакопления', 'ОбщиеКартинки',
            'ОбщиеКоманды', 'Подсистемы', 'WebСервисы', 'Константы', 'ПланыОбмена',
            'ФункциональныеОпции', 'Роли', 'ПодпискиНаСобытия', 'ОбщиеФормы',
            'ЖурналыДокументов', 'ПакетыXDTO', 'ЭлементыСтиля', 'ОбщиеМакеты',
            'ОпределяемыеТипы', 'РегламентныеЗадания', 'ПланыВидовХарактеристик',
            'ПланыВидовРасчета', 'ПараметрыСеанса', 'ПланыСчетов', 'HTTPСервисы',
            'ГруппыКоманд', 'ХранилищаНастроек', 'РегистрыБухгалтерии',
            'Последовательности', 'КритерииОтбора', 'ПараметрыФункциональныхОпций',
            'ОбщиеРеквизиты', 'Языки', 'WSСсылки', 'НумераторыДокументов',
            'СервисыИнтеграции', 'БизнесПроцессы', 'Задачи', 'РегистрыРасчета',
            'Интерфейсы', 'ВнешниеИсточникиДанных', 'Стили', 'Боты'
        ]
        if v not in valid_types:
            # Логируем предупреждение, но не падаем: список справочный, БД проверяет
            # только формат типа (миграция 009), новые типы 1С индексируются без правок
            logger.warning(f'Неизвестный тип объекта (будет разрешен): {v}')
        return v

    @field_validator('name')
    @classmethod
    def validate_object_name(cls, v: str) -> str:
        """Дополнительная валидация имени объекта"""
        if not v or not v.strip():
            raise ValueError('Имя объекта не может быть пустым')
        if not re.match(NAME_PATTERN, v):
            raise ValueError('Имя объекта содержит недопустимые символы')
        return v.strip()

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Номенклатура",
                "synonym": "Номенклатура",
                "comment": "Справочник номенклатуры товаров и услуг",
                "full_name": "Справочник.Номенклатура",
                "object_type": "Справочник",
                "ownership": "Собственный",
                "properties": {},
                "subsystem_path": "Подсистема.Склад",
                "attributes": [],
                "tabular_sections": [],
                "resources": [],
                "dimensions": [],
                "forms": [],
                "commands": [],
                "layouts": [],
                "enum_values": [],
                "predefined_items": [],
                "guid": None,
                "default_object_form": None,
                "default_list_form": None,
                "default_choice_form": None
            }
        }

    def get_attribute_by_name(self, name: str) -> Optional['Attribute']:
        """Получить реквизит по имени (обновлено для Dict)"""
        if not name or not isinstance(name, str):
            logger.warning(f"Некорректное имя реквизита: {name}")
            return None

        try:
            return self.attributes.get(name.strip())
        except Exception as e:
            logger.error(f"Ошибка при поиске реквизита '{name}' в объекте '{self.name}': {e}")
            return None

    def get_tabular_section_by_name(self, name: str) -> Optional['TabularSection']:
        """Получить табличную часть по имени (обновлено для Dict)"""
        if not name or not isinstance(name, str):
            logger.warning(f"Некорректное имя табличной части: {name}")
            return None

        try:
            return self.tabular_sections.get(name.strip())
        except Exception as e:
            logger.error(f"Ошибка при поиске табличной части '{name}' в объекте '{self.name}': {e}")
            return None

    def get_attributes_list(self) -> List['Attribute']:
        """Получить список реквизитов (для совместимости с векторной БД)"""
        return list(self.attributes.values())

    def get_tabular_sections_list(self) -> List['TabularSection']:
        """Получить список табличных частей (для совместимости с векторной БД)"""
        return list(self.tabular_sections.values())

    def has_references_to(self, object_full_name: str) -> bool:
        """Проверить, есть ли ссылки на указанный объект (поддерживает составные типы)"""
        if not object_full_name or not isinstance(object_full_name, str):
            logger.warning(f"Некорректное имя объекта для поиска ссылок: {object_full_name}")
            return False

        try:
            target_name = object_full_name.strip()

            def check_type_description(type_desc):
                """Проверить, содержит ли type_description ссылку на target_name"""
                if not type_desc:
                    return False
                # Обрабатываем составные типы (список строк)
                if isinstance(type_desc, list):
                    return any(target_name in type_str for type_str in type_desc)
                # Одиночный тип (строка)
                return target_name in type_desc

            # Проверяем реквизиты (теперь Dict)
            for attr_name, attr in self.attributes.items():
                if check_type_description(attr.type_description):
                    logger.debug(f"Найдена ссылка в реквизите '{attr_name}' на '{target_name}'")
                    return True

            # Проверяем табличные части (теперь Dict)
            for ts_name, ts in self.tabular_sections.items():
                for ts_attr_name, ts_attr in ts.attributes.items():
                    if check_type_description(ts_attr.type_description):
                        logger.debug(f"Найдена ссылка в реквизите '{ts_attr_name}' табличной части '{ts_name}' на '{target_name}'")
                        return True

            logger.debug(f"Ссылки на '{target_name}' в объекте '{self.name}' не найдены")
            return False
        except Exception as e:
            logger.error(f"Ошибка при проверке ссылок на '{object_full_name}' в объекте '{self.name}': {e}")
            return False


class MetadataRelation(BaseModel):
    """Связь между объектами метаданных"""

    source_object: str = Field(..., description="Исходный объект")
    target_object: str = Field(..., description="Целевой объект")
    relation_type: str = Field(..., description="Тип связи (реквизит, табличная часть, использует и т.д.)")
    description: Optional[str] = Field(default=None, description="Описание связи")

    @field_validator('source_object', 'target_object')
    @classmethod
    def validate_object_names(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError('Имя объекта не может быть пустым')
        return v.strip()

    @field_validator('relation_type')
    @classmethod
    def validate_relation_type(cls, v: str) -> str:
        valid_types = ['реквизит', 'табличная_часть', 'использует', 'наследует', 'расширяет']
        if v not in valid_types:
            raise ValueError(f'Недопустимый тип связи: {v}')
        return v

    class Config:
        json_schema_extra = {
            "example": {
                "source_object": "Документ.ПриходнаяНакладная",
                "target_object": "Справочник.Номенклатура",
                "relation_type": "реквизит",
                "description": "Документ содержит табличную часть с номенклатурой"
            }
        }


class ConfigurationInfo(BaseModel, NameValidatorMixin):
    """Информация о конфигурации/расширении"""

    name: str = Field(..., description="Имя конфигурации")
    synonym: Optional[str] = Field(default=None, description="Синоним")
    version: Optional[str] = Field(default=None, description="Версия")
    vendor: Optional[str] = Field(default=None, description="Поставщик")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    is_extension: bool = Field(default=False, description="Является ли расширением")
    parent_config: Optional[str] = Field(default=None, description="Родительская конфигурация для расширения")

    @field_validator('name')
    @classmethod
    def validate_config_name(cls, v: str) -> str:
        """Дополнительная валидация имени конфигурации"""
        if not v or not v.strip():
            raise ValueError('Имя конфигурации не может быть пустым')
        return v.strip()

    @field_validator('version')
    @classmethod
    def validate_version(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            # Простая проверка формата версии (например, 1.0.0.1)
            version_pattern = r'^\d+(\.\d+)*$'
            if not re.match(version_pattern, v):
                raise ValueError(f'Неверный формат версии: {v}')
        return v

    class Config:
        json_schema_extra = {
            "example": {
                "name": "БухгалтерияПредприятия",
                "synonym": "Бухгалтерия предприятия, редакция 3.0",
                "version": "3.0.57.10",
                "vendor": "1С-Софт",
                "comment": "",
                "is_extension": False,
                "parent_config": None
            }
        }


class Attribute(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Реквизит объекта метаданных"""

    name: str = Field(..., description="Имя реквизита")
    synonym: Optional[str] = Field(default=None, description="Синоним реквизита")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    type_description: Optional[Union[str, List[str]]] = Field(default=None, description="Описание типа: строка для одиночного типа или список для составных типов (как в эталоне extract_objects_with_types_final.py)")
    usage: Optional[str] = Field(default=None, description="Использование (например: 'ДляЭлемента', 'ДляГруппыИЭлемента')")
    indexing: Optional[str] = Field(default=None, description="Индексирование (например: 'Индексировать')")
    full_text_search: Optional[str] = Field(default=None, description="Полнотекстовый поиск (например: 'Использовать')")
    check_filling: Optional[str] = Field(default=None, description="Проверка заполнения (например: 'ВыдаватьОшибку', 'НеПроверять')")
    guid: Optional[str] = Field(default=None, description="UUID реквизита")

    @field_validator('usage')
    @classmethod
    def validate_usage(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            valid_usages = ['ДляЭлемента', 'ДляГруппы', 'ДляГруппыИЭлемента']
            if v not in valid_usages:
                raise ValueError(f'Недопустимое значение использования: {v}')
        return v

    def is_reference_type(self) -> bool:
        """Проверить, является ли тип ссылочным (поддерживает составные типы)"""
        if not self.type_description:
            return False

        reference_patterns = [
            'СправочникСсылка', 'ДокументСсылка', 'РегистрСведенийСсылка',
            'РегистрНакопленияСсылка', 'РегистрБухгалтерииСсылка',
            'РегистрРасчетаСсылка', 'ПланВидовХарактеристикСсылка',
            'ПланСчетовСсылка', 'ПланОбменаСсылка', 'ПеречислениеСсылка'
        ]

        # Обрабатываем составные типы (список строк)
        if isinstance(self.type_description, list):
            return any(
                any(pattern in type_str for pattern in reference_patterns)
                for type_str in self.type_description
            )

        # Одиночный тип (строка)
        return any(pattern in self.type_description for pattern in reference_patterns)

    def get_referenced_objects(self) -> List[str]:
        """Получить список объектов, на которые ссылается реквизит (поддерживает составные типы)"""
        if not self.type_description:
            return []

        referenced = []
        patterns = [
            (r'СправочникСсылка\.(\w+)', 'Справочник'),
            (r'ДокументСсылка\.(\w+)', 'Документ'),
            (r'РегистрСведенийСсылка\.(\w+)', 'РегистрСведений'),
            (r'РегистрНакопленияСсылка\.(\w+)', 'РегистрНакопления'),
            (r'РегистрБухгалтерииСсылка\.(\w+)', 'РегистрБухгалтерии'),
            (r'РегистрРасчетаСсылка\.(\w+)', 'РегистрРасчета'),
            (r'ПланВидовХарактеристикСсылка\.(\w+)', 'ПланВидовХарактеристик'),
            (r'ПланСчетовСсылка\.(\w+)', 'ПланСчетов'),
            (r'ПланОбменаСсылка\.(\w+)', 'ПланОбмена'),
            (r'ПеречислениеСсылка\.(\w+)', 'Перечисление'),
        ]

        # Обрабатываем составные типы (список строк)
        type_descriptions = self.type_description if isinstance(self.type_description, list) else [self.type_description]

        for type_desc in type_descriptions:
            for pattern, prefix in patterns:
                matches = re.findall(pattern, type_desc)
                for match in matches:
                    referenced.append(f"{prefix}.{match}")

        return referenced

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Артикул",
                "synonym": "Артикул",
                "comment": "Код производителя",
                "type_description": "Строка(25, Переменная)",
                "usage": "ДляЭлемента",
                "indexing": "Индексировать",
                "guid": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
            }
        }


class TabularSection(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Табличная часть объекта метаданных"""

    name: str = Field(..., description="Имя табличной части")
    synonym: Optional[str] = Field(default=None, description="Синоним табличной части")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    usage: Optional[str] = Field(default=None, description="Использование (например: 'ДляЭлемента')")
    attributes: Dict[str, Attribute] = Field(default_factory=dict, description="Реквизиты табличной части (изменено с List на Dict)")
    guid: Optional[str] = Field(default=None, description="UUID табличной части")

    @field_validator('usage')
    @classmethod
    def validate_usage(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            valid_usages = ['ДляЭлемента', 'ДляГруппы', 'ДляГруппыИЭлемента']
            if v not in valid_usages:
                raise ValueError(f'Недопустимое значение использования: {v}')
        return v

    def get_attribute_by_name(self, name: str) -> Optional[Attribute]:
        """Получить реквизит табличной части по имени (обновлено для Dict)"""
        return self.attributes.get(name)

    def get_attributes_list(self) -> List[Attribute]:
        """Получить список реквизитов (для совместимости с векторной БД)"""
        return list(self.attributes.values())

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Товары",
                "synonym": "Товары",
                "comment": "Список товаров в документе",
                "usage": "ДляЭлемента",
                "attributes": [],
                "guid": "b2c3d4e5-f6a7-8901-bcde-f12345678901"
            }
        }


class Resource(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Ресурс регистра"""

    name: str = Field(..., description="Имя ресурса")
    synonym: Optional[str] = Field(default=None, description="Синоним ресурса")
    type_description: Optional[Union[str, List[str]]] = Field(default=None, description="Описание типа: строка для одиночного типа или список для составных типов")
    balance: Optional[bool] = Field(default=None, description="Балансовый ресурс (для регистров накопления)")
    guid: Optional[str] = Field(default=None, description="UUID ресурса")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Сумма",
                "synonym": "Сумма",
                "type_description": "Число(15, 2)",
                "balance": True,
                "guid": "c3d4e5f6-a7b8-9012-cdef-123456789012"
            }
        }


class Dimension(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Измерение регистра"""

    name: str = Field(..., description="Имя измерения")
    synonym: Optional[str] = Field(default=None, description="Синоним измерения")
    type_description: Optional[Union[str, List[str]]] = Field(default=None, description="Описание типа: строка для одиночного типа или список для составных типов")
    master: Optional[bool] = Field(default=None, description="Ведущее измерение")
    guid: Optional[str] = Field(default=None, description="UUID измерения")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Номенклатура",
                "synonym": "Номенклатура",
                "type_description": "СправочникСсылка.Номенклатура",
                "master": True,
                "guid": "d4e5f6a7-b8c9-0123-def0-123456789abc"
            }
        }


class Form(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Форма объекта метаданных"""

    name: str = Field(..., description="Имя формы")
    synonym: Optional[str] = Field(default=None, description="Синоним формы")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    form_type: Optional[str] = Field(default=None, description="Тип формы (например: 'ФормаОбъекта', 'ФормаСписка', 'ФормаВыбора')")
    guid: Optional[str] = Field(default=None, description="UUID формы")

    @field_validator('form_type')
    @classmethod
    def validate_form_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            valid_types = ['ФормаОбъекта', 'ФормаСписка', 'ФормаВыбора', 'ФормаГруппы', 'ФормаПодбора']
            if v not in valid_types:
                raise ValueError(f'Недопустимый тип формы: {v}')
        return v

    class Config:
        json_schema_extra = {
            "example": {
                "name": "ФормаЭлемента",
                "synonym": "Форма элемента",
                "comment": "Основная форма элемента справочника",
                "form_type": "ФормаОбъекта",
                "guid": "e5f6a7b8-c9d0-1234-ef01-23456789abcd"
            }
        }


class Command(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Команда объекта метаданных"""

    name: str = Field(..., description="Имя команды")
    synonym: Optional[str] = Field(default=None, description="Синоним команды")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    command_group: Optional[str] = Field(default=None, description="Группа команд")
    guid: Optional[str] = Field(default=None, description="UUID команды")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Печать",
                "synonym": "Печать",
                "comment": "Команда печати документа",
                "command_group": "ФормаКомандыПечати",
                "guid": "f6a7b8c9-d0e1-2345-f012-3456789abcde"
            }
        }


class Layout(BaseModel, NameValidatorMixin, UUIDValidatorMixin):
    """Макет объекта метаданных"""

    name: str = Field(..., description="Имя макета")
    synonym: Optional[str] = Field(default=None, description="Синоним макета")
    layout_type: Optional[str] = Field(default=None, description="Тип макета (например: 'МакетОформленияКомпоновкиДанных')")
    guid: Optional[str] = Field(default=None, description="UUID макета")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "ПечатнаяФорма",
                "synonym": "Печатная форма",
                "layout_type": "МакетОформленияКомпоновкиДанных",
                "guid": "a7b8c9d0-e1f2-3456-0123-456789abcdef"
            }
        }


class Subsystem(BaseModel, NameValidatorMixin):
    """Подсистема конфигурации"""

    name: str = Field(..., description="Имя подсистемы")
    synonym: Optional[str] = Field(default=None, description="Синоним")
    comment: Optional[str] = Field(default=None, description="Комментарий")
    full_path: str = Field(..., description="Полный путь подсистемы")
    parent_subsystem: Optional[str] = Field(default=None, description="Родительская подсистема")
    content: List[str] = Field(default_factory=list, description="Содержимое подсистемы")

    @field_validator('full_path')
    @classmethod
    def validate_full_path(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError('Полный путь подсистемы не может быть пустым')
        return v.strip()

    def contains_object(self, object_full_name: str) -> bool:
        """Проверить, содержит ли подсистема указанный объект"""
        return object_full_name in self.content

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Склад",
                "synonym": "Склад",
                "comment": "Складской учет",
                "full_path": "Подсистема.Склад",
                "parent_subsystem": None,
                "content": ["Справочник.Номенклатура", "Документ.ПриходнаяНакладная"]
            }
        }


# Класс для валидации UUID
class UUID(str):
    """Класс для валидации и хранения UUID"""
    
    def __new__(cls, value):
        if not isinstance(value, str):
            raise ValueError('UUID должен быть строкой')
        if not re.match(UUID_PATTERN, value):
            raise ValueError(f'Неверный формат UUID: {value}')
        return super().__new__(cls, value)
    
    @classmethod
    def __get_validators__(cls):
        yield cls.validate
    
    @classmethod
    def validate(cls, v):
        if not isinstance(v, str):
            raise ValueError('UUID должен быть строкой')
        if not re.match(UUID_PATTERN, v):
            raise ValueError(f'Неверный формат UUID: {v}')
        return cls(v)


# Новые модели для веб-сервисов
class HTTPServiceMethod(BaseModel):
    """HTTP метод (GET, POST, PUT, DELETE и т.д.)"""
    name: str = Field(..., description="Имя метода (GET, POST, etc.)")
    synonym: Optional[str] = Field(default=None, description="Синоним метода")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "POST",
                "synonym": "POST"
            }
        }


class HTTPServiceURLTemplate(BaseModel, NameValidatorMixin):
    """Шаблон URL HTTP сервиса"""
    name: str = Field(..., description="Имя шаблона URL")
    synonym: Optional[str] = Field(default=None, description="Синоним шаблона")
    methods: Dict[str, HTTPServiceMethod] = Field(default_factory=dict, description="HTTP методы шаблона")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Begin",
                "synonym": "Begin",
                "methods": {
                    "POST": {"name": "POST", "synonym": "POST"}
                }
            }
        }


class WebServiceParameter(BaseModel):
    """Параметр операции веб-сервиса"""
    name: str = Field(..., description="Имя параметра")
    synonym: Optional[str] = Field(default=None, description="Синоним параметра")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Param1",
                "synonym": "Parameter 1"
            }
        }


class WebServiceOperation(BaseModel, NameValidatorMixin):
    """Операция веб-сервиса"""
    name: str = Field(..., description="Имя операции")
    synonym: Optional[str] = Field(default=None, description="Синоним операции")
    parameters: Dict[str, WebServiceParameter] = Field(default_factory=dict, description="Параметры операции")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "GetData",
                "synonym": "Get data",
                "parameters": {
                    "Param1": {"name": "Param1", "synonym": "Parameter 1"}
                }
            }
        }


# Экспортируемые классы и функции
__all__ = [
    'MetadataObject',
    'MetadataRelation',
    'ConfigurationInfo',
    'Attribute',
    'Subsystem',
    'Form',
    'Command',
    'Dimension',
    'Resource',
    'TabularSection',
    'Layout',
    'UUID',
    'HTTPServiceMethod',
    'HTTPServiceURLTemplate',
    'WebServiceParameter',
    'WebServiceOperation'
]
