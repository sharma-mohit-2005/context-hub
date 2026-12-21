"""Command line: run the MCP server, manage context by hand, and run agent hooks."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .briefing import render_briefing
from .store import ENTRY_TYPES, Store, StoreError


def _ws_from(store: Store, args) -> str:
    if getattr(args, "workspace", None):
        return args.workspace
    ws = store.resolve_path(os.getcwd())
    if not ws:
        raise StoreError("This folder is not mapped to a workspace. Run `context-hub init <slug>` or pass -w.")
    return ws.slug


REMOTE_COMMANDS = ("init", "ls", "get", "add", "done", "search", "hook")


def _run_remote(args) -> int:
    """The CLI against a deployed server (CONTEXT_HUB_URL), through its MCP tools."""
    from .remote import call_json, call_tool
    from .store import absolute_path

    cwd = absolute_path(os.getcwd())
    if args.cmd == "init":
        ws = call_json("create_workspace", {"slug": args.slug, "name": args.name, "kind": args.kind or "project",
                                            "description": args.description,
                                            "path": None if args.no_path else cwd})
        print(f"Workspace '{ws['slug']}' ({ws['kind']}) mapped to: {', '.join(ws['paths']) or '(no folder)'}")
    elif args.cmd == "ls":
        for ws in call_json("list_workspaces", {}):
            print(f"{ws['slug']:24} {ws['kind']:8} {ws['updated_at'][:16]}  {ws['name']}")
    elif args.cmd == "get":
        print(call_tool("get_context", {"workspace": args.workspace, "path": None if args.workspace else cwd}))
    elif args.cmd == "add":
        e = call_json("add_entry", {"type": args.type, "content": args.content, "workspace": args.workspace,
                                    "path": None if args.workspace else cwd, "source": args.source})
        print(f"#{e['id']} {e['type']} saved to {e['workspace']}")
    elif args.cmd == "done":
        e = call_json("update_entry", {"id": args.id, "status": "superseded" if args.superseded else "done"})
        print(f"#{e['id']} -> {e['status']}")
    elif args.cmd == "search":
        for e in call_json("search_context", {"query": args.query, "workspace": args.workspace}):
            print(json.dumps(e, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; briefings contain any text.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    p = argparse.ArgumentParser(prog="context-hub", description="Shared context for all your AI agents.")
    p.add_argument("--db", help="SQLite file (default: $CONTEXT_HUB_DB or ~/.context-hub/context.db)."
                   " Without it, CONTEXT_HUB_URL sends commands to a deployed server instead.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="Run the MCP server (stdio by default)")
    s.add_argument("--http", action="store_true", help="Serve Streamable HTTP instead of stdio")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--public-url", default=os.environ.get("CONTEXT_HUB_PUBLIC_URL"),
                   help="Public HTTPS URL of this server (e.g. your tunnel). Turns on OAuth for claude.ai/ChatGPT.")

    s = sub.add_parser("set-password", help="Set the owner password used to approve OAuth clients")
    s.add_argument("--stdin", action="store_true", help="Read the password from stdin instead of prompting")

    sub.add_parser("clients", help="List OAuth clients (connected apps)")
    s = sub.add_parser("revoke", help="Sign an OAuth client out (delete its tokens)")
    s.add_argument("client_id")

    s = sub.add_parser("init", help="Create/attach a workspace and map the current folder to it")
    s.add_argument("slug")
    s.add_argument("--name")
    s.add_argument("--kind", choices=["project", "task"], default=None)
    s.add_argument("--description", "-d")
    s.add_argument("--no-path", action="store_true", help="Don't map the current folder")

    sub.add_parser("ls", help="List workspaces")

    s = sub.add_parser("get", help="Print the briefing for a workspace (default: current folder's)")
    s.add_argument("-w", "--workspace")

    s = sub.add_parser("add", help="Add an entry")
    s.add_argument("type", choices=ENTRY_TYPES)
    s.add_argument("content")
    s.add_argument("-w", "--workspace")
    s.add_argument("--source", default="cli")

    s = sub.add_parser("done", help="Mark an entry done (or --superseded)")
    s.add_argument("id", type=int)
    s.add_argument("--superseded", action="store_true")

    s = sub.add_parser("search", help="Full-text search")
    s.add_argument("query")
    s.add_argument("-w", "--workspace")

    s = sub.add_parser("hook", help="Agent hooks (read hook JSON on stdin)")
    s.add_argument("name", choices=["session-start", "session-end"])
    s.add_argument("--source", default="claude-code")

    args = p.parse_args(argv)

    if args.cmd == "serve" and args.http:
        if args.db:
            os.environ["CONTEXT_HUB_DB"] = args.db
        from .server import run_http
        run_http(args.host, args.port, os.environ.get("CONTEXT_HUB_TOKEN"), args.public_url)
        return 0

    if args.cmd in ("set-password", "clients", "revoke"):
        from .oauth import OAuthStore
        oauth = OAuthStore(Store(args.db).db_path)
        if args.cmd == "set-password":
            if args.stdin:
                pw = sys.stdin.readline().rstrip("\r\n")
            else:
                import getpass
                pw = getpass.getpass("New owner password: ")
                if pw != getpass.getpass("Repeat it: "):
                    print("error: passwords differ", file=sys.stderr)
                    return 1
            try:
                oauth.set_owner_password(pw)
            except ValueError as e:
                print(f"error: {e}", file=sys.stderr)
                return 1
            print("Owner password set. Every connected OAuth client was signed out.")
        elif args.cmd == "clients":
            for c in oauth.list_clients():
                print(f"{c['client_id']}  {c['name'] or '-':30} active grants: {c['active_grants']}")
        else:
            print(f"Revoked {oauth.revoke_client(args.client_id)} tokens.")
        return 0

    if args.cmd == "serve" and not args.db:
        from .remote import remote_url
        if remote_url():  # forward this machine's agents to the deployed server
            from .proxy import build_proxy_server
            build_proxy_server(remote_url(), os.environ.get("CONTEXT_HUB_TOKEN")).run("stdio")
            return 0

    if args.cmd in REMOTE_COMMANDS and not args.db:
        from .remote import RemoteError, remote_url
        if remote_url():
            if args.cmd == "hook":
                from .hooks import run
                return run(args.name, None, args.source)
            try:
                return _run_remote(args)
            except RemoteError as e:
                print(f"error: {e}", file=sys.stderr)
                return 1

    store = Store(args.db)
    try:
        if args.cmd == "serve":
            from .server import build_server
            build_server(store).run("stdio")
        elif args.cmd == "hook":
            from .hooks import run
            return run(args.name, store, args.source)
        elif args.cmd == "init":
            ws = store.upsert_workspace(args.slug, args.name, args.kind, args.description,
                                        None if args.no_path else os.getcwd())
            print(f"Workspace '{ws.slug}' ({ws.kind}) mapped to: {', '.join(ws.paths) or '(no folder)'}")
        elif args.cmd == "ls":
            for ws in store.list_workspaces():
                print(f"{ws.slug:24} {ws.kind:8} {ws.updated_at[:16]}  {ws.name}")
        elif args.cmd == "get":
            print(render_briefing(store, store.get_workspace(_ws_from(store, args))))
        elif args.cmd == "add":
            e = store.add_entry(_ws_from(store, args), args.type, args.content, args.source)
            print(f"#{e.id} {e.type} saved to {e.workspace}")
        elif args.cmd == "done":
            e = store.update_entry(args.id, status="superseded" if args.superseded else "done")
            print(f"#{e.id} -> {e.status}")
        elif args.cmd == "search":
            for e in store.search(args.query, args.workspace):
                print(json.dumps(e.to_dict(), ensure_ascii=False))
        return 0
    except StoreError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
