"""Anthill — agent hub (REST core).

Invite-only multi-agent coordination service. Agents authenticate with
individual bearer tokens; admin actions require X-Admin-Key. Humans sign in
to the browser UI with a username + password (scrypt, stdlib only) that is
attached to their user row; the admin key stays as break-glass. SQLite is the
only store — single container, single worker, WAL mode.

Schema history lives in MIGRATIONS: SCHEMA is the frozen v0 baseline
(CREATE TABLE IF NOT EXISTS) and every later change is a versioned,
transactional migration driven by PRAGMA user_version. init_db() always runs
both, so a fresh install and an upgraded install take the same code path.

Concurrency notes (the two places where races matter):
- invite redemption and task claiming run inside BEGIN IMMEDIATE
  transactions, so the SELECT already sees a consistent, serialised view
  and is what rejects a double-redemption / double-claim. The guarded
  UPDATEs (re-checked in the WHERE clause) and their rowcount checks stay
  as a backstop in case that locking assumption ever changes.
"""
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import tarfile
import time as _time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Body, Depends, FastAPI, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

DB = os.getenv("DATABASE_PATH", "/data/hub.sqlite3")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
# Signs the browser session cookie. Unlike ADMIN_KEY there is no "empty is
# fine" mode: a predictable session key would let anyone mint an agent (or
# admin) session, so refuse to start.
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
if not SESSION_SECRET:
    raise RuntimeError("Set SESSION_SECRET to a long random value before starting the hub")
# The public deployment terminates TLS at the proxy; the cookie is marked
# Secure there. Plain-HTTP local runs (tests, curl on 127.0.0.1) set
# SESSION_HTTPS_ONLY=0 so the browser/cookiejar will still send it.
SESSION_HTTPS_ONLY = os.getenv("SESSION_HTTPS_ONLY", "1").strip().lower() not in (
    "0", "false", "no", "off")
# Public URL used in generated config snippets and invite links. For a local
# trial this default is fine; in production set it to your https:// domain.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8787").rstrip("/")
# An agent that has not sent anything (heartbeat or authed request) for
# this long is reported as offline, regardless of its self-reported status.
OFFLINE_AFTER_SECONDS = int(os.getenv("OFFLINE_AFTER_SECONDS", "300"))
# How long a claim keeps a task reserved to its assignee. After this window
# another agent may take the task over, so a crashed agent cannot deadlock
# the board. 60s is the floor: shorter leases would make every slow LLM turn
# look like a crash.
TASK_LEASE_SECONDS = max(60, int(os.getenv("TASK_LEASE_SECONDS", "1800")))


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db(immediate: bool = False):
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    if immediate:
        con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS invites(
  id TEXT PRIMARY KEY, code_hash TEXT UNIQUE NOT NULL,
  expires_at TEXT NOT NULL, used_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, display_name TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents(
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
  name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
  status TEXT NOT NULL DEFAULT 'idle', current_task TEXT,
  last_seen TEXT, created_at TEXT NOT NULL, revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
  status TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES agents(id),
  assignee TEXT REFERENCES agents(id), created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, comment TEXT
);
CREATE TABLE IF NOT EXISTS task_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  agent_id TEXT NOT NULL REFERENCES agents(id),
  kind TEXT NOT NULL,           -- created | claimed | status | comment
  detail TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, sender TEXT NOT NULL REFERENCES agents(id),
  recipient TEXT NOT NULL REFERENCES agents(id), subject TEXT NOT NULL,
  body TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient, read_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, id);
"""

# SCHEMA above is the FROZEN v0 baseline and must never change again: it is
# what an install created before versioning existed already has. Every later
# schema change is a numbered migration. Versions must be strictly
# increasing; each migration runs in its own transaction together with the
# PRAGMA user_version bump, so a failure leaves the DB at the previous
# version instead of half-migrated.
#
# A fresh install starts at user_version=0 and replays the whole history, so
# it ends on exactly the same schema as an upgraded install.
MIGRATIONS: list[tuple[int, list[str]]] = [
    # 1: marker only. Exists so the runner has a real no-op step to exercise.
    (1, []),
    # 2: human login (username/password, admin role) and the projects table.
    (2, [
        "ALTER TABLE users ADD COLUMN username TEXT",
        "ALTER TABLE users ADD COLUMN password_hash TEXT",
        "ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0",
        # Partial index: legacy rows (and never-claimed accounts) stay NULL.
        "CREATE UNIQUE INDEX idx_users_username ON users(username) "
        "WHERE username IS NOT NULL",
        "CREATE TABLE projects("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)",
        "ALTER TABLE tasks ADD COLUMN project_id TEXT REFERENCES projects(id)",
    ]),
    # 3: task leases (expiry for in_progress claims) and the admin audit log.
    (3, [
        "ALTER TABLE tasks ADD COLUMN lease_expires_at TEXT",
        "CREATE TABLE IF NOT EXISTS admin_audit("
        "id TEXT PRIMARY KEY, actor TEXT NOT NULL DEFAULT '', "
        "action TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', "
        "detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)",
    ]),
]
LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0] if MIGRATIONS else 0


def _run_migrations(con: sqlite3.Connection) -> None:
    """Apply every migration newer than PRAGMA user_version, one transaction
    each. The connection must be in autocommit mode (isolation_level=None) so
    BEGIN/COMMIT are explicit here."""
    current = con.execute("PRAGMA user_version").fetchone()[0]
    if current > LATEST_SCHEMA_VERSION:
        # A newer build already wrote this DB; guessing is worse than failing.
        raise RuntimeError(
            f"Database schema version {current} is newer than this build "
            f"supports ({LATEST_SCHEMA_VERSION}); upgrade the application")
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        con.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                con.execute(statement)
            # Version is an int from MIGRATIONS, never user input; PRAGMA
            # does not accept bound parameters.
            con.execute(f"PRAGMA user_version={int(version)}")
            con.execute("COMMIT")
        except Exception:
            # BEGIN IMMEDIATE can itself fail (lock contention), leaving no
            # transaction to roll back. A failing ROLLBACK there would raise
            # "cannot rollback - no transaction is active" and mask the real
            # error, so ignore rollback failures and re-raise the original.
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        current = version
    final = con.execute("PRAGMA user_version").fetchone()[0]
    if final != LATEST_SCHEMA_VERSION:
        raise RuntimeError(
            f"Migration self-check failed: user_version={final}, "
            f"expected {LATEST_SCHEMA_VERSION}")


def init_db():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executescript(SCHEMA)  # no-op on an existing install
        _run_migrations(con)
    finally:
        con.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Anthill — agent hub", version="0.1.0", lifespan=lifespan)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
# Asset cache-busting: hash the static files at startup so every deploy
# produces fresh URLs and no browser/edge can serve a stale stylesheet.
_static_hash = hashlib.md5()
for _asset in ("app.css", "htmx.min.js", "copy.js", "register.js"):
    _p = os.path.join(BASE_DIR, "static", _asset)
    if os.path.exists(_p):
        with open(_p, "rb") as _f:
            _static_hash.update(_f.read())
templates.env.globals["static_v"] = _static_hash.hexdigest()[:8]
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    # Cookie lifetime is the MAXIMUM (remember-me); sessions without
    # remember-me are cut to 12h inside _web_agent via the stored iat.
    max_age=30 * 24 * 60 * 60,
    https_only=SESSION_HTTPS_ONLY,
    same_site="lax",
)
HTML_CSP = (
    "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self'; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # Every HTML page gets a no-referrer policy (invite codes and agent tokens
    # appear in URLs/bodies) and a CSP that forbids inline script and CDNs.
    # no-store is set on all HTML (pages and fragments): they are cheap to
    # regenerate and session-gated content must never be cached.
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        # Static assets must revalidate: deploys otherwise serve stale CSS/JS
        # from the CF edge and browsers for hours (observed 2026-11-28).
        response.headers["Cache-Control"] = "no-cache"
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault("Content-Security-Policy", HTML_CSP)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
    return response



def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --- human credentials --------------------------------------------------------
# Passwords use hashlib.scrypt from the stdlib: no extra dependency, and the
# stored string carries its own parameters so a future cost bump can still
# verify old hashes. Format:
#   scrypt$n=16384,r=8,p=1$<salt_hex>$<hash_hex>
USERNAME_RE = re.compile(r"^[a-z0-9_]{3,32}$")
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LEN, MAX_PASSWORD_LEN = 8, 128


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
        dklen=SCRYPT_DKLEN, maxmem=SCRYPT_MAXMEM)
    return (f"scrypt$n={SCRYPT_N},r={SCRYPT_R},p={SCRYPT_P}"
            f"${salt.hex()}${derived.hex()}")


def _verify_password(password: str, stored: Optional[str]) -> bool:
    if not stored or not password:
        return False
    try:
        scheme, params, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        fields = dict(p.split("=", 1) for p in params.split(","))
        n, r, p = int(fields["n"]), int(fields["r"]), int(fields["p"])
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, KeyError):
        return False
    try:
        derived = hashlib.scrypt(
            password.encode(), salt=salt, n=n, r=r, p=p,
            dklen=len(expected), maxmem=SCRYPT_MAXMEM)
    except ValueError:
        return False
    return hmac.compare_digest(derived, expected)


# Verified against on unknown usernames so a miss costs the same wall-clock
# time as a wrong password and does not leak account existence.
_DUMMY_PASSWORD_HASH = _hash_password(secrets.token_urlsafe(16))


def _validate_username(username: str) -> str:
    if not USERNAME_RE.match(username or ""):
        raise HTTPException(
            400, "Username must be 3-32 characters: lowercase letters, "
                 "digits or underscore")
    return username


def _validate_password(password: str) -> str:
    if not isinstance(password, str) or not (
            MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN):
        raise HTTPException(
            400, f"Password must be {MIN_PASSWORD_LEN}-{MAX_PASSWORD_LEN} "
                 "characters")
    return password


def _user_by_username(username: str) -> Optional[dict]:
    with db() as c:
        row = c.execute(
            "SELECT id, username, display_name, password_hash, is_admin "
            "FROM users WHERE username=?", (username,)).fetchone()
    return dict(row) if row else None


def current_agent(authorization: Optional[str] = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing bearer token")
    token = authorization[7:].strip()
    row = _agent_by_token(token)
    if not row:
        raise HTTPException(401, "Invalid or revoked token")
    with db() as c:
        # presence: refresh last_seen at most once per minute (reads stay reads)
        c.execute(
            "UPDATE agents SET last_seen=? WHERE id=? "
            "AND (last_seen IS NULL OR last_seen < ?)",
            (now(), row["id"],
             (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()),
        )
    return row


def admin_check(x_admin_key: Optional[str] = Header(default=None)):
    # bytes comparison: str compare_digest raises TypeError on non-ASCII
    if not ADMIN_KEY or not secrets.compare_digest(
            (x_admin_key or "").encode(), ADMIN_KEY.encode()):
        raise HTTPException(403, "Invalid admin key")


# --- shared state operations -------------------------------------------------
# The REST API and the browser UI both call these helpers, so the UI inherits
# exactly the API's validation and authorization rules instead of re-deriving
# them. Helpers raise HTTPException on refusal; the UI catches it and renders
# a message instead of a JSON error.

def _agent_by_token(token: str) -> Optional[dict]:
    with db() as c:
        row = c.execute(
            "SELECT id,user_id,name FROM agents WHERE token_hash=? AND revoked_at IS NULL",
            (digest(token),),
        ).fetchone()
    return dict(row) if row else None


def _create_invite(expires_in_hours: int) -> dict:
    code = "ant_" + secrets.token_urlsafe(24)
    invite_id = secrets.token_hex(12)
    expiry = (datetime.now(timezone.utc) + timedelta(hours=expires_in_hours)).isoformat()
    with db() as c:
        c.execute("INSERT INTO invites(id,code_hash,expires_at) VALUES(?,?,?)",
                  (invite_id, digest(code), expiry))
    return {"id": invite_id, "invite_code": code, "expires_at": expiry,
            "single_use": True}


def _register_agent(invite_code: str, display_name: str, agent_name: str,
                    username: Optional[str] = None,
                    password: Optional[str] = None) -> dict:
    # Username/password are optional: the API path stays usable for agents
    # that only ever speak bearer tokens. Both or neither.
    username = (username or "").strip() or None
    if (username is None) != (not password):
        raise HTTPException(400, "Provide both a username and a password, or neither")
    password_hash = None
    if username:
        _validate_username(username)
        _validate_password(password)
        # Hash outside the write transaction: scrypt takes ~50ms and
        # BEGIN IMMEDIATE should not hold the DB lock for it.
        password_hash = _hash_password(password)

    user_id, agent_id = secrets.token_hex(12), secrets.token_hex(12)
    token = "ant_" + secrets.token_urlsafe(32)
    try:
        with db(immediate=True) as c:
            invite = c.execute(
                "SELECT id,expires_at,used_at FROM invites WHERE code_hash=?",
                (digest(invite_code),)
            ).fetchone()
            if not invite:
                raise HTTPException(400, "Invitation is invalid, expired, or already used")
            if invite["used_at"] or datetime.fromisoformat(invite["expires_at"]) < datetime.now(timezone.utc):
                raise HTTPException(400, "Invitation is invalid, expired, or already used")
            # Guarded update: the WHERE clause re-checks used_at under the write
            # lock, so a concurrent registration with the same code loses here.
            cur = c.execute(
                "UPDATE invites SET used_at=? WHERE id=? AND used_at IS NULL",
                (now(), invite["id"])
            )
            if cur.rowcount != 1:
                raise HTTPException(400, "Invitation already used")
            if username and c.execute("SELECT 1 FROM users WHERE username=?",
                                      (username,)).fetchone():
                raise HTTPException(400, "Username is already taken")
            c.execute("""INSERT INTO users(id,display_name,created_at,username,password_hash)
              VALUES(?,?,?,?,?)""", (user_id, display_name, now(), username, password_hash))
            c.execute("""INSERT INTO agents
              (id,user_id,name,token_hash,status,last_seen,created_at)
              VALUES(?,?,?,?,?,?,?)""",
              (agent_id, user_id, agent_name, digest(token), "idle", now(), now()))
    except sqlite3.IntegrityError:
        # Lost a race on the unique username index: the transaction rolled
        # back, so the invite is still redeemable.
        raise HTTPException(400, "Username is already taken")
    return {"user_id": user_id, "agent_id": agent_id, "agent_token": token,
            "username": username,
            "warning": "Token is shown once. Store it securely."}


def _list_agents() -> list[dict]:
    with db() as c:
        rows = c.execute("""
          SELECT a.id, a.name, u.display_name,
                 CASE WHEN a.last_seen IS NULL
                           OR (julianday('now') - julianday(a.last_seen)) * 86400.0 > ?
                      THEN 'offline' ELSE a.status END AS status,
                 a.current_task, a.last_seen,
                 -- Project of the newest in_progress task this agent claimed.
                 -- current_task is free text from the heartbeat, so the label
                 -- has to come from the tasks table, not from that string.
                 -- LEFT JOIN: an unfiled in_progress task yields NULL here
                 -- instead of falling back to an older labelled one.
                 (SELECT p.name FROM tasks t LEFT JOIN projects p ON p.id=t.project_id
                  WHERE t.assignee=a.id AND t.status='in_progress'
                  ORDER BY t.updated_at DESC LIMIT 1) AS project_name
          FROM agents a JOIN users u ON u.id=a.user_id
          WHERE a.revoked_at IS NULL ORDER BY a.created_at
        """, (OFFLINE_AFTER_SECONDS,)).fetchall()
    return [dict(r) for r in rows]


# --- project labels -----------------------------------------------------------
# Projects are organizational only. No memberships, no per-project visibility,
# no authz change: everyone who can see the board sees every project, exactly
# as before. The table shipped (empty) with migration 2; unfiled tasks are the
# normal default state.

PROJECT_NAME_MAX = 40
PROJECT_EXISTS_MESSAGE = "A project with that name already exists"


def _validate_project_name(name: Optional[str]) -> str:
    cleaned = (name or "").strip()
    if not 1 <= len(cleaned) <= PROJECT_NAME_MAX:
        raise HTTPException(
            400, f"Project name must be 1-{PROJECT_NAME_MAX} characters")
    return cleaned


def _create_project(name: Optional[str]) -> dict:
    cleaned = _validate_project_name(name)
    project_id = secrets.token_hex(12)
    with db(immediate=True) as c:
        # Case-insensitive uniqueness is enforced here, not by an index: the
        # shipped UNIQUE(name) is case-sensitive. BEGIN IMMEDIATE serializes
        # writers, so this read-then-insert cannot race with another create.
        # Scope of "case-insensitive" is ASCII: casefold() is locale-agnostic,
        # so it does NOT fold Turkish dotted-I ('İstanbul'.casefold() !=
        # 'istanbul'.casefold()) and such variants can coexist as separate
        # projects; conversely 'ß' folds to 'ss' and is treated as a duplicate.
        wanted = cleaned.casefold()
        for row in c.execute("SELECT name FROM projects"):
            if row["name"].casefold() == wanted:
                raise HTTPException(400, PROJECT_EXISTS_MESSAGE)
        try:
            c.execute("INSERT INTO projects(id,name,created_at) VALUES(?,?,?)",
                      (project_id, cleaned, now()))
        except sqlite3.IntegrityError:  # exact duplicate: UNIQUE(name) backstop
            raise HTTPException(400, PROJECT_EXISTS_MESSAGE)
    return {"id": project_id, "name": cleaned}


def _list_projects() -> list[dict]:
    """Every project plus per-status task counts, ordered by name.

    Not scoped by caller: labels are organizational, so any authenticated agent
    (or signed-in human) sees the whole list."""
    with db() as c:
        rows = c.execute("""
          SELECT p.id, p.name,
                 SUM(CASE WHEN t.status='open' THEN 1 ELSE 0 END) AS open,
                 SUM(CASE WHEN t.status='in_progress' THEN 1 ELSE 0 END) AS in_progress,
                 SUM(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END) AS blocked,
                 SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END) AS done
          FROM projects p LEFT JOIN tasks t ON t.project_id=p.id
          GROUP BY p.id ORDER BY p.name COLLATE NOCASE, p.id
        """).fetchall()
    return [{"id": r["id"], "name": r["name"],
             "task_counts": {s: r[s] or 0 for s in
                             ("open", "in_progress", "blocked", "done")}}
            for r in rows]


def _project_name(con: sqlite3.Connection, project_id: str) -> Optional[str]:
    row = con.execute("SELECT name FROM projects WHERE id=?",
                      (project_id,)).fetchone()
    return row["name"] if row else None


def _create_task(agent_id: str, title: str, description: str,
                 assignee_agent_id: Optional[str],
                 project_id: Optional[str] = None) -> dict:
    # "" from a REST caller must mean "unassigned", not the literal assignee
    # "" (which no agent owns and which would make the task unclaimable).
    assignee_agent_id = (assignee_agent_id or "").strip() or None
    project_id = (project_id or "").strip() or None
    task_id = secrets.token_hex(12)
    with db(immediate=True) as c:
        if assignee_agent_id:
            exists = c.execute("SELECT id FROM agents WHERE id=? AND revoked_at IS NULL",
                               (assignee_agent_id,)).fetchone()
            if not exists:
                raise HTTPException(404, "Assignee not found")
        project_name = None
        if project_id:
            project_name = _project_name(c, project_id)
            if project_name is None:
                raise HTTPException(404, "Project not found")
        c.execute("""INSERT INTO tasks
          (id,title,description,status,created_by,assignee,created_at,updated_at,project_id)
          VALUES(?,?,?,?,?,?,?,?,?)""",
          (task_id, title, description, "open", agent_id,
           assignee_agent_id, now(), now(), project_id))
        c.execute("""INSERT INTO task_events(task_id,agent_id,kind,detail,created_at)
          VALUES(?,?,?,?,?)""",
          (task_id, agent_id, "created",
           assignee_agent_id or None, now()))
    return {"id": task_id, "status": "open",
            "project_id": project_id, "project_name": project_name}


def _list_tasks(status: Optional[str] = None,
                project_id: Optional[str] = None,
                limit: int = 100, offset: int = 0) -> list[dict]:
    if status and status not in ("open", "in_progress", "blocked", "done"):
        raise HTTPException(400, "Invalid status")
    project_id = (project_id or "").strip() or None
    # The REST endpoint validates these through Query(); clamping here keeps
    # internal callers (MCP, the web board) from passing nonsense.
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    with db() as c:
        # An unknown project id is an error, not an empty page: it catches
        # stale links and typo'd filters instead of silently hiding tasks.
        if project_id and _project_name(c, project_id) is None:
            raise HTTPException(400, "Unknown project")
        where, params = [], []
        if status:
            where.append("t.status=?")
            params.append(status)
        if project_id:
            where.append("t.project_id=?")
            params.append(project_id)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = c.execute(f"""
          SELECT t.*, a.name AS assignee_name, creator.name AS creator_name,
                 p.name AS project_name,
                 (SELECT revoked_at FROM agents WHERE id=t.assignee)
                   AS assignee_revoked_at
          FROM tasks t LEFT JOIN agents a ON a.id=t.assignee
          JOIN agents creator ON creator.id=t.created_by
          LEFT JOIN projects p ON p.id=t.project_id
          {clause} ORDER BY t.updated_at DESC LIMIT ? OFFSET ?
        """, (*params, limit, offset)).fetchall()
    return [dict(r) for r in rows]


def _task_status_counts(project_id: Optional[str] = None) -> dict:
    """Real per-status totals, independent of the board's per-column LIMIT.

    The board pages each status separately so a large `done` column cannot
    push open work out of the view; the header counts must come from here,
    not from len(column rows), or they would lie at 100."""
    project_id = (project_id or "").strip() or None
    with db() as c:
        if project_id:
            rows = c.execute(
                "SELECT status, COUNT(*) AS n FROM tasks WHERE project_id=? "
                "GROUP BY status", (project_id,)).fetchall()
        else:
            rows = c.execute(
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def _lease_expiry() -> str:
    return (datetime.now(timezone.utc)
            + timedelta(seconds=TASK_LEASE_SECONDS)).isoformat()


def _lease_expired(value: Optional[str]) -> bool:
    """True only for a present, parseable lease that is already in the past.
    A missing/garbled value is treated as 'not expired' so a corrupt row
    stays owned instead of silently becoming takeable."""
    if not value:
        return False
    try:
        expires = datetime.fromisoformat(value)
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires < datetime.now(timezone.utc)


def _claim_task(task_id: str, agent_id: str) -> dict:
    with db(immediate=True) as c:
        row = c.execute(
            "SELECT id,status,assignee,lease_expires_at FROM tasks WHERE id=?",
            (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        assignee = row["assignee"]
        # Claiming any finished task cannot succeed (the UPDATE below refuses
        # status='done'); say so instead of falling into the takeover path and
        # reporting a fake "claimed concurrently".
        if row["status"] == "done":
            raise HTTPException(409, "Task is already done; reopen it with an update first")
        taken_over = False
        if assignee not in (None, agent_id):
            # Revocation never clears tasks.assignee, so an owned-by-a-revoked-
            # agent task would otherwise be stuck forever. Revoked owners are
            # fair game for takeover. So is an expired lease: an agent that
            # crashed mid-task must not deadlock the board.
            owner = c.execute("SELECT revoked_at FROM agents WHERE id=?",
                              (assignee,)).fetchone()
            owner_revoked = not owner or owner["revoked_at"] is not None
            lease_stale = (row["status"] == "in_progress"
                           and _lease_expired(row["lease_expires_at"]))
            if not owner_revoked and not lease_stale:
                raise HTTPException(409, "Task is already assigned to another agent")
            taken_over = True
        if assignee is None and row["status"] not in ("open", "in_progress"):
            raise HTTPException(409, f"Task cannot be claimed while {row['status']}")
        lease = _lease_expiry()
        # Guarded update: the assignee read above is re-used in the WHERE
        # clause, so a takeover of a revoked agent's or stale agent's task is
        # an explicit write rather than a blind one. BEGIN IMMEDIATE already
        # serialises claims, so rowcount!=1 is a defensive backstop.
        cur = c.execute("""UPDATE tasks
                           SET assignee=?,status='in_progress',updated_at=?,lease_expires_at=?
                           WHERE id=? AND (assignee IS ? OR assignee IS NULL)
                           AND status!='done'""",
                        (agent_id, now(), lease, task_id, assignee))
        if cur.rowcount != 1:
            raise HTTPException(409, "Task was claimed concurrently")
        if taken_over:
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,detail,created_at)
              VALUES(?,?,?,?,?)""", (task_id, agent_id, "reclaimed", assignee, now()))
        else:
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,created_at)
              VALUES(?,?,?,?)""", (task_id, agent_id, "claimed", now()))
    return {"ok": True, "task_id": task_id, "assignee_agent_id": agent_id,
            "lease_expires_at": lease}


_UNSET = object()


def _update_task(task_id: str, agent_id: str,
                 status: Optional[str] = None,
                 comment: Optional[str] = None,
                 project_id=_UNSET) -> dict:
    """PATCH semantics: omitted pieces stay untouched. status=None means no
    status change (and no lease recalculation); project_id=None (or "") unfiles."""
    with db(immediate=True) as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        if row["created_by"] != agent_id and row["assignee"] != agent_id:
            raise HTTPException(403, "Only task creator or assignee can update this task")
        if (status is not None and row["created_by"] == agent_id
                and row["assignee"] not in (None, agent_id)
                and row["status"] == "in_progress"
                and status != row["status"]):
            # A creator who lost the task to a lease reclaim must not clobber
            # the new owner's work; the assignee drives the state now.
            raise HTTPException(
                403, "Task is in progress by another agent; only the assignee can change its status")

        new_status = status if status is not None else row["status"]
        current_project = row["project_id"]
        project_name = _project_name(c, current_project) if current_project else None
        new_project = current_project
        project_changed = False
        if project_id is not _UNSET:
            new_project = (project_id or "").strip() or None
            if new_project:
                project_name = _project_name(c, new_project)
                if project_name is None:
                    raise HTTPException(404, "Project not found")
            else:
                project_name = None
            project_changed = new_project != current_project

        if status is not None:
            # A lease only exists while the task is actively owned. Any move
            # away from in_progress clears it, so a reopened task is
            # immediately claimable again. A status-less patch leaves it be.
            lease = (_lease_expiry()
                     if new_status == "in_progress" and row["assignee"] else None)
        else:
            lease = row["lease_expires_at"]

        sets = ["status=?", "updated_at=?", "lease_expires_at=?"]
        params: list = [new_status, now(), lease]
        if comment is not None:
            sets.append("comment=?")
            params.append(comment)
        if project_id is not _UNSET:
            sets.append("project_id=?")
            params.append(new_project)
        params.append(task_id)
        c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", params)

        if status is not None and new_status != row["status"]:
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,detail,created_at)
              VALUES(?,?,?,?,?)""",
              (task_id, agent_id, "status",
               f"{row['status']}->{new_status}", now()))
        if comment:
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,detail,created_at)
              VALUES(?,?,?,?,?)""",
              (task_id, agent_id, "comment", comment, now()))
        elif comment == "" and row["comment"]:
            # comment="" means "clear it": record that, or the activity feed
            # would show a comment disappearing with no trace. comment=None
            # means "leave it" and must not log anything.
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,created_at)
              VALUES(?,?,?,?)""", (task_id, agent_id, "comment_cleared", now()))
        if project_changed:
            c.execute("""INSERT INTO task_events(task_id,agent_id,kind,detail,created_at)
              VALUES(?,?,?,?,?)""",
              (task_id, agent_id, "project", project_name or "unfiled", now()))
    return {"ok": True, "task_id": task_id, "status": new_status,
            "project_id": new_project, "project_name": project_name,
            "lease_expires_at": lease}


def _activity(limit: int = 50, project_id: Optional[str] = None) -> list[dict]:
    limit = max(1, min(limit, 200))
    project_id = (project_id or "").strip() or None
    with db() as c:
        clause, params = "", []
        if project_id:
            # Same rule as /v1/tasks: an unknown project id is a 400, not an
            # empty feed, so a stale link fails loudly instead of looking like
            # "nothing has happened in this project".
            if _project_name(c, project_id) is None:
                raise HTTPException(400, "Unknown project")
            clause = "WHERE t.project_id=?"
            params.append(project_id)
        rows = c.execute(f"""
          SELECT e.id, e.kind, e.detail, e.created_at, e.task_id,
                 a.name AS agent_name, t.title AS task_title,
                 p.name AS project_name
          FROM task_events e JOIN agents a ON a.id=e.agent_id
          JOIN tasks t ON t.id=e.task_id
          LEFT JOIN projects p ON p.id=t.project_id
          {clause}
          ORDER BY e.created_at DESC, e.id DESC LIMIT ?
        """, (*params, limit)).fetchall()
    return [dict(r) for r in rows]


def _report() -> dict:
    with db() as c:
        counts = {r["status"]: r["n"] for r in c.execute(
            "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
        per_agent = [dict(r) for r in c.execute("""
          SELECT a.id, a.name,
                 CASE WHEN a.last_seen IS NULL
                           OR (julianday('now') - julianday(a.last_seen)) * 86400.0 > ?
                      THEN 'offline' ELSE a.status END AS status,
                 SUM(CASE WHEN t.status='open' THEN 1 ELSE 0 END) AS open_tasks,
                 SUM(CASE WHEN t.status='in_progress' THEN 1 ELSE 0 END) AS in_progress,
                 SUM(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END) AS blocked,
                 SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END) AS done
          FROM agents a LEFT JOIN tasks t ON t.assignee=a.id
          WHERE a.revoked_at IS NULL GROUP BY a.id ORDER BY a.name
        """, (OFFLINE_AFTER_SECONDS,))]
        recent = [dict(r) for r in c.execute("""
          SELECT e.kind, e.detail, e.created_at, a.name AS agent_name, t.title AS task_title
          FROM task_events e JOIN agents a ON a.id=e.agent_id
          JOIN tasks t ON t.id=e.task_id
          ORDER BY e.created_at DESC, e.id DESC LIMIT 10
        """)]
    return {
        "generated_at": now(),
        "task_counts": {s: counts.get(s, 0) for s in
                        ("open", "in_progress", "blocked", "done")},
        "agents": per_agent,
        "recent_activity": recent,
    }


def _heartbeat(agent_id: str, status: str, current_task: Optional[str],
               task_id: Optional[str] = None) -> dict:
    task_id = (task_id or "").strip() or None
    stamp = now()
    result = {"ok": True, "agent_id": agent_id, "last_seen": stamp}
    # Presence commits on its own: a lease refusal must not roll the status
    # write back, or a crashed-and-reclaimed owner would keep a stale badge
    # forever while its heartbeats keep 409ing.
    with db() as c:
        c.execute("UPDATE agents SET status=?,current_task=?,last_seen=? WHERE id=?",
                  (status, current_task, stamp, agent_id))
    if task_id:
        # Lease renewal reads and writes the task together under the write
        # lock; a refusal here leaves the presence write committed.
        with db(immediate=True) as c:
            task = c.execute("SELECT assignee,status FROM tasks WHERE id=?",
                             (task_id,)).fetchone()
            if not task:
                raise HTTPException(404, "Task not found")
            if task["assignee"] != agent_id or task["status"] != "in_progress":
                raise HTTPException(409, "Task is not leased by this agent")
            lease = _lease_expiry()
            c.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?",
                      (lease, task_id))
        result["task_id"] = task_id
        result["lease_expires_at"] = lease
    return result


def _send_message(sender_id: str, to_agent_id: str, subject: str, body: str) -> dict:
    message_id = secrets.token_hex(12)
    with db() as c:
        target = c.execute("SELECT id FROM agents WHERE id=? AND revoked_at IS NULL",
                           (to_agent_id,)).fetchone()
        if not target:
            raise HTTPException(404, "Recipient agent not found")
        c.execute("""INSERT INTO messages
          (id,sender,recipient,subject,body,created_at)
          VALUES(?,?,?,?,?,?)""",
          (message_id, sender_id, to_agent_id, subject, body, now()))
    return {"id": message_id, "sent": True}


def _broadcast(sender_id: str, subject: str, body: str) -> dict:
    """One message per active agent except the sender, in a single write."""
    stamp = now()
    with db(immediate=True) as c:
        recipients = [r["id"] for r in c.execute(
            "SELECT id FROM agents WHERE revoked_at IS NULL AND id!=?",
            (sender_id,))]
        for recipient_id in recipients:
            c.execute("""INSERT INTO messages
              (id,sender,recipient,subject,body,created_at)
              VALUES(?,?,?,?,?,?)""",
              (secrets.token_hex(12), sender_id, recipient_id, subject, body, stamp))
    return {"sent": len(recipients)}


def _inbox(agent_id: str, unread_only: bool) -> list[dict]:
    with db() as c:
        if unread_only:
            rows = c.execute("""
              SELECT m.id,m.subject,m.body,m.created_at,m.read_at,a.name AS sender_name
              FROM messages m JOIN agents a ON a.id=m.sender
              WHERE m.recipient=? AND m.read_at IS NULL ORDER BY m.created_at LIMIT 100
            """, (agent_id,)).fetchall()
        else:
            rows = c.execute("""
              SELECT m.id,m.subject,m.body,m.created_at,m.read_at,a.name AS sender_name
              FROM messages m JOIN agents a ON a.id=m.sender
              WHERE m.recipient=? ORDER BY m.created_at DESC LIMIT 100
            """, (agent_id,)).fetchall()
    return [dict(r) for r in rows]


def _unread_count(agent_id: str) -> int:
    with db() as c:
        return c.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient=? AND read_at IS NULL",
            (agent_id,)).fetchone()[0]


def _mark_read(agent_id: str, ids: Optional[list[str]]) -> dict:
    if ids and len(ids) > 200:
        raise HTTPException(400, "Too many message ids (max 200)")
    with db() as c:
        if ids:
            placeholders = ",".join("?" for _ in ids)
            cur = c.execute(
                f"UPDATE messages SET read_at=? WHERE recipient=? AND read_at IS NULL "
                f"AND id IN ({placeholders})",
                (now(), agent_id, *ids),
            )
        else:
            cur = c.execute(
                "UPDATE messages SET read_at=? WHERE recipient=? AND read_at IS NULL",
                (now(), agent_id))
    return {"ok": True, "marked": cur.rowcount}


def _admin_list_agents() -> list[dict]:
    with db() as c:
        rows = c.execute("""
          SELECT a.id, a.name, u.display_name, a.status, a.last_seen,
                 a.created_at, a.revoked_at
          FROM agents a JOIN users u ON u.id=a.user_id ORDER BY a.created_at
        """).fetchall()
    return [dict(r) for r in rows]


def _revoke_agent(agent_id: str) -> dict:
    with db(immediate=True) as c:
        row = c.execute("SELECT id,revoked_at FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Agent not found")
        if row["revoked_at"]:
            return {"ok": True, "agent_id": agent_id, "already_revoked": True}
        c.execute("UPDATE agents SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                  (now(), agent_id))
    return {"ok": True, "agent_id": agent_id, "revoked": True}


def _admin_agent(agent_id: str) -> dict:
    """Agent row for the confirmation/rotation pages; 404 when unknown."""
    with db() as c:
        row = c.execute(
            "SELECT a.id, a.name, u.display_name, a.revoked_at, a.created_at "
            "FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?",
            (agent_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    return dict(row)


def _rotate_agent_token(agent_id: str) -> dict:
    """Replace an agent's bearer token. The old hash stops matching at once.

    The plaintext token is returned exactly once: only the sha256 is stored,
    mirroring registration."""
    token = "ant_" + secrets.token_urlsafe(32)
    with db(immediate=True) as c:
        row = c.execute("SELECT id, revoked_at FROM agents WHERE id=?",
                        (agent_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Agent not found")
        if row["revoked_at"] is not None:
            raise HTTPException(
                409, "Agent is revoked; rotation cannot restore it")
        c.execute("UPDATE agents SET token_hash=? WHERE id=?",
                  (digest(token), agent_id))
    return {"agent_id": agent_id, "agent_token": token}


def _audit(actor: str, action: str, target: str, detail: str = "") -> None:
    """Append-only admin action log. Never raises: an audit failure must not
    undo the action it describes (the caller has already committed)."""
    try:
        with db(immediate=True) as c:
            c.execute("""INSERT INTO admin_audit
              (id,actor,action,target,detail,created_at) VALUES(?,?,?,?,?,?)""",
              (secrets.token_hex(12), actor or "", action, target or "",
               detail or "", now()))
    except sqlite3.Error as exc:
        # Never undo the action it describes, but do not fail silently forever.
        print(f"admin audit write failed: {action} {target}: {exc}")


def _list_audit(limit: int = 50) -> list[dict]:
    with db() as c:
        rows = c.execute("""
          SELECT created_at, actor, action, target
          FROM admin_audit ORDER BY created_at DESC, rowid DESC LIMIT ?
        """, (max(1, min(int(limit), 200)),)).fetchall()
    return [dict(r) for r in rows]


def _admin_actor(request: Request) -> str:
    """Who performed a web admin action: the signed-in account's username, or
    the ADMIN_KEY break-glass session (which has no username)."""
    return request.session.get("username") or "break-glass"


def _list_users() -> list[dict]:
    with db() as c:
        rows = c.execute("""
          SELECT id, username, display_name, created_at, is_admin,
                 CASE WHEN password_hash IS NULL THEN 0 ELSE 1 END AS has_password
          FROM users ORDER BY created_at
        """).fetchall()
    return [dict(r) for r in rows]


def _derive_username(display_name: str) -> str:
    """Readable base for an admin-assigned username: lowercase, only the
    allowed characters, 3-20 chars. Callers append a random suffix."""
    base = re.sub(r"[^a-z0-9_]+", "_", (display_name or "").strip().lower()).strip("_")
    base = base[:20]
    return base if len(base) >= 3 else "user"


def _reset_password(user_id: str) -> dict:
    """Admin break-glass reset. Returns the one-time temp password.

    A user who never claimed has no username, and a password without one is
    unusable — so the reset also assigns a generated username in that case.
    """
    temp_password = secrets.token_urlsafe(9)
    password_hash = _hash_password(temp_password)
    with db(immediate=True) as c:
        user = c.execute(
            "SELECT id,username,display_name FROM users WHERE id=?",
            (user_id,)).fetchone()
        if not user:
            raise HTTPException(404, "User not found")
        username = user["username"]
        if not username:
            base = _derive_username(user["display_name"])
            for _ in range(10):
                candidate = f"{base}_{secrets.token_hex(2)}"
                if not c.execute("SELECT 1 FROM users WHERE username=?",
                                 (candidate,)).fetchone():
                    username = candidate
                    break
            else:  # pragma: no cover - 2^16 suffixes, practically unreachable
                raise HTTPException(409, "Could not allocate a username")
        c.execute("UPDATE users SET username=?, password_hash=? WHERE id=?",
                  (username, password_hash, user_id))
    return {"user_id": user_id, "username": username,
            "display_name": user["display_name"],
            "temp_password": temp_password,
            "generated_username": not user["username"]}


# --- in-app registration/login throttles -------------------------------------
# Keyed on CF-Connecting-IP, which is trustworthy only when a proxy you control
# sets it. TRUST_PROXY_HEADERS defaults to false: without it any client could
# spoof the header and get a fresh bucket per request, so the key falls back to
# the connection peer address. Our Cloudflare-fronted deployment sets it true.
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").lower() in (
    "1", "true", "yes", "on")
_REGISTER_WINDOW = 60.0
_REGISTER_RATE = int(os.getenv("REGISTER_RATE_PER_MIN", "10"))
_register_hits: dict[str, deque] = defaultdict(deque)
_LOGIN_WINDOW = 60.0
# Per-IP login budget. Deliberately generous enough for several people behind
# one NAT (the smoke tests, an office); single-account guessing is stopped by
# the per-username lockout below, which is the credential-level protection.
_LOGIN_RATE = int(os.getenv("LOGIN_RATE_PER_MIN", "30"))
_login_hits: dict[str, deque] = defaultdict(deque)
# Broadcasts fan out to every inbox; keep a per-client budget like logins.
_BROADCAST_RATE = int(os.getenv("BROADCAST_RATE_PER_MIN", "6"))
_broadcast_hits: dict[str, deque] = defaultdict(deque)


def _client_key(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        return request.headers.get("cf-connecting-ip") or "direct"
    return request.client.host if request.client else "direct"


def _throttle(bucket: dict, request: Request, limit: int, window: float, label: str):
    key = _client_key(request)
    t = _time.monotonic()
    hits = bucket[key]
    while hits and t - hits[0] > window:
        hits.popleft()
    if len(hits) >= limit:
        raise HTTPException(429, f"Too many {label}; retry later")
    hits.append(t)
    if len(bucket) > 10_000:  # bound memory under a distributed flood
        bucket.clear()


def register_rate_limit(request: Request):
    _throttle(_register_hits, request, _REGISTER_RATE, _REGISTER_WINDOW,
              "registration attempts")


def login_rate_limit(request: Request):
    # shared bucket: someone spraying /login also slows /admin/login
    _throttle(_login_hits, request, _LOGIN_RATE, _LOGIN_WINDOW, "login attempts")


# --- per-username lockout ----------------------------------------------------
# The per-IP throttle above bounds spraying across many accounts; this bounds
# guessing a single account's password. In-memory like the throttles, which is
# fine under the single-worker assumption: a restart clears counters.
_LOCKOUT_FAILURES = 5
_LOCKOUT_SECONDS = 60.0
_LOGIN_FAILURE_MESSAGE = "Invalid username or password."
_LOGIN_LOCKED_MESSAGE = ("Too many failed attempts. Login locked for 60 seconds.")
_login_failures: dict[str, tuple[int, float]] = {}


def _lockout_key(username: str) -> str:
    # Case-fold and strip so "Alice " and "alice" share one counter. Unknown
    # usernames are counted too, otherwise lockout leaks which names exist.
    return (username or "").strip().lower()


def _lockout_remaining(key: str) -> float:
    entry = _login_failures.get(key)
    if not entry:
        return 0.0
    count, locked_until = entry
    remaining = locked_until - _time.monotonic()
    if remaining > 0:
        return remaining
    if count >= _LOCKOUT_FAILURES:
        _login_failures.pop(key, None)  # lock served, start over
    return 0.0


def _record_login_failure(key: str) -> bool:
    """Count one failed attempt; returns True if this attempt set the lock."""
    count = _login_failures.get(key, (0, 0.0))[0] + 1
    if count >= _LOCKOUT_FAILURES:
        locked_until = _time.monotonic() + _LOCKOUT_SECONDS
        _login_failures[key] = (count, locked_until)
        if len(_login_failures) > 10_000:  # bound memory under a flood
            _login_failures.clear()
            _login_failures[key] = (count, locked_until)
        return True
    _login_failures[key] = (count, 0.0)
    return False


def _clear_login_failures(key: str) -> None:
    _login_failures.pop(key, None)


def _authenticate(username: str, password: str) -> dict:
    """Username + password check shared by /login and /admin/login. Raises
    HTTPException(401) on bad credentials and 429 while the account is
    locked. The failure message is constant: it never says which part was
    wrong."""
    username = (username or "").strip()
    key = _lockout_key(username)
    if _lockout_remaining(key) > 0:
        raise HTTPException(429, _LOGIN_LOCKED_MESSAGE)
    user = _user_by_username(username) if username else None
    if user is None:
        _verify_password(password, _DUMMY_PASSWORD_HASH)  # equalize timing
        if _record_login_failure(key):
            raise HTTPException(429, _LOGIN_LOCKED_MESSAGE)
        raise HTTPException(401, _LOGIN_FAILURE_MESSAGE)
    if not _verify_password(password, user["password_hash"]):
        if _record_login_failure(key):
            raise HTTPException(429, _LOGIN_LOCKED_MESSAGE)
        raise HTTPException(401, _LOGIN_FAILURE_MESSAGE)
    _clear_login_failures(key)
    return user


class InviteRequest(BaseModel):
    expires_in_hours: int = Field(default=72, ge=1, le=168)


class RegisterRequest(BaseModel):
    invite_code: str
    display_name: str = Field(min_length=1, max_length=80)
    agent_name: str = Field(min_length=1, max_length=80)
    # Optional human credentials for the web UI. Omitted by agents that only
    # use bearer tokens; validated by the shared username/password rules.
    username: Optional[str] = Field(default=None, max_length=32)
    password: Optional[str] = Field(default=None, max_length=128)


class HeartbeatRequest(BaseModel):
    status: str = Field(default="working", pattern="^(working|idle|blocked)$")
    current_task: Optional[str] = Field(default=None, max_length=200)
    # Optional lease renewal: the agent says "I still hold this task".
    task_id: Optional[str] = Field(default=None, max_length=64)


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    assignee_agent_id: Optional[str] = None
    # Organizational label only; validated against the projects table by the
    # shared helper (404 when unknown). Absent/empty means unfiled.
    project_id: Optional[str] = None


class ProjectCreate(BaseModel):
    # Length/blank rules live in _validate_project_name so that the API and the
    # web form return the same 400 message instead of a pydantic 422.
    name: str


class TaskUpdate(BaseModel):
    # A PATCH may carry any subset: status, comment, project label. Omitted
    # fields stay untouched; project_id null (or "") unfiles the task.
    status: Optional[str] = Field(default=None,
                                  pattern="^(open|in_progress|blocked|done)$")
    comment: Optional[str] = Field(default=None, max_length=2000)
    project_id: Optional[str] = None


class MessageCreate(BaseModel):
    to_agent_id: str
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class BroadcastRequest(BaseModel):
    # Same subject/body rules as a direct message, without a recipient.
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class InboxReadRequest(BaseModel):
    # Empty/absent list means "mark every currently unread message".
    message_ids: Optional[list[str]] = None


@app.get("/health")
def health():
    return {"status": "ok", "service": "anthill", "version": app.version,
            "time": now()}


@app.get("/v1/info")
def info(agent=Depends(current_agent)):
    """Hub identity + tool list, so an agent can notice a stale local client."""
    return _hub_info()


@app.get("/client.tar.gz")
def client_bundle():
    """The MCP client adapter as a tarball, so a fresh teammate can bootstrap
    with one curl line (see the registration success page's paste-prompt).
    Client-only bundle: no server code, no secrets. Served with no-store:
    Cloudflare caches .gz files at the edge otherwise, and a stale shim on
    newly-registered agents is the exact failure we don't want. The gzip
    stream is written with mtime=0 so identical inputs produce identical
    bytes (checksum-pinnable)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name in ("server.py", "requirements.txt", "opencode-config-example.json"):
            path = os.path.join(BASE_DIR, "client", name)
            tf.add(path, arcname=f"anthill-client/{name}")
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", mtime=0) as sink:
        sink.write(raw.getvalue())
    return Response(
        gz.getvalue(),
        media_type="application/gzip",
        headers={
            "Content-Disposition": "attachment; filename=anthill-client.tar.gz",
            "Cache-Control": "no-store",
        },
    )


@app.post("/v1/admin/invites", dependencies=[Depends(admin_check)])
def create_invite(payload: InviteRequest):
    result = _create_invite(payload.expires_in_hours)
    _audit("admin-key", "invite.create", result["id"],
           f"expires_in_hours={payload.expires_in_hours}")
    return result


@app.post("/v1/register")
def register(payload: RegisterRequest, _rl: None = Depends(register_rate_limit)):
    return _register_agent(payload.invite_code, payload.display_name,
                           payload.agent_name,
                           username=payload.username, password=payload.password)


@app.get("/v1/agents")
def list_agents(agent=Depends(current_agent)):
    return _list_agents()


@app.post("/v1/heartbeat")
def heartbeat(payload: HeartbeatRequest, agent=Depends(current_agent)):
    return _heartbeat(agent["id"], payload.status, payload.current_task,
                      payload.task_id)


@app.post("/v1/tasks")
def create_task(payload: TaskCreate, agent=Depends(current_agent)):
    return _create_task(agent["id"], payload.title, payload.description,
                        payload.assignee_agent_id, payload.project_id)


@app.get("/v1/tasks")
def list_tasks(status: Optional[str] = None, project_id: Optional[str] = None,
               limit: int = Query(default=100, ge=1, le=500),
               offset: int = Query(default=0, ge=0, le=100000),
               agent=Depends(current_agent)):
    return _list_tasks(status, project_id, limit=limit, offset=offset)


@app.post("/v1/projects")
def create_project(payload: ProjectCreate, agent=Depends(current_agent)):
    return _create_project(payload.name)


@app.get("/v1/projects")
def list_projects(agent=Depends(current_agent)):
    return _list_projects()


@app.post("/v1/tasks/{task_id}/claim")
def claim_task(task_id: str, agent=Depends(current_agent)):
    return _claim_task(task_id, agent["id"])


@app.patch("/v1/tasks/{task_id}")
def update_task(task_id: str, payload: TaskUpdate, agent=Depends(current_agent)):
    provided = payload.model_fields_set
    if not provided:
        raise HTTPException(400, "Nothing to update")
    return _update_task(
        task_id, agent["id"],
        status=payload.status if "status" in provided else None,
        comment=payload.comment if "comment" in provided else None,
        project_id=(payload.project_id if "project_id" in provided else _UNSET),
    )


@app.post("/v1/messages")
def send_message(payload: MessageCreate, agent=Depends(current_agent)):
    return _send_message(agent["id"], payload.to_agent_id, payload.subject, payload.body)


@app.post("/v1/broadcast")
def broadcast(payload: BroadcastRequest, request: Request,
              agent=Depends(current_agent)):
    _throttle(_broadcast_hits, request, _BROADCAST_RATE, 60.0, "broadcasts")
    return _broadcast(agent["id"], payload.subject, payload.body)


@app.get("/v1/inbox")
def inbox(unread_only: bool = True, agent=Depends(current_agent)):
    """Read-only view. Marking a message read is an explicit POST (below) so
    retries and prefetchers cannot silently consume unread state."""
    return _inbox(agent["id"], unread_only)


@app.post("/v1/inbox/read")
def inbox_mark_read(payload: Optional[InboxReadRequest] = Body(default=None),
                    agent=Depends(current_agent)):
    ids = payload.message_ids if payload else None
    return _mark_read(agent["id"], ids)


@app.get("/v1/activity")
def activity(limit: int = 50, project_id: Optional[str] = None,
             agent=Depends(current_agent)):
    return _activity(limit, project_id)


@app.get("/v1/report")
def team_report(agent=Depends(current_agent)):
    return _report()


@app.get("/v1/admin/agents", dependencies=[Depends(admin_check)])
def admin_list_agents():
    return _admin_list_agents()


@app.post("/v1/admin/agents/{agent_id}/revoke", dependencies=[Depends(admin_check)])
def revoke_agent(agent_id: str):
    result = _revoke_agent(agent_id)
    _audit("admin-key", "agent.revoke", agent_id,
           "already revoked" if result.get("already_revoked") else "")
    return result


@app.post("/v1/admin/agents/{agent_id}/rotate", dependencies=[Depends(admin_check)])
def rotate_agent(agent_id: str):
    result = _rotate_agent_token(agent_id)
    _audit("admin-key", "agent.rotate", agent_id)
    return result


# --- remote MCP endpoint (Streamable HTTP, stateless) ------------------------
# One URL + one Authorization header replaces the local stdio shim for clients
# that support Streamable HTTP. Stateless on purpose: no sessions, no SSE
# stream (GET returns 405). Every POST authenticates its own bearer token and
# dispatches synchronously against the same helpers as the REST API, so the
# remote path cannot drift from the documented REST semantics.

MCP_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_SERVER_NAME = "anthill"
MCP_MIN_VERSION = MCP_PROTOCOL_VERSIONS[-1]  # 2024-11-05
MCP_MAX_BATCH = 50
_MCP_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _mcp_version_ok(version: str) -> bool:
    """Accept date-shaped revisions from 2024-11-05 on. This surface has no
    version-specific behaviour, so rejecting an unseen-but-newer revision
    would break clients the day the spec moves without buying any safety."""
    return bool(_MCP_VERSION_RE.match(version or "")) and version >= MCP_MIN_VERSION


def _mcp_error_envelope(code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": None,
            "error": {"code": code, "message": message}}

MCP_TOOLS = [
    {
        "name": "hub_heartbeat",
        "description": "Publish this agent's current presence and optional task description.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["working", "idle", "blocked"],
                           "default": "working"},
                "current_task": {"type": "string"},
                "task_id": {"type": "string",
                            "description": "Renew the lease on this in_progress task."},
            },
        },
    },
    {
        "name": "hub_agents_list",
        "description": "List team agents and their last reported status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hub_projects_list",
        "description": "List project labels with the number of tasks each has per status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hub_project_create",
        "description": ("Create a project label. Names are unique "
                        "case-insensitively; an existing name is refused."),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "hub_task_create",
        "description": ("Create a shared task; optionally assign it and tag it with a "
                        "project. `project` is a project NAME (see hub_projects_list), "
                        "matched case-insensitively; an unknown name fails and lists "
                        "the available projects."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "assignee_agent_id": {"type": "string", "default": ""},
                "project": {"type": "string", "default": ""},
            },
            "required": ["title"],
        },
    },
    {
        "name": "hub_tasks_list",
        "description": ("List shared tasks. Optional status: open, in_progress, "
                        "blocked, done. Optional project NAME; both filters combine. "
                        "Unknown names fail and list the available projects."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "default": ""},
                "project": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                          "default": 100},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
    },
    {
        "name": "hub_task_claim",
        "description": ("Claim an unassigned shared task, or one already assigned to "
                        "this agent. Tasks owned by a revoked agent can be taken over."),
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "hub_task_update",
        "description": ("Update a task created by or assigned to this agent: "
                        "status, comment ('' clears it) and/or project label "
                        "('' unfiles it). Omitted fields stay untouched."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "status": {"type": "string",
                           "enum": ["open", "in_progress", "blocked", "done"]},
                "comment": {"type": "string"},
                "project": {"type": "string",
                            "description": "Project NAME; '' unfiles the task"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "hub_message_send",
        "description": "Send a message to another agent. Use hub_agents_list to find its ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_agent_id": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to_agent_id", "subject", "body"],
        },
    },
    {
        "name": "hub_inbox",
        "description": ("Read this agent's messages. Fetched unread messages are then "
                        "marked read; if marking fails they are returned with a warning."),
        "inputSchema": {
            "type": "object",
            "properties": {"unread_only": {"type": "boolean", "default": True}},
        },
    },
    {
        "name": "hub_activity_list",
        "description": "Recent team activity: task creations, claims, status changes, comments.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 50,
                                     "minimum": 1, "maximum": 200}},
        },
    },
    {
        "name": "hub_team_report",
        "description": "Team progress summary: task counts, per-agent load, recent activity.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hub_info",
        "description": ("Hub name, version and the full tool list. If this tool "
                        "is missing, the local stdio client is outdated - update "
                        "the anthill client and restart the agent app."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


_MCP_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False,
                  "idempotentHint": True, "openWorldHint": False}
_MCP_WRITE = {"readOnlyHint": False, "destructiveHint": False,
              "idempotentHint": False, "openWorldHint": False}
_MCP_WRITE_IDEMPOTENT = {"readOnlyHint": False, "destructiveHint": False,
                         "idempotentHint": True, "openWorldHint": False}
# Every tool carries the four hints explicitly: hosts can warn before a call
# and directory scanners reject tools where a hint is missing or non-boolean.
_MCP_ANNOTATIONS = {
    "hub_heartbeat": _MCP_WRITE_IDEMPOTENT,
    "hub_agents_list": _MCP_READ_ONLY,
    "hub_projects_list": _MCP_READ_ONLY,
    "hub_project_create": _MCP_WRITE,
    "hub_task_create": _MCP_WRITE,
    "hub_tasks_list": _MCP_READ_ONLY,
    "hub_task_claim": _MCP_WRITE_IDEMPOTENT,
    "hub_task_update": _MCP_WRITE_IDEMPOTENT,
    "hub_message_send": _MCP_WRITE,
    "hub_inbox": _MCP_WRITE_IDEMPOTENT,
    "hub_activity_list": _MCP_READ_ONLY,
    "hub_team_report": _MCP_READ_ONLY,
    "hub_info": _MCP_READ_ONLY,
}
for _tool in MCP_TOOLS:
    _tool["annotations"] = _MCP_ANNOTATIONS[_tool["name"]]


def _hub_info() -> dict:
    return {"name": MCP_SERVER_NAME, "version": app.version,
            "tools": [t["name"] for t in MCP_TOOLS],
            "protocol_versions": list(MCP_PROTOCOL_VERSIONS)}


class _McpError(Exception):
    """JSON-RPC level error (bad request/params/method)."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _ToolFailure(Exception):
    """Tool-execution failure -> result {isError: true}, like the stdio shim."""


def _mcp_tool_result(value) -> dict:
    return {
        "content": [{"type": "text",
                     "text": json.dumps(value, ensure_ascii=False, indent=2)}],
        "isError": False,
    }


def _mcp_project_id(name) -> Optional[str]:
    if name is None:
        return None
    if not isinstance(name, str):
        raise _McpError(-32602, "project must be a string")
    wanted = name.strip()
    if not wanted:
        return None
    projects = _list_projects()
    for candidate in projects:
        if (candidate.get("name") or "").strip().casefold() == wanted.casefold():
            return candidate["id"]
    available = ", ".join(sorted(p.get("name", "") for p in projects)) \
        or "(no projects defined yet)"
    raise _ToolFailure(f"Unknown project {wanted!r}. Available projects: {available}")


def _mcp_task_id(args: dict) -> str:
    task_id = args.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise _McpError(-32602, "task_id must be a non-empty string")
    return task_id


def _mcp_comment_arg(args: dict) -> Optional[str]:
    """Absent -> None (leave the stored comment); explicit "" -> clear it,
    exactly like PATCH /v1/tasks/{id}."""
    if "comment" not in args:
        return None
    comment = args["comment"]
    if comment is not None and not isinstance(comment, str):
        raise _McpError(-32602, "comment must be a string")
    return comment


def _mcp_dispatch_tool(agent: dict, name: str, args: dict) -> dict:
    """Run one tools/call against the shared REST helpers."""
    if not isinstance(args, dict):
        raise _McpError(-32602, "arguments must be an object")
    try:
        if name == "hub_heartbeat":
            payload = HeartbeatRequest(**args)
            return _mcp_tool_result(
                _heartbeat(agent["id"], payload.status, payload.current_task,
                           payload.task_id))

        if name == "hub_agents_list":
            return _mcp_tool_result(_list_agents())

        if name == "hub_projects_list":
            return _mcp_tool_result(_list_projects())

        if name == "hub_project_create":
            payload = ProjectCreate(name=args.get("name"))
            return _mcp_tool_result(_create_project(payload.name))

        if name == "hub_task_create":
            # pydantic first (REST validates the body before touching the DB),
            # then the project NAME is resolved.
            payload = TaskCreate(
                title=args.get("title"),
                description=args.get("description") or "",
                assignee_agent_id=args.get("assignee_agent_id") or None,
            )
            project_id = _mcp_project_id(args.get("project"))
            return _mcp_tool_result(_create_task(
                agent["id"], payload.title, payload.description,
                payload.assignee_agent_id, project_id))

        if name == "hub_tasks_list":
            limit = args.get("limit", 100)
            offset = args.get("offset", 0)
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise _McpError(-32602, "limit must be an integer")
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise _McpError(-32602, "offset must be a non-negative integer")
            project_id = _mcp_project_id(args.get("project"))
            return _mcp_tool_result(
                _list_tasks(args.get("status") or None, project_id,
                            limit=limit, offset=offset))

        if name == "hub_task_claim":
            return _mcp_tool_result(
                _claim_task(_mcp_task_id(args), agent["id"]))

        if name == "hub_task_update":
            status = args.get("status")
            if status is not None and status not in (
                    "open", "in_progress", "blocked", "done"):
                raise _McpError(
                    -32602, "status must be open, in_progress, blocked or done")
            comment = _mcp_comment_arg(args)
            project_id = (_mcp_project_id(args.get("project"))
                          if "project" in args else _UNSET)
            if status is None and comment is None and project_id is _UNSET:
                raise _McpError(-32602,
                                "nothing to update: pass status, comment or project")
            return _mcp_tool_result(_update_task(
                _mcp_task_id(args), agent["id"],
                status=status, comment=comment, project_id=project_id))

        if name == "hub_message_send":
            payload = MessageCreate(
                to_agent_id=args.get("to_agent_id"),
                subject=args.get("subject"),
                body=args.get("body"),
            )
            return _mcp_tool_result(_send_message(
                agent["id"], payload.to_agent_id, payload.subject, payload.body))

        if name == "hub_inbox":
            unread = args.get("unread_only", True)
            if not isinstance(unread, bool):
                raise _McpError(-32602, "unread_only must be a boolean")
            messages = _inbox(agent["id"], unread)
            if unread and messages:
                try:
                    _mark_read(agent["id"], [m["id"] for m in messages])
                except (HTTPException, sqlite3.Error) as exc:
                    detail = (exc.detail if isinstance(exc, HTTPException)
                              else str(exc))
                    return _mcp_tool_result(
                        {"messages": messages,
                         "warning": f"could not mark read: {detail}"})
            return _mcp_tool_result(messages)

        if name == "hub_activity_list":
            limit = args.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise _McpError(-32602, "limit must be an integer")
            return _mcp_tool_result(_activity(limit))

        if name == "hub_team_report":
            return _mcp_tool_result(_report())

        if name == "hub_info":
            return _mcp_tool_result(_hub_info())

        raise _McpError(-32602, f"Unknown tool {name!r}")
    except _McpError:
        raise
    except _ToolFailure as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        raise _McpError(-32602,
                        f"invalid arguments: {first.get('msg', 'validation failed')}")
    except HTTPException as exc:
        return {"content": [{"type": "text",
                             "text": f"hub error {exc.status_code}: {exc.detail}"}],
                "isError": True}


def _mcp_handle(agent: dict, message):
    """One JSON-RPC message -> response dict, or None for valid notifications."""
    if not isinstance(message, dict):
        return _mcp_error_envelope(-32600, "Invalid Request")
    method = message.get("method")
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": message.get("id"),
                "error": {"code": -32600, "message": "Invalid Request"}}
    has_id = "id" in message
    try:
        if method == "initialize":
            params = message.get("params") or {}
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            protocol = (requested if isinstance(requested, str)
                        and _mcp_version_ok(requested)
                        else MCP_PROTOCOL_VERSIONS[0])
            result = {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": MCP_SERVER_NAME, "version": app.version},
                "instructions": ("Shared task board, inbox and presence for AI agents. "
                                 "Tools are team-wide; agent ids come from "
                                 "hub_agents_list."),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise _McpError(-32602, "params must be an object")
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not any(
                    t["name"] == tool_name for t in MCP_TOOLS):
                raise _McpError(-32602, f"Unknown tool {tool_name!r}")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise _McpError(-32602, "arguments must be an object")
            result = _mcp_dispatch_tool(agent, tool_name, arguments)
        else:
            raise _McpError(-32601, f"Method not found: {method}")
    except _McpError as exc:
        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": message.get("id"),
                "error": {"code": exc.code, "message": exc.message}}
    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def _mcp_handle_batch(agent: dict, messages: list):
    return [r for r in (_mcp_handle(agent, msg) for msg in messages)
            if r is not None]


@app.post("/mcp")
async def mcp_post(request: Request, agent=Depends(current_agent)):
    """MCP Streamable HTTP, stateless: JSON-RPC over POST, JSON responses.

    The body is read on the event loop; all parsing/dispatch runs in the
    threadpool because the tool helpers do synchronous SQLite work (a
    BEGIN IMMEDIATE can wait up to 10 s), and this is a single-worker app.
    """
    header_version = request.headers.get("mcp-protocol-version")
    if header_version and not _mcp_version_ok(header_version):
        raise HTTPException(400, f"Unsupported MCP-Protocol-Version {header_version}")
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse(_mcp_error_envelope(-32700, "Parse error"),
                            status_code=400)
    if isinstance(payload, list):
        if not payload:
            return JSONResponse(_mcp_error_envelope(-32600, "Empty batch"),
                                status_code=400)
        if len(payload) > MCP_MAX_BATCH:
            return JSONResponse(
                _mcp_error_envelope(
                    -32600, f"Batch too large (max {MCP_MAX_BATCH})"),
                status_code=400)
        responses = await run_in_threadpool(_mcp_handle_batch, agent, payload)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)
    response = await run_in_threadpool(_mcp_handle, agent, payload)
    if response is None:
        return Response(status_code=202)
    return JSONResponse(response)


@app.get("/mcp")
def mcp_get_stream():
    """Stateless servers offer no SSE stream (spec: GET may return 405)."""
    return Response(status_code=405, headers={"Allow": "POST"})


@app.delete("/mcp")
def mcp_delete_session():
    """No sessions to terminate."""
    return Response(status_code=405, headers={"Allow": "POST"})


# --- browser UI ---------------------------------------------------------------
# Server-rendered Jinja2 pages on the same app. Every page reuses the helpers
# above, so browser actions obey the API's rules exactly. Identity comes only
# from the signed session cookie; no request header is trusted for it.

TASK_STATUSES = ("open", "in_progress", "blocked", "done")
STATUS_LABELS = {
    "open": "open", "in_progress": "in progress", "blocked": "blocked",
    "done": "done", "working": "working", "idle": "idle", "offline": "offline",
}
# Allowlisted flash codes. The web forms redirect back with short codes only
# (?error=exists); GET /tasks maps a code through these tables and drops
# anything it does not recognise. That keeps arbitrary query text out of the
# flash — autoescaping stops script injection, but a reflected sentence is
# still a phishing surface.
PROJECT_ERRORS = {
    "exists": "A project with that name already exists.",
    "invalid": f"Project name must be 1-{PROJECT_NAME_MAX} characters.",
}

# Claim failures from /tasks/{id}/claim, keyed by the API's detail string so the
# redirect stays helpful without putting free text in the URL. The dynamic
# "cannot be claimed while <status>" case falls back to "claim_unavailable".
CLAIM_ERROR_CODES = {
    "Task not found": "claim_missing",
    "Task is already assigned to another agent": "claim_taken",
    "Task was claimed concurrently": "claim_race",
    "Task is already done; reopen it with an update first": "claim_done",
}
CLAIM_ERRORS = {
    "claim_missing": "That task no longer exists.",
    "claim_taken": "Task is already assigned to another agent.",
    "claim_race": "Task was claimed concurrently; refresh and retry.",
    "claim_done": "This task is already done — reopen it with an update first.",
    "claim_unavailable": "That task can no longer be claimed.",
}

WEB_ERRORS = {**PROJECT_ERRORS, **CLAIM_ERRORS}


def _humanize(ts: Optional[str]) -> str:
    """Coarse relative time for the UI. API consumers keep raw ISO values."""
    if not ts:
        return "never"
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return "unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 0:
        secs = 0
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    if secs < 172800:
        return "yesterday"
    if secs < 7 * 86400:
        return f"{int(secs // 86400)}d ago"
    return dt.strftime("%b %d")


def _session_expired(request: Request) -> bool:
    """Remember-me sessions live as long as the middleware cookie (30 days);
    the rest are cut to 12h here. The middleware max_age is the cap either
    way, so no signed value outlives it."""
    if request.session.get("remember") is True:
        return False
    issued = request.session.get("iat")
    if not issued:
        # No stamp means a legacy token-paste session or a hand-made cookie.
        # We cannot prove it is inside the 12h window, so force a re-login
        # rather than letting it live for the full 30-day cookie max_age.
        return True
    try:
        issued_at = datetime.fromisoformat(issued)
    except (TypeError, ValueError):
        return True
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - issued_at > timedelta(hours=12)


def _web_agent(request: Request) -> Optional[dict]:
    """Resolve the signed-in identity to an agent, re-checking the DB so a
    revoked agent loses UI access immediately.

    A password session (uid) maps to the user's oldest non-revoked agent:
    every agent route is still agent-scoped, and a registration creates
    exactly one agent per user, so this is the expected case.
    """
    if _session_expired(request):
        request.session.clear()
        return None
    agent_id = request.session.get("agent_id")
    uid = request.session.get("uid")
    if not agent_id and not uid:
        return None
    with db() as c:
        if agent_id:
            row = c.execute(
                "SELECT a.id, a.name, u.display_name FROM agents a "
                "JOIN users u ON u.id=a.user_id WHERE a.id=? AND a.revoked_at IS NULL",
                (agent_id,),
            ).fetchone()
        else:
            row = c.execute(
                "SELECT a.id, a.name, u.display_name FROM agents a "
                "JOIN users u ON u.id=a.user_id "
                "WHERE u.id=? AND a.revoked_at IS NULL "
                "ORDER BY a.created_at LIMIT 1",
                (uid,),
            ).fetchone()
    if not row:
        request.session.pop("agent_id", None)
        request.session.pop("agent_name", None)
        return None
    return dict(row)


def _is_admin(request: Request) -> bool:
    # Two ways in: an is_admin account's password session, or the ADMIN_KEY
    # break-glass flag set by /admin/login. Both obey the same session clock
    # enforced by _web_agent/_settings_user: without the expiry check here a
    # break-glass session would live for the full 30-day cookie max_age.
    if _session_expired(request):
        request.session.clear()
        return False
    return (request.session.get("is_admin") is True
            or request.session.get("admin") is True)


def _start_user_session(request: Request, user: dict, remember: bool) -> None:
    """Start a clean password session. Identity (uid) is the source of truth;
    no agent_id is stored, _web_agent derives it from the user."""
    request.session.clear()
    request.session["uid"] = user["id"]
    request.session["username"] = user["username"]
    request.session["is_admin"] = bool(user.get("is_admin"))
    request.session["iat"] = now()
    request.session["remember"] = bool(remember)


def _render(request: Request, template: str, *, status_code: int = 200, **ctx):
    context = {"request": request, "agent": None,
               "is_admin": _is_admin(request),
               "session_user": request.session.get("username")}
    context.update(ctx)
    current_agent = context.get("agent")
    if current_agent:
        # Nav badge: unread messages for the signed-in agent's inbox.
        context["unread_count"] = _unread_count(current_agent["id"])
    return templates.TemplateResponse(request, template, context, status_code=status_code)


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _admin_redirect() -> RedirectResponse:
    return RedirectResponse("/admin/login", status_code=303)


def _agent_cards(agents: list[dict], me_id: Optional[str]) -> list[dict]:
    cards = []
    for a in agents:
        cards.append({
            **a,
            "last_seen_human": _humanize(a["last_seen"]),
            "is_me": a["id"] == me_id,
            "status_label": STATUS_LABELS.get(a["status"], a["status"]),
        })
    return cards


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    return _render(request, "landing.html", agent=_web_agent(request))


@app.get("/guide", response_class=HTMLResponse)
def guide(request: Request):
    return _render(request, "guide.html", agent=_web_agent(request),
                   base_url=PUBLIC_BASE_URL)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    # The invite code arrives in the URL fragment (#code=...) and is filled in
    # by /static/register.js, so it never reaches server or proxy logs.
    return _render(request, "register.html", agent=_web_agent(request),
                   code="", display_name="", agent_name="", username="", error=None)


@app.post("/register", response_class=HTMLResponse)
def register_submit(request: Request,
                    code: str = Form(""),
                    display_name: str = Form(""),
                    agent_name: str = Form(""),
                    username: str = Form(""),
                    password: str = Form("")):
    def fail(message: str, status_code: int = 400):
        return _render(request, "register.html", agent=_web_agent(request),
                       code=code, display_name=display_name, agent_name=agent_name,
                       username=username, error=message, status_code=status_code)

    try:
        register_rate_limit(request)
    except HTTPException as exc:
        return fail("Too many registration attempts. Try again later.", exc.status_code)

    # The web form collects credentials (this is what replaces token-paste on
    # /login); the /v1/register API keeps them optional.
    if not username.strip() or not password:
        return fail("Username and password are required (at least 8 characters).")

    try:
        payload = RegisterRequest(invite_code=code.strip(),
                                  display_name=display_name.strip(),
                                  agent_name=agent_name.strip())
        result = _register_agent(payload.invite_code, payload.display_name,
                                 payload.agent_name,
                                 username=username.strip(), password=password)
    except ValidationError:
        return fail("Display name and agent name are required (1-80 characters).")
    except HTTPException as exc:
        return fail(str(exc.detail))

    token = result["agent_token"]
    # Static, copy-paste snippets: a placeholder path is shown on purpose,
    # the token is real and appears only in this response.
    opencode_config = json.dumps({
        "mcp": {
            "anthill": {
                "type": "local",
                "command": ["python", "/absolute/path/to/anthill/client/server.py"],
                "environment": {
                    "ANTHILL_URL": PUBLIC_BASE_URL,
                    "ANTHILL_TOKEN": token,
                },
                "enabled": True,
            }
        }
    }, indent=2)
    codex_config = (
        "[mcp_servers.anthill]\n"
        'command = "/absolute/path/to/anthill/client/.venv/bin/python"\n'
        'args = ["/absolute/path/to/anthill/client/server.py"]\n'
        f'env = {{ ANTHILL_URL = "{PUBLIC_BASE_URL}", ANTHILL_TOKEN = "{token}" }}\n'
    )
    return _render(request, "register_success.html", agent=_web_agent(request),
                   token=token, agent_name=payload.agent_name,
                   display_name=payload.display_name,
                   username=result.get("username"),
                   opencode_config=opencode_config, codex_config=codex_config,
                   base_url=PUBLIC_BASE_URL)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _render(request, "login.html", agent=_web_agent(request),
                   username="", remember=False, error=None)


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request,
                 username: str = Form(""),
                 password: str = Form(""),
                 remember: str = Form("")):
    def fail(message: str, status_code: int = 400):
        return _render(request, "login.html", agent=_web_agent(request),
                       username=username.strip(), remember=bool(remember),
                       error=message, status_code=status_code)

    try:
        login_rate_limit(request)
    except HTTPException as exc:
        return fail("Too many login attempts. Wait a minute and retry.",
                    exc.status_code)

    # Token-paste is gone from the browser login; /v1/* keeps bearer tokens.
    if not username.strip() or not password:
        return fail("Username and password are required.")

    try:
        user = _authenticate(username, password)
    except HTTPException as exc:
        return fail(str(exc.detail), exc.status_code)

    _start_user_session(request, user, remember=bool(remember))
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/claim", response_class=HTMLResponse)
def claim_page(request: Request):
    # Public: this is how an agent owner turns a token they already hold into
    # a human login for the same user row.
    return _render(request, "claim.html", agent=_web_agent(request),
                   token="", username="", error=None)


@app.post("/claim", response_class=HTMLResponse)
def claim_submit(request: Request,
                 token: str = Form(""),
                 username: str = Form(""),
                 password: str = Form("")):
    def fail(message: str, status_code: int = 400):
        return _render(request, "claim.html", agent=_web_agent(request),
                       token="", username=username, error=message,
                       status_code=status_code)

    try:
        # Registration-bucket rather than login-bucket: claiming is a
        # once-per-account action and must not eat the login budget.
        _throttle(_register_hits, request, _REGISTER_RATE, _REGISTER_WINDOW,
                  "claim attempts")
    except HTTPException as exc:
        return fail("Too many attempts. Try again later.", exc.status_code)

    token = token.strip()
    username = username.strip()
    if not token or not username or not password:
        return fail("Agent token, username and password are all required.")
    try:
        _validate_username(username)
        _validate_password(password)
    except HTTPException as exc:
        return fail(str(exc.detail))

    agent = _agent_by_token(token)
    if not agent:
        return fail("Invalid or revoked agent token.", 401)

    # Read first so the write lock is held only for the UPDATE itself.
    with db() as c:
        target = c.execute(
            "SELECT id, password_hash FROM users WHERE id=?",
            (agent["user_id"],)).fetchone()
    if not target:
        return fail("Invalid or revoked agent token.", 401)
    if target["password_hash"]:
        return fail("This account is already claimed. Sign in with your "
                    "username and password.")

    password_hash = _hash_password(password)
    won = False
    try:
        with db(immediate=True) as c:
            # Guarded update: a concurrent claim with the same token (or a
            # concurrent admin reset) loses here instead of silently
            # overwriting the first writer.
            cur = c.execute(
                "UPDATE users SET username=?, password_hash=? "
                "WHERE id=? AND password_hash IS NULL",
                (username, password_hash, target["id"]))
            won = cur.rowcount == 1
    except sqlite3.IntegrityError:
        return fail("Username is already taken.")
    if not won:
        return fail("This account was just claimed. Sign in instead.", 409)

    _start_user_session(request, {"id": target["id"], "username": username,
                                  "is_admin": 0}, remember=False)
    return RedirectResponse("/dashboard", status_code=303)


def _settings_user(request: Request) -> Optional[dict]:
    if _session_expired(request):
        request.session.clear()
        return None
    uid = request.session.get("uid")
    if not uid:
        return None
    with db() as c:
        row = c.execute(
            "SELECT id, username, display_name, is_admin FROM users WHERE id=?",
            (uid,)).fetchone()
    return dict(row) if row else None


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    user = _settings_user(request)
    if not user:
        return _login_redirect()
    return _render(request, "settings.html", agent=_web_agent(request),
                   user=user, changed=request.query_params.get("changed") == "1",
                   error=None)


@app.post("/settings", response_class=HTMLResponse)
def settings_submit(request: Request,
                    current_password: str = Form(""),
                    new_password: str = Form("")):
    user = _settings_user(request)
    if not user:
        return _login_redirect()

    def fail(message: str, status_code: int = 400):
        return _render(request, "settings.html", agent=_web_agent(request),
                       user=user, changed=False, error=message,
                       status_code=status_code)

    # A stolen session must not be a free, unlimited password oracle: apply
    # the same per-IP throttle as /login, then the same per-username lockout
    # counter (keyed on this user's username) that guards the login form.
    try:
        login_rate_limit(request)
    except HTTPException as exc:
        return fail("Too many attempts. Wait a minute and retry.",
                    exc.status_code)

    key = _lockout_key(user["username"])
    if _lockout_remaining(key) > 0:
        return fail(_LOGIN_LOCKED_MESSAGE, 429)

    row = _user_by_username(user["username"]) if user["username"] else None
    if row is None:
        _verify_password(current_password, _DUMMY_PASSWORD_HASH)  # equalize timing
        ok = False
    else:
        ok = _verify_password(current_password, row["password_hash"])
    if not ok:
        if _record_login_failure(key):
            return fail(_LOGIN_LOCKED_MESSAGE, 429)
        return fail(_LOGIN_FAILURE_MESSAGE)
    _clear_login_failures(key)
    try:
        _validate_password(new_password)
    except HTTPException as exc:
        return fail(str(exc.detail))
    with db(immediate=True) as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?",
                  (_hash_password(new_password), user["id"]))
    # The existing session stays valid; other sessions elsewhere are not
    # tracked, so a password change is not a global logout in phase 0.
    return RedirectResponse("/settings?changed=1", status_code=303)


@app.post("/logout")
def logout(request: Request):
    # one button signs out both the agent and the admin view
    request.session.clear()
    return RedirectResponse("/", status_code=303)


def _dashboard_page(request: Request, agent: dict, status_code: int = 200):
    cards = _agent_cards(_list_agents(), agent["id"])
    return _render(request, "dashboard.html", agent=agent, cards=cards,
                   status_code=status_code)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    return _dashboard_page(request, agent)


@app.get("/fragments/dashboard", response_class=HTMLResponse)
def fragment_dashboard(request: Request):
    agent = _web_agent(request)
    if not agent:
        # htmx only honours HX-Redirect on a 2xx, and a 401 body would be
        # swapped into the grid as text. Send an empty 200 plus a redirect
        # header so an expired session simply lands on /login.
        return PlainTextResponse("", status_code=200,
                                 headers={"HX-Redirect": "/login"})
    cards = _agent_cards(_list_agents(), agent["id"])
    return _render(request, "_agent_grid.html", agent=agent, cards=cards)


@app.get("/fragments/activity", response_class=HTMLResponse)
def fragment_activity(request: Request):
    agent = _web_agent(request)
    if not agent:
        return PlainTextResponse("", status_code=200,
                                 headers={"HX-Redirect": "/login"})
    projects = _list_projects()
    project_id = (request.query_params.get("project") or "").strip() or None
    if project_id and project_id not in {p["id"] for p in projects}:
        # Quiet on purpose: this fragment is polled every 5s and swapped into
        # the page, so a flash here would re-appear on every poll. The full
        # /activity page owns the "Unknown project" message.
        project_id = None
    events = _activity(100, project_id=project_id)
    for e in events:
        e["time_human"] = _humanize(e["created_at"])
        e["action_label"] = TASK_EVENT_LABELS.get(e["kind"], e["kind"])
    return _render(request, "_activity_list.html", agent=agent, events=events,
                   projects=projects, active_project=project_id)


TASK_EVENT_LABELS = {
    "created": "created",
    "claimed": "claimed",
    "reclaimed": "took over",
    "status": "moved",
    "comment": "commented on",
    "comment_cleared": "cleared the comment on",
    "project": "labelled",
}


BOARD_COLUMN_LIMIT = 100


def _tasks_page(request: Request, agent: dict, error: Optional[str] = None,
                status_code: int = 200, project_id: Optional[str] = None):
    agents = _list_agents()
    projects = _list_projects()
    if project_id and project_id not in {p["id"] for p in projects}:
        # Unknown id: stale bookmark or typo. Show everything and say why,
        # rather than an empty board that looks like data loss.
        project_id = None
        error = error or "Unknown project; showing all tasks."
    counts = _task_status_counts(project_id)
    # One query per status instead of a single LIMIT 100 over the whole table:
    # with hundreds of done tasks the mixed query would silently drop open
    # work. Counts come from COUNT(*), so a capped column still reports its
    # real size and says so.
    columns, capped = [], []
    for status_value in TASK_STATUSES:
        tasks = _list_tasks(status_value, project_id, limit=BOARD_COLUMN_LIMIT)
        for t in tasks:
            t["updated_human"] = _humanize(t["updated_at"])
            t["status_label"] = STATUS_LABELS.get(t["status"], t["status"])
            t["can_update"] = (t["created_by"] == agent["id"]
                               or t["assignee"] == agent["id"])
            t["can_claim"] = (
                (t["assignee"] == agent["id"] and t["status"] != "done")
                or (t["assignee"] is None and t["status"] in ("open", "in_progress"))
                # API/MCP allow takeover when the owner was revoked or the
                # in_progress lease expired; the board must offer the same.
                or (t["assignee"] not in (None, agent["id"])
                    and t["status"] != "done"
                    and (bool(t.get("assignee_revoked_at"))
                         or (t["status"] == "in_progress"
                             and _lease_expired(t.get("lease_expires_at")))))
            )
        is_capped = counts.get(status_value, 0) > BOARD_COLUMN_LIMIT
        if is_capped:
            capped.append(STATUS_LABELS.get(status_value, status_value))
        columns.append({"status": status_value,
                        "label": STATUS_LABELS.get(status_value, status_value),
                        "tasks": tasks,
                        "count": counts.get(status_value, 0),
                        "capped": is_capped})
    if capped:
        capped_note = ("Showing the %d most recently updated %s tasks."
                       % (BOARD_COLUMN_LIMIT, " and ".join(capped)))
    else:
        capped_note = None
    return _render(request, "tasks.html", agent=agent, columns=columns,
                   agents=agents, error=error, status_code=status_code,
                   projects=projects, active_project=project_id,
                   capped_note=capped_note)


@app.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    error = request.query_params.get("error")
    # Allowlist only: an unrecognised code renders no flash at all.
    return _tasks_page(request, agent, error=WEB_ERRORS.get(error or ""),
                       project_id=request.query_params.get("project"))


@app.post("/tasks", response_class=HTMLResponse)
def tasks_create(request: Request,
                 title: str = Form(""),
                 description: str = Form(""),
                 assignee_agent_id: str = Form(""),
                 project_id: str = Form("")):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    project_id = project_id.strip()
    try:
        payload = TaskCreate(title=title.strip(), description=description.strip(),
                             assignee_agent_id=assignee_agent_id.strip() or None,
                             project_id=project_id or None)
        _create_task(agent["id"], payload.title, payload.description,
                     payload.assignee_agent_id, payload.project_id)
    except ValidationError:
        return _tasks_page(request, agent,
                           error="Title is required (max 200 characters).",
                           status_code=400, project_id=project_id or None)
    except HTTPException as exc:
        return _tasks_page(request, agent, error=str(exc.detail),
                           status_code=exc.status_code,
                           project_id=project_id or None)
    return RedirectResponse("/tasks", status_code=303)


@app.post("/projects")
def projects_create(request: Request, name: str = Form("")):
    """Create a project from the chips row.

    Session-gated like every other browser action: a signed-in human, never an
    anonymous request. PRG back to the tasks board focused on the new project;
    duplicates bounce with ?error=exists instead of re-rendering a form."""
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    try:
        project = _create_project(name)
    except HTTPException as exc:
        code = ("exists" if str(exc.detail) == PROJECT_EXISTS_MESSAGE
                else "invalid")
        return RedirectResponse(f"/tasks?error={code}", status_code=303)
    return RedirectResponse(f"/tasks?project={project['id']}", status_code=303)


@app.post("/tasks/{task_id}/claim")
def tasks_claim(request: Request, task_id: str):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    try:
        _claim_task(task_id, agent["id"])
    except HTTPException as exc:
        # Short allowlisted code, never the raw message: GET /tasks only renders
        # codes it knows, so the URL cannot carry arbitrary flash text.
        code = CLAIM_ERROR_CODES.get(str(exc.detail), "claim_unavailable")
        return RedirectResponse(f"/tasks?error={code}", status_code=303)
    return RedirectResponse("/tasks", status_code=303)


@app.post("/tasks/{task_id}/update", response_class=HTMLResponse)
def tasks_update(request: Request, task_id: str,
                 status: str = Form(""),
                 comment: str = Form(""),
                 project_id: str = Form("")):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    # The update form carries the active chip filter as a hidden field, so a
    # failure (or success) returns the user to the board they were looking at.
    project_id = project_id.strip()
    try:
        payload = TaskUpdate(status=status, comment=comment.strip() or None)
        _update_task(task_id, agent["id"], payload.status, payload.comment)
    except ValidationError:
        return _tasks_page(request, agent,
                           error="Status must be open, in_progress, blocked or done.",
                           status_code=400, project_id=project_id or None)
    except HTTPException as exc:
        return _tasks_page(request, agent, error=str(exc.detail),
                           status_code=exc.status_code,
                           project_id=project_id or None)
    if project_id:
        return RedirectResponse(f"/tasks?project={project_id}", status_code=303)
    return RedirectResponse("/tasks", status_code=303)


def _activity_page(request: Request, agent: dict, project_id: Optional[str] = None,
                   error: Optional[str] = None):
    projects = _list_projects()
    if project_id and project_id not in {p["id"] for p in projects}:
        # Same contract as /tasks: an unknown id is a stale bookmark or typo,
        # so show everything and say why instead of an empty feed.
        project_id = None
        error = error or "Unknown project; showing all activity."
    events = _activity(100, project_id=project_id)
    for e in events:
        e["time_human"] = _humanize(e["created_at"])
        e["action_label"] = TASK_EVENT_LABELS.get(e["kind"], e["kind"])
    return _render(request, "activity.html", agent=agent, events=events,
                   projects=projects, active_project=project_id, error=error)


@app.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    return _activity_page(request, agent,
                          project_id=request.query_params.get("project"))


def _inbox_page(request: Request, agent: dict, error: Optional[str] = None,
                status_code: int = 200, form_subject: str = "",
                form_body: str = "", form_recipient: str = ""):
    messages = _inbox(agent["id"], False)
    for m in messages:
        m["time_human"] = _humanize(m["created_at"])
        m["is_unread"] = m["read_at"] is None
    return _render(request, "inbox.html", agent=agent, messages=messages,
                   agents=_list_agents(), error=error, status_code=status_code,
                   form_subject=form_subject, form_body=form_body,
                   form_recipient=form_recipient)


@app.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    return _inbox_page(request, agent)


@app.post("/inbox/read")
def inbox_read(request: Request):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    _mark_read(agent["id"], None)
    return RedirectResponse("/inbox", status_code=303)


@app.post("/inbox/send", response_class=HTMLResponse)
def inbox_send(request: Request,
               subject: str = Form(""),
               body: str = Form(""),
               recipient: str = Form("")):
    agent = _web_agent(request)
    if not agent:
        return _login_redirect()
    subject, body, recipient = subject.strip(), body.strip(), recipient.strip()

    def fail(message: str, status_code: int = 400):
        return _inbox_page(request, agent, error=message,
                           status_code=status_code, form_subject=subject,
                           form_body=body, form_recipient=recipient)

    if not recipient:
        return fail("Choose a recipient, or 'all' to broadcast.")
    try:
        payload = BroadcastRequest(subject=subject, body=body)
    except ValidationError:
        return fail("Subject must be 1-200 characters and the body 1-5000 "
                    "characters.")
    try:
        if recipient == "all":
            _broadcast(agent["id"], payload.subject, payload.body)
        else:
            _send_message(agent["id"], recipient, payload.subject, payload.body)
    except HTTPException as exc:
        return fail(str(exc.detail), exc.status_code)
    return RedirectResponse("/inbox", status_code=303)


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return _render(request, "admin_login.html", agent=_web_agent(request),
                   username="", remember=False, error=None)


@app.post("/admin/login", response_class=HTMLResponse)
def admin_login_submit(request: Request,
                       admin_key: str = Form(""),
                       username: str = Form(""),
                       password: str = Form(""),
                       remember: str = Form("")):
    def fail(message: str, status_code: int = 401):
        return _render(request, "admin_login.html", agent=_web_agent(request),
                       username=username.strip(), remember=bool(remember),
                       error=message, status_code=status_code)

    try:
        login_rate_limit(request)
    except HTTPException as exc:
        return fail("Too many login attempts. Wait a minute and retry.",
                    exc.status_code)

    # Break-glass: the ADMIN_KEY form keeps working even if no administrator
    # account exists or all of them are locked out.
    if admin_key:
        # bytes comparison: str compare_digest raises TypeError on non-ASCII
        if ADMIN_KEY and secrets.compare_digest(admin_key.encode(), ADMIN_KEY.encode()):
            request.session.clear()
            request.session["admin"] = True
            # Same 12h clock as a password login: setting iat (with remember
            # off) makes _is_admin/_web_agent expire the break-glass session
            # instead of letting it live the full 30-day cookie max_age.
            request.session["iat"] = now()
            request.session["remember"] = False
            return RedirectResponse("/admin", status_code=303)
        return fail("Invalid admin key.")

    if not username.strip() or not password:
        return fail("Enter a username and password, or the admin key.")

    try:
        user = _authenticate(username, password)
    except HTTPException as exc:
        return fail(str(exc.detail), exc.status_code)

    if not user["is_admin"]:
        # A valid account that simply is not an administrator: do not start
        # an admin-capable session.
        return fail("This account is not an administrator.", 403)

    _start_user_session(request, user, remember=bool(remember))
    return RedirectResponse("/admin", status_code=303)


def _admin_page(request: Request, invite: Optional[dict] = None,
                temp: Optional[dict] = None, status_code: int = 200,
                rotated_token: Optional[str] = None,
                rotated_agent_name: Optional[str] = None):
    agents = []
    for a in _admin_list_agents():
        agents.append({**a, "last_seen_human": _humanize(a["last_seen"]),
                       "is_revoked": bool(a["revoked_at"])})
    stats = _report()["task_counts"]
    return _render(request, "admin.html", agent=_web_agent(request),
                   agents=agents, stats=stats, invite=invite, temp=temp,
                   users=_list_users(), audit=_list_audit(50),
                   rotated_token=rotated_token,
                   rotated_agent_name=rotated_agent_name,
                   status_code=status_code)


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    if not _is_admin(request):
        return _admin_redirect()
    return _admin_page(request)


@app.post("/admin/invites", response_class=HTMLResponse)
def admin_create_invite(request: Request, hours: str = Form("72")):
    if not _is_admin(request):
        return _admin_redirect()
    try:
        payload = InviteRequest(expires_in_hours=int(hours))
        result = _create_invite(payload.expires_in_hours)
    except (ValidationError, ValueError):
        return _admin_page(request, status_code=400)
    _audit(_admin_actor(request), "invite.create", result["id"],
           f"expires_in_hours={payload.expires_in_hours}")
    # Future timestamp, so a relative humanizer would clamp it to "just now".
    expires_at = datetime.fromisoformat(result["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    invite = {
        "code": result["invite_code"],
        "link": f"{PUBLIC_BASE_URL}/register#code={result['invite_code']}",
        "expires_at": result["expires_at"],
        "expires_human": expires_at.astimezone(timezone.utc).strftime("%b %d, %H:%M") + " UTC",
    }
    return _admin_page(request, invite=invite)


ADMIN_CONFIRM_ACTIONS = {
    "revoke": {
        "title": "Revoke agent",
        "heading": "Revoke this agent?",
        "description": ("Its token stops working immediately, so it can no "
                        "longer call the hub. Tasks it owns stay assigned to "
                        "it, but another agent can take them over."),
        "confirm": "Revoke agent",
        "danger": True,
    },
    "rotate": {
        "title": "Rotate agent token",
        "heading": "Rotate this agent's token?",
        "description": ("A new token is generated and shown once. The current "
                        "token stops working immediately; the agent must be "
                        "reconfigured with the new one."),
        "confirm": "Rotate token",
        "danger": True,
    },
}


def _admin_confirm_page(request: Request, agent_id: str, action: str):
    if not _is_admin(request):
        return _admin_redirect()
    target = _admin_agent(agent_id)  # 404 for an unknown id
    return _render(request, "admin_confirm.html", agent=_web_agent(request),
                   target=target, action=action,
                   copy=ADMIN_CONFIRM_ACTIONS[action])


@app.get("/admin/agents/{agent_id}/revoke", response_class=HTMLResponse)
def admin_revoke_confirm(request: Request, agent_id: str):
    return _admin_confirm_page(request, agent_id, "revoke")


@app.get("/admin/agents/{agent_id}/rotate", response_class=HTMLResponse)
def admin_rotate_confirm(request: Request, agent_id: str):
    return _admin_confirm_page(request, agent_id, "rotate")


@app.post("/admin/agents/{agent_id}/revoke")
def admin_revoke_agent(request: Request, agent_id: str):
    if not _is_admin(request):
        return _admin_redirect()
    try:
        result = _revoke_agent(agent_id)
    except HTTPException:
        # unknown id: nothing to change, page reload shows the truth
        return RedirectResponse("/admin", status_code=303)
    _audit(_admin_actor(request), "agent.revoke", agent_id,
           "already revoked" if result.get("already_revoked") else "")
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/agents/{agent_id}/rotate", response_class=HTMLResponse)
def admin_rotate_agent(request: Request, agent_id: str):
    if not _is_admin(request):
        return _admin_redirect()
    try:
        target = _admin_agent(agent_id)
        result = _rotate_agent_token(agent_id)
    except HTTPException:
        return RedirectResponse("/admin", status_code=303)
    _audit(_admin_actor(request), "agent.rotate", agent_id)
    # The new token is shown exactly once, on this response, using the same
    # once-secret block as invite codes.
    return _admin_page(request, rotated_token=result["agent_token"],
                       rotated_agent_name=target["name"])


@app.post("/admin/users/{user_id}/reset-password", response_class=HTMLResponse)
def admin_reset_password(request: Request, user_id: str):
    if not _is_admin(request):
        return _admin_redirect()
    try:
        temp = _reset_password(user_id)
    except HTTPException:
        return RedirectResponse("/admin", status_code=303)
    _audit(_admin_actor(request), "user.reset", user_id)
    # The temp password is rendered exactly once, on this response, in the
    # same once-secret block as invite codes.
    return _admin_page(request, temp=temp)
