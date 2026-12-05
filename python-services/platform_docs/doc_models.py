"""Модели данных для документации платформы 1С из .hbk файлов"""

from enum import Enum
from typing import List, Optional, Dict
from pydantic import BaseModel, Field


class DocumentType(str, Enum):
    """Типы документации 1С"""
    GLOBAL_FUNCTION = "global_function"
    GLOBAL_PROCEDURE = "global_procedure"
    GLOBAL_PROPERTY = "global_property"
    OBJECT_METHOD = "object_method"
    OBJECT_PROPERTY = "object_property"
    OBJECT_CONSTRUCTOR = "object_constructor"
    OBJECT = "object"
    # Новые типы для расширенной документации
    DATA_TYPE = "data_type"              # Типы данных (Строка, ТаблицаЗначений и т.д.)
    ENUMERATION = "enumeration"          # Перечисления платформы (РежимЗаписиДокумента и т.д.)
    CONSTANT = "constant"                # Константы глобального контекста (Символы.ПС и т.д.)
    UNKNOWN = "unknown"


class Parameter(BaseModel):
    """Параметр функции/метода"""
    name: str = Field(description="Имя параметра")
    type: str = Field(default="Произвольный", description="Тип параметра")
    description: str = Field(default="", description="Описание параметра")
    required: bool = Field(default=True, description="Обязательный параметр")


class EnumerationValue(BaseModel):
    """Значение перечисления платформы"""
    name: str = Field(description="Имя значения (русское)")
    name_en: str = Field(default="", description="Имя значения (английское)")
    description: str = Field(default="", description="Описание значения")


class Documentation(BaseModel):
    """Документация элемента платформы"""

    # Идентификация
    id: str = Field(description="Уникальный идентификатор")
    type: DocumentType = Field(description="Тип документации")
    name: str = Field(description="Имя элемента (русское)")
    name_en: str = Field(default="", description="Имя элемента (английское)")

    # Синтаксис
    syntax_ru: str = Field(default="", description="Синтаксис на русском")
    syntax_en: str = Field(default="", description="Синтаксис на английском")

    # Документация
    description: str = Field(default="", description="Описание")
    parameters: List[Parameter] = Field(default_factory=list, description="Параметры")
    return_type: str = Field(default="", description="Возвращаемое значение")

    # Примеры
    examples: List[str] = Field(default_factory=list, description="Примеры кода")

    # Метаданные
    category: str = Field(default="", description="Категория")
    version_from: str = Field(default="", description="Доступно с версии")
    source_file: str = Field(default="", description="Исходный файл в архиве")

    # Для объектов
    object_name: Optional[str] = Field(default=None, description="Имя объекта (для методов/свойств)")

    # Для перечислений (DocumentType.ENUMERATION)
    enum_values: List["EnumerationValue"] = Field(
        default_factory=list,
        description="Значения перечисления"
    )

    # Для типов данных (DocumentType.DATA_TYPE)
    type_properties: List[Parameter] = Field(
        default_factory=list,
        description="Свойства типа данных"
    )
    type_methods: List[str] = Field(
        default_factory=list,
        description="Методы типа данных (имена)"
    )


class HBKEntry(BaseModel):
    """Запись в .hbk архиве"""
    path: str = Field(description="Путь файла в архиве")
    size: int = Field(description="Размер файла")
    is_dir: bool = Field(description="Является директорией")
    content: Optional[bytes] = Field(default=None, description="Содержимое файла")


class CategoryInfo(BaseModel):
    """Информация о категории документации"""
    name: str = Field(description="Имя категории")
    title: str = Field(description="Заголовок категории")
    description: str = Field(default="", description="Описание категории")
    version: str = Field(default="", description="Версия платформы")


class HBKFileInfo(BaseModel):
    """Информация о .hbk файле"""
    path: str = Field(description="Путь к файлу")
    name: str = Field(description="Имя файла")
    size: int = Field(description="Размер в байтах")
    entries_count: int = Field(default=0, description="Количество записей")


class ParsedHBK(BaseModel):
    """Результат парсинга .hbk файла"""
    file_info: HBKFileInfo = Field(description="Информация о файле")
    categories: Dict[str, CategoryInfo] = Field(default_factory=dict, description="Категории")
    documentation: List[Documentation] = Field(default_factory=list, description="Документация")
    errors: List[str] = Field(default_factory=list, description="Ошибки парсинга")
    stats: Dict[str, int] = Field(default_factory=dict, description="Статистика")
