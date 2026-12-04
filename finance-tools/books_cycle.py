#!/usr/bin/env python3
"""`task zoho:cycle` — the books agent: the runbook's weekly cycle end to end, unattended
(docs/books-indicators-proposal.md §4, §7.1, §7.2, §7.6; zoho-books-runbook.md §2).

Steps, each idempotent and each a command the Operator also runs by hand:
  gate        sync_status.py --fail-on error --source zoho     stop if a Zoho feed is broken
  export      python -m toast export --to <yesterday> --no-window
              (yesterday: Toast relabels a same-day range "Today" and the picker check
              fails; and an export through today would leave a partial sales day behind)
  dump        toast_preview_dump.py <year>-01-01 <year>-12-31 .toast_preview_<year>.json
              (re-exports payout rows Toast had not SENT; inherits --no-window via the env)
  recon       zoho_books_recon.py --apply --toast ...          Mercury accounts
  reconcile   zoho_books_recon.py --reconcile --apply          month-end records
  feed        zoho_books_recon.py --feed-only --apply          BoA, LFCU, Chase, Wells
  feed-recon  zoho_books_recon.py --feed-only --reconcile --apply
  check       books_status.py                                  the snapshot the Source serves
and, whatever happened — gate stop, API-cap stop, clean finish — the end stamp
DATA_DIR/.books_cycle_last_run, which the Source reports as every books figure's `as_of`,
so a cycle that stops firing shows as an overdue agent in Clearspan within a day.

Reports land in data/reports/ (not committed), so a scheduled run never dirties the
checkout; the Operator's hand-run targets keep writing to docs/ for the record. A step
whose output says the Zoho daily API cap was reached ends the Zoho steps for today; the
next cycle resumes from the recon's checkpoint. The cycle stops at unmatched merchants by
design: they appear in books_status and the health email for the Operator.

Exit codes: 0 when every step ran clean (a Toast login that needs a window, exit 3, a
preflight refusal, exit 2, and a partial export, exit 1, are logged and the cycle goes
on — the Toast figures say what is missing); 1 when the gate stopped it or a Zoho step
failed. With --daily-guard a run under GUARD_HOURS old is skipped (exit 0, no stamp), so
the launchd trigger "daily at 07:30 and at login" runs the cycle once a day.

Usage:
    python books_cycle.py                     # the cycle
    python books_cycle.py --daily-guard       # launchd: skip if the last run is < 20 h old
    python books_cycle.py --dry-run           # print the plan, run nothing, no stamp
    python books_cycle.py --skip export,dump  # leave steps out (comma-separated names)
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import books_status as bs

HERE = Path(__file__).parent
REPORTS_DIR = HERE / "data" / "reports"
GUARD_HOURS = 20
STEP_TIMEOUT_S = 1800          # a Zoho step at the per-minute backoff, or a Toast export, never longer
CAP_MARK = "daily API cap"     # zoho_books_recon.Zoho.req's message when code 45 comes back
ZOHO_STEPS = ("recon", "reconcile", "feed", "feed-recon", "check")
EXPORT_SOFT_EXITS = {1: "partial export — rerun resumes the rest",
                     2: "preflight refused the range",
                     3: "Toast wants a login in a window: task zoho:toast-export by hand"}


def plan(today: date, reports_dir: Path = REPORTS_DIR, python: str = sys.executable) -> list[tuple[str, list[str]]]:
    """The commands, in order. Pure: the year and yesterday come from `today`."""
    year = today.year
    yesterday = (today - timedelta(days=1)).isoformat()
    preview = f".toast_preview_{year}.json"
    recon = [python, "zoho_books_recon.py"]
    return [
        ("gate", [python, "sync_status.py", "--fail-on", "error", "--source", "zoho"]),
        ("export", [python, "-m", "toast", "export", "--to", yesterday, "--no-window"]),
        ("dump", [python, "toast_preview_dump.py", f"{year}-01-01", f"{year}-12-31", preview]),
        ("recon", recon + ["--apply", "--toast", preview, "--report", str(reports_dir / "zoho-books-recon-report.md")]),
        ("reconcile", recon + ["--reconcile", "--apply", "--report", str(reports_dir / "zoho-books-reconcile-report.md")]),
        ("feed", recon + ["--feed-only", "--apply", "--report", str(reports_dir / "zoho-books-boa-report.md")]),
        ("feed-recon", recon + ["--feed-only", "--reconcile", "--apply",
                                "--report", str(reports_dir / "zoho-books-boa-reconcile-report.md")]),
        ("check", [python, "books_status.py"]),
    ]


def run_command(argv: list[str], env: dict, timeout: float = STEP_TIMEOUT_S) -> tuple[int, str]:
    """The default runner: one subprocess from this directory, output captured."""
    try:
        p = subprocess.run(argv, cwd=str(HERE), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out + f"\n[books_cycle] killed after {timeout:.0f}s"


def guard_skip(stamp: str | None, now: datetime, hours: float = GUARD_HOURS) -> bool:
    """True when the last run is recent enough that a login-triggered run should not repeat it."""
    if not stamp:
        return False
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return (now - at) < timedelta(hours=hours)


def cycle(today: date | None = None, *, runner=run_command, log=print, skip: set[str] | frozenset[str] = frozenset(),
          stamp: bool = True, reports_dir: Path = REPORTS_DIR, now: datetime | None = None) -> int:
    """Run the plan; stamp the end whatever happened; return the exit code."""
    today = today or date.today()
    env = {**os.environ, "TOAST_EXPORT_NO_WINDOW": "1", "PYTHONUNBUFFERED": "1"}
    reports_dir.mkdir(parents=True, exist_ok=True)
    results: list[tuple[str, int]] = []
    capped = False
    gate_stopped = False
    started = time.monotonic()
    log(f"# books cycle — {today.isoformat()} — started {(now or datetime.now(timezone.utc)).isoformat(timespec='seconds')}")
    try:
        for name, argv in plan(today, reports_dir):
            if name in skip:
                log(f"\n## {name}: skipped (--skip)")
                continue
            if capped and name in ZOHO_STEPS:
                log(f"\n## {name}: skipped — Zoho's daily API cap was reached earlier in this cycle; resumes tomorrow")
                continue
            log(f"\n## {name}: {' '.join(argv[1:])}")
            t0 = time.monotonic()
            code, out = runner(argv, env)
            results.append((name, code))
            if out:
                log(out.rstrip("\n"))
            log(f"-- {name}: exit {code} in {time.monotonic() - t0:.0f}s")
            if CAP_MARK in out:
                capped = True
                log("-- Zoho's daily API cap reached: the remaining Zoho steps wait for tomorrow's cycle")
            if name == "gate" and code != 0:
                gate_stopped = True
                log("-- gate: a Zoho feed is broken or Zoho could not be checked; stopping here (sync_errors reports it)")
                break
            if name == "export" and code in EXPORT_SOFT_EXITS:
                log(f"-- export: {EXPORT_SOFT_EXITS[code]}; the cycle goes on with the files on disk")
    finally:
        if stamp:
            at = bs.stamp_cycle_run(now)
            log(f"\nstamped {bs.STAMP_FILE}: {at}")
    hard = [f"{n} (exit {c})" for n, c in results if c != 0 and not (n == "export" and c in EXPORT_SOFT_EXITS)]
    log(f"\n# done in {time.monotonic() - started:.0f}s — "
        + ("gate stopped the cycle" if gate_stopped else
           f"{len(results)} step(s) ran" + (f", failed: {', '.join(hard)}" if hard else ", all clean")
           + ("; API cap reached" if capped else "")))
    return 1 if (gate_stopped or hard) else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daily-guard", action="store_true",
                    help=f"skip (exit 0, no stamp) when the last cycle ended under {GUARD_HOURS} hours ago")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and run nothing")
    ap.add_argument("--skip", default="", help="comma-separated step names to leave out")
    ap.add_argument("--today", type=date.fromisoformat, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()
    today = args.today or date.today()
    if args.dry_run:
        for name, argv in plan(today):
            print(f"{name:11s} {' '.join(argv[1:])}")
        return 0
    if args.daily_guard and guard_skip(bs.read_stamp(), datetime.now(timezone.utc)):
        print(f"daily guard: last cycle ended {bs.read_stamp()}, under {GUARD_HOURS} h ago; nothing to do")
        return 0
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    return cycle(today, skip=skip)


if __name__ == "__main__":
    sys.exit(main())
