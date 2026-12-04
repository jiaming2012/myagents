"""books_cycle.py (the agent) and the health email's books section — no network, no
subprocesses: the cycle takes a fake runner."""
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import books_cycle as bc  # noqa: E402
import books_status as bs  # noqa: E402

TODAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 7, 45, tzinfo=timezone.utc)


def test_plan_derives_year_yesterday_and_report_paths(tmp_path):
    steps = dict(bc.plan(TODAY, reports_dir=tmp_path, python="py"))
    assert list(bc.plan(TODAY, tmp_path, "py")[i][0] for i in range(8)) == \
        ["gate", "export", "dump", "recon", "reconcile", "feed", "feed-recon", "check"]
    assert steps["gate"] == ["py", "sync_status.py", "--fail-on", "error", "--source", "zoho"]
    assert steps["export"] == ["py", "-m", "toast", "export", "--to", "2026-12-03", "--no-window"]
    assert steps["dump"] == ["py", "toast_preview_dump.py", "2026-01-01", "2026-12-31", ".toast_preview_2026.json"]
    assert "--toast" in steps["recon"] and ".toast_preview_2026.json" in steps["recon"]
    assert steps["recon"][-2:] == ["--report", str(tmp_path / "zoho-books-recon-report.md")]
    assert steps["feed-recon"][:5] == ["py", "zoho_books_recon.py", "--feed-only", "--reconcile", "--apply"]
    assert steps["check"] == ["py", "books_status.py"]
    jan = dict(bc.plan(date(2027, 1, 1), tmp_path, "py"))
    assert jan["dump"][2:] == ["2027-01-01", "2027-12-31", ".toast_preview_2027.json"]
    assert jan["export"][5] == "2026-12-31"


def test_guard_skip():
    assert bc.guard_skip(None, NOW) is False
    assert bc.guard_skip("garbage", NOW) is False
    assert bc.guard_skip((NOW - timedelta(hours=3)).isoformat(), NOW) is True
    assert bc.guard_skip((NOW - timedelta(hours=21)).isoformat(), NOW) is False
    assert bc.guard_skip("2026-12-04T05:00:00", NOW) is True, "a naive stamp is read as UTC"


class Runner:
    def __init__(self, outcomes):
        self.outcomes = outcomes      # step name -> (code, output)
        self.ran = []

    def __call__(self, argv, env):
        name = self._name(argv)
        self.ran.append(name)
        assert env["TOAST_EXPORT_NO_WINDOW"] == "1", "the dump's re-exports must inherit --no-window"
        return self.outcomes.get(name, (0, f"{name} ok"))

    @staticmethod
    def _name(argv):
        joined = " ".join(argv)
        if "sync_status.py" in joined:
            return "gate"
        if "-m toast export" in joined:
            return "export"
        if "toast_preview_dump" in joined:
            return "dump"
        if "books_status.py" in joined:
            return "check"
        if "--feed-only" in argv:
            return "feed-recon" if "--reconcile" in argv else "feed"
        return "reconcile" if "--reconcile" in argv else "recon"


@pytest.fixture
def stamp_file(tmp_path, monkeypatch):
    p = tmp_path / "stamp"
    monkeypatch.setattr(bs, "STAMP_FILE", p)
    return p


def test_cycle_runs_every_step_and_stamps(tmp_path, stamp_file):
    r = Runner({})
    log = []
    code = bc.cycle(TODAY, runner=r, log=log.append, reports_dir=tmp_path / "reports", now=NOW)
    assert code == 0
    assert r.ran == ["gate", "export", "dump", "recon", "reconcile", "feed", "feed-recon", "check"]
    assert bs.read_stamp(stamp_file) == NOW.isoformat()
    assert (tmp_path / "reports").is_dir()
    assert any("all clean" in line for line in log)


def test_gate_stop_runs_nothing_else_but_still_stamps(tmp_path, stamp_file):
    r = Runner({"gate": (1, "zoho error: feed broken")})
    log = []
    code = bc.cycle(TODAY, runner=r, log=log.append, reports_dir=tmp_path, now=NOW)
    assert code == 1 and r.ran == ["gate"]
    assert bs.read_stamp(stamp_file) == NOW.isoformat(), "a gate stop is still a run of the agent"
    assert any("gate stopped the cycle" in line for line in log)


def test_api_cap_ends_the_zoho_steps_for_today(tmp_path, stamp_file):
    r = Runner({"recon": (0, "... Zoho daily API cap reached — resume tomorrow")})
    log = []
    code = bc.cycle(TODAY, runner=r, log=log.append, reports_dir=tmp_path, now=NOW)
    assert code == 0, "a cap stop is the normal outcome of a long day, not a failure"
    assert r.ran == ["gate", "export", "dump", "recon"]
    assert sum("skipped — Zoho's daily API cap" in line for line in log) == 4
    assert bs.read_stamp(stamp_file) == NOW.isoformat()


def test_export_soft_exits_do_not_fail_the_cycle(tmp_path, stamp_file):
    for soft in (1, 2, 3):
        r = Runner({"export": (soft, "AUTH: window needed" if soft == 3 else "export said something")})
        assert bc.cycle(TODAY, runner=r, log=lambda s: None, reports_dir=tmp_path, now=NOW) == 0
        assert r.ran[-1] == "check"


def test_a_failed_zoho_step_fails_the_cycle_but_the_rest_still_runs(tmp_path, stamp_file):
    r = Runner({"feed": (1, "Traceback ... ZohoError")})
    log = []
    code = bc.cycle(TODAY, runner=r, log=log.append, reports_dir=tmp_path, now=NOW)
    assert code == 1 and r.ran[-1] == "check"
    assert any("failed: feed (exit 1)" in line for line in log)


def test_skip_and_no_stamp(tmp_path, stamp_file):
    r = Runner({})
    code = bc.cycle(TODAY, runner=r, log=lambda s: None, skip={"export", "dump"}, stamp=False,
                    reports_dir=tmp_path, now=NOW)
    assert code == 0 and "export" not in r.ran and "dump" not in r.ran
    assert not stamp_file.exists()


def test_stamp_is_written_even_when_a_runner_raises(tmp_path, stamp_file):
    def boom(argv, env):
        raise OSError("python vanished")
    with pytest.raises(OSError):
        bc.cycle(TODAY, runner=boom, log=lambda s: None, reports_dir=tmp_path, now=NOW)
    assert bs.read_stamp(stamp_file) == NOW.isoformat()


# --- the health email's books section ---------------------------------------------------


def _books(figs, stamp="2026-12-04T07:45:00+00:00", stale=(), accounts=None):
    units = {"oldest_unbooked_days": "days", "unmatched_merchants": "lines", "unreconciled_months": "months",
             "toast_export_age_days": "days"}
    snapshot = {"computed_at": "2026-12-04T07:40:00+00:00", "accounts": accounts or []}
    return {"snapshot": snapshot, "as_of": stamp, "stale": list(stale),
            "figures": [{"name": k, "value": v, "unit": units[k]} for k, v in figs.items()]}


def test_health_books_action_items_quiet_when_all_is_well():
    import weekly_health as wh
    books = _books({"oldest_unbooked_days": 0, "unmatched_merchants": 0, "unreconciled_months": 0,
                    "toast_export_age_days": 1})
    assert wh.books_action_items(books, now=NOW) == []


def test_health_books_action_items_name_each_remedy():
    import weekly_health as wh
    books = _books({"oldest_unbooked_days": 9, "unmatched_merchants": 2, "unreconciled_months": 1,
                    "toast_export_age_days": 8}, stamp=(NOW - timedelta(days=3)).isoformat(), stale=["z1"])
    items = wh.books_action_items(books, now=NOW)
    assert [i.split("→")[0].strip() for i in items] == [
        "BOOKS: 2 unmatched merchant line(s)", "BOOKS: oldest unbooked feed line is 9 days old",
        "BOOKS: 1 Mercury month(s) without a reconciliation record", "BOOKS: Toast export is 8 days old",
        "BOOKS: the books cycle last ran 3 days ago", "books: 1 account(s) changed since the snapshot"]
    assert wh.books_action_items(None) == ["BOOKS: no snapshot yet → task zoho:books-check (the cycle writes it daily)"]
    never = _books({"oldest_unbooked_days": 0, "unmatched_merchants": 0, "unreconciled_months": 0}, stamp=None)
    got = wh.books_action_items(never, now=NOW)
    assert any("never run" in i for i in got) and any("no Toast payout export" in i for i in got)


def test_health_books_view_reads_the_files_without_zoho(tmp_path, monkeypatch):
    import weekly_health as wh
    snap = {"computed_at": "2026-12-04T07:40:00+00:00", "accounts": [
        {"zoho_id": "z1", "name": "Operations ••4613", "kind": "mercury", "uncategorized": 2, "oldest_unbooked": "2026-11-30",
         "lines": {"toast": [], "unmatched": [{"id": "b", "date": "2026-11-30", "amount": -55.0, "name": "Vendor",
                                                "suggestion": 'merchants: - {pattern: "Vendor", account: "6xxx"}'}], "agent": []},
         "unreconciled_months": 1, "missing_months": ["2026-11"], "blocked_by_uncategorized": True}],
        "toast": {"newest_payout_end": "2026-12-03", "export_age_days": 1}}
    bs.save_snapshot(snap, tmp_path / "snap.json")
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "snap.json")
    monkeypatch.setattr(bs, "STAMP_FILE", tmp_path / "stamp")
    bs.stamp_cycle_run(NOW, tmp_path / "stamp")
    monkeypatch.setattr(bs, "toast_coverage", lambda d, t: snap["toast"])
    books = wh.books_view(sync={"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 2}]}}, today=TODAY)
    figs = {f["name"]: f["value"] for f in books["figures"]}
    assert figs == {"oldest_unbooked_days": 4, "unmatched_merchants": 1, "unreconciled_months": 1, "toast_export_age_days": 1}
    assert books["as_of"] == NOW.isoformat() and books["stale"] == []
    assert wh.books_rows(books) == [("Operations ••4613", 2, "2026-11-30", 1, "2026-11 (blocked by an unbooked line)")]
    assert wh.books_unmatched_lines(books) == ["Operations ••4613: 2026-11-30 -55.00 Vendor → merchants: - {pattern: \"Vendor\", account: \"6xxx\"}"]
    html = wh.books_section_html(books)
    assert "unmatched_merchants" in html and "#fee2e2" in html and "Vendor" in html and "above 7" in html
    assert "No books snapshot yet" in wh.books_section_html(None)
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "missing.json")
    assert wh.books_view(sync=None, today=TODAY)["snapshot"] is None
