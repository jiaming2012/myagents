"""Unit tests for `toast.preview.collect` two-stage filter + hard fails."""
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from toast.bank_date_resolver import BankDateResolver, NoOpBankDateResolver
from toast.mapping import CategoryMapping, Mapping, Sign
from toast.models import Deposit
from toast.preview import collect, format_deposit


PAYOUT_CSV_HEADER = (
    'Sales date,Location,"# Txns",Payments,Refunds,Chargebacks,Fees,'
    "Withholdings,Settled date(s),External,Payouts\n"
)


def _mapping() -> Mapping:
    cats = {
        "Sales":                CategoryMapping("Sales",                "200", Sign.POSITIVE),
        "Discounts":            CategoryMapping("Discounts",            "260", Sign.NEGATIVE),
        "Sales tax to pay":     CategoryMapping("Sales tax to pay",     "820", Sign.POSITIVE),
        "Tips Processing Fees": CategoryMapping("Tips Processing Fees", "404", Sign.POSITIVE),
        "Undistributed Tips":   CategoryMapping("Undistributed Tips",   "830", Sign.POSITIVE),
        "Cash from Sales":      CategoryMapping("Cash from Sales",      "091", Sign.NEGATIVE),
        "Commissions & fees":   CategoryMapping("Commissions & fees",   "405", Sign.NEGATIVE),
        "Withholdings":         CategoryMapping("Withholdings",         "406", Sign.NEGATIVE),
    }
    return Mapping(categories=cats, expected_unmapped=set())


def _write_payout_csv(dir_: Path, rows: list[str]) -> None:
    (dir_ / "Payout overview.csv").write_text(
        PAYOUT_CSV_HEADER + "\n".join(rows) + "\n"
    )


def _write_sales_summary_zip(dir_: Path, sales_date: date) -> None:
    name = f"SalesSummary_{sales_date.isoformat()}_{sales_date.isoformat()}.zip"
    with zipfile.ZipFile(dir_ / name, "w") as zf:
        zf.writestr(
            "Net sales summary.csv",
            "Gross sales,Sales discounts,Sales refunds,Net sales\n"
            "657.72,-4.72,0.0,653.0\n",
        )
        zf.writestr(
            "Revenue summary.csv",
            "Net sales,Gratuity,Tax amount,Fundraising Contributions,Tips,Total\n"
            "653.0,0,38.92,,26.16,718.08\n",
        )
        zf.writestr(
            "Payments summary.csv",
            "Payment type,Payment sub type,Count,Amount,Tips,Grat,Tax amount,Refunds,Tip refunds,Legacy tips,Total\n"
            "Cash,,4,80.56,0.0,0.0,4.56,0.0,0.0,0.00,80.56\n"
            "Credit/debit,,18,611.36,26.16,0.0,34.36,0.0,0.0,26.16,637.52\n",
        )
        zf.writestr(
            "Tip summary.csv",
            "Tips collected,Tips refunded,Total tips,Tips withheld,Tips after withholding\n"
            "26.16,0.0,26.16,-0.78,25.38\n",
        )


class _FakeResolver:
    """Resolver stub: `resolve` returns a preset date per settle_date;
    `check_no_unmatched_toast_credits` optionally raises when configured."""

    def __init__(
        self,
        posted_by_settle: dict[date, date | None] | None = None,
        raise_on_check: bool = False,
    ):
        self._posted_by_settle = posted_by_settle or {}
        self._raise_on_check = raise_on_check
        self.check_called = False

    def resolve(self, deposit: Deposit) -> date | None:
        return self._posted_by_settle.get(deposit.settle_date)

    def check_no_unmatched_toast_credits(
        self, from_date: date, to_date: date, matched_deposits: list[Deposit]
    ) -> None:
        self.check_called = True
        if self._raise_on_check:
            raise RuntimeError(
                "Mercury credit(s) in range without matching Toast payout row"
            )


class TestFilterSemantic:
    def test_uses_bank_credit_date_when_populated(self, tmp_path: Path):
        # Toast Settled 05/30, Mercury Posted 06/01 — under the new semantic,
        # the June range must include this payout.
        _write_payout_csv(
            tmp_path,
            ["05/28/2026,Loc,18,637.52,0,0,24.30,0,[05/30/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 5, 28))

        resolver = _FakeResolver({date(2026, 5, 30): date(2026, 6, 1)})
        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=resolver,
        )

        assert len(result.deposits) == 1
        assert result.deposits[0].bank_credit_date == date(2026, 6, 1)
        assert result.deposits[0].settle_date == date(2026, 5, 30)

    def test_falls_back_to_settle_date_when_bank_credit_none(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["06/03/2026,Loc,18,637.52,0,0,24.30,0,[06/05/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 3))

        # Resolver returns None → filter falls back to settle_date (06/05)
        resolver = _FakeResolver({})
        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=resolver,
        )

        assert len(result.deposits) == 1
        assert result.deposits[0].bank_credit_date is None
        assert result.deposits[0].settle_date == date(2026, 6, 5)

    def test_excludes_deposit_outside_bank_credit_range(self, tmp_path: Path):
        # Toast Settled 06/29, Mercury Posted 07/01 — under the new semantic,
        # this payout falls OUTSIDE a June range.
        _write_payout_csv(
            tmp_path,
            ["06/27/2026,Loc,18,637.52,0,0,24.30,0,[06/29/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 27))

        resolver = _FakeResolver({date(2026, 6, 29): date(2026, 7, 1)})
        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=resolver,
        )

        assert result.deposits == []


class TestHardFails:
    def test_unmatched_credit_raises(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["06/03/2026,Loc,18,637.52,0,0,24.30,0,[06/05/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 3))

        resolver = _FakeResolver(
            {date(2026, 6, 5): date(2026, 6, 5)},
            raise_on_check=True,
        )
        with pytest.raises(RuntimeError, match="Mercury credit"):
            collect(
                _mapping(),
                inputs_dir=tmp_path,
                from_date=date(2026, 6, 1),
                to_date=date(2026, 6, 30),
                resolver=resolver,
            )

    def test_check_not_invoked_when_no_range(self, tmp_path: Path):
        """No `from_date`/`to_date` → no unmatched-credit check (we don't have
        a range to reason about)."""
        _write_payout_csv(
            tmp_path,
            ["06/03/2026,Loc,18,637.52,0,0,24.30,0,[06/05/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 3))

        resolver = _FakeResolver({date(2026, 6, 5): date(2026, 6, 5)})
        collect(_mapping(), inputs_dir=tmp_path, resolver=resolver)
        assert resolver.check_called is False


class TestFormatDeposit:
    def test_suffix_appears_when_bank_credit_differs(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["05/28/2026,Loc,18,637.52,0,0,24.30,0,[05/30/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 5, 28))

        resolver = _FakeResolver({date(2026, 5, 30): date(2026, 6, 1)})
        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=resolver,
        )
        rendered = format_deposit(result.deposits[0])
        assert "bank-credit 2026-06-01" in rendered

    def test_no_suffix_when_bank_credit_matches_settle(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["06/03/2026,Loc,18,637.52,0,0,24.30,0,[06/05/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 3))

        resolver = _FakeResolver({date(2026, 6, 5): date(2026, 6, 5)})
        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=resolver,
        )
        rendered = format_deposit(result.deposits[0])
        assert "bank-credit" not in rendered

    def test_no_suffix_when_bank_credit_is_none(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["06/03/2026,Loc,18,637.52,0,0,24.30,0,[06/05/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 6, 3))

        result = collect(
            _mapping(),
            inputs_dir=tmp_path,
            from_date=date(2026, 6, 1),
            to_date=date(2026, 6, 30),
            resolver=NoOpBankDateResolver(),
        )
        rendered = format_deposit(result.deposits[0])
        assert "bank-credit" not in rendered


# ---------- Split payouts (add-split-payout-deposits) ----------

BY_PAYOUT_HEADER = (
    "Settled date,Name,Location,Type,Sales period start,Sales period end,"
    '"# Txns",Payments,Refunds,Fees,Withholdings,Chargebacks,External,Payout,Status\n'
)


def _by_payout_row(settled, sales_start, sales_end, payments, fees, payout):
    return (
        f"{settled},¡YumYums Smokin' Grille!,Forrestville Plaza,PAYOUT,"
        f"{sales_start},{sales_end},5,{payments},0.0,{fees},0.0,0.0,0.0,{payout},SENT"
    )


def _write_by_payout_zip(dir_: Path, name: str, rows: list[str]) -> None:
    with zipfile.ZipFile(dir_ / name, "w") as zf:
        zf.writestr(
            "Payout overview (By payout).csv",
            BY_PAYOUT_HEADER + "\n".join(rows) + "\n",
        )


def _write_custom_sales_zip(
    dir_: Path,
    sales_date: date,
    gross: str,
    tax: str,
    tips_withheld: str,
    tips_after: str,
    cash: str,
    *,
    discounts: str = "0.0",
    unpaid: str | None = None,
    other: str | None = None,
    tip_variant_collected: str | None = None,
) -> None:
    name = f"SalesSummary_{sales_date.isoformat()}_{sales_date.isoformat()}.zip"
    with zipfile.ZipFile(dir_ / name, "w") as zf:
        zf.writestr(
            "Net sales summary.csv",
            "Gross sales,Sales discounts,Sales refunds,Net sales\n"
            f"{gross},{discounts},0.0,{gross}\n",
        )
        zf.writestr(
            "Revenue summary.csv",
            "Net sales,Gratuity,Tax amount,Fundraising Contributions,Tips,Total\n"
            f"{gross},0,{tax},,0,0\n",
        )
        pay_lines = f"Cash,,2,{cash},0.0,0.0,0.0,0.0,0.0,0.00,{cash}\n"
        if other is not None:
            pay_lines += f"Other,,1,{other},0.0,0.0,0.0,0.0,0.0,0.00,{other}\n"
        zf.writestr(
            "Payments summary.csv",
            "Payment type,Payment sub type,Count,Amount,Tips,Grat,Tax amount,Refunds,Tip refunds,Legacy tips,Total\n"
            + pay_lines,
        )
        if tip_variant_collected is not None:
            # Low-volume-day header variant (live: 2026-03-05) — no
            # withholding columns at all.
            zf.writestr(
                "Tip summary.csv",
                "Tips collected,Tips refunded,Total tips\n"
                f"{tip_variant_collected},0.0,{tip_variant_collected}\n",
            )
        else:
            zf.writestr(
                "Tip summary.csv",
                "Tips collected,Tips refunded,Total tips,Tips withheld,Tips after withholding\n"
                f"0,0.0,0,{tips_withheld},{tips_after}\n",
            )
        if unpaid is not None:
            zf.writestr(
                "Unpaid orders summary.csv",
                f"Unpaid amount\n{unpaid}\n",
            )


def _split_mapping() -> Mapping:
    m = _mapping()
    m.categories["Split Payout Clearing"] = CategoryMapping(
        "Split Payout Clearing", "132", Sign.POSITIVE
    )
    return m


class TestSplitPayouts:
    """Live golden cases from the 2026-09-19 Jul–Sep backfill."""

    def _write_aug21_inputs(self, dir_: Path) -> None:
        # Sales 8/21 paid as 402.58 (settled 8/23, fees 16.59) +
        # 16.24 (settled 8/27, fees 0.72). Day sales-side S = 436.13.
        _write_by_payout_zip(
            dir_,
            "PayoutOverviewByPayout_2026-08-21_2026-08-27.zip",
            [
                _by_payout_row("08/23/2026", "08/21/2026 16:53:39",
                               "08/21/2026 23:41:30", "419.17", "16.59", "402.58"),
                _by_payout_row("08/27/2026", "08/21/2026 18:54:33",
                               "08/21/2026 18:54:33", "16.96", "0.72", "16.24"),
            ],
        )
        _write_custom_sales_zip(dir_, date(2026, 8, 21), gross="420.00",
                                tax="22.13", tips_withheld="-0.50",
                                tips_after="10.00", cash="16.50")

    def test_same_day_split_builds_two_matchable_deposits(self, tmp_path: Path):
        self._write_aug21_inputs(tmp_path)
        result = collect(_split_mapping(), inputs_dir=tmp_path,
                         resolver=NoOpBankDateResolver())

        deposits = sorted(result.deposits, key=lambda d: d.settle_date)
        assert len(deposits) == 2

        primary, remainder = deposits
        assert primary.settle_date == date(2026, 8, 23)
        assert primary.signed_sum == Decimal("402.58")
        assert primary.unreconciled_diff is None
        clearing = [li for li in primary.line_items
                    if li.category == "Split Payout Clearing"]
        assert [li.amount for li in clearing] == [Decimal("-16.96")]

        assert remainder.settle_date == date(2026, 8, 27)
        assert remainder.split_remainder
        assert remainder.signed_sum == Decimal("16.24")
        assert remainder.unreconciled_diff is None
        by_cat = {li.category: li.amount for li in remainder.line_items}
        assert by_cat["Commissions & fees"] == Decimal("-0.72")
        assert by_cat["Split Payout Clearing"] == Decimal("16.96")
        assert "split of 2026-08-21" in format_deposit(remainder)

    def _write_aug28_cluster_inputs(self, dir_: Path, *, break_aug29: bool = False) -> None:
        # Sales 8/28 paid as 309.91 (settled 8/30, fees 13.21) + 61.61
        # (settled 9/2, payments 64.08, fees 2.47, period spanning into
        # 8/29). Sales 8/29 settled 261.73 (8/31, fees 11.49) while its
        # own sales-side S = 319.81 → absorbed into the cluster.
        _write_by_payout_zip(
            dir_,
            "PayoutOverviewByPayout_2026-08-28_2026-09-02.zip",
            [
                _by_payout_row("08/30/2026", "08/28/2026 17:33:01",
                               "08/28/2026 23:49:14", "323.12", "13.21", "309.91"),
                _by_payout_row("09/02/2026", "08/28/2026 21:21:41",
                               "08/29/2026 19:12:15", "64.08", "2.47", "61.61"),
                _by_payout_row("08/31/2026", "08/29/2026 17:04:06",
                               "08/29/2026 23:52:13", "273.22", "11.49", "261.73"),
            ],
        )
        _write_custom_sales_zip(dir_, date(2026, 8, 28), gross="312.23",
                                tax="17.30", tips_withheld="-0.40",
                                tips_after="12.00", cash="1.32")
        cash_29 = "25.23" if break_aug29 else "24.23"
        _write_custom_sales_zip(dir_, date(2026, 8, 29), gross="319.74",
                                tax="16.00", tips_withheld="-0.30",
                                tips_after="8.00", cash=cash_29)

    def test_cross_day_cluster_nets_to_zero(self, tmp_path: Path):
        self._write_aug28_cluster_inputs(tmp_path)
        result = collect(_split_mapping(), inputs_dir=tmp_path,
                         resolver=NoOpBankDateResolver())

        deposits = sorted(result.deposits, key=lambda d: d.settle_date)
        assert [d.settle_date for d in deposits] == [
            date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 2)]
        assert [d.signed_sum for d in deposits] == [
            Decimal("309.91"), Decimal("261.73"), Decimal("61.61")]
        assert all(d.unreconciled_diff is None for d in deposits)

        clearing_by_settle = {
            d.settle_date: sum(
                li.amount for li in d.line_items
                if li.category == "Split Payout Clearing"
            )
            for d in deposits
        }
        assert clearing_by_settle[date(2026, 8, 30)] == Decimal("-17.49")
        assert clearing_by_settle[date(2026, 8, 31)] == Decimal("-46.59")
        assert clearing_by_settle[date(2026, 9, 2)] == Decimal("64.08")
        assert sum(clearing_by_settle.values()) == Decimal("0.00")

    def test_nonzero_cluster_residual_hard_fails(self, tmp_path: Path):
        self._write_aug28_cluster_inputs(tmp_path, break_aug29=True)
        with pytest.raises(RuntimeError, match="does not net to zero"):
            collect(_split_mapping(), inputs_dir=tmp_path,
                    resolver=NoOpBankDateResolver())

    def test_split_without_clearing_mapping_fails_actionably(self, tmp_path: Path):
        self._write_aug21_inputs(tmp_path)
        with pytest.raises(RuntimeError, match="Split Payout Clearing"):
            collect(_mapping(), inputs_dir=tmp_path,
                    resolver=NoOpBankDateResolver())

    def test_single_event_days_have_no_clearing_line(self, tmp_path: Path):
        _write_payout_csv(
            tmp_path,
            ["02/28/2026,Loc,18,637.52,0,0,24.30,0,[03/02/2026],0,613.22"],
        )
        _write_sales_summary_zip(tmp_path, date(2026, 2, 28))
        result = collect(_split_mapping(), inputs_dir=tmp_path,
                         resolver=NoOpBankDateResolver())
        assert len(result.deposits) == 1
        d = result.deposits[0]
        assert d.unreconciled_diff is None
        assert not any(li.category == "Split Payout Clearing" for li in d.line_items)


# ---------- extend-builder-third-party-tenders: sales-period straddles ----------

def _straddle_mapping() -> Mapping:
    m = _split_mapping()
    m.categories["Unpaid Orders"] = CategoryMapping(
        "Unpaid Orders", "1310", Sign.NEGATIVE
    )
    return m


class TestSalesPeriodStraddleCluster:
    """Live golden case from the 2026-09-21 Jan–Jun backfill: the payout
    settled 03/08 spans sales 03/06 -> 03/07; no day has two events, so the
    multi-event seed never fires — the straddle itself must seed the cluster."""

    def _write_mar_inputs(self, dir_: Path) -> None:
        _write_by_payout_zip(
            dir_,
            "PayoutOverviewByPayout_2026-03-05_2026-03-09.zip",
            [
                _by_payout_row("03/07/2026", "03/05/2026 18:04:11",
                               "03/05/2026 18:04:11", "19.36", "0.81", "18.55"),
                _by_payout_row("03/08/2026", "03/06/2026 16:14:49",
                               "03/07/2026 03:31:00", "416.02", "16.50", "399.52"),
                # Withholdings column is nonzero here — raw row, helper can't.
                "03/09/2026,¡YumYums Smokin' Grille!,Forrestville Plaza,PAYOUT,"
                "03/07/2026 15:17:16,03/07/2026 23:42:48,"
                "12,421.28,0.0,16.09,13.74,0.0,0.0,391.45,SENT",
            ],
        )
        # 03/05: one-txn day, tip-variant header (2.40 tip), 62.53 new unpaid.
        _write_custom_sales_zip(dir_, date(2026, 3, 5), gross="143.99",
                                tax="8.64", tips_withheld="0", tips_after="0",
                                cash="0", unpaid="62.53",
                                tip_variant_collected="2.40")
        _write_custom_sales_zip(dir_, date(2026, 3, 6), gross="299.24",
                                tax="17.64", tips_withheld="1.08",
                                tips_after="35.15", cash="0",
                                discounts="4.93", unpaid="5.30")
        _write_custom_sales_zip(dir_, date(2026, 3, 7), gross="400.00",
                                tax="21.28", tips_withheld="0",
                                tips_after="0", cash="0")

    def test_straddle_seeds_cluster_and_nets_to_zero(self, tmp_path: Path):
        self._write_mar_inputs(tmp_path)
        result = collect(_straddle_mapping(), inputs_dir=tmp_path,
                         resolver=NoOpBankDateResolver())

        deposits = sorted(result.deposits, key=lambda d: d.settle_date)
        assert [d.settle_date for d in deposits] == [
            date(2026, 3, 7), date(2026, 3, 8), date(2026, 3, 9)]
        assert all(d.unreconciled_diff is None for d in deposits)
        assert [d.signed_sum for d in deposits] == [
            Decimal("18.55"), Decimal("399.52"), Decimal("391.45")]

        clearing_by_settle = {
            d.settle_date: sum(
                li.amount for li in d.line_items
                if li.category == "Split Payout Clearing"
            )
            for d in deposits
        }
        assert clearing_by_settle[date(2026, 3, 7)] == Decimal("-73.14")
        assert clearing_by_settle[date(2026, 3, 8)] == Decimal("73.14")
        assert clearing_by_settle[date(2026, 3, 9)] == Decimal("0")
        assert sum(clearing_by_settle.values()) == Decimal("0.00")

    def test_clean_day_next_to_straddle_is_untouched(self, tmp_path: Path):
        self._write_mar_inputs(tmp_path)
        result = collect(_straddle_mapping(), inputs_dir=tmp_path,
                         resolver=NoOpBankDateResolver())
        d_0309 = next(d for d in result.deposits
                      if d.settle_date == date(2026, 3, 9))
        # Sales 03/07 reconciles on its own — it must not be absorbed.
        assert all(li.category != "Split Payout Clearing"
                   for li in d_0309.line_items)
