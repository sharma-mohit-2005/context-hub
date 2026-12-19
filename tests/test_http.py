"""The Streamable HTTP transport serves MCP and rejects requests without the bearer token."""

import asyncio
import os
import socket
import subprocess
import sys
import time

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

TOKEN = "test-token-123"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_http_with_token(tmp_path):
    port = _free_port()
    env = {**os.environ, "CONTEXT_HUB_TOKEN": TOKEN}
    proc = subprocess.Popen(
        [sys.executable, "-m", "context_hub.cli", "--db", str(tmp_path / "ctx.db"),
         "serve", "--http", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        assert httpx2.post(url, json={}).status_code == 401

        async def scenario():
            client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"})
            async with streamable_http_client(url, http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    res = await s.call_tool("list_workspaces", {})
                    assert "_me" in res.content[0].text

        asyncio.run(scenario())
    finally:
        proc.terminate()
        proc.wait(timeout=10)
