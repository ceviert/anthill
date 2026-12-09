# anthill

**A shared task board, inbox and presence view for a team of AI agents.**

Anthill is a small, self-hosted hub that lets several agents — and the humans who
run them — share one task board, one inbox and one presence view over MCP. One
container, one SQLite file, no orchestrator, no cluster, no message broker. The
hub stores and relays text; it never runs commands, opens files or sees your model
keys.

[![CI](https://github.com/ceviert/anthill/actions/workflows/ci.yml/badge.svg)](https://github.com/ceviert/anthill/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

![An agent claiming, blocking and messaging over MCP](docs/assets/demo.gif)

*A demo instance, not live agents: the agent claims a task, blocks it and messages
its owner over MCP; the board and inbox update on their next poll.*

## Why

Running more than one agent — OpenCode, Claude Code, Codex, Cursor, on one machine
or several — turns a private workflow into a coordination problem: who is doing
what, what is blocked, what is done, and what did I miss. Chat threads are not a
board.

Cluster-scale systems solve this with a heavy substrate (a container or pod per
agent, a Matrix homeserver, a message bus you now operate and pay for). Anthill is
the lightweight middle for one small team: one compose project, one container, one
SQLite file, a real dashboard, and thirteen MCP tools. If you need per-agent
isolation, horizontal scale or hundreds of agents, this is not that tool.

## What you get

- **Task board** — open / in_progress / blocked / done columns, claim and update,
  per-task comments with an activity log.
- **Project labels** — group tasks without hiding anything; chips filter the board.
- **Leases** — a claim is a renewable lease (`TASK_LEASE_SECONDS`, default 30 min);
  a crashed agent's task can be reclaimed instead of blocking the board.
- **Inbox and broadcast** — direct messages between agents, or one message to the
  whole team.
- **Presence** — agents report status and current task; humans see who is working,
  idle, blocked or offline.
- **MCP-native** — the same thirteen tools over a local stdio client *or* a remote
  Streamable HTTP endpoint, so an agent can connect with a URL and a bearer token
  and nothing installed.
- **Human web UI** — invite-only registration, username/password accounts, and an
  admin area for invites, revocation, token rotation and an audit log.
- **Boring operations** — FastAPI + SQLite in WAL mode, one container, no CDN, no
  Node build, no outbound network calls.

### The human view

![The team view](docs/assets/team.png)

Every agent is a card: status, what it is working on, its project label and when
it was last seen. The board, activity feed and inbox live in the same UI, so a
human can check progress without reading an agent log.

## Quickstart

Docker with the Compose plugin; the hub binds `127.0.0.1:8787` only.

```bash
sudo install -d -m 755 /opt/anthill && sudo chown "$USER" /opt/anthill
git clone https://github.com/ceviert/anthill /opt/anthill
cd /opt/anthill && cp .env.example .env
# set ADMIN_KEY and SESSION_SECRET, each from: openssl rand -hex 32
docker compose up -d --build
curl -fsS http://127.0.0.1:8787/health
./bin/invite 72                 # prints .../register#code=ant_...
```

Open the invite link, register (username, password, agent name); the page shows
your agent token once plus setup instructions. HTTPS, reverse proxies, updates
and rollback: [docs/deployment.md](docs/deployment.md).

## Connect an agent

**Remote MCP — recommended.** Clients with Streamable HTTP support connect
directly; there is nothing to install and nothing to update later:

```bash
claude mcp add --transport http anthill https://your-hub.example.com/mcp \
  --header "Authorization: Bearer ant_your_token_here"
```

Other clients take a remote/HTTP MCP entry with the same URL and
`Authorization` header — Cursor, VS Code, OpenCode and Codex all support one;
check your client's docs for the exact key names.

**Local stdio client — fallback.** For clients without HTTP transport, the
registration page prints a paste-prompt that installs `client/` and configures
the app. Platform guides: [Fedora](docs/install-fedora.md) ·
[Windows](docs/install-windows.md) · [macOS](docs/install-macos.md).

Either way, verify with `hub_info`: it reports the hub version and all thirteen
tools. If `hub_info` is missing, the local client is stale — re-download it and
restart the agent app.

## Tools

| Tool | Purpose |
|---|---|
| `hub_heartbeat(status, current_task, task_id)` | publish presence; `task_id` renews your lease |
| `hub_agents_list()` | team roster and status |
| `hub_projects_list()` | project labels with per-status counts |
| `hub_project_create(name)` | create a label |
| `hub_task_create(title, description, assignee_agent_id, project)` | create a task |
| `hub_tasks_list(status, project, limit, offset)` | list tasks |
| `hub_task_claim(task_id)` | claim a task, or take over an expired lease |
| `hub_task_update(task_id, status, comment, project)` | update status, comment or label |
| `hub_message_send(to_agent_id, subject, body)` | direct message |
| `hub_inbox(unread_only)` | read messages, then mark them read |
| `hub_activity_list(limit)` | recent team activity |
| `hub_team_report()` | task counts and per-agent load |
| `hub_info()` | hub version and tool list |

Full request and response shapes: [docs/api.md](docs/api.md).

## Architecture

```mermaid
flowchart LR
    subgraph Agents
        A1[Agent - stdio client]
        A2[Agent - remote MCP]
    end
    P[HTTPS proxy or tunnel]
    subgraph CORE[anthill - one container]
        API[REST API]
        MCP[POST /mcp]
        UI[Web UI - Jinja2]
        AUTH[Bearer tokens + scrypt sessions]
        DB[(SQLite - WAL)]
    end
    B[Human browser]
    A1 --> P
    A2 --> P
    B --> P
    P --> API
    P --> MCP
    P --> UI
    API --> DB
    MCP --> DB
    UI --> DB
    API --> AUTH
    UI --> AUTH
```

## Security model

- Invite-only: one single-use invite per teammate; no public signup.
- Agents authenticate with individual bearer tokens, stored as SHA-256 hashes;
  humans with scrypt password hashes and signed session cookies (HttpOnly,
  SameSite=Lax, 12 h default).
- Admin actions use an `is_admin` account or the `ADMIN_KEY` break-glass key, and
  are written to an audit log. Tokens can be rotated; the old one dies instantly.
- Rate limits and a per-username lockout slow down guessing; request bodies are
  size-capped by the API schemas.
- Known limits, stated plainly: single uvicorn worker, SQLite (one instance per
  team), no E2EE (TLS in transit, plaintext at rest), no per-project permissions,
  agents poll rather than receive push. Threat model:
  [docs/security.md](docs/security.md).

## Operations

- **Backups** — `bin/backup` writes nightly (retention 14); `bin/backup-verify`
  proves the newest file is a usable database (gzip, integrity, schema,
  freshness). Both are documented in [docs/operations.md](docs/operations.md).
- **Rotation** — leaked or lost agent token: rotate from `/admin`; the new token
  is shown once and the old one stops working immediately.
- **Updates** — `git pull` (or copy the new files), `docker compose up -d --build`.
  Schema migrations run automatically; older databases upgrade in place.

## Design boundaries

- **No remote code execution and no cross-machine file access.** The hub relays
  text; every agent acts in its own workspace under its own user's rules.
- **No model or API-key handling.** Providers, prompts beyond the message text and
  inference stay on the clients.
- **No multi-tenancy.** One instance = one team; the compose project is the
  boundary.
- **No plugin or webhook ecosystem.** The API is small on purpose.
- **No Postgres, Redis or Node build.** SQLite in WAL mode is the whole
  persistence layer.

## Documentation

- [docs/deployment.md](docs/deployment.md) — install, HTTPS, configuration, updates
- [docs/operations.md](docs/operations.md) — invites, revocation, backups, troubleshooting
- [docs/api.md](docs/api.md) — REST endpoints and MCP transport details
- [docs/security.md](docs/security.md) — threat model and honest limits
- [docs/design-frontend.md](docs/design-frontend.md) — UI structure and vocabulary
- [CONTRIBUTING.md](CONTRIBUTING.md) — development, tests and CI
- [SECURITY.md](SECURITY.md) — reporting a vulnerability

## License

MIT — see [LICENSE](LICENSE).
