# Proposal: the forecast learns what already posted (the ledger)

Status: **shadow mode shipped 2026-12-04; the switch that changes the figure awaits one
billing cycle of comparison and operator sign-off** (§6). Decisions in §3 are the
author's recommendations, adopted as working assumptions until the operator answers.

## 1. Why

`days_to_shortfall` read 2 on 2026-12-04. The cause was the registry entry "BoA CORP
2119 (min)": $45 on the 6th, funded from checking 1778, a hand-typed estimate the
forecast subtracts every month from whatever balance it has. The BoA app showed the
truth: the minimum autopay drew $55.96 on Dec 3, the remaining minimum was $0, and the
due date is the 7th. Last month the same autopay drew $55.49 on Nov 2, the month before
$193.58 on Oct 2.

The forecast is a schedule (payments.yaml) subtracted from a balance snapshot. It has
no input that says "this cycle's draw already happened", so:

- for a few days every cycle, between the draw posting and the scheduled day, it
  subtracts money that already left (a double count);
- it never notices a draw that did NOT happen (a missed autopay is invisible, because
  the horizon starts at today);
- hand-typed amounts and days drift from reality with nobody to correct them.

Posting data exists in both balance sources. Zoho Books carries the BoA accounts through
a bank feed (one to two days behind the bank) and the Mercury accounts through their
feed; Monarch carries the personal accounts. Nothing read it for the forecast.

## 2. The design: one new layer, not a rewrite

The walk in `build_forecast` stays. Under it sits a **ledger** (`ledger.py`):

- **Postings** per registry account for the last 45 days, normalized to one record
  (`account, date, amount < 0 = out, description, payee, ref, source, pending`), from
  the **same source that supplied the account's balance**: Zoho Books for accounts with
  a `zoho_match`, Monarch for accounts with a `monarch_match`.
- **The invariant.** Balance and postings for an account come from one snapshot. The
  Zoho feed lags, but its book balance and its lines move together, so a posting is in
  both (drop it from the walk: the balance already reflects it) or in neither (keep
  subtracting it). This is what makes the lag harmless and is the only thing that
  prevents a double count. Never pair a Zoho balance with Monarch postings or the
  reverse. In the MCP server the ledger rides inside the `balances` cache entry for
  exactly this reason: one `computed_at` for both.
- **Recognition** (`ledger.recognize`, pure): a scheduled occurrence is settled by a
  posting on its funding account dated within 7 days before to 5 days after the
  scheduled day, money-out, not pending, acceptable in amount, and matching in text.
  Text is the entry's `posting_match` regex when it has one, else a distinctive word of
  the payment's name. Amount is within 30 % or $25 for `min` and fixed payments; a
  `full` card autopay draws the statement balance, which the live card balance only
  bounds (and reads $0 after the draw), so for those the text alone carries the match.
  Recognition is conservative: an unrecognized draw is "expected", never guessed, and
  the fix is a `posting_match` taken from the funding account's real line.
- **Statuses** on every occurrence: `expected`, `posted` (with the settling posting),
  `overdue` (grace passed, nothing posted), `nothing_due` ($0 occurrence). Occurrences
  of the last 45 days are listed under `recent`, so what already drew and what did not
  is visible for the first time. Each posting settles at most one occurrence, oldest
  claimant first.
- **Output shape** keeps every existing key; `status`, `posted`, `recent` and
  `ledger` are additions. All six consumers of the forecast keep working unchanged.

### Shadow mode (what shipped)

Statuses are computed and shown in `task finance:forecast` / `task finance:week`, in
the MCP `payment_forecast` tool, and in the new `task finance:ledger`. The running
balance, the totals, the severities and `days_to_shortfall` still subtract every
occurrence in the horizon, posted or not. The figure has not changed. `--no-ledger`
skips the ledger entirely.

## 3. Decisions (recommended; adopted as working assumptions)

1. **A Balance Connect advance is not a shortfall.** Checking 1778 is covered by
   advances from card 2119 (three this week). Proposal: an `overdraft_source` field on
   the account; a negative projection becomes a warning naming the cost, and the advance
   flows onto the card's projection. `days_to_shortfall` keeps meaning "first negative
   bank balance" only if the operator says yes. Not implemented yet (§6 phase 6).
2. **Observed amount: project from it AND report drift.** The last few postings per
   payment give a median amount and a typical draw day; the forecast projects from them
   for `min` and variable payments, and `registry_gaps` reports where payments.yaml
   disagrees so the file gets corrected rather than silently overridden. Not implemented
   yet (phase 5).
3. **Monarch pending transactions are not postings.** They are excluded until one
   account shows that Monarch's balance includes them.
4. **This document** is the proposal, in the single-file style of
   `books-indicators-proposal.md`, with dated addenda as the shadow period reports.

## 4. What the first shadow run found (2026-12-04)

Recognized on day one, all with the real date and amount beside the registry's guess:
the BoA minimum (Nov 2 $55.49 vs "6th, $45"), Chase Ink (Nov 9 $166 vs "9th, $164"),
OnPay, both rents (the food-truck rent posts on the 3rd, not the 1st), PayPal Medium,
Perkins, Truist, Amex Platinum (Nov 17 $1,687.17 vs a $1,096.90 live balance), Discover
(Nov 20 $1,403.12), Apple Card, Citi (Oct 21), the student loan, and the three personal
BoA cards once `posting_match: "BANK OF AMERICA"` told them apart by date and amount.

Nine entries received a `posting_match` from their actual lines. `IRS` needed one because
a three-letter name has no distinctive word.

**Registry days that drift from the draw** (posting exists, outside the 7-day lead):

| Payment | Registry | Observed draws |
|---|---|---|
| Wells Fargo Autograph (full) | 28th | Oct 20 ($1,900) |
| Zoho Books | 1st | Oct 19, Nov 17 ($8) |
| BoA CORP 2119 (min) | 6th, $45 | Oct 2 $193.58, Nov 2 $55.49, Dec 3 $55.96 |

These are what phase 5 corrects from observation; they are left as-is so the shadow
period measures the drift honestly.

**No posting on the funding account in the window** (operator to classify: missed,
paid from another account, or charged to a card):

- Progressive (Insurance) $450.10 from 1778: no posting Oct 20 to Dec 2.
- Sling $10 from 1778: none.
- Northwest (Mail Forwarding) $20 from Mercury 5396: none.
- IRS $256 from 360 Checking: Oct 21 $246 posted; nothing in November.
- Wells Fargo Autograph: nothing in November.
- Citi Rewards+ from 360 Checking: Oct 21 $372.41 posted; nothing in November, while
  Mercury Personal paid Citibank $25 on Nov 14.
- Discover Rainbow (14th) and Discover Gray (19th) share one "DISCOVER" line a month;
  the Nov 20 $1,403.12 went to Gray by date. Only the operator can say which card it was.
- Lafayette FCU Personal Loan $615.64 from 360 Checking: none.
- Navy Federal Visa: $58.54 transferred Nov 16 against a $331.72 estimate.
- Rent (Akelius) $2,099 from Mercury Personal: no such line; the registry already notes
  the amount and day are unverified.

Unregistered draws seen on Mercury Personal, for the gap check: ECSI loan payment
$216.14 (Nov 17) and a second US Dept of Education draw $468.90 (Nov 15).

## 5. Costs and limits

- Zoho: one paged `/banktransactions` call per Zoho-fed funding account per refresh
  (three today), inside the 30-minute balances cache: about 150 calls a day against the
  1,000-a-day cap. Monarch: one paged `get_transactions` over 45 days.
- The ledger covers the funding accounts the registry can reach: 10 of 29 payments
  through Zoho, 17 through Monarch (the Capital One recurring account), the rest
  through accounts with no feed, which stay "expected".
- The feed lag means "posted" is known one to two days late. By the invariant that is
  harmless to the walk; it only delays the status.

## 6. Phases

1. ~~Ledger adapters, cache integration, `test:all`.~~ Shipped 2026-12-04.
2. ~~Recognizer and `posting_match`.~~ Shipped.
3. ~~Shadow mode in the CLI and MCP tool.~~ Shipped. **Now running: one billing cycle of
   `task finance:week` beside the bank apps. Add `posting_match` where a real draw shows
   as overdue; log genuine misses here as dated addenda.**
4. Switch the walk: posted occurrences leave the running balance and totals; overdue
   ones are added back with a lookback; `days_to_shortfall` and the alert dedup hash
   skip posted. The figure changes here. Needs operator sign-off on this document.
5. Observed overlay and drift report; then correct the entries in §4 from observations.
6. Overdraft modeling, if decision 1 is "no".
7. An `overdue_payments` key indicator for Clearspan: occurrences past grace with no
   posting. The new signal this ledger makes possible.

Housekeeping found on the way: `transaction_audit.print_report` raises `NameError` on an
undefined variable, so its recurring-posted check cannot be relied on; it is superseded
by the ledger and should be retired or fixed in phase 5.
