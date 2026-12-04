# Proposal — the books' backlog as Key Indicators, and the agent that works it down

Status: proposal, 2026-12-04; reviewed against the code the same day — corrections in §7, an
addendum that amends §2, §4 and §6 where the two disagree. Decides what the finance Source
reports to Clearspan about Zoho Books, how the figures are computed and what they cost, and
who acts on them.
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

## 7. Addendum — review against the code, 2026-12-04

The body above stands as proposed. This section records what a read of clearspan's
ADRs and source, `mcp_server.py`, `sync_status.py`, `zoho_books_recon.py`, the Toast
module and the Taskfile changed, and amends the earlier sections where they disagree.
Where the two conflict, this section wins.

### 7.1 Corrections that change the design

**A Threshold of zero is no rule (amends §2's default rules).** ADR 0019 point 4: a
Threshold of zero is "no level", and with direction `above` the rule fires at
`figure >= threshold`. So "above 0" cannot be set. The defaults become:

| figure | default rule |
|---|---|
| `oldest_unbooked_days` | above 7 (unchanged) |
| `unmatched_merchants` | **above 1** — fires at one or more lines |
| `unreconciled_months` | **above 1** — fires at one or more months |
| `toast_export_age_days` | above 7 (unchanged) |

**`as_of` is the cycle's end time, not the check's (amends §2 and resolves its conflict
with §4).** §2 said every figure carries the moment the books check ran; §4 said the
cycle's end time is what `as_of` reports, so a dead launchd job shows as "Agent Run
Overdue" within a day. Only the second delivers that: under the first, the Source's
hourly check keeps `as_of` fresh whether or not the cycle ever runs, and the Run Limit
never fires. ADR 0029 defines `as_of` as when the Source's *agent* last ran, and the
agent here is `task zoho:cycle`. Decided:

- `task zoho:cycle` writes its end time to `DATA_DIR/.books_cycle_last_run` on every
  exit — gate stop, API-cap stop and clean finish alike. A cycle that ran and stopped
  at the cap still ran; the figures say what it left.
- The four books figures carry that stamp as `as_of`. `sync_errors` keeps `checked_at`,
  since no agent stands behind it.
- No stamp yet (before the first cycle) means the figures carry no `as_of`, which
  Clearspan shows as an unknown last run, per ADR 0029 point 1. Nothing is invented.

**Recommended simplification, for sign-off: the cycle writes the figures; the Source
serves them.** With `as_of` tied to the cycle, the hourly Zoho check in §2 buys little:
a 7-day ring does not need hourly resolution, and the Operator's remedy for a red ring
(a `merchants.yaml` line, then rules and apply) ends by re-running the cycle anyway. If
the cycle computes `books_status` at its end from the data it already fetched and writes
it beside the stamp, then:

- the Source's books figures and `books_status` tool read one JSON file — zero Zoho
  calls, no 60-minute TTL, and §2's cost table and its "first lever is the TTL" line
  fall away;
- the figures refresh daily at 07:30 and whenever the cycle is hand-run;
- step 1 of §6 shrinks to the pure functions plus a file read.

The trade is that a line the Operator categorizes in the Zoho UI by hand does not clear
the ring until the next cycle. The proposal recommends taking the trade; the Operator
decides. If the live check is kept instead, §2 stands with the `as_of` change above.

**New figures need a reconnect (amends §6 step 3).** Clearspan spawns one watch per
figure name when a Source's capabilities arrive (`watches.go`, on `CAPABILITIES_SENT`),
capabilities are asked at link establishment, and a report whose name no watch carries
is dropped (handbook decisions: "Name each report"). The capability call is one
`key_indicators` call, and a figure left out at that instant gets no watch until the
next reconnect. Step 3 therefore begins: restart the finance Source's link, confirm six
figures on the Dashboard, then `set_threshold` ×4. `set_run_limit` is optional — a new
watch already starts with a day.

### 7.2 Corrections to the agent (§4)

**Gate on Zoho only.** `sync-status:gate` exits 1 on any broken connection, Monarch
included, and Monarch logins break often for reasons that have nothing to do with the
books. Step 1 of the cycle becomes `python sync_status.py --fail-on error --source zoho`
(the flag exists). A Monarch outage stays `sync_errors`' business.

**Derive the year.** `zoho:toast-dump` pins `2026-01-01` → `2026-12-31` and
`.toast_preview_2026.json`; the recon pins `START_DEFAULT = "2026-01-01"`. A hand-run
cycle survives that; a daily job starting four weeks before year end does not. Step 2
of §6 derives the year (and the preview file name) from today's date, with the recon's
start staying the ledger's opening year until a 2027 opening is decided.

**`--to yesterday`, for the right reason.** Nothing in the code or runbook mentions a
failing "Today" label; the runbook's own cycle passes `--to <today>`. The reason to
export through yesterday is `default_from`: an export through today writes a partial
sales-day zip for today, the next run's default `--from` starts the day after it, and
today's day is never pulled again. §4 step 2 keeps `--to <yesterday>` with this reason.

**Classifying Mercury feed lines without Mercury.** `mercury_classify.classify` takes
Mercury transactions, not Zoho feed lines. The recon already shapes a feed line as a
transaction with `fake_txn` (built for the feed-only accounts) so `categorize_*` and
`ref()` work unchanged; `unmatched_merchants` and `books_status` use the same adapter
for the Mercury accounts, and `classify_feed` as written for the feed-only ones. Before
relying on "description carries `TOAST`" for the Toast bucket (§3), confirm it on a real
uncategorized Mercury feed line; the recon today spots Toast credits on the Mercury
side, not the feed side.

### 7.3 Noted, no change

- A month blocked by an uncategorized line turns both `oldest_unbooked_days` and
  `unreconciled_months` red for one cause. §3's breakdown names the blocking line, so
  this stands; the sign-off should know two red rings can mean one fix.
- Confirmed as described: `uncategorized_transactions` on the bank accounts list and
  the slim shape `sync_status` keeps (id, type, active, count); `filter_by=
  Status.Uncategorized` with date sort; `/bankaccounts/{id}/reconciliations` already
  used by `reconcile()`; code 45 cap handling with state saved; every Taskfile target
  named in §4; the `--report` argument; exit 3 on an auth timeout; `--no-window` not yet
  existing; `set_threshold` / `set_run_limit` with the parameters given; `data/toast/`
  ignored by the repo, `data/reports/` not yet.

### 7.4 Estimates (amends §6)

| step | change |
|---|---|
| 1 | smaller if the cycle writes the figures: pure functions over a JSON file, no Zoho client in the Source |
| 2 | adds the end-time stamp, the Zoho-only gate, the derived year, and (if taken) the `books_status` write at the cycle's end — still half a day |
| 3 | adds the reconnect and the six-figure check — still an hour |

Sign-off list (amends §6): the four names and units; the levels **7, 1, 1, 7**; the
07:30 schedule; whether `toast_export_age_days` is wanted; and **whether the cycle
writes the figures or the Source keeps the live hourly check**.

### 7.5 Author's response, 2026-12-04

Accepted as written: 7.1 in full (the levels 7, 1, 1, 7; `as_of` from the cycle's end
stamp; the reconnect in step 3) and 7.2's Zoho-only gate, derived year and `fake_txn`
adapter. On the open choice, the author's recommendation is also to **let the cycle write
the figures**: the ring is a 7-day rule, the remedy ends in a cycle run anyway, and it
removes every Zoho call from the Source's path.

One correction to 7.2's "`--to yesterday`, for the right reason": both reasons hold.
`set_custom_range` in `toast/export.py` raises when the date picker's text does not read
"Custom", and Toast labels a same-day range "Today" (observed 2026-11-17, recorded in the
session notes rather than the runbook). So a same-day export does fail, and the
`default_from` argument is the second reason to export through yesterday. The runbook's
`--to <today>` line should change with the cycle.

### 7.6 The build agent's hybrid, 2026-12-04 — adopted; amends 7.1's recommendation and 7.5

The two designs in 7.1 are the ends of a spectrum. The adopted design sits between them:
**the cycle's file is the baseline, and the Source refreshes only what a free signal says
has changed.**

The free signal already exists. The Source fetches the Zoho bank accounts list every 30
minutes for `sync_errors`, and that list carries `uncategorized_transactions` per account
(`sync_status.slim_zoho_account` keeps it as `uncategorized`). A line categorized by hand
in the Zoho UI changes exactly that number, and so does a new feed line. Comparing the
live counts with the counts the cycle wrote into its file says, at no extra cost, whether
the file still describes the books.

Per figure:

- `toast_export_age_days` — read from the filesystem. Always live, never a Zoho call.
- `unreconciled_months` — served from the file. It changes only when the cycle posts a
  record or on a rare hand reconciliation; three calls per check is not worth that case.
- `oldest_unbooked_days` and `unmatched_merchants` — served from the file while every
  account's live count equals the file's. An account whose live count is zero contributes
  zero to both with no further call. An account whose count differs from the file is
  recomputed for that account alone: one call for the oldest line, one page per 200 lines
  for the classification, with the same functions the cycle uses.
- `books_status` follows the same rule, so the Dashboard breakdown is as current as the
  figures.

**Cost:** zero Zoho calls on a day where nothing changed between cycles. A hand fix in
the UI costs one or two calls on the next poll after the half-hourly list refresh; new
feed lines cost the same for the accounts they land on. Far below the hourly check's
100–240 a day and strictly more current than the pure file.

**`as_of` stays the cycle's stamp — the one rule to hold firm.** If the Source's recompute
also refreshed `as_of`, new feed lines arriving daily would keep it fresh and mask a dead
launchd job again. ADR 0029 defines `as_of` as when the agent last ran, so a figure
fresher than its `as_of` is literally correct: the stamp says when the backlog was last
worked, the value says what the backlog is now.

Two additions:

- **`task zoho:books-check`** recomputes the figures and `books_status` and writes the
  file, with no Toast export and no write to Zoho: a forced refresh in a few calls after a
  sitting in the UI, and the same code path the Source uses for a diverged account.
- **A known blind spot, written down:** a count unchanged because one line was
  categorized and one new line arrived in the same window serves a stale file until the
  next cycle or `books-check`.

A push-based option was looked for: Zoho Books webhooks are documented for documents
such as invoices and bills, and firing on bank feed transactions could not be confirmed,
so nothing is built on them.

Two clarifications from the author, accepted into the design:

- **`books-check` does not touch the stamp.** It refreshes what the backlog *is*; only
  `task zoho:cycle`, which works the backlog, writes `.books_cycle_last_run`. Otherwise a
  check after a UI sitting would report an agent run that never happened.
- **No file, no figures.** Before the first cycle or `books-check` has written the file,
  the four books figures are left out of `key_indicators` (the existing "never invented"
  rule), and `books_status` says so. The Source does not fall back to a live computation,
  which would silently become the hourly check 7.1 argued against.

Sign-off list, final: the four names and units; the levels 7, 1, 1, 7; the 07:30
schedule; whether `toast_export_age_days` is wanted. The file-versus-live question is
settled by this section.
