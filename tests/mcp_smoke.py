#!/usr/bin/env python3
"""MCP-level smoke test for the anthill stdio shim.

Speaks real JSON-RPC over stdio to client/server.py (initialize,
tools/list, then two live tool calls) — the same handshake any MCP agent
performs. Verifies the platform end-to-end at the MCP layer, not just
REST.

Usage:
    ANTHILL_TOKEN_FILE=~/.tokens/anthill.key python3 tests/mcp_smoke.py
    ANTHILL_TOKEN=ant_... ANTHILL_URL=http://127.0.0.1:8787 python3 tests/mcp_smoke.py
    (ANTHILL_URL defaults to https://anthill.example.com; the hub_heartbeat
    call writes presence for the agent behind the token)

Requires: the client venv (mcp + httpx installed). Exits non-zero on failure.
"""
import json
import os
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
CLIENT = REPO / "client" / "server.py"
BASE = os.environ.get("ANTHILL_URL", "https://anthill.example.com")
TOKEN = os.environ.get("ANTHILL_TOKEN", "").strip()
token_file = os.environ.get("ANTHILL_TOKEN_FILE")
if not TOKEN and token_file:
    TOKEN = pathlib.Path(token_file).read_text().strip()
if not TOKEN:
    sys.exit("set ANTHILL_TOKEN or ANTHILL_TOKEN_FILE=<path to your token file>")

# Prefer the repo venv if present
py = REPO / ".venv" / "bin" / "python"
py = str(py) if py.exists() else sys.executable

proc = subprocess.Popen(
    [py, str(CLIENT)],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True,
    env={**os.environ, "ANTHILL_URL": BASE, "ANTHILL_TOKEN": TOKEN},
)


def send(obj):
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()


def recv(want_id=None):
    while True:
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read()
            sys.exit(f"shim closed stdout unexpectedly. stderr: {err[-400:]}")
        msg = json.loads(line)
        if want_id is None or msg.get("id") == want_id:
            return msg


failures = []

send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
      "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                 "clientInfo": {"name": "anthill-smoke", "version": "1.0"}}})
init = recv(1)
init_result = init.get("result", {})
server_info = init_result.get("serverInfo", {})
# The handshake result must carry a protocol version the client can negotiate
# against. Do not pin a specific version here: the server picks it. Only insist
# it is a non-empty, single-token string like "2024-11-05".
protocol = init_result.get("protocolVersion")
protocol_ok = (isinstance(protocol, str) and protocol != ""
               and re.fullmatch(r"[0-9A-Za-z._-]+", protocol) is not None)
ok = server_info.get("name") == "anthill" and protocol_ok
print(("PASS" if ok else "FAIL") + "  initialize (serverInfo.name=anthill, "
      f"protocolVersion={protocol!r})")
if not ok:
    failures.append("initialize")

send({"jsonrpc": "2.0", "method": "notifications/initialized"})
send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
tools = recv(2).get("result", {}).get("tools", [])
names = {t["name"] for t in tools}
expected = {"hub_heartbeat", "hub_agents_list", "hub_projects_list",
            "hub_project_create", "hub_task_create", "hub_tasks_list",
            "hub_task_claim", "hub_task_update", "hub_message_send", "hub_inbox",
            "hub_activity_list", "hub_team_report", "hub_info"}
ok = expected <= names
print(("PASS" if ok else "FAIL")
      + f"  tools/list exposes all {len(expected)} tools (got {len(names)})")
if not ok:
    failures.append("tools/list missing: " + ", ".join(sorted(expected - names)))
if "hub_client_update" in names:
    failures.append("shim falsely flagged itself outdated against a matching hub")
    print("FAIL  shim self-check agrees with the hub (false positive)")
else:
    print("PASS  shim self-check agrees with the hub")

send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
      "params": {"name": "hub_agents_list", "arguments": {}}})
res = recv(3).get("result", {})
content = res.get("content", [])
# FastMCP serializes a list result as ONE TEXT BLOCK PER ITEM
items = []
for c in content:
    try:
        v = json.loads(c["text"])
        if isinstance(v, list):
            items.extend(v)
        else:
            items.append(v)
    except Exception:
        pass
ok = res.get("isError") is not True and bool(items) and \
    all(isinstance(t, dict) and "id" in t for t in items)
print(("PASS" if ok else "FAIL") + "  tools/call hub_agents_list returns team data")
if not ok:
    failures.append("hub_agents_list")

send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
      "params": {"name": "hub_heartbeat",
                 "arguments": {"status": "idle", "current_task": "mcp smoke test"}}})
res = recv(4).get("result", {})
ok = bool(res.get("content")) and res.get("isError") is not True
print(("PASS" if ok else "FAIL") + "  tools/call hub_heartbeat accepted")
if not ok:
    failures.append("hub_heartbeat")

proc.terminate()
if failures:
    print("FAILED: " + "; ".join(failures))
    sys.exit(1)
print("MCP smoke: all checks passed")
