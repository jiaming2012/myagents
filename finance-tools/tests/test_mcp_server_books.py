"""mcp_server.py with the books figures: figures() appends them from a snapshot, and the
cache can be forced past a fresh entry (no network)."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_server as m  # noqa: E402

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def test_figures_append_the_books_figures_with_the_cycle_stamp():
    sync = {"checked_at": "2026-11-26T11:00:00+00:00", "findings": []}
    books = {"accounts": [{"zoho_id": "z1", "kind": "mercury", "uncategorized": 1, "oldest_unbooked": "2026-11-20",
                           "lines": {"toast": [], "unmatched": [{"id": "x"}], "agent": []}, "unreconciled_months": 2}],
             "toast": {"newest_payout_end": "2026-11-25", "export_age_days": 1}}
    got = m.figures(sync, None, NOW, books=books, books_stamp="2026-11-26T07:45:00+00:00")
    assert [g["name"] for g in got] == ["sync_errors", "oldest_unbooked_days", "unmatched_merchants",
                                        "unreconciled_months", "toast_export_age_days"]
    assert [g["value"] for g in got[1:]] == [6, 1, 2, 1]
    assert all(g["as_of"] == "2026-11-26T07:45:00+00:00" for g in got[1:])
    assert [g["name"] for g in m.figures(sync, None, NOW, books=None)] == ["sync_errors"], "no snapshot: no books figures"


def test_cached_force_recomputes_a_fresh_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "CACHE_FILE", tmp_path / "cache.json")
    calls = []

    async def compute():
        calls.append(1)
        return {"n": len(calls)}

    first = asyncio.run(m.cached("k", compute, NOW))
    again = asyncio.run(m.cached("k", compute, NOW + timedelta(minutes=1)))
    assert first["value"] == {"n": 1} and again["value"] == {"n": 1}, "a fresh entry is reused"
    forced = asyncio.run(m.cached("k", compute, NOW + timedelta(minutes=2), force=True))
    assert forced["value"] == {"n": 2} and m._load_cache()["k"]["value"] == {"n": 2}


def test_books_without_a_snapshot_reports_none(tmp_path, monkeypatch):
    import books_status as bs
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "none.json")
    books, meta = asyncio.run(m._books({"zoho": {"error": None, "accounts": []}}, NOW))
    assert books is None and "no snapshot" in meta["note"]


def test_books_serves_the_snapshot_and_clears_zero_accounts_without_zoho(tmp_path, monkeypatch):
    import books_status as bs
    snap = {"computed_at": "2026-11-26T07:40:00+00:00", "accounts": [
        {"zoho_id": "z1", "kind": "mercury", "uncategorized": 2, "oldest_unbooked": "2026-11-20",
         "lines": {"toast": [], "unmatched": [{"id": "x"}], "agent": []}, "unreconciled_months": 0},
        {"zoho_id": "z2", "kind": "mercury", "uncategorized": 1, "oldest_unbooked": "2026-11-22",
         "lines": {"toast": [], "unmatched": [{"id": "y"}], "agent": []}, "unreconciled_months": 1}]}
    bs.save_snapshot(snap, tmp_path / "snap.json")
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "snap.json")
    monkeypatch.setattr(m, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(m, "_toast_inputs", lambda: tmp_path / "no-toast")

    def no_zoho(*_a, **_k):
        raise AssertionError("Zoho must not be asked when no account diverged")
    monkeypatch.setattr(bs, "refresh_accounts", no_zoho)

    live = {"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 0}, {"id": "z2", "uncategorized": 1}]}}
    books, meta = asyncio.run(m._books(live, NOW))
    assert meta["stale_accounts"] == [] and meta["refreshed_accounts"] == []
    figs = {f["name"]: f["value"] for f in bs.figures(books, NOW.date())}
    assert figs == {"oldest_unbooked_days": 4, "unmatched_merchants": 1, "unreconciled_months": 1}


def test_books_refreshes_a_diverged_account_once_per_signature(tmp_path, monkeypatch):
    import books_status as bs
    snap = {"computed_at": "2026-11-26T07:40:00+00:00", "accounts": [
        {"zoho_id": "z1", "kind": "mercury", "uncategorized": 0, "oldest_unbooked": None,
         "lines": {"toast": [], "unmatched": [], "agent": []}, "unreconciled_months": 0}]}
    bs.save_snapshot(snap, tmp_path / "snap.json")
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "snap.json")
    monkeypatch.setattr(m, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(m, "_toast_inputs", lambda: tmp_path / "no-toast")
    calls = []

    def fake_refresh(snap_, stale, sig, **_k):
        calls.append(stale)
        return {"signature": sig, "accounts": {"z1": {"zoho_id": "z1", "kind": "mercury", "uncategorized": 3,
                                                      "oldest_unbooked": "2026-11-24",
                                                      "lines": {"toast": [], "unmatched": [{"id": "n"}], "agent": []},
                                                      "unreconciled_months": 0}}, "zoho_calls": 1}
    monkeypatch.setattr(bs, "refresh_accounts", fake_refresh)

    live = {"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 3}]}}
    books, meta = asyncio.run(m._books(live, NOW))
    assert meta["stale_accounts"] == ["z1"] and meta["refreshed_accounts"] == ["z1"] and meta["refresh_error"] is None
    assert {f["name"]: f["value"] for f in bs.figures(books, NOW.date())}["unmatched_merchants"] == 1
    asyncio.run(m._books(live, NOW + timedelta(minutes=5)))
    assert calls == [["z1"]], "same snapshot, same count: the cached refresh is reused"
    live2 = {"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 4}]}}
    asyncio.run(m._books(live2, NOW + timedelta(minutes=6)))
    assert len(calls) == 2, "a new count is a new signature: refreshed again"


def test_books_refresh_failure_serves_the_snapshot_and_says_so(tmp_path, monkeypatch):
    import books_status as bs
    snap = {"computed_at": "2026-11-26T07:40:00+00:00", "accounts": [
        {"zoho_id": "z1", "kind": "mercury", "uncategorized": 1, "oldest_unbooked": "2026-11-20",
         "lines": {"toast": [], "unmatched": [{"id": "x"}], "agent": []}, "unreconciled_months": 0}]}
    bs.save_snapshot(snap, tmp_path / "snap.json")
    monkeypatch.setattr(bs, "SNAPSHOT_FILE", tmp_path / "snap.json")
    monkeypatch.setattr(m, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(m, "_toast_inputs", lambda: tmp_path / "no-toast")

    def boom(*_a, **_k):
        raise RuntimeError("Zoho daily API cap reached")
    monkeypatch.setattr(bs, "refresh_accounts", boom)

    live = {"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 2}]}}
    books, meta = asyncio.run(m._books(live, NOW))
    assert "API cap" in meta["refresh_error"] and meta["refreshed_accounts"] == []
    a = books["accounts"][0]
    assert a["stale"] is True and a["uncategorized"] == 1, "the snapshot's reading, flagged, not invented"
