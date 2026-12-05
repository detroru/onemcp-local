"""Настройки indexing_api из переменных окружения."""

import os
from pathlib import Path

QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333")
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://embedding_service:8000")
# Модель и размер вектора берутся из GET /health сервиса эмбеддингов (common/embedding.py);
# сколько ждать загрузки модели при старте, секунд
EMBEDDING_STARTUP_TIMEOUT = float(os.getenv("EMBEDDING_STARTUP_TIMEOUT", "300"))
DATABASE_URL = os.getenv("DATABASE_URL")

# Публичное приложение (веб-интерфейс и /api) и внутреннее (только для mcp_server)
PUBLIC_PORT = int(os.getenv("INDEXING_PUBLIC_PORT", "8001"))
INTERNAL_PORT = int(os.getenv("INDEXING_INTERNAL_PORT", "8011"))
# В контейнере слушаем все интерфейсы; наружу порт публикует docker-compose
LISTEN_HOST = os.getenv("INDEXING_LISTEN_HOST", "0.0.0.0")

# Локальное хранилище выгрузок конфигураций (PLAN.md, п. 4.7)
UPLOADS_DIR = Path(os.getenv("UPLOADS_DIR", "/data/uploads"))
KEEP_UPLOADS = os.getenv("KEEP_UPLOADS", "false").strip().lower() in ("1", "true", "yes", "on")

# Лимит размера загружаемого файла, МБ
MAX_UPLOAD_FILE_SIZE = int(os.getenv("MAX_UPLOAD_FILE_SIZE", "200")) * 1024 * 1024

# Лимит загружаемого файла справочника (hbk, ZIP с выгрузкой для БСП), МБ. ZIP с полной XML-выгрузкой
# конфигурации велик (гигабайты), поэтому лимит выше, чем у выгрузки конфигурации; из него читается
# только папка CommonModules (см. archive.extract_common_modules). Паттерны кода — до 10 МБ.
MAX_REFERENCE_UPLOAD_FILE_SIZE = int(os.getenv("MAX_REFERENCE_UPLOAD_MB", "2048")) * 1024 * 1024

# Парсинг выгрузки: верхняя граница времени, секунд
PARSING_TIMEOUT = int(os.getenv("PARSING_TIMEOUT", "300"))

# Каталог SQL-миграций; по умолчанию python-services/migrations
MIGRATIONS_DIR = Path(os.getenv("MIGRATIONS_DIR", str(Path(__file__).resolve().parent.parent / "migrations")))

# Размер батча индексации (объектов метаданных)
INDEX_BATCH_SIZE = 100

# Веб-интерфейс (статические файлы) отдаётся публичным приложением на `/`
WEB_DIR = Path(os.getenv("WEB_DIR", str(Path(__file__).resolve().parent / "web")))

# Публичный адрес MCP-сервера для экрана «Подключение», например http://onemcp.lan:8002 или
# https://onemcp.example.com/mcp. Пусто — интерфейс строит адрес из адреса страницы и MCP_PORT.
PUBLIC_MCP_URL = os.getenv("PUBLIC_MCP_URL", "").strip().rstrip("/")
# Порт, на котором MCP-сервер опубликован на хосте (WEB_PORT/MCP_PORT из compose)
MCP_PORT = int(os.getenv("MCP_PORT", "8002"))

# Сборщик справочника БСП и паттернов (один файл для запуска на машине пользователя); отдаётся
# публичным приложением на GET /collector/onemcp_collect.py
COLLECTOR_SCRIPT = Path(os.getenv("COLLECTOR_SCRIPT", str(Path(__file__).resolve().parent.parent / "collector" / "onemcp_collect.py")))
