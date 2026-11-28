#!/usr/bin/env python3
"""Seed a v0-schema Anthill database (stdlib only).

Why this exists: the CI job "Upgrade (v0 volume -> migrations)" must prove that
an install created before schema versioning existed (PRAGMA user_version = 0,
no username/password columns, no projects table) still starts and upgrades.

The frozen v0 baseline is the SCHEMA string in server/app.py. This script
extracts that string from the source and applies it to a fresh SQLite file
rather than keeping a second copy here: a hand-copied schema would drift, and a
drift would make the job "pass" by upgrading something that is not v0.

Usage:
    python3 tests/seed_v0.py /tmp/anthill-v0/hub.sqlite3

It writes one user, one agent and one invite row - the shape a v0 install
holds - and exits non-zero if the parsed schema or the resulting database does
not look like v0. The parsed SCHEMA must also match the SHA-256 fingerprint
pinned below, so any edit to the frozen baseline fails instead of quietly
"upgrading" something that is no longer v0.

Refusing to clobber: seeding unlinks the target file (and its -wal/-shm). If the
target is named `hub.sqlite3`, the script refuses unless
ANTHILL_SEED_ALLOW_UNLINK=1 is set - that name is what a live install uses.

The file is left in `journal_mode=DELETE` state, so it is one self-contained
.sqlite3 with no -wal/-shm side files: the CI job copies exactly one file into
the docker volume.
"""
import hashlib
import os
import pathlib
import re
import sqlite3
import sys

# 24 hex chars, matching the ids a v0 install produced (secrets.token_hex(12)).
LEGACY_USER_ID = "111111111111111111111111"
LEGACY_AGENT_ID = "222222222222222222222222"
LEGACY_INVITE_ID = "333333333333333333333333"
LEGACY_TOKEN = "ant_v0_legacy_agent_token_for_upgrade_test"
LEGACY_INVITE_CODE = "ant_v0_legacy_invite_code_for_upgrade_test"
LEGACY_CREATED_AT = "2026-01-01T00:00:00+00:00"

# SHA-256 of the frozen v0 SCHEMA body (the text between the triple quotes).
# The marker checks below only prove a few strings are present or absent; a
# schema drift elsewhere (a new column, a new table such as `projects`) would
# slip through. The fingerprint makes any edit to the frozen baseline fail the
# job loudly: that is the point. Recomputing it to "fix" a red job means the
# baseline moved, and the upgrade test no longer tests v0.
V0_SCHEMA_SHA256 = "67245b8242f2c42a3625ad7597bc5c234a07eca2866cf1e4082e0b0f2502cd2d"



def sha256_hex(value):
    return hashlib.sha256(value.encode()).hexdigest()


def load_v0_schema(app_py):
    """Return the frozen v0 SCHEMA body out of server/app.py."""
    try:
        source = app_py.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit("cannot read %s: %s" % (app_py, exc))
    match = re.search(r'^SCHEMA\s*=\s*"""(?P<body>.*?)"""', source, re.S | re.M)
    if not match:
        raise SystemExit(
            "no SCHEMA = \"\"\"...\"\"\" block in %s; the upgrade test cannot "
            "seed a v0 database" % app_py)
    body = match.group("body")
    for marker in ("CREATE TABLE IF NOT EXISTS users",
                   "CREATE TABLE IF NOT EXISTS agents",
                   "CREATE TABLE IF NOT EXISTS invites"):
        if marker not in body:
            raise SystemExit("parsed SCHEMA lacks %r; refusing to seed" % marker)
    # v0 predates versioning and human credentials. If either appears in the
    # frozen baseline, the baseline moved and "v0" is no longer v0.
    if "ALTER TABLE" in body or "password_hash" in body or "user_version" in body:
        raise SystemExit(
            "parsed SCHEMA already contains post-v0 changes; refusing to seed")
    # v0 has no project labels: the table arrives with the v2 migration.
    if "projects" in body:
        raise SystemExit(
            "parsed SCHEMA mentions 'projects'; that is a post-v0 change")
    digest = hashlib.sha256(body.encode()).hexdigest()
    if digest != V0_SCHEMA_SHA256:
        raise SystemExit(
            "parsed SCHEMA fingerprint changed: %s != frozen v0 %s\n"
            "The v0 baseline in server/app.py was edited. If that was "
            "intentional, the upgrade job can no longer claim it starts from "
            "v0; review the frozen SCHEMA and update V0_SCHEMA_SHA256 in this "
            "script together with the migration test." % (digest, V0_SCHEMA_SHA256))
    return body


def seed(db_path, schema):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Start from nothing: a leftover file (or its WAL) would poison the test.
    # Except for the real hub database: unlinking `hub.sqlite3` inside a live
    # volume destroys the install, so that name needs an explicit opt-in.
    if (db_path.exists() and db_path.name == "hub.sqlite3"
            and os.environ.get("ANTHILL_SEED_ALLOW_UNLINK", "") != "1"):
        raise SystemExit(
            "refusing to overwrite %s: it is named like the live hub database.\n"
            "This script is destructive by design and only meant for a CI "
            "scratch directory. Set ANTHILL_SEED_ALLOW_UNLINK=1 if you really "
            "want to replace it." % db_path)
    for path in (db_path, pathlib.Path(str(db_path) + "-wal"),
                 pathlib.Path(str(db_path) + "-shm")):
        if path.exists():
            path.unlink()

    con = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executescript(schema)
        con.execute(
            "INSERT INTO users(id,display_name,created_at) VALUES(?,?,?)",
            (LEGACY_USER_ID, "Legacy User", LEGACY_CREATED_AT))
        con.execute(
            "INSERT INTO agents(id,user_id,name,token_hash,status,current_task,"
            "last_seen,created_at,revoked_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (LEGACY_AGENT_ID, LEGACY_USER_ID, "legacy-agent",
             sha256_hex(LEGACY_TOKEN), "idle", None, LEGACY_CREATED_AT,
             LEGACY_CREATED_AT, None))
        con.execute(
            "INSERT INTO invites(id,code_hash,expires_at,used_at) VALUES(?,?,?,?)",
            (LEGACY_INVITE_ID, sha256_hex(LEGACY_INVITE_CODE),
             "2026-01-02T00:00:00+00:00", None))
        # Fold the WAL back into the main file and drop the side files, so the
        # CI job can copy a single .sqlite3 into the volume.
        con.execute("PRAGMA journal_mode=DELETE")
    finally:
        con.close()


def verify(db_path):
    """Re-open the file (as a fresh process would) and insist it is v0."""
    con = sqlite3.connect(str(db_path), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version != 0:
            raise SystemExit("user_version=%d after seeding, expected 0" % version)
        user_cols = {row[1] for row in con.execute("PRAGMA table_info(users)")}
        if "username" in user_cols or "password_hash" in user_cols:
            raise SystemExit("users table already has credential columns: %s"
                             % sorted(user_cols))
        for table, expected in (("users", 1), ("agents", 1), ("invites", 1)):
            count = con.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
            if count != expected:
                raise SystemExit("%s has %d rows, expected %d"
                                 % (table, count, expected))
        agent = con.execute(
            "SELECT name, token_hash FROM agents WHERE id=?",
            (LEGACY_AGENT_ID,)).fetchone()
        if not agent or agent["token_hash"] != sha256_hex(LEGACY_TOKEN):
            raise SystemExit("seeded agent row is not readable as expected")
        return version
    finally:
        con.close()


def main(argv):
    if len(argv) != 2:
        print("usage: python3 tests/seed_v0.py <path/to/hub.sqlite3>",
              file=sys.stderr)
        return 2
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    app_py = pathlib.Path(os.environ.get(
        "ANTHILL_APP_PY", str(repo_root / "server" / "app.py")))
    db_path = pathlib.Path(argv[1]).resolve()

    schema = load_v0_schema(app_py)
    seed(db_path, schema)
    version = verify(db_path)

    print("seeded v0 database: %s" % db_path)
    print("  user_version=%d (pre-versioning install)" % version)
    print("  rows: 1 user, 1 agent, 1 invite")
    print("  user id=%s, agent id=%s (no username/password columns)"
          % (LEGACY_USER_ID, LEGACY_AGENT_ID))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
