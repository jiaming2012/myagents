#!/usr/bin/env python3
"""productivity-tools as a Clearspan Source: the To Do agent's Dashboard, a Model
Context Protocol server over stdio that Clearspan starts as a child process
(clearspan ADR 0005). It reads Todoist through the same client cmd/todoist/main.py
uses and writes nothing.

Key Indicators (unit tasks; as_of = when Todoist was asked):
  open_tasks       every active task, in every project
  inbox            tasks in Todoist's Inbox project, the unsorted captures the
                   discuss/triage flows surface (USAGE.md, "Inbox project convention").
                   Every further inbox, a project Todoist flags as one or whose name
                   contains "inbox", reports as its own figure, inbox_<slug>
  due_today        tasks due today (by date; a time today still counts as today)
  due_this_week    tasks due from today through Sunday, the rest of the calendar week,
                   today included
  overdue_tasks    tasks whose due date is before today

"Today" is the machine's local date, as cmd_pull reads it. When Todoist cannot be read
the answer is empty: a figure is left out, never invented, so Clearspan's freshness rule
flags it.

Usage:
    .venv/bin/python mcp_server.py           # speaks MCP on stdin/stdout; logs to stderr

Register it in Clearspan with the venv's python written out in full as the command,
arguments `mcp_server.py`, and this directory. TODOIST_API_TOKEN comes from the
repo-root .env (or this directory's), as for every command here.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "cmd" / "todoist"))
from main import TodoistClient, _paginate, _serialize_task  # noqa: E402  (cmd/todoist/main.py)

load_dotenv(HERE.parent / ".env")  # the repo-root .env shared across tools (.env.example)
load_dotenv(HERE / ".env")
load_dotenv(find_dotenv(usecwd=True))  # as main() does: walks up from the cwd, so a worktree finds the main checkout's

# Todoist answers a page in well under a second; a call that hangs this long is an outage
# for this round, and the figures are left out rather than holding Clearspan's report.
SOURCE_TIMEOUT_SECONDS = 60
MAX_LIST = 200
SCOPES = ("overdue", "today", "week", "inbox", "undated")

READ_ONLY = ToolAnnotations(read_only_hint=True)  # readOnlyHint on the wire


# --- the figures (pure; tested) ------------------------------------------------------


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")


def is_inbox(project: dict) -> bool:
    """Todoist's own Inbox (inbox_project), or a project the Operator named as one."""
    return bool(project.get("inbox_project")) or "inbox" in (project.get("name") or "").lower()


def inbox_projects(projects: list[dict]) -> list[dict]:
    return [p for p in projects if is_inbox(p) and not p.get("is_archived")]


def inbox_figure_name(project: dict) -> str:
    """`inbox` for Todoist's own Inbox; `inbox_<slug>` for any other."""
    return "inbox" if project.get("inbox_project") else f"inbox_{slug(project.get('name'))}"


def due_day(task: dict) -> str | None:
    """The task's due date as YYYY-MM-DD (a datetime's day), or None when undated."""
    d = ((task.get("due") or {}).get("date") or "")[:10]
    return d or None


def week_end(today: date) -> date:
    """The Sunday that ends today's calendar week (today, on a Sunday)."""
    return today + timedelta(days=6 - today.weekday())


def counts(tasks: list[dict], projects: list[dict], today: date) -> dict[str, int]:
    """Every figure by name, in the order the Dashboard reads them."""
    today_s, sunday_s = today.isoformat(), week_end(today).isoformat()
    out: dict[str, int] = {"open_tasks": len(tasks)}
    for p in inbox_projects(projects):
        name = inbox_figure_name(p)
        out[name] = out.get(name, 0) + sum(1 for t in tasks if t.get("project_id") == p["id"])
    days = [d for d in (due_day(t) for t in tasks) if d]
    out["due_today"] = sum(1 for d in days if d == today_s)
    out["due_this_week"] = sum(1 for d in days if today_s <= d <= sunday_s)
    out["overdue_tasks"] = sum(1 for d in days if d < today_s)
    return out


def figures(tasks: list[dict] | None, projects: list[dict] | None, today: date, as_of: str) -> list[dict[str, Any]]:
    """The key_indicators answer, in the shape Clearspan reads; empty when Todoist could
    not be read."""
    if tasks is None or projects is None:
        return []
    return [{"name": k, "value": v, "unit": "tasks", "as_of": as_of} for k, v in counts(tasks, projects, today).items()]


def select(tasks: list[dict], projects: list[dict], scope: str, today: date) -> list[dict]:
    """The tasks behind one figure: overdue, today, week (today through Sunday), inbox
    (every inbox project) or undated."""
    today_s, sunday_s = today.isoformat(), week_end(today).isoformat()
    inbox_ids = {p["id"] for p in inbox_projects(projects)}
    keep = {
        "overdue": lambda t: (due_day(t) or "~") < today_s,
        "today": lambda t: due_day(t) == today_s,
        "week": lambda t: today_s <= (due_day(t) or "") <= sunday_s,
        "inbox": lambda t: t.get("project_id") in inbox_ids,
        "undated": lambda t: due_day(t) is None,
    }[scope]
    return [t for t in tasks if keep(t)]


def ordered(tasks: list[dict]) -> list[dict]:
    """Oldest due first, undated last, then the most urgent priority (Todoist's 4 = p1)."""
    return sorted(tasks, key=lambda t: (due_day(t) is None, due_day(t) or "", -(t.get("priority") or 0)))


# --- Todoist -------------------------------------------------------------------------


def _client() -> TodoistClient:
    token = os.environ.get("TODOIST_API_TOKEN")
    if not token:
        raise RuntimeError("TODOIST_API_TOKEN is not set (see .env.example)")
    return TodoistClient(token)


def _fetch() -> tuple[list[dict], list[dict]]:
    c = _client()
    return _paginate(c, "/tasks"), _paginate(c, "/projects")


async def _read() -> tuple[list[dict] | None, list[dict] | None, str | None]:
    """(tasks, projects, error): both lists, or neither and the reason."""
    try:
        tasks, projects = await asyncio.wait_for(asyncio.to_thread(_fetch), SOURCE_TIMEOUT_SECONDS)
        return tasks, projects, None
    except asyncio.TimeoutError:
        return None, None, f"no answer within {SOURCE_TIMEOUT_SECONDS}s"
    except Exception as e:  # noqa: BLE001 - an outage is a figure left out, never a crash
        logging.getLogger("todo-source").warning("todoist unavailable: %s: %s", type(e).__name__, str(e)[:200])
        return None, None, f"{type(e).__name__}: {str(e)[:200]}"


def _json(v: Any) -> str:
    return json.dumps(v, default=str)


# --- the server ----------------------------------------------------------------------

server = MCPServer("productivity-tools", version="0.1", log_level="WARNING")


@server.tool(description="The figures this Source reports, all in tasks: open_tasks (every active task); "
             "inbox (Todoist's Inbox project, the unsorted captures), plus inbox_<slug> for any other "
             "project Todoist flags as an inbox or whose name contains 'inbox'; due_today; due_this_week "
             "(today through Sunday); overdue_tasks (due before today). Empty when Todoist cannot be read.",
             structured_output=False)
async def key_indicators() -> str:
    with contextlib.redirect_stdout(sys.stderr):
        now = datetime.now(timezone.utc)
        tasks, projects, _err = await _read()
        return _json(figures(tasks, projects, date.today(), now.isoformat()))


@server.tool(description="The tasks behind one figure: scope is overdue, today, week (today through Sunday), "
             "inbox (every inbox project) or undated; up to `limit` (1-200, default 50) of them, oldest due "
             "first then most urgent priority (Todoist's 4 is p1), each with content, priority, due, labels "
             "and project. Reads Todoist each time; writes nothing.", annotations=READ_ONLY, structured_output=False)
async def tasks(scope: str = "overdue", limit: int = 50) -> str:
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    if not 1 <= limit <= MAX_LIST:
        raise ValueError(f"limit must be between 1 and {MAX_LIST}")
    with contextlib.redirect_stdout(sys.stderr):
        all_tasks, projects, err = await _read()
        if err:
            raise RuntimeError(f"Todoist unavailable: {err}")
        names = {p["id"]: p["name"] for p in projects}
        chosen = ordered(select(all_tasks, projects, scope, date.today()))
        return _json({"scope": scope, "total": len(chosen), "as_of": datetime.now(timezone.utc).isoformat(),
                      "tasks": [_serialize_task(t, names) for t in chosen[:limit]]})


if __name__ == "__main__":
    server.run("stdio")
