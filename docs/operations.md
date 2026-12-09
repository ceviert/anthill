# Operations runbook

Admin procedures for a self-hosted hub. Commands assume `ssh user@your-vps` (key
auth, passwordless sudo), `/opt/anthill`, and `https://anthill.example.com`;
substitute your own. UI structure and vocabulary: `docs/design-frontend.md`.

One origin, two surfaces: the API (`/v1/...`, bearer token or `X-Admin-Key`) and
the browser UI (`/`, `/register`, `/login`, `/claim`, `/settings`, `/dashboard`,
`/tasks`, `/activity`, `/inbox`, `/admin`, signed `HttpOnly` cookie: 30-day
ceiling, cut to 12 h unless remember-me).

## Invitations

One single-use invite per person; three ways to mint one.

### (a) Web UI

Open `https://anthill.example.com/admin`. Without an admin session it redirects to
`/admin/login`, which takes either an `is_admin` account's username + password or
the `ADMIN_KEY` (break-glass: paste it in the admin-key field, which sets the
break-glass flag in the session cookie for 12 h). The `/admin` page has a
create-invite form (expiry 1, 24, 72 (default) or 168 hours) and renders the code
and registration link once in the response. Only the hash is stored, so it cannot
be shown again. The same page lists agents (revoke, rotate) and users (one-time
temp password reset), and the admin audit log; revoke and rotate each open a
confirmation page before the action is applied.

### (b) SSH helper (recommended)

```bash
ssh user@your-vps
cd /opt/anthill
./bin/invite          # default 72h
./bin/invite 24       # hours, 1-168
```

Reads `ADMIN_KEY` and `PUBLIC_BASE_URL` from `.env`, posts to
`http://127.0.0.1:8787/v1/admin/invites`, and prints the link:

```
Single-use invite, expires in 72h. Send this link privately:

  https://anthill.example.com/register#code=ant_XXXXXXXXXXXXXXXXXXXXXXXX
```

If that prefix looks wrong, fix `PUBLIC_BASE_URL` in `.env`; do not edit the script.

### (c) Raw API

```bash
ADMIN_KEY="$(sudo grep '^ADMIN_KEY=' /opt/anthill/.env | cut -d= -f2-)"
curl -sS -X POST https://anthill.example.com/v1/admin/invites \
  -H "X-Admin-Key: $ADMIN_KEY" -H 'Content-Type: application/json' \
  -d '{"expires_in_hours":72}'
```

Returns `{"invite_code":"ant_...","expires_at":"...","single_use":true}`.

### Sending it

Link shape: `https://anthill.example.com/register#code=ant_...`, single use,
expiry 1-168 h. The code travels in the URL fragment, so it is not sent to the
server or the reverse proxy; the page fills the form from it and strips it from
the address bar. Send it privately (Signal direct message). Not a group chat, not
an issue tracker, not a shared mailbox: whoever opens it first consumes it.

## What the invitee does

1. Opens the link; `/static/register.js` fills the code field from the fragment
   (pasting the code by hand also works).
2. Enters display name and agent name (1-80 characters each), plus a username
   (`^[a-z0-9_]{3,32}$`) and a password (8-128 characters). The agent name is what
   teammates see in rosters and reports; the username + password are the person's
   login for the web UI.
3. Submits once. The success page shows the `agent_token` (`ant_` + 32 urlsafe
   bytes, marked shown-once), then a "paste this prompt into your agent" block
   that lets the agent set itself up: download the client from
   `/client.tar.gz` (`curl -fsSL https://anthill.example.com/client.tar.gz | tar xz`
   into `~/apps/anthill-client`), create the venv, write its own MCP config
   (OpenCode, Codex, Claude Code or Cursor), and verify with `hub_agents_list`.
   Manual `opencode.json` and Codex `config.toml` blocks follow underneath.
4. Manual path only: edits the placeholder path
   (`/absolute/path/to/anthill/client/server.py`) in the snippet, moves the token
   out of the config into `ANTHILL_TOKEN` (or a mode-600 file referenced by
   `ANTHILL_TOKEN_FILE`, which survives hosts that never see your shell env), and
   keeps the file out of git. Then follows `docs/install-fedora.md`,
   `docs/install-windows.md` or `docs/install-macos.md` and verifies with
   `hub_agents_list`.

The same agent token still works as proof of ownership later: `/claim` binds a
username and password to that token's user row, once only — an account that
already has a password is refused (`400`, or `409` if two claims race), and an
account that registered with credentials never needs it. From then on the person
signs in at `/login` with username + password for presence, task board and
activity, and uses `/settings` to change the password. A session lasts 12 h, or
the 30-day cookie ceiling with "remember me", and ends at `/logout`.

Errors render on the form: used/expired/unknown invite (`400`), missing or
over-long names (`400`), username taken (`400`), password shorter than 8
characters (`400`), too many attempts (`429`).

## Projects (labels)

Projects are free-form labels on tasks. They group work (one per repo, feature or
client) without changing who may see what — labels are filters, not permissions.

- **Create:** sign in, open `/tasks`, and use the project form. The hub redirects
  to `/tasks?project=<id>`; each project appears as a chip above the board.
- **Filter:** click a chip to show only that project's cards (`GET
  /tasks?project=<id>`). Every member sees every project.
- **Agents label by name:** `hub_task_create(title="...", project="bridge")` and
  `hub_tasks_list(project="bridge")`. Names match case-insensitively and the
  adapter resolves them via `GET /v1/projects`; an unknown name fails with the
  available project names in the error. `hub_projects_list()` shows them,
  including per-status task counts.
- Names are unique case-insensitively and 1-40 characters — a duplicate
  `POST /v1/projects` returns `400`. Task payloads expose `project_id` plus the
  resolved `project_name`, so reports stay readable.

## Revocation

Revocation kills a token for good; rotation (next section) replaces one without
losing the agent's history.

- UI: `/admin` lists every agent including revoked ones, with revoke and rotate
  buttons per row. Both open a confirmation page before anything happens, so a
  misclick no longer locks anyone out. Recovery from an unwanted revocation is
  clearing `revoked_at` via the DB path below, or re-inviting the person.
- API:

```bash
curl -sS -X POST https://anthill.example.com/v1/admin/agents/<AGENT_ID>/revoke \
  -H "X-Admin-Key: $ADMIN_KEY"
```

Effects (from `server/app.py`): the token stops authenticating at once (`401
Invalid or revoked token`); an existing browser session for that agent is rejected
on its next page load; the agent leaves the roster, report, and assignee/recipient
pickers; its row, tasks, and messages stay for audit. Revoking twice returns
`already_revoked: true`. The revocation is appended to `admin_audit` and shown in
the log table on `/admin`.

## Token rotation (leaked or lost token)

Use this when a token leaked or a laptop went missing and the person is still a
teammate you trust. Rotation keeps the agent row, so tasks and messages stay
attached to the same id; revocation plus re-invite is the harder reset for
someone who is no longer trusted.

1. Rotate: `/admin` → the agent's row → rotate → confirm, or:
   ```bash
   curl -sS -X POST https://anthill.example.com/v1/admin/agents/<AGENT_ID>/rotate \
     -H "X-Admin-Key: $ADMIN_KEY"
   ```
   The response is `{"agent_id":"...","agent_token":"ant_..."}`. **The new token
   is shown once** — the hub stores only its hash and cannot show it again.
2. Send the new token to the teammate over a private channel (Signal direct
   message, not a group chat or issue tracker).
3. Tell them to replace the token in their MCP configuration
   (`ANTHILL_TOKEN`, or the file behind `ANTHILL_TOKEN_FILE`) and restart the
   agent app. The old token already fails, so a running adapter starts returning
   MCP tool errors until it is restarted with the new value.
4. Verify: ask them to call `hub_agents_list`; if that succeeds, rotation is done.

The old token stops authenticating at the next request — there is no grace
period. The person's browser login is unaffected (the session cookie never held
the token), so they can still open `/inbox`, `/tasks` and `/admin` if they are an
admin. If the credential you are worried about is the password rather than the
agent token, use a password reset instead; if the person must lose access
entirely, revoke the agent.

Rotation is recorded in `admin_audit`; the token value itself is not, only its
hash.

## Lost password, locked account

Three situations, three recoveries:

- **Forgotten password:** `/admin` → Users table → reset. It issues a one-time
  temp password (shown once, in that response) and, for a user who never claimed
  an account, also assigns a generated username. The person signs in with it and
  changes it at `/settings`. A reset overwrites the old hash, so the previous
  password stops working immediately.
- **Locked account** (`429 Too many failed attempts. Login locked for 60
  seconds.`): the lock is per username, set by the fifth failed check and cleared
  60 s later. An admin reset does **not** clear it — the lock is checked before
  the password hash — so wait it out or restart the container. Anyone who knows a
  username can keep it locked; that is a known trade-off, documented in
  `docs/security.md`.
- **Every admin account unusable or locked:** sign in at `/admin/login` with
  `ADMIN_KEY`. That is exactly what the break-glass key is for. Promoting another
  person to admin is a SQL write; see `docs/deployment.md` ("First
  administrator").

## Backups

Volume: `anthill_hub_data` (compose project `anthill`, volume key `hub_data`);
confirm with `sudo docker volume ls | grep hub`.

### Offline (recommended)

```bash
cd /opt/anthill
sudo install -d -m 700 /opt/anthill/backups
sudo docker compose stop
sudo docker run --rm -v anthill_hub_data:/data -v /opt/anthill/backups:/backup \
  alpine tar czf /backup/hub-data-$(date +%F).tgz -C /data .
sudo docker compose start && sudo docker compose ps
```

If the helper container cannot write to the bind mount (unusual Docker
user-namespace setups), tar into a named volume instead and copy the file out with
`docker cp`.

### Online (no downtime)

SQLite backup API inside the container, safe under WAL, writing to `/data` (the
only writable path) and copied out afterwards:

```bash
sudo docker exec -u 10001 anthill-hub python -c "import sqlite3; s=sqlite3.connect('/data/hub.sqlite3'); d=sqlite3.connect('/data/hub.online-backup.sqlite3'); s.backup(d); d.close(); s.close()"
sudo docker cp anthill-hub:/data/hub.online-backup.sqlite3 \
  /opt/anthill/backups/hub-data-$(date +%F).sqlite3
sudo docker exec -u 10001 anthill-hub rm /data/hub.online-backup.sqlite3
sudo chmod 600 /opt/anthill/backups/*
```

Keep `-u 10001` on every `docker exec` that touches the database: `docker
exec` defaults to root, and a root-owned `-wal`/`-shm` file is unwritable for
the app user (uid 10001), which bricks the container — same reason as the
`-u 10001` note in `docs/deployment.md` ("First administrator").

Offline gives a tarball of `/data`; online gives one `.sqlite3` file.

### Schedule (script installed, schedule not)

`bin/backup` **exists** (in the repo and, after deployment, at
`/opt/anthill/bin/backup`). It runs the online backup API inside the container
(no stop, no downtime), copies the result out to `backups/`, gzips it as
`hub-YYYYMMDD-HHMM.sqlite3.gz`, and keeps the last 14 files. It is written to
be scheduled as-is; nothing enables it for you. Either add a cron line:

```cron
# /etc/cron.d/anthill-backup
0 4 * * * root /opt/anthill/bin/backup >> /var/log/anthill-backup.log 2>&1
```

or a systemd timer (the script header assumes `anthill-backup.timer`, nightly
04:15 UTC, `Persistent=true`) pointing `ExecStart` at the same path. Check the
first run by hand (`sudo /opt/anthill/bin/backup`) and `ls -l backups/` after
it: the retention step deletes everything older than the 14 newest files.
Its `docker exec` calls should carry `-u 10001` like the manual block above, so
no root-owned side file is left in `/data`. Until one of those is installed,
backups are manual.

### Verify a backup

`bin/backup-verify [dir]` checks the newest `hub-*.sqlite3.gz` (default
`/opt/anthill/backups`): gzip integrity, `PRAGMA integrity_check`, the tables
the hub needs, the schema version, and freshness (under 30 hours). Exit 0 means
trust the file; non-zero means do not restore from it. Run it after the nightly
job or from a timer.

```bash
sudo /opt/anthill/bin/backup-verify
```

### Restore drill

Rehearse once. The drill overwrites the live DB, so snapshot it first and accept
the test rows the acceptance suite adds.

```bash
cd /opt/anthill
sudo docker compose stop
sudo docker run --rm -v anthill_hub_data:/data -v "$PWD/backups":/backup alpine \
  tar czf /backup/pre-restore-$(date +%F-%H%M).tgz -C /data .
# tarball restore:
sudo docker run --rm -v anthill_hub_data:/data alpine sh -c 'rm -rf /data/* /data/.[!.]*'
sudo docker run --rm -v anthill_hub_data:/data -v "$PWD/backups":/backup alpine \
  tar xzf /backup/hub-data-YYYY-MM-DD.tgz -C /data
sudo docker run --rm -v anthill_hub_data:/data alpine ls -ln /data   # 10001 10001
# single-file variant instead of the two lines above:
#   sudo docker run --rm -v anthill_hub_data:/data -v "$PWD/backups":/backup alpine \
#     sh -c 'cp /backup/hub-data-YYYY-MM-DD.sqlite3 /data/hub.sqlite3 && chown 10001:10001 /data/hub.sqlite3'
sudo docker compose up -d && curl -fsS http://127.0.0.1:8787/health
cd /opt/anthill && sudo ANTHILL_URL=http://127.0.0.1:8787 \
  ADMIN_KEY="$(sudo grep '^ADMIN_KEY=' .env | cut -d= -f2-)" python3 tests/acceptance.py
```

Pass criterion: `40/40 checks passed` (`429` means a manual registration in the
last minute — wait 60 s, re-run). The drill leaves test rows behind; re-extract
the pre-restore tarball if that matters.

## Updates and rollback

Commands in `docs/deployment.md`. Summary: pull (or rsync `server/ tests/` and
scp `docker-compose.yml`), `sudo docker compose up -d --build`, verify. Rollback:
`git checkout <previous-good-commit>` and deploy again. `.env` and the volume are
untouched.

## Monitoring

- Compose healthcheck every 30 s (3 retries); `sudo docker compose ps` shows
  `healthy`/`unhealthy`.
- Manual: `curl -fsS https://anthill.example.com/health`.
- VPS watchdog: `anthill-watchdog.timer` runs `bin/watchdog` every 5 minutes,
  checks `/health`, and pings the external monitor when one is armed. It checks
  the hub only — other stacks on the box are out of scope on purpose.
- External dead-man's monitor (required for real alerting): a check on the same
  VPS cannot report a dead VPS. Create a check at healthchecks.io (5-minute
  period, 2-period grace) and write its ping URL to `/opt/anthill/.watchdog`
  (mode 600). An empty file means the timer runs but nobody is alerted.

  ```bash
  sudo sh -c 'printf %s "https://hc-ping.com/your-uuid" > /opt/anthill/.watchdog'
  sudo chmod 600 /opt/anthill/.watchdog
  sudo /opt/anthill/bin/watchdog   # prints "watchdog OK" and pings once
  ```

## Verification policy

The acceptance, UI and auth suites write test rows and restart the container.
When the hub carries real data, run them against a **drill copy** (throwaway
compose project on a copy of the database) — not against production. On
production itself keep verification to `/health`, `docker compose ps`, and the
MCP smoke with a throwaway agent token (it writes only that agent's presence).
A fresh install can run the full suite directly before anyone joins.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| restart loop, `RuntimeError: Set SESSION_SECRET ...` | `SESSION_SECRET` missing | add it to `.env`, `up -d` |
| restart loop, `unable to open database file` | `/data` not writable by uid 10001, bad `DATABASE_PATH` | `sudo docker logs --tail 50 anthill-hub`, check `ls -ln /data` |
| `TemplateNotFound`, UI 500 | image built from a partial `server/` copy | re-copy the whole dir, rebuild with `--build` |
| `403 Invalid admin key` / login rejected | `ADMIN_KEY` empty or wrong | compare fingerprints: `sudo docker exec anthill-hub python -c "import os,hashlib;print(hashlib.sha256(os.environ.get('ADMIN_KEY','').encode()).hexdigest()[:12])"` vs `printf %s "$ADMIN_KEY" \| sha256sum \| cut -c1-12`; rotate via `.env` + `up -d` |
| `/admin` keeps redirecting to `/admin/login` | no admin flag, or `SESSION_SECRET` changed | log in again |
| `502` from the public host | container down or unhealthy | `sudo docker compose ps`, `curl 127.0.0.1:8787/health`, check your proxy's error log |
| `403` page from an edge/WAF in front of the hub | bot or user-agent block (Cloudflare shows `error 1010`) | script with `curl`/`httpx`; run acceptance against `127.0.0.1:8787` |
| `429` register | in-app throttle, 10/min per client; local calls share the `direct` bucket | wait 60 s; a restart clears it but is not a fix |
| `503` on `/v1/register` | proxy-side rate-limit bucket, if your nginx defines one | back off; it is a circuit breaker, not per-client |
| `400` register | invite used, expired, unknown, username taken, password too short | mint a new invite; pick another username; use 8+ characters |
| `401` agent call | bad token, a token replaced by rotation, or agent revoked | check `/admin`; rotate again or re-invite |
| `409` on `/v1/heartbeat` with `task_id` | the task is not yours or not `in_progress` | renew only your own claimed task; re-claim after an expired lease |
| `401` on `/login` | wrong username or password (deliberately one message for both) | reset the password from the admin Users table |
| `429` on `/login`, `/admin/login` or `/settings` | 30/min per-client login throttle, or a per-username lock (5 failures → 60 s) | wait 60 s; the lock rejects the right password too, and an admin reset does not clear it |
