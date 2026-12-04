"""Unit tests for the pure parts of monarch_server.py: the figures and their rules (no network)."""
import asyncio
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import monarch_server as m  # noqa: E402

NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)


def acct(name, updated, **over):
    """A slimmed Monarch account as sync_status.slim_monarch_account shapes it."""
    base = {
        "name": name, "type": "credit", "institution": "Bank", "balance": 0.0, "updated": updated,
        "is_manual": False, "hidden": False, "deactivated": None, "sync_disabled": False,
        "credential_id": "c1", "update_required": False, "disconnected_at": None,
        "provider": "PLAID", "institution_status": None,
    }
    base.update(over)
    return base


def ago(**kw):
    return (NOW - timedelta(**kw)).isoformat()


# --- parsing -------------------------------------------------------------------------


def test_parse_moment_reads_zulu_offset_and_naive_as_utc():
    assert m.parse_moment("2026-12-04T09:20:03Z") == datetime(2026, 12, 4, 9, 20, 3, tzinfo=timezone.utc)
    assert m.parse_moment("2026-12-04T09:20:03.301989+00:00") == datetime(2026, 12, 4, 9, 20, 3, 301989, tzinfo=timezone.utc)
    assert m.parse_moment("2026-12-04T09:20:03") == datetime(2026, 12, 4, 9, 20, 3, tzinfo=timezone.utc)
    assert m.parse_moment(None) is None and m.parse_moment("") is None and m.parse_moment("soon") is None


# --- the sync figures ----------------------------------------------------------------


def test_live_accounts_leaves_out_parked_ones():
    live = acct("Live", ago(hours=1))
    parked = [acct("Manual", ago(hours=1), is_manual=True), acct("Hidden", ago(hours=1), hidden=True),
              acct("Gone", ago(hours=1), deactivated="2026-10-17"), acct("Off", ago(hours=1), sync_disabled=True)]
    assert m.live_accounts([live, *parked]) == [live]


def test_last_sync_is_the_newest_live_moment():
    accts = [acct("Old", ago(days=300)), acct("New", ago(hours=2)),
             acct("Newer but parked", ago(minutes=5), hidden=True), acct("Never", None)]
    assert m.last_sync(accts) == NOW - timedelta(hours=2)
    assert m.last_sync([acct("Never", None)]) is None
    assert m.last_sync([]) is None


def test_hours_between_is_one_decimal_and_never_negative():
    assert m.hours_between(NOW - timedelta(hours=8, minutes=45), NOW) == 8.8
    assert m.hours_between(NOW - timedelta(days=314), NOW) == 7536.0
    assert m.hours_between(NOW + timedelta(minutes=10), NOW) == 0.0


def test_unsynced_counts_disconnected_reauth_never_and_stale_live_accounts_oldest_first():
    accts = [
        acct("Fresh", ago(hours=3)),                                              # fine
        acct("Day old", ago(hours=24)),                                           # exactly the limit: fine
        acct("Stale", ago(hours=25)),                                             # over the limit
        acct("Apple Cash", ago(days=314)),                                        # long stale
        acct("Broken", ago(hours=1), update_required=True),                       # synced recently, still needs re-auth
        acct("Cut", ago(days=2), disconnected_at="2026-12-01T00:00:00+00:00", provider="FINICITY"),
        acct("Never", None),
        acct("Parked stale", ago(days=400), is_manual=True),                      # left out
    ]
    out = m.unsynced(accts, NOW)
    assert [r["name"] for r in out] == ["Never", "Apple Cash", "Cut", "Stale", "Broken"]
    by = {r["name"]: r for r in out}
    assert by["Never"]["reason"] == "never synced" and by["Never"]["last_sync"] is None
    assert by["Stale"]["reason"] == "not synced in 24h" and by["Stale"]["hours_since_sync"] == 25.0
    assert by["Broken"]["reason"] == "needs re-authentication in Monarch"
    assert by["Cut"]["reason"] == "disconnected from FINICITY on 2026-12-01"
    assert by["Apple Cash"]["last_sync"] == ago(days=314)
    assert m.unsynced(accts, NOW, limit_hours=24 * 365) == [r for r in out if r["name"] in ("Never", "Cut", "Broken")]


# --- the uncategorized figure --------------------------------------------------------


def test_uncategorized_category_by_system_key_then_name():
    cats = [{"id": "1", "name": "Groceries", "systemCategory": "groceries"},
            {"id": "2", "name": "Uncategorized", "systemCategory": "uncategorized"}]
    assert m.uncategorized_category(cats) == "2"
    assert m.uncategorized_category([{"id": "9", "name": " uncategorized "}]) == "9"
    assert m.uncategorized_category([{"id": "1", "name": "Groceries"}]) is None
    assert m.uncategorized_category([]) is None


def test_uncategorized_total_reads_the_page_or_none():
    assert m.uncategorized_total({"allTransactions": {"totalCount": 57, "results": []}}) == 57
    assert m.uncategorized_total({"allTransactions": {"results": []}}) is None
    assert m.uncategorized_total({}) is None and m.uncategorized_total(None) is None


def test_slim_transaction_keeps_what_the_operator_reads():
    t = {"id": "t1", "date": "2025-07-02", "amount": -2.71, "pending": False, "plaidName": "Point Of Sale",
         "needsReview": False, "merchant": {"name": "Point of Sale"}, "account": {"displayName": "Apple Cash"}}
    assert m.slim_transaction(t) == {"id": "t1", "date": "2025-07-02", "amount": -2.71, "pending": False,
                                     "merchant": "Point of Sale", "account": "Apple Cash",
                                     "description": "Point Of Sale", "needs_review": False}
    assert m.slim_transaction({})["merchant"] is None


# --- the answer ----------------------------------------------------------------------


def test_figures_shape_order_and_as_of():
    accts = [acct("Fresh", ago(hours=2)), acct("Stale", ago(days=3))]
    got = m.figures(accts, ago(minutes=10), 57, ago(minutes=20), NOW)
    assert [g["name"] for g in got] == ["uncategorized_transactions", "hours_since_sync", "unsynced_accounts"]
    assert got[0] == {"name": "uncategorized_transactions", "value": 57, "unit": "transactions", "as_of": ago(minutes=20)}
    assert got[1] == {"name": "hours_since_sync", "value": 2.0, "unit": "hours", "as_of": ago(hours=2)}
    assert got[2] == {"name": "unsynced_accounts", "value": 1, "unit": "accounts", "as_of": ago(minutes=10)}


def test_needs_review_count_and_floor():
    rows = [{"needsReview": True}, {"needsReview": False}, {}, {"needsReview": True}]
    assert m.count_needs_review(rows) == 2 and m.count_needs_review([]) == 0
    assert m.needs_review_floor(date(2026, 12, 4)) == date(2025, 12, 4)
    assert m.needs_review_floor(date(2026, 12, 4), days=30) == date(2026, 11, 4)


def test_figures_carry_needs_review_between_the_category_and_the_sync():
    accts = [acct("Fresh", ago(hours=2))]
    got = m.figures(accts, ago(minutes=10), 57, ago(minutes=20), NOW, needs_review=215, needs_review_at=ago(minutes=5))
    assert [g["name"] for g in got] == ["uncategorized_transactions", "needs_review_transactions",
                                        "hours_since_sync", "unsynced_accounts"]
    assert got[1] == {"name": "needs_review_transactions", "value": 215, "unit": "transactions", "as_of": ago(minutes=5)}
    # the two counts are independent: either can be missing without the other
    assert [g["name"] for g in m.figures(None, None, None, None, NOW, needs_review=0)] == ["needs_review_transactions"]
    assert m.figures(None, None, None, None, NOW, needs_review=0)[0]["as_of"] == NOW.isoformat()


def test_figures_leave_out_what_could_not_be_read():
    accts = [acct("Fresh", ago(hours=2))]
    assert m.figures(None, None, None, None, NOW) == []
    assert [g["name"] for g in m.figures(None, None, 3, None, NOW)] == ["uncategorized_transactions"]
    assert [g["name"] for g in m.figures(accts, None, None, None, NOW)] == ["hours_since_sync", "unsynced_accounts"]
    # No live account carries a sync: the sync figure has no moment, the count still answers.
    never = [acct("Never", None)]
    got = m.figures(never, ago(minutes=1), None, None, NOW)
    assert [g["name"] for g in got] == ["unsynced_accounts"] and got[0]["value"] == 1
    # Missing stamps fall back to now, never to nothing.
    assert m.figures(accts, None, 3, None, NOW)[0]["as_of"] == NOW.isoformat()


@pytest.mark.parametrize("name", ["key_indicators", "unsynced_accounts", "uncategorized_transactions",
                                  "needs_review_transactions"])
def test_tools_are_registered(name):
    tools = {t.name: t for t in asyncio.run(m.server.list_tools())}
    assert name in tools
    read_only = tools[name].annotations and tools[name].annotations.read_only_hint
    assert bool(read_only) == (name != "key_indicators")


def test_uncategorized_transactions_refuses_a_bad_limit():
    with pytest.raises(ValueError):
        asyncio.run(m.uncategorized_transactions(0))


def test_needs_review_transactions_refuses_a_bad_limit():
    with pytest.raises(ValueError):
        asyncio.run(m.needs_review_transactions(101))
    with pytest.raises(ValueError):
        asyncio.run(m.uncategorized_transactions(101))
