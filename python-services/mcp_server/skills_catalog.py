"""Каталог навыков (skills) OneMCP: файлы в mcp_server/skills/<имя>/ — единственный источник текста
инструкций, которые сервер отдаёт агентам (инструмент collect_bsp_and_patterns, расширение
io.modelcontextprotocol/skills).

Файлы навыка — шаблоны с явными токенами {{ONEMCP_ADDRESS_BLOCK}}, {{ONEMCP_WEB}} и
{{COLLECTOR_SCRIPT_PATH}}; подстановка — обычный str.replace (не str.format: в тексте есть фигурные
скобки JSON). Модуль не зависит от mcp SDK."""
from pathlib import Path
from typing import Any, Dict, List

import yaml

SKILLS_DIR = Path(__file__).parent / "skills"

SKILL_FILE = "SKILL.md"
COLLECTOR_SCRIPT_PATH = "/collector/onemcp_collect.py"  # путь, по которому indexing_api отдаёт скрипт сборщика

TOKEN_ADDRESS_BLOCK = "{{ONEMCP_ADDRESS_BLOCK}}"
TOKEN_WEB = "{{ONEMCP_WEB}}"
TOKEN_SCRIPT_PATH = "{{COLLECTOR_SCRIPT_PATH}}"


class SkillNotFound(KeyError):
    """Навык или файл навыка не найден (в том числе попытка выйти за каталог навыка)."""


def _is_ignored(name: str) -> bool:
    """Скрытые файлы и каталоги (.DS_Store, .git, ...) и __pycache__ не являются частью навыка."""
    return name.startswith(".") or name == "__pycache__"


def list_skill_names() -> List[str]:
    """Имена навыков: подкаталоги SKILL_DIR, содержащие SKILL.md, по алфавиту."""
    if not SKILLS_DIR.is_dir():
        return []
    return sorted(p.name for p in SKILLS_DIR.iterdir()
                  if not _is_ignored(p.name) and p.is_dir() and (p / SKILL_FILE).is_file())


def _skill_dir(skill_name: str) -> Path:
    if not skill_name or skill_name not in list_skill_names():
        raise SkillNotFound(skill_name)
    return SKILLS_DIR / skill_name


def list_skill_files(skill_name: str) -> List[str]:
    """Относительные POSIX-пути всех обычных файлов навыка по алфавиту, SKILL.md первым."""
    root = _skill_dir(skill_name)
    files = sorted(
        rel.as_posix() for rel in (p.relative_to(root) for p in root.rglob("*") if p.is_file())
        if not any(_is_ignored(part) for part in rel.parts))
    files.sort(key=lambda rel: rel != SKILL_FILE)  # sort стабилен: порядок остальных сохраняется
    return files


def _resolve_file(skill_name: str, rel_path: str) -> Path:
    root = _skill_dir(skill_name).resolve()
    if not rel_path or "\x00" in rel_path:
        raise SkillNotFound(rel_path)
    if any(_is_ignored(part) for part in Path(rel_path).parts):
        raise SkillNotFound(rel_path)
    path = (root / rel_path).resolve()
    if root != path and root not in path.parents:
        raise SkillNotFound(rel_path)
    if not path.is_file():
        raise SkillNotFound(rel_path)
    return path


def _address_block(public_web_url: str):
    """Блок адреса и значение {web}. Если PUBLIC_WEB_URL пуст — адрес неизвестен, придумывать его нельзя."""
    base = (public_web_url or "").strip().rstrip("/")
    if base:
        address = (
            f"Адрес веб-интерфейса OneMCP: {base}\n"
            f"Скрипт: {base}{COLLECTOR_SCRIPT_PATH}")
        return address, base
    address = (
        "Адрес веб-интерфейса OneMCP на сервере не задан (PUBLIC_WEB_URL), поэтому ссылку на скрипт "
        "построить нельзя. СНАЧАЛА спросите у пользователя адрес веб-интерфейса OneMCP (тот, что он "
        f"открывает в браузере, например http://onemcp.lan:8001). Скрипт лежит по адресу <адрес>{COLLECTOR_SCRIPT_PATH}. "
        "Адрес не угадывайте и не подставляйте по умолчанию.")
    return address, "<адрес веб-интерфейса>"


def _render(text: str, public_web_url: str) -> str:
    address, web = _address_block(public_web_url)
    return (text
            .replace(TOKEN_ADDRESS_BLOCK, address)
            .replace(TOKEN_WEB, web)
            .replace(TOKEN_SCRIPT_PATH, COLLECTOR_SCRIPT_PATH))


def render_skill_file(skill_name: str, rel_path: str, public_web_url: str) -> bytes:
    """Читает файл навыка (UTF-8), подставляет токены и возвращает UTF-8 байты.
    SkillNotFound — навыка или файла нет либо rel_path выходит за каталог навыка."""
    path = _resolve_file(skill_name, rel_path)
    return _render(path.read_text(encoding="utf-8"), public_web_url).encode("utf-8")


def parse_frontmatter(skill_md_text: str) -> Dict[str, Any]:
    """Разбирает ведущий YAML-блок `---` ... `---` в SKILL.md через yaml.safe_load: так же, как его
    разберёт клиент, поэтому frontmatter манифеста совпадает с файлом.
    ValueError — блока нет, он не закрыт, YAML некорректен или это не словарь."""
    lines = skill_md_text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("нет frontmatter: файл должен начинаться со строки ---")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            try:
                data = yaml.safe_load("\n".join(lines[1:i]))
            except yaml.YAMLError as exc:
                raise ValueError(f"frontmatter не является корректным YAML: {exc}") from None
            if not isinstance(data, dict):
                raise ValueError("frontmatter должен быть словарём «ключ: значение»")
            return data
    raise ValueError("frontmatter не закрыт строкой ---")


def _strip_frontmatter(text: str) -> str:
    parse_frontmatter(text)  # проверка, что блок есть и закрыт
    lines = text.lstrip("﻿").splitlines(keepends=True)
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[i + 1:])
    raise ValueError("frontmatter не закрыт строкой ---")


def render_instructions_text(skill_name: str, public_web_url: str) -> str:
    """Текст инструкции для инструмента: тело SKILL.md без frontmatter, затем все references/* по
    алфавиту, каждый файл отделён пустой строкой. Токены подставлены."""
    body = _strip_frontmatter(render_skill_file(skill_name, SKILL_FILE, public_web_url).decode("utf-8"))
    parts = [body.strip("\n")]
    for rel in list_skill_files(skill_name):
        if rel.startswith("references/"):
            parts.append(render_skill_file(skill_name, rel, public_web_url).decode("utf-8").strip("\n"))
    return "\n\n".join(parts) + "\n"
