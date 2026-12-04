#!/usr/bin/env python3
"""
Weekly financial health check — consolidated report across all checks.

Runs:
  1. Transaction audit (uncategorized, missing recurring, unreconciled)
  2. Payment forecast (account balances, shortfalls, upcoming bills)
  3. Budget pacing (spending vs plan per category)
  4. Goal progress (savings contributions vs targets)
  5. Registry gaps (liabilities the forecast cannot see; Monarch / Zoho Books drift and outages)
  6. Account register (the Bills sheet one-to-one with payments.yaml, Monarch and
     Zoho Books, balances to the cent — see docs/account-register-plan.md)
  7. Books (the Zoho Books backlog as Clearspan sees it: the four books figures from the
     snapshot the books cycle wrote, read against the live counts the sync check already
     fetched, the unmatched lines and the cycle's last run — docs/books-indicators-proposal.md)

A failing data source (expired Monarch login, broken Zoho Books feed) no longer
aborts the report: the affected section is empty and the outage is reported
as a gap in section 5 and in the action items.

Usage:
    python weekly_health.py                # Terminal report
    python weekly_health.py --email        # Send HTML email report
    python weekly_health.py --dry-run      # Save HTML to file for preview
    python weekly_health.py --email --weekly-guard
        # For a DAILY launchd trigger: send only if the last send was >= 6 days
        # ago, otherwise exit 0 quietly. A Mac that is powered off on Monday
        # then catches up on the next morning it is on (launchd drops missed
        # calendar triggers after a shutdown; it only catches up after sleep).
"""

import argparse
import asyncio
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from coverage_report import fetch_monarch_balances, load_payments_yaml
from registry_gaps import run_checks, format_gaps
from sync_status import collect as collect_sync_status, warn_lines as sync_warn_lines, banner_html as sync_banner_html
import account_register
import books_status
import debt_plan

from zoho_balances import balances_from_accounts as zoho_balances_from_accounts

from transaction_audit import run_audit as run_transaction_audit
from payment_forecast import build_forecast, determine_exit_code
from monarch_budget import fetch_budget_data, fetch_categories, analyze_budget_pacing, analyze_goal_progress

try:
    from alert_email import get_smtp_config, get_alert_recipient, send_email, export_preview
    _has_email = True
except ImportError:
    _has_email = False


LAST_SENT_FILE = Path(__file__).parent / ".cache" / "health_last_sent"
WEEKLY_GUARD_DAYS = 6


def weekly_guard_should_send(now=None, last_sent_file=LAST_SENT_FILE, min_days=WEEKLY_GUARD_DAYS):
    """True if no report was sent in the last `min_days` days (or none ever)."""
    now = now or datetime.now()
    try:
        last = datetime.fromisoformat(last_sent_file.read_text().strip())
    except (OSError, ValueError):
        return True
    return now - last >= timedelta(days=min_days)


def weekly_guard_record_sent(now=None, last_sent_file=LAST_SENT_FILE):
    now = now or datetime.now()
    last_sent_file.parent.mkdir(parents=True, exist_ok=True)
    last_sent_file.write_text(now.isoformat(timespec="seconds"))


# ANSI colors
class Color:
    RED = "\033[31m"
    BOLD_RED = "\033[1;31m"
    YELLOW = "\033[33m"
    GREEN = "\033[32m"
    BOLD = "\033[1m"
    CYAN = "\033[36m"
    DIM = "\033[2m"
    RESET = "\033[0m"

    @classmethod
    def disable(cls):
        for attr in ("RED", "BOLD_RED", "YELLOW", "GREEN", "BOLD", "CYAN", "DIM", "RESET"):
            setattr(cls, attr, "")

if not sys.stdout.isatty():
    Color.disable()


EMPTY_AUDIT = {
    "monarch_uncategorized": {"needs_review": [], "uncategorized": []},
    "zoho_uncategorized": {"uncategorized": []},
    "recurring_check": {"missing": [], "found": []},
}


async def _safe(label, coro, default, status):
    """Await `coro`; on any failure record the reason in `status` and return `default`."""
    try:
        result = await coro
        status[label] = "ok"
        return result
    except SystemExit as e:  # some fetchers sys.exit() on missing credentials
        status[label] = f"exited with code {e.code}"
    except Exception as e:
        status[label] = f"{type(e).__name__}: {str(e)[:160]}"
    return default


async def gather_all_data():
    """Gather data from all sources concurrently where possible.

    Every source is optional: a failure is recorded in data["source_status"]
    and surfaced as a registry gap instead of aborting the report.
    """
    status = {}
    monarch_balances, audit_result, budget_data, categories, sync = await asyncio.gather(
        _safe("monarch", fetch_monarch_balances(), {}, status),
        _safe("audit", run_transaction_audit(days=7), EMPTY_AUDIT, status),
        _safe("budget", fetch_budget_data(), None, status),
        _safe("categories", fetch_categories(), None, status),
        # Connection health of both balance sources; shown as a banner above every number.
        _safe("sync", collect_sync_status(), None, status),
    )

    # Zoho Books (business balances) come from the sync check already fetched above —
    # no second API call against Zoho's daily cap.
    zoho_entry = (sync or {}).get("zoho") or {}
    zoho_status = zoho_entry.get("error") or ("ok" if sync else status.get("sync", "sync check unavailable"))
    status["zoho_books"] = zoho_status
    zoho_balances = zoho_balances_from_accounts(zoho_entry.get("accounts")) if zoho_status == "ok" else {}

    # Build forecast from balances
    config = load_payments_yaml()
    forecast = build_forecast(config, monarch_balances, zoho_balances, days=30)

    # Analyze budget
    if budget_data is not None and categories is not None:
        budget_analysis = analyze_budget_pacing(budget_data, categories)
        goal_progress = analyze_goal_progress(budget_data)
    else:
        budget_analysis = {"categories": [], "month_pct": 0.0}
        goal_progress = []

    # Registry gaps (section 5). The Zoho calendar check is left to `task finance:gaps`.
    gaps = run_checks(
        config,
        monarch_accounts=monarch_balances or None,
        event_titles=None,
        source_status={"monarch": status.get("monarch", "unknown"), "zoho_books": zoho_status},
    )

    # Account register (section 6): the Bills sheet <-> payments.yaml <-> Monarch / Zoho Books.
    # Sheet and Books are fetched here (sync, each failure recorded as a register error).
    reg_status = {"monarch": status.get("monarch", "unknown")}
    sheet_rows = account_register._gather_sheet(reg_status, os.getenv(account_register.SHEET_ID_ENV,
                                                                       account_register.DEFAULT_SHEET_ID))
    books = account_register._gather_books(reg_status)
    status["sheet"], status["books"] = reg_status["sheet"], reg_status["books"]
    register = account_register.run_checks(
        config, sheet_rows=sheet_rows, monarch=monarch_balances or None, books=books,
        source_status=reg_status,
    )

    # Promotional-rate cards (debts.yaml promos): how much more spending to put on them.
    promos = []
    try:
        debts_cfg = debt_plan.load_debts_yaml()
        if debts_cfg.get("promos"):
            debts, _ = debt_plan.build_debts(config, debts_cfg, monarch_balances or {}, {})
            promos = debt_plan.promo_statuses(config, debts_cfg, monarch_balances or {}, {}, debts)
    except Exception as e:
        status["promos"] = f"{type(e).__name__}: {str(e)[:160]}"

    return {
        "audit": audit_result,
        "forecast": forecast,
        "promos": promos,
        "budget": budget_analysis,
        "goals": goal_progress,
        "gaps": gaps,
        "sync": sync,
        "register": register,
        "books": books_view(sync),
        "source_status": status,
        "run_at": datetime.now(),
    }


# --- Section 7: the books ---------------------------------------------------------------

BOOKS_LEVELS = {"oldest_unbooked_days": 7, "unmatched_merchants": 1, "unreconciled_months": 1,
                "toast_export_age_days": 7}   # the proposal's default Thresholds (§7.1), "above"
CYCLE_STALE_DAYS = 2


def books_view(sync, today=None):
    """The books' backlog from the snapshot the cycle / books-check wrote, read against the
    live uncategorized counts the sync check already fetched (no Zoho call), the figures
    Clearspan sees and the cycle's last run. None snapshot: nothing has run yet."""
    today = today or date.today()
    stamp = books_status.read_stamp()
    snap = books_status.load_snapshot()
    if snap is None:
        return {"snapshot": None, "figures": [], "as_of": stamp, "stale": []}
    snap, stale = books_status.apply_live_counts(snap, books_status.live_counts(sync))
    try:
        from toast import INPUTS_DIR
        snap = {**snap, "toast": books_status.toast_coverage(INPUTS_DIR, today)}
    except Exception:  # noqa: BLE001 - the snapshot's own Toast block then stands
        pass
    return {"snapshot": snap, "figures": books_status.figures(snap, today, stamp), "as_of": stamp, "stale": stale}


def books_action_items(books, now=None):
    """What the Operator has to do about the books, one line each, in the proposal's
    division of labour: merchant codings and a Toast login are the Operator's; the rest
    is the cycle's, so a cycle that has not run is the item."""
    now = now or datetime.now(timezone.utc)
    if books is None or books.get("snapshot") is None:
        return ["BOOKS: no snapshot yet → task zoho:books-check (the cycle writes it daily)"]
    f = {x["name"]: x["value"] for x in books["figures"]}
    items = []
    n = f.get("unmatched_merchants", 0)
    if n >= BOOKS_LEVELS["unmatched_merchants"]:
        items.append(f"BOOKS: {n} unmatched merchant line(s) → a merchants.yaml line, then task zoho:rules -- --apply "
                     "/ task zoho:feed:rules -- --apply (lines listed in section 7)")
    d = f.get("oldest_unbooked_days", 0)
    if d >= BOOKS_LEVELS["oldest_unbooked_days"]:
        items.append(f"BOOKS: oldest unbooked feed line is {d} days old → task zoho:cycle")
    m = f.get("unreconciled_months", 0)
    if m >= BOOKS_LEVELS["unreconciled_months"]:
        items.append(f"BOOKS: {m} Mercury month(s) without a reconciliation record → task zoho:reconcile -- --apply")
    t = f.get("toast_export_age_days")
    if t is None:
        items.append("BOOKS: no Toast payout export on disk → task zoho:toast-export")
    elif t >= BOOKS_LEVELS["toast_export_age_days"]:
        items.append(f"BOOKS: Toast export is {t} days old → task zoho:toast-export (a window may be needed)")
    stamp = books.get("as_of")
    if not stamp:
        items.append("BOOKS: the books cycle has never run → task books:schedule (or task zoho:cycle once)")
    else:
        try:
            at = datetime.fromisoformat(stamp)
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            age = (now - at).days
            if age >= CYCLE_STALE_DAYS:
                items.append(f"BOOKS: the books cycle last ran {age} days ago → task books:schedule / "
                             "~/Library/Logs/finance-books.log")
        except ValueError:
            items.append("BOOKS: the cycle stamp is unreadable → task zoho:cycle")
    if books.get("stale"):
        items.append(f"books: {len(books['stale'])} account(s) changed since the snapshot → task zoho:books-check")
    return items


def books_rows(books):
    """(account, uncategorized, oldest, unmatched, missing months) per live account."""
    rows = []
    for a in (books.get("snapshot") or {}).get("accounts", []):
        lines = a.get("lines") or {}
        miss = ", ".join(a.get("missing_months") or [])
        if a.get("blocked_by_uncategorized"):
            miss += " (blocked by an unbooked line)"
        rows.append((a.get("name") or a.get("short"), a.get("uncategorized", 0), a.get("oldest_unbooked") or "—",
                     len(lines.get("unmatched", [])), miss or "—"))
    return rows


def books_unmatched_lines(books):
    out = []
    for a in (books.get("snapshot") or {}).get("accounts", []):
        for s in (a.get("lines") or {}).get("unmatched", []):
            out.append(f"{a.get('name')}: {s['date']} {s['amount']:,.2f} {s['name']} → {s.get('suggestion', '')}")
    return out


def count_action_items(data):
    """Count total action items across all checks."""
    items = []

    # Transaction audit items
    audit = data["audit"]
    mc = audit["monarch_uncategorized"]
    nr = len(mc.get("needs_review", []))
    uc = len(mc.get("uncategorized", []))
    if nr > 0:
        items.append(f"{nr} Monarch transaction(s) need review → https://app.monarchmoney.com/transactions")
    if uc > 0 and uc != nr:
        items.append(f"{uc} uncategorized transaction(s) in Monarch")

    zr = audit["zoho_uncategorized"]
    ur = sum(x["count"] for x in zr.get("uncategorized", []))
    if ur > 0:
        items.append(f"{ur} uncategorized Zoho Books feed line(s) → task zoho:recon:apply / task zoho:feed:apply")

    missing = audit["recurring_check"].get("missing", [])
    if missing:
        items.append(f"{len(missing)} expected payment(s) not found")

    # Forecast items
    for acct in data["forecast"]["accounts"]:
        if acct["severity"] == "error":
            items.append(f"SHORTFALL: {acct['name']} projected ${acct['projected_balance']:,.2f}")
        elif acct["severity"] == "warning":
            items.append(f"LOW: {acct['name']} projected ${acct['projected_balance']:,.2f} (min: ${acct['min_balance']:,.2f})")
        elif acct["severity"] == "unknown":
            items.append(f"UNKNOWN: {acct['name']} balance unavailable (source down or account unmapped)")

    # Budget items
    for cat in data["budget"]["categories"]:
        if cat["status"] == "over":
            items.append(f"Over budget: {cat['name']} (${cat['actual']:,.0f} / ${cat['planned']:,.0f})")

    # Goal items
    for g in data["goals"]:
        if g["status"] == "at_risk":
            items.append(f"Goal at risk: {g['name']} ({g['pct']:.0f}% of planned)")

    # Registry gaps
    for g in data.get("gaps", []):
        tag = "GAP" if g["severity"] == "error" else "gap"
        items.append(f"{tag}: {g['message']}")

    # Account connections (Monarch credentials, Zoho bank feeds)
    for f in (data.get("sync") or {}).get("findings", []):
        tag = "SYNC" if f["severity"] == "error" else "sync"
        items.append(f"{tag}: {f['source']} {f['subject']} — {f['message']}")
    # Promotional-rate cards: use the cheap card, stop in time, autopay set up to carry
    for p in data.get("promos", []):
        line = debt_plan.promo_action_line(p)
        if line:
            items.append(line)

    # Account register: one line, not one per row — the detail is in section 6 / accounts:check
    register = data.get("register", [])
    if register:
        n_member = len(account_register.membership_errors(register))
        n_bal = len(register) - n_member
        parts = []
        if n_member:
            parts.append(f"{n_member} membership error(s)")
        if n_bal:
            parts.append(f"{n_bal} row(s) to re-render")
        items.append(f"REGISTER: {', '.join(parts)} → task accounts:check"
                     + ("" if n_member else " / task accounts:sync"))

    # The books (section 7): what only the Operator can clear, and a cycle that is not running
    items += books_action_items(data.get("books"))

    return items


def print_terminal_report(data):
    """Print consolidated report to terminal."""
    run_at = data["run_at"]

    print(f"\n{'━' * 70}")
    print(f"  {Color.BOLD}WEEKLY FINANCIAL HEALTH CHECK{Color.RESET}")
    print(f"  {run_at.strftime('%A, %B %d, %Y %I:%M %p')}")
    print(f"{'━' * 70}")

    # --- Sync banner: which balance sources are stale, before any number ---
    if data.get("sync"):
        for line in sync_warn_lines(data["sync"], color=bool(Color.RESET)):
            print(f"  {line}")
    else:
        print(f"  {Color.DIM}sync check unavailable ({data['source_status'].get('sync', 'not run')}){Color.RESET}")

    # --- Section 1: Transaction Audit ---
    audit = data["audit"]
    mc = audit["monarch_uncategorized"]
    zr = audit["zoho_uncategorized"]
    rc = audit["recurring_check"]

    print(f"\n  {Color.BOLD}1. TRANSACTION AUDIT{Color.RESET} (last {audit['days']} days)")
    print(f"  {'─' * 55}")

    # Monarch
    if mc.get("error"):
        print(f"    Monarch: {Color.DIM}skipped ({mc['error']}){Color.RESET}")
    else:
        nr = len(mc.get("needs_review", []))
        if nr == 0:
            print(f"    Monarch: {Color.GREEN}All reviewed{Color.RESET} ({mc['total_checked']} txns)")
        else:
            print(f"    Monarch: {Color.YELLOW}{nr} need review{Color.RESET} ({mc['total_checked']} txns)")

    # Zoho Books
    if zr.get("error"):
        print(f"    Zoho:    {Color.DIM}skipped ({zr['error']}){Color.RESET}")
    else:
        ur = sum(x["count"] for x in zr.get("uncategorized", []))
        if ur == 0:
            print(f"    Zoho:    {Color.GREEN}Every feed line booked{Color.RESET}")
        else:
            print(f"    Zoho:    {Color.YELLOW}{ur} uncategorized feed line(s){Color.RESET}")

    # Recurring
    missing = rc.get("missing", [])
    found = rc.get("found", [])
    if missing:
        print(f"    Bills:   {Color.BOLD_RED}{len(missing)} missing{Color.RESET}, {len(found)} confirmed")
        for p in missing:
            print(f"             - {p['name']}: ${p['amount']:,.2f}")
    elif found:
        print(f"    Bills:   {Color.GREEN}All {len(found)} confirmed{Color.RESET}")

    # --- Section 2: Account Health ---
    forecast = data["forecast"]
    print(f"\n  {Color.BOLD}2. ACCOUNT HEALTH{Color.RESET} (30-day forecast)")
    print(f"  {'─' * 55}")

    for acct in forecast["accounts"]:
        if acct["severity"] == "error":
            status = f"{Color.BOLD_RED}SHORTFALL{Color.RESET}"
        elif acct["severity"] == "warning":
            status = f"{Color.YELLOW}LOW{Color.RESET}"
        elif acct["severity"] == "unknown":
            status = f"{Color.YELLOW}UNKNOWN{Color.RESET}"
        else:
            status = f"{Color.GREEN}OK{Color.RESET}"

        acct_label = acct["name"]
        if acct.get("last4"):
            acct_label += f" (..{acct['last4']})"

        print(f"    {acct_label:<35} ${acct['projected_balance']:>10,.2f}  {status}")

    summary = forecast["summary"]
    net = summary["net_position"]
    net_color = Color.GREEN if net >= 0 else Color.BOLD_RED
    print(f"    {'─' * 55}")
    print(f"    {'Net Position':<35} {net_color}${net:>10,.2f}{Color.RESET}")

    # --- Section 3: Budget ---
    budget = data["budget"]
    print(f"\n  {Color.BOLD}3. BUDGET STATUS{Color.RESET} ({budget['month_pct']:.0f}% through month)")
    print(f"  {'─' * 55}")

    problem_cats = [c for c in budget["categories"] if c["status"] in ("over", "trending_over")]
    ok_cats = [c for c in budget["categories"] if c["status"] not in ("over", "trending_over")]

    if problem_cats:
        for c in problem_cats:
            if c["status"] == "over":
                status = f"{Color.BOLD_RED}OVER{Color.RESET}"
            else:
                status = f"{Color.YELLOW}TRENDING OVER{Color.RESET}"
            print(f"    {c['name']:<25} ${c['actual']:>8,.0f} / ${c['planned']:>8,.0f}  {status}")

    if ok_cats:
        ok_count = len(ok_cats)
        print(f"    {Color.GREEN}{ok_count} other categorie(s) on pace{Color.RESET}")

    if not budget["categories"]:
        print(f"    {Color.DIM}No budgeted categories found{Color.RESET}")

    # --- Section 4: Goals ---
    goals = data["goals"]
    print(f"\n  {Color.BOLD}4. GOAL PROGRESS{Color.RESET}")
    print(f"  {'─' * 55}")

    if not goals:
        print(f"    {Color.DIM}No active goals found{Color.RESET}")
    else:
        for g in goals:
            if g["status"] == "on_track":
                status = f"{Color.GREEN}ON TRACK{Color.RESET}"
            elif g["status"] == "behind":
                status = f"{Color.YELLOW}BEHIND{Color.RESET}"
            else:
                status = f"{Color.BOLD_RED}AT RISK{Color.RESET}"
            print(f"    {g['name']:<25} ${g['actual']:>8,.0f} / ${g['planned']:>8,.0f}  {status}")

    # --- Section 5: Registry Gaps ---
    gaps = data.get("gaps", [])
    print(f"\n  {Color.BOLD}5. REGISTRY GAPS{Color.RESET} (what the forecast cannot see)")
    print(f"  {'─' * 55}")
    print(format_gaps(gaps, color=sys.stdout.isatty()))

    # --- Section 6: Account Register ---
    register = data.get("register", [])
    print(f"\n  {Color.BOLD}6. ACCOUNT REGISTER{Color.RESET} (Bills sheet ↔ payments.yaml ↔ Monarch / Zoho Books)")
    print(f"  {'─' * 55}")
    print(account_register.format_errors(register, color=sys.stdout.isatty()))

    # --- Section 7: Books ---
    books = data.get("books") or {}
    print(f"\n  {Color.BOLD}7. BOOKS{Color.RESET} (Zoho Books backlog as Clearspan sees it)")
    print(f"  {'─' * 55}")
    if books.get("snapshot") is None:
        print(f"    {Color.DIM}no snapshot yet — task zoho:books-check{Color.RESET}")
    else:
        print("    " + "   ".join(f"{f['name']}={f['value']} {f['unit']}" for f in books["figures"]))
        print(f"    cycle last ran: {books.get('as_of') or 'never'}")
        for name, unc, oldest, unmatched, miss in books_rows(books):
            if unc or miss != "—":
                print(f"    {name[:44]:44s} {unc:>3} unbooked  oldest {oldest}  {unmatched} unmatched  missing {miss}")
        for line in books_unmatched_lines(books):
            print(f"      {line}")

    # --- Action Items ---
    items = count_action_items(data)
    print(f"\n{'━' * 70}")
    if items:
        print(f"  {Color.BOLD}ACTION ITEMS ({len(items)}){Color.RESET}")
        for i, item in enumerate(items, 1):
            print(f"    {i}. {item}")
    else:
        print(f"  {Color.GREEN}No action items — finances are healthy!{Color.RESET}")
    print(f"{'━' * 70}")


def books_section_html(books):
    """Section 7 for the email: the four figures against their levels, then the accounts
    with anything unbooked or unreconciled, then the unmatched lines with the
    merchants.yaml line to add."""
    td = 'style="padding: 6px 8px; border: 1px solid #e5e7eb;"'
    th = 'style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;"'
    if not books or books.get("snapshot") is None:
        return ('<h3 style="color: #1f2937;">Books</h3>'
                '<p style="color: #6b7280; margin-bottom: 16px;">No books snapshot yet — <code>task zoho:books-check</code>; '
                'the books cycle writes it daily once <code>task books:schedule</code> is installed.</p>')
    fig_rows = ""
    for f in books["figures"]:
        level = BOOKS_LEVELS.get(f["name"])
        red = level is not None and f["value"] >= level
        fig_rows += (f'<tr style="background: {"#fee2e2" if red else "#ffffff"};">'
                     f'<td {td}>{f["name"]}</td>'
                     f'<td {td.replace("1px solid", "1px solid").replace(";", "; text-align: right;", 1)}>{f["value"]} {f["unit"]}</td>'
                     f'<td {td}>{"above " + str(level) if level is not None else ""}</td></tr>\n')
    acct_rows = ""
    for name, unc, oldest, unmatched, miss in books_rows(books):
        if not unc and miss == "—":
            continue
        acct_rows += (f'<tr><td {td}>{name}</td><td {td}>{unc}</td><td {td}>{oldest}</td>'
                      f'<td {td}>{unmatched}</td><td {td}>{miss}</td></tr>\n')
    acct_html = ""
    if acct_rows:
        acct_html = (f'<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">'
                     f'<tr style="background: #f3f4f6;"><th {th}>Account</th><th {th}>Unbooked</th><th {th}>Oldest</th>'
                     f'<th {th}>Unmatched</th><th {th}>Months without a record</th></tr>\n{acct_rows}</table>')
    unmatched = books_unmatched_lines(books)
    unmatched_html = ""
    if unmatched:
        unmatched_html = ('<p style="color: #374151; font-size: 13px; margin-bottom: 4px;">Unmatched lines — add the pattern, then '
                          '<code>task zoho:rules -- --apply</code> / <code>task zoho:feed:rules -- --apply</code>:</p>'
                          '<ul style="color: #374151; font-size: 13px; padding-left: 20px; margin-top: 0;">'
                          + "".join(f"<li>{u}</li>" for u in unmatched) + "</ul>")
    return f"""
<h3 style="color: #1f2937;">Books (Zoho Books backlog)</h3>
<p style="color: #6b7280; font-size: 13px;">Cycle last ran: {books.get("as_of") or "never"}. Snapshot read against the live feed counts; <code>task zoho:books-check</code> for the full breakdown.</p>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;"><th {th}>Figure</th><th {th}>Value</th><th {th}>Level</th></tr>
{fig_rows}</table>
{acct_html}{unmatched_html}"""


def build_health_email_html(data):
    """Build HTML email for the weekly health report.

    Returns:
        tuple: (subject, html_body)
    """
    run_at = data["run_at"]
    items = count_action_items(data)

    # Determine overall status for subject line
    has_errors = any(a["severity"] == "error" for a in data["forecast"]["accounts"])
    has_over_budget = any(c["status"] == "over" for c in data["budget"]["categories"])

    if has_errors:
        status_emoji = "ALERT"
        header_color = "#dc2626"
    elif items:
        status_emoji = "REVIEW"
        header_color = "#d97706"
    else:
        status_emoji = "HEALTHY"
        header_color = "#16a34a"

    subject = f"[{status_emoji}] Weekly Financial Health — {run_at.strftime('%b %d, %Y')}"

    # Build account health rows
    acct_rows = ""
    for acct in data["forecast"]["accounts"]:
        if acct["severity"] == "error":
            bg = "#fee2e2"
            weight = "font-weight: bold;"
        elif acct["severity"] in ("warning", "unknown"):
            bg = "#fef9c3"
            weight = ""
        else:
            bg = "#ffffff"
            weight = ""

        acct_label = acct["name"]
        if acct.get("last4"):
            acct_label += f" (..{acct['last4']})"

        acct_rows += (
            f'<tr style="background: {bg}; {weight}">'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">{acct_label}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${acct["current_balance"]:,.2f}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${acct["projected_balance"]:,.2f}</td>'
            f'</tr>\n'
        )

    # Build budget rows (only problem categories + summary)
    budget_rows = ""
    problem_cats = [c for c in data["budget"]["categories"] if c["status"] in ("over", "trending_over")]
    for c in problem_cats:
        bg = "#fee2e2" if c["status"] == "over" else "#fef9c3"
        status = "OVER" if c["status"] == "over" else "TRENDING"
        budget_rows += (
            f'<tr style="background: {bg};">'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">{c["name"]}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${c["actual"]:,.0f}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${c["planned"]:,.0f}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: center;">{status}</td>'
            f'</tr>\n'
        )
    ok_count = len(data["budget"]["categories"]) - len(problem_cats)
    if ok_count > 0:
        budget_rows += (
            f'<tr style="background: #f0fdf4;">'
            f'<td colspan="4" style="padding: 6px 8px; border: 1px solid #e5e7eb; color: #16a34a;">'
            f'{ok_count} other categories on pace</td></tr>\n'
        )

    # Build goal rows
    goal_rows = ""
    for g in data["goals"]:
        if g["status"] == "on_track":
            color = "#16a34a"
            label = "ON TRACK"
        elif g["status"] == "behind":
            color = "#d97706"
            label = "BEHIND"
        else:
            color = "#dc2626"
            label = "AT RISK"
        goal_rows += (
            f'<tr>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">{g["name"]}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${g["actual"]:,.0f}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">${g["planned"]:,.0f}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: center; color: {color};">{label}</td>'
            f'</tr>\n'
        )

    # Registry gaps HTML
    gap_rows = ""
    for g in data.get("gaps", []):
        bg = "#fee2e2" if g["severity"] == "error" else "#fef9c3"
        fix = f'<br><span style="color: #6b7280; font-size: 12px;">fix: {g["fix"]}</span>' if g.get("fix") else ""
        gap_rows += (
            f'<tr style="background: {bg};">'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; white-space: nowrap;">{g["kind"]}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">{g["message"]}{fix}</td>'
            f'</tr>\n'
        )
    if gap_rows:
        gaps_html = f"""
<h3 style="color: #1f2937;">Registry Gaps ({len(data.get("gaps", []))})</h3>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Kind</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Gap</th>
</tr>
{gap_rows}</table>
"""
    else:
        gaps_html = '<p style="color: #16a34a; margin-bottom: 16px;">Registry gaps: none</p>'

    # Account register HTML
    reg_rows = ""
    for e in sorted(data.get("register", []), key=lambda e: (e["kind"], e["message"])):
        fix = f'<br><span style="color: #6b7280; font-size: 12px;">fix: {e["fix"]}</span>' if e.get("fix") else ""
        reg_rows += (
            f'<tr style="background: #fee2e2;">'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb; white-space: nowrap;">{e["kind"]}</td>'
            f'<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">{e["message"]}{fix}</td>'
            f'</tr>\n'
        )
    if reg_rows:
        register_html = f"""
<h3 style="color: #1f2937;">Account Register ({len(data.get("register", []))})</h3>
<p style="color: #6b7280; font-size: 13px;">payments.yaml ↔ Monarch / Zoho Books; the Bills sheet is rendered from payments.yaml. <code>task accounts:check</code> for the live list; <code>task accounts:sync</code> re-renders the sheet.</p>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Kind</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Error</th>
</tr>
{reg_rows}</table>
"""
    else:
        register_html = '<p style="color: #16a34a; margin-bottom: 16px;">Account register: one-to-one</p>'

    books_html = books_section_html(data.get("books"))

    # Action items HTML
    action_html = ""
    if items:
        action_items = "".join(f"<li style='margin-bottom: 4px;'>{item}</li>" for item in items)
        action_html = f"""
        <h3 style="color: #1f2937; margin-top: 24px;">Action Items ({len(items)})</h3>
        <ul style="color: #374151; padding-left: 20px;">{action_items}</ul>
        """
    else:
        action_html = '<p style="color: #16a34a; font-weight: bold; margin-top: 24px;">No action items — finances are healthy!</p>'

    # Transaction audit summary
    audit = data["audit"]
    mc = audit["monarch_uncategorized"]
    zr = audit["zoho_uncategorized"]
    rc = audit["recurring_check"]
    nr = len(mc.get("needs_review", []))
    ur = sum(x["count"] for x in zr.get("uncategorized", []))
    missing_count = len(rc.get("missing", []))
    found_count = len(rc.get("found", []))

    audit_color = "#16a34a" if (nr == 0 and ur == 0 and missing_count == 0) else "#d97706"

    html = f"""<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: #f9fafb;">
<div style="max-width: 640px; margin: 0 auto;">

<h2 style="color: {header_color}; margin-bottom: 4px;">Weekly Financial Health — {status_emoji}</h2>
<p style="color: #6b7280; margin-top: 0;">{run_at.strftime('%A, %B %d, %Y')}</p>
{sync_banner_html(data["sync"]) if data.get("sync") else '<p style="color: #6b7280; font-size: 13px;">Account sync check unavailable.</p>'}

<h3 style="color: #1f2937;">Transaction Audit</h3>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">Monarch — needs review</td>
<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right; color: {audit_color};">{nr}</td>
</tr>
<tr>
<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">Zoho Books — uncategorized feed lines</td>
<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">{ur}</td>
</tr>
<tr>
<td style="padding: 6px 8px; border: 1px solid #e5e7eb;">Recurring bills — confirmed / missing</td>
<td style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">{found_count} / {missing_count}</td>
</tr>
</table>

<h3 style="color: #1f2937;">Account Health (30-day forecast)</h3>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Account</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Current</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Projected</th>
</tr>
{acct_rows}</table>

<h3 style="color: #1f2937;">Budget ({data['budget']['month_pct']:.0f}% through month)</h3>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Category</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Spent</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Budget</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: center;">Status</th>
</tr>
{budget_rows}</table>

<h3 style="color: #1f2937;">Goal Progress</h3>
<table style="width: 100%; border-collapse: collapse; margin-bottom: 16px;">
<tr style="background: #f3f4f6;">
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: left;">Goal</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Actual</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: right;">Planned</th>
<th style="padding: 6px 8px; border: 1px solid #e5e7eb; text-align: center;">Status</th>
</tr>
{goal_rows if goal_rows else '<tr><td colspan="4" style="padding: 6px 8px; border: 1px solid #e5e7eb; color: #9ca3af;">No active goals</td></tr>'}
</table>

{gaps_html}
{register_html}
{books_html}
{action_html}

<p style="color: #9ca3af; font-size: 12px; margin-top: 24px;">Generated by Banking Payment Forecaster</p>
</div>
</body>
</html>"""

    return subject, html


async def main_async(args):
    """Async entry point."""
    if args.weekly_guard:
        if not args.email:
            print("Error: --weekly-guard only makes sense with --email", file=sys.stderr)
            sys.exit(2)
        if not weekly_guard_should_send():
            last = LAST_SENT_FILE.read_text().strip()
            print(f"Weekly guard: report already sent {last}; nothing to do.")
            return

    print("Gathering financial data...", end=" ", flush=True)
    data = await gather_all_data()
    print("done\n")

    # Always print terminal report
    print_terminal_report(data)

    # Email / dry-run
    if args.email or args.dry_run:
        if not _has_email:
            print("\nError: alert_email.py module not found. Cannot send emails.", file=sys.stderr)
            sys.exit(1)

        subject, html = build_health_email_html(data)

        if args.dry_run:
            export_preview(html, filename="health_preview.html")
        elif args.email:
            smtp_config = get_smtp_config()
            recipient = get_alert_recipient()
            send_email(subject, html, recipient, smtp_config)
            print(f"\nReport emailed to {recipient}")
            if args.weekly_guard:
                weekly_guard_record_sent()


def main():
    parser = argparse.ArgumentParser(
        description="Weekly financial health check — consolidated report"
    )
    parser.add_argument(
        "--email", action="store_true",
        help="Send HTML email report"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Save HTML report to health_preview.html"
    )
    parser.add_argument(
        "--weekly-guard", action="store_true",
        help="With --email: send only if the last send was >= 6 days ago (for a daily launchd trigger)"
    )
    args = parser.parse_args()

    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
