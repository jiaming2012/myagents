#!/usr/bin/env python3
"""The Monarch Dashboard as a Clearspan Source: a Model Context Protocol server over
stdio, started by Clearspan as a child process (clearspan ADR 0005), beside
mcp_server.py, the Finance Source. In Clearspan one Source is one Dashboard; this one
answers "is Monarch Money in good order?" and nothing else.

Key Indicators:
  uncategorized_transactions  transactions in Monarch's own Uncategorized category, all
                              time, as the app's Uncategorized filter counts them
                              (unit transactions; as_of = when Monarch was asked)
  needs_review_transactions   transactions Monarch flags "needs review", the queue behind
                              the app's "Let's review some transactions" banner, dated in
                              the last NEEDS_REVIEW_DAYS (365). A different set from the
                              category above: a transaction can be categorized and still
                              flagged, or sit in Uncategorized unflagged. The API has no
                              needs-review filter, so the count walks the window a page
                              at a time (unit transactions; as_of = when Monarch was asked)
  hours_since_sync            hours since the newest sync on any live linked account
                              (unit hours; as_of = that sync itself, so Clearspan's Run
                              Limit judges the sync and not this server)
  unsynced_accounts           live linked accounts that are disconnected, need
                              re-authentication, or have not synced in UNSYNCED_HOURS (24)
                              (unit accounts; as_of = when Monarch was asked)

Live means not parked: manual, hidden, deactivated and sync-disabled accounts are left
out, the same reading sync_status takes. A figure whose source cannot be read is left
out, never invented, so Clearspan's freshness rule can flag it.

Usage:
    python monarch_server.py                 # speaks MCP on stdin/stdout; logs to stderr

Register it in Clearspan with command `python`, arguments `monarch_server.py`, and this
directory. The account list is the one sync_status caches (.sync_status_cache.json, 30
minutes), shared with the Finance Source so two Sources cost one Monarch call; the
uncategorized and needs-review counts are cached the same way in .monarch_source_cache.json. Secrets, the
Monarch session and the caches live in DATA_DIR ($FINANCE_TOOLS_DATA, default this
directory), like every other command here.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer

from mcp_server import READ_ONLY, SOURCE_TIMEOUT_SECONDS, cached
from sync_status import DATA_DIR, MONARCH_FIX, monarch_is_parked

CACHE_FILE = DATA_DIR / ".monarch_source_cache.json"
UNSYNCED_HOURS = 24  # "verified in the last 24 hours": the Operator's own words
MAX_PAGE = 100
NEEDS_REVIEW_DAYS = 365   # the flag has no filter of its own, so the count walks this window
REVIEW_PAGE = 500         # transactions per call while walking it
REVIEW_MAX_PAGES = 12     # 6,000 transactions: a cap, not a target; the figure says if it hit


# --- the figures (pure; tested) ------------------------------------------------------


def parse_moment(value) -> datetime | None:
    """An ISO 8601 / RFC 3339 string -> aware datetime (naive read as UTC), or None."""
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def live_accounts(accounts: list[dict]) -> list[dict]:
    """Linked accounts Monarch should be syncing: not manual, hidden, deactivated or
    sync-disabled (sync_status's parked rule). Over slimmed accounts."""
    return [a for a in accounts if not monarch_is_parked(a)]


def last_sync(accounts: list[dict]) -> datetime | None:
    """The newest sync Monarch reports on any live account; None when no live account
    carries a moment."""
    moments = [m for m in (parse_moment(a.get("updated")) for a in live_accounts(accounts)) if m]
    return max(moments, default=None)


def hours_between(earlier: datetime, now: datetime) -> float:
    """Hours from `earlier` to `now`, one decimal, never negative (clock skew)."""
    return round(max(0.0, (now - earlier).total_seconds() / 3600), 1)


def unsynced(accounts: list[dict], now: datetime, limit_hours: int = UNSYNCED_HOURS) -> list[dict[str, Any]]:
    """The live accounts the figure counts, oldest sync first, each with its reason: the
    connection is disconnected or needs re-authentication (sync_status's error rules), or
    the account has not synced within `limit_hours`, or never."""
    out: list[dict[str, Any]] = []
    for a in live_accounts(accounts):
        at = parse_moment(a.get("updated"))
        age = hours_between(at, now) if at else None
        if a.get("disconnected_at"):
            reason = f"disconnected from {a.get('provider') or 'the data provider'} on {str(a['disconnected_at'])[:10]}"
        elif a.get("update_required"):
            reason = "needs re-authentication in Monarch"
        elif at is None:
            reason = "never synced"
        elif age > limit_hours:
            reason = f"not synced in {limit_hours}h"
        else:
            continue
        out.append({"name": a.get("name"), "institution": a.get("institution") or a.get("provider") or "",
                    "reason": reason, "last_sync": at.isoformat() if at else None, "hours_since_sync": age})
    out.sort(key=lambda r: (r["hours_since_sync"] is not None, -(r["hours_since_sync"] or 0)))
    return out


def uncategorized_category(categories: list[dict]) -> str | None:
    """The id of Monarch's system Uncategorized category, by its system key or its name."""
    for c in categories:
        if c.get("systemCategory") == "uncategorized" or (c.get("name") or "").strip().lower() == "uncategorized":
            return c.get("id")
    return None


def uncategorized_total(page: dict | None) -> int | None:
    """The totalCount a transactions page carries, or None."""
    try:
        return int(page["allTransactions"]["totalCount"])
    except (KeyError, TypeError, ValueError):
        return None


def needs_review_floor(today: date, days: int = NEEDS_REVIEW_DAYS) -> date:
    """The oldest date the needs-review count looks at."""
    return today - timedelta(days=days)


def count_needs_review(rows: list[dict]) -> int:
    """How many of these transactions Monarch flags needsReview."""
    return sum(1 for t in rows if t.get("needsReview"))


def slim_transaction(t: dict) -> dict[str, Any]:
    return {"id": t.get("id"), "date": t.get("date"), "amount": t.get("amount"), "pending": bool(t.get("pending")),
            "merchant": (t.get("merchant") or {}).get("name"), "account": (t.get("account") or {}).get("displayName"),
            "description": t.get("plaidName"), "needs_review": bool(t.get("needsReview"))}


def figures(accounts: list[dict] | None, accounts_at: str | None, uncategorized: int | None,
            uncategorized_at: str | None, now: datetime, limit_hours: int = UNSYNCED_HOURS,
            needs_review: int | None = None, needs_review_at: str | None = None) -> list[dict[str, Any]]:
    """The key_indicators answer, in the shape Clearspan reads. `accounts` is None when
    Monarch's account list could not be read, `uncategorized` / `needs_review` None when
    that count could not; each figure that rests on a missing source is left out."""
    out: list[dict[str, Any]] = []
    if uncategorized is not None:
        out.append({"name": "uncategorized_transactions", "value": uncategorized, "unit": "transactions",
                    "as_of": uncategorized_at or now.isoformat()})
    if needs_review is not None:
        out.append({"name": "needs_review_transactions", "value": needs_review, "unit": "transactions",
                    "as_of": needs_review_at or now.isoformat()})
    if accounts is not None:
        sync = last_sync(accounts)
        if sync is not None:
            out.append({"name": "hours_since_sync", "value": hours_between(sync, now), "unit": "hours",
                        "as_of": sync.isoformat()})
        out.append({"name": "unsynced_accounts", "value": len(unsynced(accounts, now, limit_hours)),
                    "unit": "accounts", "as_of": accounts_at or now.isoformat()})
    return out


# --- the sources ---------------------------------------------------------------------


async def _accounts() -> dict:
    """sync_status's Monarch account list, from its shared 30-minute cache:
    {"accounts", "error", "fetched_at", "from_cache"}. collect never raises; a hang is
    turned into an error here so one round's outage never holds Clearspan's report."""
    from sync_status import collect
    try:
        result = await asyncio.wait_for(collect(sources=("monarch",)), SOURCE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return {"accounts": [], "error": f"no answer within {SOURCE_TIMEOUT_SECONDS:.0f}s", "fetched_at": None}
    return result["monarch"]


async def _client():
    from monarch_client import get_monarch_client
    mm = await get_monarch_client()
    if mm is None:
        raise RuntimeError("no Monarch session (run: task finance:balances:login)")
    return mm


async def _uncategorized_page(limit: int) -> dict:
    """A page of the Uncategorized category, newest first, with its totalCount."""
    from monarch_client import auth_error_message, is_auth_error
    mm = await _client()
    try:
        cat = uncategorized_category((await mm.get_transaction_categories()).get("categories", []))
        if cat is None:
            raise RuntimeError("Monarch lists no Uncategorized category")
        return await mm.get_transactions(limit=limit, category_ids=[cat])
    except Exception as e:
        if is_auth_error(e):
            raise RuntimeError(auth_error_message()) from e
        raise


async def _count_uncategorized() -> int:
    total = uncategorized_total(await _uncategorized_page(1))
    if total is None:
        raise RuntimeError("Monarch's answer carried no totalCount")
    return total


async def _uncategorized() -> dict:
    return await cached("uncategorized", _count_uncategorized, path=CACHE_FILE)


async def _review_pages(since: date, want: int | None = None):
    """Yield the window's transactions newest first, REVIEW_PAGE at a time, until the
    window is exhausted, `want` flagged ones have been seen, or REVIEW_MAX_PAGES."""
    from monarch_client import auth_error_message, is_auth_error
    mm = await _client()
    offset, flagged = 0, 0
    for _ in range(REVIEW_MAX_PAGES):
        try:
            d = await mm.get_transactions(limit=REVIEW_PAGE, offset=offset, start_date=since.isoformat(),
                                          end_date=date.today().isoformat())
        except Exception as e:
            if is_auth_error(e):
                raise RuntimeError(auth_error_message()) from e
            raise
        rows = (d.get("allTransactions") or {}).get("results") or []
        yield rows
        flagged += count_needs_review(rows)
        if len(rows) < REVIEW_PAGE or (want is not None and flagged >= want):
            return
        offset += REVIEW_PAGE


async def _count_needs_review() -> int:
    total = 0
    async for rows in _review_pages(needs_review_floor(date.today())):
        total += count_needs_review(rows)
    return total


async def _needs_review() -> dict:
    return await cached("needs_review", _count_needs_review, path=CACHE_FILE)


def _json(v: Any) -> str:
    return json.dumps(v, default=str)


# --- the server ----------------------------------------------------------------------

# Warnings only: at INFO the Monarch client's GraphQL library logs every response body,
# and Clearspan echoes a Source's stderr to its console.
server = MCPServer("monarch", version="0.1", log_level="WARNING")
logging.getLogger("gql").setLevel(logging.WARNING)


@server.tool(description="The figures this Source reports: uncategorized_transactions (transactions in "
             "Monarch's Uncategorized category, all time); needs_review_transactions (transactions "
             f"Monarch flags needs-review, dated in the last {NEEDS_REVIEW_DAYS} days: the app's review "
             "queue, a different set from the category); hours_since_sync (hours since the newest "
             "sync on any live linked account, whose as_of is that sync); unsynced_accounts (live "
             f"linked accounts disconnected, needing re-authentication, or not synced in {UNSYNCED_HOURS} "
             "hours). Manual, hidden, deactivated and sync-disabled accounts are left out. A figure "
             "whose source cannot be read is left out.", structured_output=False)
async def key_indicators() -> str:
    with contextlib.redirect_stdout(sys.stderr):
        now = datetime.now(timezone.utc)
        accounts, unc, rev = await asyncio.gather(_accounts(), _uncategorized(), _needs_review())
        return _json(figures(None if accounts.get("error") else accounts["accounts"], accounts.get("fetched_at"),
                             unc["value"], unc["computed_at"] if unc["value"] is not None else None, now,
                             needs_review=rev["value"],
                             needs_review_at=rev["computed_at"] if rev["value"] is not None else None))


@server.tool(description="The accounts behind unsynced_accounts, oldest sync first, each with its reason "
             "(disconnected, needs re-authentication, never synced, or not synced within the limit), "
             "its last sync and the fix. From the account list sync_status caches for 30 minutes.",
             annotations=READ_ONLY, structured_output=False)
async def unsynced_accounts() -> str:
    with contextlib.redirect_stdout(sys.stderr):
        now = datetime.now(timezone.utc)
        accounts = await _accounts()
        return _json({"as_of": accounts.get("fetched_at"), "error": accounts.get("error"),
                      "limit_hours": UNSYNCED_HOURS, "fix": MONARCH_FIX,
                      "accounts": unsynced(accounts.get("accounts") or [], now)})


@server.tool(description="The newest `limit` (1-100, default 25) transactions in Monarch's Uncategorized "
             "category, with the category's total: date, amount, merchant, account, the bank's "
             "description, pending and needs-review flags. Asks Monarch each time. Categorize them "
             "with task finance:categorize.", annotations=READ_ONLY, structured_output=False)
async def uncategorized_transactions(limit: int = 25) -> str:
    if not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
    with contextlib.redirect_stdout(sys.stderr):
        page = await asyncio.wait_for(_uncategorized_page(limit), SOURCE_TIMEOUT_SECONDS)
        rows = [slim_transaction(t) for t in (page.get("allTransactions") or {}).get("results") or []]
        return _json({"total": uncategorized_total(page), "transactions": rows})


@server.tool(description="The newest `limit` (1-100, default 25) transactions Monarch flags needs-review, "
             f"dated in the last {NEEDS_REVIEW_DAYS} days, with the window's total: date, amount, merchant, "
             "account, the bank's description, pending flag. Asks Monarch each time (a page per 500 "
             "transactions walked). Work the queue with task finance:categorize.",
             annotations=READ_ONLY, structured_output=False)
async def needs_review_transactions(limit: int = 25) -> str:
    if not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
    with contextlib.redirect_stdout(sys.stderr):
        async def walk():
            rows: list[dict] = []
            async for page in _review_pages(needs_review_floor(date.today()), want=limit):
                rows += [slim_transaction(t) for t in page if t.get("needsReview")]
            return rows
        rows = await asyncio.wait_for(walk(), SOURCE_TIMEOUT_SECONDS)
        total = await _needs_review()
        return _json({"since": needs_review_floor(date.today()).isoformat(), "total": total["value"],
                      "transactions": rows[:limit]})


if __name__ == "__main__":
    server.run("stdio")
