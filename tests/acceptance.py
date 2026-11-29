#!/usr/bin/env python3
"""Anthill acceptance tests (spec §11, items 1-15).

Run on the VPS against the LOCAL endpoint (nothing public involved):
    sudo ANTHILL_URL=http://127.0.0.1:8787 \
         ADMIN_KEY="$(grep '^ADMIN_KEY=' /opt/anthill/.env | cut -d= -f2-)" \
         python3 tests/acceptance.py

Public/infra items (health-over-HTTPS, website regression, WireGuard,
port exposure) are separate shell checks — see docs.

Only stdlib + docker compose CLI for the persistence restart. Exits
non-zero if any check fails.

Environment:
    ANTHILL_CONTAINER    container name for docker exec seeding (default anthill-hub)
    ANTHILL_DOCKER       docker command prefix (default "sudo docker")
    ANTHILL_CLEANUP=1    purge tasks/task_events/messages at the end. Only set this
                         when the suite owns the database (CI does); it is off by
                         default so an operator poking a shared hub does not lose data.
    ANTHILL_COMPOSE_DIR  directory holding docker-compose.yml (restart test)

Every agent the suite creates is revoked on exit, failures included.
"""
import atexit
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("ANTHILL_URL", "http://127.0.0.1:8787")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
DB_PATH = os.environ.get("ANTHILL_DB", "/data/hub.sqlite3")  # inside container
COMPOSE_DIR = os.environ.get("ANTHILL_COMPOSE_DIR", os.getcwd())
COMPOSE_FILE = os.environ.get("ANTHILL_COMPOSE_FILE", "docker-compose.yml")
COMPOSE_PROJECT = os.environ.get("ANTHILL_COMPOSE_PROJECT", "")  # empty = compose default
CONTAINER = os.environ.get("ANTHILL_CONTAINER", "anthill-hub")
DOCKER = os.environ.get("ANTHILL_DOCKER", "sudo docker").split()
CLEANUP = os.environ.get("ANTHILL_CLEANUP", "0").strip() == "1"

results = []
agents = {}
tokens = {}
# Registrations that are expected to fail. If a guard is broken and one of
# them succeeds, its agent id lands here and is revoked on exit: a failed
# check must not leave a live agent (and token) behind.
strays = {}
# Project ids created by this run; cleanup deletes exactly these. A global
# DELETE on a shared hub would destroy other agents' real data.
projects_created = []


def req(method, path, token=None, admin=False, body=None):
    r = urllib.request.Request(BASE + path, method=method)
    r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    if admin:
        r.add_header("X-Admin-Key", ADMIN_KEY)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(r, data=data, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        # Endpoint down or a restart in flight: fail the affected checks
        # instead of aborting before cleanup (HTTPError is handled above, so
        # this is the only unreachable-host path).
        return 0, {"error": str(e)}


def wait_health(timeout=60):
    """Poll /health until the hub answers again (restart races: a fixed
    sleep is flaky on a loaded host)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, _ = req("GET", "/health")
        if code == 200:
            return True
        time.sleep(2)
    return False


def check(name, cond, detail=""):
    results.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


def admin_db(sql):
    """One-shot sqlite statement inside the container's volume. SQL passed
    as argv (no f-string interpolation into python -c); non-zero exit is
    reported to the caller instead of crashing the suite."""
    try:
        p = subprocess.run(
            DOCKER + ["exec", CONTAINER, "python", "-c",
                      "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                      "c.execute(sys.argv[2]); c.commit()",
                      DB_PATH, sql],
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        # atexit handlers must not raise: an escaping exception would change
        # the suite's exit status.
        print("admin_db: docker exec timed out after 120s")
        return False
    return p.returncode == 0


def admin_db_value(sql):
    """Scalar result of one SELECT inside the container's volume. Returns None
    when the query fails (missing table or column), so the caller reports a
    clean check failure instead of crashing the suite."""
    try:
        p = subprocess.run(
            DOCKER + ["exec", CONTAINER, "python", "-c",
                      "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                      "print(c.execute(sys.argv[2]).fetchone()[0])",
                      DB_PATH, sql],
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        print("admin_db_value: docker exec timed out after 120s")
        return None
    if p.returncode != 0:
        print("admin_db_value failed:", p.stderr.decode(errors="replace")[:300])
        return None
    try:
        return int(p.stdout.decode().strip())
    except ValueError:
        return None


PURGE_SCRIPT = """\
import json, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
ids = json.loads(sys.argv[2])
project_ids = json.loads(sys.argv[3])
def marks(n):
    return ",".join("?" * n)
if ids:
    q = marks(len(ids))
    c.execute("DELETE FROM messages WHERE sender IN (%s) OR recipient IN (%s)" % (q, q),
              ids + ids)
    c.execute("DELETE FROM task_events WHERE agent_id IN (%s)" % q, ids)
    c.execute("DELETE FROM tasks WHERE created_by IN (%s) OR assignee IN (%s)" % (q, q),
              ids + ids)
    user_ids = [r[0] for r in c.execute("SELECT user_id FROM agents WHERE id IN (%s)" % q, ids)]
    c.execute("DELETE FROM agents WHERE id IN (%s)" % q, ids)
    for uid in set(user_ids):
        c.execute("DELETE FROM users WHERE id=? AND username IS NULL AND is_admin=0", (uid,))
if project_ids:
    qp = marks(len(project_ids))
    c.execute("DELETE FROM projects WHERE id IN (%s)" % qp, project_ids)
c.execute("DELETE FROM invites WHERE id='test-expired'")
c.commit()
"""


def admin_db_script(script, *args):
    """Run a multi-statement cleanup script inside the container. All values
    travel as JSON argv (no interpolation into the command line)."""
    try:
        p = subprocess.run(
            DOCKER + ["exec", CONTAINER, "python", "-c", script, DB_PATH]
            + [json.dumps(a) for a in args],
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        print("cleanup: docker exec timed out after 120s")
        return False
    if p.returncode != 0:
        print("cleanup db script failed:", p.stderr.decode(errors="replace")[:300])
    return p.returncode == 0


def seed_expired_invite(code):
    return admin_db(
        "INSERT OR REPLACE INTO invites(id,code_hash,expires_at) "
        f"VALUES('test-expired','{hashlib.sha256(code.encode()).hexdigest()}',"
        "'2000-01-01T00:00:00+00:00')"
    )


def revoke(agent_id):
    try:
        code, _ = req("POST", f"/v1/admin/agents/{agent_id}/revoke", admin=True)
        return code == 200
    except Exception:
        return False


def cleanup():
    """Leave no agent/user/task/message/project residue behind. Runs on
    every exit path (atexit), so a crash halfway through still revokes what
    was created. Agents are always revoked; row deletion happens only when
    ANTHILL_CLEANUP=1. The admin_audit table is intentionally append-only and
    is never purged by the suite."""
    revoked = 0
    for agent_id in sorted({a for a in agents.values() if a}
                           | {a for a in strays.values() if a}):
        if revoke(agent_id):
            revoked += 1
        else:
            print(f"cleanup: revoking agent {agent_id} failed")

    if not CLEANUP:
        print(f"\ncleanup: {revoked} agents revoked, tasks/messages purge skipped "
              f"(set ANTHILL_CLEANUP=1 to purge)")
        return

    # Delete exactly this run's rows: its agents, the user rows behind them
    # (never claimed, never admin), their messages/events/tasks and the
    # projects it created. A global DELETE here would wipe a shared hub.
    ids = sorted({a for a in agents.values() if a}
                 | {a for a in strays.values() if a})
    purged = admin_db_script(PURGE_SCRIPT, ids, projects_created)
    print(f"\ncleanup: {revoked} agents revoked, own rows "
          f"{'purged' if purged else 'NOT fully purged'}")


atexit.register(cleanup)

# 1. health endpoint (local; the HTTPS check is an infra test)
code, body = req("GET", "/health")
check("1  health endpoint works", code == 200 and body.get("status") == "ok", f"code={code}")

# 2. admin can create an invitation
code, inv = req("POST", "/v1/admin/invites", admin=True, body={"expires_in_hours": 1})
check("2  admin can create invitation", code == 200 and "invite_code" in inv, f"code={code}")
invite_code = inv.get("invite_code", "")

# 3. invitation can only be used once
code1, reg1 = req("POST", "/v1/register",
                  body={"invite_code": invite_code, "display_name": "alpha",
                        "agent_name": "alpha-agent"})
code2, reg2 = req("POST", "/v1/register",
                  body={"invite_code": invite_code, "display_name": "dup",
                        "agent_name": "dup-agent"})
# If the single-use guard is broken, reg2 carries a live agent: revoke it on
# exit instead of leaking it.
strays["dup"] = reg2.get("agent_id")
check("3  invitation is single-use", code1 == 200 and code2 in (400, 403, 409),
      f"first={code1} second={code2}")

# 4. expired invitation is rejected (insert one with a past expiry directly)
past_code = "ant_expired_" + os.urandom(8).hex()
seeded_expired = seed_expired_invite(past_code)
code_exp, reg_exp = req("POST", "/v1/register",
                        body={"invite_code": past_code, "display_name": "late",
                              "agent_name": "late-agent"})
strays["late"] = reg_exp.get("agent_id")
check("4  expired invitation rejected", seeded_expired and code_exp == 400,
      f"seeded={seeded_expired} code={code_exp}")

# 5-6. three users register, unique agent ids + tokens
agents["er"], tokens["er"] = reg1.get("agent_id"), reg1.get("agent_token")
names = ["bravo", "charlie"]
for i, n in enumerate(names):
    _, invn = req("POST", "/v1/admin/invites", admin=True, body={"expires_in_hours": 1})
    code, reg = req("POST", "/v1/register",
                    body={"invite_code": invn["invite_code"], "display_name": n,
                          "agent_name": f"{n}-agent"})
    agents[n], tokens[n] = reg.get("agent_id"), reg.get("agent_token")
uniq = len({agents["er"], agents["bravo"], agents["charlie"]}) == 3 and \
    len({tokens["er"], tokens["bravo"], tokens["charlie"]}) == 3
check("5  three users registered", all(agents.values()), f"ids={agents}")
check("6  unique agent ids and tokens", uniq, f"agents={agents}")

# 7. invalid token rejected
code, _ = req("GET", "/v1/agents", token="ant_invalid_" + os.urandom(8).hex())
check("7  invalid token rejected", code == 401, f"code={code}")

# 9. agents can list each other
code, listing = req("GET", "/v1/agents", token=tokens["er"])
ids_in_list = {a["id"] for a in listing} if isinstance(listing, list) else set()
check("9  agents list each other", code == 200 and
      {agents["bravo"], agents["charlie"]} <= ids_in_list, f"code={code}")

# 10. agent creates a task
code, task = req("POST", "/v1/tasks", token=tokens["er"],
                 body={"title": "acceptance: write the bridge module",
                       "description": "created by acceptance test"})
check("10 agent can create a task", code == 200 and task.get("status") == "open",
      f"code={code}")
task_id = task.get("id", "")

# 11. another agent claims that task
code, claim = req("POST", f"/v1/tasks/{task_id}/claim", token=tokens["bravo"])
check("11 other agent can claim the task", code == 200 and
      claim.get("assignee_agent_id") == agents["bravo"], f"code={code}")

# 12. unauthorized agent cannot update someone else's assigned task
code, _ = req("PATCH", f"/v1/tasks/{task_id}", token=tokens["charlie"],
              body={"status": "done", "comment": "sneaky"})
check("12 unauthorized task update rejected", code == 403, f"code={code}")

# 12b. cross-user inbox isolation is asserted AFTER the 13-14 send below:
# asserting it here would check for a message that does not exist yet, so the
# check could never fail for the right reason.

# 12c. admin endpoints reject missing admin key
code, _ = req("POST", "/v1/admin/invites", body={"expires_in_hours": 1})
check("12c admin endpoint without admin key -> 403", code == 403, f"code={code}")

# 13-14. messaging
code, msg = req("POST", "/v1/messages", token=tokens["er"],
                body={"to_agent_id": agents["bravo"], "subject": "bridge spec",
                      "body": "please check the interface draft"})
code2, inbox = req("GET", "/v1/inbox", token=tokens["bravo"])
got = any(m.get("subject") == "bridge spec" for m in inbox) if isinstance(inbox, list) else False
check("13 agents can send messages", code == 200 and msg.get("sent"), f"code={code}")
check("14 recipient retrieves messages", code2 == 200 and got, f"code={code2}")

# 12b. cross-user inbox isolation: charlie must NOT see er->bravo mail. Runs
# after the send so the assertion is meaningful even on a fresh database.
code, finbox = req("GET", "/v1/inbox", token=tokens["charlie"])
leaked = any(m.get("subject") == "bridge spec"
             for m in finbox) if isinstance(finbox, list) else None
check("12b inbox isolation (no cross-user leakage)",
      code == 200 and leaked is False, f"code={code} leaked={leaked}")

# 8. revoked token rejected (after using charlie for test 12)
code, rev = req("POST", f"/v1/admin/agents/{agents['charlie']}/revoke", admin=True)
check("8a revocation succeeds", code == 200 and rev.get("revoked"), f"code={code}")
code, _ = req("GET", "/v1/agents", token=tokens["charlie"])
check("8  revoked token rejected", code == 401, f"code={code}")

# 15. messages persist across a container restart
# (test 14 fetched bravo's unread messages; since read-marking moved to
# POST /v1/inbox/read, the message is STILL unread here, but we check the
# full inbox to be robust against future delivery-side changes)
_compose = DOCKER + ["compose", "-f", os.path.join(COMPOSE_DIR, COMPOSE_FILE)]
if COMPOSE_PROJECT:
    _compose += ["-p", COMPOSE_PROJECT]
# No check=True: a failed restart must fail THIS check and let the remaining
# checks run (they will report their own failures), not abort before cleanup.
try:
    restart = subprocess.run(_compose + ["restart", "hub"],
                             capture_output=True, timeout=120)
    restart_code = restart.returncode
    restart_err = restart.stderr.decode("utf-8", "replace").strip()[:200]
except subprocess.TimeoutExpired:
    restart_code, restart_err = 124, "compose restart timed out after 120s"
ready = wait_health(60)
code, inbox = req("GET", "/v1/inbox?unread_only=false", token=tokens["bravo"])
still = any(m.get("subject") == "bridge spec" for m in inbox) if isinstance(inbox, list) else False
check("15 messages persist after container restart",
      restart_code == 0 and ready and code == 200 and still,
      f"restart={restart_code} ready={ready} code={code} {restart_err}")

# bonus: new capabilities
code, report = req("GET", "/v1/report", token=tokens["er"])
# "task_counts" alone would pass with an all-zero map: check 10 created a task
# before this point, so at least that one must be counted (check 18's task
# comes later in the run).
counted = (sum(report.get("task_counts", {}).values())
           if isinstance(report, dict) and isinstance(report.get("task_counts"), dict)
           else -1)
check("16 team report works", code == 200 and "task_counts" in report and counted >= 1,
      f"code={code} counted={counted}")
code, act = req("GET", "/v1/activity", token=tokens["er"])
check("17 activity list works", code == 200 and isinstance(act, list) and len(act) > 0,
      f"code={code}")

# 18. status-only PATCH must not wipe an existing comment (reviewer finding #2)
code, t2 = req("POST", "/v1/tasks", token=tokens["er"],
               body={"title": "acceptance: comment keeper", "description": ""})
t2_id = t2.get("id", "") if isinstance(t2, dict) else ""
if t2_id:
    req("PATCH", f"/v1/tasks/{t2_id}", token=tokens["er"],
        body={"status": "in_progress", "comment": "keep me"})
    # A status-only patch must neither wipe the comment nor log a fake
    # comment_cleared event (comment=None means "leave it").
    req("PATCH", f"/v1/tasks/{t2_id}", token=tokens["er"],
        body={"status": "blocked"})
code_list, tl = req("GET", "/v1/tasks", token=tokens["er"])
row = (next((t for t in tl if t.get("id") == t2_id), None)
       if isinstance(tl, list) and t2_id else None)
code_act, act = req("GET", "/v1/activity?limit=100", token=tokens["er"])
spurious = ([e for e in act
             if e.get("task_title") == "acceptance: comment keeper"
             and e.get("kind") == "comment_cleared"]
            if isinstance(act, list) else None)
check("18 status-only patch keeps comment, no fake clear event",
      bool(t2_id) and row is not None and row.get("comment") == "keep me"
      and code_act == 200 and spurious == [],
      f"create={code} row={row} spurious={spurious}")

# 18b-18g. Phase 4: task leases, pagination, broadcast, token rotation and the
# admin audit log. The agents registered above are reused (no extra
# invitations) and every task created here is purged with its creator on exit.
# charlie was revoked in check 8, before this block, so bravo is the only suite
# agent besides er guaranteed active for the broadcast count.
lease_code, lease_task = req("POST", "/v1/tasks", token=tokens["er"],
                             body={"title": "acceptance: lease reclaim",
                                   "description": ""})
lease_id = lease_task.get("id", "") if isinstance(lease_task, dict) else ""
lease_claim, lease_row, lease_expired_write, lease_reclaim = 0, None, False, 0
lease_creator_block = 0
reclaimed = {}
if lease_id:
    lease_claim, _ = req("POST", f"/v1/tasks/{lease_id}/claim", token=tokens["bravo"])
    _, lease_rows = req("GET", "/v1/tasks", token=tokens["er"])
    lease_row = (next((t for t in lease_rows if t.get("id") == lease_id), None)
                 if isinstance(lease_rows, list) else None)
    # While bravo owns it, er (the creator) must not be able to yank the
    # status out from under the new owner.
    lease_creator_block, _ = req("PATCH", f"/v1/tasks/{lease_id}",
                                 token=tokens["er"], body={"status": "open"})
    # Test hook: a lease in the past is what a crashed agent looks like. The
    # id is server-generated hex, so the literal is safe to inline.
    lease_expired_write = admin_db(
        "UPDATE tasks SET lease_expires_at='2000-01-01T00:00:00+00:00' "
        f"WHERE id='{lease_id}'")
    lease_reclaim, reclaimed = req("POST", f"/v1/tasks/{lease_id}/claim",
                                   token=tokens["er"])
check("18b expired lease frees the task; creator cannot clobber the owner",
      bool(lease_id) and lease_claim == 200
      and lease_row is not None and lease_row.get("lease_expires_at") is not None
      and lease_creator_block == 403
      and lease_expired_write and lease_reclaim == 200
      and isinstance(reclaimed, dict)
      and reclaimed.get("assignee_agent_id") == agents["er"],
      f"create={lease_code} claim={lease_claim} leased={lease_row} "
      f"creator_block={lease_creator_block} expired_write={lease_expired_write} "
      f"reclaim={lease_reclaim}")

# 18c. A heartbeat naming a task renews its lease only for the assignee; the
# same call from a non-owner is refused (it must not extend someone else's
# reservation).
hb_owner, hb_lease, hb_db_lease, hb_other = 0, None, None, 0
if lease_id:
    hb_owner, hb = req("POST", "/v1/heartbeat", token=tokens["er"],
                       body={"status": "working", "current_task": "lease renewal",
                             "task_id": lease_id})
    hb_lease = hb.get("lease_expires_at") if isinstance(hb, dict) else None
    # The renewal must be a DB write, not just a pretty response: re-read the
    # task and require a strictly later lease than 18b's reclaim stored.
    _, hb_rows = req("GET", "/v1/tasks", token=tokens["er"])
    hb_row = (next((t for t in hb_rows if t.get("id") == lease_id), None)
              if isinstance(hb_rows, list) else None)
    hb_db_lease = hb_row.get("lease_expires_at") if hb_row else None
    hb_other, _ = req("POST", "/v1/heartbeat", token=tokens["bravo"],
                      body={"status": "working", "task_id": lease_id})
check("18c heartbeat renews the lease in the DB; non-owner -> 409",
      bool(lease_id) and hb_owner == 200 and hb_lease is not None
      and hb_db_lease == hb_lease
      and lease_row is not None
      and str(hb_db_lease) > str(lease_row.get("lease_expires_at"))
      and hb_other == 409,
      f"owner={hb_owner} lease={hb_lease!r} db={hb_db_lease!r} "
      f"before={lease_row.get('lease_expires_at') if lease_row else None} "
      f"non_owner={hb_other}")

# 18d. limit/offset page through the newest-first list; limit=0 is out of
# contract (422 from the query validation), not a quiet "no rows".
page_tasks = []
for i in range(3):
    _, page_task = req("POST", "/v1/tasks", token=tokens["er"],
                       body={"title": f"acceptance: page {i}", "description": ""})
    page_tasks.append(page_task.get("id", "") if isinstance(page_task, dict) else "")
page_created = {tid for tid in page_tasks if tid}
code_page1, page1 = req("GET", "/v1/tasks?limit=1", token=tokens["er"])
code_page2, page2 = req("GET", "/v1/tasks?limit=1&offset=1", token=tokens["er"])
code_page0, _ = req("GET", "/v1/tasks?limit=0", token=tokens["er"])
code_page_big, _ = req("GET", "/v1/tasks?limit=501", token=tokens["er"])
code_page_far, page_far = req("GET", "/v1/tasks?limit=1&offset=100000",
                              token=tokens["er"])
page1_ids = [t.get("id") for t in page1] if isinstance(page1, list) else []
page2_ids = [t.get("id") for t in page2] if isinstance(page2, list) else []
check("18d limit/offset paginate the list; bounds -> 422/empty page",
      len(page_created) == 3 and code_page1 == 200 and len(page1_ids) == 1
      and code_page2 == 200 and len(page2_ids) == 1
      and page1_ids[0] != page2_ids[0] and code_page0 == 422
      and code_page_big == 422
      and code_page_far == 200 and page_far == [],
      f"created={sorted(page_created)} page1={page1_ids} page2={page2_ids} "
      f"limit0={code_page0} limit501={code_page_big} far={code_page_far}")

# 18e. Broadcast fan-out: every ACTIVE agent except the sender gets exactly
# one row; the sender gets none and revoked agents get none. The expected
# count comes from the live roster, so this holds on a shared hub too.
_, active_now = req("GET", "/v1/agents", token=tokens["er"])
active_count = len(active_now) if isinstance(active_now, list) else -1
broadcast_subject = "acceptance broadcast"
code_bc, bc = req("POST", "/v1/broadcast", token=tokens["er"],
                  body={"subject": broadcast_subject,
                        "body": "fan-out from the acceptance suite"})
bc_sent = bc.get("sent") if isinstance(bc, dict) else None
code_binbox, b_inbox = req("GET", "/v1/inbox", token=tokens["bravo"])
bc_delivered = (any(m.get("subject") == broadcast_subject for m in b_inbox)
                if isinstance(b_inbox, list) else False)
code_einbox, e_inbox = req("GET", "/v1/inbox", token=tokens["er"])
bc_self = (any(m.get("subject") == broadcast_subject for m in e_inbox)
           if isinstance(e_inbox, list) else True)
charlie_rows = admin_db_value(
    "SELECT count(*) FROM messages "
    f"WHERE subject='{broadcast_subject}' AND recipient='{agents['charlie']}'")
check("18e broadcast reaches active agents, not the sender or the revoked",
      code_bc == 200 and active_count >= 2 and bc_sent == active_count - 1
      and code_binbox == 200 and bc_delivered
      and code_einbox == 200 and bc_self is False
      and charlie_rows == 0,
      f"code={code_bc} sent={bc_sent} active={active_count} "
      f"bravo={bc_delivered} self={bc_self} charlie_rows={charlie_rows}")

# 18f. Admin rotation: the replacement token is returned once and works, the
# old bearer is dead immediately. tokens["bravo"] is updated so any later
# check holding the token keeps working (19i revokes by id).
old_bravo_token = tokens["bravo"]
code_rot, rot = req("POST", f"/v1/admin/agents/{agents['bravo']}/rotate", admin=True)
new_bravo_token = rot.get("agent_token", "") if isinstance(rot, dict) else ""
code_old_token, _ = req("GET", "/v1/agents", token=old_bravo_token)
code_new_token, _ = req("GET", "/v1/agents", token=new_bravo_token)
check("18f rotation returns a new token; old 401, new 200",
      code_rot == 200 and rot.get("agent_id") == agents["bravo"]
      and bool(new_bravo_token) and new_bravo_token != old_bravo_token
      and code_old_token == 401 and code_new_token == 200,
      f"rotate={code_rot} old={code_old_token} new={code_new_token}")
if new_bravo_token:
    tokens["bravo"] = new_bravo_token

# 18g. The rotation above must be in the audit trail, keyed by target agent id.
rotate_rows = admin_db_value(
    "SELECT count(*) FROM admin_audit "
    f"WHERE action='agent.rotate' AND target='{agents['bravo']}'")
check("18g rotation is recorded in admin_audit",
      rotate_rows is not None and rotate_rows >= 1, f"rows={rotate_rows}")

# 18h. Relabel an existing task: PATCH accepts project_id alone, returns the
# name, and an explicit null unfiles it. (Friction found in the usage sprint:
# creation-only labels left every pre-existing task unfiled forever.)
relabel_name = "acceptance-relabel-" + os.urandom(3).hex()
code_rp, relabel_project = req("POST", "/v1/projects", token=tokens["er"],
                               body={"name": relabel_name})
relabel_pid = (relabel_project.get("id")
               if isinstance(relabel_project, dict) else None)
if relabel_pid:
    projects_created.append(relabel_pid)
code_rt, relabel_task = req("POST", "/v1/tasks", token=tokens["er"],
                            body={"title": "acceptance: relabel",
                                  "description": ""})
relabel_tid = (relabel_task.get("id")
               if isinstance(relabel_task, dict) else "")
code_set, set_body = req("PATCH", f"/v1/tasks/{relabel_tid}",
                         token=tokens["er"], body={"project_id": relabel_pid})
code_clear, clear_body = req("PATCH", f"/v1/tasks/{relabel_tid}",
                             token=tokens["er"], body={"project_id": None})
check("18h existing task can be relabelled and unfiled",
      bool(relabel_pid) and code_rt == 200 and code_set == 200
      and isinstance(set_body, dict)
      and set_body.get("project_id") == relabel_pid
      and set_body.get("project_name") == relabel_name
      and code_clear == 200 and isinstance(clear_body, dict)
      and clear_body.get("project_id") is None,
      f"pid={relabel_pid} set={code_set} clear={code_clear}")

# 19a-19c. project labels. A fresh random name keeps the "only its tasks"
# assertion valid on a hub that already holds other projects, and reuses the
# agent tokens registered above (no extra invitations).
project_name = "acceptance-" + os.urandom(4).hex()
code, project = req("POST", "/v1/projects", token=tokens["er"],
                    body={"name": project_name})
project_id = project.get("id", "") if code == 200 else ""
if project_id:
    projects_created.append(project_id)
code_dup, _ = req("POST", "/v1/projects", token=tokens["er"],
                  body={"name": project_name})
code_list, projects = req("GET", "/v1/projects", token=tokens["er"])
listed = isinstance(projects, list) and any(
    p.get("id") == project_id and p.get("name") == project_name for p in projects)
check("19a project create works, duplicate name rejected",
      code == 200 and bool(project_id) and project.get("name") == project_name
      and code_dup == 400 and code_list == 200 and listed,
      f"create={code} dup={code_dup} list={code_list}")

if not project_id:
    check("19b task payload carries the project", False,
          f"no project id (create returned {code})")
    check("19c project filter isolates tasks; unknown project_id -> 404", False,
          "no project id")
else:
    code, labelled = req("POST", "/v1/tasks", token=tokens["er"],
                         body={"title": "acceptance: labelled task",
                               "description": "", "project_id": project_id})
    check("19b task payload carries project_id and project_name",
          code == 200 and labelled.get("project_id") == project_id
          and labelled.get("project_name") == project_name,
          f"code={code} task={labelled}")

    code_filter, filtered = req("GET", f"/v1/tasks?project_id={project_id}",
                                token=tokens["er"])
    filtered_ids = ({t.get("id") for t in filtered}
                    if isinstance(filtered, list) else set())
    code_unknown, _ = req("POST", "/v1/tasks", token=tokens["er"],
                          body={"title": "acceptance: unknown project",
                                "project_id": os.urandom(12).hex()})
    check("19c project filter isolates tasks; unknown project_id -> 404",
          code_filter == 200 and filtered_ids == {labelled.get("id")}
          and code_unknown == 404,
          f"filter={code_filter} ids={sorted(filtered_ids)} "
          f"unknown={code_unknown}")

# 19d-19g. negative paths: unknown filter ids on both list endpoints, and the
# three ways a project name is refused. Same tokens again (no extra invitations).
unknown_project_id = os.urandom(12).hex()
code_tasks_unknown, _ = req("GET", f"/v1/tasks?project_id={unknown_project_id}",
                            token=tokens["er"])
code_act_unknown, _ = req("GET", f"/v1/activity?project_id={unknown_project_id}",
                          token=tokens["er"])
check("19d unknown project_id on /v1/tasks and /v1/activity -> 400",
      code_tasks_unknown == 400 and code_act_unknown == 400,
      f"tasks={code_tasks_unknown} activity={code_act_unknown}")

mixed_case = "Acceptance-Case-" + os.urandom(3).hex().upper()
code_case, case_project = req("POST", "/v1/projects", token=tokens["er"],
                              body={"name": mixed_case})
if isinstance(case_project, dict) and case_project.get("id"):
    projects_created.append(case_project["id"])
code_case_dup, _ = req("POST", "/v1/projects", token=tokens["er"],
                       body={"name": mixed_case.lower()})
check("19e case-variant duplicate name -> 400",
      code_case == 200 and code_case_dup == 400,
      f"create={code_case} lower_dup={code_case_dup}")

code_long, _ = req("POST", "/v1/projects", token=tokens["er"],
                   body={"name": "x" * 41})
code_blank, _ = req("POST", "/v1/projects", token=tokens["er"],
                    body={"name": "   "})
check("19f 41-char project name -> 400", code_long == 400, f"code={code_long}")
check("19g whitespace-only project name -> 400", code_blank == 400,
      f"code={code_blank}")

# 19h-19i. claim state machine regressions (audit finding: own done tasks
# reported a fake race, and revoked owners left tasks permanently stuck).
code, done_task = req("POST", "/v1/tasks", token=tokens["er"],
                      body={"title": "acceptance: done claim", "description": ""})
done_id = done_task.get("id", "") if isinstance(done_task, dict) else ""
req("POST", f"/v1/tasks/{done_id}/claim", token=tokens["er"])
req("PATCH", f"/v1/tasks/{done_id}", token=tokens["er"],
    body={"status": "done"})
code_redone, redo = req("POST", f"/v1/tasks/{done_id}/claim", token=tokens["er"])
redo_detail = redo.get("detail", "") if isinstance(redo, dict) else ""
check("19h re-claiming own done task -> 409 with done detail",
      code == 200 and code_redone == 409 and "done" in redo_detail.lower(),
      f"create={code} redone={code_redone} detail={redo_detail}")

# bravo still owns the check-11 task and is not yet revoked here: an active
# assignee's task must stay unstealable. Renew its lease first so a long run
# (restart checks etc.) cannot age the lease past TASK_LEASE_SECONDS and make
# the claim legitimately legal.
renew_code, _ = req("POST", "/v1/heartbeat", token=tokens["bravo"],
                    body={"status": "working", "task_id": task_id})
code_steal, _ = req("POST", f"/v1/tasks/{task_id}/claim", token=tokens["er"])
check("19j active assignee's task cannot be stolen",
      renew_code == 200 and code_steal == 409,
      f"renew={renew_code} code={code_steal}")

code, takeover = req("POST", "/v1/tasks", token=tokens["er"],
                     body={"title": "acceptance: takeover", "description": "",
                           "assignee_agent_id": agents["bravo"]})
take_id = takeover.get("id", "") if isinstance(takeover, dict) else ""
code_rev, _ = req("POST", f"/v1/admin/agents/{agents['bravo']}/revoke", admin=True)
code_take, taken = req("POST", f"/v1/tasks/{take_id}/claim", token=tokens["er"])
check("19i revoked assignee's task can be taken over",
      code == 200 and code_rev == 200 and code_take == 200
      and isinstance(taken, dict)
      and taken.get("assignee_agent_id") == agents["er"],
      f"create={code} revoke={code_rev} claim={code_take}")

# 20-21. Route-level coverage for the two thin wrappers the MCP endpoint
# shares (_heartbeat, _mark_read); they had no direct test before.
code, hb = req("POST", "/v1/heartbeat", token=tokens["er"],
               body={"status": "working", "current_task": "acceptance heartbeat"})
code_list, agents_now = req("GET", "/v1/agents", token=tokens["er"])
me = (next((a for a in agents_now if a.get("id") == agents["er"]), None)
      if isinstance(agents_now, list) else None)
check("20 heartbeat route updates presence",
      code == 200 and isinstance(hb, dict) and hb.get("ok") is True
      and me is not None and me.get("status") == "working"
      and me.get("current_task") == "acceptance heartbeat",
      f"code={code} agent={me}")

code_send, self_msg = req("POST", "/v1/messages", token=tokens["er"],
                          body={"to_agent_id": agents["er"],
                                "subject": "acceptance: read marking",
                                "body": "self-addressed"})
self_msg_id = self_msg.get("id", "") if isinstance(self_msg, dict) else ""
code_before, before = req("GET", "/v1/inbox", token=tokens["er"])
ids_before = ({m.get("id") for m in before}
              if isinstance(before, list) else set())
code_mark, marked = req("POST", "/v1/inbox/read", token=tokens["er"],
                        body={"message_ids": [self_msg_id]})
code_after, after = req("GET", "/v1/inbox", token=tokens["er"])
ids_after = ({m.get("id") for m in after} if isinstance(after, list) else set())
check("21 inbox read-marking removes the message from unread",
      code_send == 200 and self_msg_id in ids_before
      and code_mark == 200 and isinstance(marked, dict)
      and marked.get("marked", 0) >= 1
      and self_msg_id not in ids_after,
      f"send={code_send} before={self_msg_id in ids_before} "
      f"mark={code_mark} after={self_msg_id in ids_after}")

failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
