#!/usr/bin/env python3
"""The ledger: what actually posted on each funding account, and which scheduled
payment each posting settles.

The payment forecast is a schedule (payments.yaml) subtracted from a balance snapshot.
It cannot tell that this month's autopay already drew, so for a few days every cycle
it subtracts a payment whose money has already left, and it never notices a draw that
failed to happen. The ledger supplies the missing input: recent postings per registry
account, read from the SAME source that supplied the account's balance (Zoho Books for
accounts with a zoho_match, Monarch for accounts with a monarch_match).

That sameness is the invariant everything here relies on. The Zoho bank feed runs a day
or two behind the bank, but its book balance and its lines move together, so a posting
is either in both (drop it from the walk: the balance already reflects it) or in
neither (keep subtracting it). Never pair a balance from one source with postings from
another: that is the only way to double count.

Shape:
    ledger = {"as_of": iso datetime, "since": iso date,
              "postings": {registry account id: [posting, ...]},
              "sources": {"zoho": "ok" | reason, "monarch": "ok" | reason}}
    posting = {"account": registry id, "date": "YYYY-MM-DD", "amount": float
               (negative = money out), "description": str, "payee": str, "ref": str,
               "source": "zoho" | "monarch", "pending": bool}

A scheduled occurrence is recognized against a posting on the funding account inside
a window of LEAD_DAYS before to GRACE_DAYS after the scheduled day, by amount and by
text. Text is the `posting_match` regex on the payment entry when there is one, else a
word of the payment's name. Recognition is deliberately conservative: an unrecognized
draw is reported as "expected", never guessed, and the fix is a `posting_match`.

Dates are ISO strings throughout so a ledger survives the JSON cache unchanged.

See docs/posted-payments-proposal.md.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LEAD_DAYS = 7          # an autopay may draw this many days before its scheduled day
GRACE_DAYS = 5         # and this many days after, before the occurrence is overdue
LOOKBACK_DAYS = 45     # how far back postings are fetched (covers one full cycle + lead)
AMOUNT_TOLERANCE_PCT = 0.30
AMOUNT_TOLERANCE_ABS = 25.0
MONARCH_PAGE = 500
MONARCH_MAX_PAGES = 6

STATUS_POSTED = "posted"
STATUS_EXPECTED = "expected"
STATUS_OVERDUE = "overdue"
STATUS_NOTHING_DUE = "nothing_due"   # a $0 occurrence: a full autopay on a card with no balance

_STOPWORDS = {"full", "min", "card", "bank", "loan", "the", "and", "from", "payment",
              "personal", "business", "manual", "insurance", "checking"}


# --- dates ---------------------------------------------------------------------------


def as_date(d) -> date | None:
    if d is None or d == "":
        return None
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    try:
        return date.fromisoformat(str(d)[:10])
    except ValueError:
        return None


# --- normalization (pure) --------------------------------------------------------------


def zoho_posting(line: dict, account_id: str) -> dict:
    """A Zoho Books bank transaction line as a posting. On a bank account Zoho's
    `debit` is money in and `credit` is money out; on a credit card `debit` is a
    payment (owed goes down) and `credit` a charge. Both map to +in / -out."""
    amount = abs(float(line.get("amount") or 0.0))
    if (line.get("debit_or_credit") or "").lower() == "credit":
        amount = -amount
    return {
        "account": account_id,
        "date": str(line.get("date") or "")[:10],
        "amount": amount,
        "description": line.get("description") or "",
        "payee": line.get("payee") or "",
        "ref": line.get("reference_number") or line.get("imported_transaction_id") or str(line.get("transaction_id") or ""),
        "source": "zoho",
        "pending": False,  # only booked lines are fetched; the book balance counts them
    }


def monarch_posting(txn: dict, account_id: str) -> dict:
    """A Monarch transaction as a posting. Monarch already signs amounts (spend < 0)."""
    merchant = (txn.get("merchant") or {}).get("name") if isinstance(txn.get("merchant"), dict) else txn.get("merchant")
    return {
        "account": account_id,
        "date": str(txn.get("date") or "")[:10],
        "amount": float(txn.get("amount") or 0.0),
        "description": txn.get("plaidName") or txn.get("dataProviderDescription") or txn.get("description") or "",
        "payee": merchant or "",
        "ref": str(txn.get("id") or ""),
        "source": "monarch",
        "pending": bool(txn.get("pending")),
    }


def empty_ledger(now: datetime, since: date) -> dict:
    return {"as_of": now.isoformat(), "since": since.isoformat(), "postings": {}, "sources": {}}


def postings_for(ledger: dict | None, account_id: str) -> list[dict]:
    if not ledger:
        return []
    return list((ledger.get("postings") or {}).get(account_id) or [])


# --- recognition (pure) ----------------------------------------------------------------


def text_of(posting: dict) -> str:
    return f"{posting.get('payee') or ''} {posting.get('description') or ''}".lower()


def _name_words(payment: dict) -> list[str]:
    words = set()
    for field in ("name", "zoho_match"):
        for w in re.findall(r"[a-z0-9]{4,}", str(payment.get(field) or "").lower()):
            if w not in _STOPWORDS:
                words.add(w)
    return sorted(words)


def matches_text(payment: dict, posting: dict) -> bool:
    """`posting_match` (a case-insensitive regex) when the entry has one, otherwise any
    distinctive word of the payment's name or calendar title in the posting's text."""
    text = text_of(posting)
    pattern = payment.get("posting_match")
    if pattern:
        try:
            return re.search(pattern, text, re.IGNORECASE) is not None
        except re.error:
            return False
    return any(w in text for w in _name_words(payment))


def amount_ok(payment: dict, expected: float | None, posting: dict) -> bool:
    """Money out, and near the expected amount. A `full` card autopay draws the
    statement balance, which the live card balance only bounds, so for those the
    amount is not a constraint and the text has to carry the match."""
    drawn = posting.get("amount") or 0.0
    if drawn >= 0:
        return False
    if payment.get("autopay_type") == "full" or expected is None or expected <= 0:
        return True
    tol = max(AMOUNT_TOLERANCE_ABS, expected * AMOUNT_TOLERANCE_PCT)
    return abs(abs(drawn) - expected) <= tol


def recognize(payment: dict, occurrence, postings: list[dict], expected: float | None = None,
              lead: int = LEAD_DAYS, grace: int = GRACE_DAYS) -> dict | None:
    """The posting that settles this scheduled occurrence, or None. Candidates are
    money-out, not pending, dated within [occurrence - lead, occurrence + grace],
    acceptable in amount and matching in text; the one dated nearest the occurrence
    wins, nearer in amount on a tie."""
    occ = as_date(occurrence)
    if occ is None:
        return None
    lo, hi = occ - timedelta(days=lead), occ + timedelta(days=grace)
    best, best_key = None, None
    for p in postings:
        if p.get("pending"):
            continue
        d = as_date(p.get("date"))
        if d is None or not (lo <= d <= hi):
            continue
        if not amount_ok(payment, expected, p) or not matches_text(payment, p):
            continue
        key = (abs((d - occ).days), abs(abs(p["amount"]) - (expected or 0.0)))
        if best_key is None or key < best_key:
            best, best_key = p, key
    return best


def status_for(occurrence, posting: dict | None, today: date, grace: int = GRACE_DAYS,
               expected: float | None = None) -> str:
    if posting is not None:
        return STATUS_POSTED
    if expected is not None and abs(expected) < 0.005:
        return STATUS_NOTHING_DUE
    occ = as_date(occurrence)
    if occ is not None and today > occ + timedelta(days=grace):
        return STATUS_OVERDUE
    return STATUS_EXPECTED


# --- which registry accounts the ledger covers -----------------------------------------


def funding_accounts(config: dict) -> list[dict]:
    """Registry accounts that some payment draws from, excluding cards (a bill charged
    to a card is not a bank draw; the card's own payment entry is)."""
    by_id = {a["id"]: a for a in config.get("accounts", [])}
    used = {p.get("funding_account") for p in config.get("payments", []) if p.get("funding_account")}
    return [by_id[i] for i in sorted(used) if i in by_id and by_id[i].get("type") != "credit"]


def zoho_targets(config: dict) -> dict[str, str]:
    """{registry id: zoho_match} for funding accounts whose balance comes from Zoho."""
    return {a["id"]: a["zoho_match"] for a in funding_accounts(config) if a.get("zoho_match")}


def monarch_targets(config: dict) -> dict[str, str]:
    """{registry id: monarch_match} for funding accounts whose balance comes from Monarch
    (and not from Zoho: the Zoho match wins, as it does for the balance)."""
    return {a["id"]: a["monarch_match"] for a in funding_accounts(config)
            if a.get("monarch_match") and not a.get("zoho_match")}


# --- fetching ----------------------------------------------------------------------------


def fetch_zoho_postings(targets: dict[str, str], zoho_accounts: list[dict], since: date,
                        until: date | None = None) -> dict[str, list[dict]]:
    """Postings per registry id for the Zoho-fed funding accounts: one paged
    /banktransactions call per account (categorized and matched lines, i.e. the ones
    the book balance already counts). `zoho_accounts` is the slim list sync_status
    already fetched, so no extra /bankaccounts call. Raises on a transport error."""
    import requests
    from sync_status import ZOHO_BASE, ZOHO_TOKEN_CACHE, _zoho_access_token
    ids_by_name = {a.get("name"): a.get("id") for a in zoho_accounts or []}
    token = _zoho_access_token()
    org = os.getenv("ZOHO_BOOKS_ORG_ID")
    out: dict[str, list[dict]] = {}
    until = until or date.today()
    for registry_id, zoho_name in targets.items():
        zid = ids_by_name.get(zoho_name)
        if not zid:
            continue
        page, rows = 1, []
        while True:
            params = {"organization_id": org, "account_id": zid, "date_start": since.isoformat(),
                      "date_end": until.isoformat(), "sort_column": "date", "sort_order": "D",
                      "page": page, "per_page": 200}
            r = requests.get(f"{ZOHO_BASE}/banktransactions", timeout=60, params=params,
                             headers={"Authorization": f"Zoho-oauthtoken {token}"})
            if r.status_code == 401:
                ZOHO_TOKEN_CACHE.unlink(missing_ok=True)
                token = _zoho_access_token()
                continue
            if r.status_code >= 300:
                raise RuntimeError(f"Zoho /banktransactions({zoho_name}) -> {r.status_code}: {r.text[:200]}")
            d = r.json()
            rows += d.get("banktransactions", [])
            if not (d.get("page_context") or {}).get("has_more_page"):
                break
            page += 1
        out[registry_id] = [zoho_posting(l, registry_id) for l in rows
                            if (l.get("status") or "") not in ("uncategorized", "excluded")]
    return out


async def fetch_monarch_postings(targets: dict[str, str], mm, since: date,
                                 until: date | None = None) -> dict[str, list[dict]]:
    """Postings per registry id for the Monarch-fed funding accounts, from one paged
    get_transactions over the window, kept where the transaction's account display
    name is the registry's monarch_match. Raises on a transport error."""
    until = until or date.today()
    by_name = {name: rid for rid, name in targets.items()}
    out: dict[str, list[dict]] = {rid: [] for rid in targets}
    offset = 0
    for _ in range(MONARCH_MAX_PAGES):
        data = await mm.get_transactions(limit=MONARCH_PAGE, offset=offset,
                                         start_date=since.isoformat(), end_date=until.isoformat())
        rows = (data.get("allTransactions") or {}).get("results") or []
        for t in rows:
            name = (t.get("account") or {}).get("displayName")
            rid = by_name.get(name)
            if rid:
                out[rid].append(monarch_posting(t, rid))
        if len(rows) < MONARCH_PAGE:
            break
        offset += MONARCH_PAGE
    return out


async def build_ledger(config: dict, zoho_accounts: list[dict] | None, mm, now: datetime | None = None,
                       lookback: int = LOOKBACK_DAYS) -> dict:
    """The ledger for every funding account the registry can reach. A source that
    fails is reported in `sources` and its accounts are simply absent, which the
    forecast reads as "no ledger": the old behaviour, never a guess."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    since = today - timedelta(days=lookback)
    ledger = empty_ledger(now, since)
    zt = zoho_targets(config)
    if zt:
        if zoho_accounts is None:
            ledger["sources"]["zoho"] = "no Zoho accounts (balance fetch failed)"
        else:
            try:
                ledger["postings"].update(await asyncio.to_thread(fetch_zoho_postings, zt, zoho_accounts, since, today))
                ledger["sources"]["zoho"] = "ok"
            except Exception as e:  # noqa: BLE001 - an outage is reported, never raised
                ledger["sources"]["zoho"] = f"{type(e).__name__}: {str(e)[:160]}"
    mt = monarch_targets(config)
    if mt:
        if mm is None:
            ledger["sources"]["monarch"] = "no Monarch client"
        else:
            try:
                ledger["postings"].update(await fetch_monarch_postings(mt, mm, since, today))
                ledger["sources"]["monarch"] = "ok"
            except Exception as e:  # noqa: BLE001
                ledger["sources"]["monarch"] = f"{type(e).__name__}: {str(e)[:160]}"
    return ledger


# --- CLI: print the ledger for a look ------------------------------------------------------


async def _main() -> int:
    import json
    from coverage_report import load_payments_yaml
    from monarch_client import get_monarch_client
    from sync_status import fetch_zoho_accounts
    config = load_payments_yaml()
    zoho_accounts = None
    try:
        zoho_accounts = await asyncio.to_thread(fetch_zoho_accounts)
    except Exception as e:  # noqa: BLE001
        print(f"Zoho unavailable: {e}", file=sys.stderr)
    mm = None
    if "--no-monarch" not in sys.argv:
        try:
            mm = await get_monarch_client()
        except Exception as e:  # noqa: BLE001
            print(f"Monarch unavailable: {e}", file=sys.stderr)
    ledger = await build_ledger(config, zoho_accounts, mm)
    if "--json" in sys.argv:
        print(json.dumps(ledger, indent=1, default=str))
        return 0
    print(f"ledger as of {ledger['as_of'][:19]} since {ledger['since']}; sources: {ledger['sources']}")
    for acct_id, rows in sorted(ledger["postings"].items()):
        print(f"\n{acct_id}: {len(rows)} postings")
        for p in sorted(rows, key=lambda p: p["date"], reverse=True)[:40]:
            print(f"  {p['date']} {p['amount']:>10.2f}  {(p['payee'] or '')[:24]:24} {p['description'][:70]}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    raise SystemExit(asyncio.run(_main()))
