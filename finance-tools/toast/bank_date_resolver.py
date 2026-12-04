"""Bank-credit-date resolution behind a swappable interface.

`preview.collect` filters Deposits by the actual bank calendar date (Mercury
`postedAt` today; future Chase/SVB/etc. impls swap in behind the same
protocol). When no bank source is configured, `NoOpBankDateResolver` returns
`None` for every Deposit and the filter falls back to Toast's `Settled date`.

Two responsibilities:
  1. `resolve(deposit)` — return the resolved bank-credit date for one
     Deposit, or `None` if unresolvable.
  2. `check_no_unmatched_toast_credits(from, to, matched_deposits)` — raise
     `RuntimeError` when the bank shows a Toast-descripted credit in the
     requested range that no Deposit accounts for (input-completeness gap).

Selector `select_bank_date_resolver()` picks the impl based on env; on Mercury
init failure it prints a warning and falls back to NoOp.
"""
from __future__ import annotations

import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

from toast.mercury import (
    MATCH_WINDOW_DAYS,
    TOAST_DESCRIPTION_SUBSTRING,
    MercuryCache,
    MercuryClient,
    MercuryError,
    _parse_posted_at,
    _txn_amount,
    get_transactions,
    load_mercury_token,
    match_deposit,
    resolve_toast_account_id,
)
from toast.models import Deposit

_NOOP_WARNED = False


class BankDateResolver(Protocol):
    """Resolve a Deposit's bank-credit calendar date + check for unmatched credits.

    Implementations MUST be safe to call `resolve` on many Deposits in sequence
    — the pipeline expects an amortized-cheap call (per-Deposit API hits are
    absorbed by the underlying cache).
    """

    def resolve(self, deposit: Deposit) -> date | None:
        """Return the resolved bank-credit date, or None if unresolvable."""
        ...

    def check_no_unmatched_toast_credits(
        self,
        from_date: date,
        to_date: date,
        matched_deposits: list[Deposit],
    ) -> None:
        """Raise `RuntimeError` if the bank shows Toast credits in the range
        that no Deposit accounts for. NoOp-safe when the resolver has no
        credit data."""
        ...


class NoOpBankDateResolver:
    """Returns `None` for every Deposit. Used when no bank-date source is
    configured (Mercury token unset). `check_no_unmatched_toast_credits` is a
    pass — the resolver has no credit data to compare against, and the
    one-time NoOp filter-semantic warning already surfaces the reduced
    strictness."""

    def resolve(self, deposit: Deposit) -> date | None:
        return None

    def check_no_unmatched_toast_credits(
        self,
        from_date: date,
        to_date: date,
        matched_deposits: list[Deposit],
    ) -> None:
        return None


class MercuryBankDateResolver:
    """Resolves via Mercury's `postedAt` on the transaction that matches a
    Deposit's amount + settle-date-neighborhood + TOAST description."""

    def __init__(
        self,
        client: MercuryClient | None = None,
        cache: MercuryCache | None = None,
        account_id: str | None = None,
    ) -> None:
        self._client = client if client is not None else MercuryClient(token=load_mercury_token())
        self._cache = cache if cache is not None else MercuryCache()
        self._account_id = account_id if account_id is not None else resolve_toast_account_id(self._client)
        self._matched_txn_ids: set[str] = set()

    def resolve(self, deposit: Deposit) -> date | None:
        if deposit.settle_date is None:
            return None
        window_start = deposit.settle_date - timedelta(days=MATCH_WINDOW_DAYS)
        window_end = deposit.settle_date + timedelta(days=MATCH_WINDOW_DAYS)
        txns = get_transactions(
            self._client, self._cache, self._account_id, window_start, window_end
        )
        result = match_deposit(deposit, txns)
        if result.status == "matched" and result.mercury_txn:
            txn_id = result.mercury_txn.get("id")
            if txn_id:
                self._matched_txn_ids.add(txn_id)
        return result.posted_at

    def check_no_unmatched_toast_credits(
        self,
        from_date: date,
        to_date: date,
        matched_deposits: list[Deposit],
    ) -> None:
        txns = get_transactions(
            self._client, self._cache, self._account_id, from_date, to_date
        )
        unmatched: list[dict] = []
        for txn in txns:
            desc = (
                txn.get("bankDescription")
                or txn.get("note")
                or txn.get("counterpartyName")
                or ""
            )
            if TOAST_DESCRIPTION_SUBSTRING not in desc.upper():
                continue
            if _txn_amount(txn) <= Decimal("0"):
                continue
            posted = _parse_posted_at(txn)
            if posted is None or not (from_date <= posted <= to_date):
                continue
            if txn.get("id") in self._matched_txn_ids:
                continue
            unmatched.append(txn)

        if unmatched:
            raise RuntimeError(_format_unmatched_error(unmatched))


def _format_unmatched_error(unmatched: list[dict]) -> str:
    lines = [
        "Mercury credit(s) in range without matching Toast payout row in inputs/:",
    ]
    for txn in unmatched:
        posted = _parse_posted_at(txn)
        amount = _txn_amount(txn)
        desc = (
            txn.get("bankDescription")
            or txn.get("note")
            or txn.get("counterpartyName")
            or ""
        )
        lines.append(
            f"  - {posted}  ${amount:>10}  {desc[:40]!r}  (mercury txn id: {txn.get('id')})"
        )
    lines.append(
        "Stage the missing Toast payout files in inputs/ and rerun."
    )
    return "\n".join(lines)


def select_bank_date_resolver() -> BankDateResolver:
    """Env-driven selector. Returns Mercury impl when the token is set and
    account resolution succeeds; on Mercury init failure falls back to NoOp
    with a warning; when the token is unset returns NoOp and prints the
    one-time-per-shell-session filter-semantic warning."""
    global _NOOP_WARNED
    if not os.getenv("MERCURY_API_TOKEN"):
        if not _NOOP_WARNED:
            print(
                "Note: MERCURY_API_TOKEN not set — --from/--to filters Toast Settled "
                "dates. May miss bank credits that landed on days different from "
                "Toast's ACH-initiation date.",
                file=sys.stderr,
            )
            _NOOP_WARNED = True
        return NoOpBankDateResolver()
    try:
        return MercuryBankDateResolver()
    except MercuryError as e:
        print(
            f"Note: Mercury init failed ({e}); falling back to Toast Settled date "
            "filter. Fix the Mercury credential or account resolution to re-enable "
            "bank-credit-date semantics.",
            file=sys.stderr,
        )
        return NoOpBankDateResolver()
