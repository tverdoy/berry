"""Клиент и сервис MCP-серверов проекта (D8).

Пакет собирает две части слоя: JSON-RPC-клиент (HTTP и stdio) и сервис серверов
проекта с обнаружением тулзов. Контракт слоя тулзов клиента не расширяет.
"""

from app.tools.mcp.client import (
    MCP_ERROR,
    MCP_TIMEOUT,
    MCP_UNAVAILABLE,
    HttpMcpTransport,
    McpClient,
    McpClientError,
    McpTool,
    StdioChannel,
    StdioMcpTransport,
)
from app.tools.mcp.service import (
    MCP_FORBIDDEN_ADDRESS,
    McpCheckResult,
    McpForbiddenAddressError,
    McpToolService,
    build_tool_name,
    create_server,
    delete_server,
    get_server,
    list_servers,
    server_env,
    server_headers,
    tool_binding,
    update_server,
)

__all__ = [
    "MCP_ERROR",
    "MCP_FORBIDDEN_ADDRESS",
    "MCP_TIMEOUT",
    "MCP_UNAVAILABLE",
    "HttpMcpTransport",
    "McpCheckResult",
    "McpClient",
    "McpClientError",
    "McpForbiddenAddressError",
    "McpTool",
    "McpToolService",
    "StdioChannel",
    "StdioMcpTransport",
    "build_tool_name",
    "create_server",
    "delete_server",
    "get_server",
    "list_servers",
    "server_env",
    "server_headers",
    "tool_binding",
    "update_server",
]
