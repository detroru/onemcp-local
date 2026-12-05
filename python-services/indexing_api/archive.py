"""Подготовка загруженной выгрузки к парсингу: ZIP с .txt распаковывается в один файл."""

import logging
import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Optional, Tuple

from parsers.config_parser import ConfigParserError

logger = logging.getLogger(__name__)

EXTRACTED_TXT_MAX_BYTES = 500 * 1024 * 1024   # защита от OOM / архив-бомб
ZIP_COPY_CHUNK_BYTES = 1024 * 1024            # порция копирования члена архива


def prepare_source_file(temp_path: str) -> Tuple[str, str]:
    """Для не-ZIP возвращает (temp_path, ""). Для ZIP бинарно склеивает все .txt
    записи (в отсортированном порядке) в один extracted.txt; кодировку определит
    EncodingDetector в парсере. Очистка extract_dir — на вызывающей стороне."""
    if not zipfile.is_zipfile(temp_path):
        return temp_path, ""
    extract_dir = temp_path + "_zip"
    txt_path = os.path.join(extract_dir, "extracted.txt")
    try:
        os.makedirs(extract_dir, exist_ok=True)
        # Итерируемся по ZipInfo — при дубликатах имён open(имя) отдавал бы только последний
        with zipfile.ZipFile(temp_path) as archive:
            infos = sorted(
                (info for info in archive.infolist()
                 if info.filename.lower().endswith(".txt")
                 and not info.filename.startswith("__MACOSX")
                 and not info.filename.endswith("/")),
                key=lambda i: i.filename,
            )
            if not infos:
                raise ConfigParserError("ZIP-архив не содержит .txt файлов с выгрузкой конфигурации")
            total_bytes = 0
            with open(txt_path, "wb") as out:
                for info in infos:
                    with archive.open(info) as src:  # стримим кусками
                        while True:
                            chunk = src.read(ZIP_COPY_CHUNK_BYTES)
                            if not chunk:
                                break
                            total_bytes += len(chunk)
                            if total_bytes > EXTRACTED_TXT_MAX_BYTES:
                                raise ConfigParserError(
                                    "Распакованный текст выгрузки слишком большой "
                                    f"(> {EXTRACTED_TXT_MAX_BYTES // (1024 * 1024)} МБ)")
                            out.write(chunk)
                    out.write(b"\n")
        return txt_path, extract_dir
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise ConfigParserError(f"Некорректный или неподдерживаемый ZIP-архив: {e}") from e
    except Exception:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise


# --- Общие модули БСП из ZIP (справочник БСП, этап 4) ------------------------------------

COMMON_MODULE_NAME_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)       # имя общего модуля: без разделителей пути
COMMON_MODULES_MAX_COUNT = 20_000            # общих модулей в архиве (в БП 3.0 — около 3,7 тыс.)
COMMON_MODULE_MAX_BYTES = 32 * 1024 * 1024   # размер одного Module.bsl (в БП — до 5,5 МБ)
COMMON_MODULES_MAX_TOTAL_BYTES = 1024 * 1024 * 1024  # все модули вместе (в БП — около 300 МБ)
CONFIGURATION_XML_MAX_BYTES = 8 * 1024 * 1024        # читается только для названия и версии


NO_COMMON_MODULES_MESSAGE = (
    "В архиве нет общих модулей (CommonModules/*/Ext/Module.bsl). "
    "Нужна XML-выгрузка конфигурации, а не отчёт по конфигурации")


class NoCommonModules(ConfigParserError):
    """В архиве нет CommonModules/*/Ext/Module.bsl."""


def _zip_member_name(info: zipfile.ZipInfo) -> str:
    """Имя члена архива в юникоде. Без флага UTF-8 (0x800) Python читает имя как cp437; архиваторы
    Windows кладут туда cp866 — тогда имя восстанавливается из cp866."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for encoding in ("utf-8", "cp866"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return name


def _common_module_name(member_name: str) -> Optional[str]:
    """Имя общего модуля, если путь — `[<одна папка>/]CommonModules/<Имя>/Ext/Module.bsl`.

    Допускается одна объемлющая папка (архив самой папки выгрузки). Глубже не ищем: так в выборку
    не попадают модули расширений (`Extensions/<Имя>/CommonModules/...`)."""
    parts = [p for p in member_name.replace("\\", "/").split("/") if p not in ("", ".")]
    if len(parts) not in (4, 5):
        return None
    if len(parts) == 5:
        parts = parts[1:]
    if parts[0] != "CommonModules" or parts[2] != "Ext" or parts[3] != "Module.bsl":
        return None
    name = parts[1]
    if name in (".", "..") or not COMMON_MODULE_NAME_RE.match(name):
        return None
    return name


def count_common_modules(zip_path: str) -> int:
    """Сколько в архиве общих модулей (по списку имён, без распаковки): быстрая проверка при загрузке."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = {_common_module_name(_zip_member_name(i)) for i in archive.infolist() if not i.is_dir()}
    except zipfile.BadZipFile as e:
        raise ConfigParserError(f"Некорректный ZIP-архив: {e}") from e
    names.discard(None)
    return len(names)


def extract_common_modules(zip_path: str, dest_dir: str) -> Tuple[int, Optional[dict]]:
    """Извлекает из ZIP только `CommonModules/<Имя>/Ext/Module.bsl` в `dest_dir/CommonModules/<Имя>/Ext/Module.bsl`.

    Остальное содержимое архива (формы, макеты, объекты метаданных — гигабайты) не читается.
    Защита: путь назначения строится из проверенного имени модуля (разделители и `..` отбрасываются),
    а не из пути в архиве, поэтому zip-slip невозможен; размер ограничен по фактически прочитанным
    байтам (заголовок архива может врать), как и число модулей.

    Возвращает (число модулей, сведения из Configuration.xml или None). Если модулей нет — NoCommonModules.
    """
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as e:
        raise ConfigParserError(f"Некорректный ZIP-архив: {e}") from e
    count = 0
    total = 0
    seen = set()
    configuration = None
    try:
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                member = _zip_member_name(info)
                if configuration is None and member.replace("\\", "/").split("/")[-1] == "Configuration.xml" \
                        and member.count("/") + member.count("\\") <= 1:
                    configuration = _read_configuration_info(archive, info)
                    continue
                name = _common_module_name(member)
                if name is None:
                    continue
                if name in seen:
                    logger.warning("Общий модуль %s встречается в архиве повторно, берётся первый", name)
                    continue
                if info.file_size > COMMON_MODULE_MAX_BYTES:
                    raise ConfigParserError(
                        f"Модуль {name} слишком большой (> {COMMON_MODULE_MAX_BYTES // (1024 * 1024)} МБ): "
                        "архив не похож на выгрузку общих модулей")
                if count >= COMMON_MODULES_MAX_COUNT:
                    raise ConfigParserError(f"В архиве больше {COMMON_MODULES_MAX_COUNT} общих модулей")
                target_dir = Path(dest_dir) / "CommonModules" / name / "Ext"
                target_dir.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info) as src, open(target_dir / "Module.bsl", "wb") as out:
                    while True:
                        chunk = src.read(ZIP_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        total += len(chunk)
                        if written > COMMON_MODULE_MAX_BYTES or total > COMMON_MODULES_MAX_TOTAL_BYTES:
                            raise ConfigParserError(
                                "Распакованные общие модули слишком велики "
                                f"(> {COMMON_MODULES_MAX_TOTAL_BYTES // (1024 * 1024)} МБ): архив отклонён")
                        out.write(chunk)
                seen.add(name)
                count += 1
    except (RuntimeError, NotImplementedError, zipfile.BadZipFile) as e:
        # RuntimeError — архив с паролем, NotImplementedError — неподдерживаемое сжатие
        raise ConfigParserError(f"Некорректный или неподдерживаемый ZIP-архив: {e}") from e
    if count == 0:
        raise NoCommonModules(NO_COMMON_MODULES_MESSAGE)
    return count, configuration


def _read_configuration_info(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Optional[dict]:
    """Имя и версия конфигурации из Configuration.xml (только для информации в статусе справочника)."""
    if info.file_size > CONFIGURATION_XML_MAX_BYTES:
        return None
    try:
        with archive.open(info) as src:
            text = src.read(CONFIGURATION_XML_MAX_BYTES).decode("utf-8-sig", errors="replace")
    except Exception:
        return None
    name = re.search(r"<Name>([^<]+)</Name>", text)
    version = re.search(r"<Version>([^<]+)</Version>", text)
    if not name and not version:
        return None
    return {"name": name.group(1).strip() if name else None, "version": version.group(1).strip() if version else None}
