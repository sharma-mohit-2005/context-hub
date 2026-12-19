import io
import json
import sys

import pytest

from context_hub import hooks
from context_hub.briefing import render_briefing
from context_hub.store import Store, StoreError


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ctx.db")
    yield s
    s.close()


def test_workspace_path_resolution(store, tmp_path):
    proj = tmp_path / "proj"
    (proj / "src" / "deep").mkdir(parents=True)
    store.upsert_workspace("My Proj", kind="project", path=str(proj))
    assert store.resolve_path(str(proj / "src" / "deep")).slug == "my-proj"
    assert store.resolve_path(str(tmp_path)) is None


def test_entries_briefing_and_search(store):
    store.upsert_workspace("app", description="A todo app")
    store.add_entry("_me", "preference", "Reply in Hinglish", "cli")
    store.add_entry("app", "decision", "Use SQLite with FTS5 for search", "claude-code")
    todo = store.add_entry("app", "todo", "Add OAuth to HTTP transport", "claude-code")
    store.log_session("app", "Built the store and MCP server.", "claude-code",
                      decisions=["Python + FastMCP"], todos=["Write README"], done_todo_ids=[todo.id])

    b = render_briefing(store, store.get_workspace("app"))
    assert "Reply in Hinglish" in b
    assert "Use SQLite with FTS5" in b
    assert "Python + FastMCP" in b
    assert "Write README" in b
    assert "Add OAuth" not in b  # closed todo drops out of the briefing
    assert "Built the store" in b

    hits = store.search("oauth transport")
    assert [h.id for h in hits] == [todo.id]
    assert store.search('"); DROP TABLE entries; --') == []  # FTS syntax can't be injected


def test_rejects_bad_input(store):
    with pytest.raises(StoreError):
        store.add_entry("missing", "fact", "x")
    store.upsert_workspace("a")
    with pytest.raises(StoreError):
        store.add_entry("a", "bogus", "x")
    store.upsert_workspace("b")
    other = store.add_entry("b", "todo", "not yours")
    with pytest.raises(StoreError):
        store.log_session("a", "s", "t", done_todo_ids=[other.id])


def _run_hook(monkeypatch, capsys, store, name, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    hooks.run(name, store, "claude-code")
    return capsys.readouterr().out


def test_hooks(store, tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    store.upsert_workspace("proj", path=str(proj))
    store.add_entry("proj", "fact", "API runs on port 8080")

    out = _run_hook(monkeypatch, capsys, store, "session-start", {"cwd": str(proj)})
    assert "API runs on port 8080" in out
    assert _run_hook(monkeypatch, capsys, store, "session-start", {"cwd": str(tmp_path)}) == ""

    transcript = tmp_path / "t.jsonl"
    lines = [
        {"type": "user", "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
        {"type": "user", "message": {"role": "user", "content": "Add a health check endpoint"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Working on it"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Added GET /health"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(l) for l in lines) + "\nnot json\n", encoding="utf-8")
    _run_hook(monkeypatch, capsys, store, "session-end",
              {"cwd": str(proj), "transcript_path": str(transcript)})
    [sess] = store.list_entries("proj", "session")
    assert "Add a health check endpoint" in sess.content
    assert "Added GET /health" in sess.content
    assert sess.source == "claude-code (auto)"
