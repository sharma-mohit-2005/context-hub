"""Talk to a deployed context-hub over MCP, so local hooks and the CLI share the server's DB.

Set CONTEXT_HUB_URL (e.g. https://ctx.example.com/mcp) and CONTEXT_HUB_TOKEN (the server's
static bearer token). Without CONTEXT_HUB_URL everything stays on the local SQLite file.
"""

from __future__ import annotations

import asyncio
import json
import os


class RemoteError(RuntimeError):
    pass


def remote_url() -> str | None:
    url = os.environ.get("CONTEXT_HUB_URL", "").strip()
    return url or None


async def _call(url: str, token: str | None, name: str, args: dict, timeout: float):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx2.AsyncClient(headers=headers, timeout=timeout) as http:
        async with streamable_http_client(url, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                result = await session.call_tool(name, {k: v for k, v in args.items() if v is not None})
    text = "\n".join(getattr(c, "text", "") for c in result.content)
    if result.is_error:
        raise RemoteError(text or f"{name} failed")
    return text, result.structured_content


def _run(name: str, args: dict, url: str | None, token: str | None, timeout: float):
    url = url or remote_url()
    if not url:
        raise RemoteError("CONTEXT_HUB_URL is not set")
    token = token if token is not None else os.environ.get("CONTEXT_HUB_TOKEN")
    try:
        return asyncio.run(_call(url, token, name, args, timeout))
    except RemoteError:
        raise
    except BaseException as e:  # network errors arrive wrapped in exception groups
        raise RemoteError(f"Cannot reach {url}: {e}") from None


def call_tool(name: str, args: dict, url: str | None = None, token: str | None = None,
              timeout: float = 20.0) -> str:
    """Call one tool on the remote server and return its text result."""
    return _run(name, args, url, token, timeout)[0]


def call_json(name: str, args: dict, url: str | None = None, token: str | None = None,
              timeout: float = 20.0):
    """For tools that return data: the structured result; raises RemoteError on {"error": ...}."""
    text, structured = _run(name, args, url, token, timeout)
    if structured is not None:
        # Non-object results (lists) are wrapped as {"result": ...} by the server.
        data = structured.get("result", structured) if set(structured) == {"result"} else structured
    else:
        try:
            data = json.loads(text)
        except ValueError:
            return text
    if isinstance(data, dict) and "error" in data:
        raise RemoteError(data["error"])
    return data
