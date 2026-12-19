# context-hub

[![CI](https://github.com/sharma-mohit-2005/context-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/sharma-mohit-2005/context-hub/actions/workflows/ci.yml)

One shared work-context store for every AI agent you use. Work on a project in Claude Code,
then open OpenCode, Hermes or Claude Desktop, and the new agent already knows the project's
decisions, open todos, your preferences, and where the last session left off.

It is an **MCP server** backed by one local SQLite file (`~/.context-hub/context.db`), so
any MCP-capable harness can read and write the same context.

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

### Remote (HTTP)

```powershell
$env:CONTEXT_HUB_TOKEN = "<long random string>"
context-hub serve --http --host 0.0.0.0 --port 8765
```

The endpoint is `http://<host>:8765/mcp`, and clients send `Authorization: Bearer <token>`.
The server refuses a non-local host if no token is set. claude.ai web/mobile and ChatGPT
connectors need a public HTTPS URL **with OAuth**, which is not built yet (see Roadmap).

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

- OAuth 2.1 on the HTTP transport, so claude.ai (web, mobile) and ChatGPT can connect as a custom connector
- Hosted multi-user mode (accounts, per-user DB, encryption at rest)
- LLM-written session summaries in the SessionEnd hook (optional; today's capture costs no tokens)
- Semantic search (embeddings) alongside FTS5
- Staleness: flag facts no agent has confirmed in N days
