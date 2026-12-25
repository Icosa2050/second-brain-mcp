"""One shared Streamable HTTP server for all agents, instead of one stdio process each."""
from __future__ import annotations

import functools
import logging
import os
import re

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from second_brain_mcp import server

# Gateway calls block, so they run in threads. The cap keeps a burst of agents
# well below the gateway's database connection limit; excess calls wait briefly.
MAX_CONCURRENT_CALLS = 10
TOOLS = (
    server.remember,
    server.recall,
    server.recent,
    server.forget,
    server.retag,
    server.remember_for_project,
    server.recall_for_project,
    server.recent_for_project,
    server.list_projects,
)


def _in_thread(tool, limiter: anyio.CapacityLimiter):
    @functools.wraps(tool)
    async def call(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(tool, *args, **kwargs), limiter=limiter)

    return call


class _RequestAdapter:
    """Record the caller's source label and refuse idle GET streams, which these tools never use."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        if scope["path"] == "/mcp" and scope["method"] == "GET":
            await JSONResponse({"error": "Method Not Allowed"}, 405, headers={"Allow": "POST"})(scope, receive, send)
            return
        label = re.sub(r"[^a-z0-9._-]+", "-", request.headers.get("x-second-brain-source", "").lower()).strip("-")
        reset = server.REQUEST_SOURCE.set(label[:50] or None)
        try:
            await self.app(scope, receive, send)
        finally:
            server.REQUEST_SOURCE.reset(reset)


def _host_values(host: str, port: int) -> list[str]:
    """Host header values clients send for this address."""
    name = f"[{host}]" if ":" in host else host
    return [f"{name}:{port}", *([name] if port == 80 else [])]


def create_app(allowed_hosts: list[str]):
    mcp = FastMCP(
        "second-brain",
        stateless_http=True,
        json_response=True,
        # An empty origin list rejects every browser request.
        transport_security=TransportSecuritySettings(allowed_hosts=allowed_hosts, allowed_origins=[]),
    )
    limiter = anyio.CapacityLimiter(MAX_CONCURRENT_CALLS)
    for tool in TOOLS:
        mcp.add_tool(_in_thread(tool, limiter))

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return _RequestAdapter(mcp.streamable_http_app())


def main() -> None:
    # FastMCP configures INFO logging on import, which would log every request.
    logging.getLogger().setLevel(logging.WARNING)
    host = os.getenv("SECOND_BRAIN_MCP_HOST", "127.0.0.1").strip()
    port = int(os.getenv("SECOND_BRAIN_MCP_PORT", "8089"))
    extra = os.getenv("SECOND_BRAIN_MCP_ALLOWED_HOSTS", "").split(",")
    allowed = [*_host_values(host, port), *(value.strip() for value in extra if value.strip())]
    uvicorn.run(create_app(allowed), host=host, port=port, log_level="warning", access_log=False,
                timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
