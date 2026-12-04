"""Parse Toast Payout overview files into PayoutRow records.

Accepts two interchangeable Toast export shapes (per design decision 9):

  ORIGINAL  — Plain CSV from Toast's "Payout overview" report. One row per
              sales date. Identifying columns include `Sales date` (single),
              `Settled date(s)` (bracketed list), `Payouts` (plural).

  BY_PAYOUT — Zip (`PayoutOverviewByPayout_*.zip`) containing one CSV from
              Toast's "Payout overview (By payout)" report. One row per Toast
              settlement event. Identifying columns include `Sales period
              start`/`end` (timestamps), single `Settled date`, `Payout`
              (singular). Required for historical backfills — Toast does not
              allow re-exporting older periods in the original format.

Format detection is by CSV header inspection, not by filename. Files are
scanned via two globs; each file is classified by reading its header row.
By-payout rows sharing a derived sales_date are aggregated (numeric columns
summed, settled dates concatenated) so downstream code sees the same
PayoutRow shape regardless of source format.
"""
import csv
import io
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from toast.models import PayoutRow

PAYOUT_OVERVIEW_CSV_GLOB = "Payout overview*.csv"
PAYOUT_OVERVIEW_ZIP_GLOB = "PayoutOverviewByPayout_*.zip"

_ORIGINAL_REQUIRED = {"Sales date", "Settled date(s)", "Payouts"}
_BY_PAYOUT_REQUIRED = {"Sales period start", "Settled date", "Payout"}

_SETTLED_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")


class PayoutOverviewError(Exception):
    """Raised when a Payout overview file cannot be parsed."""


def _parse_us_date(s: str) -> date:
    return datetime.strptime(s.strip(), "%m/%d/%Y").date()


def _parse_us_timestamp_date(s: str) -> date:
    return datetime.strptime(s.strip(), "%m/%d/%Y %H:%M:%S").date()


def _parse_settled_dates(cell: str) -> list[date]:
    """Parse the ORIGINAL-format `Settled date(s)` cell.

    Toast emits a bracketed list: `[02/13/2026]` or `[02/15/2026, 02/16/2026]`.
    Empty, `[]`, or absent value means the payout has not settled yet.
    """
    if not cell:
        return []
    return [_parse_us_date(m.group(0)) for m in _SETTLED_DATE_RE.finditer(cell)]


def _classify_header(
    fieldnames: list[str] | None,
    source_label: str,
) -> Literal["ORIGINAL", "BY_PAYOUT"]:
    cols = set(fieldnames or [])
    if _ORIGINAL_REQUIRED.issubset(cols):
        return "ORIGINAL"
    if _BY_PAYOUT_REQUIRED.issubset(cols):
        return "BY_PAYOUT"
    raise PayoutOverviewError(
        f"{source_label}: header does not match either Payout overview format.\n"
        f"  observed columns: {sorted(cols)}\n"
        f"  ORIGINAL  requires superset of: {sorted(_ORIGINAL_REQUIRED)}\n"
        f"  BY_PAYOUT requires superset of: {sorted(_BY_PAYOUT_REQUIRED)}"
    )


def _parse_original_row(row: dict) -> PayoutRow:
    return PayoutRow(
        sales_date=_parse_us_date(row["Sales date"]),
        location=row["Location"],
        n_txns=int(row["# Txns"]) if row["# Txns"] else 0,
        payments=Decimal(row["Payments"] or "0"),
        refunds=Decimal(row["Refunds"] or "0"),
        chargebacks=Decimal(row["Chargebacks"] or "0"),
        fees=Decimal(row["Fees"] or "0"),
        withholdings=Decimal(row["Withholdings"] or "0"),
        settled_dates=_parse_settled_dates(row.get("Settled date(s)", "")),
        external=Decimal(row["External"] or "0"),
        payouts=Decimal(row["Payouts"] or "0"),
    )


def _by_payout_location(row: dict) -> str:
    """Combine `Name` and `Location` columns to mirror the original format's joined shape."""
    name = (row.get("Name") or "").strip()
    loc = (row.get("Location") or "").strip()
    if name and loc:
        return f"{name}-{loc}"
    return name or loc


def _parse_by_payout_row(row: dict) -> PayoutRow:
    """Parse one by-payout CSV row. Multiple rows may share a sales_date;
    aggregation happens in `_aggregate_by_payout`."""
    sales_dt = _parse_us_timestamp_date(row["Sales period start"])
    period_end_raw = (row.get("Sales period end") or "").strip()
    period_end = _parse_us_timestamp_date(period_end_raw) if period_end_raw else None
    settled = (row.get("Settled date") or "").strip()
    settled_dates = [_parse_us_date(settled)] if settled else []
    return PayoutRow(
        sales_date=sales_dt,
        sales_period_end=period_end,
        location=_by_payout_location(row),
        n_txns=int(row["# Txns"]) if row["# Txns"] else 0,
        payments=Decimal(row["Payments"] or "0"),
        refunds=Decimal(row["Refunds"] or "0"),
        chargebacks=Decimal(row["Chargebacks"] or "0"),
        fees=Decimal(row["Fees"] or "0"),
        withholdings=Decimal(row["Withholdings"] or "0"),
        settled_dates=settled_dates,
        external=Decimal(row["External"] or "0"),
        payouts=Decimal(row["Payout"] or "0"),  # NB: singular in by-payout
    )


def _aggregate_by_payout(rows: list[PayoutRow]) -> list[PayoutRow]:
    """Merge by-payout rows that share BOTH sales_date AND settled date.

    Rows sharing a sales_date but settling on different dates are distinct
    settlement events (split payouts — one Mercury credit each) and must
    survive as separate PayoutRows so each can match its own bank credit.
    """
    by_key: dict[tuple[date, date | None], PayoutRow] = {}
    for r in rows:
        key = (r.sales_date, r.settle_date)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = r
            continue
        existing.n_txns += r.n_txns
        existing.payments += r.payments
        existing.refunds += r.refunds
        existing.chargebacks += r.chargebacks
        existing.fees += r.fees
        existing.withholdings += r.withholdings
        existing.external += r.external
        existing.payouts += r.payouts
        existing.settled_dates.extend(r.settled_dates)
        if r.sales_period_end and (
            existing.sales_period_end is None
            or r.sales_period_end > existing.sales_period_end
        ):
            existing.sales_period_end = r.sales_period_end
    return list(by_key.values())


def _parse_stream(reader: csv.DictReader, source_label: str) -> list[PayoutRow]:
    shape = _classify_header(reader.fieldnames, source_label)
    if shape == "ORIGINAL":
        return [_parse_original_row(row) for row in reader if row.get("Sales date")]
    raw_rows = [
        _parse_by_payout_row(row)
        for row in reader
        if row.get("Sales period start")
    ]
    return _aggregate_by_payout(raw_rows)


def parse_file(path: Path) -> list[PayoutRow]:
    """Parse one Payout overview CSV. Auto-detects ORIGINAL or BY_PAYOUT shape."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return _parse_stream(reader, str(path))


def parse_zip(path: Path) -> list[PayoutRow]:
    """Parse a Payout overview zip. Asserts the zip contains exactly one CSV."""
    with zipfile.ZipFile(path) as zf:
        csvs = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if len(csvs) != 1:
            raise PayoutOverviewError(
                f"{path}: expected exactly one CSV inside zip, found {len(csvs)}: {csvs}"
            )
        with zf.open(csvs[0]) as raw:
            text = raw.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return _parse_stream(reader, f"{path}:{csvs[0]}")


def load_from_inputs(inputs_dir: Path) -> list[PayoutRow]:
    """Load and dedupe every Payout overview file in inputs_dir.

    Scans both `Payout overview*.csv` and `PayoutOverviewByPayout_*.zip`. On
    overlap (same (sales date, settled date) pair in multiple files, regardless
    of format), the row from the file with the most recent mtime wins. Keying
    on the pair — not the sales date alone — keeps split-payout settlement
    events alive and makes overlapping exports safe: an overlap can only
    replace an event with the same event. Returns rows sorted by sales_date.
    """
    csv_files = list(inputs_dir.glob(PAYOUT_OVERVIEW_CSV_GLOB))
    zip_files = list(inputs_dir.glob(PAYOUT_OVERVIEW_ZIP_GLOB))
    all_files = sorted(csv_files + zip_files, key=lambda p: p.stat().st_mtime)

    by_key: dict[tuple[date, date | None], PayoutRow] = {}
    for f in all_files:
        rows = parse_zip(f) if f.suffix.lower() == ".zip" else parse_file(f)
        for row in rows:
            by_key[(row.sales_date, row.settle_date)] = row  # newer mtime overwrites
    return sorted(by_key.values(), key=lambda r: (r.sales_date, r.settle_date or r.sales_date))
