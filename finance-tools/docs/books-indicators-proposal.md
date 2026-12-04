# Proposal — the books' backlog as Key Indicators, and the agent that works it down

Status: proposal, 2026-12-04. Decides what the finance Source reports to Clearspan about
Zoho Books, how the figures are computed and what they cost, and who acts on them.
Companions: `zoho-books-runbook.md` (the cycle this automates), clearspan ADR 0019
(a Threshold is a level crossed in a direction), ADR 0029 (a watch judges when the
Source's agent last ran), ADR 0001 (Automation is parked).

## 1. The gap

On 2026-12-03 the Operator said "reconcile the finance agent" and the cycle ran: 27
writes, three month-end records, four merchant decisions. Nothing on the Overview had
said the books were behind. The finance Source reports two figures, `sync_errors` and
`days_to_shortfall`; the state of the books — uncategorized feed lines, Toast credits
with no deposit yet, months without a reconciliation record — is reported to nobody, so
no ring turns, no Threshold fires, and "reconcile" has to be a spoken command. The data
is nearly free: `sync_status.py` already fetches every Zoho bank account with its
`uncategorized_transactions` count in one cached API call, and flags any nonzero count as
a warning in its banner.

The idea the Operator sketched — a check that costs Zoho calls, a count kept under a
threshold, a refresh after a fixed time — maps onto the model without a new concept:
the **Threshold** judges the value, the **Run Limit** judges the `as_of` the Source
declares with every figure. Clearspan itself does not change; the Source grows figures
and gains an agent.

## 2. What the Source reports

Every figure carries `as_of` = the moment the books check ran (not the report time),
exactly as `sync_errors` carries `checked_at`. A figure whose source cannot be read is
left out, never invented (the existing rule in `figures()`).

| figure | unit | meaning | computed from | Zoho calls per check | default rule |
|---|---|---|---|---|---|
| `oldest_unbooked_days` | days | age of the oldest uncategorized feed line on any live bank or card account, Mercury and feed-only alike; 0 when nothing is unbooked | `/banktransactions?account_id=…&filter_by=Status.Uncategorized&sort_column=date&sort_order=A&per_page=1`, only for accounts whose `uncategorized_transactions` is nonzero | 1 per such account (typically 0–3) | Threshold **above 7** |
| `unmatched_merchants` | lines | uncategorized lines that no `merchants.yaml` pattern claims — the part only the Operator can clear | the same uncategorized listings, classified the way the recon does (`mercury_classify.classify` for Mercury accounts, the `boa_transfers` / `boa_merchants` blocks for feed-only) | 1 per page (200) per account with a nonzero count | Threshold **above 0** |
| `unreconciled_months` | months | complete calendar months since each account's first period with no reconciliation record, summed over the live Mercury accounts (4613, 5396, 7818) | `/bankaccounts/{id}/reconciliations` | 3 | Threshold **above 0** |
| `toast_export_age_days` | days | days from the end of the newest `PayoutOverviewByPayout_*.zip` in `data/toast/` to today | the filesystem | 0 | Threshold **above 7** |

Why **age, not a count**, for the ring: lines arrive every day (Toast credits, transfers,
the OnPay pair), so "unbooked lines above 0" would be red every morning and say nothing.
Age grows with time on its own, so one level expresses both "keep it small" and "deal with
it within a week", and seven days absorbs Toast's one-to-two-day settlement lag (a payout
row exported while Toast still shows it CAPTURED is not final; runbook §5). The raw count
stays on the Dashboard.

Why **one ring for Toast and everything else**: a Toast credit unbooked for eight days
and a Verizon line unbooked for eight days should turn the same ring red. The two differ
in their remedy (an export and a dump, versus a merchant line and a rule), and remedies
live in the Dashboard breakdown (§3), not on the Overview. `toast_export_age_days` is the
one Toast-specific figure worth its own place because it is Zoho-free, costs nothing, and
tells whether the Toast leg of the agent is running at all even when no credit has landed.

Why **Mercury only** for `unreconciled_months`: the feed-only accounts' month-end records
need a statement balance the Operator types into `closing_balances.yaml` first (runbook
§2); a missing record there is an Operator task, not an agent gap. It can join later as its
own figure if the Operator wants the nag.

Why **no new rule type**: the Run Limit (ADR 0029, a day by default per
`monitoring-default-run-limit`) already raises "Agent Run Overdue" when `as_of` ages past
a day, which is the "update after some fixed time" half of the sketch. The Freshness
Limit keeps judging whether Clearspan hears from the Source at all.

### Cost

The org allows 1,000 Zoho calls a day (error code 45; runbook §6). Clearspan polls every
five minutes; the Source answers from its cache and asks Zoho at most once per TTL. With a
**60-minute TTL** for the books check (its own cache key beside `sync_status`'s 30 minutes,
since a stale books figure costs nothing and a stale sync figure hides an outage):

| per check | calls |
|---|---|
| bank accounts list (shared with `sync_status`, usually already cached) | 0–1 |
| oldest line, per account with a nonzero count | 0–3 |
| uncategorized pages for `unmatched_merchants` | 0–3 |
| reconciliations, three Mercury accounts | 3 |
| **per day at 24 checks** | **~100–240** |

That leaves the daily cycle (§4) its 50–300 calls on a normal day and the budget still
clears the 1,000 cap with room; a catch-up day after a long absence stops at the cap and
resumes the next morning as it does now. If the count ever matters, the first lever is the
TTL, not the figures.

## 3. What the Dashboard shows

A read-only MCP tool **`books_status`** (annotated `readOnlyHint`, cached with the
figures) returns the breakdown the figures summarise, per live account:

- uncategorized lines, the oldest one's date, book versus feed balance;
- the lines sorted into their remedy: **Toast credits awaiting a deposit** (description
  carries `TOAST`; the fix is the export and the dump), **unmatched merchants** with the
  `merchants.yaml` line the recon would suggest, **transfers and coded lines the agent will
  book on its next run**;
- the last month with a reconciliation record and whether the current complete month is
  blocked by an uncategorized line (the runbook §4 rule);
- Toast export coverage: the newest payout range on disk, sales days present, any payout
  zip still holding CAPTURED rows.

This is the recon's dry run without its Mercury side and without writing a report, so the
Operator reading a red ring sees in one call what the agent could not do and why. The
weekly health email gains the same section.

## 4. Who acts

Clearspan watches and never acts (ADR 0002), and Automation stays parked (ADR 0001). The
actor is the Source's own agent, the way the inbox download is the email Source's agent:

**`task zoho:cycle`**, one target that runs the runbook's weekly cycle end to end, each
step idempotent and already stopping cleanly at the API cap:

1. `sync-status:gate` — stop if a feed is broken;
2. `python -m toast export --to <yesterday>` — default `--from` continues after the newest
   payout zip; `--to` yesterday because a same-day range fails on Toast's "Today" label;
   headless with `TOAST_USERNAME` / `TOAST_PASSWORD`, and a new `--no-window` flag so a
   login that would need a browser window fails fast with exit 3 instead of waiting 300 s
   for nobody;
3. `zoho:toast-dump` (re-exports CAPTURED payout rows), `zoho:recon:apply`,
   `zoho:reconcile -- --apply`, `zoho:feed:apply`, `zoho:feed:reconcile -- --apply`;
4. the reports go to `data/reports/` (gitignored) instead of `docs/`, so a scheduled run
   never leaves the checkout dirty; the Operator's hand-run keeps writing to `docs/` for the
   record.

A launchd agent `com.jamal.finance-books` runs it **daily at 07:30** and at login, the
`health:schedule` pattern (daily trigger because launchd drops calendar triggers missed
while powered off), logging to `~/Library/Logs/finance-books.log`. The cycle's own end
time is what `as_of` reports on the next books check, so a job that stops firing shows up
as "Agent Run Overdue" within a day without anyone reading the log.

The job runs to the edge of what is mechanical and **stops at unmatched merchants by
design**. The 2026-12-03 cycle is the argument: three of its lines needed the Operator
(Heygen was advertising, not software; two stores were cost of goods, not supplies), and an
agent that guessed would have booked them wrong and reconciled the month on top of them.
So the division is:

| the agent (daily, unattended) | the Operator (when a ring is red) |
|---|---|
| Toast export, dump, journals | merchant codings: a `merchants.yaml` line, then `zoho:rules` / `zoho:feed:rules -- --apply` |
| transfers, coded spends and refunds, owner draws | a Toast login that needs a window (rare now) |
| month-end records once a month has no uncategorized line | statement balances for the feed-only accounts' month-ends |
| re-running after an API-cap stop | repairs (runbook §5) |

Clearspan's part is configuration: `set_threshold` and `set_run_limit` on the four
figures through its own MCP server, no code.

## 5. Not decided here

- Un-parking Automation, or any Clearspan code change. If a later Source needs a figure
  shape the model lacks, that is its own ADR in clearspan.
- A figure for the feed-only accounts' month-end records (§2, Mercury only).
- Whether `unmatched_merchants` should also count lines the recon leaves for a reason
  other than classification (a Toast deposit that does not balance). First version: no;
  they appear in `books_status` under their own heading.
- Threshold values. Seven days and zero are starting points for a week of observation.

## 6. Rollout and estimates

| step | where | estimate |
|---|---|---|
| 1. the four figures and `books_status` in `mcp_server.py`, pure functions with tests like `figures()`; the Zoho reads reuse `zoho_books_recon.Zoho` and `feed_lines` | finance-tools | half a day |
| 2. `task zoho:cycle`, the `--no-window` export flag, the `data/reports/` path, the launchd plist and `books:schedule` / `books:unschedule` targets | finance-tools | half a day |
| 3. `set_threshold` ×4 and `set_run_limit` on the finance Source; a `books` section in the health email | Clearspan MCP, finance-tools | an hour |
| 4. a week of observation, then tune the two seven-day levels | — | — |

Sign-off needed from the Operator on: the four names and units, the default levels, the
07:30 schedule, and whether `toast_export_age_days` is wanted.
