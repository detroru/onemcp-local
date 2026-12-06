#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Скрипт для обработки всех BSL модулей и создания JSON описания
с экспортными процедурами и функциями для использования в Qdrant
"""

import argparse
import os
import json
import re
from datetime import date
from pathlib import Path
from typing import List, Dict, Optional, Tuple

class BSLModuleProcessor:
    """Обработчик BSL модулей"""

    # Начало объявления метода; сигнатура может быть перенесена на несколько строк
    decl_pattern = re.compile(r'^\s*(Процедура|Функция)\s+([А-Яа-яA-Za-z0-9_]+)\s*\(', re.IGNORECASE)
    export_tail = re.compile(r'\)\s*Экспорт\s*(//.*)?$', re.IGNORECASE)

    # Первая строка раздела «Возвращаемое значение». После заголовка — «:», «;», « - »
    # или перевод строки; строка типа часто начинается с «- »
    return_line_pattern = re.compile(
        r'Возвращаемое значение'
        r'(?:[ \t]*[:;]\s*|[ \t]+[-–—][ \t]+|[ \t]*\n\s*)'
        r'(?:[-–—][ \t]*)?([^\n]+)')
    # Тире между типом и описанием — с пробелом хотя бы с одной стороны;
    # дефис внутри слова («строка-движение», «РСВ-1») разделителем не считается
    return_separator = re.compile(r'\s*(?:\s[-–—]|[-–—]\s)\s*')
    identifier = re.compile(r'^[^\W\d]\w*(?:\.\w+)*$')
    # Нужны только для записи «Имя - Тип» вместо «Тип - Описание»: правая часть
    # берётся типом, если она похожа на тип, а левая нет. Тип не из списка не
    # теряется — остаётся левая часть, как в стандартной записи
    known_types = frozenset({
        'Структура', 'ФиксированнаяСтруктура', 'Соответствие', 'ФиксированноеСоответствие',
        'Массив', 'ФиксированныйМассив', 'СписокЗначений', 'ТаблицаЗначений', 'ДеревоЗначений',
        'СтрокаТаблицыЗначений', 'СтрокаДереваЗначений', 'Строка', 'Число', 'Дата', 'Булево',
        'Неопределено', 'Произвольный', 'Тип', 'ОписаниеТипов', 'УникальныйИдентификатор',
        'ДвоичныеДанные', 'ХранилищеЗначения', 'ЛюбаяСсылка', 'ФорматированнаяСтрока',
        'ФорматированныйДокумент', 'ТабличныйДокумент', 'Картинка', 'Цвет', 'Запрос',
        'РезультатЗапроса', 'МенеджерВременныхТаблиц', 'ОписаниеОповещения', 'ОбъектXDTO',
        'ФормаКлиентскогоПриложения', 'СхемаКомпоновкиДанных', 'ЧтениеXML', 'ЗаписьXML',
        'HTTPОтвет', 'HTTPСоединение',
    })
    type_reference = re.compile(
        r'^(?:\w+Ссылка|\w+Объект|\w+Менеджер|Справочник|Документ|Перечисление|Перечисления'
        r'|ОпределяемыйТип|ПланВидовХарактеристик|РегистрСведений)\.')

    def __init__(self, base_path: str):
        self.base_path = Path(base_path)
        self.modules_data = []

    @staticmethod
    def _code_view(line: str) -> str:
        """Строка без строковых литералов и комментариев — для разбора структуры."""
        out = []
        i, n = 0, len(line)
        in_str = False
        while i < n:
            c = line[i]
            if in_str:
                if c == '"':
                    if i + 1 < n and line[i + 1] == '"':  # "" внутри строки
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if c == '"':
                in_str = True
                i += 1
                continue
            if c == '/' and i + 1 < n and line[i + 1] == '/':
                break
            out.append(c)
            i += 1
        return ''.join(out)

    @staticmethod
    def _strip_comment(line: str) -> str:
        """Строка без завершающего комментария; строковые литералы сохраняются."""
        in_str = False
        i, n = 0, len(line)
        while i < n:
            c = line[i]
            if c == '"':
                if in_str and i + 1 < n and line[i + 1] == '"':
                    i += 2
                    continue
                in_str = not in_str
            elif c == '/' and not in_str and i + 1 < n and line[i + 1] == '/':
                return line[:i].rstrip()
            i += 1
        return line

    def determine_module_type(self, module_name: str) -> str:
        """Определяет тип модуля по его названию"""
        if 'Клиент' in module_name and 'Сервер' in module_name:
            return 'КлиентСервер'
        elif 'Клиент' in module_name:
            return 'Клиент'
        elif 'Сервер' in module_name:
            return 'Сервер'
        elif 'Переопределяемый' in module_name:
            return 'Переопределяемый'
        elif 'ПовтИсп' in module_name:
            return 'ПовторноеИспользование'
        elif 'Служебный' in module_name:
            return 'Служебный'
        elif 'Глобальный' in module_name:
            return 'Глобальный'
        elif 'ВызовСервера' in module_name:
            return 'ВызовСервера'
        elif 'Локализация' in module_name:
            return 'Локализация'
        elif 'События' in module_name or 'Событие' in module_name:
            return 'ОбработчикСобытий'
        else:
            return 'Общий'

    def determine_subsystem(self, module_name: str) -> str:
        """Определяет подсистему БСП по названию модуля"""
        subsystems_map = {
            'Переводчик': 'Интеграция',
            'Отчет': 'Отчеты',
            'Обработк': 'Обработки',
            'Печат': 'Печать',
            'Файл': 'РаботаСФайлами',
            'Интернет': 'Интеграция',
            'Пользовател': 'Пользователи',
            'Взаимодейств': 'Взаимодействия',
            'Компонент': 'ВнешниеКомпоненты',
            'Версионирование': 'ВерсионированиеОбъектов',
            'Журнал': 'ЖурналРегистрации',
            'Загрузка': 'ОбменДанными',
            'График': 'Календари',
            'Групповое': 'РаботаСДанными',
            'Дат': 'КалендарныеГрафики',
            'Длительн': 'ДлительныеОперации',
            'Защита': 'ЗащитаПерсональныхДанных',
            'Запрет': 'КонтрольДоступа',
            'Интеграция': 'Интеграция',
            'Контроль': 'Контроль',
            'Мультиязычн': 'Мультиязычность',
            'Напоминан': 'Напоминания',
            'Настройк': 'Настройки',
            'Обсужден': 'Обсуждения',
            'Свойств': 'Свойства',
            'Электронн': 'ЭлектроннаяПодпись',
            'Варианты': 'ВариантыОтчетов',
            'Бизнес': 'БизнесПроцессы',
            'Автономн': 'АвтономнаяРабота',
            'Адрес': 'АдресныйКлассификатор',
            'Анкет': 'Анкетирование',
            'Доверенност': 'МашиночитаемыеДоверенности',
            'OData': 'ИнтерфейсOData',
            'Классифик': 'Классификаторы',
            'Заполнение': 'РаботаСДанными',
            'Заметк': 'ПрисоединенныеФайлы',
        }

        for key, subsystem in subsystems_map.items():
            if key in module_name:
                return subsystem

        return 'Общие'

    def generate_tags(self, module_name: str, module_type: str, subsystem: str) -> List[str]:
        """Генерирует теги для модуля"""
        tags = [module_type, subsystem]

        # Добавляем специфичные теги
        if 'Клиент' in module_name:
            tags.append('client')
        if 'Сервер' in module_name:
            tags.append('server')
        if 'Устарел' in module_name or 'Устаревш' in module_name:
            tags.append('deprecated')
        if 'Глобальный' in module_name:
            tags.append('global')
        if 'Служебный' in module_name:
            tags.append('internal')
        if 'Экспорт' in module_name:
            tags.append('export')

        return list(set(tags))

    def extract_comment_block(self, lines: List[str], start_idx: int) -> Tuple[str, List[str]]:
        """Извлекает блок комментариев перед методом"""
        comments = []
        examples = []
        in_example = False

        idx = start_idx - 1
        while idx >= 0:
            line = lines[idx].strip()

            if not line.startswith('//'):
                break

            # Удаляем // в начале
            comment_text = line[2:].strip()

            # Проверяем на примеры
            if 'Пример' in comment_text or 'Example' in comment_text:
                in_example = True
            elif in_example and comment_text:
                examples.append(comment_text)

            comments.insert(0, comment_text)
            idx -= 1

        full_description = '\n'.join(comments)
        return full_description, examples

    def parse_parameters(self, param_section: str) -> List[Dict]:
        """Парсит секцию параметров из текста комментариев.

        Текст приходит уже без «//» (его срезает extract_comment_block).
        Разбираются только строки секции «Параметры:» — до «Возвращаемое значение»
        или «Пример»; строки вложенных полей («* Поле - Тип - ...») и любые
        другие не подходящие под шаблон строки — продолжение описания."""
        parameters = []

        # Строки вида: ИмяПараметра - Тип - описание
        param_pattern = r'^\s*([А-Яа-яA-Za-z0-9_]+)\s*-\s*([^-]+?)(?:\s*-\s*(.+))?$'

        in_section = False
        current_param = None

        for raw in param_section.split('\n'):
            line = raw.strip()

            if 'Параметры:' in line or 'Parameters:' in line:
                in_section = True
                continue
            if not in_section:
                continue
            if line.startswith(('Возвращаемое значение', 'Return value', 'Пример', 'Example')):
                break
            if not line:
                continue

            match = re.match(param_pattern, line)
            if match:
                current_param = {
                    'name': match.group(1).strip(),
                    'type': match.group(2).strip(),
                    'description': match.group(3).strip() if match.group(3) else ''
                }
                parameters.append(current_param)
            elif current_param:
                # Продолжение описания параметра
                current_param['description'] = (current_param['description'] + ' ' + line).strip()

        return parameters

    @classmethod
    def _looks_like_type(cls, word: str) -> bool:
        return word in cls.known_types or bool(cls.type_reference.match(word))

    @classmethod
    def parse_return_type(cls, full_description: str) -> str:
        """Тип из раздела «Возвращаемое значение» текста комментария (без «//»)."""
        match = cls.return_line_pattern.search(full_description)
        if not match:
            return ''
        # «Структура:» перед списком полей, «Строка.» в конце фразы, «<Строка>», маркеры «-» и «*»
        parts = [p.strip(' \t-–—*').rstrip(':.,;').rstrip() for p in cls.return_separator.split(match.group(1))]
        parts = [p[1:-1].strip() if p.startswith('<') and p.endswith('>') else p for p in parts]
        return_type = parts[0]
        # «Имя - Тип» вместо «Тип - Описание»
        if (len(parts) > 1 and cls.identifier.match(return_type) and cls.identifier.match(parts[1])
                and cls._looks_like_type(parts[1]) and not cls._looks_like_type(return_type)):
            return_type = parts[1]
        return return_type

    def extract_methods(self, file_path: Path, module_name: str) -> List[Dict]:
        """Извлекает все экспортные методы из BSL файла"""
        methods = []

        try:
            with open(file_path, 'r', encoding='utf-8-sig') as f:
                content = f.read()
                lines = content.split('\n')
        except Exception as e:
            print(f"Ошибка чтения файла {file_path}: {e}")
            return methods

        code_lines = [self._code_view(line) for line in lines]
        total = len(lines)
        i = 0
        while i < total:
            head = self.decl_pattern.match(code_lines[i])
            if not head:
                i += 1
                continue

            start = i
            # Сигнатура может быть перенесена: копим до баланса скобок
            depth = code_lines[i].count('(') - code_lines[i].count(')')
            j = i
            while depth > 0 and j + 1 < total:
                j += 1
                depth += code_lines[j].count('(') - code_lines[j].count(')')
            signature_code = re.sub(r'\s+', ' ', ' '.join(code_lines[start:j + 1])).strip()
            i = j + 1  # тело метода пропускаем

            # Не экспортный или разъехавшиеся скобки — пропустить
            if depth != 0 or not self.export_tail.search(signature_code):
                continue

            method_type, method_name = head.group(1), head.group(2)

            # Полная сигнатура одной строкой из исходника (со значениями по умолчанию)
            raw_signature = re.sub(
                r'\s+', ' ', ' '.join(self._strip_comment(l) for l in lines[start:j + 1])).strip()
            params_match = re.match(
                r'^(?:Процедура|Функция)\s+[А-Яа-яA-Za-z0-9_]+\s*\((.*)\)\s*Экспорт',
                raw_signature, re.IGNORECASE)
            params_str = params_match.group(1).strip() if params_match else ''

            # Извлекаем комментарии
            full_description, examples = self.extract_comment_block(lines, start)

            # Парсим параметры из комментариев
            parameters = self.parse_parameters(full_description)

            # Если параметры не найдены в комментариях, парсим из сигнатуры
            if not parameters and params_str.strip():
                param_names = [p.strip() for p in params_str.split(',')]
                parameters = [{'name': p, 'type': '', 'description': ''} for p in param_names if p]

            # Определяем тип возвращаемого значения для функций
            return_type = self.parse_return_type(full_description) if method_type == 'Функция' else ''

            # Проверяем на устаревший метод
            is_deprecated = 'Устарел' in full_description or 'Deprecated' in full_description
            deprecation_note = ''
            if is_deprecated:
                deprecation_match = re.search(r'Следует использовать\s+([^\n.]+)', full_description)
                if deprecation_match:
                    deprecation_note = deprecation_match.group(1).strip()

            # Извлекаем краткое описание (первое предложение после комментариев)
            description_match = re.search(r'^([^/\n]+)', full_description.split('Параметры:')[0])
            description = description_match.group(1).strip() if description_match else ''

            # Формируем сигнатуру
            signature = f"{method_type} {method_name}({params_str}) Экспорт"

            # Создаем searchText для embedding
            params_text = ', '.join([p['name'] for p in parameters])
            search_text = f"{method_name} {description} параметры: {params_text}".lower()

            method_data = {
                'methodId': f"{module_name}.{method_name}",
                'name': method_name,
                'type': method_type,
                'signature': signature,
                'parameters': parameters,
                'returnType': return_type if method_type == 'Функция' else None,
                'description': description,
                'fullDescription': full_description,
                'examples': examples if examples else [],
                'isDeprecated': is_deprecated,
                'deprecationNote': deprecation_note,
                'relatedMethods': [],
                'line': start + 1,
                'searchText': search_text
            }

            # Удаляем None значения
            method_data = {k: v for k, v in method_data.items() if v is not None}

            methods.append(method_data)

        return methods

    def process_all_modules(self) -> Dict:
        """Обрабатывает все BSL модули в каталоге"""
        bsl_files = list(self.base_path.rglob('*.bsl'))
        total_files = len(bsl_files)

        print(f"Найдено {total_files} BSL файлов")

        for idx, bsl_file in enumerate(bsl_files, 1):
            module_name = bsl_file.parent.parent.name
            relative_path = bsl_file.relative_to(self.base_path)

            print(f"[{idx}/{total_files}] Обработка: {module_name}")

            methods = self.extract_methods(bsl_file, module_name)

            if methods:  # Только если есть экспортные методы
                module_type = self.determine_module_type(module_name)
                subsystem = self.determine_subsystem(module_name)
                tags = self.generate_tags(module_name, module_type, subsystem)

                module_data = {
                    'moduleName': module_name,
                    'moduleType': module_type,
                    'subsystem': subsystem,
                    'filePath': str(relative_path),
                    'tags': tags,
                    'moduleDescription': f"Модуль {module_name} - {subsystem}",
                    'methods': methods,
                    'methodsCount': len(methods)
                }

                self.modules_data.append(module_data)

        # Формируем итоговый результат
        result = {
            'metadata': {
                'version': '3.1',
                'generatedAt': date.today().isoformat(),
                'license': 'Attribution 4.0 International (CC BY 4.0)',
                'totalModules': len(self.modules_data),
                'totalMethods': sum(m['methodsCount'] for m in self.modules_data)
            },
            'modules': self.modules_data
        }

        return result

    def save_to_json(self, output_file: str):
        """Сохраняет результат в JSON файл"""
        result = self.process_all_modules()

        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

        print(f"\n✓ Обработано модулей: {result['metadata']['totalModules']}")
        print(f"✓ Всего методов: {result['metadata']['totalMethods']}")
        print(f"✓ Результат сохранен в: {output_file}")


def main():
    parser = argparse.ArgumentParser(
        description='Обработка BSL-модулей БСП: JSON с экспортными процедурами и функциями')
    parser.add_argument(
        '--base-path', required=True,
        help='Каталог с модулями БСП (например, .../bsp/CommonModules)')
    parser.add_argument(
        '--output', default=str(Path(__file__).resolve().parent / 'bsp_modules_full.json'),
        help='Куда сохранить JSON (по умолчанию рядом со скриптом)')
    args = parser.parse_args()

    processor = BSLModuleProcessor(args.base_path)
    processor.save_to_json(args.output)


if __name__ == '__main__':
    main()
