# OneMCP MCP Server

MCP-сервер для работы с конфигурациями 1С. Транспорт — Streamable HTTP на официальном SDK `mcp`
(без сессий, `stateless_http=True`, ответы JSON). Данные читаются из PostgreSQL и Qdrant, поиск
по справочникам идёт через внутренний API сервиса `indexing_api` (`INDEXING_API_URL`).

## Эндпоинты

| Путь | Назначение |
|---|---|
| `POST /mcp` | MCP (Streamable HTTP) |
| `GET /health` | проверка живости и подключения к БД, токен не нужен |
| `GET /` | краткая информация о сервисе |

## Коды ответов `/mcp`

- `401` — `AUTH_MODE=token` и нет верного заголовка `Authorization: Bearer <токен>`.
- `403` — заголовок `Origin` есть, но не входит в `MCP_ALLOWED_ORIGINS` (проверяет SDK).
- `421` — заголовок `Host` не входит в `MCP_ALLOWED_HOSTS` (проверяет SDK).

Проверка токена идёт раньше проверки Host/Origin.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `AUTH_MODE` | `none` | `none` — без токена; `token` — Bearer-токен из `ACCESS_TOKENS` |
| `ACCESS_TOKENS` | пусто | `имя:токен,имя:токен`; обязательна при `AUTH_MODE=token`. Имя попадает в лог |
| `BIND_ADDRESS` | `127.0.0.1` | читается только для проверки: сервис не стартует при `0.0.0.0`/`::` вместе с `AUTH_MODE=none` |
| `MCP_ALLOWED_HOSTS` | `localhost:*,127.0.0.1:*` | допустимые значения заголовка `Host` |
| `MCP_ALLOWED_ORIGINS` | пусто | допустимые значения `Origin` (если клиент его присылает) |
| `TRUSTED_PROXY_CIDRS` | локальные сети | прокси, от которых принимается `X-Forwarded-For` (для лога) |
| `WORKSPACE_ID` | `00000000-0000-0000-0000-000000000001` | значение `team_id` в БД и Qdrant; должно совпадать с `indexing_api` |
| `DATABASE_URL` | — (обязательна) | строка подключения к PostgreSQL |
| `INDEXING_API_URL` | `http://indexing_api:8011` | внутренний API `indexing_api` |
| `ONEC_AI_TOKEN` | пусто | токен code.1c.ai для AI-анализа в `check_1c_code`; без него инструмент работает без AI |
| `BSL_SERVER_PATH` | — | путь к `bsl-language-server.jar` для `check_1c_code` |
| `V8STD_MIN_SCORE` | `0.65` | порог релевантности поиска по стандартам v8std |

## Инструменты

`search_metadata`, `list_configurations`, `get_dependencies`, `list_attributes`, `list_tabular_sections`,
`object_structure`, `get_attribute_type`, `find_attributes_by_type`, `find_objects_using_object`,
`list_forms`, `list_commands`, `find_by_guid`, `list_objects_by_type`, `search_bsp_methods`,
`search_platform_docs`, `get_platform_method`, `get_type_methods`, `get_platform_enumeration`,
`get_platform_constant`, `get_1c_code_pattern`, `search_1c_code_patterns`, `check_1c_code`.

Ресурсы: `onemcp://platform-docs/<версия>` и `onemcp://bsp-docs/<версия>`.

## Структура

```
mcp_server/
├── main.py          # FastAPI-приложение, lifespan, /health
├── mcp_app.py       # SDK-сервер MCP, проверка Host/Origin, подключение авторизации
├── protocol/        # каталог и вызов инструментов, ресурсы
├── tools.py         # реализация инструментов
├── resources.py     # реализация ресурсов
├── v8std_lookup.py  # стандарты v8std
├── bsl_linter.py    # BSL Language Server
└── onec_ai_connector.py  # клиент code.1c.ai
```

Авторизация и `WORKSPACE_ID` лежат в общем пакете `python-services/common/`.
