"""OAuth 2.1 authorization server for remote MCP clients (claude.ai web/mobile, ChatGPT, ...).

context-hub is single-owner: whoever knows the owner password approves each client on a
consent page. The MCP SDK serves the protocol endpoints (/register, /authorize, /token,
/revoke, and the .well-known metadata); this module supplies storage and decisions:

  client registers (RFC 7591)  ->  /authorize  ->  our /login consent page (password)
  -> redirect back with a one-time code  ->  /token (PKCE checked by the SDK)
  -> access token (1 h) + refresh token (30 d, rotated on every use)

Only SHA-256 hashes of codes and tokens are stored, so a copy of the database leaks no
usable credentials. The owner password is stored as a salted scrypt hash.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import threading
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_pending (
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,          -- access | refresh
    grant_id   TEXT NOT NULL,          -- links an access/refresh pair for revocation
    client_id  TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    resource   TEXT,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_grant ON oauth_tokens(grant_id);
"""


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${key.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, key_hex = stored.split("$")
    except ValueError:
        return False
    candidate = hash_password(password, bytes.fromhex(salt_hex)).split("$")[2]
    return hmac.compare_digest(candidate, key_hex)


class OAuthStore:
    """SQLite storage for OAuth state. Shares the context database file, own connection."""

    def __init__(self, db_path: str | os.PathLike):
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    def execute(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def get_setting(self, key: str) -> str | None:
        row = self.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.execute("INSERT INTO settings(key, value) VALUES (?, ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def set_owner_password(self, password: str) -> None:
        if len(password) < 12:
            raise ValueError("Use at least 12 characters: this password guards remote access to your context.")
        self.set_setting("owner_password", hash_password(password))
        # A new password signs every connected client out.
        self.execute("DELETE FROM oauth_tokens")

    def has_owner_password(self) -> bool:
        return self.get_setting("owner_password") is not None

    def check_owner_password(self, password: str) -> bool:
        stored = self.get_setting("owner_password")
        return bool(stored) and verify_password(password, stored)

    def prune(self) -> None:
        now = time.time()
        for table in ("oauth_pending", "oauth_codes", "oauth_tokens"):
            self.execute(f"DELETE FROM {table} WHERE expires_at < ?", (now,))

    def list_clients(self) -> list[dict]:
        rows = self.execute(
            "SELECT c.client_id, c.info, c.created_at,"
            " (SELECT COUNT(*) FROM oauth_tokens t WHERE t.client_id = c.client_id AND t.kind = 'refresh') AS grants"
            " FROM oauth_clients c ORDER BY c.created_at DESC").fetchall()
        return [{"client_id": r["client_id"], "name": json.loads(r["info"]).get("client_name"),
                 "created_at": r["created_at"], "active_grants": r["grants"]} for r in rows]

    def revoke_client(self, client_id: str) -> int:
        return self.execute("DELETE FROM oauth_tokens WHERE client_id = ?", (client_id,)).rowcount


class ContextHubOAuthProvider:
    """Implements the MCP SDK's OAuthAuthorizationServerProvider protocol."""

    def __init__(self, store: OAuthStore, issuer_url: str, static_token: str | None = None):
        self.store = store
        self.issuer_url = issuer_url.rstrip("/")
        self.static_token = static_token
        self._failed: list[float] = []

    # ----- clients (dynamic registration) -----

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.store.execute("SELECT info FROM oauth_clients WHERE client_id = ?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.execute("INSERT OR REPLACE INTO oauth_clients(client_id, info, created_at) VALUES (?, ?, ?)",
                           (client_info.client_id, client_info.model_dump_json(), time.time()))

    # ----- authorization: park the request, send the browser to the consent page -----

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self.store.prune()
        request_id = secrets.token_urlsafe(32)
        self.store.execute("INSERT INTO oauth_pending(id, client_id, params, expires_at) VALUES (?, ?, ?, ?)",
                           (request_id, client.client_id, params.model_dump_json(), time.time() + PENDING_TTL))
        return f"{self.issuer_url}/login?request={request_id}"

    def load_pending(self, request_id: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        row = self.store.execute("SELECT * FROM oauth_pending WHERE id = ? AND expires_at > ?",
                                 (request_id, time.time())).fetchone()
        if not row:
            return None
        info = self.store.execute("SELECT info FROM oauth_clients WHERE client_id = ?", (row["client_id"],)).fetchone()
        if not info:
            return None
        return (OAuthClientInformationFull.model_validate_json(info["info"]),
                AuthorizationParams.model_validate_json(row["params"]))

    def locked_out(self) -> bool:
        now = time.time()
        self._failed = [t for t in self._failed if now - t < LOCKOUT_SECONDS]
        return len(self._failed) >= MAX_FAILED_LOGINS

    def complete(self, request_id: str, password: str | None, approve: bool) -> tuple[str | None, str | None]:
        """Finish a consent decision. Returns (redirect_url, error_message_for_the_page)."""
        pending = self.load_pending(request_id)
        if not pending:
            return None, "This sign-in request expired or was already used. Start connecting again from your app."
        client, params = pending
        redirect = str(params.redirect_uri)
        if not approve:
            self.store.execute("DELETE FROM oauth_pending WHERE id = ?", (request_id,))
            return construct_redirect_uri(redirect, error="access_denied", state=params.state,
                                          iss=self.issuer_url), None
        if self.locked_out():
            return None, "Too many wrong passwords. Try again in 15 minutes."
        if not password or not self.store.check_owner_password(password):
            self._failed.append(time.time())
            return None, "Wrong password."
        self._failed.clear()
        self.store.execute("DELETE FROM oauth_pending WHERE id = ?", (request_id,))
        code = secrets.token_urlsafe(32)
        data = AuthorizationCode(
            code="", scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
            client_id=client.client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject="owner",
        )
        self.store.execute("INSERT INTO oauth_codes(code_hash, data, expires_at) VALUES (?, ?, ?)",
                           (_h(code), data.model_dump_json(), data.expires_at))
        return construct_redirect_uri(redirect, code=code, state=params.state, iss=self.issuer_url), None

    # ----- codes and tokens -----

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = self.store.execute("SELECT data FROM oauth_codes WHERE code_hash = ? AND expires_at > ?",
                                 (_h(authorization_code), time.time())).fetchone()
        if not row:
            return None
        code = AuthorizationCode.model_validate_json(row["data"])
        if code.client_id != client.client_id:
            return None
        return code.model_copy(update={"code": authorization_code})

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        grant_id = secrets.token_hex(16)
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        now = time.time()
        for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            self.store.execute(
                "INSERT INTO oauth_tokens(token_hash, kind, grant_id, client_id, scopes, resource, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_h(token), kind, grant_id, client_id, json.dumps(scopes), resource, now + ttl))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        cur = self.store.execute("DELETE FROM oauth_codes WHERE code_hash = ?", (_h(authorization_code.code),))
        if cur.rowcount != 1:  # single use, even under a race
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    def _load_token(self, token: str, kind: str) -> sqlite3.Row | None:
        return self.store.execute(
            "SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = ? AND expires_at > ?",
            (_h(token), kind, time.time())).fetchone()

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self._load_token(refresh_token, "refresh")
        if not row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=json.loads(row["scopes"]),
                            expires_at=int(row["expires_at"]), resource=row["resource"], subject="owner")

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        row = self._load_token(refresh_token.token, "refresh")
        if not row:
            raise TokenError("invalid_grant", "refresh token expired or revoked")
        self.store.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (row["grant_id"],))  # rotate
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.static_token and hmac.compare_digest(token.encode(), self.static_token.encode()):
            return AccessToken(token=token, client_id="static-token", scopes=[], subject="owner")
        row = self._load_token(token, "access")
        if not row:
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=json.loads(row["scopes"]),
                           expires_at=int(row["expires_at"]), resource=row["resource"], subject="owner")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        row = self.store.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash = ?", (_h(token.token),)).fetchone()
        if row:
            self.store.execute("DELETE FROM oauth_tokens WHERE grant_id = ?", (row["grant_id"],))


# ----- consent page -----

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect to context-hub</title>
<style>
  body {{ font: 16px/1.5 system-ui, sans-serif; background: #f4f4f5; color: #18181b;
         display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  main {{ background: #fff; padding: 2rem; border-radius: 12px; width: min(420px, 90vw);
         box-shadow: 0 1px 3px rgba(0,0,0,.1); }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .5rem; }}
  .who {{ background: #f4f4f5; padding: .75rem; border-radius: 8px; margin: 1rem 0; font-size: .9rem; }}
  label {{ display: block; font-weight: 600; margin-bottom: .25rem; }}
  input[type=password] {{ width: 100%; padding: .6rem; font-size: 1rem; box-sizing: border-box;
         border: 1px solid #d4d4d8; border-radius: 8px; }}
  .row {{ display: flex; gap: .75rem; margin-top: 1.25rem; }}
  button {{ flex: 1; padding: .65rem; font-size: 1rem; border-radius: 8px; border: 1px solid #d4d4d8;
         background: #fff; cursor: pointer; }}
  button.primary {{ background: #18181b; color: #fff; border-color: #18181b; }}
  .error {{ color: #b91c1c; margin: .5rem 0 0; }}
</style></head>
<body><main>
  <h1>Allow access to your context?</h1>
  <p>An app wants to read and write your context-hub workspaces: projects, decisions, todos and notes.</p>
  <div class="who"><strong>{client}</strong><br>will return to <code>{host}</code></div>
  {body}
</main></body></html>"""

FORM = """<form method="post" action="/login">
    <input type="hidden" name="request" value="{request}">
    <label for="pw">Owner password</label>
    <input id="pw" type="password" name="password" autocomplete="current-password" autofocus>
    {error}
    <div class="row">
      <button type="submit" name="action" value="deny">Deny</button>
      <button type="submit" name="action" value="allow" class="primary">Allow</button>
    </div>
  </form>"""

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http:; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def render_consent(provider: ContextHubOAuthProvider, request_id: str, error: str | None = None) -> tuple[str, int]:
    pending = provider.load_pending(request_id)
    if not pending:
        msg = '<p class="error">This sign-in request expired or was already used. Start connecting again from your app.</p>'
        return PAGE.format(client="Unknown app", host="-", body=msg), 400
    client, params = pending
    from urllib.parse import urlparse
    host = urlparse(str(params.redirect_uri)).netloc or str(params.redirect_uri)
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    body = FORM.format(request=html.escape(request_id), error=err)
    name = client.client_name or client.client_id
    return PAGE.format(client=html.escape(name), host=html.escape(host), body=body), 200


def add_login_routes(mcp, provider: ContextHubOAuthProvider) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, RedirectResponse

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request):
        if request.method == "GET":
            page, status = render_consent(provider, request.query_params.get("request", ""))
            return HTMLResponse(page, status_code=status, headers=SECURITY_HEADERS)
        form = await request.form()
        request_id = str(form.get("request", ""))
        redirect, error = provider.complete(request_id, str(form.get("password") or ""),
                                            approve=form.get("action") == "allow")
        if redirect:
            return RedirectResponse(redirect, status_code=302, headers={"Cache-Control": "no-store"})
        page, status = render_consent(provider, request_id, error)
        return HTMLResponse(page, status_code=401 if status == 200 else status, headers=SECURITY_HEADERS)

