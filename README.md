# context-hub

[![CI](https://github.com/sharma-mohit-2005/context-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/sharma-mohit-2005/context-hub/actions/workflows/ci.yml)

One shared work-context store for every AI agent you use. Work on a project in Claude Code,
then open OpenCode, Hermes or Claude Desktop, and the new agent already knows the project's
decisions, open todos, your preferences, and where the last session left off.

It is an **MCP server** backed by one SQLite file, so any MCP-capable harness can read and
write the same context. Run it locally (`~/.context-hub/context.db`), or
[deploy it](#deploy-flyio--cloudflare-r2) so your phone, claude.ai and ChatGPT share it too.

```
 Claude Code ─┐                     ┌─ workspaces  (projects + ongoing tasks: job-hunting, email…)
 OpenCode ────┤                     ├─ entries     decision | fact | preference | todo | progress | note | session
 Hermes ──────┼── MCP ── context-hub┤
 Claude app ──┤   (stdio / HTTP)    ├─ folder → workspace mapping (agents resolve from cwd)
 ChatGPT ─────┘                     └─ "_me": facts/preferences about you, shown everywhere
```

## Install

```bash
git clone https://github.com/sharma-mohit-2005/context-hub && cd context-hub
uv tool install -e .
context-hub --help
```

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

## Use it

```powershell
cd D:\path\to\my-project
context-hub init my-project -d "What this project is"     # map this folder to a workspace
context-hub init job-hunting --kind task --no-path         # a task that is not a folder
context-hub add preference "Reply in Hinglish, keep it short" -w _me
context-hub add decision "Postgres over Mongo: we need joins"
context-hub get                                            # the briefing agents see
```

Other commands: `ls`, `search "<words>"`, `done <id>` (or `done <id> --superseded`).

## MCP tools

| Tool | What it does |
|---|---|
| `get_context(workspace? / path?)` | Markdown briefing: your preferences, facts, decisions, open todos, recent progress, last sessions |
| `list_workspaces()` | All projects/tasks, most recent first |
| `create_workspace(slug, kind, description, path?)` | Create, or map another folder to an existing one |
| `add_entry(workspace, type, content)` | Save one decision/fact/preference/todo/progress/note |
| `update_entry(id, status?, content?)` | Close a todo (`done`) or retire a stale fact (`superseded`) |
| `log_session(workspace, summary, decisions, todos, done_todo_ids)` | End-of-session handoff in one call |
| `search_context(query, workspace?)` | Full-text search over everything |

Also a `resume` prompt and a `context://{workspace}` resource. Set `CONTEXT_HUB_SOURCE` per
harness so every entry records which tool wrote it.

## Connect your harnesses

### Claude Code (MCP + automatic hooks)

```powershell
claude mcp add --scope user context-hub -e CONTEXT_HUB_SOURCE=claude-code -- context-hub serve
```

Add the hooks to `~/.claude/settings.json`. At session start the briefing is injected
automatically. At session end a short capture (first request and last reply) is saved.
Both only fire in folders mapped with `context-hub init`.

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "context-hub hook session-start" }] }],
    "SessionEnd":   [{ "hooks": [{ "type": "command", "command": "context-hub hook session-end" }] }]
  }
}
```

### OpenCode

`~/.config/opencode/opencode.json` (or `opencode.json` in a project):

```json
{
  "mcp": {
    "context-hub": {
      "type": "local",
      "command": ["context-hub", "serve"],
      "environment": { "CONTEXT_HUB_SOURCE": "opencode" },
      "enabled": true
    }
  }
}
```

### Hermes / any stdio MCP client

Command `context-hub`, args `["serve"]`, env `CONTEXT_HUB_SOURCE=hermes`. For Hermes Agent
that goes under `mcp_servers` in `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  context-hub:
    command: context-hub
    args: [serve]
    env:
      CONTEXT_HUB_SOURCE: hermes
```

### Claude Desktop

`%APPDATA%\Claude\claude_desktop_config.json`:

```json
{ "mcpServers": { "context-hub": { "command": "context-hub", "args": ["serve"],
  "env": { "CONTEXT_HUB_SOURCE": "claude-desktop" } } } }
```

### claude.ai (web, mobile) and ChatGPT: remote with OAuth

These apps connect from their own servers, so context-hub needs a public HTTPS URL. Run it
behind a tunnel (or on a small VM), and it acts as its own OAuth 2.1 authorization server.

```
claude.ai ──HTTPS──> tunnel ──> context-hub :8765
   1. registers itself         (POST /register, RFC 7591 dynamic client registration)
   2. sends you to /authorize  -> context-hub's consent page: owner password + Allow
   3. gets a one-time code     -> /token with PKCE (S256) -> access token (1 h) + refresh token (30 d)
```

1. Set the owner password, which you type on the consent page each time you connect an app:

   ```powershell
   context-hub set-password
   ```

2. Get a public HTTPS URL that forwards to `http://127.0.0.1:8765`. For example, with a
   [Cloudflare named tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
   or `tailscale funnel 8765`. Quick tunnels (`cloudflared tunnel --url http://127.0.0.1:8765`)
   work too, but their URL changes on every run, and every connected app then has to reconnect.

3. Start the server with that URL:

   ```powershell
   context-hub serve --http --port 8765 --public-url https://ctx.example.com
   ```

4. Add `https://ctx.example.com/mcp` as a custom connector. In Claude that's
   Settings → Connectors → Add custom connector; in ChatGPT, add an MCP connector in
   developer mode. The consent page opens. Enter the owner password and click Allow.

Manage connected apps:

```powershell
context-hub clients              # list connected apps
context-hub revoke <client_id>   # sign one out
context-hub set-password         # new password; signs every app out
```

**Security model:** single owner. Codes, access tokens and refresh tokens are stored only as
SHA-256 hashes, and the password as a salted scrypt hash. Auth codes are single-use and expire
after 5 min. Refresh tokens rotate on every use, and a refresh token works only for the
client it was issued to. Five wrong passwords lock the consent page for 15 min. The consent
page shows the host the app will return to, and it can't be framed (clickjacking).

### Remote with a static token (scripts, other harnesses)

```powershell
$env:CONTEXT_HUB_TOKEN = "<long random string>"
context-hub serve --http --host 0.0.0.0 --port 8765
```

Clients send `Authorization: Bearer <token>` to `http://<host>:8765/mcp`. The server refuses a
non-local host with neither a token nor `--public-url`. With `--public-url`, the static token
is accepted alongside OAuth.

## Deploy (Fly.io + Cloudflare R2)

One always-on server that every device and app shares, at $0 a month on Fly's Free plan
(a card is required to unlock its monthly allowance; this server uses about half of it).

```
 laptop: Claude Code / OpenCode / Hermes ─ stdio ─> context-hub serve ─┐   CONTEXT_HUB_URL +
         hooks, CLI ───────────────────────────────────────────────────┤   CONTEXT_HUB_TOKEN
 claude.ai (web, mobile), ChatGPT ──────────────── OAuth ──────────────┤
                                                                       ▼
                         Fly.io machine (suspends when idle, resumes in < 1 s)
                         context-hub  +  SQLite on a 1 GB volume
                                │  Litestream: every change within ~1 s
                                ▼
                         Cloudflare R2 bucket (restored from on boot)
```

**Run the wizard.** It walks you through every step only you can do: Fly login,
R2 bucket and token, owner password, copying your laptop's context into R2, deploying,
pointing your tools at the server, and adding the claude.ai connector.

```bash
bash deploy/setup-fly.sh
```

It saves non-secret values and the R2 keys/access token to `.env` (git-ignored) so you can
re-run it; the owner password is stored only as a Fly secret.

**How the pieces fit**

- `Dockerfile`: Python + context-hub + [Litestream](https://litestream.io).
  [`deploy/entrypoint.sh`](deploy/entrypoint.sh) restores the DB from the bucket when the disk is
  empty, then runs the server under Litestream. A lost machine or volume loses at most ~1 s of writes.
- `fly.toml`: one machine (SQLite has one writer), auto-suspend, `/health` check, volume on `/data`.
- With `CONTEXT_HUB_URL` set, `context-hub serve` becomes a local proxy to the server, so
  harness configs don't change. The hooks and CLI also use the server instead of the local file.
  Unset it to go back to local.
- `docker run ... seed` copies an existing local DB into the bucket once; it refuses to
  overwrite a bucket that already holds data (`seed --force` to replace it).

**Check it end to end** (needs Docker; uses a local S3 server instead of R2):

```bash
docker build -t context-hub:dev . && bash deploy/test-restore.sh
```

It deletes a running container and checks that a fresh one restores everything from the
bucket. Then it seeds a laptop DB and serves it.

## Tell agents without hooks to use it

Harnesses without session hooks (OpenCode, Hermes) need one instruction. Put this in a global
`AGENTS.md` or system prompt:

```md
## Shared context
You have the `context-hub` MCP server. At the start of every task call
`get_context(path=<your working directory>)` and follow the decisions and preferences in it.
Record lasting decisions/facts with `add_entry`; before finishing call `log_session` with a short
summary, new todos, and the ids of todos you closed. Never store secrets.
```

## Develop

```powershell
uv sync
uv run pytest
```

## Roadmap

- ~~OAuth 2.1 on the HTTP transport, so claude.ai (web, mobile) and ChatGPT can connect~~ (done)
- ~~One-command deploy (Dockerfile, Litestream to R2, Fly.io)~~ (done)
- Hosted multi-user mode (accounts, per-user DB, encryption at rest)
- LLM-written session summaries in the SessionEnd hook (optional; today's capture costs no tokens)
- Semantic search (embeddings) alongside FTS5
- Staleness: flag facts no agent has confirmed in N days
