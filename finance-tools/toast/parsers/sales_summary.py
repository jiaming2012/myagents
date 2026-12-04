"""Parse a Toast Sales Summary daily zip into a DailySales record.

A Sales Summary zip is named `SalesSummary_YYYY-MM-DD_YYYY-MM-DD.zip` and
contains ~21 CSVs; we read five of them:

  Net sales summary.csv     → gross_sales, sales_discounts
  Revenue summary.csv       → tax_amount, paid_in_total
  Payments summary.csv      → cash_payments (the Cash row, Amount column),
                              deposit_sales_collected (the Deposit Sales
                              Collected row, Total column),
                              other_tenders_total (the Other aggregate row,
                              Total column — third-party-settled tenders)
  Tip summary.csv           → tips_collected, tips_withheld, tips_after_withholding
  Unpaid orders summary.csv → unpaid_amount (signed; may be absent in old zips)
"""
import csv
import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from toast.models import DailySales


def _zip_name_for(sales_date: date) -> str:
    s = sales_date.isoformat()
    return f"SalesSummary_{s}_{s}.zip"


def _read_csv_rows(
    zf: zipfile.ZipFile, filename: str, *, optional: bool = False
) -> list[dict]:
    """Read a CSV from inside a zip into a list of dicts. Empty file → [].

    With optional=True, a file missing from the zip also → [] (older Toast
    exports don't ship every CSV).
    """
    try:
        with zf.open(filename) as raw:
            text = raw.read().decode("utf-8-sig")
    except KeyError:
        if optional:
            return []
        raise
    if not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)


def _dec(s: str | None) -> Decimal:
    return Decimal(s) if s and s.strip() else Decimal("0")


def find_zip(sales_date: date, inputs_dir: Path) -> Path | None:
    """Return the Sales Summary zip path for a sales date, or None if missing."""
    candidate = inputs_dir / _zip_name_for(sales_date)
    return candidate if candidate.exists() else None


def parse_zip(zip_path: Path, sales_date: date) -> DailySales:
    """Extract the relevant CSVs from a Sales Summary zip into a DailySales."""
    with zipfile.ZipFile(zip_path) as zf:
        net_rows = _read_csv_rows(zf, "Net sales summary.csv")
        rev_rows = _read_csv_rows(zf, "Revenue summary.csv")
        pay_rows = _read_csv_rows(zf, "Payments summary.csv")
        tip_rows = _read_csv_rows(zf, "Tip summary.csv")
        unpaid_rows = _read_csv_rows(zf, "Unpaid orders summary.csv", optional=True)

    net = net_rows[0] if net_rows else {}
    rev = rev_rows[0] if rev_rows else {}
    tip = tip_rows[0] if tip_rows else {}
    unpaid = unpaid_rows[0] if unpaid_rows else {}

    cash_payments = Decimal("0")
    deposit_sales_collected = Decimal("0")
    other_tenders_total = Decimal("0")
    for row in pay_rows:
        if row.get("Payment type") == "Cash" and not row.get("Payment sub type"):
            cash_payments = _dec(row.get("Amount"))
        elif row.get("Payment type") == "Deposit Sales Collected":
            deposit_sales_collected = _dec(row.get("Total"))
        elif row.get("Payment type") == "Other" and not row.get("Payment sub type"):
            # Aggregate row only — per-partner sub-type rows (Grubhub, ...)
            # repeat the same amounts and would double-count.
            other_tenders_total = _dec(row.get("Total"))

    tips_collected = _dec(tip.get("Tips collected"))
    tips_withheld = _dec(tip.get("Tips withheld"))
    if "Tips after withholding" in tip:
        tips_after = _dec(tip.get("Tips after withholding"))
    else:
        # Header variant on low-volume days (live case: 2026-03-05, one txn):
        # `Tips collected,Tips refunded,Total tips` — no withholding columns.
        # The payout still includes the tip money, so derive the distributed
        # amount instead of silently dropping it (it cost the Mar 5-7 cluster
        # a -2.40 residual before this fallback).
        tips_after = tips_collected - tips_withheld

    return DailySales(
        sales_date=sales_date,
        gross_sales=_dec(net.get("Gross sales")),
        sales_discounts=_dec(net.get("Sales discounts")),
        tax_amount=_dec(rev.get("Tax amount")),
        tips_collected=tips_collected,
        tips_withheld=tips_withheld,
        tips_after_withholding=tips_after,
        cash_payments=cash_payments,
        unpaid_amount=_dec(unpaid.get("Unpaid amount")),
        paid_in_total=_dec(rev.get("Paid in total")),
        deposit_sales_collected=deposit_sales_collected,
        other_tenders_total=other_tenders_total,
    )


def load_for_date(sales_date: date, inputs_dir: Path) -> DailySales | None:
    """Find and parse the Sales Summary zip for a sales date. None if missing."""
    zip_path = find_zip(sales_date, inputs_dir)
    if zip_path is None:
        return None
    return parse_zip(zip_path, sales_date)
