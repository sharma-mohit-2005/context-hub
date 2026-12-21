"""SQLite-backed store for workspaces (projects/tasks) and their context entries.

Model:
  workspace  - a project ("job-scout") or an ongoing task ("job-hunting", "email").
               One special workspace, "_me", holds facts about the user that apply everywhere.
  path       - a folder on disk mapped to a workspace, so agents can resolve it from cwd.
  entry      - one piece of context: a decision, progress note, todo, preference, fact,
               or a session handoff. Entries are never hard-deleted; they get
               status "done" (todos) or "superseded" (replaced facts/decisions).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ENTRY_TYPES = ("decision", "progress", "todo", "preference", "fact", "note", "session")
ENTRY_STATUSES = ("active", "done", "superseded")
WORKSPACE_KINDS = ("project", "task")
USER_WORKSPACE = "_me"

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id          INTEGER PRIMARY KEY,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'project',
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_paths (
    path         TEXT PRIMARY KEY,
    workspace_id INTEGER NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS entries (
    id           INTEGER PRIMARY KEY,
    workspace_id INTEGER NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    type         TEXT NOT NULL,
    content      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active',
    source       TEXT NOT NULL DEFAULT 'unknown',
    tags         TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_ws ON entries(workspace_id, type, status);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    content, content='entries', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE OF content ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO entries_fts(rowid, content) VALUES (new.id, new.content);
END;
"""


class StoreError(ValueError):
    """A request the store refuses (unknown workspace, bad type, ...)."""


def default_db_path() -> Path:
    env = os.environ.get("CONTEXT_HUB_DB")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".context-hub" / "context.db"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_WINDOWS_PATH = re.compile(r"^[a-zA-Z]:[\\/]|^\\\\")
_DRIVE_ROOT = re.compile(r"[a-z]:/")


def absolute_path(path: str | os.PathLike) -> str:
    """Resolve a path on the machine the agent runs on, before it is sent anywhere."""
    return str(Path(path).expanduser().resolve())


def normalize_path(path: str | os.PathLike) -> str:
    """Canonical key for a folder, by string alone.

    The store may run on a Linux server while agents send Windows paths, so this never
    touches the server's filesystem: Windows paths get forward slashes and lower case
    (Windows paths are case-insensitive), POSIX paths stay case-sensitive.
    """
    s = str(path).strip()
    if _WINDOWS_PATH.match(s):
        s = s.replace("\\", "/").lower()
    lead = "//" if s.startswith("//") else ""  # UNC share
    s = lead + re.sub(r"/{2,}", "/", s[len(lead):])
    if s.endswith("/") and s not in ("/", lead) and not _DRIVE_ROOT.fullmatch(s):
        s = s.rstrip("/")
    return s


def _parents(key: str) -> list[str]:
    """`key` and each parent folder, nearest first: `d:/a/b`, `d:/a`, `d:/`."""
    out = [key]
    while True:
        cur = out[-1]
        if cur == "/" or _DRIVE_ROOT.fullmatch(cur):
            return out
        head, sep, _ = cur.rpartition("/")
        if not sep or head in ("", "/") and cur.startswith("//"):
            return out
        nxt = "/" if head == "" else head + "/" if re.fullmatch(r"[a-z]:", head) else head
        if nxt == cur:
            return out
        out.append(nxt)


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "workspace"


@dataclass
class Workspace:
    id: int
    slug: str
    name: str
    kind: str
    description: str
    created_at: str
    updated_at: str
    paths: list[str]

    def to_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class Entry:
    id: int
    workspace: str
    type: str
    content: str
    status: str
    source: str
    tags: list[str]
    created_at: str
    updated_at: str

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class Store:
    def __init__(self, db_path: str | os.PathLike | None = None):
        self.db_path = Path(db_path) if db_path else default_db_path()
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._ensure_user_workspace()

    def close(self) -> None:
        self.conn.close()

    # ---------- workspaces ----------

    def _ensure_user_workspace(self) -> None:
        if not self._ws_row(USER_WORKSPACE):
            now = _now()
            self.conn.execute(
                "INSERT INTO workspaces(slug, name, kind, description, created_at, updated_at)"
                " VALUES (?, ?, 'task', ?, ?, ?)",
                (USER_WORKSPACE, "About me", "Facts and preferences about the user that apply to every workspace.", now, now),
            )
            self.conn.commit()

    def _ws_row(self, slug: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM workspaces WHERE slug = ?", (slug,)).fetchone()

    def _to_ws(self, row: sqlite3.Row) -> Workspace:
        paths = [r["path"] for r in self.conn.execute(
            "SELECT path FROM workspace_paths WHERE workspace_id = ? ORDER BY path", (row["id"],))]
        return Workspace(
            id=row["id"], slug=row["slug"], name=row["name"], kind=row["kind"],
            description=row["description"], created_at=row["created_at"],
            updated_at=row["updated_at"], paths=paths,
        )

    def get_workspace(self, slug: str) -> Workspace:
        row = self._ws_row(slug)
        if not row:
            raise StoreError(f"No workspace '{slug}'. Use list_workspaces to see them, or create_workspace.")
        return self._to_ws(row)

    def list_workspaces(self) -> list[Workspace]:
        rows = self.conn.execute("SELECT * FROM workspaces ORDER BY updated_at DESC").fetchall()
        return [self._to_ws(r) for r in rows]

    def upsert_workspace(self, slug: str, name: str | None = None, kind: str | None = None,
                         description: str | None = None, path: str | None = None) -> Workspace:
        slug = slugify(slug) if slug != USER_WORKSPACE else slug
        if kind is not None and kind not in WORKSPACE_KINDS:
            raise StoreError(f"kind must be one of {WORKSPACE_KINDS}")
        now = _now()
        row = self._ws_row(slug)
        if row:
            self.conn.execute(
                "UPDATE workspaces SET name = COALESCE(?, name), kind = COALESCE(?, kind),"
                " description = COALESCE(?, description), updated_at = ? WHERE id = ?",
                (name, kind, description, now, row["id"]),
            )
            ws_id = row["id"]
        else:
            cur = self.conn.execute(
                "INSERT INTO workspaces(slug, name, kind, description, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (slug, name or slug, kind or "project", description or "", now, now),
            )
            ws_id = cur.lastrowid
        if path:
            self.conn.execute(
                "INSERT INTO workspace_paths(path, workspace_id) VALUES (?, ?)"
                " ON CONFLICT(path) DO UPDATE SET workspace_id = excluded.workspace_id",
                (normalize_path(path), ws_id),
            )
        self.conn.commit()
        return self.get_workspace(slug)

    def resolve_path(self, path: str) -> Workspace | None:
        """Find the workspace mapped to `path` or its nearest mapped parent folder."""
        rows = self.conn.execute("SELECT path, workspace_id FROM workspace_paths").fetchall()
        # Normalize stored keys too, so rows written by older versions still match.
        mapped = {normalize_path(r["path"]): r["workspace_id"] for r in rows}
        for candidate in _parents(normalize_path(path)):
            ws_id = mapped.get(candidate)
            if ws_id is not None:
                row = self.conn.execute("SELECT * FROM workspaces WHERE id = ?", (ws_id,)).fetchone()
                return self._to_ws(row)
        return None

    def _touch(self, ws_id: int) -> None:
        self.conn.execute("UPDATE workspaces SET updated_at = ? WHERE id = ?", (_now(), ws_id))

    # ---------- entries ----------

    def _to_entry(self, row: sqlite3.Row) -> Entry:
        return Entry(
            id=row["id"], workspace=row["slug"], type=row["type"], content=row["content"],
            status=row["status"], source=row["source"], tags=json.loads(row["tags"]),
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def add_entry(self, workspace: str, type: str, content: str, source: str = "unknown",
                  tags: list[str] | None = None) -> Entry:
        if type not in ENTRY_TYPES:
            raise StoreError(f"type must be one of {ENTRY_TYPES}")
        content = content.strip()
        if not content:
            raise StoreError("content is empty")
        ws = self.get_workspace(workspace)
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO entries(workspace_id, type, content, source, tags, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ws.id, type, content, source, json.dumps(tags or []), now, now),
        )
        self._touch(ws.id)
        self.conn.commit()
        return self.get_entry(cur.lastrowid)

    def get_entry(self, entry_id: int) -> Entry:
        row = self.conn.execute(
            "SELECT e.*, w.slug FROM entries e JOIN workspaces w ON w.id = e.workspace_id WHERE e.id = ?",
            (entry_id,),
        ).fetchone()
        if not row:
            raise StoreError(f"No entry {entry_id}")
        return self._to_entry(row)

    def update_entry(self, entry_id: int, status: str | None = None, content: str | None = None) -> Entry:
        if status is not None and status not in ENTRY_STATUSES:
            raise StoreError(f"status must be one of {ENTRY_STATUSES}")
        entry = self.get_entry(entry_id)
        self.conn.execute(
            "UPDATE entries SET status = COALESCE(?, status), content = COALESCE(?, content),"
            " updated_at = ? WHERE id = ?",
            (status, content.strip() if content else None, _now(), entry_id),
        )
        self._touch(self.get_workspace(entry.workspace).id)
        self.conn.commit()
        return self.get_entry(entry_id)

    def list_entries(self, workspace: str, type: str | None = None, status: str | None = "active",
                     limit: int = 50) -> list[Entry]:
        ws = self.get_workspace(workspace)
        sql = "SELECT e.*, w.slug FROM entries e JOIN workspaces w ON w.id = e.workspace_id WHERE e.workspace_id = ?"
        args: list = [ws.id]
        if type:
            sql += " AND e.type = ?"
            args.append(type)
        if status:
            sql += " AND e.status = ?"
            args.append(status)
        sql += " ORDER BY e.created_at DESC, e.id DESC LIMIT ?"
        args.append(limit)
        return [self._to_entry(r) for r in self.conn.execute(sql, args)]

    def search(self, query: str, workspace: str | None = None, limit: int = 20) -> list[Entry]:
        # Quote each word so user text can't break FTS5 syntax; words are ANDed.
        words = re.findall(r"\w+", query)
        if not words:
            return []
        fts_query = " ".join(f'"{w}"*' for w in words)
        sql = ("SELECT e.*, w.slug FROM entries_fts f JOIN entries e ON e.id = f.rowid"
               " JOIN workspaces w ON w.id = e.workspace_id WHERE entries_fts MATCH ?")
        args: list = [fts_query]
        if workspace:
            sql += " AND w.slug = ?"
            args.append(workspace)
        sql += " ORDER BY rank LIMIT ?"
        args.append(limit)
        return [self._to_entry(r) for r in self.conn.execute(sql, args)]

    def log_session(self, workspace: str, summary: str, source: str,
                    decisions: list[str] | None = None, todos: list[str] | None = None,
                    done_todo_ids: list[int] | None = None) -> dict:
        """Record a session handoff in one call: summary + new decisions/todos + closed todos."""
        session = self.add_entry(workspace, "session", summary, source)
        added = [self.add_entry(workspace, "decision", d, source) for d in (decisions or []) if d.strip()]
        added += [self.add_entry(workspace, "todo", t, source) for t in (todos or []) if t.strip()]
        closed = []
        ws = self.get_workspace(workspace)
        for tid in done_todo_ids or []:
            e = self.get_entry(tid)
            if e.workspace != ws.slug:
                raise StoreError(f"Entry {tid} is not in workspace '{ws.slug}'")
            closed.append(self.update_entry(tid, status="done"))
        return {"session": session, "added": added, "closed": closed}
