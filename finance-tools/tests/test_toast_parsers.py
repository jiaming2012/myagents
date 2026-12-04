"""Unit tests for Toast file parsers."""
import io
import time
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from toast.parsers.payout_overview import (
    PayoutOverviewError,
    _parse_settled_dates,
    load_from_inputs,
    parse_file,
    parse_zip as parse_payout_zip,
)
from toast.parsers.sales_summary import find_zip, parse_zip


# ---------- Settled date(s) parsing ----------

class TestSettledDates:
    def test_single_date(self):
        assert _parse_settled_dates("[02/13/2026]") == [date(2026, 2, 13)]

    def test_multiple_dates(self):
        assert _parse_settled_dates("[02/15/2026, 02/16/2026]") == [
            date(2026, 2, 15),
            date(2026, 2, 16),
        ]

    def test_empty_string(self):
        assert _parse_settled_dates("") == []

    def test_empty_brackets(self):
        assert _parse_settled_dates("[]") == []


# ---------- Payout overview CSV ----------

PAYOUT_CSV_HEADER = (
    'Sales date,Location,"# Txns",Payments,Refunds,Chargebacks,Fees,'
    "Withholdings,Settled date(s),External,Payouts\n"
)


def _write_payout_csv(path: Path, rows: list[str]) -> None:
    path.write_text(PAYOUT_CSV_HEADER + "\n".join(rows) + "\n")


class TestPayoutOverviewParser:
    def test_single_row(self, tmp_path: Path):
        f = tmp_path / "Payout overview.csv"
        _write_payout_csv(f, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22"])
        rows = parse_file(f)
        assert len(rows) == 1
        r = rows[0]
        assert r.sales_date == date(2026, 2, 28)
        assert r.payouts == Decimal("613.22")
        assert r.fees == Decimal("24.30")
        assert r.settle_date == date(2026, 3, 2)

    def test_skips_blank_rows(self, tmp_path: Path):
        f = tmp_path / "Payout overview.csv"
        _write_payout_csv(
            f,
            [
                "02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22",
                ",,,,,,,,,,",
                "",
            ],
        )
        rows = parse_file(f)
        assert len(rows) == 1

    def test_unsettled_row(self, tmp_path: Path):
        f = tmp_path / "Payout overview.csv"
        _write_payout_csv(f, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,,0,613.22"])
        rows = parse_file(f)
        assert rows[0].settled_dates == []
        assert rows[0].settle_date is None

    def test_multi_settled_dates_picks_latest(self, tmp_path: Path):
        f = tmp_path / "Payout overview.csv"
        _write_payout_csv(
            f, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,\"[03/02/2026, 03/03/2026]\",0,613.22"]
        )
        rows = parse_file(f)
        assert rows[0].settled_dates == [date(2026, 3, 2), date(2026, 3, 3)]
        assert rows[0].settle_date == date(2026, 3, 3)

    def test_dedup_across_files_newer_mtime_wins(self, tmp_path: Path):
        a = tmp_path / "Payout overview.csv"
        b = tmp_path / "Payout overview (1).csv"
        # Same sales date, different payout amounts.
        _write_payout_csv(a, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,500.00"])
        time.sleep(0.01)  # ensure b is strictly newer
        _write_payout_csv(b, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22"])

        rows = load_from_inputs(tmp_path)
        assert len(rows) == 1
        assert rows[0].payouts == Decimal("613.22")  # b won

    def test_union_non_overlapping_files(self, tmp_path: Path):
        a = tmp_path / "Payout overview.csv"
        b = tmp_path / "Payout overview (1).csv"
        _write_payout_csv(a, ["02/27/2026,Loc,6,170.76,0,0,6.69,0,[03/01/2026],0,164.07"])
        _write_payout_csv(b, ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22"])

        rows = load_from_inputs(tmp_path)
        assert [r.sales_date for r in rows] == [date(2026, 2, 27), date(2026, 2, 28)]


# ---------- Sales Summary zip ----------

def _make_sales_summary_zip(
    tmp_path: Path,
    sales_date: date,
    *,
    unpaid_csv: str | None = None,
    paid_in_total: str | None = None,
    deposit_sales_collected: str | None = None,
) -> Path:
    """Synthesize a minimal Sales Summary zip with the CSVs we read.

    Defaults reproduce the pre-2026-07 export shape: no `Unpaid orders
    summary.csv`, no `Paid in total` column, no `Deposit Sales Collected`
    row — so tests built on the defaults also lock in the tolerant-default
    parse paths.
    """
    name = f"SalesSummary_{sales_date.isoformat()}_{sales_date.isoformat()}.zip"
    path = tmp_path / name
    if paid_in_total is None:
        revenue_csv = (
            "Net sales,Gratuity,Tax amount,Fundraising Contributions,Tips,Total\n"
            "653.0,0,38.92,,26.16,718.08\n"
        )
    else:
        revenue_csv = (
            "Net sales,Gratuity,Tax amount,Fundraising Contributions,Tips,"
            "Paid in total,Total\n"
            f"653.0,0,38.92,,26.16,{paid_in_total},718.08\n"
        )
    payments_csv = (
        "Payment type,Payment sub type,Count,Amount,Tips,Grat,Tax amount,Refunds,Tip refunds,Legacy tips,Total\n"
        "Cash,,4,80.56,0.0,0.0,4.56,0.0,0.0,0.00,80.56\n"
        "Credit/debit,,18,611.36,26.16,0.0,34.36,0.0,0.0,26.16,637.52\n"
        "Credit/debit,VISA,16,566.29,23.31,0.0,32.04,0.0,0.0,23.31,589.60\n"
    )
    if deposit_sales_collected is not None:
        # Live 2026-08-13 shape: a Subtotal row precedes the deposit row,
        # and the deposit row carries only the Total column.
        payments_csv += (
            "Subtotal,,22,691.92,26.16,0.0,38.92,0.0,0.0,26.16,718.08\n"
            f"Deposit Sales Collected,,,,,,,,,,{deposit_sales_collected}\n"
        )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "Net sales summary.csv",
            "Gross sales,Sales discounts,Sales refunds,Net sales\n"
            "657.72,-4.72,0.0,653.0\n",
        )
        zf.writestr("Revenue summary.csv", revenue_csv)
        zf.writestr("Payments summary.csv", payments_csv)
        zf.writestr(
            "Tip summary.csv",
            "Tips collected,Tips refunded,Total tips,Tips withheld,Tips after withholding\n"
            "26.16,0.0,26.16,-0.78,25.38\n",
        )
        if unpaid_csv is not None:
            zf.writestr("Unpaid orders summary.csv", unpaid_csv)
    return path


class TestSalesSummaryParser:
    def test_parses_feb_28_fields(self, tmp_path: Path):
        # The values here reconcile to the historical QB $613.22 Feb 28 deposit.
        sales_date = date(2026, 2, 28)
        zp = _make_sales_summary_zip(tmp_path, sales_date)
        ds = parse_zip(zp, sales_date)

        assert ds.gross_sales == Decimal("657.72")
        assert ds.sales_discounts == Decimal("-4.72")
        assert ds.tax_amount == Decimal("38.92")
        assert ds.tips_collected == Decimal("26.16")
        assert ds.tips_withheld == Decimal("-0.78")
        assert ds.tips_after_withholding == Decimal("25.38")
        assert ds.cash_payments == Decimal("80.56")

    def test_find_zip_present(self, tmp_path: Path):
        sales_date = date(2026, 2, 28)
        _make_sales_summary_zip(tmp_path, sales_date)
        assert find_zip(sales_date, tmp_path) is not None

    def test_find_zip_missing(self, tmp_path: Path):
        assert find_zip(date(2026, 2, 28), tmp_path) is None

    def test_cash_payments_skips_subtype_rows(self, tmp_path: Path):
        # The 'Credit/debit,VISA' row also has an Amount but should be ignored;
        # only the top-level 'Cash,' row counts.
        sales_date = date(2026, 2, 28)
        zp = _make_sales_summary_zip(tmp_path, sales_date)
        ds = parse_zip(zp, sales_date)
        assert ds.cash_payments == Decimal("80.56")


class TestSalesSummaryUnpaidAndDepositFields:
    """Unpaid orders + customer-deposit fields (add-unpaid-and-deposit-line-items)."""

    SALES_DATE = date(2026, 9, 5)

    def test_unpaid_positive(self, tmp_path: Path):
        # Live case sales 2026-09-05: an order rang up but was not paid.
        zp = _make_sales_summary_zip(
            tmp_path, self.SALES_DATE, unpaid_csv="Unpaid amount\n25.71\n"
        )
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.unpaid_amount == Decimal("25.71")

    def test_unpaid_negative_settlement_day(self, tmp_path: Path):
        # Live case sales 2026-07-10: a prior day's unpaid order settled.
        zp = _make_sales_summary_zip(
            tmp_path, self.SALES_DATE, unpaid_csv="Unpaid amount\n-23.32\n"
        )
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.unpaid_amount == Decimal("-23.32")

    def test_unpaid_header_only(self, tmp_path: Path):
        zp = _make_sales_summary_zip(
            tmp_path, self.SALES_DATE, unpaid_csv="Unpaid amount\n"
        )
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.unpaid_amount == Decimal("0.00")

    def test_unpaid_file_absent(self, tmp_path: Path):
        # Historical zips don't ship the CSV at all.
        zp = _make_sales_summary_zip(tmp_path, self.SALES_DATE)
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.unpaid_amount == Decimal("0.00")

    def test_paid_in_present(self, tmp_path: Path):
        # Live case sales 2026-08-23: a catering deposit collected for a
        # future event lands in Revenue summary's "Paid in total".
        zp = _make_sales_summary_zip(
            tmp_path, self.SALES_DATE, paid_in_total="20.15"
        )
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.paid_in_total == Decimal("20.15")

    def test_paid_in_column_absent(self, tmp_path: Path):
        zp = _make_sales_summary_zip(tmp_path, self.SALES_DATE)
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.paid_in_total == Decimal("0.00")

    def test_deposit_sales_collected_row_present(self, tmp_path: Path):
        # Live case sales 2026-08-13: the deposit row rides below a Subtotal
        # row; the Cash-row read must be unaffected by either.
        zp = _make_sales_summary_zip(
            tmp_path, self.SALES_DATE, deposit_sales_collected="20.15"
        )
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.deposit_sales_collected == Decimal("20.15")
        assert ds.cash_payments == Decimal("80.56")

    def test_deposit_sales_collected_row_absent(self, tmp_path: Path):
        zp = _make_sales_summary_zip(tmp_path, self.SALES_DATE)
        ds = parse_zip(zp, self.SALES_DATE)
        assert ds.deposit_sales_collected == Decimal("0.00")


# ---------- Payout overview (By payout) ----------

BY_PAYOUT_HEADER = (
    "Settled date,Name,Location,Type,Sales period start,Sales period end,"
    '"# Txns",Payments,Refunds,Fees,Withholdings,Chargebacks,External,Payout,Status\n'
)


def _by_payout_row(
    settled: str,
    sales_start: str,
    sales_end: str,
    payments: str = "314.17",
    fees: str = "11.85",
    payout: str = "302.32",
    n_txns: str = "8",
) -> str:
    """Construct one by-payout CSV row matching Toast's December export shape."""
    return (
        f"{settled},¡YumYums Smokin' Grille!,Forrestville Plaza,PAYOUT,"
        f"{sales_start},{sales_end},{n_txns},{payments},0.0,{fees},0.0,0.0,0.0,{payout},SENT"
    )


def _write_by_payout_zip(tmp_path: Path, name: str, rows: list[str]) -> Path:
    """Create `<tmp>/<name>` containing a `Payout overview (By payout).csv`."""
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "Payout overview (By payout).csv",
            BY_PAYOUT_HEADER + "\n".join(rows) + "\n",
        )
    return path


class TestByPayoutFormat:
    def test_parses_a_by_payout_zip(self, tmp_path: Path):
        zp = _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-27_2025-12-30.zip",
            [
                _by_payout_row(
                    settled="12/30/2025",
                    sales_start="12/28/2025 17:22:52",
                    sales_end="12/28/2025 20:54:57",
                ),
                _by_payout_row(
                    settled="12/29/2025",
                    sales_start="12/27/2025 17:12:17",
                    sales_end="12/27/2025 23:46:51",
                    payments="225.18",
                    fees="8.54",
                    payout="216.64",
                    n_txns="6",
                ),
            ],
        )
        rows = parse_payout_zip(zp)
        rows.sort(key=lambda r: r.sales_date)

        assert [r.sales_date for r in rows] == [date(2025, 12, 27), date(2025, 12, 28)]
        assert rows[0].payouts == Decimal("216.64")
        assert rows[0].settled_dates == [date(2025, 12, 29)]
        assert rows[0].settle_date == date(2025, 12, 29)
        assert rows[1].payouts == Decimal("302.32")
        assert rows[1].fees == Decimal("11.85")
        assert rows[1].location == "¡YumYums Smokin' Grille!-Forrestville Plaza"

    def test_split_settlement_events_survive_aggregation(self, tmp_path: Path):
        # Toast occasionally splits one sales day across settlement events
        # (split payout — one Mercury credit each). Rows settling on
        # DIFFERENT dates must survive as separate PayoutRows so each can
        # match its own bank credit (add-split-payout-deposits).
        zp = _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-15_2025-12-17.zip",
            [
                _by_payout_row(
                    settled="12/16/2025",
                    sales_start="12/15/2025 11:00:00",
                    sales_end="12/15/2025 14:30:00",
                    payments="100.00",
                    fees="4.00",
                    payout="96.00",
                    n_txns="3",
                ),
                _by_payout_row(
                    settled="12/17/2025",
                    sales_start="12/15/2025 18:00:00",
                    sales_end="12/15/2025 21:45:00",
                    payments="200.00",
                    fees="7.50",
                    payout="192.50",
                    n_txns="5",
                ),
            ],
        )
        rows = sorted(parse_payout_zip(zp), key=lambda r: r.settle_date)
        assert len(rows) == 2
        assert all(r.sales_date == date(2025, 12, 15) for r in rows)
        assert rows[0].settle_date == date(2025, 12, 16)
        assert rows[0].payouts == Decimal("96.00")
        assert rows[1].settle_date == date(2025, 12, 17)
        assert rows[1].payouts == Decimal("192.50")

    def test_fragments_sharing_sales_and_settle_date_still_merge(self, tmp_path: Path):
        # Two rows with the SAME sales date and SAME settled date are
        # fragments of one settlement — they still aggregate.
        zp = _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-15_2025-12-16.zip",
            [
                _by_payout_row(
                    settled="12/16/2025",
                    sales_start="12/15/2025 11:00:00",
                    sales_end="12/15/2025 14:30:00",
                    payments="100.00",
                    fees="4.00",
                    payout="96.00",
                    n_txns="3",
                ),
                _by_payout_row(
                    settled="12/16/2025",
                    sales_start="12/15/2025 18:00:00",
                    sales_end="12/15/2025 21:45:00",
                    payments="200.00",
                    fees="7.50",
                    payout="192.50",
                    n_txns="5",
                ),
            ],
        )
        rows = parse_payout_zip(zp)
        assert len(rows) == 1
        r = rows[0]
        assert r.sales_date == date(2025, 12, 15)
        assert r.payments == Decimal("300.00")
        assert r.payouts == Decimal("288.50")
        assert r.n_txns == 8
        assert r.settle_date == date(2025, 12, 16)

    def test_split_events_survive_cross_file_dedup(self, tmp_path: Path):
        # Two overlapping payout files both contain the same sales day, one
        # of them adding a second settlement event: dedup keys on the
        # (sales date, settled date) pair, so the shared event dedupes and
        # the split event survives.
        _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-15_2025-12-16.zip",
            [
                _by_payout_row(
                    settled="12/16/2025",
                    sales_start="12/15/2025 11:00:00",
                    sales_end="12/15/2025 14:30:00",
                    payments="100.00",
                    fees="4.00",
                    payout="96.00",
                ),
            ],
        )
        time.sleep(0.01)
        _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-15_2025-12-20.zip",
            [
                _by_payout_row(
                    settled="12/16/2025",
                    sales_start="12/15/2025 11:00:00",
                    sales_end="12/15/2025 14:30:00",
                    payments="100.00",
                    fees="4.00",
                    payout="96.00",
                ),
                _by_payout_row(
                    settled="12/19/2025",
                    sales_start="12/15/2025 20:00:00",
                    sales_end="12/15/2025 20:00:00",
                    payments="16.96",
                    fees="0.72",
                    payout="16.24",
                    n_txns="1",
                ),
            ],
        )
        rows = sorted(load_from_inputs(tmp_path), key=lambda r: r.settle_date)
        assert len(rows) == 2
        assert rows[0].payouts == Decimal("96.00")
        assert rows[1].payouts == Decimal("16.24")

    def test_unzipped_by_payout_csv_dropped_directly_works(self, tmp_path: Path):
        # Operator may unzip the file manually; parse_file should detect the
        # by-payout shape by header (not by being inside a zip).
        f = tmp_path / "Payout overview (By payout).csv"
        f.write_text(
            BY_PAYOUT_HEADER
            + _by_payout_row(
                settled="12/30/2025",
                sales_start="12/28/2025 17:22:52",
                sales_end="12/28/2025 20:54:57",
            )
            + "\n"
        )
        rows = parse_file(f)
        assert len(rows) == 1
        assert rows[0].sales_date == date(2025, 12, 28)
        assert rows[0].payouts == Decimal("302.32")

    def test_mixed_original_csv_and_by_payout_zip_in_same_inputs(self, tmp_path: Path):
        # Original CSV covers Feb 2026; by-payout zip covers Dec 2025. They
        # share zero sales dates → both contribute to the union.
        _write_payout_csv(
            tmp_path / "Payout overview.csv",
            ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22"],
        )
        _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-28_2025-12-30.zip",
            [
                _by_payout_row(
                    settled="12/30/2025",
                    sales_start="12/28/2025 17:22:52",
                    sales_end="12/28/2025 20:54:57",
                )
            ],
        )
        rows = load_from_inputs(tmp_path)
        assert [r.sales_date for r in rows] == [date(2025, 12, 28), date(2026, 2, 28)]
        assert rows[0].payouts == Decimal("302.32")
        assert rows[1].payouts == Decimal("613.22")

    def test_dedup_across_formats_newer_mtime_wins(self, tmp_path: Path):
        # Same sales date appears in an original CSV and a by-payout zip; the
        # newer-mtime file's amount wins, regardless of which format it is.
        _write_payout_csv(
            tmp_path / "Payout overview.csv",
            ["12/28/2025,Loc,18,500.00,0,0,15.00,0,[12/30/2025],0,485.00"],
        )
        time.sleep(0.01)
        _write_by_payout_zip(
            tmp_path,
            "PayoutOverviewByPayout_2025-12-28_2025-12-30.zip",
            [
                _by_payout_row(
                    settled="12/30/2025",
                    sales_start="12/28/2025 17:22:52",
                    sales_end="12/28/2025 20:54:57",
                )
            ],
        )
        rows = load_from_inputs(tmp_path)
        assert len(rows) == 1
        assert rows[0].payouts == Decimal("302.32")  # by-payout zip won (newer mtime)

    def test_unrecognized_header_raises(self, tmp_path: Path):
        bad = tmp_path / "Payout overview Garbage.csv"
        bad.write_text("col_a,col_b,col_c\n1,2,3\n")
        with pytest.raises(PayoutOverviewError, match="does not match either"):
            parse_file(bad)

    def test_zip_with_no_csv_raises(self, tmp_path: Path):
        zp = tmp_path / "PayoutOverviewByPayout_bogus.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("README.txt", "not a csv")
        with pytest.raises(PayoutOverviewError, match="expected exactly one CSV"):
            parse_payout_zip(zp)

    def test_zip_with_multiple_csvs_raises(self, tmp_path: Path):
        zp = tmp_path / "PayoutOverviewByPayout_two.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("a.csv", BY_PAYOUT_HEADER)
            zf.writestr("b.csv", BY_PAYOUT_HEADER)
        with pytest.raises(PayoutOverviewError, match="expected exactly one CSV"):
            parse_payout_zip(zp)


# ---------- extend-builder-third-party-tenders: parser additions ----------

def _tender_sales_zip(dir_: Path, sales_date: date, *, pay_lines: str,
                      tip_csv: str) -> Path:
    name = f"SalesSummary_{sales_date.isoformat()}_{sales_date.isoformat()}.zip"
    path = dir_ / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Net sales summary.csv",
                    "Gross sales,Sales discounts,Sales refunds,Net sales\n"
                    "158.24,0.0,0.0,158.24\n")
        zf.writestr("Revenue summary.csv",
                    "Net sales,Gratuity,Tax amount,Fundraising Contributions,Tips,Total\n"
                    "158.24,0,9.49,,0,0\n")
        zf.writestr(
            "Payments summary.csv",
            "Payment type,Payment sub type,Count,Amount,Tips,Grat,Tax amount,"
            "Refunds,Tip refunds,Legacy tips,Total\n" + pay_lines)
        zf.writestr("Tip summary.csv", tip_csv)
    return path


class TestOtherTenderParsing:
    def test_other_aggregate_row_parsed_subtype_rows_ignored(self, tmp_path: Path):
        # Live case 2026-02-15: the aggregate `Other` row and its Grubhub
        # sub-type detail row carry the same $31.80 — only the aggregate may
        # count, or the tender double-counts.
        path = _tender_sales_zip(
            tmp_path, date(2026, 2, 15),
            pay_lines=("Credit/debit,,7,135.93,9.60,0.0,7.69,0.0,0.0,9.60,145.53\n"
                       "Other,,1,31.8,0.0,0.0,1.8,0.0,0.0,0.00,31.80\n"
                       "Other,Grubhub,1,31.8,0.0,0.0,1.8,0.0,0.0,0.00,31.80\n"),
            tip_csv=("Tips collected,Tips refunded,Total tips,Tips withheld,"
                     "Tips after withholding\n9.60,0.0,9.60,0.29,9.31\n"))
        d = parse_zip(path, date(2026, 2, 15))
        assert d.other_tenders_total == Decimal("31.80")

    def test_no_other_row_defaults_to_zero(self, tmp_path: Path):
        path = _tender_sales_zip(
            tmp_path, date(2026, 2, 16),
            pay_lines="Cash,,2,10.00,0.0,0.0,0.0,0.0,0.0,0.00,10.00\n",
            tip_csv=("Tips collected,Tips refunded,Total tips,Tips withheld,"
                     "Tips after withholding\n0,0.0,0,0,0\n"))
        d = parse_zip(path, date(2026, 2, 16))
        assert d.other_tenders_total == Decimal("0")


class TestTipSummaryHeaderVariant:
    def test_variant_without_withholding_columns_derives_tips_after(self, tmp_path: Path):
        # Live case 2026-03-05 (one-transaction day): Tip summary header is
        # `Tips collected,Tips refunded,Total tips` — the withholding columns
        # are absent entirely. The $2.40 tip must not vanish from the build.
        path = _tender_sales_zip(
            tmp_path, date(2026, 3, 5),
            pay_lines="Cash,,0,0.0,0.0,0.0,0.0,0.0,0.0,0.00,0.00\n",
            tip_csv="Tips collected,Tips refunded,Total tips\n2.40,0.0,2.40\n")
        d = parse_zip(path, date(2026, 3, 5))
        assert d.tips_collected == Decimal("2.40")
        assert d.tips_withheld == Decimal("0")
        assert d.tips_after_withholding == Decimal("2.40")

    def test_full_header_with_zero_after_withholding_stays_zero(self, tmp_path: Path):
        # A real zero in the full header must NOT trigger the fallback.
        path = _tender_sales_zip(
            tmp_path, date(2026, 3, 6),
            pay_lines="Cash,,0,0.0,0.0,0.0,0.0,0.0,0.0,0.00,0.00\n",
            tip_csv=("Tips collected,Tips refunded,Total tips,Tips withheld,"
                     "Tips after withholding\n2.40,0.0,2.40,2.40,0\n"))
        d = parse_zip(path, date(2026, 3, 6))
        assert d.tips_after_withholding == Decimal("0")


class TestSalesPeriodEnd:
    _HEADER = (
        "Settled date,Name,Location,Type,Sales period start,Sales period end,"
        '"# Txns",Payments,Refunds,Fees,Withholdings,Chargebacks,External,Payout,Status\n'
    )

    def _row(self, settled, start, end, payout="100.00"):
        return (f"{settled},X,Y,PAYOUT,{start},{end},"
                f"1,105.00,0.0,5.00,0.0,0.0,0.0,{payout},SENT\n")

    def _parse(self, tmp_path, rows):
        z = tmp_path / "PayoutOverviewByPayout_t.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("Payout overview (By payout).csv", self._HEADER + "".join(rows))
        from toast.parsers.payout_overview import parse_zip as parse_payout_zip
        return parse_payout_zip(z)

    def test_straddling_event_carries_period_end(self, tmp_path: Path):
        # Live case: payout settled 2026-03-08 spans sales 03/06 -> 03/07.
        rows = self._parse(tmp_path, [
            self._row("03/08/2026", "03/06/2026 16:14:49", "03/07/2026 03:31:00"),
        ])
        assert rows[0].sales_date == date(2026, 3, 6)
        assert rows[0].sales_period_end == date(2026, 3, 7)

    def test_same_day_event_period_end_equals_sales_date(self, tmp_path: Path):
        rows = self._parse(tmp_path, [
            self._row("03/07/2026", "03/05/2026 18:00:00", "03/05/2026 22:00:00"),
        ])
        assert rows[0].sales_period_end == rows[0].sales_date == date(2026, 3, 5)

    def test_aggregation_keeps_latest_period_end(self, tmp_path: Path):
        # Two rows, same sales date AND same settled date -> they merge; the
        # merged row must keep the later period end (the straddle marker).
        rows = self._parse(tmp_path, [
            self._row("03/08/2026", "03/06/2026 16:14:49", "03/06/2026 20:00:00", "50.00"),
            self._row("03/08/2026", "03/06/2026 21:00:00", "03/07/2026 03:31:00", "50.00"),
        ])
        assert len(rows) == 1
        assert rows[0].sales_period_end == date(2026, 3, 7)
