"""Claude Code hooks: auto-load context at session start, auto-capture a handoff at session end.

Claude Code passes hook input as JSON on stdin (session_id, transcript_path, cwd, ...).
For SessionStart, whatever we print on stdout is added to the model's context.
Hooks must never break the user's session, so every failure is swallowed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .briefing import render_briefing
from .remote import RemoteError, call_json, call_tool, remote_url
from .store import Store, absolute_path

MAX_CAPTURE_CHARS = 1500


def _read_input() -> dict:
    try:
        data = sys.stdin.read()
        return json.loads(data) if data.strip() else {}
    except (ValueError, OSError):
        return {}


def _text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def summarize_transcript(transcript_path: str) -> str | None:
    """Cheap, LLM-free capture: the first real user request and the last assistant reply."""
    path = Path(transcript_path)
    if not path.is_file():
        return None
    first_user, last_assistant, turns = None, None, 0
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("isMeta") or rec.get("isSidechain"):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            text = _text_of(msg).strip()
            if not text or text.startswith("<"):  # skip command/system wrappers
                continue
            if rec.get("type") == "user":
                turns += 1
                first_user = first_user or text
            elif rec.get("type") == "assistant":
                last_assistant = text
    if not first_user or not last_assistant:
        return None
    half = MAX_CAPTURE_CHARS // 2
    return (
        f"[auto-capture, {turns} user turns] Asked: {first_user[:half]}\n"
        f"Ended with: {last_assistant[-half:]}"
    )


def _briefing_for(store: Store | None, cwd: str) -> str | None:
    if remote_url():
        text = call_tool("get_context", {"path": absolute_path(cwd)}, timeout=10)
        return None if text.startswith(("No workspace", "Error")) else text
    ws = store.resolve_path(cwd)
    return render_briefing(store, ws) if ws else None


def session_start(store: Store | None) -> int:
    data = _read_input()
    cwd = data.get("cwd")
    if not cwd:
        return 0
    briefing = _briefing_for(store, cwd)
    if briefing:
        print("<shared-context source=\"context-hub\">")
        print(briefing)
        print("</shared-context>")
    return 0


def session_end(store: Store | None, source: str = "claude-code") -> int:
    data = _read_input()
    cwd, transcript = data.get("cwd"), data.get("transcript_path")
    if not cwd or not transcript:
        return 0
    if remote_url():
        summary = summarize_transcript(transcript)
        if summary:
            try:
                call_json("add_entry", {"type": "session", "content": summary, "path": absolute_path(cwd),
                                        "source": f"{source} (auto)"}, timeout=10)
            except RemoteError as e:
                if "No workspace is mapped" not in str(e):
                    raise
        return 0
    ws = store.resolve_path(cwd)
    if not ws:
        return 0
    summary = summarize_transcript(transcript)
    if summary:
        store.add_entry(ws.slug, "session", summary, f"{source} (auto)")
    return 0


def run(name: str, store: Store | None, source: str) -> int:
    try:
        if name == "session-start":
            return session_start(store)
        if name == "session-end":
            return session_end(store, source)
        print(f"unknown hook {name}", file=sys.stderr)
        return 0
    except Exception as e:  # never block the user's session
        print(f"context-hub hook {name} failed: {e}", file=sys.stderr)
        return 0
