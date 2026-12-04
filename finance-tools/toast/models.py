from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal


@dataclass
class PayoutRow:
    """One row from a Toast Payout overview CSV."""

    sales_date: date
    location: str
    n_txns: int
    payments: Decimal
    refunds: Decimal
    chargebacks: Decimal
    fees: Decimal
    withholdings: Decimal
    settled_dates: list[date]
    external: Decimal
    payouts: Decimal
    # BY_PAYOUT format only: the sales period's last calendar day. A value
    # differing from sales_date marks a sales-period straddle (one settlement
    # event covering orders from two sales days) — it seeds a split cluster.
    # ORIGINAL-format rows and old callers leave it None.
    sales_period_end: date | None = None

    @property
    def settle_date(self) -> date | None:
        return max(self.settled_dates) if self.settled_dates else None


@dataclass
class DailySales:
    """Parsed Toast Sales Summary for one sales date."""

    sales_date: date
    gross_sales: Decimal
    sales_discounts: Decimal
    tax_amount: Decimal
    tips_collected: Decimal
    tips_withheld: Decimal
    tips_after_withholding: Decimal
    cash_payments: Decimal
    # Signed: negative when a prior day's unpaid order was settled today.
    unpaid_amount: Decimal = Decimal("0.00")
    paid_in_total: Decimal = Decimal("0.00")
    deposit_sales_collected: Decimal = Decimal("0.00")
    # Payments summary "Other" aggregate row Total — tenders settled by a
    # third party (Grubhub, Toast-Takeout-Reward), never part of the Toast
    # payout. Builds the Third-Party Tender Receivable line.
    other_tenders_total: Decimal = Decimal("0.00")


@dataclass
class LineItem:
    """One line on a previewed ledger deposit."""

    category: str
    account_code: str
    amount: Decimal  # signed: negative reduces the deposit total


@dataclass
class Deposit:
    """A previewed ledger deposit representing one Mercury bank-credit
    event (one settle date).

    Aggregates one or more contributing Toast `PayoutRow`s when Mercury batched
    multiple Toast payouts into a single deposit (e.g. weekend sales rolling
    into a Monday bank credit). For the typical 1:1 case (one PayoutRow → one
    Mercury deposit), `payout_rows` and `daily_sales` are single-element lists.

    Invariants:
      - len(payout_rows) == len(daily_sales)
      - payout_rows[i].sales_date == daily_sales[i].sales_date
      - all payout_rows share the same settle_date

    Exception: a split-payout remainder deposit (`split_remainder=True`)
    carries one PayoutRow, an empty daily_sales, and a single Split Payout
    Clearing line — its sales day's line items ride on the primary event's
    deposit.
    """

    payout_rows: list[PayoutRow]
    daily_sales: list[DailySales]
    line_items: list[LineItem] = field(default_factory=list)
    unmapped: list[tuple[str, Decimal]] = field(default_factory=list)
    unreconciled_diff: Decimal | None = None
    bank_credit_date: date | None = None
    split_remainder: bool = False

    @property
    def settle_date(self) -> date | None:
        return self.payout_rows[0].settle_date if self.payout_rows else None

    @property
    def sales_dates(self) -> list[date]:
        return sorted({r.sales_date for r in self.payout_rows})

    @property
    def total_payouts(self) -> Decimal:
        return sum((r.payouts for r in self.payout_rows), Decimal("0"))

    @property
    def signed_sum(self) -> Decimal:
        return sum((li.amount for li in self.line_items), Decimal("0"))

    @property
    def has_problems(self) -> bool:
        return bool(self.unmapped) or self.unreconciled_diff is not None
