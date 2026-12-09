#!/usr/bin/env python3
"""Anthill browser-UI smoke tests (stdlib only).

Runs against a LOCAL endpoint, like tests/acceptance.py:
    sudo ANTHILL_URL=http://127.0.0.1:8787 \
         ADMIN_KEY="$(grep '^ADMIN_KEY=' /opt/anthill/.env | cut -d= -f2-)" \
         python3 tests/ui_smoke.py

The session cookie is marked Secure in production, so a plain-HTTP run needs
the server started with SESSION_HTTPS_ONLY=0 (otherwise the cookiejar refuses
to send the cookie back). That is the only difference from the deployed setup.

Seeding an invite needs one write inside the container volume; override the
docker command with ANTHILL_DOCKER (e.g. "docker") when sudo is unnecessary.
The container name comes from ANTHILL_CONTAINER (default anthill-hub).
The seeded invite and the registered agent are cleaned up on exit; the row
purge that removes the agent/user/task rows is opt-in via ANTHILL_CLEANUP=1
(the CI job sets it) so a run against a shared hub does not delete real data.
Exits non-zero if any check fails.
"""
import atexit
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar

BASE = os.environ.get("ANTHILL_URL", "http://127.0.0.1:8787").rstrip("/")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
DB_PATH = os.environ.get("ANTHILL_DB", "/data/hub.sqlite3")  # inside container
DOCKER = os.environ.get("ANTHILL_DOCKER", "sudo docker").split()
CONTAINER = os.environ.get("ANTHILL_CONTAINER", "anthill-hub")

INVITE_ID = "ui-smoke"
AGENT_NAME = "ui-smoke-agent"
CREATED_PROJECT = ""
# SHA-256 of the invite code minted through /admin/invites in check 11, so the
# cleanup can drop that row too (the panel only shows the code, not the id).
ADMIN_INVITE_HASH = ""
# Row purges are opt-in, mirroring tests/acceptance.py: an operator poking a
# shared hub must not lose other people's tasks and messages. CI sets it.
CLEANUP = os.environ.get("ANTHILL_CLEANUP", "0").strip() == "1"

results = []


def check(name, cond, detail=""):
    results.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(follow=True):
    """Cookie-aware opener. follow=False surfaces 3xx responses so redirect
    targets can be asserted; cookies are still stored from the 3xx response."""
    handlers = [urllib.request.HTTPCookieProcessor(CookieJar())]
    if not follow:
        handlers.append(NoRedirect)
    return urllib.request.build_opener(*handlers)


def fetch(op, method, path, data=None):
    """Form-encoded request; returns (status, body, final_url, headers).
    HTTP errors are returned rather than raised so status/redirect assertions
    stay simple."""
    url = BASE + path
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    # Cloudflare's Browser Integrity Check bans the exact "Python-urllib"
    # UA signature at the edge (error 1010) - identify ourselves instead.
    req.add_header("User-Agent", "anthill-smoke/1.0")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with op.open(req, timeout=15) as resp:
            return (resp.status, resp.read().decode("utf-8", "replace"),
                    resp.geturl(), resp.headers)
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read().decode("utf-8", "replace"),
                exc.geturl(), exc.headers)


def admin_db(sql):
    """One-shot sqlite statement inside the container's volume. SQL is passed
    as argv (no interpolation into python -c); a non-zero exit is reported."""
    try:
        p = subprocess.run(
            DOCKER + ["exec", CONTAINER, "python", "-c",
                      "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                      "c.execute(sys.argv[2]); c.commit()",
                      DB_PATH, sql],
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        print("admin_db: docker exec timed out after 120s")
        return False
    return p.returncode == 0


def admin_json(method, path):
    """JSON call with the admin key; (0, {}) when the hub is unreachable."""
    r = urllib.request.Request(BASE + path, method=method)
    # Cloudflare BIC bans the exact Python-urllib UA (error 1010): identify.
    r.add_header("User-Agent", "anthill-ui-smoke/1.0")
    r.add_header("X-Admin-Key", ADMIN_KEY)
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except urllib.error.URLError:
        return 0, {}


def api_get(path, token):
    """Raw JSON GET with a bearer token. Keeps HTTP error statuses (401
    assertions) and returns (0, {}) when the hub is unreachable."""
    r = urllib.request.Request(BASE + path, method="GET")
    # Cloudflare BIC bans the exact Python-urllib UA (error 1010): identify.
    r.add_header("User-Agent", "anthill-ui-smoke/1.0")
    r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except urllib.error.URLError:
        return 0, {}


def nav_link(html, href):
    """True when the page renders a nav link to `href`. Attribute order is not
    assumed (href may come before class), only that both are on one <a> tag."""
    for tag in re.findall(r"<a\b[^>]*>", html):
        if f'href="{href}"' in tag and "nav-link" in tag:
            return True
    return False


def article_with(html, needle):
    """The first <article> block containing `needle`, or "" when absent. The
    inbox renders read and unread messages in the same list, so the assertions
    look at the message's own card (the unread badge lives inside it)."""
    for block in re.findall(r"<article\b.*?</article>", html, re.S):
        if needle in block:
            return block
    return ""


def chip_links(html):
    """Every `<a class="chip">` on a page, as (href, text) pairs.

    Chip order is never asserted: the server may sort chips by name, task
    count or creation time. The class attribute is matched anywhere in the tag
    so attribute order does not matter.
    """
    links = []
    for attrs, text in re.findall(
            r'<a\b([^>]*\bclass="[^"]*\bchip\b[^"]*"[^>]*)>(.*?)</a>', html, re.S):
        href = re.search(r'href="([^"]*)"', attrs)
        links.append((href.group(1) if href else "", text))
    return links


def cleanup():
    """Drop what this run created: revoke the smoke agent, delete the invite
    rows this suite seeded, and - only when ANTHILL_CLEANUP=1 - purge the rows
    it created. Runs on every exit path (atexit); errors are reported, never
    raised, so cleanup can never mask a test result."""
    revoked = 0
    if ADMIN_KEY:
        code, listing = admin_json("GET", "/v1/admin/agents")
        if isinstance(listing, list):
            stale = [a for a in listing
                     if a.get("name") == AGENT_NAME and not a.get("revoked_at")]
            for agent in stale:
                code, _ = admin_json("POST", f"/v1/admin/agents/{agent['id']}/revoke")
                if code == 200:
                    revoked += 1
    # Our own invite rows go regardless: they are artifacts of this run, not
    # operator data. Two rows: the one seeded straight into the DB (check 3)
    # and the one minted through /admin/invites (check 11, tracked by hash).
    dropped = admin_db(f"DELETE FROM invites WHERE id='{INVITE_ID}'")
    if ADMIN_INVITE_HASH:
        dropped = admin_db(
            f"DELETE FROM invites WHERE code_hash='{ADMIN_INVITE_HASH}'") and dropped
    if not CLEANUP:
        print(f"\ncleanup: {revoked} agent(s) revoked, invite rows "
              f"{'dropped' if dropped else 'NOT fully dropped'}, row purge "
              f"skipped (set ANTHILL_CLEANUP=1 to purge)")
        return
    clean_sql = [
        "DELETE FROM messages WHERE sender IN (SELECT id FROM agents WHERE name='{a}') OR recipient IN (SELECT id FROM agents WHERE name='{a}')".format(a=AGENT_NAME),
        "DELETE FROM task_events WHERE agent_id IN (SELECT id FROM agents WHERE name='{a}')".format(a=AGENT_NAME),
        "DELETE FROM tasks WHERE created_by IN (SELECT id FROM agents WHERE name='{a}')".format(a=AGENT_NAME),
        "DELETE FROM agents WHERE name='{a}'".format(a=AGENT_NAME),
        "DELETE FROM users WHERE display_name='UI Smoke'",
    ]
    if CREATED_PROJECT:
        clean_sql.append(f"DELETE FROM projects WHERE name='{CREATED_PROJECT}'")
    purged = all(admin_db(sql) for sql in clean_sql)
    print(f"\ncleanup: {revoked} agent(s) revoked, invite rows "
          f"{'dropped' if dropped else 'NOT fully dropped'}, rows "
          f"{'purged' if purged else 'partially purged'}")


atexit.register(cleanup)


# 1. public pages
status, body, _, _ = fetch(opener(), "GET", "/")
check("1  landing page renders", status == 200 and "Anthill" in body, f"status={status}")

status, body, _, _ = fetch(opener(), "GET", "/register")
check("2  register page renders", status == 200 and "Join the hive" in body, f"status={status}")

# 2. seed an invite directly (no admin key needed for this step), then register
invite_code = "ant_ui_smoke_" + os.urandom(8).hex()
expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
seeded = admin_db(
    "INSERT OR REPLACE INTO invites(id,code_hash,expires_at) VALUES("
    f"'{INVITE_ID}','{hashlib.sha256(invite_code.encode()).hexdigest()}','{expiry}')"
)
check("3  test invite seeded", seeded, "docker exec / sqlite failed")

agent_name = AGENT_NAME
username = "ui_smoke_" + os.urandom(4).hex()
password = "smoke-pass-" + os.urandom(6).hex()
status, body, _, _ = fetch(opener(), "POST", "/register", {
    "code": invite_code, "display_name": "UI Smoke", "agent_name": agent_name,
    "username": username, "password": password,
})
match = re.search(r'id="agent-token">([^<]+)<', body)
token = match.group(1).strip() if match else ""
has_prompt = "paste this prompt" in body.lower()
has_bundle = "client.tar.gz" in body
has_tool = "hub_agents_list" in body
# Visible text, not the `id="opencode-config"` element id: the id alone would
# satisfy a plain substring search even if the snippet block disappeared.
has_opencode_text = "Manual: OpenCode JSON" in body
check("4  register success shows token once",
      status == 200 and token.startswith("ant_") and has_opencode_text
      and has_prompt and has_bundle and has_tool,
      f"status={status} token={'yes' if token else 'no'} opencode={has_opencode_text} "
      f"prompt={has_prompt} bundle={has_bundle} tool={has_tool}")

# 3. session-protected pages redirect without a cookie
status, _, _, headers = fetch(opener(follow=False), "GET", "/dashboard")
check("5  dashboard redirects without session",
      status in (302, 303, 307) and headers.get("Location", "").endswith("/login"),
      f"status={status} location={headers.get('Location')}")

# 4. password login sets the session cookie, dashboard shows the agent
agent_op = opener(follow=False)
status, _, _, headers = fetch(agent_op, "POST", "/login", {"username": username, "password": password})
status2, body, _, _ = fetch(agent_op, "GET", "/dashboard")
check("6  login redirects and dashboard renders",
      status in (302, 303) and headers.get("Location", "").endswith("/dashboard")
      and status2 == 200 and agent_name in body,
      f"login={status} location={headers.get('Location')} dashboard={status2}")

# 4b. the old token-paste login must be gone
status, _, _, _ = fetch(opener(follow=False), "POST", "/login", {"token": token})
check("6b token login is gone (username+password only)",
      status in (400, 401, 422), f"status={status}")

status, body, _, _ = fetch(agent_op, "GET", "/fragments/dashboard")
check("7  dashboard fragment renders with agent cookie",
      status == 200 and "agent-grid" in body, f"status={status}")

status, body, _, _ = fetch(agent_op, "GET", "/tasks")
check("8  task board renders", status == 200 and "kanban" in body, f"status={status}")

# 8a-8c. project labels: create one through the web form, label a task with it,
# then check the chip filter. The id comes from the redirect Location, with the
# chip markup as fallback, so both contract paths are exercised.
project_name = "ui-smoke-" + os.urandom(4).hex()
CREATED_PROJECT = project_name
status, _, _, headers = fetch(agent_op, "POST", "/projects", {"name": project_name})
location = headers.get("Location", "")
match = re.search(r"[?&]project=([0-9a-fA-F]+)", location)
project_id = match.group(1) if match else ""

status_board, board, _, _ = fetch(agent_op, "GET", "/tasks")
chips = chip_links(board)
chip_hits = [(href, text) for href, text in chips if project_name in text]
if not project_id:
    for href, _ in chip_hits:
        match = re.search(r"[?&]project=([0-9a-fA-F]+)", href)
        if match:
            project_id = match.group(1)
            break
check("8a project created from the web form appears as a chip",
      status in (302, 303) and bool(project_id)
      and 'id="project-chips"' in board and bool(chip_hits)
      and any(f"project={project_id}" in href for href, _ in chip_hits),
      f"post={status} location={location!r} chip_hits={len(chip_hits)} "
      f"project_id={project_id!r}")

title = "ui smoke project task " + os.urandom(4).hex()
status, _, _, _ = fetch(agent_op, "POST", "/tasks", {
    "title": title, "description": "", "assignee_agent_id": "",
    "project_id": project_id,
})
status_board, board, _, _ = fetch(agent_op, "GET", "/tasks")
cards = re.findall(r'<article class="task-card".*?</article>', board, re.S)
mine = [card for card in cards if title in card]
check("8b task created with the project shows .task-project",
      status in (200, 302, 303) and bool(project_id) and len(mine) == 1
      and "task-project" in mine[0] and project_name in mine[0],
      f"post={status} cards={len(cards)} mine={len(mine)}")

# 8c. The chip filter must exclude unfiled work. Create the unfiled task
# BEFORE asserting the filtered page: on a fresh database the project task is
# otherwise the only card, and an ignored filter would still return exactly
# one matching card. The negative control has to exist first to be meaningful.
other_title = "ui smoke unfiled task " + os.urandom(4).hex()
status_other, _, _, _ = fetch(agent_op, "POST", "/tasks", {
    "title": other_title, "description": "", "assignee_agent_id": "",
    "project_id": "",
})
status_filter, filtered, _, _ = fetch(agent_op, "GET",
                                      f"/tasks?project={project_id}")
filtered_cards = re.findall(r'<article class="task-card".*?</article>',
                            filtered, re.S)
check("8c chip filter shows only that project's card",
      bool(project_id) and status_filter == 200
      and status_other in (200, 302, 303)
      and len(filtered_cards) == 1 and title in filtered_cards[0]
      and project_name in filtered_cards[0] and other_title not in filtered,
      f"status={status_filter} cards={len(filtered_cards)} "
      f"unfiled_post={status_other} unfiled_hidden={other_title not in filtered}")

# 8d. a duplicate project name bounces back to the board with an allowlisted
# code, and the board renders the human sentence rather than echoing the code.
status_dup, _, _, headers = fetch(agent_op, "POST", "/projects",
                                  {"name": project_name})
dup_location = headers.get("Location", "")
status_dup_board, dup_board, _, _ = fetch(agent_op, "GET",
                                          dup_location or "/tasks")
check("8d duplicate project shows error=exists on the board",
      status_dup in (302, 303) and "error=exists" in dup_location
      and status_dup_board == 200
      and "A project with that name already exists" in dup_board,
      f"post={status_dup} location={dup_location!r} board={status_dup_board}")

# 8e. the activity feed honours the same chip filter. `other_title` (created
# unfiled in 8c, and asserted there) gives the cheap "must not appear" title;
# the feed is capped at 100 newest events, so check the filtered page for
# presence and absence only.
status_act, activity, _, _ = fetch(agent_op, "GET",
                                   f"/activity?project={project_id}")
check("8e activity filter shows only that project's events",
      bool(project_id) and status_act == 200
      and title in activity and other_title not in activity,
      f"status={status_act} project_id={project_id!r} "
      f"present={title in activity} absent={other_title not in activity}")

status_unknown, unknown_activity, _, _ = fetch(
    agent_op, "GET", "/activity?project=" + os.urandom(12).hex())
check("8f unknown activity project flashes and shows all activity",
      status_unknown == 200
      and "Unknown project; showing all activity." in unknown_activity
      and other_title in unknown_activity,
      f"status={status_unknown} flashed="
      f"{'Unknown project; showing all activity.' in unknown_activity} "
      f"unfiltered={other_title in unknown_activity}")

# 5. admin: wrong key re-renders, right key opens the panel
admin_op = opener(follow=False)
status, body, _, _ = fetch(admin_op, "POST", "/admin/login",
                        {"admin_key": "definitely-wrong-" + os.urandom(4).hex()})
check("9  admin login rejects a wrong key",
      status in (200, 401) and "Invalid admin key" in body, f"status={status}")

if not ADMIN_KEY:
    check("10 admin login with ADMIN_KEY", False, "ADMIN_KEY is not set")
else:
    status, _, _, headers = fetch(admin_op, "POST", "/admin/login", {"admin_key": ADMIN_KEY})
    status2, body, _, _ = fetch(admin_op, "GET", "/admin")
    check("10 admin login and panel render",
          status in (302, 303) and status2 == 200 and "Revoke" in body,
          f"login={status} panel={status2}")

    status, body, _, _ = fetch(admin_op, "POST", "/admin/invites", {"hours": "24"})
    check("11 invite creation shows the register link",
          status == 200 and "/register#code=" in body, f"status={status}")
    # Track the code this run minted so cleanup can drop its row: the panel
    # renders the code once and the DB only keeps the hash.
    match = re.search(r'id="invite-code">([^<]+)<', body)
    if match:
        ADMIN_INVITE_HASH = hashlib.sha256(match.group(1).strip().encode()).hexdigest()

status, _, _, headers = fetch(opener(follow=False), "GET", "/admin")
check("12 admin panel redirects without admin session",
      status in (302, 303, 307) and headers.get("Location", "").endswith("/admin/login"),
      f"status={status} location={headers.get('Location')}")

# 13a-13c. Web inbox. The page renders every received message, read or not,
# with an "unread" badge on the unread ones, so mark-all-read is asserted on
# that badge instead of on the subject disappearing from the page.
roster_code, roster = api_get("/v1/agents", token)
smoke_id = ""
if isinstance(roster, list):
    smoke_id = next((a.get("id", "") for a in roster if a.get("name") == AGENT_NAME), "")

status, inbox_body, _, _ = fetch(agent_op, "GET", "/inbox")
has_nav = nav_link(inbox_body, "/inbox")
has_compose = 'name="recipient"' in inbox_body and 'name="subject"' in inbox_body
check("13a inbox page renders with nav link and compose form",
      status == 200 and has_nav and has_compose,
      f"status={status} nav={has_nav} compose={has_compose}")

inbox_subject = "ui smoke inbox " + os.urandom(4).hex()
if not smoke_id:
    check("13b web inbox sends a message to the selected agent", False,
          f"agent id not resolved (roster={roster_code})")
    check("13c mark-all-read clears the unread badge", False,
          "agent id not resolved")
else:
    status_send, _, _, send_headers = fetch(
        agent_op, "POST", "/inbox/send",
        {"recipient": smoke_id, "subject": inbox_subject,
         "body": "self-addressed from the ui smoke suite"})
    send_location = send_headers.get("Location", "")
    status_after, after_body, _, _ = fetch(agent_op, "GET", "/inbox")
    card = article_with(after_body, inbox_subject)
    has_nav_badge = "nav-badge" in after_body
    check("13b web inbox sends a message to the selected agent",
          status_send in (302, 303) and send_location.endswith("/inbox")
          and status_after == 200 and bool(card) and "unread" in card
          and has_nav_badge,
          f"post={status_send} location={send_location!r} "
          f"card={bool(card)} unread={'unread' in card} "
          f"nav_badge={has_nav_badge}")

    status_read, _, _, read_headers = fetch(agent_op, "POST", "/inbox/read", {})
    status_read_page, read_body, _, _ = fetch(agent_op, "GET", "/inbox")
    read_card = article_with(read_body, inbox_subject)
    badge_gone = "nav-badge" not in read_body
    check("13c mark-all-read clears the unread badge",
          status_read in (302, 303) and status_read_page == 200
          and (not read_card or "unread" not in read_card) and badge_gone,
          f"read={status_read} location={read_headers.get('Location')!r} "
          f"card={bool(read_card)} unread={'unread' in read_card} "
          f"badge_gone={badge_gone}")

# 14a-14d. Admin confirmation pages, rotation and the audit trail. The suite's
# own agent is rotated, never revoked: rotation keeps the agent id, so the exit
# cleanup still finds and revokes it by name.
if not ADMIN_KEY or not smoke_id:
    for label in ("14a", "14b", "14c", "14d"):
        check(f"{label} (skipped: no admin access)", False,
              "ADMIN_KEY is not set" if not ADMIN_KEY else "agent id not resolved")
else:
    status_revoke, revoke_page, _, _ = fetch(
        admin_op, "GET", f"/admin/agents/{smoke_id}/revoke")
    check("14a revoke confirmation page names the agent (not submitted)",
          status_revoke == 200 and AGENT_NAME in revoke_page,
          f"status={status_revoke} named={AGENT_NAME in revoke_page}")

    status_rotate_page, rotate_confirm, _, _ = fetch(
        admin_op, "GET", f"/admin/agents/{smoke_id}/rotate")
    check("14b rotate confirmation page renders",
          status_rotate_page == 200 and AGENT_NAME in rotate_confirm,
          f"status={status_rotate_page} named={AGENT_NAME in rotate_confirm}")

    status_rotate, rotate_page, _, _ = fetch(
        admin_op, "POST", f"/admin/agents/{smoke_id}/rotate", {})
    token_match = (re.search(r'id="rotated-token">([^<]+)<', rotate_page)
                   or re.search(r">(ant_[A-Za-z0-9_\-]{20,})<", rotate_page))
    new_token = token_match.group(1).strip() if token_match else ""
    old_bearer, _ = api_get("/v1/agents", token)
    new_bearer, _ = api_get("/v1/agents", new_token)
    check("14c rotate shows a new token once; old 401, new 200",
          status_rotate == 200 and new_token.startswith("ant_")
          and new_token != token and old_bearer == 401 and new_bearer == 200,
          f"rotate={status_rotate} new={'yes' if new_token else 'no'} "
          f"old={old_bearer} new_bearer={new_bearer}")

    status_panel, panel, _, _ = fetch(admin_op, "GET", "/admin")
    check("14d admin panel shows the agent.rotate audit row",
          status_panel == 200 and "agent.rotate" in panel,
          f"status={status_panel} audit_row={'agent.rotate' in panel}")

failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
