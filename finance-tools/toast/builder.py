"""Build Mercury Deposit structures from aggregated Toast inputs.

Given a list of `PayoutRow`s that share a settle date + their matching
`DailySales` records + the Mapping config, produce a `Deposit` with line items
per category. For each category, the Toast-reported value is summed across all
contributing (PayoutRow, DailySales) pairs, then the configured sign is
applied. The signed sum of line items must equal the sum of contributing
PayoutRows' `payouts` values (the total Mercury bank credit).

For the typical 1:1 case (one PayoutRow → one Mercury deposit) the math
collapses to the per-row behavior. For Mercury rollups (e.g. weekend sales
batched into a Monday bank credit), the aggregation captures all contributors
as one Deposit matching what actually landed at the bank.

The CATEGORY_SOURCES table is the canonical data flow: it pairs each ledger
category with the function that pulls its Toast value from (PayoutRow, DailySales).
"""
from decimal import Decimal
from typing import Callable

from toast.mapping import Mapping, Sign
from toast.models import DailySales, Deposit, LineItem, PayoutRow

# (category_name, value_from(payout_row, daily_sales), signed_source)
# signed_source=True marks a Toast field that legitimately goes negative
# (e.g. Unpaid amount on a day a prior unpaid order is settled); its line
# item preserves the value's own sign instead of taking the absolute value.
_ValueFn = Callable[[PayoutRow, DailySales], Decimal]

CATEGORY_SOURCES: list[tuple[str, _ValueFn, bool]] = [
    ("Sales",                lambda p, d: d.gross_sales,              False),
    ("Discounts",            lambda p, d: d.sales_discounts,          False),
    ("Sales tax to pay",     lambda p, d: d.tax_amount,               False),
    ("Tips Processing Fees", lambda p, d: d.tips_withheld,            False),
    ("Undistributed Tips",   lambda p, d: d.tips_after_withholding,   False),
    ("Cash from Sales",      lambda p, d: d.cash_payments,            False),
    ("Commissions & fees",   lambda p, d: p.fees,                     False),
    ("Withholdings",         lambda p, d: p.withholdings,             False),
    ("Unpaid Orders",        lambda p, d: d.unpaid_amount,            True),
    ("Deposit Paid-In",      lambda p, d: d.paid_in_total,            False),
    ("Deposit Redeemed",     lambda p, d: d.deposit_sales_collected,  False),
    ("Third-Party Tender Receivable", lambda p, d: d.other_tenders_total, False),
]

CENT = Decimal("0.01")

# Builder-computed balancing category for split payouts (one sales day paid
# across multiple Mercury credits). Not a Toast source field: its amount is
# whatever residual forces the deposit to equal its settlement event's payout,
# and it must net to 0.00 across a split cluster (enforced in preview).
CLEARING_CATEGORY = "Split Payout Clearing"


class SplitClearingUnmappedError(RuntimeError):
    """A split payout was found but mapping.yaml lacks 'Split Payout Clearing'."""


def _clearing_mapping(mapping: Mapping):
    cat_map = mapping.get(CLEARING_CATEGORY)
    if cat_map is None:
        raise SplitClearingUnmappedError(
            f"Split payout detected but '{CLEARING_CATEGORY}' is not mapped in "
            f"toast_mapping.yaml — add it (and create the account) "
            f"before previewing ranges containing split payouts."
        )
    return cat_map


def add_clearing_line(deposit: Deposit, mapping: Mapping) -> None:
    """Force `deposit` to reconcile by appending a clearing line equal to the
    residual (event payout − current signed line-item sum), sign preserved.

    Used on split-payout primary deposits and on adjacent deposits absorbed
    into a split cluster. The cluster-level zero-net check is the caller's
    responsibility.
    """
    cat_map = _clearing_mapping(mapping)
    plug = (deposit.total_payouts - deposit.signed_sum).quantize(CENT)
    deposit.line_items.append(
        LineItem(category=CLEARING_CATEGORY, account_code=cat_map.account_code, amount=plug)
    )
    deposit.unreconciled_diff = None


def build_remainder_deposit(payout_row: PayoutRow, mapping: Mapping) -> Deposit:
    """Build the deposit for a split payout's non-primary settlement event.

    No DailySales lines (the sales day's economics ride on the primary
    event's deposit), but the event pays its OWN processing fees, so those
    post here. The clearing line is the payments-equivalent — computed
    backwards from the payout so the deposit sums to it by construction —
    which is what lets the split cluster net to zero.
    """
    cat_map = _clearing_mapping(mapping)
    deposit = Deposit(payout_rows=[payout_row], daily_sales=[], split_remainder=True)

    clearing = payout_row.payouts
    for category, value in (
        ("Commissions & fees", payout_row.fees),
        ("Withholdings", payout_row.withholdings),
    ):
        fee_map = mapping.get(category)
        if fee_map is None:
            deposit.unmapped.append((category, value))
            continue
        signed = _apply_sign(value, fee_map.sign)
        deposit.line_items.append(
            LineItem(category=category, account_code=fee_map.account_code, amount=signed)
        )
        clearing -= signed

    deposit.line_items.append(
        LineItem(category=CLEARING_CATEGORY, account_code=cat_map.account_code, amount=clearing)
    )
    return deposit


def _apply_sign(value: Decimal, sign: Sign, *, signed_source: bool = False) -> Decimal:
    """The sign in mapping.yaml is what we want ON THE DEPOSIT, irrespective of
    Toast's reporting polarity. Result = |value| × sign.

    Signed-source categories preserve the Toast value's own sign instead:
    result = value × sign — so a negative source flips the line's direction
    (an unpaid order settled today ADDS to the deposit under sign: negative)."""
    if signed_source:
        return value if sign is Sign.POSITIVE else -value
    magnitude = abs(value)
    return magnitude if sign is Sign.POSITIVE else -magnitude


def build_deposit(
    payout_rows: list[PayoutRow],
    daily_sales: list[DailySales],
    mapping: Mapping,
) -> Deposit:
    """Build a Deposit by aggregating N PayoutRows + their matching DailySales.

    For each category, the previewed line is the SUM of `value_fn(row, daily)`
    across all contributing (PayoutRow, DailySales) pairs, with the configured
    sign applied. The reconciliation target is the SUM of contributing
    `PayoutRow.payouts` values (what Mercury actually credited).
    """
    if not payout_rows:
        raise ValueError("build_deposit requires at least one PayoutRow")
    if len(payout_rows) != len(daily_sales):
        raise ValueError(
            f"payout_rows and daily_sales must align by index "
            f"(got {len(payout_rows)} rows, {len(daily_sales)} dailies)"
        )

    deposit = Deposit(payout_rows=payout_rows, daily_sales=daily_sales)

    for category, value_fn, signed_source in CATEGORY_SOURCES:
        toast_value_sum = sum(
            (value_fn(row, daily) for row, daily in zip(payout_rows, daily_sales)),
            Decimal("0"),
        )
        cat_map = mapping.get(category)
        if cat_map is None:
            # A missing mapping only matters when the category has activity —
            # zero-valued categories build no economic line, so older mapping
            # files stay valid until a day actually uses the new category.
            if toast_value_sum != Decimal("0"):
                deposit.unmapped.append((category, toast_value_sum))
            continue
        signed = _apply_sign(toast_value_sum, cat_map.sign, signed_source=signed_source)
        deposit.line_items.append(
            LineItem(category=category, account_code=cat_map.account_code, amount=signed)
        )

    diff = (deposit.signed_sum - deposit.total_payouts).quantize(CENT)
    if diff != Decimal("0.00"):
        deposit.unreconciled_diff = diff

    return deposit
