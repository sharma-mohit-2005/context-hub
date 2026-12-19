"""Render a workspace into a compact markdown briefing an agent can read on its first turn."""

from __future__ import annotations

from .store import USER_WORKSPACE, Entry, Store, Workspace


def _bullets(entries: list[Entry], show_meta: bool = True) -> str:
    lines = []
    for e in entries:
        meta = f" _(#{e.id}, {e.source}, {e.created_at[:10]})_" if show_meta else ""
        content = e.content.replace("\n", "\n  ")
        lines.append(f"- {content}{meta}")
    return "\n".join(lines)


def _section(title: str, entries: list[Entry]) -> str:
    if not entries:
        return ""
    return f"## {title}\n{_bullets(entries)}\n"


def render_briefing(store: Store, ws: Workspace, sessions: int = 3, max_items: int = 25) -> str:
    parts = [f"# Context: {ws.name} (`{ws.slug}`, {ws.kind})"]
    if ws.description:
        parts.append(ws.description)
    if ws.paths:
        parts.append("Folders: " + ", ".join(f"`{p}`" for p in ws.paths))
    parts.append("")

    if ws.slug != USER_WORKSPACE:
        me = store.list_entries(USER_WORKSPACE, limit=max_items)
        me = [e for e in me if e.type in ("preference", "fact", "note")]
        parts.append(_section("About the user (applies everywhere)", me))

    parts.append(_section("Preferences for this workspace", store.list_entries(ws.slug, "preference", limit=max_items)))
    parts.append(_section("Key facts", store.list_entries(ws.slug, "fact", limit=max_items)))
    parts.append(_section("Decisions", store.list_entries(ws.slug, "decision", limit=max_items)))
    parts.append(_section("Open todos", store.list_entries(ws.slug, "todo", limit=max_items)))
    parts.append(_section("Recent progress", store.list_entries(ws.slug, "progress", limit=10)))
    parts.append(_section("Notes", store.list_entries(ws.slug, "note", limit=10)))
    parts.append(_section("Last sessions (newest first)", store.list_entries(ws.slug, "session", limit=sessions)))

    header, sections = parts[:parts.index("") + 1], [p for p in parts[parts.index("") + 1:] if p]
    body = ("\n".join(header) + "\n" + "\n".join(sections)).strip()
    if body.count("\n## ") == 0:
        body += "\n\n_No context saved yet for this workspace._"
    body += (
        "\n\n---\n_Entry ids (#N) can be passed to update_entry. Before you finish, call log_session"
        " with a short summary, new decisions/todos and the ids of todos you completed._"
    )
    return body
