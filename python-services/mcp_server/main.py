"""
OneMCP MCP Server
FastAPI сервер, реализующий Model Context Protocol (Streamable HTTP, POST /mcp)
"""

import os
import sys
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import asyncpg
import uvicorn

# Добавляем путь к родительским модулям
sys.path.append(str(Path(__file__).parent.parent))

from mcp_server.tools import MCPTools
from mcp_server.v8std_lookup import V8StdLookup
from v8std_docs.retrieval_rules import RetrievalRules
from mcp_server.resources import MCPResources

# MCP Protocol: транспорт и протокол — официальный SDK (mcp_app.py), бизнес-логика — protocol/
from mcp_server.protocol import ToolsProtocol, ResourcesProtocol
from common.auth import load_auth_config
from mcp_server.mcp_app import MCPDeps, build_mcp_app, deps_holder, mcp_server as mcp_sdk_server

def _log_level() -> str:
    """Уровень логов из LOG_LEVEL (по умолчанию INFO); неверное значение — отказ старта."""
    value = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if value not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise SystemExit(f"LOG_LEVEL={value}: допустимо DEBUG, INFO, WARNING, ERROR, CRITICAL")
    return value


LOG_LEVEL = _log_level()

# Настройка логирования
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Конфигурация
DATABASE_URL = os.getenv("DATABASE_URL")
INDEXING_API_URL = os.getenv("INDEXING_API_URL", "http://indexing_api:8011")


# ============================================================================
# Lifespan и инициализация
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Управление жизненным циклом приложения"""
    logger.info("🚀 Инициализация OneMCP MCP Server")

    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is required")

    # Инициализация database pool
    db_pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=5,
        max_size=20,
        command_timeout=60,
    )
    logger.info("✅ Database pool инициализирован")

    # Инициализация компонентов
    mcp_tools = MCPTools(db_pool, INDEXING_API_URL)

    # v8std lookup (стандарты разработки 1С): локальные правила + Qdrant через indexing_api.
    # Загрузка правил из retrieval-rules.yml — синхронная, мгновенная.
    try:
        v8std_rules = RetrievalRules.load()
        logger.info(f"✅ v8std правил загружено: {len(v8std_rules.rules)}")
    except Exception as e:
        logger.warning(f"⚠️ Не удалось загрузить v8std retrieval-rules: {e}")
        v8std_rules = None

    v8std_lookup = V8StdLookup(
        indexing_api_url=INDEXING_API_URL,
        http_client=mcp_tools.http_client,
        rules=v8std_rules,
    )
    mcp_tools.set_v8std_lookup(v8std_lookup)
    mcp_resources = MCPResources(db_pool)

    # Инициализация MCP Protocol компонентов
    tools_protocol = ToolsProtocol(mcp_tools)
    resources_protocol = ResourcesProtocol(mcp_resources)
    deps_holder.set(MCPDeps(
        tools_protocol=tools_protocol,
        resources_protocol=resources_protocol,
    ))

    # Сохраняем все компоненты в app.state (избегаем глобальных переменных)
    app.state.db_pool = db_pool
    app.state.mcp_tools = mcp_tools
    app.state.mcp_resources = mcp_resources
    app.state.tools_protocol = tools_protocol
    app.state.resources_protocol = resources_protocol

    logger.info("✅ MCP компоненты инициализированы")
    logger.info("   - Indexing API: %s", INDEXING_API_URL)
    logger.info("   - Авторизация: AUTH_MODE=%s", auth_config.mode)
    logger.info("   - MCP endpoint: POST /mcp (SDK mcp, stateless)")

    # Session manager SDK: смонтированное Starlette-приложение не получает свой
    # lifespan, поэтому запускаем его здесь.
    async with mcp_sdk_server.session_manager.run():
        yield

    # Очистка ресурсов
    await mcp_tools.close()
    await db_pool.close()

    logger.info("👋 OneMCP MCP Server остановлен")


# ============================================================================
# FastAPI Application
# ============================================================================

# Создаётся до lifespan: streamable_http_app() инициализирует session manager.
# Несогласованная конфигурация авторизации (например, BIND_ADDRESS=0.0.0.0
# при AUTH_MODE=none) останавливает запуск здесь, до открытия порта.
auth_config = load_auth_config()
mcp_http_app = build_mcp_app(auth_config)

app = FastAPI(
    title="OneMCP MCP Server",
    description="Model Context Protocol сервер для 1С конфигураций",
    version="1.0.0",
    lifespan=lifespan
)

# ============================================================================
# Health & Info Endpoints
# ============================================================================

@app.get("/")
async def root():
    """Главная страница"""
    return {
        "service": "OneMCP MCP Server",
        "version": "1.0.0",
        "status": "ready",
        "protocol": "MCP (Model Context Protocol)",
        "transports": ["Streamable HTTP"],
        "endpoints": {"mcp": "POST /mcp", "health": "GET /health"},
    }


@app.get("/health")
async def health(http_request: Request):
    """Проверка здоровья сервиса"""
    state = http_request.app.state
    db_pool = getattr(state, "db_pool", None)

    db_status = "not initialized"
    if db_pool:
        try:
            async with db_pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            db_status = "healthy"
        except Exception:
            logger.exception("Health check: DB connection failed")
            db_status = "unhealthy"

    is_healthy = db_status == "healthy"
    payload = {
        "status": "healthy" if is_healthy else "unhealthy",
        "database": db_status,
        "components": {
            "tools": "ready" if getattr(state, "mcp_tools", None) else "not initialized",
            "resources": "ready" if getattr(state, "mcp_resources", None) else "not initialized",
        },
        "indexing_api_url": INDEXING_API_URL,
    }

    return JSONResponse(content=payload, status_code=200 if is_healthy else 503)


# ============================================================================
# Official MCP Protocol Endpoint (Streamable HTTP, SDK)
# ============================================================================
# Монтируется последним: все маршруты FastAPI выше (/, /health) матчатся раньше, а POST /mcp
# обслуживает SDK за AccessControlMiddleware.

app.mount("/", mcp_http_app)


# ============================================================================
# Main
# ============================================================================

if __name__ == "__main__":
    logger.info("🚀 Запуск OneMCP MCP Server")
    # В контейнере слушаем все интерфейсы; наружу порт публикует docker-compose на BIND_ADDRESS
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8002,
        log_level=LOG_LEVEL.lower()
    )
