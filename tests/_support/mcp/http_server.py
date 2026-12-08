"""In-repo MCP fixture server over streamable-HTTP.

Launched as a subprocess by the test fixtures; serves the MCP endpoint at
``/mcp`` on the host/port read from the environment. Run with:
    PRIMER_TEST_MCP_HTTP_HOST=127.0.0.1 PRIMER_TEST_MCP_HTTP_PORT=3333 \
        uv run python -m tests._support.mcp.http_server

Optional: with ``PRIMER_TEST_MCP_HTTP_HEADER_LOG`` set to a file path, the
server appends the ``Authorization`` header of every incoming request (one
raw header value per line) to that file. The secret-refs e2e
(tests/e2e/test_secret_reference_toolset.py) uses it to prove a toolset's
``${secret:NAME}`` header reached the server with the resolved value.
"""
from __future__ import annotations

import os

import uvicorn

from mcp.server.mcpserver import MCPServer

from tests._support.mcp._tools import register

_HOST = os.environ.get("PRIMER_TEST_MCP_HTTP_HOST", "127.0.0.1")
_PORT = int(os.environ.get("PRIMER_TEST_MCP_HTTP_PORT", "3333"))
_HEADER_LOG = os.environ.get("PRIMER_TEST_MCP_HTTP_HEADER_LOG")


def _with_header_log(app, path: str):
    """ASGI wrapper: append each request's Authorization header to ``path``."""

    async def wrapper(scope, receive, send):
        if scope.get("type") == "http":
            for name, value in scope.get("headers", ()):
                if name.lower() == b"authorization":
                    with open(path, "a", encoding="utf-8") as f:
                        f.write(value.decode("latin-1") + "\n")
        await app(scope, receive, send)

    return wrapper


# mcp>=2.0 renamed FastMCP to MCPServer and moved host/port off the
# constructor onto run()/run_streamable_http_async() (run() forwards
# **kwargs to the transport-specific runner).
mcp = MCPServer("primer-test-http")
register(mcp)


if __name__ == "__main__":
    # The app is built exactly as run_streamable_http_async builds it (all
    # defaults); it is run here instead of through mcp.run so the optional
    # header-logging wrapper can sit in front of it.
    app = mcp.streamable_http_app(host=_HOST)
    if _HEADER_LOG:
        app = _with_header_log(app, _HEADER_LOG)
    uvicorn.run(app, host=_HOST, port=_PORT, log_level="warning")
