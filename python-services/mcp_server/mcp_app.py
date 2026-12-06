"""
MCP endpoint на официальном Python SDK (`mcp` v2).

Транспорт Streamable HTTP, согласование версий протокола (2024-11-05 … 2026-07-28)
и проверку Host/Origin (DNS rebinding) выполняет SDK. Авторизация — собственный
middleware (AUTH_MODE=none|token, см. auth.py): обычный `401` без ссылок на OAuth.
Здесь остаётся связка с бизнес-логикой: каталог и вызов инструментов
(protocol/tools.py) и ресурсы (protocol/resources.py).

Единственный транспорт — POST /mcp. Все данные принадлежат одной рабочей области
(WORKSPACE_ID, см. settings.py).
"""

import logging
import os
from dataclasses import dataclass
from typing import Any, List, Optional

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from common.auth import AccessControlMiddleware, AuthConfig, caller_name, load_auth_config
from mcp_server.protocol import skills as skills_ext
from mcp_server.protocol.tools import _build_tools
from common.workspace import WORKSPACE_ID

logger = logging.getLogger(__name__)


def _env_list(name: str, default: str) -> List[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# Host: по умолчанию только localhost. В сети — имя или IP сервера
# (MCP_ALLOWED_HOSTS=onemcp.lan:*,192.168.1.10:*), иначе SDK ответит 421.
MCP_ALLOWED_HOSTS = _env_list("MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*")
# Origin проверяется, только если клиент его прислал (браузерные клиенты).
# По умолчанию пусто: десктопные клиенты Origin не шлют, браузерным нужно явное разрешение.
MCP_ALLOWED_ORIGINS = _env_list("MCP_ALLOWED_ORIGINS", "")

# ============================================================================
# Зависимости, которые появляются в lifespan FastAPI-приложения
# ============================================================================

@dataclass
class MCPDeps:
    tools_protocol: Any
    resources_protocol: Any


class _DepsHolder:
    """Server создаётся при импорте, а пул БД и протоколы — в lifespan main.py."""

    def __init__(self) -> None:
        self._deps: Optional[MCPDeps] = None

    def set(self, deps: MCPDeps) -> None:
        self._deps = deps

    def get(self) -> MCPDeps:
        if self._deps is None:
            raise RuntimeError("MCP dependencies are not initialized (lifespan has not run)")
        return self._deps


deps_holder = _DepsHolder()


# ============================================================================
# Вспомогательное
# ============================================================================

def _strip_none(value: Any) -> Any:
    """model_dump() наших pydantic-моделей содержит None для необязательных полей."""
    if isinstance(value, dict):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none(v) for v in value]
    return value


# ============================================================================
# MCP handlers
# ============================================================================

async def on_list_tools(ctx, params) -> types.ListToolsResult:
    tools = [_strip_none(tool.model_dump()) for tool in _build_tools()]
    return types.ListToolsResult.model_validate({"tools": tools})


async def on_call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
    logger.info("MCP tools/call: token=%s tool=%s", caller_name.get(), params.name)
    result = await deps_holder.get().tools_protocol.handle_tools_call(
        {"name": params.name, "arguments": params.arguments or {}},
        WORKSPACE_ID,
    )
    return types.CallToolResult.model_validate(_strip_none(result))


async def on_list_resources(ctx, params) -> types.ListResourcesResult:
    result = await deps_holder.get().resources_protocol.handle_resources_list({}, WORKSPACE_ID)
    return types.ListResourcesResult.model_validate(_strip_none(result))


async def on_read_resource(ctx, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
    logger.info("MCP resources/read: token=%s uri=%s", caller_name.get(), params.uri)
    result = await deps_holder.get().resources_protocol.handle_resources_read(
        {"uri": str(params.uri)}, WORKSPACE_ID
    )
    return types.ReadResourceResult.model_validate(_strip_none(result))


skills_protocol = skills_ext.SkillsProtocol()


async def on_list_skills(ctx, params: skills_ext.ListSkillsParams):
    logger.info("MCP skills/list: token=%s", caller_name.get())
    return skills_ext.finalize_cacheable(skills_protocol.list_skills(params), ctx.protocol_version)


async def on_get_skill(ctx, params: skills_ext.GetSkillParams):
    logger.info("MCP skills/get: token=%s uri=%s", caller_name.get(), params.uri)
    return skills_ext.finalize_cacheable(skills_protocol.get_skill(params), ctx.protocol_version)


mcp_server = Server(
    "OneMCP MCP Server",
    version="2.0.0",
    on_list_tools=on_list_tools,
    on_call_tool=on_call_tool,
    on_list_resources=on_list_resources,
    on_read_resource=on_read_resource,
)
# Расширение Skills over MCP (SEP-2640): методы skills/list и skills/get, файлы навыков отдаёт
# resources/read по skill://onemcp/... Настройки `{}`: resources/directory/read не поддерживается.
mcp_server.extensions[skills_ext.EXTENSION_ID] = {}
mcp_server.add_request_handler(skills_ext.METHOD_LIST, skills_ext.ListSkillsParams, on_list_skills)
mcp_server.add_request_handler(skills_ext.METHOD_GET, skills_ext.GetSkillParams, on_get_skill)


def build_mcp_app(auth_config: Optional[AuthConfig] = None) -> Starlette:
    """Starlette-приложение с маршрутом POST /mcp.

    stateless_http=True: сессий нет, любой клиент (в том числе без initialize)
    может вызвать tools/list. auth/token_verifier SDK не передаются: без них
    streamable_http_app регистрирует маршрут без auth-обёртки и без OAuth-метаданных,
    а проверку токена выполняет AccessControlMiddleware.

    Raises:
        AuthConfigError: если AUTH_MODE/ACCESS_TOKENS/BIND_ADDRESS заданы несогласованно.
    """
    if auth_config is None:
        auth_config = load_auth_config()
    app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=MCP_ALLOWED_HOSTS,
            allowed_origins=MCP_ALLOWED_ORIGINS,
        ),
    )
    app.add_middleware(AccessControlMiddleware, auth_config=auth_config, label="MCP", log=logger)
    return app
