"""OAuth 2.1: the SDK's own OAuth client connects the way claude.ai does (register -> authorize ->
consent page -> code -> token), plus unit tests for refresh rotation, code reuse and revocation."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata

from context_hub.oauth import (
    ContextHubOAuthProvider,
    OAuthStore,
    hash_password,
    verify_password,
)

PASSWORD = "correct horse battery staple"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MemoryTokens:
    def __init__(self):
        self.tokens, self.client = None, None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, client_info):
        self.client = client_info


@pytest.fixture
def server(tmp_path):
    db = tmp_path / "ctx.db"
    OAuthStore(db).set_owner_password(PASSWORD)
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "context_hub.cli", "--db", str(db), "serve", "--http",
         "--port", str(port), "--public-url", base],
        env={**os.environ, "CONTEXT_HUB_TOKEN": "static-secret-token"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(150):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def test_discovery_and_unauthenticated(server):
    r = httpx2.post(f"{server}/mcp", json={})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    meta = httpx2.get(f"{server}/.well-known/oauth-authorization-server").json()
    assert meta["registration_endpoint"].endswith("/register")
    assert meta["code_challenge_methods_supported"] == ["S256"]
    prm = httpx2.get(f"{server}/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{server}/mcp"


def test_full_oauth_flow(server):
    captured: dict = {}

    async def redirect_handler(auth_url: str) -> None:
        # Play the browser: /authorize -> consent page -> submit password -> back to the app.
        async with httpx2.AsyncClient() as browser:
            r = await browser.get(auth_url)
            assert r.status_code == 302
            login_url = r.headers["location"]
            assert login_url.startswith(f"{server}/login?request=")
            request_id = parse_qs(urlparse(login_url).query)["request"][0]

            page = await browser.get(login_url)
            assert page.status_code == 200 and "Test Connector" in page.text
            assert page.headers["x-frame-options"] == "DENY"

            bad = await browser.post(f"{server}/login", data={"request": request_id, "password": "nope", "action": "allow"})
            assert bad.status_code == 401 and "Wrong password" in bad.text

            ok = await browser.post(f"{server}/login", data={"request": request_id, "password": PASSWORD, "action": "allow"})
            assert ok.status_code == 302
            back = urlparse(ok.headers["location"])
            assert back.netloc == "localhost:3030"
            captured.update({k: v[0] for k, v in parse_qs(back.query).items()})

            replay = await browser.post(f"{server}/login", data={"request": request_id, "password": PASSWORD, "action": "allow"})
            assert replay.status_code == 400  # a consent request is single use

    async def callback_handler() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code=captured["code"], state=captured.get("state"), iss=captured.get("iss"))

    async def scenario():
        auth = OAuthClientProvider(
            server_url=f"{server}/mcp",
            client_metadata=OAuthClientMetadata(
                client_name="Test Connector",
                redirect_uris=["http://localhost:3030/callback"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            ),
            storage=MemoryTokens(),
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
        )
        async with httpx2.AsyncClient(auth=auth) as client:
            async with streamable_http_client(f"{server}/mcp", http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    await s.call_tool("create_workspace", {"slug": "from-web", "kind": "task"})
                    res = await s.call_tool("list_workspaces", {})
                    assert "from-web" in res.content[0].text

        # The static token still works for scripts and harnesses.
        headers = {"Authorization": "Bearer static-secret-token"}
        async with httpx2.AsyncClient(headers=headers) as client:
            async with streamable_http_client(f"{server}/mcp", http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()

    asyncio.run(scenario())
    assert captured["iss"] == server


# ---------- provider unit tests ----------

def _client() -> OAuthClientInformationFull:
    return OAuthClientInformationFull(client_id="c1", client_name="App",
                                      redirect_uris=["https://app.example/cb"], token_endpoint_auth_method="none")


def _params() -> AuthorizationParams:
    return AuthorizationParams(state="s", scopes=None, code_challenge="x" * 43,
                               redirect_uri="https://app.example/cb", redirect_uri_provided_explicitly=True)


@pytest.fixture
def provider(tmp_path):
    store = OAuthStore(tmp_path / "o.db")
    store.set_owner_password(PASSWORD)
    return ContextHubOAuthProvider(store, "https://ctx.example")


def _code(provider) -> str:
    async def go():
        await provider.register_client(_client())
        login = await provider.authorize(_client(), _params())
        request_id = parse_qs(urlparse(login).query)["request"][0]
        redirect, err = provider.complete(request_id, PASSWORD, approve=True)
        assert err is None
        return parse_qs(urlparse(redirect).query)["code"][0]
    return asyncio.run(go())


def test_code_is_single_use_and_tokens_rotate(provider):
    code = _code(provider)
    c = _client()

    async def go():
        ac = await provider.load_authorization_code(c, code)
        tok = await provider.exchange_authorization_code(c, ac)
        with pytest.raises(TokenError):
            await provider.exchange_authorization_code(c, ac)
        assert await provider.load_authorization_code(c, code) is None
        assert await provider.load_access_token(tok.access_token)

        rt = await provider.load_refresh_token(c, tok.refresh_token)
        new = await provider.exchange_refresh_token(c, rt, [])
        assert await provider.load_access_token(tok.access_token) is None  # old pair rotated out
        assert await provider.load_refresh_token(c, tok.refresh_token) is None

        other = c.model_copy(update={"client_id": "c2"})
        assert await provider.load_refresh_token(other, new.refresh_token) is None  # bound to its client

        await provider.revoke_token(await provider.load_access_token(new.access_token))
        assert await provider.load_refresh_token(c, new.refresh_token) is None  # revokes the whole grant

    asyncio.run(go())


def test_tokens_stored_hashed(provider):
    code = _code(provider)
    c = _client()

    async def go():
        tok = await provider.exchange_authorization_code(c, await provider.load_authorization_code(c, code))
        dump = "\n".join(provider.store.conn.iterdump())
        assert tok.access_token not in dump and tok.refresh_token not in dump and code not in dump
        assert PASSWORD not in dump

    asyncio.run(go())


def test_deny_and_lockout(provider):
    async def setup():
        await provider.register_client(_client())
        login = await provider.authorize(_client(), _params())
        return parse_qs(urlparse(login).query)["request"][0]

    rid = asyncio.run(setup())
    for _ in range(5):
        assert provider.complete(rid, "wrong", approve=True) == (None, "Wrong password.")
    redirect, err = provider.complete(rid, PASSWORD, approve=True)
    assert redirect is None and "Too many" in err

    rid = asyncio.run(setup())
    redirect, _ = provider.complete(rid, None, approve=False)
    assert parse_qs(urlparse(redirect).query)["error"] == ["access_denied"]


def test_password_hashing():
    h = hash_password("abc")
    assert verify_password("abc", h) and not verify_password("abd", h)
    with pytest.raises(ValueError):
        OAuthStore(":memory:").set_owner_password("short")
