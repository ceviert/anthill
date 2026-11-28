#!/usr/bin/env python3
"""Anthill username/password auth smoke tests (stdlib only).

Runs against a LOCAL endpoint, like tests/acceptance.py and tests/ui_smoke.py:
    ANTHILL_URL=http://127.0.0.1:8787 \
         ADMIN_KEY="$(grep '^ADMIN_KEY=' /opt/anthill/.env | cut -d= -f2-)" \
         python3 tests/auth_smoke.py

The session cookie is marked Secure in production, so a plain-HTTP run needs
the server started with SESSION_HTTPS_ONLY=0 (otherwise the cookiejar refuses
to send the cookie back).

Seeding the two invites needs one write inside the container volume; override
ANTHILL_DOCKER with an empty value to run sqlite locally on ANTHILL_DB (useful
when the server runs directly from a checkout):
    ANTHILL_DOCKER= ANTHILL_DB=/tmp/anthill/hub.sqlite3 python3 tests/auth_smoke.py

This suite performs ~20 login-bucket requests in under a minute on purpose
(lockout, reset and settings checks; /settings POST shares the /login bucket).
The per-IP login budget must allow that: LOGIN_RATE_PER_MIN defaults to 30, so
the default configuration is fine; the minimum safe value is 25. A lower value
makes checks fail with "Too many login attempts".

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

results = []


def check(name, cond, detail=""):
    results.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(follow=True):
    """Cookie-aware opener. follow=False surfaces 3xx responses so redirect
    targets and Set-Cookie can be asserted."""
    handlers = [urllib.request.HTTPCookieProcessor(CookieJar())]
    if not follow:
        handlers.append(NoRedirect)
    return urllib.request.build_opener(*handlers)


def fetch(op, method, path, data=None):
    """Form-encoded request; returns (status, body, final_url, headers).
    HTTP errors are returned rather than raised so status assertions stay
    simple."""
    url = BASE + path
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", "anthill-auth-smoke/1.0")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with op.open(req, timeout=20) as resp:
            return (resp.status, resp.read().decode("utf-8", "replace"),
                    resp.geturl(), resp.headers)
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read().decode("utf-8", "replace"),
                exc.geturl(), exc.headers)


def fetch_json(op, method, path, payload, headers=None):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(), method=method)
    req.add_header("User-Agent", "anthill-auth-smoke/1.0")
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with op.open(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def api_get(path, token):
    """Raw JSON GET with a bearer token; keeps HTTP error statuses so a 401
    assertion stays simple, and returns (0, {}) when the hub is unreachable."""
    req = urllib.request.Request(BASE + path, method="GET")
    req.add_header("User-Agent", "anthill-auth-smoke/1.0")
    req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except urllib.error.URLError:
        return 0, {}


def admin_db(sql):
    """One-shot sqlite statement on the hub database. Inside the container
    (default) or locally when ANTHILL_DOCKER is empty. SQL goes in as argv,
    never interpolated into python -c."""
    script = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
              "c.execute(sys.argv[2]); c.commit()")
    if DOCKER:
        cmd = DOCKER + ["exec", CONTAINER, "python", "-c",
                        script, DB_PATH, sql]
    else:
        cmd = [sys.executable, "-c", script, DB_PATH, sql]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        print("admin_db: docker exec timed out after 120s")
        return False
    if p.returncode != 0:
        print(p.stderr.decode("utf-8", "replace").strip()[:400])
    return p.returncode == 0


def agent_id_for(name):
    """Resolve an agent's hub id by name through the admin listing.

    The registration endpoints do not always hand back the id (the web form
    only renders the token), so the id is looked up once, right after the
    registration, and kept in a module-global for the exit cleanup. An empty
    string means "not resolved": cleanup then reports it instead of guessing.
    """
    if not ADMIN_KEY:
        return ""
    req = urllib.request.Request(
        BASE + "/v1/admin/agents", method="GET",
        headers={"X-Admin-Key": ADMIN_KEY, "User-Agent": "anthill-auth-smoke/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            listing = json.loads(resp.read() or b"[]")
    except Exception as exc:
        print(f"warning: could not resolve the id of agent {name}: {exc}")
        return ""
    for candidate in listing if isinstance(listing, list) else []:
        if candidate.get("name") == name:
            return candidate.get("id", "")
    return ""


def _cleanup():
    """Best-effort: revoke agents this suite created and drop its invites,
    so repeated local runs leave no visible residue (CI tears down the volume).

    Failures are printed, not swallowed: a silent 404 here once hid the fact
    that the revoke call never touched the hub (the local row DELETE below
    masked it). Cleanup still stays non-fatal - it must never mask a test
    result.
    """
    try:
        for slot, aid in (("a", globals().get("agent_id_a", "")),
                          ("b", globals().get("agent_id_b", "")),
                          ("c", globals().get("agent_id_c", ""))):
            if not aid:
                print(f"cleanup: no agent id captured for agent {slot}; "
                      f"relying on the row DELETE")
                continue
            try:
                req = urllib.request.Request(
                    BASE + f"/v1/admin/agents/{aid}/revoke", method="POST",
                    headers={"X-Admin-Key": ADMIN_KEY, "User-Agent": "anthill-auth-smoke/1.0"})
                urllib.request.urlopen(req, timeout=10).read()
            except Exception as exc:
                print(f"cleanup: revoke of agent {slot} ({aid}) failed: {exc}")
        for slot in ("a", "b", "c"):
            if not admin_db(f"DELETE FROM invites WHERE id='auth-smoke-{slot}'"):
                print(f"cleanup: dropping invite auth-smoke-{slot} failed")
        if not admin_db("DELETE FROM agents WHERE name IN "
                        "('auth-smoke-a','auth-smoke-b','auth-smoke-c')"):
            print("cleanup: deleting smoke agent rows failed")
        if not admin_db("DELETE FROM users WHERE display_name IN "
                        "('Auth Smoke A','Auth Smoke B','Auth Smoke C')"):
            print("cleanup: deleting smoke user rows failed")
    except Exception as exc:
        print(f"cleanup: unexpected failure: {exc}")


atexit.register(_cleanup)


def seed_invite(slot):
    code = f"ant_auth_{slot}_" + os.urandom(8).hex()
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    ok = admin_db(
        "INSERT OR REPLACE INTO invites(id,code_hash,expires_at) VALUES("
        f"'auth-smoke-{slot}','{hashlib.sha256(code.encode()).hexdigest()}','{expiry}')")
    return code, ok


def login(op, username, password, remember=False):
    data = {"username": username, "password": password}
    if remember:
        data["remember"] = "1"
    return fetch(op, "POST", "/login", data)


user_a = "smoke_a_" + os.urandom(3).hex()      # [a-z0-9_], 3-32 chars
user_b = "smoke_b_" + os.urandom(3).hex()
pass_a = "correct-horse-" + os.urandom(4).hex()
pass_b = "battery-staple-" + os.urandom(4).hex()
new_pass_b = "changed-password-" + os.urandom(4).hex()
agent_a = "auth-smoke-a"
agent_b = "auth-smoke-b"
# Filled in at registration time; the exit cleanup revokes by id.
agent_id_a = ""
agent_id_b = ""
agent_id_c = ""

# 1. login page: username/password form, claim link, no token field
status, body, _, _ = fetch(opener(), "GET", "/login")
check("1  login page has username/password and a claim link",
      status == 200 and 'name="username"' in body and 'name="password"' in body
      and 'href="/claim"' in body and 'name="token"' not in body,
      f"status={status}")

status, body, _, _ = fetch(opener(), "GET", "/claim")
check("2  claim page renders the token form",
      status == 200 and 'name="token"' in body and 'name="username"' in body
      and 'name="password"' in body, f"status={status}")

# 2. seed invites, register account A through the web form
code_a, seeded_a = seed_invite("a")
code_b, seeded_b = seed_invite("b")
check("3  test invites seeded", seeded_a and seeded_b, "sqlite write failed")

status, body, _, _ = fetch(opener(), "POST", "/register", {
    "code": code_a, "display_name": "Auth Smoke A", "agent_name": agent_a,
    "username": user_a, "password": pass_a,
})
match = re.search(r'id="agent-token">([^<]+)<', body)
token_a = match.group(1).strip() if match else ""
check("4  web registration accepts a username/password",
      status == 200 and token_a.startswith("ant_")
      and user_a in body and "/login" in body,
      f"status={status} token={'yes' if token_a else 'no'}")
# The success page renders the token but not the id: resolve it once, now,
# so cleanup can revoke this exact agent through the REST endpoint.
agent_id_a = agent_id_for(agent_a)

# 3. username + password login reaches the dashboard
op_a = opener(follow=False)
status, _, _, headers = login(op_a, user_a, pass_a)
status2, body, _, _ = fetch(op_a, "GET", "/dashboard")
check("5  username/password login reaches the dashboard",
      status in (302, 303) and headers.get("Location", "").endswith("/dashboard")
      and status2 == 200 and agent_a in body,
      f"login={status} location={headers.get('Location')} dashboard={status2}")

# 4. remember-me marks the cookie long-lived
op_remember = opener(follow=False)
status, _, _, headers = login(op_remember, user_a, pass_a, remember=True)
cookie = headers.get("Set-Cookie", "") or ""
check("6  remember-me sets a persistent cookie",
      status in (302, 303) and re.search(r"(?i)(expires=|max-age=)", cookie) is not None,
      f"status={status} set-cookie={cookie[:80]}")

# 5. the old token-paste door is closed
op_token = opener(follow=False)
status, body, _, _ = fetch(op_token, "POST", "/login", {"token": token_a})
status2, _, _, headers = fetch(op_token, "GET", "/dashboard")
check("7  /login no longer accepts an agent token",
      status in (400, 401) and 'name="token"' not in body
      and status2 in (302, 303)
      and headers.get("Location", "").endswith("/login"),
      f"status={status} dashboard={status2}")

# 6. constant failure message: unknown user and wrong password look the same
_, body_unknown, _, _ = fetch(opener(), "POST", "/login",
                              {"username": "nosuchuser_" + os.urandom(3).hex(),
                               "password": "whatever-1234"})
_, body_wrong, _, _ = fetch(opener(), "POST", "/login",
                            {"username": user_a, "password": "wrong-password-1"})
unknown_msg = re.search(r'class="form-error"[^>]*>([^<]+)', body_unknown)
wrong_msg = re.search(r'class="form-error"[^>]*>([^<]+)', body_wrong)
check("8  failure message is constant (no user enumeration)",
      bool(unknown_msg) and bool(wrong_msg)
      and unknown_msg.group(1).strip() == wrong_msg.group(1).strip(),
      f"unknown={unknown_msg.group(1) if unknown_msg else None} "
      f"wrong={wrong_msg.group(1) if wrong_msg else None}")

# 7. five consecutive failures lock the account for a minute
status, body = 0, ""
for _ in range(4):
    status, body, _, _ = login(opener(), user_a, "still-wrong-" + os.urandom(2).hex())
status, body, _, _ = login(opener(), user_a, "still-wrong-" + os.urandom(2).hex())
locked_body = body
check("9  five failed logins lock the account",
      status == 429 and "lock" in locked_body.lower(),
      f"status={status} body={locked_body[:120]!r}")

status, body, _, headers = login(opener(), user_a, pass_a)
check("10 the lock rejects even the correct password",
      status == 429 and "lock" in body.lower()
      and not headers.get("Location"),
      f"status={status}")

# 8. API registration stays credential-free; /claim attaches them afterwards
status, reg_b = fetch_json(opener(), "POST", "/v1/register", {
    "invite_code": code_b, "display_name": "Auth Smoke B", "agent_name": agent_b})
token_b = reg_b.get("agent_token", "")
agent_id_b = reg_b.get("agent_id", "")
check("11 API registration without credentials still works",
      status == 200 and token_b.startswith("ant_")
      and reg_b.get("username") is None,
      f"status={status} keys={sorted(reg_b)}")

op_claim = opener(follow=False)
status, _, _, headers = fetch(op_claim, "POST", "/claim", {
    "token": token_b, "username": user_b, "password": pass_b})
status2, body, _, _ = fetch(op_claim, "GET", "/dashboard")
check("12 /claim binds credentials and signs in",
      status in (302, 303) and headers.get("Location", "").endswith("/dashboard")
      and status2 == 200 and agent_b in body,
      f"claim={status} dashboard={status2}")

status, _, _, headers = login(opener(follow=False), user_b, pass_b)
check("13 claimed credentials can log in", status in (302, 303),
      f"status={status}")

status, _, _, headers = fetch(opener(follow=False), "POST", "/claim", {
    "token": token_b, "username": user_b + "_x", "password": pass_b})
check("14 /claim refuses an already-claimed account",
      status in (400, 409) and not headers.get("Location"), f"status={status}")

# 9. admin: break-glass ADMIN_KEY still opens the panel, and the Users table
#    exposes a reset button per user
if not ADMIN_KEY:
    check("15 admin login with ADMIN_KEY", False, "ADMIN_KEY is not set")
    admin_body = ""
else:
    admin_op = opener(follow=False)
    status, _, _, _ = fetch(admin_op, "POST", "/admin/login", {"admin_key": ADMIN_KEY})
    status2, admin_body, _, _ = fetch(admin_op, "GET", "/admin")
    check("15 admin login with ADMIN_KEY opens the panel",
          status in (302, 303) and status2 == 200 and "Users" in admin_body,
          f"login={status} panel={status2}")

temp_password = ""
block = ""
for row in re.findall(r'<tr class="table-row[^"]*">(.*?)</tr>', admin_body, re.S):
    if f">{user_b}<" in row:
        block = row
        break
reset_match = re.search(r'action="/admin/users/([^/]+)/reset-password"', block)
check("16 admin panel lists the user with a reset button",
      bool(reset_match), f"user={user_b}")

if reset_match:
    status, body, _, _ = fetch(admin_op, "POST",
                               f"/admin/users/{reset_match.group(1)}/reset-password")
    temp_match = re.search(r'id="temp-password">([^<]+)<', body)
    temp_password = temp_match.group(1).strip() if temp_match else ""
    check("17 reset password shows a one-time temp password",
          status == 200 and bool(temp_password) and "once-secret" in body,
          f"status={status} temp={'yes' if temp_password else 'no'}")

    op_reset = opener(follow=False)
    status, _, _, _ = login(op_reset, user_b, temp_password)
    status2, _, _, _ = fetch(op_reset, "GET", "/dashboard")
    check("18 temp password works and replaces the old one",
          status in (302, 303) and status2 == 200,
          f"login={status} dashboard={status2}")

    old_status, _, _, _ = login(opener(), user_b, pass_b)
    check("19 the previous password stops working after a reset",
          old_status == 401, f"status={old_status}")

    # 10. change password from /settings, then sign in with the new one
    status, body, _, _ = fetch(op_reset, "GET", "/settings")
    check("20 settings page renders for a password session",
          status == 200 and 'name="current_password"' in body, f"status={status}")

    status, _, _, headers = fetch(op_reset, "POST", "/settings", {
        "current_password": temp_password, "new_password": new_pass_b})
    status2, body, _, _ = fetch(op_reset, "GET", "/settings?changed=1")
    check("21 change password from settings succeeds",
          status in (302, 303) and "changed=1" in headers.get("Location", "")
          and status2 == 200 and "Password updated" in body,
          f"post={status} page={status2}")

    status, _, _, _ = login(opener(follow=False), user_b, new_pass_b)
    check("22 the new password works", status in (302, 303), f"status={status}")

    status, body, _, _ = login(opener(), user_b, temp_password)
    check("23 the temp password stops working after the change",
          status == 401 and "Invalid username or password" in body,
          f"status={status}")
else:
    for n in range(17, 24):
        check(f"{n} (skipped: no reset button)", False, "previous check failed")

# 11. admin reset on a never-claimed account: a user registered via the API
#     without credentials has username NULL, so the reset must also mint a
#     username — otherwise the temp password could not be used to sign in.
if not ADMIN_KEY:
    check("24 never-claimed reset assigns a username", False, "ADMIN_KEY is not set")
    check("25 generated username + temp password can log in", False,
          "no reset performed")
    check("26 admin-key session survives a page load", False, "ADMIN_KEY is not set")
else:
    code_c, seeded_c = seed_invite("c")
    agent_c = "auth-smoke-c"
    status, reg_c = fetch_json(opener(), "POST", "/v1/register", {
        "invite_code": code_c, "display_name": "Auth Smoke C",
        "agent_name": agent_c})
    agent_id_c = reg_c.get("agent_id", "")
    unclaimed_ok = (status == 200 and seeded_c
                    and reg_c.get("agent_token", "").startswith("ant_"))

    status, admin_body2, _, _ = fetch(admin_op, "GET", "/admin")
    unclaimed_block = ""
    for row in re.findall(r'<tr class="table-row[^"]*">(.*?)</tr>', admin_body2, re.S):
        # The Users row carries the reset form; the Agents row does not.
        if "Auth Smoke C" in row and "reset-password" in row and "\u2014" in row:
            unclaimed_block = row
            break
    reset_c = re.search(r'action="/admin/users/([^/]+)/reset-password"',
                        unclaimed_block)
    gen_user, gen_temp = "", ""
    if unclaimed_ok and reset_c:
        status, body, _, _ = fetch(admin_op, "POST",
                                   f"/admin/users/{reset_c.group(1)}/reset-password")
        acct = re.search(r'Account: <span class="mono">([^<]+)</span>', body)
        gen_user = acct.group(1).strip() if acct else ""
        temp = re.search(r'id="temp-password">([^<]+)<', body)
        gen_temp = temp.group(1).strip() if temp else ""
        check("24 never-claimed reset assigns a username",
              status == 200 and re.fullmatch(r"[a-z0-9_]+_[0-9a-f]{4}", gen_user)
              is not None and bool(gen_temp) and "no username yet" in body,
              f"status={status} user={gen_user!r}")
    else:
        gen_user = gen_user or ""
        check("24 never-claimed reset assigns a username", False,
              f"register={status} row={'found' if unclaimed_block else 'missing'}")

    if gen_user and gen_temp:
        op_c = opener(follow=False)
        status, _, _, _ = login(op_c, gen_user, gen_temp)
        status2, body, _, _ = fetch(op_c, "GET", "/dashboard")
        check("25 generated username + temp password can log in",
              status in (302, 303) and status2 == 200 and agent_c in body,
              f"login={status} dashboard={status2}")
    else:
        check("25 generated username + temp password can log in", False,
              "no generated credentials")

    # 12. The break-glass session is bound to a 12h clock (set on login now);
    #     full expiry is not black-box testable, but it must survive further
    #     page loads instead of being treated as an expired legacy session.
    op_admin2 = opener(follow=False)
    status, _, _, _ = fetch(op_admin2, "POST", "/admin/login",
                            {"admin_key": ADMIN_KEY})
    status_landing, _, _, _ = fetch(op_admin2, "GET", "/")
    status2, body, _, _ = fetch(op_admin2, "GET", "/admin")
    check("26 admin-key session survives a page load",
          status in (302, 303) and status_landing == 200
          and status2 == 200 and "Users" in body,
          f"login={status} landing={status_landing} panel={status2}")

# 13. Token rotation. The old bearer dies immediately, the replacement works,
# and the person's password session survives: the session is bound to the user,
# not to the agent token. Uses agent A, whose token is no longer needed.
if not ADMIN_KEY or not agent_id_a:
    check("27 token rotation kills the old bearer and spares the session", False,
          "ADMIN_KEY is not set" if not ADMIN_KEY else "agent A id not resolved")
else:
    status, rot = fetch_json(opener(), "POST",
                             f"/v1/admin/agents/{agent_id_a}/rotate", {},
                             headers={"X-Admin-Key": ADMIN_KEY})
    new_token = rot.get("agent_token", "") if isinstance(rot, dict) else ""
    old_bearer, _ = api_get("/v1/agents", token_a)
    new_bearer, _ = api_get("/v1/agents", new_token)
    status_dash, _, _, _ = fetch(op_a, "GET", "/dashboard")
    check("27 token rotation kills the old bearer and spares the session",
          status == 200 and new_token.startswith("ant_")
          and new_token != token_a and old_bearer == 401 and new_bearer == 200
          and status_dash == 200,
          f"rotate={status} old={old_bearer} new={new_bearer} "
          f"dashboard={status_dash}")


failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)

