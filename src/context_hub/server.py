"""MCP server exposing the shared context store to any agent / harness."""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer

from .briefing import render_briefing
from .store import USER_WORKSPACE, Store, StoreError

INSTRUCTIONS = f"""\
context-hub holds the user's shared work context across every AI tool they use
(Claude Code, OpenCode, Hermes, Claude apps, ChatGPT ...). Another agent may have worked on
this project before you; this is how you pick up where it left off.

1. At the start of a task, call get_context (pass `path` = your working directory, or a
   workspace slug). If nothing matches, call list_workspaces; create one only if the user's
   work is genuinely new.
2. Follow the user's preferences and the recorded decisions unless the user says otherwise.
3. When you make a decision, learn a lasting fact, or finish/park work, record it
   (add_entry), and before you end, call log_session with a 2-5 sentence summary.
Workspace "{USER_WORKSPACE}" holds facts about the user that apply everywhere.
Save durable context only: no secrets, no passwords, no raw logs.
"""


def build_server(store: Store | None = None, **mcp_kwargs) -> MCPServer:
    """Build the MCP server. Extra kwargs go to MCPServer (e.g. auth settings)."""
    store = store or Store()
    mcp = MCPServer("context-hub", instructions=INSTRUCTIONS, **mcp_kwargs)

    def _source(source: str | None) -> str:
        return (source or os.environ.get("CONTEXT_HUB_SOURCE") or "unknown").strip()

    def _slug(workspace: str | None, path: str | None) -> str:
        if workspace:
            return workspace
        if path:
            ws = store.resolve_path(path)
            if ws is None:
                raise StoreError(f"No workspace is mapped to `{path}`. Pass `workspace`, or map the folder with create_workspace.")
            return ws.slug
        raise StoreError("Pass `workspace` (a slug) or `path` (a folder mapped to a workspace).")

    @mcp.tool()
    def list_workspaces() -> list[dict]:
        """List all workspaces (projects and ongoing tasks), most recently active first."""
        return [
            {k: v for k, v in ws.to_dict().items() if k != "id"}
            for ws in store.list_workspaces()
        ]

    @mcp.tool()
    def get_context(workspace: str | None = None, path: str | None = None, sessions: int = 3) -> str:
        """Get the markdown briefing for a workspace: user preferences, facts, decisions,
        open todos, recent progress and the last few session handoffs.

        Pass `workspace` (slug) or `path` (a folder; the nearest mapped parent folder wins).
        """
        try:
            if workspace:
                ws = store.get_workspace(workspace)
            elif path:
                ws = store.resolve_path(path)
                if ws is None:
                    names = ", ".join(w.slug for w in store.list_workspaces())
                    return (f"No workspace is mapped to `{path}`. Existing workspaces: {names}. "
                            "Call create_workspace with this path (or map it to an existing slug).")
            else:
                ws = store.get_workspace(USER_WORKSPACE)
            return render_briefing(store, ws, sessions=sessions)
        except StoreError as e:
            return f"Error: {e}"

    @mcp.tool()
    def create_workspace(slug: str, name: str | None = None, kind: str = "project",
                         description: str | None = None, path: str | None = None) -> dict:
        """Create a workspace, or update an existing one with the same slug.

        kind: "project" (code/repo) or "task" (ongoing work like job-hunting or email triage).
        path: optional folder to map to it, so agents working there find it automatically.
        Calling again with an existing slug and a new path adds that folder to it.
        """
        return store.upsert_workspace(slug, name, kind, description, path).to_dict()

    @mcp.tool()
    def add_entry(type: str, content: str, workspace: str | None = None, path: str | None = None,
                  source: str | None = None, tags: list[str] | None = None) -> dict:
        """Save one piece of durable context to a workspace.

        type: one of decision, fact, preference, todo, progress, note.
          decision   - a choice made and why ("Use Postgres, not Mongo: need joins")
          fact       - something true about the project/task ("API runs on :8080")
          preference - how the user likes things done ("Hinglish replies, terse")
          todo       - open work; close it later with update_entry(status="done")
          progress   - what got done
          note       - anything else worth keeping
        Give `workspace` (slug) or `path` (a folder; its mapped workspace is used).
        source: which tool/model is writing, e.g. "claude-code", "opencode/kimi".
        """
        try:
            return store.add_entry(_slug(workspace, path), type, content, _source(source), tags).to_dict()
        except StoreError as e:
            return {"error": str(e)}

    @mcp.tool()
    def update_entry(id: int, status: str | None = None, content: str | None = None) -> dict:
        """Change an entry: status "done" closes a todo, "superseded" retires an outdated
        fact/decision (add the replacement with add_entry), or rewrite its content."""
        try:
            return store.update_entry(id, status, content).to_dict()
        except StoreError as e:
            return {"error": str(e)}

    @mcp.tool()
    def log_session(summary: str, workspace: str | None = None, path: str | None = None,
                    source: str | None = None,
                    decisions: list[str] | None = None, todos: list[str] | None = None,
                    done_todo_ids: list[int] | None = None) -> dict:
        """Hand off at the end of a session, in one call: a 2-5 sentence summary of what was
        done and where it stands, plus new decisions, new todos, and ids of todos completed.
        The next agent (in any tool) reads this first. Give `workspace` (slug) or `path`."""
        try:
            r = store.log_session(_slug(workspace, path), summary, _source(source), decisions, todos, done_todo_ids)
            return {
                "session_id": r["session"].id,
                "added": [e.to_dict() for e in r["added"]],
                "closed": [e.id for e in r["closed"]],
            }
        except StoreError as e:
            return {"error": str(e)}

    @mcp.tool()
    def search_context(query: str, workspace: str | None = None, limit: int = 20) -> list[dict]:
        """Full-text search over all saved context (optionally within one workspace).
        Includes done/superseded entries, so check each result's status."""
        return [e.to_dict() for e in store.search(query, workspace, limit)]

    @mcp.resource("context://{workspace}")
    def workspace_resource(workspace: str) -> str:
        """The briefing for a workspace, as a resource."""
        return render_briefing(store, store.get_workspace(workspace))

    @mcp.prompt()
    def resume(workspace: str) -> str:
        """Start a session with the full context of a workspace loaded."""
        return (render_briefing(store, store.get_workspace(workspace))
                + "\n\nYou are picking up this work. Briefly confirm what you understand the "
                  "current state to be, then ask what to do next.")

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        from starlette.responses import JSONResponse
        return JSONResponse({"ok": True})

    return mcp


def build_http_app(host: str = "127.0.0.1", token: str | None = None, public_url: str | None = None,
                   store: Store | None = None):
    """The Streamable HTTP app (MCP at /mcp).

    With `public_url` it runs an OAuth 2.1 authorization server, so claude.ai and ChatGPT can
    connect as a custom connector; `token`, if set, is also accepted as a bearer token for
    scripts and harnesses. Without `public_url`, `token` is the only way in.
    """
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    store = store or Store()
    if public_url:
        from urllib.parse import urlparse

        from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
        from mcp.server.transport_security import TransportSecuritySettings

        from .oauth import ContextHubOAuthProvider, OAuthStore, add_login_routes

        public_url = public_url.rstrip("/")
        oauth_store = OAuthStore(store.db_path)
        env_password = os.environ.get("CONTEXT_HUB_OWNER_PASSWORD")
        if env_password and not oauth_store.check_owner_password(env_password):
            oauth_store.set_owner_password(env_password)  # first boot, or the secret was changed
        if not oauth_store.has_owner_password():
            raise SystemExit("Set an owner password first: context-hub set-password "
                             "(or the CONTEXT_HUB_OWNER_PASSWORD env var on a server)")
        provider = ContextHubOAuthProvider(oauth_store, public_url, static_token=token)
        auth = AuthSettings(
            issuer_url=public_url,
            resource_server_url=f"{public_url}/mcp",
            validate_token_resource=False,  # one server, one issuer: every token we issue is for us
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        mcp = build_server(store, auth=auth, auth_server_provider=provider)
        add_login_routes(mcp, provider)
        public = urlparse(public_url)
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", public.netloc],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", f"{public.scheme}://{public.netloc}"],
        )
        return mcp.streamable_http_app(stateless_http=True, host=host, transport_security=security)

    app = build_server(store).streamable_http_app(stateless_http=True, host=host)
    if token:
        class BearerAuth(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                import hmac
                if request.url.path == "/health":
                    return await call_next(request)
                if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()):
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                return await call_next(request)

        app.add_middleware(BearerAuth)
    elif host not in ("127.0.0.1", "localhost"):
        raise SystemExit("Refusing to serve on a non-local host without CONTEXT_HUB_TOKEN or --public-url.")
    return app


def run_http(host: str, port: int, token: str | None, public_url: str | None = None) -> None:
    import uvicorn

    uvicorn.run(build_http_app(host, token, public_url), host=host, port=port, log_level="info",
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")
