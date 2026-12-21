"""A local stdio MCP server that forwards every tool call to a deployed context-hub.

With CONTEXT_HUB_URL set, `context-hub serve` runs this instead of the local store, so
Claude Code, OpenCode and Hermes keep their existing `context-hub serve` config and still
share the server's database. Each call also records this machine's CONTEXT_HUB_SOURCE.
"""

from __future__ import annotations

import asyncio
import os

from mcp.server.mcpserver import MCPServer

from .remote import _call
from .server import INSTRUCTIONS, build_server
from .store import Store


def _descriptions() -> dict[str, str]:
    """Tool descriptions, taken from the real server so the two never drift apart."""
    local = build_server(Store(":memory:"))
    tools = asyncio.run(local.list_tools())
    return {t.name: t.description or "" for t in tools}


def build_proxy_server(url: str, token: str | None) -> MCPServer:
    mcp = MCPServer("context-hub", instructions=INSTRUCTIONS)
    docs = _descriptions()
    default_source = os.environ.get("CONTEXT_HUB_SOURCE")

    async def fwd(name: str, args: dict) -> str:
        if "source" in args and not args["source"]:
            args["source"] = default_source
        text, _ = await _call(url, token, name, {k: v for k, v in args.items() if v is not None}, 30.0)
        return text

    def tool(fn):
        fn.__doc__ = docs.get(fn.__name__, fn.__doc__)
        return mcp.tool()(fn)

    @tool
    async def list_workspaces() -> str:
        return await fwd("list_workspaces", {})

    @tool
    async def get_context(workspace: str | None = None, path: str | None = None, sessions: int = 3) -> str:
        return await fwd("get_context", {"workspace": workspace, "path": path, "sessions": sessions})

    @tool
    async def create_workspace(slug: str, name: str | None = None, kind: str = "project",
                               description: str | None = None, path: str | None = None) -> str:
        return await fwd("create_workspace", {"slug": slug, "name": name, "kind": kind,
                                              "description": description, "path": path})

    @tool
    async def add_entry(type: str, content: str, workspace: str | None = None, path: str | None = None,
                        source: str | None = None, tags: list[str] | None = None) -> str:
        return await fwd("add_entry", {"type": type, "content": content, "workspace": workspace,
                                       "path": path, "source": source, "tags": tags})

    @tool
    async def update_entry(id: int, status: str | None = None, content: str | None = None) -> str:
        return await fwd("update_entry", {"id": id, "status": status, "content": content})

    @tool
    async def log_session(summary: str, workspace: str | None = None, path: str | None = None,
                          source: str | None = None, decisions: list[str] | None = None,
                          todos: list[str] | None = None, done_todo_ids: list[int] | None = None) -> str:
        return await fwd("log_session", {"summary": summary, "workspace": workspace, "path": path,
                                         "source": source, "decisions": decisions, "todos": todos,
                                         "done_todo_ids": done_todo_ids})

    @tool
    async def search_context(query: str, workspace: str | None = None, limit: int = 20) -> str:
        return await fwd("search_context", {"query": query, "workspace": workspace, "limit": limit})

    return mcp
