"""Unit tests for `toast.bank_date_resolver` (no live Mercury calls)."""
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from toast import bank_date_resolver as bdr
from toast.bank_date_resolver import (
    BankDateResolver,
    MercuryBankDateResolver,
    NoOpBankDateResolver,
    select_bank_date_resolver,
)
from toast.mercury import MercuryCache, MercuryClient, MercuryError
from toast.models import DailySales, Deposit, PayoutRow


def _make_resolver(tmp_path: Path) -> MercuryBankDateResolver:
    """Construct a Mercury resolver with an isolated tmp cache."""
    return MercuryBankDateResolver(
        client=MercuryClient(token="test-token"),
        cache=MercuryCache(path=tmp_path / "cache.json"),
        account_id="acct1",
    )


def _deposit(settle: date, amount: Decimal) -> Deposit:
    row = PayoutRow(
        sales_date=settle,
        location="Loc",
        n_txns=1,
        payments=amount,
        refunds=Decimal("0"),
        chargebacks=Decimal("0"),
        fees=Decimal("0"),
        withholdings=Decimal("0"),
        settled_dates=[settle],
        external=Decimal("0"),
        payouts=amount,
    )
    daily = DailySales(
        sales_date=settle,
        gross_sales=amount,
        sales_discounts=Decimal("0"),
        tax_amount=Decimal("0"),
        tips_collected=Decimal("0"),
        tips_withheld=Decimal("0"),
        tips_after_withholding=Decimal("0"),
        cash_payments=Decimal("0"),
    )
    return Deposit(payout_rows=[row], daily_sales=[daily])


def _mtxn(amount: float, posted_at: str, desc: str = "TOAST PAYOUT",
          txn_id: str | None = None) -> dict:
    return {
        "id": txn_id or f"t-{posted_at}-{amount}",
        "amount": amount,
        "postedAt": posted_at,
        "bankDescription": desc,
    }


@pytest.fixture(autouse=True)
def _reset_noop_warn_flag(monkeypatch):
    """`select_bank_date_resolver` uses a module-level flag to warn only once
    per process. Reset before each test so warnings surface deterministically."""
    monkeypatch.setattr(bdr, "_NOOP_WARNED", False)


class TestNoOp:
    def test_resolve_returns_none_for_every_deposit(self):
        r = NoOpBankDateResolver()
        assert r.resolve(_deposit(date(2026, 6, 5), Decimal("100"))) is None

    def test_check_no_unmatched_is_no_op(self):
        r = NoOpBankDateResolver()
        # Must not raise regardless of args.
        r.check_no_unmatched_toast_credits(
            date(2026, 6, 1), date(2026, 6, 30), []
        )
        r.check_no_unmatched_toast_credits(
            date(2026, 6, 1), date(2026, 6, 30),
            [_deposit(date(2026, 6, 5), Decimal("100"))],
        )


class TestMercuryResolve:
    def test_returns_matched_credit_posted_at(self, tmp_path):
        d = _deposit(date(2026, 5, 30), Decimal("364.94"))
        txns = [_mtxn(364.94, "2026-06-01T08:00:00Z")]

        resolver = _make_resolver(tmp_path)
        with patch.object(resolver._client, "list_transactions", return_value=txns):
            assert resolver.resolve(d) == date(2026, 6, 1)

    def test_returns_none_when_no_match(self, tmp_path):
        d = _deposit(date(2026, 5, 30), Decimal("364.94"))

        resolver = _make_resolver(tmp_path)
        with patch.object(resolver._client, "list_transactions", return_value=[]):
            assert resolver.resolve(d) is None

    def test_uses_cache_before_api(self, tmp_path):
        d = _deposit(date(2026, 5, 30), Decimal("364.94"))
        txns = [_mtxn(364.94, "2026-06-01T08:00:00Z")]

        resolver = _make_resolver(tmp_path)
        with patch.object(
            resolver._client, "list_transactions", return_value=txns
        ) as m:
            resolver.resolve(d)
            resolver.resolve(d)
            assert m.call_count == 1


class TestMercuryCheckNoUnmatched:
    def test_raises_on_unmatched_toast_credit_in_range(self, tmp_path):
        matched_dep = _deposit(date(2026, 6, 5), Decimal("497.09"))
        matched_txn = _mtxn(497.09, "2026-06-05T08:00:00Z", txn_id="matched-1")
        orphan_txn = _mtxn(364.94, "2026-06-01T08:00:00Z", txn_id="orphan-1")

        resolver = _make_resolver(tmp_path)
        with patch.object(
            resolver._client, "list_transactions",
            return_value=[matched_txn, orphan_txn],
        ):
            resolver.resolve(matched_dep)

            with pytest.raises(RuntimeError) as exc_info:
                resolver.check_no_unmatched_toast_credits(
                    date(2026, 6, 1), date(2026, 6, 30), [matched_dep]
                )

        msg = str(exc_info.value)
        assert "orphan-1" in msg
        assert "2026-06-01" in msg
        assert "364.94" in msg
        assert "matched-1" not in msg

    def test_no_raise_when_all_matched(self, tmp_path):
        d = _deposit(date(2026, 6, 5), Decimal("497.09"))
        txn = _mtxn(497.09, "2026-06-05T08:00:00Z", txn_id="only-1")

        resolver = _make_resolver(tmp_path)
        with patch.object(resolver._client, "list_transactions", return_value=[txn]):
            resolver.resolve(d)
            resolver.check_no_unmatched_toast_credits(
                date(2026, 6, 1), date(2026, 6, 30), [d]
            )

    def test_ignores_non_toast_descriptions(self, tmp_path):
        interest = _mtxn(50.00, "2026-06-15T08:00:00Z",
                         desc="Interest payment", txn_id="int-1")

        resolver = _make_resolver(tmp_path)
        with patch.object(
            resolver._client, "list_transactions", return_value=[interest]
        ):
            resolver.check_no_unmatched_toast_credits(
                date(2026, 6, 1), date(2026, 6, 30), []
            )


class TestSelector:
    def test_returns_noop_when_token_unset(self, monkeypatch, capsys):
        monkeypatch.delenv("MERCURY_API_TOKEN", raising=False)
        r = select_bank_date_resolver()
        assert isinstance(r, NoOpBankDateResolver)
        captured = capsys.readouterr()
        assert "MERCURY_API_TOKEN not set" in captured.err

    def test_warning_prints_once_per_process(self, monkeypatch, capsys):
        monkeypatch.delenv("MERCURY_API_TOKEN", raising=False)
        select_bank_date_resolver()
        first = capsys.readouterr()
        select_bank_date_resolver()
        second = capsys.readouterr()
        assert "MERCURY_API_TOKEN not set" in first.err
        assert "MERCURY_API_TOKEN not set" not in second.err

    def test_returns_mercury_when_token_set(self, monkeypatch):
        monkeypatch.setenv("MERCURY_API_TOKEN", "t")
        monkeypatch.setenv("MERCURY_INCOME_ACCOUNT_ID", "acct1")
        r = select_bank_date_resolver()
        assert isinstance(r, MercuryBankDateResolver)

    def test_wraps_mercury_init_failure_and_returns_noop_with_warning(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv("MERCURY_API_TOKEN", "t")
        monkeypatch.delenv("MERCURY_INCOME_ACCOUNT_ID", raising=False)

        # Force account resolution to fail without hitting the network.
        def _boom(*a, **kw):
            raise MercuryError("no Toast account found")

        with patch(
            "toast.bank_date_resolver.resolve_toast_account_id", _boom
        ):
            r = select_bank_date_resolver()
        assert isinstance(r, NoOpBankDateResolver)
        captured = capsys.readouterr()
        assert "Mercury init failed" in captured.err
