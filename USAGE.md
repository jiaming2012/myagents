# myagents — usage & daily playbook

Personal command-line tools, all driven through [Task](https://taskfile.dev/).
Run `task` (no args) from this directory for the full list.

```
myagents/
├── productivity-tools/   Python — iCloud calendar + Todoist
├── email-tools/          Go     — Gmail (+ Zoho) cleanup, inbox triage
├── notion-tools/         Go     — second-brain triage + keep-in-touch
└── finance-tools/        Python — Monarch, Zoho Books, payment forecasting
```

Tasks are namespaced by tool: `task productivity:…`, `task email:…`,
`task notion:…`, `task finance:…`. Several follow the same pattern:
**pull → analyze (Claude) → apply (Python/Go)**. Claude only ever
proposes changes to a JSON file in `.cache/`; you review before any
`apply` step hits a live system.

---

## Capabilities

### productivity — iCloud Calendar + Todoist

**Todoist**

| Task | What it does |
|------|--------------|
| `productivity:todoist:pull` | Fetch today / tomorrow / overdue tasks + tasks completed today → `.cache/todoist/snapshot.json` |
| `productivity:todoist:discuss` | Pull + interactive Claude REPL: feasibility read on today's plan, INBOX TRIAGE of unsorted captures, and constraint-shaping conversation. Read-only by default. |
| `productivity:todoist:discuss -- --triage` | Same as `discuss`, but Claude ends the session by writing reshuffle proposals to `.cache/todoist/reschedules.json` — review, then run `todoist:reschedule` |
| `productivity:todoist:triage` | Shortcut for `todoist:discuss -- --triage` — same session, no flag to remember |
| `productivity:todoist:evening` | Pull + Claude reviews the day: DONE vs NOT DONE, proposes reschedules for incomplete non-recurring tasks, suggests `grp_*` labels for natural batches → writes `.cache/todoist/reschedules.json` |
| `productivity:todoist:view` | Interactive TUI over `reschedules.json` — scope tabs (All / Inbox / Overdue / Labeled / Recurring), batch tabs (per `grp_*`), per-item checkbox + detail pane, `u` applies selected directly to Todoist (no `reschedule` call needed) |
| `productivity:todoist:reschedule` | Non-interactive batch apply of the reviewed proposals (priority order, p1 first); merges new labels with existing ones; archives the file on success |

**Inbox project convention.** Todoist's default "Inbox" project is the
unsorted bucket — anything captured quickly without a project or date
lands there. `discuss` surfaces these as an explicit **INBOX TRIAGE**
section so they do not silently rot. For each Inbox item Claude will
ask whether to (a) assign a project, (b) set a real due date, (c) add
a `grp_*` batch label, or (d) complete or delete. In `--triage` mode
those decisions land in `reschedules.json` as `new_due` and
`add_labels` records — project moves still happen manually in the
Todoist UI for now.

**Clearspan Source.** `productivity-tools/mcp_server.py` serves the To Do
agent's Dashboard to Clearspan (`~/projects/clearspan`, its ADR 0005): an MCP
server over stdio whose `key_indicators` are, all in tasks, `open_tasks`,
`inbox` (Todoist's Inbox project; any other inbox-flagged or inbox-named
project reports as `inbox_<slug>`), `due_today`, `due_this_week` (today
through Sunday) and `overdue_tasks`, plus a read-only `tasks(scope, limit)`
tool listing what is behind each. Register it with the venv's python written
out in full, arguments `mcp_server.py`, and the `productivity-tools`
directory; `task productivity:mcp:test` runs its unit tests. It reads
Todoist through `cmd/todoist/main.py`'s client and writes nothing.

**iCloud Calendar (events sync from iOS via iCloud)**

| Task | What it does |
|------|--------------|
| `productivity:calendars:pull` | Dump events in a window as JSON + cache snapshot. Vars: `DAYS=14`, `FROM=2026-06-04 TO=2026-06-08`, `CALENDAR=Home` |
| `productivity:calendars:list` | List calendars with writable / read-only status |
| `productivity:calendars:apply` | Apply `create` / `update` / `delete` proposals from `.cache/calendars/proposals.json` (Claude writes; you review; this commits) |

### notion — second-brain triage + keep-in-touch (Go)

Each Notion object you want the tool to touch carries a `triage:<handler>`
tag — put it in the page/database title or in any `Tags` multi-select
property. Add the tag = opt in. Delete the tag = opt out. No code or
config changes.

| Task | What it does |
|------|--------------|
| `notion:registry` | List every Notion object the tool currently sees as opted-in. Read-only sanity check before running a handler. |
| `notion:brain:download` | Pages tagged `triage:brain` → unchecked `to_do` blocks (recursive, depth 3) → `.cache/brain/pages.json` |
| `notion:brain:analyze` | Claude reads `pages.json`, decides keep / skip, writes `.cache/brain/insights.json` (rewritten as Todoist-shaped tasks) |
| `notion:brain:apply` | Push insights to Todoist Inbox; stamp source Notion blocks with `[queued: <url>]`; record in `.cache/brain/applied.json` |
| `notion:brain` | Full brain pipeline |
| `notion:people:download` | (1) Bridge: scan Todoist completions for `notion-people:<row_id>` markers, patch Notion `Last Contacted`. (2) Pull rows from DBs tagged `triage:people`, write only overdue rows to `.cache/people/rows.json` |
| `notion:people:analyze` | Claude proposes one follow-up task per overdue person → `.cache/people/followups.json` |
| `notion:people:apply` | Push follow-ups to Todoist (with `notion-people:<row_id>` marker in description), record in `.cache/people/applied.json` |
| `notion:people` | Full people pipeline |
| `notion:all` | Run every handler's full pipeline |

**People DB schema contract.** Every database tagged `triage:people` must
have these properties (the tool fails loudly on the first download if any
are missing):

| Property | Type | Purpose |
|----------|------|---------|
| `Name` | Title | Person identifier |
| `Last Contacted` | Date | Source of truth for cadence math — **only the Todoist completion bridge writes this**; do not edit by hand |
| `Cadence` | Select | `weekly` / `monthly` / `quarterly` / `yearly` |
| `Context` | Multi-select | (optional) Domain tags `family`, `work`, …; add `low_touch` to lower priority |
| `Notes` | Rich text | (optional) Context Claude can lean on when phrasing the follow-up |

### email — Gmail cleanup + inbox triage (Go)

| Task | What it does |
|------|--------------|
| `email:inbox` | Full pipeline — download → Claude classifies (topic / urgency / action items) → TUI viewer |
| `email:inbox:download` | Download new email from all configured accounts |
| `email:inbox:analyze` | Claude reads `.cache/inbox/emails.json` and writes `insights.json` |
| `email:inbox:view` | TUI to browse classified email |
| `email:inbox:status` | Progress of download / analysis |
| `email:cleanup` | Interactive prompt to delete old / promo email |
| `email:cleanup:dry` | Preview what cleanup would delete (no prompts, no writes) |
| `email:cleanup:recent` | Cleanup over the last 7 days |
| `email:cleanup:old` | Cleanup over emails older than 30 days |
| `email:auth:gmail EMAIL=user@gmail.com` | One-time OAuth for a Gmail account |
| `email:auth:zoho` | One-time OAuth for Zoho |
| `email:mcp` | Serve email-tools as a Clearspan Source over stdio. Clearspan starts it itself (command `go`, arguments `run ./cmd/mcp`, directory `email-tools/`); it reports `action_needed` and `hours_since_download` as Key Indicators and offers `inbox_status`, `list_insights` and `inbox_download` as tools |

### finance — Monarch, Zoho Books, payment forecasting (Python)

| Task | What it does |
|------|--------------|
| `finance:due` / `:month` | **Everything due in the next 7 / 30 days from `payments.yaml` — deterministic, no logins.** Balances are not fetched, so only the list and dates are meaningful |
| `finance:gaps` / `:offline` | Registry gap check: credit/loan accounts with no payment entry, Monarch liabilities missing from the registry, closed or stale Monarch links, payments with no Zoho event, Monarch / Zoho Books outages. Exit 1 if anything is found |
| `finance:gaps:personal` / `:business` | Same check narrowed to one `category:` from `payments.yaml`. Only the sources that side needs are contacted (business only logs in to Monarch if a business account has a `monarch_match`). Also warns about entries with no category, which neither view would show |
| `finance:balances` | Monarch Money account balances |
| `finance:payments:today` | Today's scheduled payments |
| `finance:payments` / `:month` | Payment events for next 7 / 30 days |
| `finance:forecast` / `:week` / `:month` | Payment forecast over a window |
| `finance:forecast:email` / `:email-weekly` | Email the forecast summary |
| `finance:bill-map` / `:month` | Bills mapped to funding accounts with balances |
| `finance:budget` | Monarch budget + goals tracker |
| `finance:health` | Weekly financial health check (all checks) |
| `finance:health:email` / `:preview` | Email or HTML preview of the health report (now includes section 5, registry gaps; a dead Monarch login or Zoho Books feed is reported as a gap instead of crashing) |
| `finance:health:schedule` / `:unschedule` | Install / remove the launchd agent that emails the health report every Monday 08:00 |
| `finance:audit` | 7-day transaction coverage audit |
| `finance:report` / `:week` | Coverage report |
| `finance:balances:login` | Re-login to Monarch (interactive; email one-time code or authenticator code). Optional in `.env`: `MONARCH_DEVICE_UUID` (browser's trusted device id), `MONARCH_MFA_SECRET` (prompt-free login) |
| `finance:mcp` / `:test` | Serve finance-tools as a Clearspan Source over stdio. Clearspan starts it itself (command `python`, arguments `mcp_server.py`, directory `finance-tools/`); it reports `sync_errors` and `days_to_shortfall` as Key Indicators and offers `sync_status`, `payment_forecast` and `upcoming_payments` as read-only tools. `:test` runs its unit tests |

---

## Daily playbook

A morning check-in (5 min) and an evening wrap-up (10 min). Both lean on
the same pattern: see the state, let Claude shape it, you commit.

### Morning — orient and plan (≈5 min)

```bash
# 1. What did the world send overnight?
task email:inbox             # download + Claude triage + TUI to skim urgent items

# 2. What's already on the calendar today?
task productivity:calendars:pull DAYS=1

# 3. What did I commit to doing?
task productivity:todoist:triage      # shortcut for: todoist:discuss -- --triage
#   → Claude opens an interactive feasibility chat:
#     - opening read: overdue debt, p1+p2 count, hour budget vs ~6h day
#     - INBOX TRIAGE: unsorted captures — pick a project, a date,
#       a grp_* label, or complete/delete
#     - then asks what constraints you want to apply today
#     (push back if the plan is unrealistic — Claude has the counts)
#   → ends by writing reshuffle proposals to
#     productivity-tools/.cache/todoist/reschedules.json. 

# 4. Review + apply. Two ways — pick one:
task productivity:todoist:view          # interactive TUI: skim, deselect anything wrong, hit `u` to apply
task productivity:todoist:reschedule    # or: non-interactive batch apply of the whole file
```

Optional, depending on the day:

```bash
task finance:payments:today  # if today is a known bill day
task finance:balances        # quick "am I solvent" check before spending

# Weekly (e.g. Monday morning): catch overdue people follow-ups.
task notion:people            # bridge completions → pull overdue → propose → push to Todoist

# Ad-hoc: when you've been dumping ideas into Notion and want them surfaced.
task notion:brain             # pages tagged triage:brain → Todoist Inbox
```

### During the day — quick conversational changes

These are not on a schedule — invoke through Claude as needed.

- **Schedule something on the calendar**: ask Claude in this repo's
  conversation ("schedule lunch with Alex Friday at 12"). Claude writes
  to `.cache/calendars/proposals.json`. Review the file, then:
  ```bash
  task productivity:calendars:apply
  ```
- **Capture a one-off task**: add directly in Todoist (or via the
  Todoist MCP if you have it wired up).

### Evening — close the loop (≈10 min)

```bash
# 1. Review what landed today and decide what slips
task productivity:todoist:evening
#   → Claude prints:
#     - DONE TODAY (grouped by project, [pN] tagged)
#     - NOT DONE (sorted p1→p4)
#     - BATCHES (proposed grp_* groupings across today/tomorrow/overdue)
#     - RESCHEDULES (proposed new dates by priority)
#   → Writes .cache/todoist/reschedules.json

# 2. Review + apply. Either:
task productivity:todoist:view
#   → TUI loads reschedules.json + enriches from snapshot.json. Tab through
#     batches, hit space to drop anything you disagree with, `u` to apply
#     selected — POSTs land per-item with live progress. Failed items stay
#     in the file with an error marker so you can fix and re-run.

# ...or for the whole file at once, no interactive review:
task productivity:todoist:reschedule
#   → Applies p1 first; rescheduled tasks move; new grp_* labels merge
#     with existing labels; file archived to reschedules.applied.json

# 4. (Weekly, e.g. Sunday night) Money + inbox sweep.
task finance:health           # full health snapshot in the terminal
task finance:health:email     # or send it to your inbox
task email:cleanup:dry        # preview what's safe to delete
task email:cleanup            # commit if the preview looks right
```

---

## The pull → analyze → apply pattern

Three tools follow the same review-loop shape so nothing automated ever
mutates a live system without you reading the proposal first:

| Domain   | pull                       | analyze (Claude)                | proposal file                                  | apply                           |
|----------|----------------------------|---------------------------------|-----------------------------------------------|---------------------------------|
| Todoist  | `todoist:pull`             | `todoist:analyze:evening` or `todoist:triage`              | `.cache/todoist/reschedules.json`             | `todoist:view` (interactive) or `todoist:reschedule` (batch) |
| Calendar | `calendars:pull`           | conversational ("schedule X")   | `.cache/calendars/proposals.json`             | `calendars:apply`               |
| Email    | `inbox:download`           | `inbox:analyze`                 | `.cache/inbox/insights.json` (read-only meta) | (no destructive apply — view in TUI) |

If validation fails on apply, the proposal file is **not** archived —
fix it and re-run.

---

## Setup notes

- All env vars live in `/Users/jamal/projects/myagents/.env` (shared
  across tools). Each tool has a `.env.example` documenting what it
  needs.
- Python tools (`productivity-tools/`, `finance-tools/`) install into
  per-tool `.venv/`. Run `task <tool>:install` once.
- Go tool (`email-tools/`) builds on demand via `go run ./cmd/...`.
- `.cache/` and `.venv/` are gitignored; safe to delete and rebuild any
  time.
