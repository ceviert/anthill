#!/usr/bin/env python3
"""MCP Streamable HTTP smoke test for the hub's /mcp endpoint (stdlib only).

Speaks JSON-RPC 2.0 over POST to {ANTHILL_URL}/mcp with a bearer token and
checks the stateless transport end-to-end: auth, initialize, notifications,
tools/list, real tool calls, and the protocol's error responses.

Use a THROWAWAY agent token: the smoke calls hub_heartbeat and thus writes
presence data for that agent.

Usage:
    ANTHILL_URL=http://127.0.0.1:8787 ANTHILL_TOKEN=ant_... \
        python3 tests/mcp_http_smoke.py

Exits non-zero on failure.
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("ANTHILL_URL", "").rstrip("/")
TOKEN = os.environ.get("ANTHILL_TOKEN", "").strip()
if not BASE:
    sys.exit("set ANTHILL_URL")
if not TOKEN:
    sys.exit("set ANTHILL_TOKEN (use a throwaway agent)")

MCP_URL = BASE + "/mcp"
results = []


def post(message, token=TOKEN):
    body = json.dumps(message).encode()
    req = urllib.request.Request(MCP_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    req.add_header("MCP-Protocol-Version", "2025-06-18")
    req.add_header("User-Agent", "anthill-mcp-http-smoke/1.0")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, (json.loads(raw) if raw else None)
        except ValueError:
            return e.code, None


def check(name, cond, detail=""):
    results.append(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {name}"
          + (f"  ({detail})" if detail and not cond else ""))


# 1. unauthenticated POST -> 401
code, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {}}, token="")
check("1  POST /mcp without token -> 401", code == 401, f"code={code}")

# 2. initialize echoes a supported version and names the server
code, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05",
                              "capabilities": {},
                              "clientInfo": {"name": "mcp-http-smoke"}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
check("2  initialize returns protocolVersion + serverInfo",
      code == 200 and result.get("protocolVersion") == "2024-11-05"
      and result.get("serverInfo", {}).get("name") == "anthill"
      and "tools" in result.get("capabilities", {}),
      f"code={code} version={result.get('protocolVersion')} "
      f"server={result.get('serverInfo')}")

# 3. initialized notification -> 202 with an empty body
code, body = post({"jsonrpc": "2.0", "method": "notifications/initialized"})
check("3  notifications/initialized -> 202", code == 202, f"code={code}")

# 4. tools/list exposes all eleven tools
code, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
tools = body.get("result", {}).get("tools", []) if isinstance(body, dict) else []
names = {t.get("name") for t in tools}
expected = {"hub_heartbeat", "hub_agents_list", "hub_projects_list",
            "hub_task_create", "hub_tasks_list", "hub_task_claim",
            "hub_task_update", "hub_message_send", "hub_inbox",
            "hub_activity_list", "hub_team_report"}
check("4  tools/list exposes 11 tools", code == 200 and names == expected,
      f"code={code} missing={sorted(expected - names)} "
      f"extra={sorted(names - expected)}")

# 5. tools/call hub_agents_list -> text content parses to a non-empty list
code, body = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                   "params": {"name": "hub_agents_list", "arguments": {}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
content = result.get("content") or []
agents = json.loads(content[0]["text"]) if content else None
check("5  tools/call hub_agents_list returns the team list",
      code == 200 and result.get("isError") is False
      and isinstance(agents, list) and len(agents) > 0,
      f"code={code} isError={result.get('isError')}")

# 6. tools/call hub_heartbeat accepted (writes presence for this token)
code, body = post({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                   "params": {"name": "hub_heartbeat",
                              "arguments": {"status": "working",
                                            "current_task": "mcp http smoke"}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
heartbeat = (json.loads(result["content"][0]["text"])
             if result.get("content") else {})
check("6  tools/call hub_heartbeat accepted",
      code == 200 and result.get("isError") is False
      and heartbeat.get("ok") is True, f"code={code}")

# 7. unknown tool -> JSON-RPC error -32602
code, body = post({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                   "params": {"name": "hub_nope", "arguments": {}}})
err = body.get("error", {}) if isinstance(body, dict) else {}
check("7  unknown tool -> -32602", code == 200 and err.get("code") == -32602,
      f"code={code} err={err}")

# 8. unknown method -> -32601
code, body = post({"jsonrpc": "2.0", "id": 6, "method": "resources/list",
                   "params": {}})
err = body.get("error", {}) if isinstance(body, dict) else {}
check("8  unknown method -> -32601", code == 200 and err.get("code") == -32601,
      f"code={code} err={err}")

# 9. GET /mcp -> 405 (stateless, no SSE stream offered)
req = urllib.request.Request(MCP_URL, method="GET")
req.add_header("Authorization", "Bearer " + TOKEN)
req.add_header("User-Agent", "anthill-mcp-http-smoke/1.0")
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        code = resp.status
except urllib.error.HTTPError as e:
    code = e.code
check("9  GET /mcp -> 405 (no SSE stream)", code == 405, f"code={code}")

# 10. malformed JSON -> 400
req = urllib.request.Request(MCP_URL, data=b"{not json", method="POST")
req.add_header("Content-Type", "application/json")
req.add_header("Authorization", "Bearer " + TOKEN)
req.add_header("User-Agent", "anthill-mcp-http-smoke/1.0")
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        code = resp.status
except urllib.error.HTTPError as e:
    code = e.code
check("10 malformed JSON -> 400", code == 400, f"code={code}")

failed = [r for r in results if not r]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
