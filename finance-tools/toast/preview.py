"""Build and format the previewed deposit splits (`python -m toast preview`)."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from decimal import Decimal

from toast.bank_date_resolver import BankDateResolver, select_bank_date_resolver
from toast.builder import (
    CLEARING_CATEGORY,
    add_clearing_line,
    build_deposit,
    build_remainder_deposit,
)
from toast.mapping import Mapping
from toast.models import DailySales, Deposit, PayoutRow
from toast.parsers.payout_overview import load_from_inputs
from toast.parsers.sales_summary import load_for_date

from toast import INPUTS_DIR  # noqa: E402

# A sales day this close (in calendar days) to a split cluster may be absorbed
# into it when its own deposit stops reconciling — the cross-day-contamination
# case where one installment's sales period crossed the business-day boundary.
SPLIT_ADJACENCY_DAYS = 2


def _resolve_split_clusters(
    all_deposits: list[Deposit],
    split_sales_dates: set[date],
    mapping: Mapping,
) -> None:
    """Plug split-payout deposits and enforce the cluster zero-net invariant.

    1. Every non-remainder deposit touching a split sales day gets a clearing
       plug forcing it to match its settlement event(s). Remainder deposits
       already carry theirs by construction.
    2. A deposit with a non-zero residual whose sales dates lie within
       SPLIT_ADJACENCY_DAYS of a cluster is absorbed (residual → clearing
       line), transitively.
    3. Each cluster's clearing lines must net to exactly 0.00 — a non-zero
       residual means the money genuinely doesn't balance (bad or missing
       inputs, or a range boundary cut a cluster) and is a hard fail.

    Deposits outside clusters are untouched and keep the strict per-deposit
    invariant.
    """
    clusters: list[set[date]] = []

    def _near(sd: date, cluster: set[date]) -> bool:
        return any(abs((sd - d).days) <= SPLIT_ADJACENCY_DAYS for d in cluster)

    for sd in sorted(split_sales_dates):
        for c in clusters:
            if _near(sd, c):
                c.add(sd)
                break
        else:
            clusters.append({sd})

    for dep in all_deposits:
        if dep.split_remainder:
            continue
        if any(d in split_sales_dates for d in dep.sales_dates):
            add_clearing_line(dep, mapping)
            for c in clusters:
                if any(d in c for d in dep.sales_dates):
                    c.update(dep.sales_dates)
                    break

    changed = True
    while changed:
        changed = False
        for dep in all_deposits:
            if dep.split_remainder or dep.unreconciled_diff is None:
                continue
            for c in clusters:
                if any(_near(sd, c) for sd in dep.sales_dates):
                    add_clearing_line(dep, mapping)
                    c.update(dep.sales_dates)
                    changed = True
                    break

    merged: list[set[date]] = []
    for c in clusters:
        for m in merged:
            if any(_near(d, m) for d in c):
                m.update(c)
                break
        else:
            merged.append(c)

    for cluster in merged:
        clearing_total = Decimal("0")
        involved: list[str] = []
        for dep in all_deposits:
            if not any(d in cluster for d in dep.sales_dates):
                continue
            dep_clearing = [
                li.amount for li in dep.line_items if li.category == CLEARING_CATEGORY
            ]
            clearing_total += sum(dep_clearing, Decimal("0"))
            kind = "remainder" if dep.split_remainder else "deposit"
            involved.append(
                f"  - {kind} settled {dep.settle_date} "
                f"(sales {', '.join(d.isoformat() for d in dep.sales_dates)}) "
                f"payout {dep.total_payouts} clearing "
                f"{', '.join(f'{a:+.2f}' for a in dep_clearing) or 'none'}"
            )
        if clearing_total != Decimal("0.00"):
            days = ", ".join(d.isoformat() for d in sorted(cluster))
            raise RuntimeError(
                f"Split-payout cluster [{days}] does not net to zero — "
                f"clearing residual {clearing_total:+.2f}. Check the cluster's "
                f"Sales Summary zips and payout events, or widen --from/--to "
                f"if the range boundary cut the cluster.\n" + "\n".join(involved)
            )


@dataclass
class PreviewResult:
    deposits: list[Deposit]
    pending_settlement: list[PayoutRow]   # rows Toast hasn't settled yet
    missing_sales_summary: list[tuple[date, list[date]]]  # (settle_date, missing-sales-dates)

    @property
    def has_problems(self) -> bool:
        return (
            any(d.has_problems for d in self.deposits)
            or bool(self.pending_settlement)
            or bool(self.missing_sales_summary)
        )


def collect(
    mapping: Mapping,
    inputs_dir: Path = INPUTS_DIR,
    from_date: date | None = None,
    to_date: date | None = None,
    resolver: BankDateResolver | None = None,
) -> PreviewResult:
    """Scan inputs_dir; produce one Deposit per Mercury settle date, filtering
    by the resolved bank-credit date (Mercury `postedAt`) with fallback to
    Toast's `Settled date`.

    Two-stage:
      1. Wide load: build every Deposit from `inputs_dir` (no early filter).
      2. Resolve each Deposit's `bank_credit_date` via `BankDateResolver`, then
         filter to Deposits whose effective date (bank_credit_date or
         settle_date) is in `[from_date, to_date]`.

    Hard fails:
      - Defensive: a built Deposit reaches the filter with both
        `bank_credit_date is None` AND `settle_date is None` → `RuntimeError`
        naming the offending payout(s).
      - Input-completeness: Mercury shows a TOAST-descripted credit in
        `[from_date, to_date]` that no filtered Deposit accounts for →
        `RuntimeError` naming each unmatched credit. NoOp path skips this
        check (no bank-credit data to compare against).

    Aggregates PayoutRows sharing a settle_date into a single Deposit, fetching
    each contributing row's DailySales. If any contributing row's Sales Summary
    zip is missing, the entire Deposit is omitted with a warning naming each
    missing sales date.
    """
    rows = load_from_inputs(inputs_dir)
    pending: list[PayoutRow] = []
    settled: list[PayoutRow] = []

    for row in rows:
        if row.settle_date is None:
            pending.append(row)
        else:
            settled.append(row)

    # Split-payout designation: a sales day with >1 settlement events keeps
    # its full line items on the largest event ("primary"); the others become
    # clearing-only remainder deposits so each Mercury credit gets a match.
    events_by_sales: dict[date, list[PayoutRow]] = defaultdict(list)
    for row in settled:
        events_by_sales[row.sales_date].append(row)

    split_sales_dates: set[date] = set()
    remainder_ids: set[int] = set()
    remainder_rows: list[PayoutRow] = []
    for sales_date, events in events_by_sales.items():
        if len(events) < 2:
            continue
        split_sales_dates.add(sales_date)
        events_ranked = sorted(events, key=lambda r: (-r.payouts, r.settle_date))
        for r in events_ranked[1:]:
            remainder_ids.add(id(r))
            remainder_rows.append(r)

    # A single settlement event whose Toast-reported sales period spans more
    # than one sales day also seeds a cluster (live case: the payout settled
    # 2026-03-08 covered sales 03/06 -> 03/07, contaminating both neighbors
    # without any day having two events). Same absorption + zero-net rules.
    for row in settled:
        if row.sales_period_end and row.sales_period_end != row.sales_date:
            split_sales_dates.add(row.sales_date)

    by_settle: dict[date, list[PayoutRow]] = defaultdict(list)
    for row in settled:
        if id(row) not in remainder_ids:
            by_settle[row.settle_date].append(row)

    all_deposits: list[Deposit] = []
    missing: list[tuple[date, list[date]]] = []

    for settle_date in sorted(by_settle):
        group_rows = sorted(by_settle[settle_date], key=lambda r: r.sales_date)
        dailies: list[DailySales] = []
        missing_sales_dates: list[date] = []
        for row in group_rows:
            d = load_for_date(row.sales_date, inputs_dir)
            if d is None:
                missing_sales_dates.append(row.sales_date)
            else:
                dailies.append(d)

        if missing_sales_dates:
            missing.append((settle_date, missing_sales_dates))
            continue

        all_deposits.append(build_deposit(group_rows, dailies, mapping))

    for row in remainder_rows:
        all_deposits.append(build_remainder_deposit(row, mapping))

    if split_sales_dates:
        _resolve_split_clusters(all_deposits, split_sales_dates, mapping)

    if resolver is None:
        resolver = select_bank_date_resolver()

    for deposit in all_deposits:
        deposit.bank_credit_date = resolver.resolve(deposit)

    in_range: list[Deposit] = []
    for deposit in all_deposits:
        effective = deposit.bank_credit_date or deposit.settle_date
        if effective is None:
            first_row = deposit.payout_rows[0] if deposit.payout_rows else None
            offender = (
                f"sales_date={first_row.sales_date} amount={deposit.total_payouts}"
                if first_row
                else f"amount={deposit.total_payouts}"
            )
            raise RuntimeError(
                f"Cannot place Deposit on the bank calendar — both "
                f"bank_credit_date and settle_date are None. Payout: {offender}."
            )
        if from_date and effective < from_date:
            continue
        if to_date and effective > to_date:
            continue
        in_range.append(deposit)

    if from_date is not None and to_date is not None:
        resolver.check_no_unmatched_toast_credits(from_date, to_date, in_range)

    return PreviewResult(
        deposits=in_range,
        pending_settlement=pending,
        missing_sales_summary=missing,
    )


def format_deposit(deposit: Deposit) -> str:
    sales_str = ", ".join(d.isoformat() for d in deposit.sales_dates)
    if deposit.split_remainder:
        sales_str = f"split of {sales_str}"
    bank_suffix = ""
    if (
        deposit.bank_credit_date is not None
        and deposit.bank_credit_date != deposit.settle_date
    ):
        bank_suffix = f" (bank-credit {deposit.bank_credit_date}) "
    title = (
        f"=== {deposit.settle_date}  ${deposit.total_payouts:>9}  "
        f"(sales {sales_str}){bank_suffix} ==="
    )
    lines = [title]

    for li in deposit.line_items:
        amount_str = f"{li.amount:+.2f}"
        lines.append(f"   {li.account_code:<6} {li.category:<22} {amount_str:>10}")

    sum_str = f"{deposit.signed_sum:+.2f}"
    width = 10
    lines.append(" " * (3 + 6 + 1 + 22 + 1) + "-" * width)
    suffix = (
        "  ✓"
        if deposit.unreconciled_diff is None
        else f"  UNRECONCILED diff={deposit.unreconciled_diff:+.2f}"
    )
    lines.append(" " * (3 + 6 + 1 + 22 + 1) + f"{sum_str:>{width}}{suffix}")

    if deposit.unmapped:
        lines.append("   UNMAPPED:")
        for cat, amt in deposit.unmapped:
            lines.append(f"     - {cat}: {amt}")

    return "\n".join(lines)


def format_summary(result: PreviewResult, from_date: date | None, to_date: date | None) -> str:
    parts = [
        f"Previewed {len(result.deposits)} deposit(s)"
        + (f" from {from_date.isoformat()}" if from_date else "")
        + (f" to {to_date.isoformat()}" if to_date else "")
        + "."
    ]
    bad = sum(1 for d in result.deposits if d.has_problems)
    if bad:
        parts.append(f"{bad} deposit(s) have unmapped or unreconciled lines.")
    if result.pending_settlement:
        parts.append(
            f"{len(result.pending_settlement)} payout(s) PENDING SETTLEMENT (skipped): "
            + ", ".join(f"{r.sales_date} (${r.payouts})" for r in result.pending_settlement)
        )
    if result.missing_sales_summary:
        parts.append(
            f"{len(result.missing_sales_summary)} deposit(s) MISSING SALES SUMMARY (skipped):"
        )
        for settle_date, missing_dates in result.missing_sales_summary:
            md_str = ", ".join(d.isoformat() for d in missing_dates)
            parts.append(f"  - {settle_date}: missing zip(s) for {md_str}")
    return "\n".join(parts)
