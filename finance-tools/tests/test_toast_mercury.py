"""Unit tests for the Mercury REST client + cache (no live API calls)."""
import json
import time
import urllib.error
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest

from decimal import Decimal

from toast.mapping import CategoryMapping, Mapping, Sign
from toast.mercury import (
    CACHE_SCHEMA_VERSION,
    CachedEntry,
    MatchResult,
    MercuryCache,
    MercuryClient,
    MercuryError,
    get_transactions,
    load_mercury_token,
    match_all_deposits,
    match_deposit,
    remap_by_mercury,
    resolve_toast_account_id,
)
from toast.models import DailySales, Deposit, PayoutRow


# ---------- helpers ----------

def _http_response(status: int, body: dict | str):
    """Build a stub object urlopen would return for a 2xx HTTP response."""
    class StubResp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            if isinstance(self._payload, dict):
                return json.dumps(self._payload).encode("utf-8")
            return self._payload.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return StubResp(body)


def _http_error(code: int, body: str = ""):
    return urllib.error.HTTPError(
        "https://x", code, "err", hdrs=None, fp=BytesIO(body.encode("utf-8"))
    )


# ---------- credential loader ----------

class TestLoadMercuryToken:
    def test_returns_token_from_env(self, monkeypatch):
        monkeypatch.setenv("MERCURY_API_TOKEN", "secret-token:abc")
        assert load_mercury_token() == "secret-token:abc"

    def test_missing_token_raises_with_clear_message(self, monkeypatch):
        monkeypatch.delenv("MERCURY_API_TOKEN", raising=False)
        with pytest.raises(MercuryError, match="MERCURY_API_TOKEN is not set"):
            load_mercury_token()


# ---------- MercuryClient ----------

class TestMercuryClientRequest:
    def test_attaches_bearer_header(self):
        client = MercuryClient(token="secret-token:abc")
        captured = {}

        def fake_urlopen(req, **_kwargs):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.headers)
            return _http_response(200, {"accounts": []})

        with patch("toast.mercury.urllib.request.urlopen", fake_urlopen):
            client.list_accounts()

        assert captured["headers"]["Authorization"] == "Bearer secret-token:abc"
        assert captured["url"].endswith("/accounts")

    def test_401_raises_helpful_error(self):
        client = MercuryClient(token="bad")
        with patch(
            "toast.mercury.urllib.request.urlopen",
            side_effect=_http_error(401, "bad token"),
        ):
            with pytest.raises(MercuryError, match="401 Unauthorized.*revoked"):
                client.list_accounts()

    def test_500_surfaces_status_in_error(self):
        client = MercuryClient(token="x")
        with patch(
            "toast.mercury.urllib.request.urlopen",
            side_effect=_http_error(500, "boom"),
        ):
            with pytest.raises(MercuryError, match="500"):
                client.list_accounts()

    def test_pagination_unrolls(self):
        client = MercuryClient(token="x")
        # Force a small page so we hit the loop without faking 1000 entries.
        client.PAGE_SIZE = 2
        page_responses = [
            {"transactions": [{"id": "t1"}, {"id": "t2"}]},  # full page → continue
            {"transactions": [{"id": "t3"}]},                 # short page → stop
        ]
        calls = []

        def fake_urlopen(req, **_kwargs):
            calls.append(req.full_url)
            return _http_response(200, page_responses[len(calls) - 1])

        with patch("toast.mercury.urllib.request.urlopen", fake_urlopen):
            txns = client.list_transactions("acct1", date(2025, 12, 1), date(2025, 12, 31))

        assert [t["id"] for t in txns] == ["t1", "t2", "t3"]
        assert len(calls) == 2
        assert "offset=0" in calls[0]
        assert "offset=2" in calls[1]


# ---------- account resolution ----------

class TestResolveToastAccountId:
    def test_env_var_override_skips_api(self, monkeypatch):
        monkeypatch.setenv("MERCURY_INCOME_ACCOUNT_ID", "explicit-id")
        client = MercuryClient(token="x")
        # Should NOT call list_accounts
        with patch.object(client, "list_accounts", side_effect=AssertionError("should not be called")):
            assert resolve_toast_account_id(client) == "explicit-id"

    def test_single_name_match(self, monkeypatch):
        monkeypatch.delenv("MERCURY_INCOME_ACCOUNT_ID", raising=False)
        client = MercuryClient(token="x")
        with patch.object(client, "list_accounts", return_value=[
            {"id": "a1", "name": "Mercury: Operations (0551)"},
            {"id": "a2", "name": "Mercury: Income (4613)"},
            {"id": "a3", "name": "Mercury: Profit (7818)"},
        ]):
            assert resolve_toast_account_id(client) == "a2"

    def test_no_match_lists_candidates(self, monkeypatch):
        monkeypatch.delenv("MERCURY_INCOME_ACCOUNT_ID", raising=False)
        client = MercuryClient(token="x")
        with patch.object(client, "list_accounts", return_value=[
            {"id": "a1", "name": "Other Bank"},
        ]):
            with pytest.raises(MercuryError, match="No Mercury account name contains"):
                resolve_toast_account_id(client)

    def test_multiple_match_requires_explicit_id(self, monkeypatch):
        monkeypatch.delenv("MERCURY_INCOME_ACCOUNT_ID", raising=False)
        client = MercuryClient(token="x")
        with patch.object(client, "list_accounts", return_value=[
            {"id": "a1", "name": "Mercury: Income Primary"},
            {"id": "a2", "name": "Mercury: Income Secondary"},
        ]):
            with pytest.raises(MercuryError, match="2 Mercury accounts match"):
                resolve_toast_account_id(client)


# ---------- MercuryCache ----------

class TestMercuryCache:
    def test_miss_returns_none(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        assert cache.get("acct1", date(2025, 12, 1), date(2025, 12, 31)) is None

    def test_put_then_get_roundtrips(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        txns = [{"id": "t1", "amount": 100.0}]
        cache.put("acct1", date(2025, 12, 1), date(2025, 12, 31), txns)

        entry = cache.get("acct1", date(2025, 12, 1), date(2025, 12, 31))
        assert entry is not None
        assert entry.transactions == txns
        assert isinstance(entry.fetched_at, datetime)

    def test_separate_windows_coexist(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        cache.put("acct1", date(2025, 12, 1), date(2025, 12, 31), [{"id": "dec"}])
        cache.put("acct1", date(2026, 1, 1), date(2026, 1, 31), [{"id": "jan"}])

        dec = cache.get("acct1", date(2025, 12, 1), date(2025, 12, 31))
        jan = cache.get("acct1", date(2026, 1, 1), date(2026, 1, 31))
        assert dec.transactions == [{"id": "dec"}]
        assert jan.transactions == [{"id": "jan"}]

    def test_corrupted_json_treated_as_miss(self, tmp_path: Path):
        path = tmp_path / "cache.json"
        path.write_text("not json {{")
        cache = MercuryCache(path=path)
        assert cache.get("acct1", date(2025, 12, 1), date(2025, 12, 31)) is None
        # And we can still write to it (recovery)
        cache.put("acct1", date(2025, 12, 1), date(2025, 12, 31), [{"id": "t1"}])
        assert cache.get("acct1", date(2025, 12, 1), date(2025, 12, 31)).transactions == [{"id": "t1"}]

    def test_freshness_window(self):
        fresh = CachedEntry(fetched_at=datetime.now(timezone.utc), transactions=[])
        stale = CachedEntry(
            fetched_at=datetime.now(timezone.utc) - timedelta(hours=48),
            transactions=[],
        )
        assert MercuryCache.is_fresh(fresh, max_age_hours=24) is True
        assert MercuryCache.is_fresh(stale, max_age_hours=24) is False


class TestGetTransactionsCacheAware:
    def test_cache_miss_fetches_and_writes(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        client = MercuryClient(token="x")
        with patch.object(client, "list_transactions", return_value=[{"id": "t1"}]) as m:
            txns = get_transactions(
                client, cache, "acct1", date(2025, 12, 1), date(2025, 12, 31)
            )
            assert txns == [{"id": "t1"}]
            assert m.call_count == 1

        # Second call serves from cache, doesn't re-fetch
        with patch.object(client, "list_transactions", side_effect=AssertionError("should not be called")):
            txns = get_transactions(
                client, cache, "acct1", date(2025, 12, 1), date(2025, 12, 31)
            )
            assert txns == [{"id": "t1"}]

    def test_force_refresh_bypasses_cache(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        client = MercuryClient(token="x")
        with patch.object(client, "list_transactions", return_value=[{"id": "old"}]):
            get_transactions(client, cache, "acct1", date(2025, 12, 1), date(2025, 12, 31))

        with patch.object(client, "list_transactions", return_value=[{"id": "new"}]) as m:
            txns = get_transactions(
                client,
                cache,
                "acct1",
                date(2025, 12, 1),
                date(2025, 12, 31),
                force_refresh=True,
            )
            assert txns == [{"id": "new"}]
            assert m.call_count == 1

    def test_stale_cache_triggers_refetch(self, tmp_path: Path):
        cache = MercuryCache(path=tmp_path / "cache.json")
        client = MercuryClient(token="x")
        cache.put("acct1", date(2025, 12, 1), date(2025, 12, 31), [{"id": "old"}])
        # Backdate the fetched_at by manually rewriting the cache file
        data = json.loads(cache._path.read_text())
        old_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        data["entries"]["acct1"]["2025-12-01__2025-12-31"]["fetched_at"] = old_iso
        cache._path.write_text(json.dumps(data))

        with patch.object(client, "list_transactions", return_value=[{"id": "new"}]) as m:
            txns = get_transactions(
                client, cache, "acct1", date(2025, 12, 1), date(2025, 12, 31)
            )
            assert txns == [{"id": "new"}]
            assert m.call_count == 1


# ---------- Deposit matcher ----------

def _deposit(settle_date: date, payouts: Decimal) -> Deposit:
    row = PayoutRow(
        sales_date=settle_date,  # close enough for matcher tests
        location="Loc",
        n_txns=1,
        payments=payouts,
        refunds=Decimal("0"),
        chargebacks=Decimal("0"),
        fees=Decimal("0"),
        withholdings=Decimal("0"),
        settled_dates=[settle_date],
        external=Decimal("0"),
        payouts=payouts,
    )
    daily = DailySales(
        sales_date=settle_date,
        gross_sales=payouts,
        sales_discounts=Decimal("0"),
        tax_amount=Decimal("0"),
        tips_collected=Decimal("0"),
        tips_withheld=Decimal("0"),
        tips_after_withholding=Decimal("0"),
        cash_payments=Decimal("0"),
    )
    return Deposit(payout_rows=[row], daily_sales=[daily])


def _mtxn(amount: float, posted_at: str, desc: str = "TOAST PAYOUT") -> dict:
    return {
        "id": f"t-{posted_at}-{amount}",
        "amount": amount,
        "postedAt": posted_at,
        "bankDescription": desc,
    }


class TestMatchDeposit:
    def test_single_match_returns_postedAt(self):
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [_mtxn(480.43, "2025-12-15T08:32:00Z")]
        r = match_deposit(d, txns)
        assert r.status == "matched"
        assert r.posted_at == date(2025, 12, 15)
        assert r.mercury_txn is txns[0]

    def test_no_toast_in_description_skips(self):
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [_mtxn(480.43, "2025-12-15T08:32:00Z", desc="STRIPE PAYOUT")]
        r = match_deposit(d, txns)
        assert r.status == "no_match"
        assert r.candidates == []

    def test_amount_off_by_a_cent_skips(self):
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [_mtxn(480.42, "2025-12-15T08:32:00Z")]
        r = match_deposit(d, txns)
        assert r.status == "no_match"

    def test_date_outside_window_skips(self):
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [_mtxn(480.43, "2025-12-20T08:32:00Z")]  # 7 days later, beyond ±3
        r = match_deposit(d, txns)
        assert r.status == "no_match"

    def test_multiple_matches_flag_ambiguous(self):
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [
            _mtxn(480.43, "2025-12-14T08:32:00Z"),
            _mtxn(480.43, "2025-12-15T08:32:00Z"),
        ]
        r = match_deposit(d, txns)
        assert r.status == "ambiguous"
        assert len(r.candidates) == 2
        assert r.posted_at is None

    def test_negative_amount_absolute_value_matches(self):
        # Mercury can return amounts as negative for outbound; ours are inbound
        # so positive — but the matcher uses abs() defensively.
        d = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [_mtxn(-480.43, "2025-12-15T08:32:00Z")]
        r = match_deposit(d, txns)
        assert r.status == "matched"


class TestMatchAllDeposits:
    def test_fetches_union_window_and_matches_each(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("MERCURY_INCOME_ACCOUNT_ID", "acct1")
        cache = MercuryCache(path=tmp_path / "cache.json")
        client = MercuryClient(token="x")

        d1 = _deposit(date(2025, 12, 8), Decimal("307.48"))
        d2 = _deposit(date(2025, 12, 13), Decimal("480.43"))
        txns = [
            _mtxn(307.48, "2025-12-08T10:00:00Z"),
            _mtxn(480.43, "2025-12-15T08:32:00Z"),  # +2 days from Toast settle
        ]

        with patch.object(client, "list_transactions", return_value=txns) as m:
            results = match_all_deposits([d1, d2], client, cache)

        # One fetch covers the union window
        assert m.call_count == 1
        # Window arg: min-3 to max+3
        args, _ = m.call_args
        assert args[0] == "acct1"
        assert args[1] == date(2025, 12, 5)  # 12-08 minus 3
        assert args[2] == date(2025, 12, 16)  # 12-13 plus 3

        assert [r.status for r in results] == ["matched", "matched"]
        assert results[0].posted_at == date(2025, 12, 8)
        assert results[1].posted_at == date(2025, 12, 15)


# ---------- Re-aggregate by Mercury postedAt ----------

def _seven_cat_mapping() -> Mapping:
    return Mapping(
        categories={
            "Sales":                CategoryMapping("Sales",                "4000", Sign.POSITIVE),
            "Discounts":            CategoryMapping("Discounts",            "4300", Sign.NEGATIVE),
            "Sales tax to pay":     CategoryMapping("Sales tax to pay",     "2230", Sign.POSITIVE),
            "Tips Processing Fees": CategoryMapping("Tips Processing Fees", "4200", Sign.POSITIVE),
            "Undistributed Tips":   CategoryMapping("Undistributed Tips",   "2130", Sign.POSITIVE),
            "Cash from Sales":      CategoryMapping("Cash from Sales",      "1100", Sign.NEGATIVE),
            "Commissions & fees":   CategoryMapping("Commissions & fees",   "6040", Sign.NEGATIVE),
        },
        expected_unmapped=set(),
    )


class TestRemapByMercury:
    def test_three_deposits_sharing_mercury_postedAt_merge_into_one(self):
        # The December 12-13/14/15 weekend-into-Monday rollup:
        # Toast settle dates 12-13, 12-14, 12-15 — different.
        # Mercury postedAt for all three: 12-15 — same.
        d_12_13 = _deposit(date(2025, 12, 13), Decimal("78.24"))
        d_12_14 = _deposit(date(2025, 12, 14), Decimal("179.74"))
        d_12_15 = _deposit(date(2025, 12, 15), Decimal("480.43"))

        # All three matched to Mercury postedAt 2025-12-15
        matches = [
            MatchResult(d_12_13, mercury_txn={}, posted_at=date(2025, 12, 15),
                        status="matched", candidates=[]),
            MatchResult(d_12_14, mercury_txn={}, posted_at=date(2025, 12, 15),
                        status="matched", candidates=[]),
            MatchResult(d_12_15, mercury_txn={}, posted_at=date(2025, 12, 15),
                        status="matched", candidates=[]),
        ]

        entries = remap_by_mercury(
            [d_12_13, d_12_14, d_12_15], matches, _seven_cat_mapping()
        )

        assert len(entries) == 1
        entry = entries[0]
        assert entry.effective_date == date(2025, 12, 15)
        assert entry.all_mercury_matched is True
        assert entry.deposit.settle_date == date(2025, 12, 15)
        assert entry.deposit.total_payouts == Decimal("738.41")  # 78.24+179.74+480.43
        # The synthesized helper deposits use gross_sales=payouts for simplicity,
        # so Sales line equals the sum of the three payouts.
        by_cat = {li.category: li.amount for li in entry.deposit.line_items}
        assert by_cat["Sales"] == Decimal("738.41")

    def test_fallback_to_toast_settle_when_unmatched(self):
        d = _deposit(date(2025, 12, 8), Decimal("307.48"))
        matches = [MatchResult(d, mercury_txn=None, posted_at=None,
                               status="no_match", candidates=[])]

        entries = remap_by_mercury([d], matches, _seven_cat_mapping())

        assert len(entries) == 1
        assert entries[0].effective_date == date(2025, 12, 8)  # Toast fallback
        assert entries[0].all_mercury_matched is False
        assert entries[0].sources == ["no_match"]

    def test_matched_and_unmatched_dont_aggregate_into_same_group(self):
        # Two deposits with Toast settle date 12-15. One matches Mercury postedAt
        # 12-15; the other has no match (falls back to its own Toast date 12-15).
        # Both end up at effective_date 12-15 — they DO aggregate because the
        # fallback happens to coincide with the matched postedAt.
        d_a = _deposit(date(2025, 12, 15), Decimal("100.00"))
        d_b = _deposit(date(2025, 12, 15), Decimal("200.00"))
        matches = [
            MatchResult(d_a, {}, posted_at=date(2025, 12, 15), status="matched", candidates=[]),
            MatchResult(d_b, None, posted_at=None, status="no_match", candidates=[]),
        ]
        entries = remap_by_mercury([d_a, d_b], matches, _seven_cat_mapping())
        assert len(entries) == 1
        assert entries[0].all_mercury_matched is False  # one of the contributors was fallback
        assert sorted(entries[0].sources) == ["matched", "no_match"]
        assert entries[0].deposit.total_payouts == Decimal("300.00")

    def test_input_length_mismatch_raises(self):
        d = _deposit(date(2025, 12, 8), Decimal("100.00"))
        with pytest.raises(ValueError, match="align by index"):
            remap_by_mercury([d, d], [MatchResult(d, None, None, "no_match", [])],
                             _seven_cat_mapping())
