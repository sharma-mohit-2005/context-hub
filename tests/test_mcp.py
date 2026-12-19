"""End-to-end: a real MCP client talks to `context-hub serve` over stdio, like a harness would."""

import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _text(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def _scenario(db: str, proj: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "context_hub.cli", "--db", db, "serve"],
        env={"CONTEXT_HUB_SOURCE": "test-agent", "PYTHONIOENCODING": "utf-8"},
    )
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            assert "get_context" in (init.instructions or "")
            names = {t.name for t in (await s.list_tools()).tools}
            assert {"get_context", "add_entry", "log_session", "search_context",
                    "create_workspace", "list_workspaces", "update_entry"} <= names

            # Agent A (say Claude Code) sets up and works on the project.
            await s.call_tool("create_workspace", {"slug": "shop", "description": "E-commerce API", "path": proj})
            await s.call_tool("add_entry", {"workspace": "shop", "type": "decision",
                                            "content": "FastAPI + Postgres"})
            res = await s.call_tool("log_session", {"workspace": "shop", "summary": "Scaffolded the API.",
                                                    "todos": ["Add payments"]})
            assert json.loads(_text(res))["added"][0]["source"] == "test-agent"

            # Agent B (say OpenCode) only knows its cwd.
            brief = _text(await s.call_tool("get_context", {"path": proj}))
            assert "FastAPI + Postgres" in brief and "Add payments" in brief and "Scaffolded" in brief

            miss = _text(await s.call_tool("get_context", {"path": proj + "-other"}))
            assert "No workspace is mapped" in miss
            bad = json.loads(_text(await s.call_tool("add_entry", {"workspace": "nope", "type": "fact", "content": "x"})))
            assert "error" in bad


def test_stdio_roundtrip(tmp_path):
    proj = tmp_path / "shop"
    proj.mkdir()
    asyncio.run(_scenario(str(tmp_path / "ctx.db"), str(proj)))
