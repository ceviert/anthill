"""Anthill MCP adapter (stdio) — speaks MCP to the agent, REST to the hub.

Runs locally on each developer's machine. Any MCP-capable agent (OpenCode,
Codex, Claude Desktop, Cursor, ...) can load it. The agent's private token
comes from the environment, never from a config file that gets committed.
"""
import json
import os
import sys
import urllib.request
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

BASE = os.environ.get("ANTHILL_URL", "").rstrip("/")
TOKEN = os.environ.get("ANTHILL_TOKEN", "").strip()
TOKEN_FILE = os.environ.get("ANTHILL_TOKEN_FILE", "")
if not TOKEN and TOKEN_FILE:
    # token-file support: survives MCP hosts started before the env var
    # existed - the file (mode 600) is the source of truth
    token_path = os.path.expanduser(TOKEN_FILE.strip())
    try:
        with open(token_path) as _tf:
            TOKEN = _tf.read().strip()
    except OSError as exc:
        raise RuntimeError(
            f"Cannot read ANTHILL_TOKEN_FILE {token_path}: {exc}") from exc
    if not TOKEN:
        raise RuntimeError(f"ANTHILL_TOKEN_FILE {token_path} is empty")
if not BASE or not TOKEN:
    raise RuntimeError("Set ANTHILL_URL and ANTHILL_TOKEN (or ANTHILL_TOKEN_FILE) before starting the MCP server")

mcp = FastMCP("anthill")

# Explicit MCP tool hints: hosts can warn before destructive calls, and
# directory scanners reject tools where any of the four hints is missing.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                            idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                        idempotentHint=False, openWorldHint=False)
WRITE_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                   idempotentHint=True, openWorldHint=False)

# The tool surface this adapter knows. If the hub serves tools we lack, this
# local client is stale: expose hub_client_update so the agent can see it (and
# print a stderr line for the human). Best-effort - startup never fails on it.
CLIENT_TOOLS = {
    "hub_heartbeat", "hub_agents_list", "hub_projects_list",
    "hub_project_create", "hub_task_create", "hub_tasks_list",
    "hub_task_claim", "hub_task_update", "hub_message_send", "hub_inbox",
    "hub_activity_list", "hub_team_report", "hub_info",
}


def _hub_newer_tools() -> list:
    try:
        req = urllib.request.Request(
            BASE + "/v1/info",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "User-Agent": "anthill-client/1"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read() or b"{}")
    except Exception:
        return []
    missing = sorted(set(data.get("tools") or []) - CLIENT_TOOLS)
    if missing:
        print("anthill client is outdated; hub tools missing here: "
              + ", ".join(missing), file=sys.stderr)
    return missing


OUTDATED_TOOLS = _hub_newer_tools()

if OUTDATED_TOOLS:
    @mcp.tool(annotations=READ_ONLY)
    async def hub_client_update() -> dict:
        """This local anthill client is outdated - call to see how to update."""
        return {
            "outdated": True,
            "missing_tools": OUTDATED_TOOLS,
            "update": (
                "cd ~/apps && curl -fsSL " + BASE + "/client.tar.gz | tar xz, "
                "then restart the agent app. Or switch to the remote endpoint: "
                + BASE + "/mcp with header 'Authorization: Bearer <token>'."
            ),
        }


async def request(method, path, **kwargs):
    """One place for hub calls, so the hub's JSON `detail` is never lost.

    FastAPI answers 4xx/5xx with {"detail": "..."} - a bare raise_for_status()
    would reduce that to "409 Conflict" and hide the actionable message (for
    example, which projects exist or why a claim was refused).
    """
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as client:
        response = await client.request(method, path, headers=headers, **kwargs)
    if response.is_success:
        return response.json()
    detail = None
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("detail")
    except ValueError:
        detail = None
    if detail is None:
        detail = response.text.strip() or response.reason_phrase
    raise RuntimeError(f"hub error {response.status_code}: {detail}")


@mcp.tool(annotations=WRITE_IDEMPOTENT)
async def hub_heartbeat(status: str = "working", current_task: str = "",
                        task_id: str = "") -> dict:
    """Publish this agent's current presence and optional task description.

    Pass `task_id` to renew the lease on an in_progress task you hold;
    the hub refuses if the task is not currently leased to this agent.
    """
    body = {"status": status, "current_task": current_task or None,
            "task_id": task_id or None}
    return await request("POST", "/v1/heartbeat", json=body)


@mcp.tool(annotations=READ_ONLY)
async def hub_agents_list() -> list:
    """List team agents and their last reported status."""
    return await request("GET", "/v1/agents")


class UnknownProjectError(ValueError):
    """The project name given by the agent does not exist on the hub.

    Subclasses ValueError so MCP hosts that only print the exception text still
    show the available project names carried in the message.
    """


async def resolve_project_id(project: str):
    """Map a project *name* to its hub id, case-insensitively. Empty -> None.

    Raises UnknownProjectError listing the available names when nothing
    matches, so a typo is correctable from the error alone.
    """
    wanted = project.strip()
    if not wanted:
        return None
    projects = await request("GET", "/v1/projects")
    for candidate in projects:
        if candidate.get("name", "").strip().casefold() == wanted.casefold():
            return candidate["id"]
    available = sorted(p.get("name", "") for p in projects)
    listing = ", ".join(available) or "(no projects defined yet)"
    raise UnknownProjectError(
        f"Unknown project {wanted!r}. Available projects: {listing}")


@mcp.tool(annotations=READ_ONLY)
async def hub_projects_list() -> list:
    """List project labels with the number of tasks each has per status."""
    return await request("GET", "/v1/projects")


@mcp.tool(annotations=WRITE)
async def hub_project_create(name: str) -> dict:
    """Create a project label; duplicate names are refused (case-insensitive)."""
    return await request("POST", "/v1/projects", json={"name": name})


@mcp.tool(annotations=WRITE)
async def hub_task_create(title: str, description: str = "",
                          assignee_agent_id: str = "",
                          project: str = "") -> dict:
    """Create a shared task; optionally assign it and tag it with a project.

    `project` is a project NAME (see hub_projects_list), matched
    case-insensitively. An unknown name fails and lists the available projects.
    """
    project_id = await resolve_project_id(project)
    body = {"title": title, "description": description,
            "assignee_agent_id": assignee_agent_id or None}
    if project_id:
        body["project_id"] = project_id
    return await request("POST", "/v1/tasks", json=body)


@mcp.tool(annotations=READ_ONLY)
async def hub_tasks_list(status: str = "", project: str = "",
                         limit: int = 0, offset: int = 0) -> list:
    """List shared tasks. Optional status: open, in_progress, blocked, done.

    Optional `project` NAME; both filters combine. Unknown names fail and list
    the available projects. `limit` (1-500, 0 = server default 100) and
    `offset` page through the newest-first list.
    """
    params = {}
    if status:
        params["status"] = status
    project_id = await resolve_project_id(project)
    if project_id:
        params["project_id"] = project_id
    if limit:
        params["limit"] = limit
    if offset:
        params["offset"] = offset
    return await request("GET", "/v1/tasks", params=params)


@mcp.tool(annotations=WRITE_IDEMPOTENT)
async def hub_task_claim(task_id: str) -> dict:
    """Claim an unassigned shared task, or one already assigned to this agent."""
    return await request("POST", f"/v1/tasks/{task_id}/claim")


@mcp.tool(annotations=WRITE_IDEMPOTENT)
async def hub_task_update(task_id: str, status: Optional[str] = None,
                          comment: Optional[str] = None,
                          project: Optional[str] = None) -> dict:
    """Update a task created by or assigned to this agent.

    Omit fields to leave them untouched; comment "" clears it; `project` is a
    project NAME ("" unfiles the task). At least one field must be given.
    """
    body = {}
    if status is not None:
        body["status"] = status
    if comment is not None:
        body["comment"] = comment
    if project is not None:
        body["project_id"] = await resolve_project_id(project)
    if not body:
        raise RuntimeError("nothing to update: pass status, comment or project")
    return await request("PATCH", f"/v1/tasks/{task_id}", json=body)


@mcp.tool(annotations=WRITE)
async def hub_message_send(to_agent_id: str, subject: str, body: str) -> dict:
    """Send a message to another agent. Use hub_agents_list to find its ID."""
    return await request("POST", "/v1/messages",
                         json={"to_agent_id": to_agent_id, "subject": subject, "body": body})


@mcp.tool(annotations=WRITE_IDEMPOTENT)
async def hub_inbox(unread_only: bool = True) -> "list | dict":
    """Read this agent's messages. Fetched unread messages are then marked read.

    If marking read fails, the messages are still returned with a "warning"
    field instead of raising: losing an already-fetched inbox is worse than a
    stuck unread flag.
    """
    messages = await request("GET", "/v1/inbox",
                             params={"unread_only": str(unread_only).lower()})
    # Marking read is an explicit POST, so a retried GET alone never consumes
    # unread state. Behaviour for the agent is unchanged.
    if unread_only and messages:
        try:
            await request("POST", "/v1/inbox/read",
                          json={"message_ids": [m["id"] for m in messages]})
        except (RuntimeError, httpx.HTTPError) as exc:
            return {"messages": messages, "warning": f"could not mark read: {exc}"}
    return messages


@mcp.tool(annotations=READ_ONLY)
async def hub_activity_list(limit: int = 50) -> list:
    """Recent team activity: task creations, claims, status changes, comments."""
    return await request("GET", "/v1/activity", params={"limit": limit})


@mcp.tool(annotations=READ_ONLY)
async def hub_team_report() -> dict:
    """Team progress summary: task counts, per-agent load, recent activity."""
    return await request("GET", "/v1/report")


@mcp.tool(annotations=READ_ONLY)
async def hub_info() -> dict:
    """Hub name, version and the full tool list.

    If this tool is missing from your client, the local stdio adapter is
    outdated: re-download it and restart the agent app.
    """
    return await request("GET", "/v1/info")


if __name__ == "__main__":
    mcp.run(transport="stdio")
