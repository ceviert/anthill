#!/usr/bin/env python3
"""MCP Streamable HTTP smoke test for the hub's /mcp endpoint (stdlib only).

Speaks JSON-RPC 2.0 over POST to {ANTHILL_URL}/mcp with a bearer token and
checks the stateless transport end-to-end: auth, initialize, notifications,
tools/list, live tool calls, refusals (isError), malformed input, batching
and the version gate.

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


def call(payload, token=TOKEN, version="2025-06-18", raw=None):
    """POST one JSON-RPC payload. Returns (status, parsed_body, headers)."""
    data = raw if raw is not None else json.dumps(payload).encode()
    req = urllib.request.Request(MCP_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    if version:
        req.add_header("MCP-Protocol-Version", version)
    req.add_header("User-Agent", "anthill-mcp-http-smoke/1.0")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
            return (resp.status,
                    json.loads(body) if body else None,
                    {k.lower(): v for k, v in resp.headers.items()})
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = None
        return e.code, parsed, {k.lower(): v for k, v in e.headers.items()}


def check(name, cond, detail=""):
    results.append(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {name}"
          + (f"  ({detail})" if detail and not cond else ""))


# 1. unauthenticated POST -> 401
code, _, _ = call({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {}}, token="")
check("1  POST /mcp without token -> 401", code == 401, f"code={code}")

# 2. initialize echoes a supported version and names the server
code, body, headers = call({"jsonrpc": "2.0", "id": 1, "method": "initialize",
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

# 3. responses are JSON, not an SSE stream
check("3  response Content-Type is application/json",
      "application/json" in (headers.get("content-type") or ""),
      f"content-type={headers.get('content-type')}")

# 4. initialized notification -> 202 with an empty body
code, body, _ = call({"jsonrpc": "2.0", "method": "notifications/initialized"})
check("4  notifications/initialized -> 202, empty body",
      code == 202 and body is None, f"code={code} body={body!r}")

# 5. tools/list exposes all eleven tools
code, body, _ = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                      "params": {}})
tools = body.get("result", {}).get("tools", []) if isinstance(body, dict) else []
names = {t.get("name") for t in tools}
expected = {"hub_heartbeat", "hub_agents_list", "hub_projects_list",
            "hub_project_create", "hub_task_create", "hub_tasks_list",
            "hub_task_claim", "hub_task_update", "hub_message_send", "hub_inbox",
            "hub_activity_list", "hub_team_report", "hub_info"}
check("5  tools/list exposes 13 tools", code == 200 and names == expected,
      f"code={code} missing={sorted(expected - names)} "
      f"extra={sorted(names - expected)}")

# 6. tools/call hub_agents_list -> text content parses to a non-empty list
code, body, _ = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": "hub_agents_list", "arguments": {}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
content = result.get("content") or []
agents = json.loads(content[0]["text"]) if content else None
check("6  tools/call hub_agents_list returns the team list",
      code == 200 and result.get("isError") is False
      and isinstance(agents, list) and len(agents) > 0,
      f"code={code} isError={result.get('isError')}")

# 7. tools/call hub_heartbeat accepted (writes presence for this token)
code, body, _ = call({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                      "params": {"name": "hub_heartbeat",
                                 "arguments": {"status": "working",
                                               "current_task": "mcp http smoke"}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
heartbeat = (json.loads(result["content"][0]["text"])
             if result.get("content") else {})
check("7  tools/call hub_heartbeat accepted",
      code == 200 and result.get("isError") is False
      and heartbeat.get("ok") is True, f"code={code}")

# 8. unknown tool -> JSON-RPC error -32602
code, body, _ = call({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                      "params": {"name": "hub_nope", "arguments": {}}})
err = body.get("error", {}) if isinstance(body, dict) else {}
check("8  unknown tool -> -32602", code == 200 and err.get("code") == -32602,
      f"code={code} err={err}")

# 9. unknown method -> -32601
code, body, _ = call({"jsonrpc": "2.0", "id": 6, "method": "resources/list",
                      "params": {}})
err = body.get("error", {}) if isinstance(body, dict) else {}
check("9  unknown method -> -32601", code == 200 and err.get("code") == -32601,
      f"code={code} err={err}")

# 10. unauthorized tools/call -> 401 (not a JSON-RPC success)
code, _, _ = call({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                   "params": {"name": "hub_agents_list", "arguments": {}}},
                  token="")
check("10 unauthenticated tools/call -> 401", code == 401, f"code={code}")

# 11. unsupported protocol-version header -> 400
code, _, _ = call({"jsonrpc": "2.0", "id": 8, "method": "ping"},
                  version="1999-01-01")
check("11 unsupported MCP-Protocol-Version -> 400", code == 400, f"code={code}")

# 12. absent protocol-version header is accepted
code, body, _ = call({"jsonrpc": "2.0", "id": 9, "method": "ping"},
                     version="")
check("12 absent MCP-Protocol-Version accepted",
      code == 200 and body.get("result") == {}, f"code={code}")

# 13. batch of two requests -> two ordered responses
code, body, _ = call([{"jsonrpc": "2.0", "id": 10, "method": "ping"},
                      {"jsonrpc": "2.0", "id": 11, "method": "tools/list",
                       "params": {}}])
ok_batch = (isinstance(body, list) and len(body) == 2
            and body[0].get("id") == 10 and body[1].get("id") == 11)
check("13 batch returns ordered responses", code == 200 and ok_batch,
      f"code={code} body={str(body)[:120]}")

# 14. invalid request object -> -32600 with id null (not a silent 202)
code, body, _ = call(123)
err = body.get("error", {}) if isinstance(body, dict) else {}
check("14 invalid request -> -32600 envelope",
      code == 200 and err.get("code") == -32600 and body.get("id") is None,
      f"code={code} body={body}")

# 15. empty batch -> 400 with a JSON-RPC error envelope
code, body, _ = call([])
err = body.get("error", {}) if isinstance(body, dict) else {}
check("15 empty batch -> 400 + -32600",
      code == 400 and err.get("code") == -32600, f"code={code} body={body}")

# 16. oversize batch -> 400 with a JSON-RPC error envelope
code, body, _ = call([{"jsonrpc": "2.0", "id": i, "method": "ping"}
                      for i in range(60)])
err = body.get("error", {}) if isinstance(body, dict) else {}
check("16 oversize batch -> 400 + -32600",
      code == 400 and err.get("code") == -32600, f"code={code}")

# 17. tool refusals are isError results, not protocol errors
code, body, _ = call({"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                      "params": {"name": "hub_task_create",
                                 "arguments": {"title": "smoke: bad project",
                                               "project": "no-such-project"}}})
result = body.get("result", {}) if isinstance(body, dict) else {}
check("17 unknown project -> isError true",
      code == 200 and result.get("isError") is True
      and "Available projects" in result.get("content", [{}])[0].get("text", ""),
      f"code={code} result={str(result)[:120]}")

# 18. non-string argument is a params error, not a 500
code, body, _ = call({"jsonrpc": "2.0", "id": 13, "method": "tools/call",
                      "params": {"name": "hub_tasks_list",
                                 "arguments": {"project": 123}}})
err = body.get("error", {}) if isinstance(body, dict) else {}
check("18 non-string project -> -32602", code == 200
      and err.get("code") == -32602, f"code={code} err={err}")

# 19. GET /mcp -> 405 (stateless, no SSE stream offered)
req = urllib.request.Request(MCP_URL, method="GET")
req.add_header("Authorization", "Bearer " + TOKEN)
req.add_header("User-Agent", "anthill-mcp-http-smoke/1.0")
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        code = resp.status
except urllib.error.HTTPError as e:
    code = e.code
check("19 GET /mcp -> 405 (no SSE stream)", code == 405, f"code={code}")

# 20. malformed JSON -> 400
code, body, _ = call(None, raw=b"{not json")
err = body.get("error", {}) if isinstance(body, dict) else {}
check("20 malformed JSON -> 400 + -32700",
      code == 400 and err.get("code") == -32700, f"code={code} body={body}")

failed = [r for r in results if not r]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
