# Contributing

## Layout

```
server/     FastAPI + SQLite app: app.py, templates/, static/, requirements.txt, Dockerfile
client/     Local stdio MCP adapter (server.py, requirements.txt) and an OpenCode config example
deploy/     Reverse-proxy snippets (nginx)
tests/      acceptance.py, ui_smoke.py, auth_smoke.py, mcp_smoke.py, seed_v0.py
bin/        Operator helpers: invite, backup, watchdog
docs/       Install guides, deployment, operations, and the security model
```

The whole service is one container on purpose. Keep it that way unless actual
usage proves it insufficient.

## Running the tests

Acceptance, UI and auth tests run against a local instance, never the public host:

```bash
cp .env.example .env          # then set ADMIN_KEY and SESSION_SECRET
docker compose up -d --build
ADMIN_KEY="$(grep '^ADMIN_KEY=' .env | cut -d= -f2-)" \
  python3 tests/acceptance.py
ANTHILL_DOCKER=docker ADMIN_KEY="$ADMIN_KEY" python3 tests/ui_smoke.py
ANTHILL_DOCKER=docker ADMIN_KEY="$ADMIN_KEY" python3 tests/auth_smoke.py
```

`tests/auth_smoke.py` needs room in the per-client login budget: it spends ~20
login-bucket requests inside one minute on purpose (lockout, reset and /settings
checks, which share the `/login` budget). The default `LOGIN_RATE_PER_MIN=30` is
just enough; raise it to 60 if you run it right after the other suites, and run it
last — it locks one account for 60 s. CI sets `LOGIN_RATE_PER_MIN=60` and
`REGISTER_RATE_PER_MIN=30` (the three suites then share one per-IP bucket each)
and pauses 10 s between the suites.

CI runs `tests/acceptance.py`, `tests/ui_smoke.py` and `tests/auth_smoke.py` in
that order against a freshly built container on every push and pull request (job
`integration` in `.github/workflows/ci.yml`): it writes a throwaway `.env`, starts
the stack, waits for `/health`, runs the three suites, and tears the stack down
with `docker compose down -v`.

A second job, `upgrade`, proves the production upgrade path: `tests/seed_v0.py`
parses the frozen v0 `SCHEMA` out of `server/app.py` (no second copy to drift),
writes a database with `PRAGMA user_version=0` and one user/agent/invite row,
installs it into the compose volume before the stack starts, and then asserts
inside the container that `user_version` reached the latest migration, the new
columns exist, and the legacy rows survived untouched.

`tests/acceptance.py` seeds an expired invite with `docker exec`, which requires
the container name `anthill-hub` (fixed in `docker-compose.yml`); override it with
`ANTHILL_CONTAINER` when the container is named differently, and set
`ANTHILL_DOCKER=docker` on a machine where docker needs no sudo.

Acceptance and UI suites remove what they create on exit: every agent they
registered is revoked. Purging the tasks, task_events, and messages rows they
wrote is opt-in because it touches the whole database:

```bash
ANTHILL_CLEANUP=1 ADMIN_KEY=... python3 tests/acceptance.py
```

Set `ANTHILL_CLEANUP=1` only against a database you own (a local or CI stack),
never against a hub other people use. Without it the suite leaves those rows
behind and says so in its final `cleanup:` line. `tests/ui_smoke.py` also expects
the server started with `SESSION_HTTPS_ONLY=0` so the Secure cookie is accepted
over plain HTTP. `tests/auth_smoke.py` writes throwaway users, agents and invites
by design (it exercises registration, claim, lockout and password reset), so run
it against a disposable stack; CI tears the volume down afterwards.

The MCP-level smoke test speaks JSON-RPC to `client/server.py`, so it needs the
client dependencies in a venv (`python -m venv .venv && .venv/bin/pip install -r
client/requirements.txt`) and a real agent token:

```bash
ANTHILL_URL=http://127.0.0.1:8787 ANTHILL_TOKEN_FILE=/path/to/token \
  .venv/bin/python tests/mcp_smoke.py
```

CI covers syntax, compose validity, template compilation, all three HTTP suites
and the v0→latest upgrade, always against a disposable container; it never
touches a deployed hub.

## Style

- Write explicit, readable code. Prefer a named variable and a plain loop over a
  clever one-liner; add a comment where the reason is not obvious.
- SQLite access stays synchronous and inside the app; no new services, queues, or
  JavaScript build steps without discussing the cost first.
- Keep the dependency set small. New runtime dependencies need a reason in the PR.
- Do not log tokens, invite codes, admin keys, or message bodies.
- Comments and docs in English; no emojis.

## Pull requests

- Tests pass locally; state which suites you ran and any that you skipped.
- No secrets, real tokens, or personal data in code, fixtures, or screenshots.
- Update the docs when behavior changes: `README.md`, `docs/`, and
  `docs/security.md` for anything touching auth, transport, or limits.
- Small, focused commits. Explain what changed and what remains unverified.
