"""Парсер текстовых отчетов конфигураций 1С (адаптировано для OneMCP)"""

import logging
import os
import re
import time
from typing import List, Optional, Tuple, Dict, Any
from dataclasses import dataclass
from enum import Enum
from collections import OrderedDict
import json

from .metadata import (
    MetadataObject,
    MetadataRelation,
    ConfigurationInfo,
    Subsystem,
    Attribute,
    TabularSection,
    Form,
    Command,
    Layout,
    Resource,
    Dimension,
    HTTPServiceMethod,
    HTTPServiceURLTemplate,
    WebServiceParameter,
    WebServiceOperation,
    JSON_KEY_MAPPING,
)

logger = logging.getLogger(__name__)


class ConfigParserError(Exception):
    """Базовое исключение для ошибок парсера"""

    pass


class ReferenceExtractor:
    """Извлекает ссылки на объекты метаданных из описаний типов реквизитов"""

    _REFERENCE_TYPE_TO_PLURAL = {
        "Справочник": "Справочники", "Документ": "Документы", "Перечисление": "Перечисления",
        "РегистрСведений": "РегистрыСведений", "РегистрНакопления": "РегистрыНакопления",
        "РегистрБухгалтерии": "РегистрыБухгалтерии", "РегистрРасчета": "РегистрыРасчета",
        "ПланСчетов": "ПланыСчетов", "ПланОбмена": "ПланыОбмена",
        "ПланВидовРасчета": "ПланыВидовРасчета", "ПланВидовХарактеристик": "ПланыВидовХарактеристик",
    }

    @staticmethod
    def extract_referenced_objects(type_desc) -> List[str]:
        if not type_desc:
            return []
        if isinstance(type_desc, list):
            type_desc = ' '.join(str(t) for t in type_desc if t)
        cleaned_type = ' '.join(type_desc.split())
        pattern = r'(Справочник|Документ|Регистр\w*|План\w*|Перечисление)Ссылка\.(\w+)'
        result = []
        for obj_type, obj_name in re.findall(pattern, cleaned_type):
            full_type = ReferenceExtractor._full_object_type(obj_type, cleaned_type)
            # Цели связей хранятся во множественной форме («Справочники.X»),
            # иначе входящие связи попадают на несуществующие ключи
            full_type = ReferenceExtractor._REFERENCE_TYPE_TO_PLURAL.get(full_type, full_type)
            result.append(f"{full_type}.{obj_name}")
        return result

    @staticmethod
    def extract_defined_types(type_desc) -> List[str]:
        """Извлекает имена определяемых типов («ОпределяемыйТип.X») из описания типа"""
        if not type_desc:
            return []
        if isinstance(type_desc, list):
            type_desc = ' '.join(str(t) for t in type_desc if t)
        cleaned_type = ' '.join(type_desc.split())
        return re.findall(r'ОпределяемыйТип\.(\w+)', cleaned_type)

    @staticmethod
    def _full_object_type(obj_type: str, cleaned_type: str) -> str:
        if obj_type == 'Регистр':
            if 'Накопления' in cleaned_type:
                return 'РегистрНакопления'
            elif 'Бухгалтерии' in cleaned_type:
                return 'РегистрБухгалтерии'
            elif 'Расчета' in cleaned_type:
                return 'РегистрРасчета'
            return 'РегистрСведений'
        elif obj_type == 'План':
            if 'Счетов' in cleaned_type:
                return 'ПланСчетов'
            elif 'Обмена' in cleaned_type:
                return 'ПланОбмена'
            elif 'ВидовРасчета' in cleaned_type:
                return 'ПланВидовРасчета'
            return 'ПланВидовХарактеристик'
        return obj_type


class RelationBuilder:
    """Строит связи между объектами метаданных по типам реквизитов"""

    @staticmethod
    def build_defined_type_map(metadata_objects: List[MetadataObject]) -> Dict[str, List[str]]:
        """Карта «ОпределяемыйТип.X → [целевые объекты]» из type_composition."""
        compositions: Dict[str, List[str]] = {}
        for obj in metadata_objects:
            if obj.object_type == 'ОпределяемыеТипы':
                composition = getattr(obj, 'type_composition', None) or []
                if composition:
                    compositions[obj.name] = list(composition)
        result: Dict[str, List[str]] = {}
        for dt_name in compositions:
            targets, unknown = RelationBuilder._expand_defined_type(dt_name, compositions, set())
            if unknown:
                logger.warning(
                    f"ОпределяемыйТип.{dt_name}: в составе нет объектов для "
                    f"{', '.join('ОпределяемыйТип.' + u for u in sorted(unknown))} — пропуск"
                )
            seen: set = set()
            result[dt_name] = [t for t in targets if not (t in seen or seen.add(t))]
        return result

    @staticmethod
    def _expand_defined_type(dt_name: str, compositions: Dict[str, List[str]], visited: set):
        """Рекурсивное раскрытие состава; циклы DT→DT не раскрываются повторно."""
        if dt_name in visited:
            return [], set()
        visited.add(dt_name)
        targets: List[str] = []
        unknown: set = set()
        for element in compositions.get(dt_name, []):
            targets.extend(ReferenceExtractor.extract_referenced_objects(element))
            for nested in ReferenceExtractor.extract_defined_types(element):
                if nested not in compositions:
                    unknown.add(nested)
                    continue
                nested_targets, nested_unknown = RelationBuilder._expand_defined_type(
                    nested, compositions, visited
                )
                targets.extend(nested_targets)
                unknown.update(nested_unknown)
        return targets, unknown

    @staticmethod
    def build_relations(metadata_objects: List[MetadataObject]) -> List[MetadataRelation]:
        defined_type_map = RelationBuilder.build_defined_type_map(metadata_objects)
        direct_relations: List[MetadataRelation] = []
        defined_type_relations: List[MetadataRelation] = []

        def collect(object_full_name: str, attributes, label: str = "Реквизит"):
            direct, via_dt = RelationBuilder._from_attributes(
                object_full_name, attributes, defined_type_map, label
            )
            direct_relations.extend(direct)
            defined_type_relations.extend(via_dt)

        for obj in metadata_objects:
            obj_full_name = obj.full_name
            # Реквизиты объекта
            attrs = obj.attributes.values() if isinstance(obj.attributes, dict) else (obj.attributes or [])
            collect(obj_full_name, attrs)
            # Реквизиты табличных частей
            ts_iter = obj.tabular_sections.values() if isinstance(obj.tabular_sections, dict) else (obj.tabular_sections or [])
            for ts in ts_iter:
                ts_attrs = ts.attributes if hasattr(ts, 'attributes') else []
                # attributes — словарь {имя: Attribute}: итерация по нему даёт
                # ключи-строки, из которых тип не извлечь
                if isinstance(ts_attrs, dict):
                    ts_attrs = list(ts_attrs.values())
                collect(obj_full_name, ts_attrs or [])
            # Ресурсы и измерения регистров
            for label, collection in (("Ресурс", obj.resources), ("Измерение", obj.dimensions)):
                if isinstance(collection, dict) and collection:
                    collect(obj_full_name, list(collection.values()), label)

        # Дедупликация по (source, target): прямые связи приоритетнее связей через ОпределяемыйТип
        relations: List[MetadataRelation] = []
        seen: set = set()
        for rel in direct_relations + defined_type_relations:
            key = (rel.source_object, rel.target_object)
            if key in seen:
                continue
            seen.add(key)
            relations.append(rel)
        return relations

    @staticmethod
    def _from_attributes(
        object_full_name: str,
        attributes,
        defined_type_map: Optional[Dict[str, List[str]]] = None,
        label: str = "Реквизит",
    ) -> Tuple[List[MetadataRelation], List[MetadataRelation]]:
        """Возвращает (прямые связи, связи через ОпределяемыйТип)."""
        defined_type_map = defined_type_map or {}
        direct: List[MetadataRelation] = []
        via_defined_type: List[MetadataRelation] = []

        def add(target: str, description: str, bucket: List[MetadataRelation]):
            try:
                bucket.append(MetadataRelation(
                    source_object=object_full_name,
                    target_object=target,
                    relation_type="использует",
                    description=description,
                ))
            except Exception as e:
                logger.warning(f"Ошибка создания связи {object_full_name} -> {target}: {e}")

        for attr in attributes:
            type_desc = getattr(attr, 'type_description', None) or (attr.get('type_description') if isinstance(attr, dict) else None)
            attr_name = getattr(attr, 'name', None) or (attr.get('name', '') if isinstance(attr, dict) else '')
            if not type_desc:
                continue
            for ref_obj in ReferenceExtractor.extract_referenced_objects(type_desc):
                add(ref_obj, f"{label} {attr_name}", direct)
            for dt_name in ReferenceExtractor.extract_defined_types(type_desc):
                for ref_obj in defined_type_map.get(dt_name, ()):
                    add(ref_obj, f"{label} {attr_name} (через ОпределяемыйТип.{dt_name})", via_defined_type)
        return direct, via_defined_type


class FileFormatError(ConfigParserError):
    """Ошибка формата файла"""

    pass


class EncodingError(ConfigParserError):
    """Ошибка кодировки файла"""

    pass


class EncodingType(Enum):
    """Поддерживаемые кодировки"""

    UTF16_LE = "utf-16-le"
    UTF8 = "utf-8"
    CP1251 = "cp1251"


@dataclass
class ParseStats:
    """Статистика парсинга"""

    start_time: float
    end_time: Optional[float] = None
    lines_processed: int = 0
    objects_found: int = 0
    subsystems_found: int = 0
    relations_found: int = 0
    errors_count: int = 0

    @property
    def duration(self) -> float:
        """Длительность парсинга в секундах"""
        if self.end_time:
            return self.end_time - self.start_time
        return time.time() - self.start_time

    def finish(self):
        """Завершить подсчет времени"""
        self.end_time = time.time()


class EncodingDetector:
    """Детектор кодировок файла (взято из extract_objects_with_types_final.py)"""

    # Приоритетная кодировка для файлов 1С - UTF-16 LE (как в эталоне)
    DEFAULT_ENCODING = EncodingType.UTF16_LE

    # Резервные кодировки для попытки автоопределения
    FALLBACK_ENCODINGS = [
        EncodingType.UTF8,
        EncodingType.CP1251,
    ]

    @classmethod
    def detect_encoding(cls, file_path: str) -> EncodingType:
        """
        Определить кодировку файла

        По умолчанию использует UTF-16 LE (как в эталонном extract_objects_with_types_final.py:98)
        При ошибке пытается определить автоматически через BOM и эвристики
        """
        logger.info(f"Определение кодировки файла: {file_path}")

        # 1) Пробуем приоритетную кодировку UTF-16 LE (как в эталоне)
        try:
            with open(
                file_path, "r", encoding=cls.DEFAULT_ENCODING.value, errors="strict"
            ) as f:
                # Читаем небольшой фрагмент для проверки
                f.read(1000)
                logger.info(
                    f"Используется приоритетная кодировка: {cls.DEFAULT_ENCODING.value}"
                )
                return cls.DEFAULT_ENCODING
        except (UnicodeDecodeError, Exception) as e:
            logger.debug(
                f"Приоритетная кодировка {cls.DEFAULT_ENCODING.value} не подошла: {e}"
            )

        # 2) Быстрая проверка BOM в бинарном режиме
        try:
            with open(file_path, "rb") as fb:
                bom = fb.read(4)
                if bom.startswith(b"\xff\xfe"):
                    logger.debug("Обнаружен BOM UTF-16 LE")
                    return EncodingType.UTF16_LE
                if bom.startswith(b"\xef\xbb\xbf"):
                    logger.debug("Обнаружен BOM UTF-8")
                    return EncodingType.UTF8
        except Exception as e:
            logger.debug(f"Не удалось прочитать BOM: {e}")

        # 3) Эвристика: наличие NUL-байтов в первых килобайтах → вероятно UTF-16
        try:
            with open(file_path, "rb") as fb:
                head = fb.read(4096)
                if b"\x00" in head:
                    logger.debug(
                        "Обнаружены NUL-байты в заголовке — предполагаем UTF-16 LE"
                    )
                    return EncodingType.UTF16_LE
        except Exception as e:
            logger.debug(f"Не удалось выполнить эвристику NUL-байтов: {e}")

        # 4) Перебор резервных кодировок
        for encoding in cls.FALLBACK_ENCODINGS:
            try:
                with open(
                    file_path, "r", encoding=encoding.value, errors="strict"
                ) as f:
                    f.read(1000)
                    logger.info(f"Определена резервная кодировка: {encoding.value}")
                    return encoding
            except UnicodeDecodeError:
                continue
            except Exception as e:
                logger.debug(f"Ошибка при попытке кодировки {encoding.value}: {e}")
                continue

        raise EncodingError(f"Не удалось определить кодировку файла {file_path}")


class TextToJSONConverter:
    """
    Конвертер текстового отчета 1С в JSON структуру.
    Портирован из extract_objects_with_types_final.py
    """

    @staticmethod
    def extract_synonym(lines: List[str], start_line: int) -> Optional[str]:
        """
        Извлекает значение синонима из следующих строк после определения объекта

        Args:
            lines: Все строки файла
            start_line: Номер строки, после которой начинать поиск (1-based)

        Returns:
            Значение синонима или None
        """
        # Ищем "Синоним:" в следующих 10 строках
        for i in range(start_line, min(start_line + 10, len(lines))):
            line = lines[i].strip()

            # Если нашли строку с "Синоним:"
            if line.startswith("Синоним:"):
                # Извлекаем значение из кавычек
                synonym_match = re.search(r'Синоним:\s*"([^"]*)"', line)
                if synonym_match:
                    return synonym_match.group(1)

            # Прерываем поиск, если встретили новое определение объекта
            if line.startswith("- "):
                break

        return None

    @staticmethod
    def extract_field_value(
        lines: List[str], start_line: int, field_name: str, max_lines: int = 10
    ) -> Optional[str]:
        """
        Универсальная функция для извлечения значения любого поля метаданных

        Args:
            lines: Все строки файла
            start_line: Номер строки, после которой начинать поиск (1-based)
            field_name: Имя поля (например, "УИД", "Комментарий", "Использование")
            max_lines: Максимальное количество строк для поиска

        Returns:
            Значение поля или None
        """
        # Ищем поле в следующих max_lines строках
        for i in range(start_line, min(start_line + max_lines, len(lines))):
            line = lines[i].strip()

            # Если нашли строку с искомым полем
            if line.startswith(f"{field_name}:"):
                # Извлекаем значение из кавычек
                value_match = re.search(rf'{field_name}:\s*"([^"]*)"', line)
                if value_match:
                    return value_match.group(1)

                # Если значение без кавычек (например, для UUID)
                value_match_no_quotes = re.search(rf"{field_name}:\s*(\S+)", line)
                if value_match_no_quotes:
                    return value_match_no_quotes.group(1)

            # Прерываем поиск, если встретили новое определение объекта
            if line.startswith("- "):
                break

        return None

    @staticmethod
    def set_field_synonym(
        objects_structure: Dict, base_object: str, field_path: List[str], synonym: str
    ):
        """
        Устанавливает синоним для поля

        Args:
            objects_structure: Общая структура объектов
            base_object: Базовый объект
            field_path: Путь к полю
            synonym: Значение синонима
        """
        if not field_path or base_object not in objects_structure:
            return

        # Навигация по структуре к нужному полю
        current = objects_structure[base_object]
        for key in field_path[:-1]:
            if key in current and isinstance(current[key], dict):
                current = current[key]
            else:
                return

        # Устанавливаем синоним для последнего поля
        field_name = field_path[-1]
        if isinstance(current, dict) and field_name in current:
            if isinstance(current[field_name], dict):
                current[field_name]["Синоним"] = synonym

    @staticmethod
    def set_field_metadata(
        objects_structure: Dict,
        base_object: str,
        field_path: List[str],
        metadata_name: str,
        metadata_value: str,
    ):
        """
        Устанавливает произвольное поле метаданных для объекта или его свойства

        Args:
            objects_structure: Общая структура объектов
            base_object: Базовый объект
            field_path: Путь к полю (пустой список для базового объекта)
            metadata_name: Имя метаданных (например, "УИД", "Комментарий")
            metadata_value: Значение метаданных
        """
        if base_object not in objects_structure:
            return

        # Если field_path пустой - устанавливаем для базового объекта
        if not field_path:
            objects_structure[base_object][metadata_name] = metadata_value
            return

        # Навигация по структуре к нужному полю
        current = objects_structure[base_object]
        for key in field_path[:-1]:
            if key in current and isinstance(current[key], dict):
                current = current[key]
            else:
                return

        # Устанавливаем метаданные для последнего поля
        field_name = field_path[-1]
        if isinstance(current, dict) and field_name in current:
            if isinstance(current[field_name], dict):
                current[field_name][metadata_name] = metadata_value

    @staticmethod
    def process_field_path(obj_structure: Dict, path_parts: List[str]) -> List[str]:
        """
        Обрабатывает путь поля и добавляет его в структуру

        Args:
            obj_structure: Словарь структуры объекта
            path_parts: Части пути после базового объекта

        Returns:
            Путь к полю для установки типа
        """
        if not path_parts:
            return []

        if len(path_parts) == 2:
            # Формат: ТипСвойства.Имя (например, Реквизиты.ИмяПоля)
            property_type = path_parts[0]
            property_name = path_parts[1]

            if property_type not in obj_structure:
                obj_structure[property_type] = {}

            if property_name not in obj_structure[property_type]:
                obj_structure[property_type][property_name] = {}

            return [property_type, property_name]

        elif len(path_parts) == 3:
            # Формат: ТипСвойства.ИмяТЧ.Подсвойство (например, ТабличныеЧасти.ИмяТЧ.Реквизит)
            property_type = path_parts[0]
            tc_name = path_parts[1]
            sub_property = path_parts[2]

            if property_type not in obj_structure:
                obj_structure[property_type] = {}

            if tc_name not in obj_structure[property_type]:
                obj_structure[property_type][tc_name] = {}

            if sub_property not in obj_structure[property_type][tc_name]:
                obj_structure[property_type][tc_name][sub_property] = {}

            return [property_type, tc_name, sub_property]

        elif len(path_parts) == 4:
            # Формат: ТипСвойства.ИмяТЧ.ТипПодсвойства.Имя (например, ТабличныеЧасти.ИмяТЧ.Реквизиты.ИмяПоля)
            property_type = path_parts[0]
            tc_name = path_parts[1]
            sub_property_type = path_parts[2]
            property_name = path_parts[3]

            if property_type not in obj_structure:
                obj_structure[property_type] = {}

            if tc_name not in obj_structure[property_type]:
                obj_structure[property_type][tc_name] = {}

            if sub_property_type not in obj_structure[property_type][tc_name]:
                obj_structure[property_type][tc_name][sub_property_type] = {}

            if (
                property_name
                not in obj_structure[property_type][tc_name][sub_property_type]
            ):
                obj_structure[property_type][tc_name][sub_property_type][
                    property_name
                ] = {}

            return [property_type, tc_name, sub_property_type, property_name]

        return []

    @staticmethod
    def set_field_type(
        objects_structure: Dict,
        base_object: str,
        field_path: List[str],
        types: List[str],
    ):
        """
        Устанавливает тип для поля

        Args:
            objects_structure: Общая структура объектов
            base_object: Базовый объект
            field_path: Путь к полю
            types: Список типов данных
        """
        if not field_path or base_object not in objects_structure:
            return

        # Навигация по структуре к нужному полю
        current = objects_structure[base_object]
        for key in field_path[:-1]:
            if key in current and isinstance(current[key], dict):
                current = current[key]
            else:
                return

        # Устанавливаем тип для последнего поля
        field_name = field_path[-1]
        if isinstance(current, dict) and field_name in current:
            if isinstance(current[field_name], dict):
                current[field_name]["Тип"] = types[0] if len(types) == 1 else types

    @staticmethod
    def extract_enum_values(
        lines: List[str], start_line: int
    ) -> Dict[str, Dict[str, str]]:
        """
        Извлекает значения перечисления из блока "ЗначенияПеречисления:"

        Args:
            lines: Все строки файла
            start_line: Номер строки с "- Перечисления.ИмяПеречисления" (1-based)

        Returns:
            Словарь {имя_значения: {метаданные}}
        """
        enum_values = {}

        # Ищем блок "ЗначенияПеречисления:" после определения перечисления
        enum_block_start = None
        for i in range(start_line, min(start_line + 50, len(lines))):
            line = lines[i].strip()
            if line.startswith("ЗначенияПеречисления:"):
                enum_block_start = i + 1
                break
            # Прерываем поиск, если встретили новое определение объекта
            if line.startswith("- ") and i != start_line - 1:
                break

        if enum_block_start is None:
            return enum_values

        # Парсим значения перечисления
        current_enum_value = None
        for i in range(enum_block_start, min(enum_block_start + 200, len(lines))):
            line = lines[i]
            line_stripped = line.strip()

            # Пропускаем пустые строки
            if not line_stripped:
                continue

            # Если строка начинается с '-', то это новое значение перечисления
            if line_stripped.startswith("- "):
                # Проверяем, это значение перечисления или новый объект
                # Значения перечисления имеют отступ
                if line.startswith(("\t", "  ", "    ")):
                    # Извлекаем имя значения
                    value_match = re.search(r'-\s*"?([^"]+)"?', line_stripped)
                    if value_match:
                        current_enum_value = value_match.group(1).strip()
                        if current_enum_value not in enum_values:
                            enum_values[current_enum_value] = {}

                        # Извлекаем синоним для значения перечисления
                        synonym = TextToJSONConverter.extract_synonym(lines, i + 1)
                        if synonym:
                            enum_values[current_enum_value]["Синоним"] = synonym
                else:
                    # Это новый объект метаданных - заканчиваем парсинг
                    break
            # Если строка без отступа и начинается с заглавной буквы - это новый блок
            elif (
                not line.startswith(("\t", " "))
                and line_stripped
                and line_stripped[0].isupper()
            ):
                break

        return enum_values

    @staticmethod
    def extract_predefined_items(
        lines: List[str], start_line: int
    ) -> Dict[str, Dict[str, Any]]:
        """
        Извлекает предопределенные элементы из блока "Предопределенные:"

        Args:
            lines: Все строки файла
            start_line: Номер строки с определением объекта (1-based)

        Returns:
            Словарь {имя_элемента: {метаданные}}
        """
        predefined = {}

        # Ищем блок "Предопределенные:" после определения объекта
        predefined_block_start = None
        for i in range(start_line, min(start_line + 100, len(lines))):
            line = lines[i].strip()
            if line.startswith("Предопределенные:"):
                predefined_block_start = i + 1
                break
            # Прерываем поиск, если встретили новое определение объекта
            if line.startswith("- ") and i != start_line - 1:
                break

        if predefined_block_start is None:
            return predefined

        # Парсим предопределенные элементы
        current_predefined_item = None
        for i in range(
            predefined_block_start, min(predefined_block_start + 500, len(lines))
        ):
            line = lines[i]
            line_stripped = line.strip()

            # Пропускаем пустые строки
            if not line_stripped:
                continue

            # Если строка начинается с '-', то это новый предопределенный элемент
            if line_stripped.startswith("- "):
                # Проверяем, это предопределенный элемент или новый объект
                # Предопределенные элементы имеют отступ
                if line.startswith(("\t", "  ", "    ")):
                    # Извлекаем имя элемента
                    item_match = re.search(r'-\s*"?([^"]+)"?', line_stripped)
                    if item_match:
                        current_predefined_item = item_match.group(1).strip()
                        if current_predefined_item not in predefined:
                            predefined[current_predefined_item] = {}

                        # Извлекаем синоним для предопределенного элемента
                        synonym = TextToJSONConverter.extract_synonym(lines, i + 1)
                        if synonym:
                            predefined[current_predefined_item]["Синоним"] = synonym

                        # Извлекаем UUID
                        guid = TextToJSONConverter.extract_field_value(
                            lines, i + 1, "УИД", max_lines=10
                        )
                        if guid:
                            predefined[current_predefined_item]["УИД"] = guid

                        # Извлекаем комментарий
                        comment = TextToJSONConverter.extract_field_value(
                            lines, i + 1, "Комментарий", max_lines=10
                        )
                        if comment:
                            predefined[current_predefined_item]["Комментарий"] = comment
                else:
                    # Это новый объект метаданных - заканчиваем парсинг
                    break
            # Если строка без отступа и начинается с заглавной буквы - это новый блок
            elif (
                not line.startswith(("\t", " "))
                and line_stripped
                and line_stripped[0].isupper()
            ):
                # Проверяем, не является ли это свойством внутри предопределенного элемента
                if ":" not in line_stripped:
                    break

        return predefined

    @staticmethod
    def _split_composite_type(type_value: str) -> List[str]:
        """Разделяет строку типа на отдельные типы по запятым вне скобок"""
        types: List[str] = []
        if "," in type_value:
            current_type = ""
            bracket_count = 0
            for char in type_value:
                if char == "(":
                    bracket_count += 1
                elif char == ")":
                    bracket_count -= 1
                elif char == "," and bracket_count == 0:
                    if current_type.strip():
                        types.append(current_type.strip())
                    current_type = ""
                    continue
                current_type += char
            if current_type.strip():
                types.append(current_type.strip())
        else:
            types = [type_value.strip()]
        return types

    @staticmethod
    def parse_base_object_type_block(lines: List[str], start_line: int) -> List[str]:
        """
        Разбирает блок «Тип:» на уровне базового объекта.
        У реквизитов блок «Тип:» привязан к пути поля, а у ОпределяемыхТипов
        состав типа идёт сразу после определения объекта.
        """
        for i in range(start_line, min(start_line + 30, len(lines))):
            stripped = lines[i].strip()
            # Начался следующий объект («- Имя:») — блока «Тип:» нет
            if stripped.startswith("- "):
                break
            if stripped == "Тип:":
                type_lines = []
                # Состав может быть длинным (десятки типов); границей служат
                # строки-значения в кавычках, а не лимит строк
                for j in range(i + 1, min(i + 1000, len(lines))):
                    next_stripped = lines[j].strip()
                    if not next_stripped:
                        continue
                    if next_stripped.startswith('"'):
                        type_lines.append(next_stripped.strip('"'))
                        continue
                    break
                if type_lines:
                    return TextToJSONConverter._split_composite_type(" ".join(type_lines).strip())
                return []
        return []

    @classmethod
    def convert_text_to_json(
        cls, file_path: str, encoding: Optional[EncodingType] = None
    ) -> Dict[str, Dict]:
        """
        Извлекает уникальные названия объектов и их свойства с типами данных

        Args:
            file_path: Путь к файлу конфигурации
            encoding: Кодировка файла (автоопределение если None)

        Returns:
            Dict {базовый_объект: {структура_свойств_с_типами}}
        """
        # Определяем кодировку, если не указана
        if encoding is None:
            encoding = EncodingDetector.detect_encoding(file_path)
            logger.info(f"Определена кодировка: {encoding.value}")

        objects_structure = {}
        current_base_object = None
        current_field_path = None
        lines = []  # Сохраняем все строки для поиска типов

        try:
            # Открываем файл с определенной кодировкой
            # Используем errors='replace' для обработки некорректных байтов
            with open(file_path, "r", encoding=encoding.value, errors='replace') as file:
                lines = file.readlines()

            in_subsystem_block = False

            for line_num, line in enumerate(lines, 1):
                line = line.strip()
                original_line = lines[
                    line_num - 1
                ]  # Сохраняем оригинальную строку с отступами

                # Пропускаем пустые строки
                if not line:
                    continue

                # Проверяем, не начинаем ли мы блок подсистем
                if line.startswith("- Подсистемы"):
                    in_subsystem_block = True
                    continue

                # Если строка начинается с '-', но не является подсистемой
                if line.startswith("- ") and not in_subsystem_block:
                    # Сбрасываем предыдущий путь к полю
                    current_field_path = None

                    # Извлекаем название объекта из кавычек, если они есть
                    object_match = re.search(r'-\s*"([^"]+)"', line)
                    if object_match:
                        object_name = object_match.group(1)
                    else:
                        # Если нет кавычек, берем все после "- "
                        object_name = line[2:].strip()

                    # Пропускаем подсистемы. Языки — полноценный объект метаданных
                    # (Метаданные.Языки), разбираются как остальные типы
                    if "Подсистемы" in object_name:
                        continue

                    # Проверяем, что это объект 1С (начинается с заглавной буквы латиницы или кириллицы)
                    # и содержит как минимум 2 части через точку
                    if (
                        not re.match(r"^[А-ЯA-Z]", object_name)
                        or "." not in object_name
                    ):
                        continue

                    # Обрабатываем объекты с точечной нотацией
                    parts = object_name.split(".")
                    if len(parts) >= 2:
                        # Имя объекта 1С — идентификатор: без пробелов, вторая
                        # часть (имя) не пуста. Отсекает многострочные подсказки
                        # вида «- Отключается запрос пароля в приложении
                        # 1С:Предприятие.», которые выглядят как начало объекта
                        # и ломали парсинг пустым именем
                        if re.search(r"\s", object_name) or not parts[1].strip():
                            continue

                        # Базовый объект (первые две части)
                        base_object = f"{parts[0]}.{parts[1]}"
                        current_base_object = base_object

                        # Инициализируем структуру объекта
                        if base_object not in objects_structure:
                            objects_structure[base_object] = {}

                        # Если это определение базового объекта (без дополнительных частей), ищем метаданные
                        if len(parts) == 2:
                            # Ищем "Синоним:" на следующих строках
                            synonym = cls.extract_synonym(lines, line_num)
                            if (
                                synonym
                                and "Синоним" not in objects_structure[base_object]
                            ):
                                objects_structure[base_object]["Синоним"] = synonym

                            # Извлекаем дополнительные поля метаданных для базового объекта
                            # УИД (UUID/GUID)
                            guid = cls.extract_field_value(
                                lines, line_num, "УИД", max_lines=15
                            )
                            if guid:
                                cls.set_field_metadata(
                                    objects_structure, base_object, [], "УИД", guid
                                )

                            # Комментарий
                            comment = cls.extract_field_value(
                                lines, line_num, "Комментарий", max_lines=15
                            )
                            if comment:
                                cls.set_field_metadata(
                                    objects_structure,
                                    base_object,
                                    [],
                                    "Комментарий",
                                    comment,
                                )

                            # Извлекаем значения перечисления (для объектов типа "Перечисления")
                            if parts[0] == "Перечисления":
                                enum_values = cls.extract_enum_values(lines, line_num)
                                if enum_values:
                                    objects_structure[base_object][
                                        "ЗначенияПеречисления"
                                    ] = enum_values

                            # Состав определяемого типа: блок «Тип:» идёт на
                            # уровне самого объекта, без пути поля
                            if parts[0] == "ОпределяемыеТипы":
                                composition = cls.parse_base_object_type_block(
                                    lines, line_num
                                )
                                if composition:
                                    objects_structure[base_object]["Тип"] = (
                                        composition[0]
                                        if len(composition) == 1
                                        else composition
                                    )

                            # Извлекаем предопределенные элементы (для справочников, планов видов характеристик и т.д.)
                            if parts[0] in [
                                "Справочники",
                                "ПланыВидовХарактеристик",
                                "ПланыСчетов",
                                "ПланыВидовРасчета",
                            ]:
                                predefined = cls.extract_predefined_items(
                                    lines, line_num
                                )
                                if predefined:
                                    objects_structure[base_object][
                                        "Предопределенные"
                                    ] = predefined

                        # Обрабатываем путь к полю для хранения типа
                        if len(parts) >= 3:
                            current_field_path = cls.process_field_path(
                                objects_structure[base_object], parts[2:]
                            )

                            # Извлекаем синоним для реквизита/свойства
                            synonym = cls.extract_synonym(lines, line_num)
                            if synonym and current_field_path:
                                cls.set_field_synonym(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    synonym,
                                )

                            # Извлекаем дополнительные поля для реквизита/свойства
                            # УИД
                            guid = cls.extract_field_value(
                                lines, line_num, "УИД", max_lines=15
                            )
                            if guid and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "УИД",
                                    guid,
                                )

                            # Комментарий
                            comment = cls.extract_field_value(
                                lines, line_num, "Комментарий", max_lines=15
                            )
                            if comment and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "Комментарий",
                                    comment,
                                )

                            # Использование (для реквизитов)
                            usage = cls.extract_field_value(
                                lines, line_num, "Использование", max_lines=15
                            )
                            if usage and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "Использование",
                                    usage,
                                )

                            # Индексирование
                            indexing = cls.extract_field_value(
                                lines, line_num, "Индексирование", max_lines=15
                            )
                            if indexing and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "Индексирование",
                                    indexing,
                                )

                            # ПолнотекстовыйПоиск
                            full_text = cls.extract_field_value(
                                lines, line_num, "ПолнотекстовыйПоиск", max_lines=15
                            )
                            if full_text and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "ПолнотекстовыйПоиск",
                                    full_text,
                                )

                            # ПроверкаЗаполнения
                            check_filling = cls.extract_field_value(
                                lines, line_num, "ПроверкаЗаполнения", max_lines=15
                            )
                            if check_filling and current_field_path:
                                cls.set_field_metadata(
                                    objects_structure,
                                    current_base_object,
                                    current_field_path,
                                    "ПроверкаЗаполнения",
                                    check_filling,
                                )

                # Ищем строку с типом данных (внутри блока свойства)
                elif line.startswith("Тип:") and current_field_path:
                    # Ищем значение типа на следующих строках
                    type_lines = []

                    # Ищем на следующих строках значение типа с отступом
                    # Составной тип может быть длинным — границей служат
                    # разрывы ниже, а не лимит строк
                    for i in range(line_num, min(line_num + 1000, len(lines))):
                        next_line = lines[i]
                        next_line_stripped = next_line.strip()
                        next_line_raw = next_line.rstrip()

                        # Пропускаем саму строку "Тип:"
                        if i == line_num - 1:
                            continue

                        # Проверяем, что строка имеет отступ и содержит кавычки (не обязательно начинается с них)
                        if (
                            next_line_raw.startswith(("\t", " "))
                            and '"' in next_line_stripped
                        ):
                            # Нашли значение типа в кавычках
                            clean_type = next_line_stripped.strip('"')
                            type_lines.append(clean_type)

                            # Если строка заканчивается кавычкой, это может быть конец типа
                            # Проверим следующую строку - если она начинается с нового свойства, то это точно конец
                            if (
                                i + 1 < len(lines)
                                and lines[i + 1].startswith(("\t", " "))
                                and ":" in lines[i + 1].strip()
                                and not lines[i + 1].strip().startswith('"')
                            ):
                                break
                        elif (
                            next_line_raw.startswith(("\t", " "))
                            and ":" in next_line_stripped
                            and not next_line_stripped.startswith('"')
                        ):
                            # Если строка имеет отступ и начинается с нового свойства, это конец блока типа
                            break
                        elif not next_line_raw.startswith(("\t", " ")):
                            # Если строка не начинается с отступа, это конец блока типа
                            break

                    # Объединяем все строки типа
                    if type_lines:
                        type_value = " ".join(type_lines).strip()

                        types = cls._split_composite_type(type_value)

                        # Устанавливаем тип для текущего поля
                        cls.set_field_type(
                            objects_structure,
                            current_base_object,
                            current_field_path,
                            types,
                        )

                    current_field_path = None

                # Выходим из блока подсистем, если встречаем строку, не начинающуюся с пробела или таба
                elif (
                    in_subsystem_block
                    and not line.startswith(("\t", " "))
                    and line.startswith("-")
                ):
                    in_subsystem_block = False

        except FileNotFoundError:
            logger.error(f"Файл {file_path} не найден")
            raise FileFormatError(f"Файл {file_path} не найден")
        except Exception as e:
            logger.error(f"Ошибка при чтении файла: {e}")
            raise ConfigParserError(f"Ошибка при чтении файла: {e}")

        return objects_structure


class JSONMetadataParser:
    """
    Парсер JSON структуры в Pydantic модели MetadataObject
    """

    @staticmethod
    def sort_dict_with_synonym_first(d: Any) -> Any:
        """Рекурсивная сортировка, размещая 'Синоним' и 'Тип' первыми в каждом объекте"""
        if not isinstance(d, dict):
            return d

        ordered = OrderedDict()

        # Сначала добавляем 'Синоним', если есть
        if "Синоним" in d:
            ordered["Синоним"] = d["Синоним"]

        # Затем добавляем 'Тип', если есть
        if "Тип" in d:
            ordered["Тип"] = d["Тип"]

        # Добавляем остальные ключи в алфавитном порядке, рекурсивно обрабатывая вложенные словари
        for key in sorted(d.keys()):
            if key not in ("Синоним", "Тип"):
                ordered[key] = JSONMetadataParser.sort_dict_with_synonym_first(d[key])

        return ordered

    @staticmethod
    def translate_keys(obj: Any) -> Any:
        """
        Рекурсивно переводит русские ключи в английские используя JSON_KEY_MAPPING

        Args:
            obj: Объект для перевода (dict, list или примитив)

        Returns:
            Объект с переведенными ключами
        """
        if isinstance(obj, dict):
            result = {}
            for key, value in obj.items():
                # Переводим ключ
                english_key = JSON_KEY_MAPPING.get(key, key)
                # Рекурсивно переводим значение
                result[english_key] = JSONMetadataParser.translate_keys(value)
            return result
        elif isinstance(obj, list):
            return [JSONMetadataParser.translate_keys(item) for item in obj]
        else:
            return obj

    @staticmethod
    def parse_attribute(attr_data: Dict) -> Attribute:
        """Парсит атрибут из JSON структуры"""
        # type_description может быть строкой или списком (как в эталоне extract_objects_with_types_final.py:347)
        return Attribute(
            name=attr_data.get("name", ""),
            synonym=attr_data.get("synonym"),
            type_description=attr_data.get("type_description"),
            comment=attr_data.get("comment"),
            guid=attr_data.get("guid"),
            usage=attr_data.get("usage"),
            indexing=attr_data.get("indexing"),
            full_text_search=attr_data.get("full_text_search"),
            check_filling=attr_data.get("check_filling"),
        )

    @staticmethod
    def parse_tabular_section(ts_data: Dict) -> TabularSection:
        """Парсит табличную часть из JSON структуры"""
        # Парсим атрибуты табличной части
        attributes = {}
        if "attributes" in ts_data and isinstance(ts_data["attributes"], dict):
            for attr_name, attr_data in ts_data["attributes"].items():
                if isinstance(attr_data, dict):
                    # Добавляем имя, если его нет
                    attr_data_copy = attr_data.copy()
                    if "name" not in attr_data_copy:
                        attr_data_copy["name"] = attr_name
                    attributes[attr_name] = JSONMetadataParser.parse_attribute(
                        attr_data_copy
                    )

        return TabularSection(
            name=ts_data.get("name", ""),
            synonym=ts_data.get("synonym"),
            attributes=attributes,
            comment=ts_data.get("comment"),
        )

    @staticmethod
    def parse_http_service_method(method_data: Dict) -> HTTPServiceMethod:
        """Парсит HTTP метод из JSON структуры"""
        return HTTPServiceMethod(
            name=method_data.get("name", ""), synonym=method_data.get("synonym")
        )

    @staticmethod
    def parse_http_service_url_template(template_data: Dict) -> HTTPServiceURLTemplate:
        """Парсит HTTP URL шаблон из JSON структуры"""
        methods = {}
        if "methods" in template_data and isinstance(template_data["methods"], dict):
            for method_name, method_data in template_data["methods"].items():
                if isinstance(method_data, dict):
                    methods[method_name] = JSONMetadataParser.parse_http_service_method(
                        method_data
                    )

        return HTTPServiceURLTemplate(
            name=template_data.get("name", ""),
            synonym=template_data.get("synonym"),
            methods=methods,
        )

    @staticmethod
    def parse_web_service_parameter(param_data: Dict) -> WebServiceParameter:
        """Парсит параметр веб-сервиса из JSON структуры"""
        return WebServiceParameter(
            name=param_data.get("name", ""), synonym=param_data.get("synonym")
        )

    @staticmethod
    def parse_web_service_operation(operation_data: Dict) -> WebServiceOperation:
        """Парсит операцию веб-сервиса из JSON структуры"""
        parameters = {}
        if "parameters" in operation_data and isinstance(
            operation_data["parameters"], dict
        ):
            for param_name, param_data in operation_data["parameters"].items():
                if isinstance(param_data, dict):
                    parameters[
                        param_name
                    ] = JSONMetadataParser.parse_web_service_parameter(param_data)

        return WebServiceOperation(
            name=operation_data.get("name", ""),
            synonym=operation_data.get("synonym"),
            parameters=parameters,
        )

    @staticmethod
    def parse_metadata_object(object_name: str, object_data: Dict) -> MetadataObject:
        """
        Парсит объект метаданных из JSON структуры

        Args:
            object_name: Полное имя объекта (например, "Справочники.Номенклатура")
            object_data: Данные объекта

        Returns:
            MetadataObject
        """
        # Разделяем тип объекта и имя
        parts = object_name.split(".", 1)
        if len(parts) != 2:
            raise ValueError(f"Неверный формат имени объекта: {object_name}")

        object_type, name = parts

        # Базовые поля - исправляем несоответствие между type и object_type
        metadata = {
            "object_type": object_type,  # Правильное имя поля для MetadataObject
            "name": name,
            "full_name": object_name,
            "synonym": object_data.get("synonym"),
            "comment": object_data.get("comment"),
        }

        # Парсим атрибуты (Реквизиты)
        attributes = {}
        if "attributes" in object_data and isinstance(object_data["attributes"], dict):
            for attr_name, attr_data in object_data["attributes"].items():
                if isinstance(attr_data, dict):
                    # Добавляем имя, если его нет
                    attr_data_copy = attr_data.copy()
                    if "name" not in attr_data_copy:
                        attr_data_copy["name"] = attr_name
                    attributes[attr_name] = JSONMetadataParser.parse_attribute(
                        attr_data_copy
                    )

        metadata["attributes"] = attributes

        # Парсим табличные части (ТабличныеЧасти)
        tabular_sections = {}
        if "tabular_sections" in object_data and isinstance(
            object_data["tabular_sections"], dict
        ):
            for ts_name, ts_data in object_data["tabular_sections"].items():
                if isinstance(ts_data, dict):
                    # Добавляем имя, если его нет
                    ts_data_copy = ts_data.copy()
                    if "name" not in ts_data_copy:
                        ts_data_copy["name"] = ts_name
                    tabular_sections[
                        ts_name
                    ] = JSONMetadataParser.parse_tabular_section(ts_data_copy)

        metadata["tabular_sections"] = tabular_sections

        # Парсим ресурсы (для регистров)
        resources = {}
        if "resources" in object_data and isinstance(object_data["resources"], dict):
            for res_name, res_data in object_data["resources"].items():
                if isinstance(res_data, dict):
                    res_data_copy = res_data.copy()
                    if "name" not in res_data_copy:
                        res_data_copy["name"] = res_name

                    resources[res_name] = Resource(
                        name=res_data_copy.get("name", ""),
                        synonym=res_data_copy.get("synonym"),
                        type_description=res_data_copy.get("type_description"),
                        guid=res_data_copy.get("guid"),
                    )

        metadata["resources"] = resources
        if resources or "resources" in object_data:
            logger.info(
                f"   📊 {object_name}: resources_in_data={list(object_data.get('resources', {}).keys())[:5]}, parsed={len(resources)}"
            )

        # Парсим измерения (для регистров)
        dimensions = {}
        if "dimensions" in object_data and isinstance(object_data["dimensions"], dict):
            for dim_name, dim_data in object_data["dimensions"].items():
                if isinstance(dim_data, dict):
                    dim_data_copy = dim_data.copy()
                    if "name" not in dim_data_copy:
                        dim_data_copy["name"] = dim_name

                    dimensions[dim_name] = Dimension(
                        name=dim_data_copy.get("name", ""),
                        synonym=dim_data_copy.get("synonym"),
                        type_description=dim_data_copy.get("type_description"),
                        guid=dim_data_copy.get("guid"),
                    )

        metadata["dimensions"] = dimensions
        if dimensions or "dimensions" in object_data:
            logger.info(
                f"   📊 {object_name}: dimensions_in_data={list(object_data.get('dimensions', {}).keys())[:5]}, parsed={len(dimensions)}"
            )

        # Парсим формы
        forms = {}
        if "forms" in object_data and isinstance(object_data["forms"], dict):
            for form_name, form_data in object_data["forms"].items():
                if isinstance(form_data, dict):
                    forms[form_name] = Form(
                        name=form_name,
                        synonym=form_data.get("synonym"),
                        comment=form_data.get("comment"),
                    )

        metadata["forms"] = forms

        # Парсим команды
        commands = {}
        if "commands" in object_data and isinstance(object_data["commands"], dict):
            for cmd_name, cmd_data in object_data["commands"].items():
                if isinstance(cmd_data, dict):
                    commands[cmd_name] = Command(
                        name=cmd_name,
                        synonym=cmd_data.get("synonym"),
                        comment=cmd_data.get("comment"),
                    )

        metadata["commands"] = commands

        # Парсим макеты
        layouts = {}
        if "layouts" in object_data and isinstance(object_data["layouts"], dict):
            for layout_name, layout_data in object_data["layouts"].items():
                if isinstance(layout_data, dict):
                    layouts[layout_name] = Layout(
                        name=layout_name,
                        synonym=layout_data.get("synonym"),
                        comment=layout_data.get("comment"),
                    )

        metadata["layouts"] = layouts

        # Парсим URL шаблоны (для HTTP сервисов)
        url_templates = {}
        if "url_templates" in object_data and isinstance(
            object_data["url_templates"], dict
        ):
            for template_name, template_data in object_data["url_templates"].items():
                if isinstance(template_data, dict):
                    template_data_copy = template_data.copy()
                    if "name" not in template_data_copy:
                        template_data_copy["name"] = template_name
                    url_templates[
                        template_name
                    ] = JSONMetadataParser.parse_http_service_url_template(
                        template_data_copy
                    )

        metadata["url_templates"] = url_templates

        # Парсим операции (для веб-сервисов)
        operations = {}
        if "operations" in object_data and isinstance(object_data["operations"], dict):
            for op_name, op_data in object_data["operations"].items():
                if isinstance(op_data, dict):
                    op_data_copy = op_data.copy()
                    if "name" not in op_data_copy:
                        op_data_copy["name"] = op_name
                    operations[
                        op_name
                    ] = JSONMetadataParser.parse_web_service_operation(op_data_copy)

        metadata["operations"] = operations

        # Парсим значения перечисления (для перечислений)
        enum_values = {}
        if "enum_values" in object_data and isinstance(
            object_data["enum_values"], dict
        ):
            enum_values = object_data["enum_values"]

        metadata["enum_values"] = enum_values

        # Парсим предопределенные элементы
        predefined_items = {}
        if "predefined_items" in object_data and isinstance(
            object_data["predefined_items"], dict
        ):
            predefined_items = object_data["predefined_items"]

        metadata["predefined_items"] = predefined_items

        # Состав определяемого типа: блок «Тип:» объекта (см. parse_base_object_type_block)
        if object_type == "ОпределяемыеТипы":
            composition = object_data.get("type_description")
            if isinstance(composition, str):
                composition = [composition]
            metadata["type_composition"] = [str(c) for c in composition] if composition else []

        return MetadataObject(**metadata)


class ConfigParser:
    """
    Главный парсер конфигураций 1С.
    Объединяет TextToJSONConverter и JSONMetadataParser.
    """

    def __init__(self):
        self.text_converter = TextToJSONConverter()
        self.json_parser = JSONMetadataParser()
        self.stats = ParseStats(start_time=time.time())

    def parse_file(
        self, file_path: str, encoding: Optional[EncodingType] = None
    ) -> Tuple[
        ConfigurationInfo, List[MetadataObject], List[MetadataRelation], List[Subsystem]
    ]:
        """
        Парсит файл конфигурации 1С

        Args:
            file_path: Путь к файлу конфигурации
            encoding: Кодировка файла (автоопределение если None)

        Returns:
            Кортеж (ConfigurationInfo, metadata_objects, relations, subsystems)
        """
        logger.info(f"Начало парсинга файла: {file_path}")
        self.stats.start_time = time.time()

        try:
            # Шаг 1: Конвертируем текст в JSON структуру
            logger.info("Шаг 1: Конвертация текста в JSON структуру")
            json_structure = self.text_converter.convert_text_to_json(
                file_path, encoding
            )
            self.stats.objects_found = len(json_structure)
            logger.info(f"Найдено объектов: {self.stats.objects_found}")

            # Шаг 2: Переводим русские ключи в английские
            logger.info("Шаг 2: Перевод русских ключей в английские")
            translated_structure = {}
            for object_name, object_data in json_structure.items():
                translated_structure[object_name] = self.json_parser.translate_keys(
                    object_data
                )

            # Шаг 3: Парсим JSON в Pydantic модели
            logger.info("Шаг 3: Парсинг JSON в Pydantic модели")
            metadata_objects: List[MetadataObject] = []

            # Подсчитываем объекты по типам до парсинга
            objects_count_by_type: Dict[str, int] = {}
            for object_name in translated_structure.keys():
                parts = object_name.split(".")
                if len(parts) >= 2:
                    object_type = parts[0]
                    objects_count_by_type[object_type] = (
                        objects_count_by_type.get(object_type, 0) + 1
                    )

            logger.info(
                f"📊 JSON структура: {len(translated_structure)} объектов ({', '.join(f'{t}: {c}' for t, c in sorted(objects_count_by_type.items()))})"
            )

            for object_name, object_data in translated_structure.items():
                try:
                    metadata_obj = self.json_parser.parse_metadata_object(
                        object_name, object_data
                    )
                    metadata_objects.append(metadata_obj)
                except Exception as e:
                    # Определяем тип объекта из имени
                    parts = object_name.split(".")
                    obj_type = parts[0] if len(parts) >= 2 else "Unknown"
                    obj_name = parts[1] if len(parts) >= 2 else object_name

                    logger.error(f"❌ Ошибка парсинга объекта: {obj_type}.{obj_name}")
                    logger.error(f"   Полное имя: {object_name}")
                    logger.error(f"   Ошибка: {e}", exc_info=True)
                    self.stats.errors_count += 1

            # Подсчитываем успешно распарсенные объекты по типам
            parsed_objects_by_type: Dict[str, int] = {}
            for obj in metadata_objects:
                parsed_objects_by_type[obj.object_type] = (
                    parsed_objects_by_type.get(obj.object_type, 0) + 1
                )

            logger.info(
                f"📊 Распарсено: {len(metadata_objects)} объектов ({', '.join(f'{t}: {c}' for t, c in sorted(parsed_objects_by_type.items()))})"
            )

            # Шаг 4: Создаем ConfigurationInfo
            config_info = ConfigurationInfo(
                name="Configuration", synonym="Конфигурация", version="1.0"
            )

            # Шаг 5: Строим граф зависимостей по типам реквизитов
            logger.info("Шаг 5: Построение графа зависимостей")
            relations = RelationBuilder.build_relations(metadata_objects)
            subsystems = []

            self.stats.finish()
            logger.info(f"Парсинг завершен успешно за {self.stats.duration:.2f} секунд")
            logger.info(
                f"Обработано объектов: {len(metadata_objects)}, связей: {len(relations)}, ошибок: {self.stats.errors_count}"
            )

            return config_info, metadata_objects, relations, subsystems

        except Exception as e:
            self.stats.finish()
            logger.error(f"Ошибка при парсинге файла: {e}")
            raise

    def parse_json_file(
        self, json_file_path: str
    ) -> Tuple[
        ConfigurationInfo, List[MetadataObject], List[MetadataRelation], List[Subsystem]
    ]:
        """
        Парсит готовый JSON файл (например, objects_with_types_final.json)

        Args:
            json_file_path: Путь к JSON файлу

        Returns:
            Кортеж (ConfigurationInfo, metadata_objects, relations, subsystems)
        """
        logger.info(f"Начало парсинга JSON файла: {json_file_path}")
        self.stats.start_time = time.time()

        try:
            # Читаем JSON файл
            # Используем errors='replace' для обработки некорректных байтов
            with open(json_file_path, "r", encoding="utf-8", errors='replace') as f:
                json_structure = json.load(f)

            self.stats.objects_found = len(json_structure)
            logger.info(f"Найдено объектов: {self.stats.objects_found}")

            # Переводим русские ключи в английские
            logger.info("Перевод русских ключей в английские")
            translated_structure = {}
            for object_name, object_data in json_structure.items():
                translated_structure[object_name] = self.json_parser.translate_keys(
                    object_data
                )

            # Парсим JSON в Pydantic модели
            logger.info("Парсинг JSON в Pydantic модели")
            metadata_objects = []
            for object_name, object_data in translated_structure.items():
                try:
                    metadata_obj = self.json_parser.parse_metadata_object(
                        object_name, object_data
                    )
                    metadata_objects.append(metadata_obj)
                except Exception as e:
                    logger.error(f"Ошибка при парсинге объекта {object_name}: {e}")
                    self.stats.errors_count += 1

            # Создаем ConfigurationInfo
            config_info = ConfigurationInfo(
                name="Configuration", synonym="Конфигурация", version="1.0"
            )

            relations = []
            subsystems = []

            self.stats.finish()
            logger.info(f"Парсинг завершен успешно за {self.stats.duration:.2f} секунд")
            logger.info(
                f"Обработано объектов: {len(metadata_objects)}, ошибок: {self.stats.errors_count}"
            )

            return config_info, metadata_objects, relations, subsystems

        except Exception as e:
            self.stats.finish()
            logger.error(f"Ошибка при парсинге JSON файла: {e}")
            raise
