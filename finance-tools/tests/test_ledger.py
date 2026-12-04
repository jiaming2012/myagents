"""Unit tests for ledger.py (pure parts) and the forecast's shadow-mode annotation.
No network. The Zoho lines are the real shapes checking 1778 showed on 2026-12-04."""
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ledger as L  # noqa: E402
from payment_forecast import build_forecast  # noqa: E402

TODAY = date(2026, 12, 4)


def zline(d, amount, dc, desc, payee="", status="categorized", ttype="transfer_fund"):
    return {"date": d, "amount": amount, "debit_or_credit": dc, "description": desc, "payee": payee,
            "status": status, "transaction_type": ttype, "reference_number": "boa:1", "transaction_id": "9"}


BOA_MIN_NOV = zline("2026-11-02", 55.49, "credit", "BANK OF AMERICA BUSINESS CARD Bill Payment")
BOA_MIN_OCT = zline("2026-10-02", 193.58, "credit", "BANK OF AMERICA BUSINESS CARD Bill Payment")
CHASE_NOV = zline("2026-11-09", 166.0, "credit", "CHASE CREDIT CRD DES:AUTOPAYBUS ID:XXXX INDN:COLE JAMAL")
ONPAY_DEC = zline("2026-12-02", 61.0, "credit", "ONPAY INC DES:PayrollFee ID:59605", payee="OnPay", ttype="expense")
OWNER_IN = zline("2026-12-02", 100.0, "debit", "Online Banking transfer from CHK 2803", ttype="owner_contribution")

BOA_MIN = {"name": "BoA CORP 2119 (min)", "amount": 45.0, "day_of_month": 6, "funding_account": "boa-business-1778",
           "pays_account": "boa-corp-2119", "autopay_type": "min", "posting_match": "BUSINESS CARD Bill Payment"}
CHASE_MIN = {"name": "Chase Ink (min)", "amount": 164.0, "day_of_month": 9, "funding_account": "boa-business-1778",
             "pays_account": "chase-ink-7667", "autopay_type": "min", "posting_match": "CHASE CREDIT CRD"}
ONPAY = {"name": "OnPay", "amount": 61.0, "day_of_month": 2, "funding_account": "boa-business-1778", "autopay_type": None}


# --- normalization --------------------------------------------------------------------


def test_zoho_posting_signs_money_out_negative_and_in_positive():
    out = L.zoho_posting(BOA_MIN_NOV, "boa-business-1778")
    assert out["amount"] == -55.49 and out["date"] == "2026-11-02" and out["source"] == "zoho"
    assert L.zoho_posting(OWNER_IN, "boa-business-1778")["amount"] == 100.0


def test_monarch_posting_keeps_monarch_sign_and_pending():
    t = {"id": "t1", "date": "2026-11-14", "amount": -240.74, "pending": True,
         "merchant": {"name": "Discover"}, "dataProviderDescription": "DISCOVER E-PAYMENT"}
    out = L.monarch_posting(t, "cap1-360-1234")
    assert out["amount"] == -240.74 and out["pending"] is True and out["payee"] == "Discover"


# --- recognition ----------------------------------------------------------------------


def postings(*lines):
    return [L.zoho_posting(l, "boa-business-1778") for l in lines]


def test_recognize_min_autopay_that_drew_early_with_a_different_amount():
    hit = L.recognize(BOA_MIN, date(2026, 11, 6), postings(BOA_MIN_NOV, CHASE_NOV, OWNER_IN), expected=45.0)
    assert hit is not None and hit["amount"] == -55.49


def test_recognize_respects_the_window():
    # Oct 2 is 35 days before the Nov 6 occurrence: outside lead
    assert L.recognize(BOA_MIN, date(2026, 11, 6), postings(BOA_MIN_OCT), expected=45.0) is None
    # but it settles the Oct 6 occurrence
    assert L.recognize(BOA_MIN, date(2026, 10, 6), postings(BOA_MIN_OCT), expected=193.0) is not None


def test_recognize_needs_text_match_not_just_amount():
    # $55.49 out on Nov 2 with the wrong description is not the BoA minimum
    other = zline("2026-11-02", 55.49, "credit", "PURCHASE 1101 SOME VENDOR")
    assert L.recognize(BOA_MIN, date(2026, 11, 6), postings(other), expected=45.0) is None


def test_recognize_amount_tolerance_for_min_and_none_for_full():
    far = zline("2026-11-02", 500.0, "credit", "BANK OF AMERICA BUSINESS CARD Bill Payment")
    assert L.recognize(BOA_MIN, date(2026, 11, 6), postings(far), expected=45.0) is None
    full = dict(BOA_MIN, autopay_type="full")
    assert L.recognize(full, date(2026, 11, 6), postings(far), expected=45.0) is not None


def test_recognize_without_posting_match_uses_a_name_word():
    hit = L.recognize(ONPAY, date(2026, 12, 2), postings(ONPAY_DEC, OWNER_IN), expected=61.0)
    assert hit is not None and hit["payee"] == "OnPay"


def test_recognize_ignores_money_in_and_pending():
    inflow = L.zoho_posting(zline("2026-12-02", 61.0, "debit", "ONPAY INC refund", payee="OnPay"), "x")
    assert L.recognize(ONPAY, date(2026, 12, 2), [inflow], expected=61.0) is None
    pend = dict(L.zoho_posting(ONPAY_DEC, "x"), pending=True)
    assert L.recognize(ONPAY, date(2026, 12, 2), [pend], expected=61.0) is None


def test_status_for():
    assert L.status_for(date(2026, 11, 6), {"x": 1}, TODAY) == "posted"
    assert L.status_for(date(2026, 11, 6), None, TODAY, expected=0.0) == "nothing_due"
    assert L.status_for(date(2026, 11, 6), None, TODAY) == "overdue"       # 28 days past, no posting
    assert L.status_for(date(2026, 12, 2), None, TODAY) == "expected"      # still inside grace
    assert L.status_for(date(2026, 12, 6), None, TODAY) == "expected"


# --- which accounts the ledger covers ----------------------------------------------------


CONFIG = {
    "accounts": [
        {"id": "boa-business-1778", "name": "Business Adv Fundamentals", "type": "depository",
         "zoho_match": "Business Adv Fundamentals", "monarch_match": None},
        {"id": "cap1-recurring-4354", "name": "360 Checking", "type": "depository",
         "monarch_match": "360 Checking (Recurring ACH)"},
        {"id": "boa-corp-2119", "name": "CORP Account", "type": "credit", "zoho_match": "CORP 2119"},
        {"id": "unused-9999", "name": "Unused", "type": "depository", "zoho_match": "Unused"},
    ],
    "payments": [BOA_MIN, CHASE_MIN, ONPAY,
                 {"name": "IRS", "amount": 256.0, "day_of_month": 13, "funding_account": "cap1-recurring-4354"},
                 {"name": "Spotify", "amount": 12.78, "day_of_month": 16, "funding_account": "boa-corp-2119"}],
}


def test_targets_are_funding_bank_accounts_split_by_balance_source():
    assert L.zoho_targets(CONFIG) == {"boa-business-1778": "Business Adv Fundamentals"}
    assert L.monarch_targets(CONFIG) == {"cap1-recurring-4354": "360 Checking (Recurring ACH)"}


# --- the forecast in shadow mode ------------------------------------------------------------


def ledger_with(*lines, as_of="2026-12-04T16:11:55+00:00"):
    return {"as_of": as_of, "since": "2026-10-20", "sources": {"zoho": "ok"},
            "postings": {"boa-business-1778": postings(*lines)}}


def forecast(ledger, days=30):
    zoho = {"Business Adv Fundamentals": {"balance": 42.92, "type": "bank", "updated": "2026-12-04"}}
    return build_forecast(CONFIG, {}, zoho, days=days, warn_missing=False, ledger=ledger, today=TODAY)


def test_shadow_mode_annotates_but_does_not_change_the_walk():
    # BoA min for this cycle already posted (Dec 3), OnPay posted Dec 2
    dec3 = zline("2026-12-03", 55.96, "credit", "BANK OF AMERICA BUSINESS CARD Bill Payment")
    with_ledger = forecast(ledger_with(dec3, ONPAY_DEC, BOA_MIN_NOV, CHASE_NOV))
    without = forecast(None)
    acct = next(a for a in with_ledger["accounts"] if a["id"] == "boa-business-1778")
    base = next(a for a in without["accounts"] if a["id"] == "boa-business-1778")
    assert acct["projected_balance"] == base["projected_balance"]      # shadow: unchanged
    assert acct["severity"] == base["severity"]
    assert with_ledger["summary"] == without["summary"]
    boa = next(p for p in acct["payments"] if p["name"].startswith("BoA"))
    assert boa["status"] == "posted" and boa["posted"]["amount"] == -55.96
    chase = next(p for p in acct["payments"] if p["name"].startswith("Chase"))
    assert chase["status"] == "expected" and chase["posted"] is None
    assert all(p["status"] is None for p in without["accounts"][0]["payments"])


def test_recent_rows_show_what_posted_and_what_is_overdue():
    f = forecast(ledger_with(BOA_MIN_NOV, ONPAY_DEC))
    by = {(r["name"], r["due_date"].date()): r for r in f["recent"]}
    assert by[("BoA CORP 2119 (min)", date(2026, 11, 6))]["status"] == "posted"
    assert by[("Chase Ink (min)", date(2026, 11, 9))]["status"] == "overdue"
    assert by[("OnPay", date(2026, 12, 2))]["status"] == "posted"
    assert by[("OnPay", date(2026, 11, 2))]["status"] == "overdue"
    assert all(r["due_date"].date() < TODAY for r in f["recent"])
    assert f["ledger"]["sources"] == {"zoho": "ok"}


def test_one_posting_settles_only_one_occurrence():
    # a single Nov 2 draw cannot be both October's (Oct 6, window to Oct 11) and November's
    f = forecast(ledger_with(BOA_MIN_NOV))
    boa = [r for r in f["recent"] if r["name"].startswith("BoA")]
    assert [r["status"] for r in sorted(boa, key=lambda r: r["due_date"])][-1] == "posted"
    assert sum(1 for r in boa if r["status"] == "posted") == 1


def test_zero_amount_full_autopay_is_nothing_due_not_overdue():
    cfg = {"accounts": CONFIG["accounts"],
           "payments": [{"name": "Amex Delta (full)", "amount": 0.0, "day_of_month": 6, "autopay_type": "full",
                         "funding_account": "boa-business-1778", "pays_account": "boa-corp-2119"}]}
    zoho = {"Business Adv Fundamentals": {"balance": 42.92, "type": "bank", "updated": "2026-12-04"},
            "CORP 2119": {"balance": 0.0, "type": "credit_card", "updated": "2026-12-04"}}
    f = build_forecast(cfg, {}, zoho, days=30, warn_missing=False, ledger=ledger_with(), today=TODAY)
    assert [r["status"] for r in f["recent"]] == ["nothing_due"]
    assert f["accounts"][0]["payments"][0]["status"] == "nothing_due"
    # ...but a full autopay whose card now reads $0 BECAUSE it was paid is found by text
    paid = zline("2026-11-05", 1687.17, "credit", "AMEX EPAYMENT", payee="American Express")
    f = build_forecast(cfg, {}, zoho, days=30, warn_missing=False, ledger=ledger_with(paid), today=TODAY)
    assert [r["status"] for r in f["recent"]] == ["posted"]


def test_account_without_ledger_keeps_none_statuses():
    f = forecast({"as_of": "x", "since": "y", "sources": {"zoho": "boom"}, "postings": {}})
    acct = next(a for a in f["accounts"] if a["id"] == "boa-business-1778")
    assert all(p["status"] is None for p in acct["payments"]) and f["recent"] == []


def test_forecast_without_ledger_has_no_recent_and_null_ledger():
    f = forecast(None)
    assert f["recent"] == [] and f["ledger"] is None
