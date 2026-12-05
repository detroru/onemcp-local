"""
MCP Protocol: бизнес-логика tools/* и resources/*.

Транспорт, lifecycle (initialize/ping/server/discover) и JSON-RPC — в SDK `mcp`, см. mcp_app.py.
"""

from .tools import ToolsProtocol
from .resources import ResourcesProtocol

__all__ = [
    'ToolsProtocol',
    'ResourcesProtocol',
]
