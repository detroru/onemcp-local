"""Справочники — общие данные для indexing_api и mcp_server (PLAN.md, п. 6).

Справочник — отдельная коллекция Qdrant, одна на всех разработчиков. Идентификатор справочника
совпадает с именем коллекции.
"""

from typing import Dict, Optional

PLATFORM_DOCS = "platform_docs"
BSP_DOCS = "bsp_docs"
V8STD_DOCS = "v8std_docs"
CODE_PATTERNS = "code_patterns"

# Порядок — как показывать в интерфейсе
REFERENCE_TITLES: Dict[str, str] = {
    PLATFORM_DOCS: "Справка платформы",
    BSP_DOCS: "БСП",
    V8STD_DOCS: "Стандарты v8std",
    CODE_PATTERNS: "Паттерны кода",
}

# Страница веб-интерфейса со справочниками (этап 5)
# Веб-интерфейс использует hash-маршруты (indexing_api/web/app.js)
REFERENCES_PAGE_PATH = "/#/references"


def not_loaded_message(kind: str, public_web_url: Optional[str]) -> str:
    """Текст для пользователя инструмента: справочника нет, где его загрузить.

    public_web_url — адрес веб-интерфейса (PUBLIC_WEB_URL). Без него даётся только путь страницы:
    адрес сервера заранее неизвестен, придумывать хост нельзя."""
    title = REFERENCE_TITLES.get(kind, kind)
    base = (public_web_url or "").strip().rstrip("/")
    where = f"{base}{REFERENCES_PAGE_PATH}" if base else f"{REFERENCES_PAGE_PATH} (адрес веб-интерфейса не задан: PUBLIC_WEB_URL)"
    return f"Справочник «{title}» не загружен. Загрузите его на странице Справочники: {where}"


def loading_message(kind: str, percent: int) -> str:
    """Справочник сейчас заменяют: поиск по недостроенной коллекции дал бы неполный ответ."""
    title = REFERENCE_TITLES.get(kind, kind)
    return f"Справочник «{title}» сейчас загружается ({percent} %). Повторите запрос, когда загрузка закончится."
