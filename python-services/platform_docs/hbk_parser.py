"""Парсер .hbk файлов документации платформы 1С (использует 7z)"""

import logging
import subprocess
import tempfile
import shutil
import re
import time
from pathlib import Path
from typing import List, Optional, Dict, Set, Tuple
from collections import defaultdict
from bs4 import BeautifulSoup

from platform_docs.doc_models import (
    HBKEntry,
    HBKFileInfo,
    ParsedHBK,
    CategoryInfo,
    Documentation
)
from platform_docs.html_parser import HTMLParser

logger = logging.getLogger(__name__)


class ArchiveStructureAnalyzer:
    """
    Анализатор структуры архива документации.

    Выполняет предварительное сканирование для определения:
    - Каталогов, содержащих типы данных (универсальные коллекции)
    - Каталогов перечислений
    - Структуры категорий
    """

    # Ключевые слова для определения типов данных в заголовках каталогов
    DATA_TYPE_CATEGORY_KEYWORDS = [
        'универсальные коллекции',
        'universal collections',
        'коллекции значений',
        'value collections',
        'примитивные типы',
        'primitive types',
    ]

    # Ключевые слова для определения перечислений
    ENUMERATION_CATEGORY_KEYWORDS = [
        'системные перечисления',
        'system enumerations',
        'перечисления',
        'enumerations',
    ]

    # Признаки типа данных в HTML содержимом
    DATA_TYPE_CONTENT_MARKERS = [
        'элементы коллекции',
        'collection elements',
        'для объекта доступен обход коллекции',
        'iteration is available',
        'конструкторы:',
        'constructors:',
    ]

    def __init__(self):
        self.data_type_catalogs: Set[str] = set()
        self.enumeration_catalogs: Set[str] = set()
        self.category_titles: Dict[str, str] = {}  # catalog_id -> title

    def analyze_catalog_file(self, file_path: str, content: bytes) -> None:
        """
        Анализирует файл каталога (например, objects/catalog234.html)
        для определения его типа.
        """
        try:
            html_text = content.decode('utf-8', errors='replace').lower()
            soup = BeautifulSoup(html_text, 'html.parser')

            # Извлекаем заголовок каталога
            title_tag = soup.find('h1', class_='v8sh_pagetitle')
            if not title_tag:
                title_tag = soup.find('h1')

            title = title_tag.get_text(strip=True).lower() if title_tag else ""

            # Извлекаем ID каталога из пути
            # objects/catalog234.html -> catalog234
            path_match = re.search(r'(catalog\d+)\.html$', file_path.lower())
            if not path_match:
                return

            catalog_id = path_match.group(1)

            # Сохраняем заголовок
            if title:
                self.category_titles[catalog_id] = title

            # Проверяем на типы данных
            for keyword in self.DATA_TYPE_CATEGORY_KEYWORDS:
                if keyword in title:
                    self.data_type_catalogs.add(catalog_id)
                    logger.debug(f"Обнаружен каталог типов данных: {catalog_id} ({title})")
                    return

            # Проверяем на перечисления
            for keyword in self.ENUMERATION_CATEGORY_KEYWORDS:
                if keyword in title:
                    self.enumeration_catalogs.add(catalog_id)
                    logger.debug(f"Обнаружен каталог перечислений: {catalog_id} ({title})")
                    return

        except Exception as e:
            logger.debug(f"Ошибка анализа каталога {file_path}: {e}")

    def analyze_object_file(self, file_path: str, content: bytes) -> bool:
        """
        Анализирует файл объекта для определения, является ли он типом данных.

        Возвращает True, если файл содержит признаки типа данных.
        """
        try:
            html_text = content.decode('utf-8', errors='replace').lower()

            # Проверяем маркеры типа данных в содержимом
            for marker in self.DATA_TYPE_CONTENT_MARKERS:
                if marker in html_text:
                    return True

            # Проверяем наличие секции "Методы:" с конструкторами
            if 'конструкторы:' in html_text or 'constructors:' in html_text:
                if 'методы:' in html_text or 'methods:' in html_text:
                    return True

            return False

        except Exception as e:
            logger.debug(f"Ошибка анализа объекта {file_path}: {e}")
            return False

    def is_data_type_catalog(self, catalog_id: str) -> bool:
        """Проверяет, является ли каталог каталогом типов данных"""
        return catalog_id.lower() in self.data_type_catalogs

    def is_enumeration_catalog(self, catalog_id: str) -> bool:
        """Проверяет, является ли каталог каталогом перечислений"""
        return catalog_id.lower() in self.enumeration_catalogs


class HBKParser:
    """Парсер .hbk файлов через 7z с двухпроходным алгоритмом"""

    def __init__(self):
        """Инициализация парсера"""
        self._temp_dir: Optional[Path] = None
        self._7z_command: Optional[str] = self._find_7z_command()
        self._structure_analyzer: Optional[ArchiveStructureAnalyzer] = None

    def _find_7z_command(self) -> Optional[str]:
        """Находит доступную команду 7z"""
        for cmd in ['7z', '7za', '7zz', '7zr']:
            try:
                result = subprocess.run(
                    [cmd],
                    capture_output=True,
                    timeout=2,
                    check=False
                )
                logger.debug(f"Найдена команда 7z: {cmd}")
                return cmd
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue

        logger.error("7z не найден. Установите: brew install p7zip (macOS) или apt-get install p7zip-full (Linux)")
        return None

    def _scan_archive_structure(self, all_files: List[Path]) -> ArchiveStructureAnalyzer:
        """
        Первый проход: сканирование структуры архива.

        Анализирует каталоги для определения их типов (типы данных, перечисления и т.д.)
        """
        logger.info("🔍 Первый проход: анализ структуры архива...")

        analyzer = ArchiveStructureAnalyzer()
        catalog_files = []

        # Находим файлы каталогов (objects/catalog*.html)
        for file_item in all_files:
            rel_path = str(file_item.relative_to(self._temp_dir))

            # Ищем файлы каталогов верхнего уровня
            if re.match(r'^objects/catalog\d+\.html$', rel_path, re.IGNORECASE):
                catalog_files.append(file_item)

        logger.info(f"   Найдено {len(catalog_files)} файлов каталогов для анализа")

        # Анализируем каждый каталог
        for file_item in catalog_files:
            try:
                with open(file_item, 'rb') as f:
                    content = f.read()

                # Проверяем что это HTML
                content_head = content[:1024].lower()
                if b'<html' in content_head or b'<!doctype' in content_head:
                    rel_path = str(file_item.relative_to(self._temp_dir))
                    analyzer.analyze_catalog_file(rel_path, content)

            except Exception as e:
                logger.debug(f"Ошибка чтения каталога {file_item}: {e}")

        logger.info(f"   Обнаружено каталогов типов данных: {len(analyzer.data_type_catalogs)}")
        logger.info(f"   Обнаружено каталогов перечислений: {len(analyzer.enumeration_catalogs)}")

        if analyzer.data_type_catalogs:
            logger.info(f"   Каталоги типов данных: {analyzer.data_type_catalogs}")

        return analyzer

    def parse_hbk_file(self, file_path: Path, version: str = "8.3") -> ParsedHBK:
        """Парсит .hbk файл с двухпроходным алгоритмом"""
        if not file_path.exists():
            raise FileNotFoundError(f"Файл не найден: {file_path}")

        if not self._7z_command:
            raise RuntimeError(
                "7z не найден. Установите: brew install p7zip (macOS)"
            )

        logger.info(f"Начало парсинга {file_path.name}")

        result = ParsedHBK(
            file_info=HBKFileInfo(
                path=str(file_path),
                name=file_path.name,
                size=file_path.stat().st_size,
                entries_count=0
            ),
            stats={
                'total_files': 0,
                'html_files': 0,
                'parsed_docs': 0,
                'errors': 0,
                'data_type_catalogs': 0,
                'unclassified': 0
            }
        )

        try:
            # Создаем временную директорию
            self._temp_dir = Path(tempfile.mkdtemp(prefix="hbk_extract_"))

            # Извлекаем ВСЕ файлы из архива (HTML файлы без расширения!)
            logger.info("Извлечение файлов из архива...")
            extract_result = subprocess.run(
                [self._7z_command, 'x', str(file_path), '-o' + str(self._temp_dir), '-y'],
                capture_output=True,
                timeout=120,
                check=False
            )

            # Проверяем успешность извлечения
            if extract_result.returncode != 0:
                error_msg = f"Ошибка извлечения архива: {extract_result.stderr.decode('utf-8', errors='replace')}"
                logger.error(error_msg)
                result.errors.append(error_msg)
                return result

            # Находим все файлы (HTML без расширения + .html)
            all_files = []
            for file_path_item in self._temp_dir.rglob('*'):
                if file_path_item.is_file():
                    # Пропускаем скрытые файлы и каталоги
                    if file_path_item.name.startswith('.'):
                        continue
                    all_files.append(file_path_item)

            result.stats['total_files'] = len(all_files)
            logger.info(f"Извлечено {len(all_files)} файлов")

            # ПЕРВЫЙ ПРОХОД: анализ структуры
            self._structure_analyzer = self._scan_archive_structure(all_files)
            result.stats['data_type_catalogs'] = len(self._structure_analyzer.data_type_catalogs)

            # Создаем HTML парсер с информацией о структуре
            html_parser = HTMLParser(structure_analyzer=self._structure_analyzer)

            # ВТОРОЙ ПРОХОД: парсинг документов
            logger.info("📄 Второй проход: парсинг документов...")
            html_count = 0
            for i, file_item in enumerate(all_files, 1):
                if i % 500 == 0:
                    logger.info(f"   Обработано {i}/{len(all_files)} файлов")

                try:
                    # Получаем относительный путь
                    rel_path = file_item.relative_to(self._temp_dir)

                    # Читаем содержимое
                    with open(file_item, 'rb') as f:
                        content = f.read()

                    # Проверяем, является ли файл HTML (по первым 1024 байтам)
                    content_head = content[:1024].lower()
                    if not (b'<html' in content_head or
                           b'<!doctype html' in content_head or
                           b'<!doctype' in content_head):
                        continue

                    html_count += 1

                    # Парсим через HTML парсер
                    doc = html_parser.parse_html_content(
                        content=content,
                        file_path=str(rel_path)
                    )

                    if doc:
                        result.documentation.append(doc)
                        result.stats['parsed_docs'] += 1

                        # Считаем неклассифицированные
                        from platform_docs.doc_models import DocumentType
                        if doc.type == DocumentType.UNKNOWN:
                            result.stats['unclassified'] += 1
                    else:
                        result.stats['errors'] += 1

                except Exception as e:
                    logger.debug(f"Ошибка парсинга {file_item.name}: {e}")
                    result.stats['errors'] += 1

            result.stats['html_files'] = html_count

        except subprocess.TimeoutExpired:
            logger.error("Таймаут при извлечении архива")
        except Exception as e:
            logger.error(f"Ошибка парсинга: {e}", exc_info=True)
            result.errors.append(str(e))
        finally:
            self.cleanup()

        logger.info(
            f"Парсинг завершен: {result.stats['parsed_docs']} документов, "
            f"{result.stats['errors']} ошибок, "
            f"{result.stats.get('unclassified', 0)} без классификации"
        )

        return result

    def convert_to_json_format(self, parsed: ParsedHBK, version: str = "8.3") -> Dict:
        """Конвертирует в JSON формат"""
        categories_data = defaultdict(lambda: {
            'title': '',
            'description': '',
            'functions': []
        })

        for doc in parsed.documentation:
            category_name = doc.category or 'other'

            if category_name in parsed.categories:
                cat_info = parsed.categories[category_name]
                categories_data[category_name]['title'] = cat_info.title
                categories_data[category_name]['description'] = cat_info.description

            func_data = {
                'name': doc.name,
                'name_en': doc.name_en,
                'syntax': doc.syntax_ru or doc.syntax_en,
                'description': doc.description,
                'parameters': [
                    {
                        'name': p.name,
                        'type': p.type,
                        'description': p.description,
                        'optional': not p.required
                    }
                    for p in doc.parameters
                ],
                'return_type': doc.return_type,
                'example': '\n'.join(doc.examples) if doc.examples else '',
                'available_since': doc.version_from or version,
                'deprecated': False
            }

            categories_data[category_name]['functions'].append(func_data)

        return {
            'version': version,
            'categories': dict(categories_data)
        }

    def cleanup(self):
        """Очистка временных файлов"""
        if self._temp_dir and self._temp_dir.exists():
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    shutil.rmtree(self._temp_dir)
                    logger.info("Временные файлы удалены")
                    self._temp_dir = None
                    break
                except Exception as e:
                    if attempt < max_retries - 1:
                        logger.warning(f"Попытка {attempt + 1}/{max_retries} очистки не удалась: {e}")
                        time.sleep(0.5)
                    else:
                        logger.warning(f"Не удалось очистить временные файлы после {max_retries} попыток: {e}")

    def __del__(self):
        """Деструктор"""
        self.cleanup()
