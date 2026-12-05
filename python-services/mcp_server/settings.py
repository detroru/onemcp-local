"""
Настройки окружения mcp_server, не относящиеся к общему коду (WORKSPACE_ID — в common/workspace.py).
"""

import os


def get_onec_ai_token() -> str:
    """Токен code.1c.ai для AI-анализа в check_1c_code. Пустая строка — токен не задан."""
    return os.getenv("ONEC_AI_TOKEN", "").strip()


def get_public_web_url() -> str:
    """Адрес веб-интерфейса (PUBLIC_WEB_URL), например http://onemcp.lan:8080: из него строится ссылка
    «Загрузите справочник на странице Справочники» в ответах инструментов. Пустая строка — не задан."""
    return os.getenv("PUBLIC_WEB_URL", "").strip().rstrip("/")
