"""With CONTEXT_HUB_URL set, the CLI and Claude Code hooks use the server's DB, not a local file."""

import json
import os
import socket
import subprocess
import sys
import time

from context_hub.store import Store

TOKEN = "remote-test-token"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cli(env, *args, stdin=None, cwd=None):
    r = subprocess.run([sys.executable, "-m", "context_hub.cli", *args], input=stdin, env=env,
                       cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=60)
    return r.returncode, r.stdout, r.stderr


def test_cli_and_hooks_against_server(tmp_path):
    server_db = tmp_path / "server.db"
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "context_hub.cli", "--db", str(server_db), "serve", "--http", "--port", str(port)],
        env={**os.environ, "CONTEXT_HUB_TOKEN": TOKEN}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    env = {**os.environ, "CONTEXT_HUB_URL": f"http://127.0.0.1:{port}/mcp", "CONTEXT_HUB_TOKEN": TOKEN,
           "CONTEXT_HUB_DB": str(tmp_path / "must-not-be-used.db"), "PYTHONIOENCODING": "utf-8"}
    try:
        for _ in range(150):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        code, out, err = _cli(env, "init", "proj", "-d", "Remote demo", cwd=proj)
        assert code == 0, err
        assert _cli(env, "add", "decision", "Deploy with Docker", cwd=proj / "sub")[0] == 0
        code, out, _ = _cli(env, "get", cwd=proj / "sub")
        assert "Deploy with Docker" in out and "Remote demo" in out
        assert "proj" in _cli(env, "ls")[1]

        hook_in = json.dumps({"cwd": str(proj / "sub")})
        code, out, _ = _cli(env, "hook", "session-start", stdin=hook_in)
        assert "<shared-context" in out and "Deploy with Docker" in out
        assert _cli(env, "hook", "session-start", stdin=json.dumps({"cwd": str(tmp_path)}))[1] == ""

        transcript = tmp_path / "t.jsonl"
        transcript.write_text("\n".join(json.dumps(r) for r in [
            {"type": "user", "message": {"role": "user", "content": "Ship the Dockerfile"}},
            {"type": "assistant", "message": {"role": "assistant", "content": "Shipped it"}},
        ]), encoding="utf-8")
        code, _, err = _cli(env, "hook", "session-end",
                            stdin=json.dumps({"cwd": str(proj), "transcript_path": str(transcript)}))
        assert code == 0 and not err, err

        bad = {**env, "CONTEXT_HUB_TOKEN": "wrong"}
        code, _, err = _cli(bad, "ls")
        assert code == 1 and "error" in err
        # A hook must never fail the session, even when the server rejects it.
        assert _cli(bad, "hook", "session-start", stdin=hook_in)[0] == 0
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    s = Store(server_db)
    [sess] = s.list_entries("proj", "session")
    assert "Ship the Dockerfile" in sess.content and sess.source == "claude-code (auto)"
    s.close()
    assert not (tmp_path / "must-not-be-used.db").exists()


def test_stdio_proxy_forwards_to_server(tmp_path):
    """`context-hub serve` with CONTEXT_HUB_URL: local agents keep their stdio config, data goes to the server."""
    import asyncio

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server_db = tmp_path / "server.db"
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "context_hub.cli", "--db", str(server_db), "serve", "--http", "--port", str(port)],
        env={**os.environ, "CONTEXT_HUB_TOKEN": TOKEN}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(150):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        async def scenario():
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "context_hub.cli", "serve"],
                env={"CONTEXT_HUB_URL": f"http://127.0.0.1:{port}/mcp", "CONTEXT_HUB_TOKEN": TOKEN,
                     "CONTEXT_HUB_SOURCE": "opencode", "CONTEXT_HUB_DB": str(tmp_path / "unused.db")},
            )
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    tools = {t.name: t for t in (await s.list_tools()).tools}
                    assert "decision" in tools["add_entry"].description  # real docs, not stubs
                    await s.call_tool("create_workspace", {"slug": "px", "path": "D:\\Work\\px"})
                    await s.call_tool("add_entry", {"type": "fact", "content": "via proxy", "path": "D:\\Work\\px\\src"})
                    brief = (await s.call_tool("get_context", {"path": "d:/work/px"})).content[0].text
                    assert "via proxy" in brief
                    bad = await s.call_tool("add_entry", {"type": "fact", "content": "x", "workspace": "nope"})
                    assert "No workspace" in bad.content[0].text

        asyncio.run(scenario())
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    s = Store(server_db)
    [e] = s.list_entries("px", "fact")
    assert e.source == "opencode"
    s.close()
    assert not (tmp_path / "unused.db").exists()
