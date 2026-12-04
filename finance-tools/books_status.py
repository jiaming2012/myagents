#!/usr/bin/env python3
"""The books' backlog as Clearspan figures, and the breakdown behind them
(docs/books-indicators-proposal.md §2, §3 and §7.6).

A SNAPSHOT of every live Zoho Books bank and card account — its uncategorized feed
lines sorted into their remedy, the oldest one's date, the months with no reconciliation
record — is computed by `task zoho:books-check` (this file) or at the end of the cycle,
and written to DATA_DIR/.books_status.json. The Source (mcp_server.py) serves the four
figures from that file and refreshes only the accounts whose live uncategorized count,
already on the bank accounts list sync_status fetches every 30 minutes, differs from the
snapshot's. An account whose live count is zero contributes zero with no Zoho call.

Figures (unit):
  oldest_unbooked_days (days)      age of the oldest uncategorized line on any live account
  unmatched_merchants (lines)      uncategorized lines no merchants.yaml pattern claims
  unreconciled_months (months)     complete months with no reconciliation record, summed
                                   over the live Mercury accounts
  toast_export_age_days (days)     from the newest payout zip's end date to today

`as_of` on every books figure is the cycle's end stamp, DATA_DIR/.books_cycle_last_run,
written only by `task zoho:cycle` (stamp_cycle_run): when the agent last WORKED the
backlog. A books-check refreshes what the backlog IS and never touches the stamp. No
snapshot: no books figures. No stamp: figures without `as_of`, which Clearspan shows as
an unknown last run rather than a guessed one (clearspan ADR 0029).

Remedy buckets per account (§3):
  toast      Mercury credits from Toast awaiting their split deposit: the Toast export
             and `task zoho:toast-dump`, then the cycle
  unmatched  lines no pattern claims: a merchants.yaml line, then zoho:rules / feed:rules
  agent      transfers and coded lines the agent books on its next run

Usage:
    python books_status.py              # compute, write the snapshot, print the summary
    python books_status.py --json       # print the snapshot instead of the summary
    python books_status.py --no-write   # compute and print; leave the file alone

Zoho calls per check: 1 for the bank accounts list, 1 per live account for its
reconciliation records, and 1 per 200 uncategorized lines on accounts that have any.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

HERE = Path(__file__).parent
# Secrets, the snapshot and the stamp live in DATA_DIR so a run from a git worktree still
# uses the one durable copy in the main checkout (same convention as zoho_books_recon.py).
DATA_DIR = Path(os.getenv("FINANCE_TOOLS_DATA", HERE))
load_dotenv(DATA_DIR / ".env")
load_dotenv(HERE / ".env")
SNAPSHOT_FILE = DATA_DIR / ".books_status.json"
STAMP_FILE = DATA_DIR / ".books_cycle_last_run"
MERCHANTS_FILE = HERE / "merchants.yaml"

FIGURE_UNITS = {"oldest_unbooked_days": "days", "unmatched_merchants": "lines",
                "unreconciled_months": "months", "toast_export_age_days": "days"}


# --- configuration ---------------------------------------------------------------------


def load_cfg(path: Path = MERCHANTS_FILE) -> dict:
    return yaml.safe_load(path.read_text())


def live_accounts(cfg: dict) -> list[dict]:
    """The accounts the figures cover: the Mercury accounts the recon reconciles and the
    feed-only accounts, minus any marked closed. `zoho_only_accounts` (statement
    imports of closed accounts) are not live."""
    out = []
    for a in cfg.get("accounts", []):
        if not a.get("closed"):
            out.append({"short": a["bank_account"], "kind": "mercury", "opened": a.get("opened")})
    for a in cfg.get("zoho_feed_only_accounts", []):
        if not a.get("closed"):
            out.append({"short": a["bank_account"], "kind": "feed_only", "opened": a.get("opened"),
                        "type": a.get("kind", "bank")})
    return out


# --- pure pieces (tested) --------------------------------------------------------------


def line_summary(line: dict, signed: float, name: str) -> dict:
    return {"id": line["transaction_id"], "date": line["date"], "amount": round(signed, 2), "name": name}


def bucket_lines(lines: list[dict], cfg: dict, acct: dict) -> dict[str, list[dict]]:
    """Sort one account's uncategorized feed lines into their remedy, the way the recon
    would classify them: Mercury accounts through mercury_classify.classify on lines
    shaped as Mercury transactions (fake_txn), feed-only accounts through classify_feed."""
    import mercury_classify as mp
    from zoho_books_recon import classify_feed, fake_txn, line_name, line_signed

    buckets: dict[str, list[dict]] = {"toast": [], "unmatched": [], "agent": []}
    if not lines:
        return buckets
    block = "merchants" if acct["kind"] == "mercury" else "boa_merchants"
    if acct["kind"] == "mercury":
        by_id = {ln["transaction_id"]: ln for ln in lines}
        txns = [fake_txn(ln) for ln in lines]
        transfers, coded, skipped, unmatched = mp.classify(txns, cfg, acct["short"])
        for t, reason in skipped:
            s = line_summary(by_id[t["id"]], t["amount"], mp.merchant_name(t))
            buckets["toast" if "toast" in reason.lower() or "TOAST" in (t.get("bankDescription") or "").upper()
                    else "agent"].append({**s, "reason": reason})
        for t, target in transfers:
            buckets["agent"].append({**line_summary(by_id[t["id"]], t["amount"], mp.merchant_name(t)),
                                     "kind": "transfer", "to": target})
        for t, name, code in coded:
            buckets["agent"].append({**line_summary(by_id[t["id"]], t["amount"], name), "kind": "coded", "code": code})
        for t, name in unmatched:
            buckets["unmatched"].append({**line_summary(by_id[t["id"]], t["amount"], name),
                                         "suggestion": suggestion(name, block)})
    else:
        for ln, kind, payload in classify_feed(lines, cfg, acct["short"]):
            signed = float(line_signed(ln))
            if kind == "transfer":
                buckets["agent"].append({**line_summary(ln, signed, line_name(ln)), "kind": "transfer", "to": payload})
            elif kind == "coded":
                name, code, is_return = payload
                buckets["agent"].append({**line_summary(ln, signed, name), "kind": "coded", "code": code,
                                         "is_return": is_return})
            else:
                buckets["unmatched"].append({**line_summary(ln, signed, payload), "suggestion": suggestion(payload, block)})
    for b in buckets.values():
        b.sort(key=lambda s: (s["date"], s["id"]))
    return buckets


def suggestion(name: str, block: str) -> str:
    """The merchants.yaml line the recon's review list would print for an unmatched line."""
    return f'{block}: - {{pattern: "{name}", account: "6xxx"}}'


def month_firsts(start: str, today: date, opened: str | None = None) -> list[date]:
    """First day of every complete calendar month from `start` (or the account's
    opening month, if later) up to the month before today's."""
    from zoho_books_recon import month_ends
    begin = start
    if opened and opened > start:
        begin = opened
    return [first for first, _last in month_ends(begin, today.isoformat())]


def reconciliation_state(records: list[dict], start: str, today: date, pending_dates: list[str],
                         opened: str | None = None) -> dict[str, Any]:
    """Months with no reconciliation record, the last month that has one, and whether
    the first missing month is blocked by an uncategorized line (the recon skips such a
    month and every month after it on that account, runbook §4)."""
    have = {}
    for r in records:
        sd = (r.get("start_date") or "")[:7]
        if sd:
            have[sd] = r.get("status") or "?"
    missing = [f.strftime("%Y-%m") for f in month_firsts(start, today, opened) if f.strftime("%Y-%m") not in have]
    blocked = bool(missing) and any(p[:7] == missing[0] for p in pending_dates)
    return {"unreconciled_months": len(missing), "missing_months": missing,
            "last_reconciled_month": max(have) if have else None,
            "record_statuses": have, "blocked_by_uncategorized": blocked}


def toast_coverage(inputs_dir: Path, today: date) -> dict[str, Any]:
    """What the Toast exports on disk cover: the newest payout range's end and its age,
    the sales-day zips present, and payout zips still holding a row Toast has not SENT."""
    from toast.export import existing_payout_ranges
    from toast_payout_status import payout_zips, provisional_rows, read_rows
    ranges = existing_payout_ranges(inputs_dir)
    newest_end = max((t for _f, t, _n in ranges), default=None)
    sales_days = sorted(p.name[13:23] for p in inputs_dir.glob("SalesSummary_*.zip")) if inputs_dir.is_dir() else []
    provisional = []
    for p in payout_zips(inputs_dir):
        try:
            n = len(provisional_rows(read_rows(p)))
        except Exception as e:  # noqa: BLE001 - an unreadable zip is reported, never fatal
            provisional.append({"file": p.name, "error": f"{type(e).__name__}: {str(e)[:80]}"})
            continue
        if n:
            provisional.append({"file": p.name, "rows_not_sent": n})
    return {"newest_payout_end": newest_end.isoformat() if newest_end else None,
            "export_age_days": (today - newest_end).days if newest_end else None,
            "payout_files": len(ranges), "sales_days": len(sales_days),
            "newest_sales_day": sales_days[-1] if sales_days else None,
            "provisional_payouts": provisional}


def live_counts(sync_result: dict | None) -> dict[str, dict] | None:
    """{zoho account id: {uncategorized, book_balance, bank_balance}} from a sync_status
    result's slim Zoho accounts; None when Zoho could not be read this round."""
    z = (sync_result or {}).get("zoho") or {}
    if z.get("error") or not z.get("accounts"):
        return None
    return {a["id"]: {"uncategorized": int(a.get("uncategorized") or 0),
                      "book_balance": a.get("book_balance"), "bank_balance": a.get("bank_balance")}
            for a in z["accounts"] if a.get("id")}


def apply_live_counts(snapshot: dict, live: dict[str, dict] | None) -> tuple[dict, list[str]]:
    """The snapshot read against the live uncategorized counts. An account whose live
    count is zero is cleared (no lines, nothing unbooked) with no Zoho call; one whose
    count differs from the snapshot's is marked stale and returned for a refresh; the
    rest are served as written. Live balances ride along. Pure."""
    if live is None:
        return snapshot, []
    stale = []
    accounts = []
    for a in snapshot.get("accounts", []):
        a = dict(a)
        cur = live.get(a["zoho_id"])
        if cur is not None:
            a["book_balance"], a["bank_balance"] = cur["book_balance"], cur["bank_balance"]
            n = cur["uncategorized"]
            if n == 0 and a.get("uncategorized", 0) != 0:
                a.update(uncategorized=0, oldest_unbooked=None, lines={"toast": [], "unmatched": [], "agent": []},
                         cleared_live=True)
            elif n != a.get("uncategorized", 0):
                a["stale"] = True
                a["live_uncategorized"] = n
                stale.append(a["zoho_id"])
        accounts.append(a)
    return {**snapshot, "accounts": accounts}, stale


def signature(snapshot: dict, stale_ids: list[str]) -> str:
    """What a cached refresh is good for: this snapshot, these accounts at these counts."""
    parts = [snapshot.get("computed_at", "")]
    for a in snapshot.get("accounts", []):
        if a["zoho_id"] in stale_ids:
            parts.append(f"{a['zoho_id']}={a.get('live_uncategorized')}")
    return "|".join(parts)


def merge_refreshed(snapshot: dict, refreshed: dict[str, dict]) -> dict:
    accounts = [refreshed.get(a["zoho_id"], a) for a in snapshot.get("accounts", [])]
    return {**snapshot, "accounts": accounts}


def figures(snapshot: dict | None, today: date, stamp: str | None = None) -> list[dict[str, Any]]:
    """The four books figures in Clearspan's shape, from a snapshot already read against
    the live counts. No snapshot: nothing. No payout zip on disk: no Toast figure. `as_of`
    only when the cycle has stamped a run."""
    if snapshot is None:
        return []
    oldest = 0
    unmatched = 0
    months = 0
    for a in snapshot.get("accounts", []):
        if a.get("oldest_unbooked"):
            oldest = max(oldest, (today - date.fromisoformat(a["oldest_unbooked"])).days)
        unmatched += len((a.get("lines") or {}).get("unmatched", []))
        if a.get("kind") == "mercury":
            months += int(a.get("unreconciled_months") or 0)
    values = {"oldest_unbooked_days": oldest, "unmatched_merchants": unmatched, "unreconciled_months": months}
    age = (snapshot.get("toast") or {}).get("export_age_days")
    if age is not None:
        values["toast_export_age_days"] = age
    out = []
    for name, value in values.items():
        fig = {"name": name, "value": value, "unit": FIGURE_UNITS[name]}
        if stamp:
            fig["as_of"] = stamp
        out.append(fig)
    return out


# --- the stamp and the file ------------------------------------------------------------


# Paths are resolved at call time (not bound as defaults) so tests and callers can point
# the module elsewhere by setting SNAPSHOT_FILE / STAMP_FILE.


def read_stamp(path: Path | None = None) -> str | None:
    """The cycle's last end time, or None before the first cycle. Anything that is not
    an ISO 8601 moment is treated as no stamp."""
    try:
        text = (path or STAMP_FILE).read_text().strip()
        datetime.fromisoformat(text)
        return text
    except (OSError, ValueError):
        return None


def stamp_cycle_run(now: datetime | None = None, path: Path | None = None) -> str:
    """Called by task zoho:cycle at its end, whatever the outcome. Nothing else writes it."""
    text = (now or datetime.now(timezone.utc)).isoformat()
    (path or STAMP_FILE).write_text(text + "\n")
    return text


def load_snapshot(path: Path | None = None) -> dict | None:
    try:
        return json.loads((path or SNAPSHOT_FILE).read_text())
    except (OSError, ValueError):
        return None


def save_snapshot(snapshot: dict, path: Path | None = None) -> None:
    (path or SNAPSHOT_FILE).write_text(json.dumps(snapshot, indent=1, default=str))


# --- Zoho ----------------------------------------------------------------------------


def zoho_client():
    """zoho_books_recon.Zoho, raising instead of exiting when the org is not configured,
    so a Source running inside Clearspan reports an error rather than dying."""
    if not os.getenv("ZOHO_BOOKS_ORG_ID") or not os.getenv("ZOHO_BOOKS_REFRESH_TOKEN"):
        raise RuntimeError("ZOHO_BOOKS_REFRESH_TOKEN / ZOHO_BOOKS_ORG_ID not set in finance-tools/.env")
    from zoho_books_recon import Zoho
    try:
        return Zoho()
    except SystemExit as e:
        raise RuntimeError(f"Zoho client: {e}") from e


def account_lines(z, zoho_id: str) -> list[dict]:
    from zoho_books_recon import feed_lines
    return feed_lines(z, zoho_id)


def account_snapshot(z, acct: dict, cfg: dict, today: date, bank: dict, start: str,
                     with_reconciliations: bool = True, previous: dict | None = None) -> dict:
    """One live account: its lines bucketed (skipped entirely when the bank accounts list
    says none are uncategorized), and its reconciliation state (or the previous
    snapshot's, when only the lines are being refreshed)."""
    from zoho_books_recon import START_DEFAULT
    zid = bank["account_id"]
    count = int(bank.get("uncategorized_transactions") or 0)
    lines = account_lines(z, zid) if count else []
    buckets = bucket_lines(lines, cfg, acct)
    dates = sorted(ln["date"] for ln in lines)
    out = {"zoho_id": zid, "name": bank.get("account_name"), "short": acct["short"], "kind": acct["kind"],
           "type": bank.get("account_type") or acct.get("type") or "bank", "active": bool(bank.get("is_active", True)),
           "book_balance": bank.get("balance"), "bank_balance": bank.get("bank_balance"),
           "uncategorized": len(lines) if count else 0, "oldest_unbooked": dates[0] if dates else None,
           "lines": buckets}
    if with_reconciliations:
        recs = z.get(f"/bankaccounts/{zid}/reconciliations").get("reconciliations", [])
        out.update(reconciliation_state(recs, start or START_DEFAULT, today, dates, acct.get("opened")))
    elif previous:
        for k in ("unreconciled_months", "missing_months", "last_reconciled_month", "record_statuses"):
            out[k] = previous.get(k)
        out["blocked_by_uncategorized"] = bool(out.get("missing_months")) and \
            any(d[:7] == out["missing_months"][0] for d in dates)
    return out


def snapshot(z, cfg: dict, today: date | None = None, inputs_dir: Path | None = None) -> dict:
    """The full books check: every live account, plus Toast coverage from disk."""
    from toast import INPUTS_DIR
    from zoho_books_recon import BANK_NAMES, START_DEFAULT, bank_index
    today = today or date.today()
    banks = bank_index(z)
    accounts = []
    for acct in live_accounts(cfg):
        bank = banks.get(BANK_NAMES[acct["short"]])
        if bank is None:
            accounts.append({"zoho_id": None, "name": BANK_NAMES[acct["short"]], "short": acct["short"],
                             "kind": acct["kind"], "error": "not found in Zoho Books", "uncategorized": 0,
                             "oldest_unbooked": None, "lines": {"toast": [], "unmatched": [], "agent": []}})
            continue
        accounts.append(account_snapshot(z, acct, cfg, today, bank, START_DEFAULT))
    return {"computed_at": datetime.now(timezone.utc).isoformat(), "today": today.isoformat(),
            "start": START_DEFAULT, "zoho_calls": z.calls, "accounts": accounts,
            "toast": toast_coverage(inputs_dir or INPUTS_DIR, today)}


def refresh_accounts(snap: dict, stale_ids: list[str], sig: str, cfg: dict | None = None,
                     today: date | None = None) -> dict:
    """The Source's divergence path: re-read only the stale accounts' lines (one page per
    200), keep their reconciliation state from the snapshot. Returns what the Source
    caches: {"signature", "accounts": {zoho_id: account}, "zoho_calls"}."""
    cfg = cfg or load_cfg()
    today = today or date.today()
    z = zoho_client()
    by_id = {a["zoho_id"]: a for a in snap.get("accounts", [])}
    out = {}
    for zid in stale_ids:
        prev = by_id[zid]
        acct = {"short": prev["short"], "kind": prev["kind"], "type": prev.get("type"), "opened": None}
        bank = {"account_id": zid, "account_name": prev.get("name"), "account_type": prev.get("type"),
                "is_active": prev.get("active", True), "balance": prev.get("book_balance"),
                "bank_balance": prev.get("bank_balance"),
                "uncategorized_transactions": prev.get("live_uncategorized", 1)}
        a = account_snapshot(z, acct, cfg, today, bank, snap.get("start") or "", with_reconciliations=False,
                             previous=prev)
        a["refreshed_at"] = datetime.now(timezone.utc).isoformat()
        out[zid] = a
    return {"signature": sig, "accounts": out, "zoho_calls": z.calls}


# --- the command -----------------------------------------------------------------------


def summary(snap: dict, figs: list[dict], stamp: str | None) -> str:
    rows = ["| account | uncategorized | oldest | toast | unmatched | agent | last record | missing |",
            "|---|---|---|---|---|---|---|---|"]
    for a in snap["accounts"]:
        if a.get("error"):
            rows.append(f"| {a['name']} | — | — | — | — | — | — | {a['error']} |")
            continue
        ln = a["lines"]
        miss = ", ".join(a.get("missing_months") or []) or "—"
        if a.get("blocked_by_uncategorized"):
            miss += " (blocked)"
        rows.append(f"| {a['name']} | {a['uncategorized']} | {a.get('oldest_unbooked') or '—'} | {len(ln['toast'])} | "
                    f"{len(ln['unmatched'])} | {len(ln['agent'])} | {a.get('last_reconciled_month') or '—'} | {miss} |")
    t = snap.get("toast") or {}
    age = t.get("export_age_days")
    lines = [f"# Books status — {snap['today']} (computed {snap['computed_at'][:19]}Z, {snap.get('zoho_calls', '?')} Zoho calls)",
             "", *rows, "",
             f"Toast exports: payouts through {t.get('newest_payout_end') or 'none'} "
             f"({age if age is not None else '?'} days ago), "
             f"{t.get('sales_days', '?')} sales-day zips (newest {t.get('newest_sales_day') or 'none'}), "
             f"{len(t.get('provisional_payouts') or [])} payout file(s) with rows not yet SENT", "",
             "Figures: " + ", ".join(f"{f['name']}={f['value']} {f['unit']}" for f in figs),
             f"as_of (last cycle): {stamp or 'none yet — task zoho:cycle has not run'}"]
    for a in snap["accounts"]:
        for s in a.get("lines", {}).get("unmatched", []):
            lines.append(f"  unmatched {a['name']}: {s['date']} {s['amount']:>10.2f} {s['name']}  ->  {s['suggestion']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print the snapshot as JSON instead of the summary")
    ap.add_argument("--no-write", action="store_true", help="do not write the snapshot file")
    args = ap.parse_args()
    cfg = load_cfg()
    try:
        z = zoho_client()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 2
    snap = snapshot(z, cfg)
    if not args.no_write:
        save_snapshot(snap)
    stamp = read_stamp()
    figs = figures(snap, date.fromisoformat(snap["today"]), stamp)
    if args.json:
        print(json.dumps({**snap, "figures": figs, "as_of": stamp}, indent=1, default=str))
    else:
        print(summary(snap, figs, stamp))
        if not args.no_write:
            print(f"\nsnapshot written to {SNAPSHOT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
