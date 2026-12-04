"""Mercury bank-feed integration: REST client + local JSON cache.

Two endpoints from Mercury's REST API:
  GET /accounts                                — list bank accounts under the org
  GET /account/{accountId}/transactions        — list transactions (paginated)

Auth is a Bearer token from the env var MERCURY_API_TOKEN. Read-only tokens
are sufficient and don't require IP whitelisting. Obtain one from Mercury UI
→ org menu → All Settings → Tokens.

A local JSON cache at inputs/.mercury_cache.json serves repeated verify runs
without re-hitting the API. Keyed by (account_id, start, end). Atomic write
via tmp + rename so an interrupted run doesn't corrupt the cache.

The deposit matcher (resolve_postedAt) is layered on top: given a built Deposit,
it finds the Mercury transaction with matching TOAST search + amount + date
window and returns the authoritative postedAt.
"""
from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from toast import INPUTS_DIR, ROOT  # noqa: E402

load_dotenv(ROOT / ".env")

MERCURY_API_BASE = "https://api.mercury.com/api/v1"
DEFAULT_TOAST_ACCOUNT_NAME_SUBSTRING = "Mercury: Income"
CACHE_FILE = INPUTS_DIR / ".mercury_cache.json"
CACHE_SCHEMA_VERSION = 1
DEFAULT_CACHE_FRESHNESS_HOURS = 24


class MercuryError(Exception):
    """Any Mercury-side failure: auth, network, ambiguous resolution, etc."""


# ---------- credential loader ----------

def load_mercury_token() -> str:
    token = os.getenv("MERCURY_API_TOKEN")
    if not token:
        raise MercuryError(
            "MERCURY_API_TOKEN is not set. Obtain a read-only token from\n"
            "  Mercury UI -> org menu -> All Settings -> Tokens\n"
            "and add it to finance-tools/.env as:\n"
            "  MERCURY_API_TOKEN=secret-token:mercury_production_wma_..."
        )
    return token


# ---------- REST client ----------

class MercuryClient:
    """Thin paginated wrapper around the two endpoints we use.

    Uses stdlib urllib so no new top-level dependency. Page size is 1000
    (Mercury's max); pagination is offset-based.
    """

    PAGE_SIZE = 1000

    def __init__(self, token: str | None = None, base_url: str = MERCURY_API_BASE):
        self._token = token or load_mercury_token()
        self._base_url = base_url.rstrip("/")

    def _request(self, path: str, query: dict | None = None) -> dict:
        url = f"{self._base_url}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise MercuryError(
                    "Mercury rejected the token (401 Unauthorized). The token is "
                    "invalid or revoked. Regenerate at:\n"
                    "  Mercury UI -> org menu -> All Settings -> Tokens"
                ) from e
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise MercuryError(f"Mercury {e.code} {e.reason}: {body[:500]}") from e
        except urllib.error.URLError as e:
            raise MercuryError(f"Mercury network error: {e.reason}") from e

    def list_accounts(self) -> list[dict]:
        """Fetch every account under the org (one page handles ~all real-world cases)."""
        return self._request("/accounts").get("accounts", [])

    def list_transactions(self, account_id: str, start: date, end: date) -> list[dict]:
        """Paginate through every transaction in the [start, end] window."""
        out: list[dict] = []
        offset = 0
        while True:
            page = self._request(
                f"/account/{account_id}/transactions",
                query={
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "limit": self.PAGE_SIZE,
                    "offset": offset,
                },
            )
            txns = page.get("transactions", [])
            out.extend(txns)
            if len(txns) < self.PAGE_SIZE:
                break
            offset += self.PAGE_SIZE
        return out


# ---------- account resolution ----------

def resolve_toast_account_id(
    client: MercuryClient,
    name_substring: str = DEFAULT_TOAST_ACCOUNT_NAME_SUBSTRING,
) -> str:
    """Find the Mercury account ID Toast deposits land in.

    Resolution order:
      1. MERCURY_INCOME_ACCOUNT_ID env var (explicit override)
      2. List accounts, return the single match for `name_substring`
      3. Raise MercuryError naming all candidates if zero or multiple
    """
    explicit = os.getenv("MERCURY_INCOME_ACCOUNT_ID")
    if explicit:
        return explicit

    accounts = client.list_accounts()
    matches = [a for a in accounts if name_substring in (a.get("name") or "")]
    if len(matches) == 1:
        return matches[0]["id"]

    listing = "\n".join(
        f"  - id={a.get('id')!r:<40}  name={a.get('name')!r}"
        for a in accounts
    )
    if not matches:
        raise MercuryError(
            f"No Mercury account name contains {name_substring!r}. Set "
            f"MERCURY_INCOME_ACCOUNT_ID explicitly in .env. Available:\n{listing}"
        )
    raise MercuryError(
        f"{len(matches)} Mercury accounts match {name_substring!r}. Set "
        f"MERCURY_INCOME_ACCOUNT_ID explicitly in .env. Available:\n{listing}"
    )


# ---------- local cache ----------

@dataclass
class CachedEntry:
    fetched_at: datetime
    transactions: list[dict]


class MercuryCache:
    """JSON file at inputs/.mercury_cache.json. Keyed by (account_id, start, end).

    Schema:
      {
        "version": 1,
        "entries": {
          "<accountId>": {
            "<start>__<end>": {
              "fetched_at": "<iso8601 UTC>",
              "transactions": [ ... ]
            }
          }
        }
      }
    """

    def __init__(self, path: Path = CACHE_FILE):
        self._path = path

    def _read(self) -> dict:
        if not self._path.exists():
            return {"version": CACHE_SCHEMA_VERSION, "entries": {}}
        try:
            data = json.loads(self._path.read_text())
        except (json.JSONDecodeError, OSError):
            # Corrupted or unreadable — treat as empty so a re-fetch heals it.
            return {"version": CACHE_SCHEMA_VERSION, "entries": {}}
        if data.get("version") != CACHE_SCHEMA_VERSION:
            return {"version": CACHE_SCHEMA_VERSION, "entries": {}}
        return data

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: write to tmp in same dir, then rename.
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self._path.parent, delete=False, suffix=".tmp"
        ) as tmp:
            json.dump(data, tmp, indent=2, sort_keys=True)
            tmp_path = Path(tmp.name)
        tmp_path.replace(self._path)

    @staticmethod
    def _key(start: date, end: date) -> str:
        return f"{start.isoformat()}__{end.isoformat()}"

    def get(self, account_id: str, start: date, end: date) -> CachedEntry | None:
        data = self._read()
        entry = data.get("entries", {}).get(account_id, {}).get(self._key(start, end))
        if not entry:
            return None
        return CachedEntry(
            fetched_at=datetime.fromisoformat(entry["fetched_at"]),
            transactions=entry["transactions"],
        )

    def put(
        self,
        account_id: str,
        start: date,
        end: date,
        transactions: list[dict],
    ) -> None:
        data = self._read()
        per_account = data.setdefault("entries", {}).setdefault(account_id, {})
        per_account[self._key(start, end)] = {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "transactions": transactions,
        }
        self._write(data)

    @staticmethod
    def is_fresh(entry: CachedEntry, max_age_hours: float = DEFAULT_CACHE_FRESHNESS_HOURS) -> bool:
        age = datetime.now(timezone.utc) - entry.fetched_at
        return age.total_seconds() / 3600 < max_age_hours


def get_transactions(
    client: MercuryClient,
    cache: MercuryCache,
    account_id: str,
    start: date,
    end: date,
    *,
    force_refresh: bool = False,
    max_age_hours: float = DEFAULT_CACHE_FRESHNESS_HOURS,
) -> list[dict]:
    """Cache-aware fetch. Serves from cache when fresh; else fetches and caches."""
    if not force_refresh:
        cached = cache.get(account_id, start, end)
        if cached and MercuryCache.is_fresh(cached, max_age_hours=max_age_hours):
            return cached.transactions
    txns = client.list_transactions(account_id, start, end)
    cache.put(account_id, start, end, txns)
    return txns


# ---------- Deposit matcher ----------

from decimal import Decimal  # noqa: E402  (kept near use-site for surface clarity)
from datetime import timedelta  # noqa: E402
from typing import Literal  # noqa: E402

from toast.models import Deposit  # noqa: E402

MATCH_WINDOW_DAYS = 3
TOAST_DESCRIPTION_SUBSTRING = "TOAST"

MatchStatus = Literal["matched", "no_match", "ambiguous"]


@dataclass
class MatchResult:
    deposit: Deposit
    mercury_txn: dict | None
    posted_at: date | None
    status: MatchStatus
    candidates: list[dict]


def _parse_posted_at(txn: dict) -> date | None:
    raw = txn.get("postedAt")
    if not raw:
        return None
    # Mercury returns ISO 8601 timestamps; take the date portion.
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except (ValueError, AttributeError):
        return None


def _txn_amount(txn: dict) -> Decimal:
    raw = txn.get("amount", 0)
    return Decimal(str(raw))


def match_deposit(deposit: Deposit, mercury_txns: list[dict]) -> MatchResult:
    """Find the Mercury transaction representing the bank credit for this Deposit.

    Predicate: description contains "TOAST" AND amount == deposit.total_payouts
    (to the cent, absolute value) AND postedAt within ±MATCH_WINDOW_DAYS of
    deposit.settle_date.

    Exactly one match → MatchResult(status="matched", posted_at=<that date>).
    Zero → "no_match". Multiple → "ambiguous" (caller decides what to do).
    """
    if deposit.settle_date is None:
        return MatchResult(deposit=deposit, mercury_txn=None, posted_at=None,
                           status="no_match", candidates=[])

    window_start = deposit.settle_date - timedelta(days=MATCH_WINDOW_DAYS)
    window_end = deposit.settle_date + timedelta(days=MATCH_WINDOW_DAYS)
    target_amount = deposit.total_payouts

    candidates: list[dict] = []
    for txn in mercury_txns:
        desc = (txn.get("bankDescription") or txn.get("note") or
                txn.get("counterpartyName") or "")
        if TOAST_DESCRIPTION_SUBSTRING not in desc.upper():
            continue
        if abs(_txn_amount(txn)) != target_amount:
            continue
        posted = _parse_posted_at(txn)
        if posted is None or not (window_start <= posted <= window_end):
            continue
        candidates.append(txn)

    if len(candidates) == 1:
        winner = candidates[0]
        return MatchResult(
            deposit=deposit,
            mercury_txn=winner,
            posted_at=_parse_posted_at(winner),
            status="matched",
            candidates=candidates,
        )
    if not candidates:
        return MatchResult(deposit=deposit, mercury_txn=None, posted_at=None,
                           status="no_match", candidates=[])
    return MatchResult(deposit=deposit, mercury_txn=None, posted_at=None,
                       status="ambiguous", candidates=candidates)


def match_all_deposits(
    deposits: list[Deposit],
    client: MercuryClient,
    cache: MercuryCache,
    *,
    force_refresh: bool = False,
) -> list[MatchResult]:
    """Fetch the union date window for all deposits and match each one.

    Window: min(settle_date) - 3 days  to  max(settle_date) + 3 days.
    """
    settle_dates = [d.settle_date for d in deposits if d.settle_date is not None]
    if not settle_dates:
        return [MatchResult(d, None, None, "no_match", []) for d in deposits]

    window_start = min(settle_dates) - timedelta(days=MATCH_WINDOW_DAYS)
    window_end = max(settle_dates) + timedelta(days=MATCH_WINDOW_DAYS)

    account_id = resolve_toast_account_id(client)
    txns = get_transactions(
        client, cache, account_id, window_start, window_end,
        force_refresh=force_refresh,
    )
    return [match_deposit(d, txns) for d in deposits]


# ---------- Re-aggregate Deposits by Mercury postedAt ----------

from collections import defaultdict  # noqa: E402

from toast.builder import build_deposit  # noqa: E402
from toast.mapping import Mapping  # noqa: E402


@dataclass
class RemapEntry:
    """Provenance metadata for a single post-remap Deposit."""
    deposit: Deposit
    effective_date: date
    sources: list[MatchStatus]  # one per contributor (matched / no_match / ambiguous)

    @property
    def all_mercury_matched(self) -> bool:
        return all(s == "matched" for s in self.sources)


def remap_by_mercury(
    deposits: list[Deposit],
    match_results: list[MatchResult],
    mapping: Mapping,
) -> list[RemapEntry]:
    """Re-aggregate Deposits using Mercury postedAt as the settle key.

    For each input Deposit, the effective settle date is the Mercury postedAt
    when matched, otherwise the Toast settle_date (fallback). Deposits sharing
    the same effective date are merged into one (PayoutRows and DailySales
    flattened, line items recomputed via build_deposit).
    """
    if len(deposits) != len(match_results):
        raise ValueError("deposits and match_results must align by index")

    by_effective: dict[date, list[Deposit]] = defaultdict(list)
    src_by_effective: dict[date, list[MatchStatus]] = defaultdict(list)

    for old_dep, match in zip(deposits, match_results):
        if match.status == "matched" and match.posted_at is not None:
            effective = match.posted_at
        else:
            effective = old_dep.settle_date
        by_effective[effective].append(old_dep)
        src_by_effective[effective].append(match.status)

    out: list[RemapEntry] = []
    for effective in sorted(by_effective):
        group = by_effective[effective]
        all_rows = [r for d in group for r in d.payout_rows]
        all_dailies = [s for d in group for s in d.daily_sales]
        # Rewrite settled_dates on each row so the rebuilt Deposit's settle_date
        # property returns the effective date (Mercury postedAt or fallback).
        for r in all_rows:
            r.settled_dates = [effective]
        new_dep = build_deposit(all_rows, all_dailies, mapping)
        out.append(RemapEntry(
            deposit=new_dep,
            effective_date=effective,
            sources=src_by_effective[effective],
        ))
    return out
