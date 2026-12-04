"""Unit tests for the pure parts of books_status.py: bucketing, reconciliation state,
Toast coverage, the live-count read of a snapshot, the figures (no network)."""
import csv
import io
import sys
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import books_status as bs  # noqa: E402

TODAY = date(2026, 12, 4)

CFG = {
    "accounts": [{"mercury_account_id": "m1", "bank_account": "Mercury: Operations (4613)"},
                 {"mercury_account_id": "m2", "bank_account": "Mercury: Profit (7818)"}],
    "skip": [{"pattern": "TOAST", "direction": "credit", "reason": "handled by the Toast journal step"}],
    "transfers": {"••7818": "Mercury: Profit (7818)", "••4613": "Mercury: Operations (4613)"},
    "merchants": [{"pattern": "Restaurant Depot", "account": "5000"}],
    "zoho_only_accounts": [{"bank_account": "Mercury: Operations (0551) * Closed", "closed": "2026-06-02"}],
    "zoho_feed_only_accounts": [
        {"bank_account": "BoA: Business Checking (1778)", "kind": "bank"},
        {"bank_account": "Bluevine: Checking * Closed", "kind": "bank", "closed": "2026-06-02"},
        {"bank_account": "LFCU: Checking", "kind": "bank", "opened": "2026-03-04"},
    ],
    "boa_transfers": {"payment to CRD 2119": "BoA: CORP Account (2119)"},
    "boa_merchants": [{"pattern": "transfer from CHK 2803", "account": "3100"}],
}


def line(id_, day, amount, dc="debit", payee="", description=""):
    return {"transaction_id": id_, "date": day, "amount": amount, "debit_or_credit": dc,
            "payee": payee, "description": description}


def test_live_accounts_skip_closed_and_statement_imports():
    got = bs.live_accounts(CFG)
    assert [a["short"] for a in got] == ["Mercury: Operations (4613)", "Mercury: Profit (7818)",
                                         "BoA: Business Checking (1778)", "LFCU: Checking"]
    assert got[0]["kind"] == "mercury" and got[2]["kind"] == "feed_only"


def test_bucket_lines_mercury_routes_each_remedy():
    acct = {"short": "Mercury: Operations (4613)", "kind": "mercury"}
    lines = [
        line("t1", "2026-12-01", 345.04, "debit", payee="TOAST", description="TOAST INC payout"),
        line("t2", "2026-12-02", 100.00, "credit", payee="Taxes ••7818"),
        line("t3", "2026-12-02", 80.00, "credit", payee="Restaurant Depot"),
        line("t4", "2026-11-30", 55.00, "credit", payee="Some New Vendor"),
    ]
    b = bs.bucket_lines(lines, CFG, acct)
    assert [s["id"] for s in b["toast"]] == ["t1"]
    assert sorted(s["id"] for s in b["agent"]) == ["t2", "t3"]
    kinds = {s["id"]: s.get("kind") for s in b["agent"]}
    assert kinds == {"t2": "transfer", "t3": "coded"}
    assert [s["id"] for s in b["unmatched"]] == ["t4"]
    assert b["unmatched"][0]["suggestion"] == 'merchants: - {pattern: "Some New Vendor", account: "6xxx"}'
    assert b["unmatched"][0]["amount"] == -55.0, "card/bank sign: credit = money out"


def test_bucket_lines_feed_only_uses_classify_feed():
    acct = {"short": "BoA: Business Checking (1778)", "kind": "feed_only"}
    lines = [
        line("f1", "2026-12-01", 500.00, "credit", description="Online Banking payment to CRD 2119"),
        line("f2", "2026-12-02", 200.00, "debit", description="Online Banking transfer from CHK 2803"),
        line("f3", "2026-12-03", 12.34, "credit", description="SOME SHOP 1234"),
    ]
    b = bs.bucket_lines(lines, CFG, acct)
    assert b["toast"] == []
    assert {s["id"]: s["kind"] for s in b["agent"]} == {"f1": "transfer", "f2": "coded"}
    assert b["agent"][0]["to"] == "BoA: CORP Account (2119)"
    assert [s["id"] for s in b["unmatched"]] == ["f3"]
    assert b["unmatched"][0]["suggestion"].startswith("boa_merchants:")


def test_bucket_lines_empty():
    assert bs.bucket_lines([], CFG, {"short": "x", "kind": "mercury"}) == {"toast": [], "unmatched": [], "agent": []}


def test_month_firsts_complete_months_only():
    got = bs.month_firsts("2026-01-01", date(2026, 12, 4))
    assert got[0] == date(2026, 1, 1) and got[-1] == date(2026, 11, 1) and len(got) == 11
    assert bs.month_firsts("2026-01-01", date(2026, 12, 4), opened="2026-03-04")[0] == date(2026, 3, 1)
    assert bs.month_firsts("2026-01-01", date(2026, 1, 15)) == []


def test_reconciliation_state_counts_missing_and_blocking():
    recs = [{"start_date": f"2026-{m:02d}-01", "status": "reconciled"} for m in range(1, 10)]
    st = bs.reconciliation_state(recs, "2026-01-01", TODAY, pending_dates=["2026-10-14"])
    assert st["unreconciled_months"] == 2
    assert st["missing_months"] == ["2026-10", "2026-11"]
    assert st["last_reconciled_month"] == "2026-09"
    assert st["blocked_by_uncategorized"] is True
    st = bs.reconciliation_state(recs, "2026-01-01", TODAY, pending_dates=["2026-12-01"])
    assert st["blocked_by_uncategorized"] is False, "a December line does not block October"
    full = recs + [{"start_date": "2026-10-01", "status": "reconciled"}, {"start_date": "2026-11-01", "status": "draft"}]
    st = bs.reconciliation_state(full, "2026-01-01", TODAY, [])
    assert st["unreconciled_months"] == 0 and st["record_statuses"]["2026-11"] == "draft"
    assert bs.reconciliation_state([], "2026-01-01", TODAY, [], opened="2026-03-04")["unreconciled_months"] == 9


def _payout_zip(dir_: Path, frm: str, to: str, statuses):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["Settled date", "Payout", "Status"])
    w.writeheader()
    for i, s in enumerate(statuses):
        w.writerow({"Settled date": f"12/0{i + 1}/2026", "Payout": f"{100 + i}.00", "Status": s})
    with zipfile.ZipFile(dir_ / f"PayoutOverviewByPayout_{frm}_{to}.zip", "w") as zf:
        zf.writestr("Payout overview.csv", buf.getvalue())


def test_toast_coverage_reads_the_inputs_dir(tmp_path):
    _payout_zip(tmp_path, "2026-11-18", "2026-11-26", ["SENT", "SENT"])
    _payout_zip(tmp_path, "2026-11-27", "2026-12-03", ["SENT", "CAPTURED"])
    for d in ("2026-11-28", "2026-11-29"):
        (tmp_path / f"SalesSummary_{d}_{d}.zip").write_bytes(b"")
    t = bs.toast_coverage(tmp_path, TODAY)
    assert t["newest_payout_end"] == "2026-12-03" and t["export_age_days"] == 1
    assert t["payout_files"] == 2 and t["sales_days"] == 2 and t["newest_sales_day"] == "2026-11-29"
    assert t["provisional_payouts"] == [{"file": "PayoutOverviewByPayout_2026-11-27_2026-12-03.zip", "rows_not_sent": 1}]


def test_toast_coverage_without_files(tmp_path):
    t = bs.toast_coverage(tmp_path / "missing", TODAY)
    assert t["newest_payout_end"] is None and t["export_age_days"] is None and t["sales_days"] == 0


def snap(**over):
    s = {"computed_at": "2026-12-04T07:40:00+00:00", "today": "2026-12-04", "start": "2026-01-01",
         "accounts": [
             {"zoho_id": "z1", "name": "Operations ••4613", "short": "Mercury: Operations (4613)", "kind": "mercury",
              "uncategorized": 2, "oldest_unbooked": "2026-11-27",
              "lines": {"toast": [{"id": "a"}],
                        "unmatched": [{"id": "b", "date": "2026-11-27", "amount": -55.0, "name": "Some New Vendor",
                                       "suggestion": 'merchants: - {pattern: "Some New Vendor", account: "6xxx"}'}],
                        "agent": []},
              "unreconciled_months": 1, "missing_months": ["2026-11"], "last_reconciled_month": "2026-10"},
             {"zoho_id": "z2", "name": "Taxes ••7818", "short": "Mercury: Profit (7818)", "kind": "mercury",
              "uncategorized": 0, "oldest_unbooked": None, "lines": {"toast": [], "unmatched": [], "agent": []},
              "unreconciled_months": 0, "missing_months": [], "last_reconciled_month": "2026-11"},
             {"zoho_id": "z3", "name": "Business Adv Fundamentals", "short": "BoA: Business Checking (1778)",
              "kind": "feed_only", "uncategorized": 1, "oldest_unbooked": "2026-12-02",
              "lines": {"toast": [], "agent": [],
                        "unmatched": [{"id": "c", "date": "2026-12-02", "amount": -12.34, "name": "SOME SHOP",
                                       "suggestion": 'boa_merchants: - {pattern: "SOME SHOP", account: "6xxx"}'}]},
              "unreconciled_months": 3, "missing_months": ["2026-09", "2026-10", "2026-11"]},
         ],
         "toast": {"newest_payout_end": "2026-12-03", "export_age_days": 1}}
    s.update(over)
    return s


def test_figures_from_snapshot():
    got = {f["name"]: f for f in bs.figures(snap(), TODAY, stamp="2026-12-04T07:45:00+00:00")}
    assert got["oldest_unbooked_days"]["value"] == 7
    assert got["unmatched_merchants"]["value"] == 2
    assert got["unreconciled_months"]["value"] == 1, "Mercury accounts only"
    assert got["toast_export_age_days"]["value"] == 1
    assert {f["unit"] for f in got.values()} == {"days", "lines", "months"}
    assert all(f["as_of"] == "2026-12-04T07:45:00+00:00" for f in got.values())


def test_figures_without_stamp_carry_no_as_of_and_without_snapshot_are_absent():
    got = bs.figures(snap(), TODAY, stamp=None)
    assert got and all("as_of" not in f for f in got)
    assert bs.figures(None, TODAY, "2026-12-04T07:45:00+00:00") == []


def test_figures_leave_out_toast_without_a_payout_zip():
    names = [f["name"] for f in bs.figures(snap(toast={"newest_payout_end": None, "export_age_days": None}), TODAY)]
    assert names == ["oldest_unbooked_days", "unmatched_merchants", "unreconciled_months"]


def test_live_counts_from_sync_result():
    assert bs.live_counts(None) is None
    assert bs.live_counts({"zoho": {"error": "boom", "accounts": []}}) is None
    r = {"zoho": {"error": None, "accounts": [{"id": "z1", "uncategorized": 3, "book_balance": 1.0, "bank_balance": 2.0},
                                                {"id": None, "uncategorized": 9}]}}
    assert bs.live_counts(r) == {"z1": {"uncategorized": 3, "book_balance": 1.0, "bank_balance": 2.0}}


def test_apply_live_counts_clears_zero_marks_changed_keeps_equal():
    live = {"z1": {"uncategorized": 0, "book_balance": 10.0, "bank_balance": 10.0},
            "z2": {"uncategorized": 2, "book_balance": 5.0, "bank_balance": 5.0},
            "z3": {"uncategorized": 1, "book_balance": 7.0, "bank_balance": 8.0}}
    got, stale = bs.apply_live_counts(snap(), live)
    a = {x["zoho_id"]: x for x in got["accounts"]}
    assert a["z1"]["uncategorized"] == 0 and a["z1"]["oldest_unbooked"] is None and a["z1"]["cleared_live"]
    assert a["z1"]["lines"]["unmatched"] == [] and a["z1"]["unreconciled_months"] == 1, "reconciliation state kept"
    assert a["z2"]["stale"] is True and a["z2"]["live_uncategorized"] == 2
    assert "stale" not in a["z3"] and a["z3"]["book_balance"] == 7.0
    assert stale == ["z2"]
    figs = {f["name"]: f["value"] for f in bs.figures(got, TODAY)}
    assert figs["oldest_unbooked_days"] == 2 and figs["unmatched_merchants"] == 1, "cleared account counts nothing"


def test_apply_live_counts_without_live_is_identity():
    s = snap()
    got, stale = bs.apply_live_counts(s, None)
    assert got is s and stale == []


def test_signature_and_merge():
    got, stale = bs.apply_live_counts(snap(), {"z2": {"uncategorized": 2, "book_balance": 0, "bank_balance": 0}})
    sig = bs.signature(got, stale)
    assert sig == "2026-12-04T07:40:00+00:00|z2=2"
    merged = bs.merge_refreshed(got, {"z2": {"zoho_id": "z2", "kind": "mercury", "uncategorized": 2,
                                             "oldest_unbooked": "2026-12-03", "lines": {"toast": [], "unmatched": [{"id": "n"}], "agent": []},
                                             "unreconciled_months": 0}})
    a = {x["zoho_id"]: x for x in merged["accounts"]}
    assert a["z2"]["oldest_unbooked"] == "2026-12-03" and a["z1"]["uncategorized"] == 2
    assert {f["name"]: f["value"] for f in bs.figures(merged, TODAY)}["unmatched_merchants"] == 3


def test_stamp_round_trip_and_garbage(tmp_path):
    p = tmp_path / "stamp"
    assert bs.read_stamp(p) is None
    text = bs.stamp_cycle_run(datetime(2026, 12, 4, 7, 45, tzinfo=timezone.utc), p)
    assert text == "2026-12-04T07:45:00+00:00" and bs.read_stamp(p) == text
    p.write_text("yesterday-ish\n")
    assert bs.read_stamp(p) is None


def test_snapshot_file_round_trip(tmp_path):
    p = tmp_path / "snap.json"
    assert bs.load_snapshot(p) is None
    bs.save_snapshot(snap(), p)
    assert bs.load_snapshot(p)["accounts"][0]["zoho_id"] == "z1"
    p.write_text("{not json")
    assert bs.load_snapshot(p) is None


def test_zoho_client_raises_not_exits(monkeypatch):
    monkeypatch.delenv("ZOHO_BOOKS_ORG_ID", raising=False)
    with pytest.raises(RuntimeError):
        bs.zoho_client()


def test_summary_renders(tmp_path):
    s = snap()
    text = bs.summary(s, bs.figures(s, TODAY), None)
    assert "Operations ••4613 | 2 | 2026-11-27 | 1 | 1 | 0 | 2026-10 | 2026-11 |" in text
    assert "none yet" in text and "oldest_unbooked_days=7 days" in text
    assert "unmatched Operations ••4613: 2026-11-27     -55.00 Some New Vendor  ->  merchants:" in text
