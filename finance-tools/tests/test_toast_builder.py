"""Unit tests for the deposit builder."""
from datetime import date
from decimal import Decimal

import pytest

from toast.builder import build_deposit
from toast.mapping import CategoryMapping, Mapping, Sign
from toast.models import DailySales, PayoutRow


def _feb_28_payout_row(payouts: Decimal = Decimal("613.22"), fees: Decimal = Decimal("24.30")) -> PayoutRow:
    return PayoutRow(
        sales_date=date(2026, 2, 28),
        location="¡YumYums Smokin' Grille!-Forrestville Plaza",
        n_txns=18,
        payments=Decimal("637.52"),
        refunds=Decimal("0"),
        chargebacks=Decimal("0"),
        fees=fees,
        withholdings=Decimal("0"),
        settled_dates=[date(2026, 3, 2)],
        external=Decimal("0"),
        payouts=payouts,
    )


def _feb_28_daily_sales() -> DailySales:
    return DailySales(
        sales_date=date(2026, 2, 28),
        gross_sales=Decimal("657.72"),
        sales_discounts=Decimal("-4.72"),
        tax_amount=Decimal("38.92"),
        tips_collected=Decimal("26.16"),
        tips_withheld=Decimal("-0.78"),
        tips_after_withholding=Decimal("25.38"),
        cash_payments=Decimal("80.56"),
    )


def _full_mapping() -> Mapping:
    # Signs here match toast_mapping.yaml — the canonical interpretation
    # ("sign is what the line carries on the deposit, |value| applied").
    cats = {
        "Sales":                CategoryMapping("Sales",                "200", Sign.POSITIVE),
        "Discounts":            CategoryMapping("Discounts",            "260", Sign.NEGATIVE),
        "Sales tax to pay":     CategoryMapping("Sales tax to pay",     "820", Sign.POSITIVE),
        "Tips Processing Fees": CategoryMapping("Tips Processing Fees", "404", Sign.POSITIVE),
        "Undistributed Tips":   CategoryMapping("Undistributed Tips",   "830", Sign.POSITIVE),
        "Cash from Sales":      CategoryMapping("Cash from Sales",      "091", Sign.NEGATIVE),
        "Commissions & fees":   CategoryMapping("Commissions & fees",   "405", Sign.NEGATIVE),
        "Withholdings":         CategoryMapping("Withholdings",         "406", Sign.NEGATIVE),
        "Unpaid Orders":        CategoryMapping("Unpaid Orders",        "1310", Sign.NEGATIVE),
        "Deposit Paid-In":      CategoryMapping("Deposit Paid-In",      "2050", Sign.POSITIVE),
        "Deposit Redeemed":     CategoryMapping("Deposit Redeemed",     "2050", Sign.NEGATIVE),
    }
    return Mapping(
        categories=cats,
        expected_unmapped=set(),
    )


class TestBuildDepositSingleContributor:
    """1:1 case — one PayoutRow → one Mercury deposit (typical weekday)."""

    def test_feb_28_reconciles_to_613_22(self):
        """The canonical golden case: all 7 categories sum to $613.22."""
        d = build_deposit(
            [_feb_28_payout_row()],
            [_feb_28_daily_sales()],
            _full_mapping(),
        )

        assert d.signed_sum == Decimal("613.22")
        assert d.total_payouts == Decimal("613.22")
        assert d.unreconciled_diff is None
        assert d.unmapped == []
        assert d.settle_date == date(2026, 3, 2)
        assert d.sales_dates == [date(2026, 2, 28)]

        # Spot-check each line's signed amount
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Sales"] == Decimal("657.72")
        assert by_cat["Discounts"] == Decimal("-4.72")
        assert by_cat["Sales tax to pay"] == Decimal("38.92")
        assert by_cat["Tips Processing Fees"] == Decimal("0.78")   # sign flipped
        assert by_cat["Undistributed Tips"] == Decimal("25.38")
        assert by_cat["Cash from Sales"] == Decimal("-80.56")       # negated
        assert by_cat["Commissions & fees"] == Decimal("-24.30")    # from PayoutRow.fees, negated

    def test_unmapped_when_category_missing_from_config(self):
        m = _full_mapping()
        del m.categories["Cash from Sales"]

        d = build_deposit([_feb_28_payout_row()], [_feb_28_daily_sales()], m)

        assert ("Cash from Sales", Decimal("80.56")) in d.unmapped
        assert d.unreconciled_diff is not None
        assert d.has_problems

    def test_unreconciled_when_sum_differs(self):
        row = _feb_28_payout_row(payouts=Decimal("600.00"))  # off by $13.22
        d = build_deposit([row], [_feb_28_daily_sales()], _full_mapping())

        assert d.unmapped == []
        assert d.unreconciled_diff == Decimal("13.22")
        assert d.has_problems

    def test_uses_payout_row_fees_for_commissions(self):
        # Commissions & fees is the only category sourced from PayoutRow, not DailySales.
        row = _feb_28_payout_row(
            payouts=Decimal("612.22"),  # 613.22 - 1 extra fee
            fees=Decimal("25.30"),
        )
        d = build_deposit([row], [_feb_28_daily_sales()], _full_mapping())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Commissions & fees"] == Decimal("-25.30")
        assert d.unreconciled_diff is None


# --- Mercury-rollup case (multiple PayoutRows → one Mercury deposit) ---

def _payout_row(
    sales_date: date,
    settle_date: date,
    payouts: Decimal,
    fees: Decimal,
    payments: Decimal,
) -> PayoutRow:
    return PayoutRow(
        sales_date=sales_date,
        location="¡YumYums Smokin' Grille!-Forrestville Plaza",
        n_txns=1,
        payments=payments,
        refunds=Decimal("0"),
        chargebacks=Decimal("0"),
        fees=fees,
        withholdings=Decimal("0"),
        settled_dates=[settle_date],
        external=Decimal("0"),
        payouts=payouts,
    )


def _daily_sales(
    sales_date: date,
    gross_sales: Decimal,
    sales_discounts: Decimal,
    tax_amount: Decimal,
    tips_withheld: Decimal,
    tips_after_withholding: Decimal,
    cash_payments: Decimal,
) -> DailySales:
    return DailySales(
        sales_date=sales_date,
        gross_sales=gross_sales,
        sales_discounts=sales_discounts,
        tax_amount=tax_amount,
        tips_collected=tips_withheld + tips_after_withholding,
        tips_withheld=tips_withheld,
        tips_after_withholding=tips_after_withholding,
        cash_payments=cash_payments,
    )


class TestBuildDepositMercuryRollup:
    """N:1 case — Mercury batched multiple Toast payouts into one bank credit."""

    def test_three_sales_days_rolled_into_one_settle_date(self):
        # Three PayoutRows for sales dates 12-11, 12-12, 12-13 all sharing
        # settle date 12-15 (weekend rolled into Monday Mercury deposit).
        settle = date(2025, 12, 15)
        rows = [
            _payout_row(date(2025, 12, 11), settle, Decimal("78.24"),  Decimal("3.52"), Decimal("81.76")),
            _payout_row(date(2025, 12, 12), settle, Decimal("179.74"), Decimal("7.55"), Decimal("187.29")),
            _payout_row(date(2025, 12, 13), settle, Decimal("480.43"), Decimal("19.35"), Decimal("499.78")),
        ]
        dailies = [
            _daily_sales(date(2025, 12, 11), gross_sales=Decimal("100.00"), sales_discounts=Decimal("0"),
                         tax_amount=Decimal("6.00"), tips_withheld=Decimal("0"),
                         tips_after_withholding=Decimal("0"),  cash_payments=Decimal("18.24")),
            _daily_sales(date(2025, 12, 12), gross_sales=Decimal("220.00"), sales_discounts=Decimal("-2.00"),
                         tax_amount=Decimal("13.20"), tips_withheld=Decimal("-0.50"),
                         tips_after_withholding=Decimal("5.00"), cash_payments=Decimal("40.26")),
            _daily_sales(date(2025, 12, 13), gross_sales=Decimal("600.00"), sales_discounts=Decimal("-5.00"),
                         tax_amount=Decimal("36.00"), tips_withheld=Decimal("-1.00"),
                         tips_after_withholding=Decimal("10.00"), cash_payments=Decimal("139.22")),
        ]

        d = build_deposit(rows, dailies, _full_mapping())

        assert d.settle_date == settle
        assert d.sales_dates == [date(2025, 12, 11), date(2025, 12, 12), date(2025, 12, 13)]
        assert d.total_payouts == Decimal("738.41")  # 78.24 + 179.74 + 480.43

        by_cat = {li.category: li.amount for li in d.line_items}
        # Each line item is the sum across all three contributing days
        assert by_cat["Sales"] == Decimal("920.00")               # 100 + 220 + 600
        assert by_cat["Discounts"] == Decimal("-7.00")            # |0 + 2 + 5| × negative
        assert by_cat["Sales tax to pay"] == Decimal("55.20")     # 6 + 13.20 + 36
        assert by_cat["Tips Processing Fees"] == Decimal("1.50")  # |0 + 0.5 + 1.0| × positive
        assert by_cat["Undistributed Tips"] == Decimal("15.00")   # 0 + 5 + 10
        assert by_cat["Cash from Sales"] == Decimal("-197.72")    # |18.24 + 40.26 + 139.22| × negative
        assert by_cat["Commissions & fees"] == Decimal("-30.42")  # |3.52 + 7.55 + 19.35| × negative

        # Reconciliation: 920 - 7 + 55.20 + 1.50 + 15 - 197.72 - 30.42 = 756.56
        # That doesn't match 738.41 — but that's the synthetic data's problem, not the builder's.
        # In real data the per-day Sales/Tax/etc add up to exactly the per-day payouts. Here we
        # only assert the line-item arithmetic; reconciliation is tested by the Feb 28 golden
        # which is real data.

    def test_aggregation_collapses_to_single_row_behavior_for_1_to_1(self):
        # If you pass a single PayoutRow + DailySales, the result is identical
        # to calling build_deposit with that single contributor.
        d_multi_with_one = build_deposit([_feb_28_payout_row()], [_feb_28_daily_sales()], _full_mapping())
        assert d_multi_with_one.signed_sum == Decimal("613.22")
        assert len(d_multi_with_one.payout_rows) == 1

    def test_mismatched_row_and_daily_lengths_raises(self):
        with pytest.raises(ValueError, match="align by index"):
            build_deposit([_feb_28_payout_row()], [], _full_mapping())

    def test_empty_payout_rows_raises(self):
        with pytest.raises(ValueError, match="at least one PayoutRow"):
            build_deposit([], [], _full_mapping())


# --- Withholdings category (add-toast-withholdings-line-item) ---

def _june_30_payout_row(withholdings: Decimal = Decimal("6.99")) -> PayoutRow:
    """The June 30 · $339.73 row that surfaced the Withholdings gap."""
    return PayoutRow(
        sales_date=date(2026, 6, 28),
        location="¡YumYums Smokin' Grille!-Forrestville Plaza",
        n_txns=13,
        payments=Decimal("360.91"),
        refunds=Decimal("0"),
        chargebacks=Decimal("0"),
        fees=Decimal("14.19"),
        withholdings=withholdings,
        settled_dates=[date(2026, 6, 30)],
        external=Decimal("0"),
        payouts=Decimal("360.91") - Decimal("14.19") - withholdings,
    )


def _june_28_daily_sales() -> DailySales:
    """DailySales matching the June 30 payout — sales day is June 28."""
    return DailySales(
        sales_date=date(2026, 6, 28),
        gross_sales=Decimal("316.97"),
        sales_discounts=Decimal("0.00"),
        tax_amount=Decimal("17.66"),
        tips_collected=Decimal("26.28"),
        tips_withheld=Decimal("-0.73"),
        tips_after_withholding=Decimal("25.55"),
        cash_payments=Decimal("0.00"),
    )


class TestBuildDepositWithholdings:
    """Tests for the Withholdings category added in add-toast-withholdings-line-item.

    Regression: PayoutRow.withholdings has always been parsed but ignored by
    CATEGORY_SOURCES pre-June-30. Non-zero Withholdings surfaced in the
    2026-07-01 live-test on June 30 · $339.73 as UNRECONCILED diff=+6.99.
    """

    def test_withholdings_line_item_built_from_payout_row(self):
        row = _june_30_payout_row(withholdings=Decimal("6.99"))
        d = build_deposit([row], [_june_28_daily_sales()], _full_mapping())

        by_cat = {li.category: li.amount for li in d.line_items}
        assert "Withholdings" in by_cat
        assert by_cat["Withholdings"] == Decimal("-6.99")  # |6.99| × negative

        by_cat_code = {li.category: li.account_code for li in d.line_items}
        assert by_cat_code["Withholdings"] == "406"  # from _full_mapping's fixture

    def test_withholdings_makes_june_30_reconcile(self):
        """The specific bug: June 30 · $339.73 reconciles cleanly after the fix.

        Line-item sum:
            Sales (+316.97) + Discounts (+0.00) + Tax (+17.66)
            + Tips Processing Fees (+0.73) + Undistributed Tips (+25.55)
            + Cash from Sales (+0.00) + Commissions & fees (-14.19)
            + Withholdings (-6.99)
            = 339.73 ✓
        """
        row = _june_30_payout_row(withholdings=Decimal("6.99"))
        d = build_deposit([row], [_june_28_daily_sales()], _full_mapping())

        assert d.total_payouts == Decimal("339.73")
        assert d.signed_sum == Decimal("339.73")
        assert d.unreconciled_diff is None
        assert not d.has_problems

    def test_zero_withholdings_produces_zero_amount_line_item(self):
        """The common case pre-June-30. Zero-amount line items get filtered at
        POST time (zero-line filter) — no visible
        change to already-good runs.
        """
        row = _feb_28_payout_row()  # withholdings=0 in fixture
        d = build_deposit([row], [_feb_28_daily_sales()], _full_mapping())

        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Withholdings"] == Decimal("0.00")
        # And the deposit still reconciles (Feb 28 golden case) — Withholdings=0
        # contributes 0 to the signed sum
        assert d.signed_sum == Decimal("613.22")
        assert d.unreconciled_diff is None

    def test_withholdings_missing_from_mapping_surfaces_as_unmapped(self):
        """If toast_mapping.yaml omits Withholdings, the value shows as UNMAPPED.

        Guards against silent-drop regression: without a mapping, a non-zero
        Withholdings SHALL surface visibly, not vanish.
        """
        m = _full_mapping()
        del m.categories["Withholdings"]

        row = _june_30_payout_row(withholdings=Decimal("6.99"))
        d = build_deposit([row], [_june_28_daily_sales()], m)

        assert ("Withholdings", Decimal("6.99")) in d.unmapped
        assert d.has_problems
        # Without Withholdings mapped, the reconciliation SHOULD show a $6.99 diff
        # (the pipeline never accounts for the withholding), matching pre-fix state
        assert d.unreconciled_diff == Decimal("6.99")

    def test_rollup_withholdings_summed_across_contributors(self):
        """N:1 case: three PayoutRows with withholdings 6.99 + 3.50 + 0.00 aggregate."""
        settle = date(2026, 7, 15)
        rows = [
            PayoutRow(
                sales_date=date(2026, 7, 11), location="x", n_txns=1,
                payments=Decimal("100"), refunds=Decimal("0"),
                chargebacks=Decimal("0"), fees=Decimal("4.00"),
                withholdings=Decimal("6.99"),
                settled_dates=[settle], external=Decimal("0"),
                payouts=Decimal("100") - Decimal("4.00") - Decimal("6.99"),
            ),
            PayoutRow(
                sales_date=date(2026, 7, 12), location="x", n_txns=1,
                payments=Decimal("200"), refunds=Decimal("0"),
                chargebacks=Decimal("0"), fees=Decimal("8.00"),
                withholdings=Decimal("3.50"),
                settled_dates=[settle], external=Decimal("0"),
                payouts=Decimal("200") - Decimal("8.00") - Decimal("3.50"),
            ),
            PayoutRow(
                sales_date=date(2026, 7, 13), location="x", n_txns=1,
                payments=Decimal("300"), refunds=Decimal("0"),
                chargebacks=Decimal("0"), fees=Decimal("12.00"),
                withholdings=Decimal("0.00"),
                settled_dates=[settle], external=Decimal("0"),
                payouts=Decimal("300") - Decimal("12.00") - Decimal("0.00"),
            ),
        ]
        dailies = [
            _daily_sales(date(2026, 7, 11), Decimal("100"), Decimal("0"),
                         Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
            _daily_sales(date(2026, 7, 12), Decimal("200"), Decimal("0"),
                         Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
            _daily_sales(date(2026, 7, 13), Decimal("300"), Decimal("0"),
                         Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
        ]

        d = build_deposit(rows, dailies, _full_mapping())

        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Withholdings"] == Decimal("-10.49")  # 6.99 + 3.50 + 0 = 10.49, negated


class TestUnpaidAndDepositLineItems:
    """Live golden cases from the 2026-09-19 Jul–Sep backfill diagnosis
    (add-unpaid-and-deposit-line-items). Each previously reported
    UNRECONCILED; each must now reconcile to the cent."""

    @staticmethod
    def _row(sales_date, payments, fees, payouts):
        return PayoutRow(
            sales_date=sales_date, location="x", n_txns=1,
            payments=payments, refunds=Decimal("0"),
            chargebacks=Decimal("0"), fees=fees,
            withholdings=Decimal("0"),
            settled_dates=[sales_date], external=Decimal("0"),
            payouts=payouts,
        )

    def test_unpaid_order_day_reconciles(self):
        # Sales 2026-09-05: $25.71 rang up but unpaid; payout $443.45.
        daily = DailySales(
            sales_date=date(2026, 9, 5),
            gross_sales=Decimal("525.74"), sales_discounts=Decimal("0"),
            tax_amount=Decimal("30.96"), tips_collected=Decimal("24.82"),
            tips_withheld=Decimal("-0.74"),
            tips_after_withholding=Decimal("24.08"),
            cash_payments=Decimal("93.54"),
            unpaid_amount=Decimal("25.71"),
        )
        row = self._row(date(2026, 9, 5), Decimal("462.27"),
                        Decimal("18.82"), Decimal("443.45"))
        d = build_deposit([row], [daily], _full_mapping())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Unpaid Orders"] == Decimal("-25.71")
        assert d.signed_sum == Decimal("443.45")
        assert d.unreconciled_diff is None

    def test_prior_unpaid_settled_day_reconciles(self):
        # Sales 2026-07-10: a prior unpaid order was paid today
        # (Unpaid amount = -23.32); payout $319.92. Signed source flips
        # the line positive under sign: negative.
        daily = DailySales(
            sales_date=date(2026, 7, 10),
            gross_sales=Decimal("310.24"), sales_discounts=Decimal("-4.95"),
            tax_amount=Decimal("15.84"), tips_collected=Decimal("24.44"),
            tips_withheld=Decimal("-0.73"),
            tips_after_withholding=Decimal("23.71"),
            cash_payments=Decimal("35.56"),
            unpaid_amount=Decimal("-23.32"),
        )
        row = self._row(date(2026, 7, 10), Decimal("333.33"),
                        Decimal("13.41"), Decimal("319.92"))
        d = build_deposit([row], [daily], _full_mapping())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Unpaid Orders"] == Decimal("23.32")
        assert d.signed_sum == Decimal("319.92")
        assert d.unreconciled_diff is None

    def test_deposit_redemption_day_reconciles(self):
        # Sales 2026-08-13: $20.15 of today's sales paid with a
        # previously-collected catering deposit; payout $256.90.
        daily = DailySales(
            sales_date=date(2026, 8, 13),
            gross_sales=Decimal("291.73"), sales_discounts=Decimal("-4.01"),
            tax_amount=Decimal("14.50"), tips_collected=Decimal("9.34"),
            tips_withheld=Decimal("-0.28"),
            tips_after_withholding=Decimal("9.06"),
            cash_payments=Decimal("23.80"),
            deposit_sales_collected=Decimal("20.15"),
        )
        row = self._row(date(2026, 8, 13), Decimal("267.61"),
                        Decimal("10.71"), Decimal("256.90"))
        d = build_deposit([row], [daily], _full_mapping())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Deposit Redeemed"] == Decimal("-20.15")
        assert d.signed_sum == Decimal("256.90")
        assert d.unreconciled_diff is None

    def test_unpaid_plus_deposit_collection_day_reconciles(self):
        # Sales 2026-08-23: $25.60 unpaid AND a $20.15 deposit collected
        # for a future event; payout $266.14.
        daily = DailySales(
            sales_date=date(2026, 8, 23),
            gross_sales=Decimal("370.99"), sales_discounts=Decimal("0"),
            tax_amount=Decimal("20.38"), tips_collected=Decimal("15.85"),
            tips_withheld=Decimal("-0.48"),
            tips_after_withholding=Decimal("15.37"),
            cash_payments=Decimal("124.28"),
            unpaid_amount=Decimal("25.60"),
            paid_in_total=Decimal("20.15"),
        )
        row = self._row(date(2026, 8, 23), Decimal("277.49"),
                        Decimal("11.35"), Decimal("266.14"))
        d = build_deposit([row], [daily], _full_mapping())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Unpaid Orders"] == Decimal("-25.60")
        assert by_cat["Deposit Paid-In"] == Decimal("20.15")
        assert d.signed_sum == Decimal("266.14")
        assert d.unreconciled_diff is None

    def test_small_unpaid_day_reconciles(self):
        # Sales 2026-09-06: $5.30 unpaid; payout $163.90.
        daily = DailySales(
            sales_date=date(2026, 9, 6),
            gross_sales=Decimal("231.73"), sales_discounts=Decimal("0"),
            tax_amount=Decimal("13.88"), tips_collected=Decimal("5.51"),
            tips_withheld=Decimal("-0.17"),
            tips_after_withholding=Decimal("5.34"),
            cash_payments=Decimal("74.45"),
            unpaid_amount=Decimal("5.30"),
        )
        row = self._row(date(2026, 9, 6), Decimal("171.37"),
                        Decimal("7.47"), Decimal("163.90"))
        d = build_deposit([row], [daily], _full_mapping())
        assert d.signed_sum == Decimal("163.90")
        assert d.unreconciled_diff is None

    def test_zero_event_day_builds_identically(self):
        # A day with none of the three events: the new lines are 0.00 and
        # the deposit is the same Feb 28 golden build as before this change.
        d = build_deposit(
            [_feb_28_payout_row()], [_feb_28_daily_sales()], _full_mapping()
        )
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Unpaid Orders"] == Decimal("0.00")
        assert by_cat["Deposit Paid-In"] == Decimal("0.00")
        assert by_cat["Deposit Redeemed"] == Decimal("0.00")
        assert d.signed_sum == Decimal("613.22")
        assert d.unreconciled_diff is None
        assert d.unmapped == []


# ---------- extend-builder-third-party-tenders: receivable line ----------

class TestThirdPartyTenderLine:
    def _mapping_with_tender(self) -> Mapping:
        m = _full_mapping()
        m.categories["Third-Party Tender Receivable"] = CategoryMapping(
            "Third-Party Tender Receivable", "1330", Sign.NEGATIVE
        )
        return m

    def test_feb_17_live_case_reconciles_with_tender_line(self):
        # Live case: sales 2026-02-15, payout $139.54 settled 02/17 — blocked
        # with diff +31.80 (the Grubhub tender) before this change.
        from toast.models import DailySales, PayoutRow
        row = PayoutRow(
            sales_date=date(2026, 2, 15), location="X", n_txns=7,
            payments=Decimal("145.53"), refunds=Decimal("0"),
            chargebacks=Decimal("0"), fees=Decimal("5.99"),
            withholdings=Decimal("0"), settled_dates=[date(2026, 2, 17)],
            external=Decimal("0"), payouts=Decimal("139.54"),
        )
        daily = DailySales(
            sales_date=date(2026, 2, 15), gross_sales=Decimal("158.24"),
            sales_discounts=Decimal("0"), tax_amount=Decimal("9.49"),
            tips_collected=Decimal("9.60"), tips_withheld=Decimal("0.29"),
            tips_after_withholding=Decimal("9.31"), cash_payments=Decimal("0"),
            other_tenders_total=Decimal("31.80"),
        )
        d = build_deposit([row], [daily], self._mapping_with_tender())
        by_cat = {li.category: li.amount for li in d.line_items}
        assert by_cat["Third-Party Tender Receivable"] == Decimal("-31.80")
        assert d.signed_sum == Decimal("139.54")
        assert d.unreconciled_diff is None

    def test_unmapped_tender_with_activity_is_flagged(self):
        from toast.models import DailySales, PayoutRow
        row = PayoutRow(
            sales_date=date(2026, 2, 15), location="X", n_txns=1,
            payments=Decimal("10"), refunds=Decimal("0"),
            chargebacks=Decimal("0"), fees=Decimal("0"),
            withholdings=Decimal("0"), settled_dates=[date(2026, 2, 17)],
            external=Decimal("0"), payouts=Decimal("10"),
        )
        daily = DailySales(
            sales_date=date(2026, 2, 15), gross_sales=Decimal("10"),
            sales_discounts=Decimal("0"), tax_amount=Decimal("0"),
            tips_collected=Decimal("0"), tips_withheld=Decimal("0"),
            tips_after_withholding=Decimal("0"), cash_payments=Decimal("0"),
            other_tenders_total=Decimal("5.00"),
        )
        d = build_deposit([row], [daily], _full_mapping())  # no tender mapping
        assert ("Third-Party Tender Receivable", Decimal("5.00")) in d.unmapped

    def test_zero_tender_day_with_old_mapping_is_clean(self):
        # Zero-activity categories must not report unmapped — pre-change
        # mapping files stay valid for days without Other tenders.
        d = build_deposit(
            [_feb_28_payout_row()], [_feb_28_daily_sales()], _full_mapping()
        )
        assert d.unmapped == []
