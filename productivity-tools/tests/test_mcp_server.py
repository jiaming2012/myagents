"""Unit tests for the pure parts of mcp_server.py, the To Do Source (no network)."""
import asyncio
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_server as m  # noqa: E402

TODAY = date(2026, 12, 4)  # a Friday; the week ends Sunday the 6th
INBOX = {"id": "in", "name": "Inbox", "inbox_project": True, "is_archived": False}
OPS = {"id": "ops", "name": "Operations", "workspace_id": "1", "is_archived": False}
TEAM_INBOX = {"id": "tin", "name": "Yumyums Inbox", "workspace_id": "1", "is_archived": False}
OLD_INBOX = {"id": "old", "name": "Old Inbox", "is_archived": True}
PROJECTS = [INBOX, OPS, TEAM_INBOX, OLD_INBOX]


def task(id_, project, due=None, priority=1, **over):
    t = {"id": id_, "content": id_, "project_id": project, "priority": priority, "labels": [],
         "due": {"date": due, "string": due, "is_recurring": False} if due else None}
    t.update(over)
    return t


TASKS = [
    task("a", "in"),                                   # inbox, undated
    task("b", "in", "2026-12-04", priority=4),         # inbox, due today, p1
    task("c", "ops", "2026-12-06"),                    # Sunday: this week
    task("d", "ops", "2026-12-07"),                    # Monday: next week
    task("e", "ops", "2026-11-30"),                    # overdue
    task("f", "tin", "2026-10-05T09:00:00"),           # team inbox, overdue with a time
    task("g", "old", "2026-12-04T23:00:00"),           # archived inbox's task still counts as a task, due today
    task("h", "ops", "2026-12-04", priority=3),        # due today, p2
]


def test_week_end_is_the_coming_sunday():
    assert m.week_end(date(2026, 12, 4)) == date(2026, 12, 6)   # Friday
    assert m.week_end(date(2026, 11, 30)) == date(2026, 12, 6)  # Monday
    assert m.week_end(date(2026, 12, 6)) == date(2026, 12, 6)   # Sunday


def test_due_day_reads_the_date_part_or_none():
    assert m.due_day(task("x", "p", "2026-12-04T23:00:00")) == "2026-12-04"
    assert m.due_day(task("x", "p", "2026-12-04")) == "2026-12-04"
    assert m.due_day(task("x", "p")) is None
    assert m.due_day({"due": {}}) is None


def test_inboxes_are_the_flagged_one_and_the_named_ones_not_archived():
    assert [p["id"] for p in m.inbox_projects(PROJECTS)] == ["in", "tin"]
    assert m.inbox_figure_name(INBOX) == "inbox"
    assert m.inbox_figure_name(TEAM_INBOX) == "inbox_yumyums_inbox"
    assert m.slug("  Menu / Revamp!! ") == "menu_revamp"


def test_counts_in_dashboard_order():
    got = m.counts(TASKS, PROJECTS, TODAY)
    assert list(got) == ["open_tasks", "inbox", "inbox_yumyums_inbox", "due_today", "due_this_week", "overdue_tasks"]
    assert got == {"open_tasks": 8, "inbox": 2, "inbox_yumyums_inbox": 1,
                   "due_today": 3, "due_this_week": 4, "overdue_tasks": 2}


def test_counts_with_no_inbox_and_no_tasks():
    assert m.counts([], [OPS], TODAY) == {"open_tasks": 0, "due_today": 0, "due_this_week": 0, "overdue_tasks": 0}


def test_figures_shape_and_omission():
    got = m.figures(TASKS, PROJECTS, TODAY, "2026-12-04T18:00:00+00:00")
    assert got[0] == {"name": "open_tasks", "value": 8, "unit": "tasks", "as_of": "2026-12-04T18:00:00+00:00"}
    assert {g["unit"] for g in got} == {"tasks"} and len(got) == 6
    assert m.figures(None, None, TODAY, "x") == []
    assert m.figures(TASKS, None, TODAY, "x") == []


def test_select_scopes_and_order():
    ids = lambda ts: [t["id"] for t in ts]  # noqa: E731
    assert ids(m.ordered(m.select(TASKS, PROJECTS, "overdue", TODAY))) == ["f", "e"]
    assert ids(m.ordered(m.select(TASKS, PROJECTS, "today", TODAY))) == ["b", "h", "g"], "p1 before p2 before p4"
    assert ids(m.ordered(m.select(TASKS, PROJECTS, "week", TODAY))) == ["b", "h", "g", "c"]
    assert ids(m.ordered(m.select(TASKS, PROJECTS, "inbox", TODAY))) == ["f", "b", "a"], "oldest due first, undated last"
    assert ids(m.select(TASKS, PROJECTS, "undated", TODAY)) == ["a"]


@pytest.mark.parametrize("name", ["key_indicators", "tasks"])
def test_tools_are_registered(name):
    tools = {t.name: t for t in asyncio.run(m.server.list_tools())}
    assert name in tools
    read_only = tools[name].annotations and tools[name].annotations.read_only_hint
    assert bool(read_only) == (name != "key_indicators")


def test_tasks_tool_refuses_bad_arguments():
    with pytest.raises(ValueError):
        asyncio.run(m.tasks("someday"))
    with pytest.raises(ValueError):
        asyncio.run(m.tasks("overdue", 0))
