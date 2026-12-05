"""Компоненты сервиса, создаваемые при старте (main.startup) и используемые маршрутами."""

from typing import Any


class _State:
    db: Any = None                 # database_client.DatabaseClient
    service: Any = None            # jobs.IndexingService
    hybrid_indexer: Any = None
    platform_indexer: Any = None
    bsp_indexer: Any = None
    v8std_indexer: Any = None
    config_parser: Any = None
    workspace_id: str = ""
    ready: bool = False


state = _State()
