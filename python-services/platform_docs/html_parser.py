"""HTML парсер для документации платформы 1С"""

import re
import logging
import hashlib
from typing import Optional, List, Tuple, TYPE_CHECKING
from bs4 import BeautifulSoup, Tag

from platform_docs.doc_models import Documentation, Parameter, DocumentType, EnumerationValue

if TYPE_CHECKING:
    from platform_docs.hbk_parser import ArchiveStructureAnalyzer

logger = logging.getLogger(__name__)


class HTMLParser:
    """
    Парсер HTML документации из .hbk файлов.

    Использует информацию из ArchiveStructureAnalyzer (если доступна)
    для более точного определения типов документации.
    """

    # Признаки типа данных в HTML содержимом (используются при анализе контента)
    DATA_TYPE_CONTENT_MARKERS = [
        'элементы коллекции',
        'collection elements',
        'для объекта доступен обход коллекции',
        'iteration is available',
    ]

    def __init__(self, structure_analyzer: Optional['ArchiveStructureAnalyzer'] = None):
        """
        Инициализация парсера.

        Args:
            structure_analyzer: Анализатор структуры архива (опционально).
                               Если передан, используется для точного определения типов.
        """
        self._structure_analyzer = structure_analyzer

    def parse_html_content(
        self,
        content: bytes,
        file_path: str
    ) -> Optional[Documentation]:
        """
        Парсит HTML содержимое и извлекает документацию

        Args:
            content: HTML содержимое в байтах
            file_path: Путь к файлу в архиве

        Returns:
            Объект Documentation или None при ошибке
        """
        try:
            # Декодируем содержимое
            html_text = content.decode('utf-8', errors='replace')
            soup = BeautifulSoup(html_text, 'html.parser')

            # Определяем тип и имя из пути
            doc_type, name = self._extract_type_and_name(file_path, content, soup)

            doc = Documentation(
                id=self._generate_id(name, file_path),
                type=doc_type,
                name=name,
                source_file=file_path
            )

            # Извлекаем различные части документации
            self._extract_title(soup, doc)
            self._extract_syntax(soup, doc)
            self._extract_description(soup, doc)
            self._extract_parameters(soup, doc)
            self._extract_return_type(soup, doc)
            self._extract_examples(soup, doc)
            self._extract_category(soup, doc)

            # Для перечислений извлекаем значения
            if doc.type == DocumentType.ENUMERATION:
                self._extract_enumeration_values(soup, doc)

            # Для типов данных извлекаем свойства и методы
            if doc.type == DocumentType.DATA_TYPE:
                self._extract_type_properties_and_methods(soup, doc)

            return doc

        except Exception as e:
            logger.error(f"Ошибка парсинга {file_path}: {e}")
            return None

    def _extract_catalog_id(self, file_path: str) -> Optional[str]:
        """
        Извлекает ID каталога из пути файла.

        objects/catalog234/Array.html -> catalog234
        objects/catalog234/Array/methods/Add.html -> catalog234
        """
        match = re.search(r'objects/(catalog\d+)', file_path.lower())
        return match.group(1) if match else None

    def _is_root_object_in_catalog(self, file_path: str) -> bool:
        """
        Проверяет, является ли файл корневым объектом каталога (не методом/свойством).

        objects/catalog234/Array.html -> True (корневой объект)
        objects/catalog234/Array/methods/Add.html -> False (метод)
        """
        file_path_lower = file_path.lower()
        return (
            '/methods/' not in file_path_lower and
            '/properties/' not in file_path_lower and
            '/ctors/' not in file_path_lower and
            '/events/' not in file_path_lower
        )

    def _check_content_for_data_type(self, content: bytes) -> bool:
        """
        Проверяет содержимое HTML на признаки типа данных.

        Используется когда анализатор структуры недоступен или
        не обнаружил каталог как каталог типов данных.
        """
        try:
            html_text = content.decode('utf-8', errors='replace').lower()

            for marker in self.DATA_TYPE_CONTENT_MARKERS:
                if marker in html_text:
                    return True

            # Проверяем наличие секции "Конструкторы:" + "Методы:"
            has_constructors = 'конструкторы:' in html_text or 'constructors:' in html_text
            has_methods = 'методы:' in html_text or 'methods:' in html_text

            if has_constructors and has_methods:
                return True

            return False

        except Exception:
            return False

    def _extract_type_and_name(
        self,
        file_path: str,
        content: bytes,
        soup: BeautifulSoup
    ) -> Tuple[DocumentType, str]:
        """
        Определяет тип документации и имя из пути файла.

        Использует трехуровневую стратегию:
        1. Информация из анализатора структуры (если доступен)
        2. Анализ пути файла
        3. Анализ содержимого HTML
        """
        path_parts = file_path.replace('\\', '/').split('/')
        file_path_lower = file_path.lower()

        # Извлекаем имя файла без расширения
        name = path_parts[-1].replace('.html', '') if path_parts else "unknown"

        # Извлекаем ID каталога
        catalog_id = self._extract_catalog_id(file_path)

        # === Уровень 1: Явные признаки в пути ===

        # Перечисления платформы
        if 'enumerations' in file_path_lower or 'перечисления' in file_path_lower:
            return DocumentType.ENUMERATION, name

        # Типы данных по пути
        if 'types' in file_path_lower or 'типы' in file_path_lower or 'data types' in file_path_lower:
            return DocumentType.DATA_TYPE, name

        # Константы глобального контекста
        if 'constants' in file_path_lower or 'константы' in file_path_lower:
            return DocumentType.CONSTANT, name

        # Глобальный контекст
        if 'Global context' in file_path or 'global' in file_path_lower:
            if 'methods' in file_path_lower or 'functions' in file_path_lower:
                return DocumentType.GLOBAL_FUNCTION, name
            elif 'properties' in file_path_lower:
                return DocumentType.GLOBAL_PROPERTY, name
            else:
                return DocumentType.GLOBAL_FUNCTION, name

        # === Уровень 2: Объекты - требуют более детального анализа ===

        if 'objects' in file_path_lower:
            # Методы, свойства, конструкторы, события - всегда определяются по пути
            if 'methods' in file_path_lower:
                return DocumentType.OBJECT_METHOD, name
            if 'properties' in file_path_lower:
                return DocumentType.OBJECT_PROPERTY, name
            if 'ctors' in file_path_lower:
                return DocumentType.OBJECT_CONSTRUCTOR, name
            if 'events' in file_path_lower:
                return DocumentType.OBJECT_METHOD, name  # События как методы

            # Корневой объект в каталоге - проверяем является ли типом данных
            if self._is_root_object_in_catalog(file_path) and catalog_id:

                # Способ 2a: Используем анализатор структуры (приоритет)
                if self._structure_analyzer:
                    if self._structure_analyzer.is_data_type_catalog(catalog_id):
                        return DocumentType.DATA_TYPE, name
                    if self._structure_analyzer.is_enumeration_catalog(catalog_id):
                        return DocumentType.ENUMERATION, name

                # Способ 2b: Анализ содержимого HTML
                if self._check_content_for_data_type(content):
                    return DocumentType.DATA_TYPE, name

            # По умолчанию для objects - OBJECT
            return DocumentType.OBJECT, name

        # === Уровень 3: Не удалось классифицировать ===

        # Пробуем определить по содержимому
        if self._check_content_for_data_type(content):
            return DocumentType.DATA_TYPE, name

        # Возвращаем UNKNOWN - документ будет проиндексирован, но без классификации
        return DocumentType.UNKNOWN, name

    def _generate_id(self, name: str, file_path: str) -> str:
        """Генерирует уникальный ID для документа"""
        clean_name = re.sub(r'[^\w\-]', '_', name)
        # Используем MD5 для детерминированного хеширования
        path_hash = hashlib.md5(file_path.encode('utf-8')).hexdigest()[:6]
        return f"{clean_name}_{path_hash}"

    def _extract_title(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает заголовок страницы"""
        title_tag = soup.find('h1', class_='V8SH_pagetitle')
        if not title_tag:
            title_tag = soup.find('h1')

        if title_tag:
            title_text = title_tag.get_text(strip=True)
            match = re.match(r'^([^\(]+)(?:\(([^\)]+)\))?', title_text)
            if match:
                doc.name = match.group(1).strip()
                if match.group(2):
                    doc.name_en = match.group(2).strip()

    def _extract_syntax(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает синтаксис вызова"""
        syntax_section = self._find_section(soup, ['синтаксис', 'syntax'])
        if syntax_section:
            next_elem = syntax_section.next_sibling

            while next_elem and (not hasattr(next_elem, 'name') or next_elem.name is None):
                if hasattr(next_elem, 'strip') and next_elem.strip():
                    syntax_text = next_elem.strip()
                    syntax_text = re.sub(r'\s+', ' ', syntax_text)
                    doc.syntax_ru = syntax_text
                    return
                next_elem = next_elem.next_sibling

            if next_elem and hasattr(next_elem, 'get_text'):
                syntax_text = next_elem.get_text(strip=True)
                syntax_text = re.sub(r'\s+', ' ', syntax_text)
                doc.syntax_ru = syntax_text

    def _extract_description(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает описание"""
        desc_section = self._find_section(soup, ['описание', 'description'])
        if desc_section:
            description_parts = []
            elem = desc_section.find_next_sibling()

            while elem and not self._is_section_header(elem):
                text = elem.get_text(strip=True)
                if text:
                    description_parts.append(text)
                elem = elem.find_next_sibling()

            doc.description = ' '.join(description_parts)

    def _extract_parameters(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает параметры функции"""
        params_section = self._find_section(soup, ['параметр', 'parameter'])
        if not params_section:
            return

        # Параметры собираются группами: rubric-заголовок параметра + его тело
        # (голые текстовые узлы «Тип: …», ссылки, <br>), идущее соседями
        param_groups: List[list] = []
        current_group = None
        # Обход через next_sibling: тело параметра — голые текстовые узлы
        node = params_section.next_sibling
        while node is not None:
            is_tag = getattr(node, 'name', None) is not None
            if is_tag:
                classes = node.get('class', []) or []
                # Граница секции — заголовок главы; rubric-дивы — маркеры самих
                # параметров (прежний цикл обрывался на первом же)
                if (node.name or '').startswith('h') or 'V8SH_chapter' in classes:
                    break
                if node.name == 'div' and 'V8SH_rubric' in classes:
                    current_group = [node]
                    param_groups.append(current_group)
                    node = node.next_sibling
                    continue
                if node.name == 'ul' and current_group is None:
                    for li in node.find_all('li'):
                        param_groups.append([li])
                    node = node.next_sibling
                    continue
            if current_group is not None:
                current_group.append(node)
            node = node.next_sibling

        for group in param_groups:
            param = self._parse_parameter(group)
            if param:
                doc.parameters.append(param)

    def _parse_parameter(self, elem) -> Optional[Parameter]:
        """Парсит один параметр: элемент либо группу узлов (заголовок + тело)"""
        nodes = elem if isinstance(elem, list) else [elem]
        text = ' '.join(
            node.get_text() if hasattr(node, 'get_text') else str(node)
            for node in nodes
        ).strip()

        pattern = r'[<«]?([^>»\(]+)[>»]?\s*(?:\(([^)]+)\))?\s*[–\-]?\s*(.*)'
        match = re.search(pattern, text, re.DOTALL)

        if not match:
            return None

        name = match.group(1).strip()
        marker = match.group(2).strip() if match.group(2) else ""
        rest = match.group(3).strip() if match.group(3) else ""

        required = 'необязательн' not in marker.lower() and 'optional' not in marker.lower()

        # Тип: ссылка href с def_ в узлах группы, иначе из текста "Тип: X."
        param_type = "Произвольный"
        for node in nodes:
            if getattr(node, 'name', None) is not None:
                type_link = node.find('a', href=re.compile(r'def_'))
                if type_link:
                    param_type = type_link.get_text(strip=True)
                    break
        if param_type == "Произвольный":
            type_match = re.search(r'Тип:\s*([^.]+)', rest)
            if type_match:
                param_type = type_match.group(1).strip()

        description = rest
        type_prefix = re.match(r'^\s*Тип:\s*[^.]*\.\s*', description)
        if type_prefix:
            description = description[type_prefix.end():].strip()

        return Parameter(
            name=name,
            type=param_type,
            description=description,
            required=required
        )

    def _extract_return_type(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает возвращаемое значение"""
        return_section = self._find_section(soup, [
            'возвращаемое значение',
            'return value',
            'возвращает',
            'returns'
        ])

        if return_section:
            text_parts = []
            elem = return_section.find_next_sibling()

            while elem and not self._is_section_header(elem):
                text = elem.get_text(strip=True)
                if text:
                    text_parts.append(text)
                elem = elem.find_next_sibling()

            doc.return_type = ' '.join(text_parts)

    def _extract_examples(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает примеры кода"""
        example_section = self._find_section(soup, ['пример', 'example'])
        if not example_section:
            return

        code_elements = []

        elem = example_section.find_next_sibling()
        while elem and not self._is_section_header(elem):
            if elem.name == 'table':
                if elem.get('bgcolor', '').lower() == '#f7f7f7':
                    code_elements.append(elem)
            elif elem.name in ['pre', 'code']:
                code_elements.append(elem)
            else:
                tables = elem.find_all('table', bgcolor='#f7f7f7')
                code_elements.extend(tables)
                code_blocks = elem.find_all(['pre', 'code'])
                code_elements.extend(code_blocks)

            elem = elem.find_next_sibling()

        for code_elem in code_elements:
            code_text = code_elem.get_text(strip=True)
            if code_text:
                code_text = '\n'.join(line.strip() for line in code_text.split('\n') if line.strip())
                doc.examples.append(code_text)

    def _extract_category(self, soup: BeautifulSoup, doc: Documentation):
        """Извлекает категорию из документа"""
        if doc.source_file:
            path_parts = doc.source_file.replace('\\', '/').split('/')

            if 'Global context' in path_parts or 'global' in doc.source_file.lower():
                doc.category = 'global_functions'
            elif 'objects' in path_parts and len(path_parts) > 2:
                doc.category = path_parts[1].lower().replace(' ', '_')

        if not doc.category:
            breadcrumb = soup.find('div', class_='breadcrumb')
            if breadcrumb:
                links = breadcrumb.find_all('a')
                if links:
                    doc.category = links[-1].get_text(strip=True).lower().replace(' ', '_')

        if not doc.category:
            title = soup.find('p', class_='V8SH_title')
            if title:
                title_text = title.get_text(strip=True)
                doc.category = title_text.lower().replace(' ', '_')

    def _find_section(self, soup: BeautifulSoup, keywords: List[str]) -> Optional[Tag]:
        """Находит секцию по ключевым словам"""
        headers = soup.find_all(['p', 'div', 'h2', 'h3', 'h4', 'h5', 'h6'])

        # Два прохода: сначала точное совпадение заголовка, затем префиксное.
        # Подстрока не годится: «Параметры:» проигрывала главе «Вариант синтаксиса:
        # … с параметрами …» или имени метода (GetParameter)
        for exact in (True, False):
            for header in headers:
                classes = header.get('class', [])
                if not any(cls in ['V8SH_chapter', 'V8SH_rubric'] for cls in classes):
                    if not header.name.startswith('h'):
                        # Обычные p/div (имя метода вида GetParameter) заголовками не являются
                        continue

                header_text = header.get_text(strip=True).lower().rstrip(':').strip()

                for keyword in keywords:
                    keyword = keyword.lower()
                    if (header_text == keyword) if exact else header_text.startswith(keyword):
                        return header

        return None

    def _is_section_header(self, elem) -> bool:
        """Проверяет, является ли элемент заголовком секции"""
        if not elem:
            return False

        classes = elem.get('class', [])
        if any(cls in ['V8SH_chapter', 'V8SH_rubric'] for cls in classes):
            return True

        if elem.name in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
            return True

        return False

    def _extract_enumeration_values(self, soup: BeautifulSoup, doc: Documentation):
        """
        Извлекает значения перечисления из HTML документации.

        Ищет секцию 'Значения' или 'Values' и парсит список значений
        в формате: Имя (Name) - Описание
        """
        values_section = self._find_section(soup, ['значения', 'values', 'элементы', 'elements'])
        if not values_section:
            return

        enum_values = []
        elem = values_section.find_next_sibling()

        while elem and not self._is_section_header(elem):
            # Ищем в таблицах
            if elem.name == 'table':
                rows = elem.find_all('tr')
                for row in rows:
                    cells = row.find_all(['td', 'th'])
                    if len(cells) >= 1:
                        value = self._parse_enumeration_value_from_row(cells)
                        if value:
                            enum_values.append(value)

            # Ищем в списках
            elif elem.name == 'ul':
                for li in elem.find_all('li'):
                    value = self._parse_enumeration_value_from_text(li.get_text())
                    if value:
                        enum_values.append(value)

            # Ищем в div с классами
            elif elem.name == 'div':
                text = elem.get_text(strip=True)
                if text:
                    value = self._parse_enumeration_value_from_text(text)
                    if value:
                        enum_values.append(value)

            # Ищем в параграфах
            elif elem.name == 'p':
                text = elem.get_text(strip=True)
                if text and not text.lower().startswith(('описание', 'description')):
                    value = self._parse_enumeration_value_from_text(text)
                    if value:
                        enum_values.append(value)

            # Голые ссылки — основной формат shcntx: значения идут <a> сразу
            # после заголовка секции, через <br>
            elif elem.name == 'a':
                value = self._parse_enumeration_value_from_text(elem.get_text())
                if value:
                    enum_values.append(value)

            elem = elem.find_next_sibling()

        doc.enum_values = enum_values

    def _parse_enumeration_value_from_row(self, cells: List[Tag]) -> Optional[EnumerationValue]:
        """Парсит значение перечисления из ячеек таблицы"""
        if not cells:
            return None

        # Первая ячейка - имя (может содержать русское и английское)
        name_text = cells[0].get_text(strip=True)
        if not name_text:
            return None

        # Паттерн: Имя (Name) или просто Имя
        match = re.match(r'^([^\(]+)(?:\(([^\)]+)\))?', name_text)
        if not match:
            return None

        name = match.group(1).strip()
        name_en = match.group(2).strip() if match.group(2) else ""

        # Описание во второй ячейке или после дефиса в первой
        description = ""
        if len(cells) > 1:
            description = cells[1].get_text(strip=True)
        else:
            # Попробуем найти описание после дефиса
            parts = name_text.split('–')
            if len(parts) == 1:
                parts = name_text.split('-')
            if len(parts) > 1:
                description = parts[1].strip()

        return EnumerationValue(
            name=name,
            name_en=name_en,
            description=description
        )

    def _parse_enumeration_value_from_text(self, text: str) -> Optional[EnumerationValue]:
        """Парсит значение перечисления из текста"""
        if not text:
            return None

        # Паттерн: Имя (Name) – Описание или Имя – Описание
        pattern = r'^([^\(\–\-]+)(?:\(([^\)]+)\))?\s*[–\-]?\s*(.*)'
        match = re.match(pattern, text, re.DOTALL)

        if not match:
            return None

        name = match.group(1).strip()
        name_en = match.group(2).strip() if match.group(2) else ""
        description = match.group(3).strip() if match.group(3) else ""

        # Пропускаем пустые имена или служебные слова
        if not name or name.lower() in ['значения', 'values', 'элементы', 'elements']:
            return None

        return EnumerationValue(
            name=name,
            name_en=name_en,
            description=description
        )

    def _extract_type_properties_and_methods(self, soup: BeautifulSoup, doc: Documentation):
        """
        Извлекает свойства и методы типа данных из HTML документации.

        Ищет секции 'Свойства'/'Properties' и 'Методы'/'Methods'
        """
        # Извлекаем свойства
        properties_section = self._find_section(soup, ['свойства', 'properties'])
        if properties_section:
            doc.type_properties = self._extract_properties_list(properties_section)

        # Извлекаем методы (только имена)
        methods_section = self._find_section(soup, ['методы', 'methods'])
        if methods_section:
            doc.type_methods = self._extract_methods_list(methods_section)

    def _extract_properties_list(self, section: Tag) -> List[Parameter]:
        """Извлекает список свойств из секции"""
        properties = []
        elem = section.find_next_sibling()

        while elem and not self._is_section_header(elem):
            # Ищем в таблицах
            if elem.name == 'table':
                rows = elem.find_all('tr')
                for row in rows:
                    cells = row.find_all(['td', 'th'])
                    if cells:
                        prop = self._parse_property_from_row(cells)
                        if prop:
                            properties.append(prop)

            # Ищем в списках
            elif elem.name == 'ul':
                for li in elem.find_all('li'):
                    prop = self._parse_property_from_text(li.get_text())
                    if prop:
                        properties.append(prop)

            # Ищем ссылки на свойства
            elif elem.name in ['p', 'div']:
                links = elem.find_all('a')
                for link in links:
                    prop_name = link.get_text(strip=True)
                    if prop_name:
                        properties.append(Parameter(
                            name=prop_name,
                            type="",
                            description="",
                            required=True
                        ))

            elem = elem.find_next_sibling()

        return properties

    def _parse_property_from_row(self, cells: List[Tag]) -> Optional[Parameter]:
        """Парсит свойство из ячеек таблицы"""
        if not cells:
            return None

        name_text = cells[0].get_text(strip=True)
        if not name_text:
            return None

        # Извлекаем имя (может содержать русское и английское)
        match = re.match(r'^([^\(]+)(?:\(([^\)]+)\))?', name_text)
        name = match.group(1).strip() if match else name_text

        # Тип во второй ячейке
        prop_type = cells[1].get_text(strip=True) if len(cells) > 1 else ""

        # Описание в третьей ячейке
        description = cells[2].get_text(strip=True) if len(cells) > 2 else ""

        return Parameter(
            name=name,
            type=prop_type,
            description=description,
            required=True
        )

    def _parse_property_from_text(self, text: str) -> Optional[Parameter]:
        """Парсит свойство из текста"""
        if not text:
            return None

        # Паттерн: Имя (Тип) – Описание
        pattern = r'^([^\(\–\-]+)(?:\(([^\)]+)\))?\s*[–\-]?\s*(.*)'
        match = re.match(pattern, text, re.DOTALL)

        if not match:
            return None

        name = match.group(1).strip()
        prop_type = match.group(2).strip() if match.group(2) else ""
        description = match.group(3).strip() if match.group(3) else ""

        if not name:
            return None

        return Parameter(
            name=name,
            type=prop_type,
            description=description,
            required=True
        )

    def _extract_methods_list(self, section: Tag) -> List[str]:
        """
        Извлекает список имен методов из секции.

        HTML структура может быть:
        1. <p class="V8SH_chapter">Методы:</p>
           <a href="...">Метод1</a><br>
           <a href="...">Метод2</a><br>
           <p class="V8SH_chapter">Следующая секция</p>

        2. <p class="V8SH_chapter">Методы:</p>
           <ul><li><a href="...">Метод1</a></li></ul>
        """
        methods = []

        # Способ 1: Ищем ссылки, которые идут как siblings после секции
        elem = section.find_next_sibling()

        while elem:
            # Проверяем, является ли элемент заголовком следующей секции
            if self._is_section_header(elem):
                break

            # Если это ссылка напрямую
            if elem.name == 'a':
                method_name = elem.get_text(strip=True)
                if method_name:
                    # Извлекаем только имя метода без аргументов, сохраняем русское и английское
                    clean_name = re.sub(r'\(.*\)', '', method_name).strip()
                    if clean_name and clean_name not in methods:
                        methods.append(clean_name)

            # Ищем ссылки внутри элемента
            elif hasattr(elem, 'find_all'):
                links = elem.find_all('a')
                for link in links:
                    method_name = link.get_text(strip=True)
                    if method_name:
                        clean_name = re.sub(r'\(.*\)', '', method_name).strip()
                        if clean_name and clean_name not in methods:
                            methods.append(clean_name)

                # Если нет ссылок, ищем в списках
                if elem.name == 'ul':
                    for li in elem.find_all('li'):
                        method_text = li.get_text(strip=True)
                        if method_text:
                            match = re.match(r'^([^\(\–\-\s]+)', method_text)
                            if match:
                                method_name = match.group(1).strip()
                                if method_name and method_name not in methods:
                                    methods.append(method_name)

            elem = elem.find_next_sibling()

        # Способ 2: Если не нашли методы как siblings, ищем в следующих элементах body
        if not methods:
            # Находим все ссылки после секции до следующего заголовка
            current = section.next_element
            while current:
                if hasattr(current, 'name'):
                    if self._is_section_header(current):
                        break
                    if current.name == 'a':
                        method_name = current.get_text(strip=True)
                        if method_name:
                            clean_name = re.sub(r'\(.*\)', '', method_name).strip()
                            if clean_name and clean_name not in methods:
                                methods.append(clean_name)
                current = current.next_element

        return methods
