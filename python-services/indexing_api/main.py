"""
OneMCP Indexing API

Один процесс, два HTTP-приложения (PLAN.md, п. 4.2–4.5):
  * публичное (порт 8001) — `GET /health` и `GET /collector/onemcp_collect.py` без токена и `/api/*` под авторизацией
    (AUTH_MODE=none|token, как у mcp_server): конфигурации, задачи индексации, справочники.
    Его публикует docker-compose для веб-интерфейса;
  * внутреннее (порт 8011) — только эндпоинты поиска, которые вызывает mcp_server.
    Без авторизации, наружу не публикуется.

Парсинг и индексация конфигураций выполняются фоновой asyncio-задачей (jobs.py).
Схема БД применяется миграциями при старте (migrations.py).
"""

import os
import sys
import signal
import asyncio
import logging
import contextlib
from pathlib import Path
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
import uvicorn

# Добавляем путь к родительским модулям
sys.path.append(str(Path(__file__).parent.parent))

from common.auth import AccessControlMiddleware, AuthConfig, load_auth_config
from common.embedding import EmbeddingInfo, EmbeddingModelMismatch, fetch_embedding_info
from common.references import BSP_DOCS, CODE_PATTERNS, PLATFORM_DOCS, V8STD_DOCS
from common.workspace import WORKSPACE_ID
from parsers.config_parser import ConfigParser
from indexers.hybrid_indexer import HybridIndexer
from database_client import get_database_client, DatabaseClient
from platform_docs.platform_indexer import PlatformDocumentationIndexer
from bsp_docs.bsp_indexer import BspDocumentationIndexer
from v8std_docs.v8std_indexer import V8StdDocumentationIndexer
from indexing_api import settings
from indexing_api.configurations_api import router as configurations_router
from indexing_api.embedding_api import mismatched_collections, router as embedding_router
from indexing_api.jobs import IndexingService
from indexing_api.references import ReferenceNotLoaded, require_ready
from indexing_api.references_api import router as references_router
from indexing_api.migrations import apply_migrations
from indexing_api.settings import (
    DATABASE_URL,
    EMBEDDING_SERVICE_URL,
    EMBEDDING_STARTUP_TIMEOUT,
    QDRANT_URL,
)
from indexing_api.state import state

def _log_level() -> str:
    """Уровень логов из LOG_LEVEL (по умолчанию INFO); неверное значение — отказ старта."""
    value = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if value not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise SystemExit(f"LOG_LEVEL={value}: допустимо DEBUG, INFO, WARNING, ERROR, CRITICAL")
    return value


LOG_LEVEL = _log_level()

# Настройка логирования
logging.basicConfig(
    level=LOG_LEVEL, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Компоненты, создаются в startup()
hybrid_indexer: HybridIndexer = None
platform_indexer: PlatformDocumentationIndexer = None
bsp_indexer: BspDocumentationIndexer = None
v8std_indexer: V8StdDocumentationIndexer = None
db_client: DatabaseClient = None

# Поиск по справочникам — внутренний маршрутизатор (его вызывает mcp_server); загрузка, удаление и
# состояние справочников — публичные (references_api.py, под авторизацией)
internal_router = APIRouter()


# ============================================================================
# Запуск и остановка (общие для обоих приложений)
# ============================================================================

async def startup() -> None:
    """Миграции БД, инициализация индексаторов, перевод зависших задач в failed."""
    global hybrid_indexer, platform_indexer, bsp_indexer, v8std_indexer, db_client

    logger.info("🚀 Инициализация Indexing API")

    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is required")

    # Схема принадлежит indexing_api: применяем миграции до всего остального
    await apply_migrations(DATABASE_URL, settings.MIGRATIONS_DIR)

    # Модель, размер вектора и лимит текста — из embedding_service, а не из констант
    embedding_info = await fetch_embedding_info(EMBEDDING_SERVICE_URL, timeout=EMBEDDING_STARTUP_TIMEOUT)
    logger.info(
        "🧠 Модель эмбеддингов: %s, вектор %d, контекст %d токенов, профиль префиксов %s",
        embedding_info.model, embedding_info.dimension, embedding_info.max_seq_length, embedding_info.prefix_profile,
    )

    config_parser = ConfigParser()
    hybrid_indexer = HybridIndexer(
        qdrant_url=QDRANT_URL,
        embedding_service_url=EMBEDDING_SERVICE_URL,
        embedding_info=embedding_info,
    )
    platform_indexer = PlatformDocumentationIndexer(
        qdrant_url=QDRANT_URL,
        embedding_service_url=EMBEDDING_SERVICE_URL,
        embedding_info=embedding_info,
        database_url=DATABASE_URL,
    )
    bsp_indexer = BspDocumentationIndexer(
        qdrant_url=QDRANT_URL,
        embedding_service_url=EMBEDDING_SERVICE_URL,
        embedding_info=embedding_info,
        database_url=DATABASE_URL,
    )
    v8std_indexer = V8StdDocumentationIndexer(
        qdrant_url=QDRANT_URL,
        embedding_service_url=EMBEDDING_SERVICE_URL,
        embedding_info=embedding_info,
    )
    db_client = await get_database_client(DATABASE_URL)

    service = IndexingService(
        db=db_client,
        indexer=hybrid_indexer,
        parser=config_parser,
        workspace_id=WORKSPACE_ID,
        uploads_dir=settings.UPLOADS_DIR,
        keep_uploads=settings.KEEP_UPLOADS,
        parsing_timeout=settings.PARSING_TIMEOUT,
        batch_size=settings.INDEX_BATCH_SIZE,
    )
    settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    await service.recover_after_restart()

    state.db = db_client
    state.service = service
    state.hybrid_indexer = hybrid_indexer
    state.platform_indexer = platform_indexer
    state.bsp_indexer = bsp_indexer
    state.v8std_indexer = v8std_indexer
    state.config_parser = config_parser
    state.workspace_id = WORKSPACE_ID
    state.ready = True

    # Коллекции, проиндексированные другой моделью: предупреждение здесь, флаг reindex_required — в GET /api/status
    try:
        stale = await mismatched_collections()
    except Exception as e:
        logger.warning("Не удалось проверить модель эмбеддингов в коллекциях Qdrant: %s", e)
        stale = []
    for item in stale:
        logger.warning(
            "⚠️  Нужна переиндексация: коллекция %s (%s) %s", item["collection"], item["kind"], item["reason"]
        )

    logger.info("✅ Indexing API готов (Qdrant: %s, workspace: %s)", QDRANT_URL, WORKSPACE_ID)
    logger.info("⚙️  Выгрузки: %s, KEEP_UPLOADS=%s", settings.UPLOADS_DIR, settings.KEEP_UPLOADS)


async def shutdown() -> None:
    state.ready = False
    if state.service:
        await state.service.shutdown()
    for component in (hybrid_indexer, platform_indexer, bsp_indexer, v8std_indexer):
        if component:
            await component.close()
    if db_client:
        await db_client.close()
    logger.info("👋 Indexing API остановлен")


async def _health_payload() -> Dict[str, Any]:
    service = state.service
    return {
        "status": "healthy" if state.ready else "starting",
        "indexer": "ready" if state.ready else "not initialized",
        "indexing_active": bool(service and service.active),
    }


# ============================================================================
# Приложения
# ============================================================================

# Без внешних ресурсов: интерфейс работает в закрытой сети. Инлайн-скриптов и инлайн-стилей нет.
WEB_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


class WebStaticFiles(StaticFiles):
    """Статика интерфейса с заголовками безопасности."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        for name, value in WEB_SECURITY_HEADERS.items():
            response.headers[name] = value
        return response


def build_public_app(auth_config: AuthConfig) -> FastAPI:
    """Публичное приложение: /health без токена, /api/* под авторизацией."""
    app = FastAPI(
        title="OneMCP Indexing API",
        description="API веб-интерфейса: конфигурации, индексация, справочники",
        version="2.0.0",
    )
    app.add_middleware(
        AccessControlMiddleware,
        auth_config=auth_config,
        protected_prefixes=("/api/",),
        label="API",
        log=logger,
    )

    @app.get("/health")
    async def health():
        return await _health_payload()

    @app.get("/web-config")
    async def web_config():
        """Настройки для веб-интерфейса без токена и без секретов: режим авторизации и адрес MCP.

        Интерфейс загружается до входа и по этому ответу решает, спрашивать ли токен.
        """
        mcp_url = settings.PUBLIC_MCP_URL
        if mcp_url and not mcp_url.endswith("/mcp"):
            mcp_url += "/mcp"
        return JSONResponse(
            {"auth_mode": auth_config.mode, "mcp_url": mcp_url or None, "mcp_port": settings.MCP_PORT},
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/collector/onemcp_collect.py")
    async def collector_script():
        """Скрипт-сборщик справочника БСП и паттернов. Без токена: это не секрет, а код без данных;
        его скачивает агент пользователя (инструмент collect_bsp_and_patterns). /api/* остаётся под токеном."""
        try:
            content = await asyncio.to_thread(settings.COLLECTOR_SCRIPT.read_bytes)
        except OSError:
            logger.error("Скрипт сборщика не найден: %s", settings.COLLECTOR_SCRIPT)
            raise HTTPException(status_code=404, detail="Скрипт сборщика не найден на сервере")
        return Response(content, media_type="text/x-python; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    app.include_router(configurations_router)
    app.include_router(embedding_router)
    app.include_router(references_router)
    # Последним: маршруты выше совпадают раньше, остальное — файлы интерфейса
    if settings.WEB_DIR.is_dir():
        app.mount("/", WebStaticFiles(directory=settings.WEB_DIR, html=True), name="web")
    else:
        logger.warning("Каталог веб-интерфейса %s не найден: интерфейс не отдаётся", settings.WEB_DIR)
    return app


def build_internal_app() -> FastAPI:
    """Внутреннее приложение для mcp_server: только поиск. Без авторизации, порт не публикуется."""
    app = FastAPI(title="OneMCP Indexing API (internal)", version="2.0.0")

    @app.get("/health")
    async def health():
        return await _health_payload()

    @app.exception_handler(EmbeddingModelMismatch)
    async def embedding_mismatch_handler(_request: Request, exc: EmbeddingModelMismatch):
        # 409 с готовым текстом: mcp_server показывает его пользователю инструмента как есть
        logger.warning("Поиск отклонён: %s", exc.message)
        return JSONResponse(status_code=409, content={"detail": exc.message, "error": "embedding_model_mismatch"})

    @app.exception_handler(ReferenceNotLoaded)
    async def reference_not_loaded_handler(_request: Request, exc: ReferenceNotLoaded):
        # 404 с кодом справочника: mcp_server добавляет к тексту адрес страницы «Справочники»
        return JSONResponse(
            status_code=404,
            content={"detail": exc.message, "error": "reference_not_loaded", "reference": exc.kind,
                     "loading_percent": exc.loading_percent},
        )

    app.include_router(internal_router)
    return app


class _Server(uvicorn.Server):
    """Сигналы обрабатывает main(): два сервера в одном процессе не должны перехватывать их по-своему."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def serve(public_app: FastAPI, internal_app: FastAPI) -> None:
    """Два uvicorn-сервера в одном процессе; SIGINT/SIGTERM останавливают оба."""
    servers = [
        _Server(uvicorn.Config(public_app, host=settings.LISTEN_HOST, port=settings.PUBLIC_PORT,
                               log_level=LOG_LEVEL.lower(), lifespan="off")),
        _Server(uvicorn.Config(internal_app, host=settings.LISTEN_HOST, port=settings.INTERNAL_PORT,
                               log_level=LOG_LEVEL.lower(), lifespan="off")),
    ]

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    await asyncio.gather(*(server.serve() for server in servers))


async def main() -> None:
    # Несогласованная конфигурация авторизации (BIND_ADDRESS=0.0.0.0 при AUTH_MODE=none)
    # останавливает запуск до открытия портов
    auth_config = load_auth_config()
    await startup()
    try:
        await serve(build_public_app(auth_config), build_internal_app())
    finally:
        await shutdown()


# ============================================================================
# Поиск и справочники
# ============================================================================


class SearchRequest(BaseModel):
    """Запрос поиска"""

    team_id: str = Field(..., description="UUID команды")
    query: str = Field(..., description="Поисковый запрос")
    config_name: Optional[str] = Field(None, description="Фильтр по конфигурации")
    top_k: int = Field(default=5, ge=1, le=50, description="Количество результатов")
    filters: Dict[str, Any] = Field(
        default_factory=dict, description="Дополнительные фильтры"
    )



@internal_router.post("/search")
async def search_configurations(request: SearchRequest):
    """
    Поиск по конфигурациям команды

    Выполняет семантический поиск в Qdrant с фильтрацией по команде
    """
    if not hybrid_indexer:
        raise HTTPException(status_code=503, detail="Indexer not initialized")

    try:
        logger.info(f"🔍 Поиск для команды {request.team_id}: {request.query}")

        results = await hybrid_indexer.search(
            team_id=request.team_id,
            query=request.query,
            config_name=request.config_name,
            top_k=request.top_k,
            filters=request.filters,
        )

        logger.info(f"✅ Найдено {len(results)} результатов")

        return {
            "success": True,
            "query": request.query,
            "results_count": len(results),
            "results": results,
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка поиска: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search error: {str(e)}")


# ============================================================================
# Async Parsing Endpoints (Этап 1 - решение проблемы с блокировкой)
# ============================================================================


# Platform Documentation Endpoints
# ============================================================================


class PlatformDocsSearchRequest(BaseModel):
    """Запрос поиска по документации платформы"""

    query: str = Field(..., description="Поисковый запрос")
    platform_version: Optional[str] = Field(None, description="Фильтр по версии платформы")
    category: Optional[str] = Field(None, description="Фильтр по категории")
    limit: int = Field(default=10, ge=1, le=50, description="Количество результатов")


class PlatformDocsFindRequest(BaseModel):
    """Запрос на точный поиск метода платформы по имени"""

    name: str = Field(..., description="Имя метода, например 'Сообщить' или 'Глобальный контекст.Сообщить'")
    platform_version: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=50)


class PlatformObjectMethodsRequest(BaseModel):
    """Запрос на получение всех методов объекта платформы"""

    object_name: str = Field(..., description="Имя объекта (например, ДокументОбъект)")
    element_type: Optional[str] = Field(
        default="all",
        description="Тип элемента: 'method', 'property' или 'all'"
    )
    limit: int = Field(default=100, ge=1, le=1000, description="Максимальное количество результатов")

    @field_validator('element_type')
    @classmethod
    def validate_element_type(cls, v: Optional[str]) -> str:
        """Валидация типа элемента"""
        if v is None:
            return "all"
        if v not in ["method", "property", "all"]:
            raise ValueError("element_type должен быть 'method', 'property' или 'all'")
        return v


@internal_router.post("/platform-docs/search")
async def search_platform_documentation(request: PlatformDocsSearchRequest):
    """
    Поиск по документации платформы 1С

    Выполняет семантический поиск по документации платформы
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(f"🔍 Поиск по документации платформы: {request.query}")

        results = await platform_indexer.search_documentation(
            query=request.query,
            platform_version=request.platform_version,
            category=request.category,
            limit=request.limit,
        )

        logger.info(f"✅ Найдено {len(results)} результатов")

        return {
            "success": True,
            "query": request.query,
            "results_count": len(results),
            "results": results,
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка поиска по документации: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search error: {str(e)}")


@internal_router.post("/platform-docs/find")
async def find_platform_documentation(request: PlatformDocsFindRequest):
    """
    Точный поиск метода платформы по имени (без эмбеддингов)

    Семантический поиск с порогом релевантности может не вернуть метод,
    которого агент зовет голым именем («Сообщить»).
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        results = await platform_indexer.find_method_by_name(
            name=request.name,
            platform_version=request.platform_version,
            limit=request.limit,
        )
        return {
            "success": True,
            "name": request.name,
            "results_count": len(results),
            "results": results,
        }
    except Exception as e:
        logger.error(f"❌ Ошибка поиска метода по имени: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Find error: {str(e)}")


@internal_router.post("/platform-docs/object-methods")
async def get_platform_object_methods(request: PlatformObjectMethodsRequest):
    """
    Получение всех методов и свойств объекта платформы 1С

    Использует точный фильтр по имени объекта (не векторный поиск).
    Возвращает полный список методов и свойств для указанного объекта.
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(
            f"🔍 Запрос методов объекта: {request.object_name}, "
            f"тип: {request.element_type}, лимит: {request.limit}"
        )

        result = await platform_indexer.get_object_methods(
            object_name=request.object_name,
            element_type=request.element_type,
            limit=request.limit
        )

        logger.info(
            f"✅ Найдено методов: {len(result.get('methods', []))}, "
            f"свойств: {len(result.get('properties', []))}"
        )

        return {
            "success": True,
            "object_name": result["object_name"],
            "total_count": result["total_count"],
            "methods": result["methods"],
            "properties": result["properties"],
            "platform_version": result.get("platform_version"),
        }

    except Exception as e:
        logger.error(f"❌ Ошибка получения методов объекта: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error: {str(e)}")


# ============================================================================
# NEW: Platform Type Methods, Enumerations, Constants Endpoints
# ============================================================================


class PlatformTypeMethodsRequest(BaseModel):
    """Запрос на получение методов типа данных"""

    type_name: str = Field(..., description="Имя типа данных (например, ТаблицаЗначений, Строка, Массив)", min_length=1)
    platform_version: Optional[str] = Field(None, description="Фильтр по версии платформы")
    limit: int = Field(default=50, ge=1, le=500, description="Максимальное количество результатов")


class PlatformEnumerationRequest(BaseModel):
    """Запрос на получение значений перечисления"""

    enum_name: str = Field(..., description="Имя перечисления (например, РежимЗаписиДокумента, ВидСравнения)", min_length=1)
    platform_version: Optional[str] = Field(None, description="Фильтр по версии платформы")


class PlatformConstantRequest(BaseModel):
    """Запрос на получение информации о константе"""

    constant_name: str = Field(..., description="Имя константы (например, Символы.ПС, КодВозвратаДиалога.Да)", min_length=1)
    platform_version: Optional[str] = Field(None, description="Фильтр по версии платформы")


@internal_router.post("/platform-docs/type-methods")
async def get_platform_type_methods(request: PlatformTypeMethodsRequest):
    """
    Получение методов типа данных платформы 1С

    Возвращает список методов и свойств для указанного типа данных
    (например, ТаблицаЗначений, Строка, Массив, Дата).
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(
            f"🔍 Запрос методов типа: {request.type_name}, "
            f"версия: {request.platform_version}, лимит: {request.limit}"
        )

        result = await platform_indexer.get_type_methods(
            type_name=request.type_name,
            platform_version=request.platform_version,
            limit=request.limit
        )

        logger.info(
            f"✅ Тип '{request.type_name}': найдено={result.get('found', False)}, "
            f"методов={len(result.get('methods', []))}"
        )

        return {
            "success": True,
            "result": result
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка получения методов типа: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error: {str(e)}")


@internal_router.post("/platform-docs/enumeration")
async def get_platform_enumeration(request: PlatformEnumerationRequest):
    """
    Получение значений перечисления платформы 1С

    Возвращает все возможные значения для указанного перечисления
    (например, РежимЗаписиДокумента, ВидСравнения, ТипДанныхXML).
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(
            f"🔍 Запрос перечисления: {request.enum_name}, "
            f"версия: {request.platform_version}"
        )

        result = await platform_indexer.get_enumeration(
            enum_name=request.enum_name,
            platform_version=request.platform_version
        )

        logger.info(
            f"✅ Перечисление '{request.enum_name}': найдено={result.get('found', False)}, "
            f"значений={len(result.get('values', []))}"
        )

        return {
            "success": True,
            "result": result
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка получения перечисления: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error: {str(e)}")


@internal_router.post("/platform-docs/constant")
async def get_platform_constant(request: PlatformConstantRequest):
    """
    Получение информации о константе глобального контекста платформы 1С

    Возвращает тип, описание и примеры использования константы
    (например, Символы.ПС, КодВозвратаДиалога.Да, Неопределено).
    """
    if not platform_indexer:
        raise HTTPException(status_code=503, detail="Platform indexer not initialized")

    await require_ready(PLATFORM_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(
            f"🔍 Запрос константы: {request.constant_name}, "
            f"версия: {request.platform_version}"
        )

        result = await platform_indexer.get_constant(
            constant_name=request.constant_name,
            platform_version=request.platform_version
        )

        logger.info(
            f"✅ Константа '{request.constant_name}': найдено={result.get('found', False)}"
        )

        return {
            "success": True,
            "result": result
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка получения константы: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error: {str(e)}")


# ============================================================================
# BSP Documentation Endpoints
# ============================================================================


class BspDocsSearchRequest(BaseModel):
    """Запрос поиска по документации БСП"""

    query: str = Field(..., description="Поисковый запрос")
    bsp_version: Optional[str] = Field(None, description="Фильтр по версии БСП")
    module_type: Optional[str] = Field(None, description="Фильтр по типу модуля")
    subsystem: Optional[str] = Field(None, description="Фильтр по подсистеме")
    exclude_deprecated: bool = Field(True, description="Исключить устаревшие методы")
    limit: int = Field(default=10, ge=1, le=50, description="Количество результатов")


class CodePatternsSearchRequest(BaseModel):
    """Запрос поиска паттернов кода 1С"""

    query: str = Field(..., description="Описание задачи на русском языке")
    module_type: Optional[str] = Field(None, description="Фильтр по типу модуля (ObjectModule, FormModule, etc.)")
    top_k: int = Field(default=3, ge=1, le=10, description="Количество результатов")


class V8StdSearchRequest(BaseModel):
    """Запрос семантического поиска по стандартам v8std.ru"""

    query: str = Field(..., description="Поисковый запрос (фрагмент кода или текст)")
    top_k: int = Field(default=8, ge=1, le=30, description="Количество результатов")
    page_types: Optional[List[str]] = Field(
        None,
        description="Фильтр по типу страницы (standard, diagnostic, pattern, service)",
    )


class V8StdDiagnosticsRequest(BaseModel):
    """Запрос поиска стандартов по кодам диагностик линтера"""

    codes: List[str] = Field(..., description="Список кодов: bslls:*, acc:*, v8cs:*")
    limit_per_code: int = Field(default=3, ge=1, le=10)


@internal_router.post("/bsp-docs/search")
async def search_bsp_documentation(request: BspDocsSearchRequest):
    """
    Поиск по документации БСП

    Точное имя метода (без учёта регистра, «Модуль.Метод») + семантический поиск по документации БСП
    """
    if not bsp_indexer:
        raise HTTPException(status_code=503, detail="BSP indexer not initialized")

    await require_ready(BSP_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(f"🔍 Поиск по документации БСП: {request.query}")

        results = await bsp_indexer.search_bsp_methods(
            query=request.query,
            bsp_version=request.bsp_version,
            module_type=request.module_type,
            subsystem=request.subsystem,
            exclude_deprecated=request.exclude_deprecated,
            limit=request.limit,
        )

        logger.info(f"✅ Найдено {len(results)} результатов")

        return {
            "success": True,
            "query": request.query,
            "results_count": len(results),
            "results": results,
        }

    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка поиска по документации БСП: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search error: {str(e)}")


@internal_router.post("/v8std/search")
async def search_v8std(request: V8StdSearchRequest):
    """Семантический поиск по стандартам разработки v8std.ru.

    Возвращает релевантные страницы (стандарт/диагностика/паттерн) по запросу.
    """
    if not v8std_indexer:
        raise HTTPException(status_code=503, detail="v8std indexer not initialized")

    await require_ready(V8STD_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        results = await v8std_indexer.search(
            query=request.query,
            top_k=request.top_k,
            page_types=request.page_types,
        )
        return {
            "success": True,
            "query": request.query,
            "results_count": len(results),
            "results": results,
        }
    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ v8std search error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"v8std search error: {str(e)}")


@internal_router.post("/v8std/diagnostics")
async def lookup_v8std_diagnostics(request: V8StdDiagnosticsRequest):
    """Поиск страниц v8std, связанных с переданными кодами диагностик."""
    if not v8std_indexer:
        raise HTTPException(status_code=503, detail="v8std indexer not initialized")

    await require_ready(V8STD_DOCS)   # нет справочника — 404, собран другой моделью — 409

    try:
        results = await v8std_indexer.lookup_by_diagnostic_codes(
            codes=request.codes,
            limit_per_code=request.limit_per_code,
        )
        return {
            "success": True,
            "codes": request.codes,
            "results_count": len(results),
            "results": results,
        }
    except Exception as e:
        logger.error(f"❌ v8std diagnostics lookup error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"v8std diagnostics error: {str(e)}")


@internal_router.post("/code-patterns/search")
async def search_code_patterns(request: CodePatternsSearchRequest):
    """
    Семантический поиск паттернов кода 1С через Qdrant

    Выполняет векторный поиск по проиндексированным паттернам
    на основе описания задачи пользователя.
    """
    if not hybrid_indexer:
        raise HTTPException(status_code=503, detail="Hybrid indexer not initialized")

    await require_ready(CODE_PATTERNS)   # нет справочника — 404, собран другой моделью — 409

    try:
        logger.info(f"🔍 Поиск паттернов кода: query='{request.query}', module_type={request.module_type}, top_k={request.top_k}")

        collection_name = CODE_PATTERNS

        # Создать embedding для запроса
        query_embeddings = await hybrid_indexer.generate_embeddings([request.query], input_type="query")
        query_embedding = query_embeddings[0]

        # Подготовить фильтр
        from qdrant_client.models import Filter, FieldCondition, MatchValue

        search_filter = None
        if request.module_type:
            search_filter = Filter(
                must=[
                    FieldCondition(
                        key="module_type",
                        match=MatchValue(value=request.module_type)
                    )
                ]
            )

        # Выполнить поиск
        search_results = hybrid_indexer.qdrant_client.query_points(
            collection_name=collection_name,
            query=query_embedding,
            query_filter=search_filter,
            limit=request.top_k
        ).points

        # Форматировать результаты
        results = []
        for hit in search_results:
            results.append({
                "task_type": hit.payload["task_type"],
                "title": hit.payload["title"],
                "when_to_use": hit.payload["when_to_use"],
                "skeleton": hit.payload["skeleton"],
                "example": hit.payload["example"],
                "key_points": hit.payload["key_points"],
                "common_mistakes": hit.payload["common_mistakes"],
                "related_patterns": hit.payload.get("related_patterns", []),
                "api_calls": hit.payload.get("api_calls", []),
                "module_type": hit.payload["module_type"],
                "module_path": hit.payload["module_path"],
                "score": hit.score
            })

        logger.info(f"✅ Найдено {len(results)} паттернов")

        return {
            "success": True,
            "query": request.query,
            "results_count": len(results),
            "results": results
        }

    except HTTPException:
        raise
    except EmbeddingModelMismatch:
        raise  # обработчик приложения вернёт 409 с понятным текстом
    except Exception as e:
        logger.error(f"❌ Ошибка поиска паттернов: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search error: {str(e)}")


if __name__ == "__main__":
    logger.info("🚀 Запуск OneMCP Indexing API")
    asyncio.run(main())
