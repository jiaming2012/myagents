"""Browser-driven Toast report export into inputs/ (task zoho:toast-export).

Plan from what inputs/ already holds, log in only when Toast asks, download
through the report pages under the canonical filenames the parsers expect,
then re-verify every planned file on disk before claiming success.

Exit codes: 0 every planned file verified (or nothing to do); 1 one or more
planned files missing/malformed after the run; 2 preflight error; 3 auth
timeout. OpenSpec change: add-toast-export-automation.
"""
from __future__ import annotations

import os
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

# Suppresses navigator.webdriver, which Playwright otherwise advertises; the one
# fingerprint mitigation the Toast login needs (kept from the Xero-era helper).
STEALTH_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]
from toast.inputs_diagnostic import _PAYOUT_OVERVIEW_ZIP_RE, _SALESSUMMARY_RE
from toast.parsers.payout_overview import PayoutOverviewError, parse_zip

# --- Toast UI surface (discovered live 2026-09-27; one place to fix on redesign) ---
#
# Both report pages ignore startDate/endDate query params; the range is set
# through the page's date-range picker: open it, choose "Custom date", type
# Start/End (MM/DD/YYYY), Apply. Sales summary downloads via a
# download-report menu ("CSV file"); payout overview's download icon kicks
# off an async report job and the file arrives several seconds later.
# Toast's onboarding checklist panel overlaps the header controls and
# intercepts clicks, so it is hidden after every navigation.

TOAST_ADMIN = "https://www.toasttab.com/restaurants/admin"
PAYOUTS_URL = f"{TOAST_ADMIN}/reports/payments/payouts"
SALES_SUMMARY_URL = f"{TOAST_ADMIN}/reports/sales/sales-summary"
LOGIN_URL_MARKERS = ("/login", "auth.toasttab.com", "identity.toasttab.com")
ADMIN_URL_GLOB = "**/restaurants/admin/**"

# Toast signs in through Auth0's universal login (auth.toasttab.com/u/login/...):
# a username page, then a password page, each with one "Continue" submit. With
# TOAST_USERNAME / TOAST_PASSWORD in finance-tools/.env the export fills them
# itself, headless (observed 2026-12-03: no MFA challenge followed). Anything Toast
# asks beyond that (a code, a CAPTCHA, a wrong password) falls back to the window.
USERNAME_FIELD, PASSWORD_FIELD = "#username", "#password"
CONTINUE_BUTTON = "button[name=action][type=submit]"
USERNAME_ENV, PASSWORD_ENV = "TOAST_USERNAME", "TOAST_PASSWORD"
CREDENTIAL_LOGIN_TIMEOUT_S = 60

SALES_PICKER_TESTID = "DateRangePicker-button"
PAYOUTS_PICKER_TESTID = "undefined-date-range-picker-button"
CUSTOM_DATE_BUTTON = "Custom date"
START_DATE_LABEL, END_DATE_LABEL, APPLY_BUTTON = "Start date", "End date", "Apply"
SALES_DOWNLOAD_TESTID = "download-report"
SALES_CSV_ITEM_TEXT = "CSV file"
# Toast redesigned the payout header (observed 2026-10-15): the old
# "payout-overview-download-download-icon" test id is gone. The download is now
# an icon button (aria-label "Download") inside the report action bar; clicking
# it opens a small dialog whose "Download CSV file" button starts the report job.
PAYOUTS_ACTION_BAR_TESTID = "payout-overview-report-action-bar"
PAYOUTS_DOWNLOAD_LABEL = "Download"
PAYOUTS_CSV_BUTTON_TEXT = "Download CSV file"
PAYOUTS_LOADING_TESTID = "payout-overview-loading-indicator"
PAYOUTS_BY_PAYOUT_RADIO = '[data-testid^="text-toggle-switch-"][data-testid$="-input-Payout"]'
HIDE_ONBOARDING_JS = "() => document.querySelectorAll('[data-obd-chkl]').forEach(e => e.style.display = 'none')"

DEFAULT_PROFILE_DIR = Path.home() / "Library/Application Support/Google/Chrome-ToastExport"
PROFILE_DIR_ENV = "TOAST_EXPORT_PROFILE_DIR"
DEBUG_DIR_ENV = "TOAST_EXPORT_DEBUG_DIR"   # when set, a screenshot lands here on each file failure
AUTH_TIMEOUT_S = 300
CONTROL_TIMEOUT_MS = 30_000
REPORT_TIMEOUT_MS = 120_000   # async report generation ("up to 60 seconds" per Toast)

SALES_SUMMARY_REQUIRED_MEMBERS = (
    "Net sales summary.csv",
    "Revenue summary.csv",
    "Payments summary.csv",
    "Tip summary.csv",
)

LOGIN_INSTRUCTION = (
    "→ Browser open — log in to Toast (email, password, MFA) in that window; "
    "I'll continue automatically."
)
CREDENTIAL_INSTRUCTION = f"→ Toast wants a login — signing in headless as {USERNAME_ENV}."
NO_WINDOW_ENV = "TOAST_EXPORT_NO_WINDOW"
NO_WINDOW_MESSAGE = ("Toast wants more than the credentials and no window is allowed (--no-window): "
                     "run `task zoho:toast-export` by hand and finish the login in the window")


class PreflightError(Exception):
    """Bad range / overlap / no default --from. Exit 2."""


class AuthTimeout(Exception):
    """Operator did not finish the Toast login in time. Exit 3."""


# --- Plan ---------------------------------------------------------------------


def payout_filename(from_date: date, to_date: date) -> str:
    return f"PayoutOverviewByPayout_{from_date.isoformat()}_{to_date.isoformat()}.zip"


def sales_filename(day: date) -> str:
    return f"SalesSummary_{day.isoformat()}_{day.isoformat()}.zip"


def existing_payout_ranges(inputs_dir: Path) -> list[tuple[date, date, str]]:
    out = []
    if not inputs_dir.is_dir():
        return out
    for entry in inputs_dir.iterdir():
        m = _PAYOUT_OVERVIEW_ZIP_RE.match(entry.name)
        if m:
            try:
                out.append((date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2)), entry.name))
            except ValueError:
                continue
    return sorted(out)


def default_from(inputs_dir: Path) -> date | None:
    """Day after the latest existing payout zip's end date; None when there are none."""
    ranges = existing_payout_ranges(inputs_dir)
    if not ranges:
        return None
    return max(t for _, t, _ in ranges) + timedelta(days=1)


def check_overlap(inputs_dir: Path, from_date: date, to_date: date) -> None:
    """Refuse a range that partially overlaps an existing payout zip.

    load_from_inputs replaces a sales day's row wholesale on overlap, so a
    partial overlap can silently clobber a complete day. An identical range
    is a permitted re-export.
    """
    for f, t, name in existing_payout_ranges(inputs_dir):
        if (f, t) == (from_date, to_date):
            continue
        if f <= to_date and t >= from_date:
            suggestion = (t + timedelta(days=1)).isoformat()
            raise PreflightError(
                f"range {from_date} → {to_date} overlaps existing {name}; "
                f"payout ranges must be contiguous and non-overlapping "
                f"(contiguous alternative: --from {suggestion})"
            )


@dataclass
class ExportPlan:
    from_date: date
    to_date: date
    payout_name: str
    payout_needed: bool
    sales_days: list[date] | None = None   # None until the payout file is on disk
    sales_needed: list[date] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.payout_needed and not self.sales_needed

    @property
    def planned_files(self) -> list[str]:
        return [self.payout_name] + [sales_filename(d) for d in (self.sales_days or [])]


def sales_days_from_payout(payout_path: Path) -> list[date]:
    """Every distinct sales date the payout file names — closed days never appear."""
    return sorted({row.sales_date for row in parse_zip(payout_path)})


def build_plan(inputs_dir: Path, from_date: date, to_date: date) -> ExportPlan:
    if from_date > to_date:
        raise PreflightError(f"--from {from_date} is after --to {to_date}")
    check_overlap(inputs_dir, from_date, to_date)
    name = payout_filename(from_date, to_date)
    plan = ExportPlan(from_date, to_date, name, payout_needed=not (inputs_dir / name).exists())
    if not plan.payout_needed:
        refresh_sales_needs(inputs_dir, plan)
    return plan


def refresh_sales_needs(inputs_dir: Path, plan: ExportPlan) -> None:
    """Once the payout file is present, derive which sales-day zips are still missing."""
    plan.sales_days = sales_days_from_payout(inputs_dir / plan.payout_name)
    plan.sales_needed = [d for d in plan.sales_days if not (inputs_dir / sales_filename(d)).exists()]


# --- Verify -------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    name: str
    reason: str


def _zip_members(path: Path) -> list[str] | None:
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return None


def verify_plan(inputs_dir: Path, plan: ExportPlan) -> list[Problem]:
    """Re-read disk: every planned file exists, is a zip, and holds what the parsers read."""
    problems: list[Problem] = []
    payout = inputs_dir / plan.payout_name
    if not payout.exists():
        problems.append(Problem(plan.payout_name, "missing"))
    elif _zip_members(payout) is None:
        problems.append(Problem(plan.payout_name, "not a zip archive"))
    else:
        try:
            if not parse_zip(payout):
                problems.append(Problem(plan.payout_name, "payout file has no rows"))
        except PayoutOverviewError as e:
            problems.append(Problem(plan.payout_name, f"payout parse failed: {e}"))
    for day in plan.sales_days or []:
        name = sales_filename(day)
        path = inputs_dir / name
        if not path.exists():
            problems.append(Problem(name, "missing"))
            continue
        members = _zip_members(path)
        if members is None:
            problems.append(Problem(name, "not a zip archive"))
            continue
        for required in SALES_SUMMARY_REQUIRED_MEMBERS:
            if not any(m.endswith(required) for m in members):
                problems.append(Problem(name, f"missing {required[:-4]} CSV"))
    return problems


# --- Browser ------------------------------------------------------------------


def profile_dir() -> Path:
    return Path(os.getenv(PROFILE_DIR_ENV) or DEFAULT_PROFILE_DIR)


def is_login_url(url: str) -> bool:
    return any(marker in url for marker in LOGIN_URL_MARKERS)


HEADLESS_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)   # new headless advertises "HeadlessChrome"; present the same UA the headed run has


def open_session(pw, profile: Path, headless: bool = True):
    """Browser on a persistent profile so the Toast login survives runs.

    Headless by default so a routine run never steals focus from whatever the
    operator is doing; a headed window is opened only when Toast wants a login
    (see run_export). Deliberately the bundled Chromium, not the installed
    Chrome channel: Chrome 154 crashes the moment a blob download completes
    under a Playwright persistent context (verified 2026-09-27 — six crash
    reports, profile exit_type "Crashed"); bundled Chromium downloads the same
    file and stays up. Toast's login works fine in it and shows no WAF objection.
    """
    profile.mkdir(parents=True, exist_ok=True)
    kwargs = dict(headless=headless, args=STEALTH_LAUNCH_ARGS, accept_downloads=True)
    if headless:
        kwargs["user_agent"] = HEADLESS_USER_AGENT
    return pw.chromium.launch_persistent_context(str(profile), **kwargs)


def session_is_live(page, url: str) -> bool:
    """Navigate; True when Toast serves the admin page rather than a login redirect."""
    page.goto(url, wait_until="load", timeout=CONTROL_TIMEOUT_MS)
    return not is_login_url(page.url)


def credentials() -> tuple[str, str] | None:
    """(username, password) from the environment, or None when either is missing."""
    username, password = os.getenv(USERNAME_ENV), os.getenv(PASSWORD_ENV)
    return (username, password) if username and password else None


def login_with_credentials(page, username: str, password: str, say: Callable[[str], None],
                           timeout_s: int = CREDENTIAL_LOGIN_TIMEOUT_S) -> bool:
    """Fill Auth0's username then password page. True when the admin page follows;
    False (page left where Toast stopped) when Toast still wants something."""
    say(CREDENTIAL_INSTRUCTION)
    try:
        page.fill(USERNAME_FIELD, username, timeout=CONTROL_TIMEOUT_MS)
        page.click(CONTINUE_BUTTON, timeout=CONTROL_TIMEOUT_MS)
        page.fill(PASSWORD_FIELD, password, timeout=CONTROL_TIMEOUT_MS)
        page.click(CONTINUE_BUTTON, timeout=CONTROL_TIMEOUT_MS)
        page.wait_for_url(ADMIN_URL_GLOB, timeout=timeout_s * 1000)
    except Exception as e:
        say(f"   headless login did not reach the admin page ({_short(e)}).")
        return False
    return not is_login_url(page.url)


def ensure_logged_in(page, url: str, say: Callable[[str], None], timeout_s: int = AUTH_TIMEOUT_S,
                     creds: tuple[str, str] | None = None) -> None:
    """Navigate; if Toast redirects to login, fill the credentials when given, then
    tell the operator once and wait for whatever Toast still asks (MFA, CAPTCHA)."""
    page.goto(url, wait_until="load", timeout=CONTROL_TIMEOUT_MS)
    if not is_login_url(page.url):
        return
    if creds and login_with_credentials(page, *creds, say):
        return
    say(LOGIN_INSTRUCTION)
    try:
        page.wait_for_url(ADMIN_URL_GLOB, timeout=timeout_s * 1000)
    except Exception as e:
        raise AuthTimeout(f"no Toast login within {timeout_s}s") from e


def _settle(page, ms: int = 1500) -> None:
    """Hide the onboarding overlay and let the SPA finish its render."""
    try:
        page.evaluate(HIDE_ONBOARDING_JS)
    except Exception:
        pass
    page.wait_for_timeout(ms)


def _us(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def set_custom_range(page, picker_testid: str, start: date, end: date) -> str:
    """Drive a Toast date-range picker to an explicit range; return its label text."""
    page.get_by_test_id(picker_testid).click(timeout=CONTROL_TIMEOUT_MS)
    page.get_by_role("button", name=CUSTOM_DATE_BUTTON).click(timeout=CONTROL_TIMEOUT_MS)
    for label, value in ((START_DATE_LABEL, _us(start)), (END_DATE_LABEL, _us(end))):
        box = page.get_by_label(label)
        box.click(timeout=CONTROL_TIMEOUT_MS)
        box.fill("")
        box.type(value, delay=20)
        box.press("Tab")
    page.get_by_role("button", name=APPLY_BUTTON, exact=True).first.click(timeout=CONTROL_TIMEOUT_MS)
    page.wait_for_timeout(1500)
    text = page.get_by_test_id(picker_testid).inner_text()
    if "Custom" not in text:
        raise RuntimeError(f"date picker did not accept {value!r}: shows {text!r}")
    return text


def download_to(page, trigger: Callable[[], None], dest: Path, say: Callable[[str], None],
                timeout_ms: int = CONTROL_TIMEOUT_MS) -> None:
    """Capture the download event and write straight to dest under the canonical name."""
    with page.expect_download(timeout=timeout_ms) as dl:
        trigger()
    download = dl.value
    suggested = download.suggested_filename
    if suggested != dest.name:
        say(f"  (Toast named it {suggested!r}; saved as {dest.name})")
    download.save_as(str(dest))


def _wait_payouts_loaded(page) -> None:
    try:
        page.get_by_test_id(PAYOUTS_LOADING_TESTID).wait_for(state="detached", timeout=REPORT_TIMEOUT_MS)
    except Exception:
        pass


def download_payout(page, from_date: date, to_date: date, dest: Path, say) -> None:
    page.goto(PAYOUTS_URL, wait_until="load", timeout=CONTROL_TIMEOUT_MS)
    _wait_payouts_loaded(page)
    page.get_by_test_id(PAYOUTS_PICKER_TESTID).wait_for(timeout=CONTROL_TIMEOUT_MS)
    _settle(page)
    set_custom_range(page, PAYOUTS_PICKER_TESTID, from_date, to_date)
    _wait_payouts_loaded(page)
    _settle(page)
    radio = page.locator(PAYOUTS_BY_PAYOUT_RADIO).first
    try:
        if not radio.is_checked(timeout=5000):
            radio.check(timeout=CONTROL_TIMEOUT_MS)
            _wait_payouts_loaded(page)
    except Exception:
        pass  # toggle absent → page already exports by payout
    download_to(page, lambda: _trigger_payout_download(page), dest, say, timeout_ms=REPORT_TIMEOUT_MS)


def _trigger_payout_download(page) -> None:
    """Two clicks since Toast's 2026-10 header redesign: icon → 'Download CSV file'.

    The icon button carries no stable test id of its own (a generic
    "undefined-toggle-wrapper" shared with its siblings), so it is addressed
    by its aria-label inside the action bar. The confirm button is matched by
    accessible name. Toast then runs the async report job (~7 s) and fires the
    download, which download_to() is already waiting on.
    """
    page.get_by_test_id(PAYOUTS_ACTION_BAR_TESTID).get_by_label(PAYOUTS_DOWNLOAD_LABEL).click(
        timeout=CONTROL_TIMEOUT_MS)
    confirm = page.get_by_role("button", name=PAYOUTS_CSV_BUTTON_TEXT)
    confirm.wait_for(timeout=CONTROL_TIMEOUT_MS)
    confirm.click(timeout=CONTROL_TIMEOUT_MS)


def download_sales_summary(page, day: date, dest: Path, say) -> None:
    page.goto(SALES_SUMMARY_URL, wait_until="load", timeout=CONTROL_TIMEOUT_MS)
    page.get_by_test_id(SALES_PICKER_TESTID).wait_for(timeout=CONTROL_TIMEOUT_MS)
    _settle(page)
    set_custom_range(page, SALES_PICKER_TESTID, day, day)
    _settle(page, 3000)

    def trigger():
        page.get_by_test_id(SALES_DOWNLOAD_TESTID).click(timeout=CONTROL_TIMEOUT_MS)
        page.get_by_text(SALES_CSV_ITEM_TEXT, exact=True).first.click(timeout=CONTROL_TIMEOUT_MS)

    download_to(page, trigger, dest, say, timeout_ms=REPORT_TIMEOUT_MS)


# --- Orchestration --------------------------------------------------------------


def run_export(
    inputs_dir: Path,
    from_date: date | None,
    to_date: date | None,
    *,
    today: date | None = None,
    profile: Path | None = None,
    say: Callable[[str], None] = print,
    session_factory=None,
    allow_window: bool | None = None,
) -> int:
    """Plan → (browser) → verify. Returns the exit code.

    `allow_window=False` (the `--no-window` flag, or TOAST_EXPORT_NO_WINDOW=1 in the
    environment, which the books cycle sets so the dump's re-exports inherit it) makes a
    login that would need a visible window fail at once with exit 3, instead of waiting
    AUTH_TIMEOUT_S for an operator who is not there."""
    if allow_window is None:
        allow_window = os.getenv(NO_WINDOW_ENV, "") not in ("1", "true", "yes")
    today = today or date.today()
    to_date = to_date or today
    if from_date is None:
        from_date = default_from(inputs_dir)
        if from_date is None:
            say("No PayoutOverviewByPayout_*.zip in inputs/ to continue from — pass --from YYYY-MM-DD.")
            return 2
        if from_date > to_date:
            say(f"Payout files already cover through {from_date - timedelta(days=1)} — nothing to export.")
            return 0
    try:
        plan = build_plan(inputs_dir, from_date, to_date)
    except PreflightError as e:
        say(f"PREFLIGHT: {e}")
        return 2
    except PayoutOverviewError as e:
        say(f"PREFLIGHT: existing payout file unreadable: {e}")
        return 2

    if plan.is_empty:
        say(f"All {len(plan.planned_files)} files present — nothing to export ({plan.from_date} → {plan.to_date}).")
        return 0

    say(f"Export plan {plan.from_date} → {plan.to_date}: "
        f"payout {'needed' if plan.payout_needed else 'present'}, "
        f"{len(plan.sales_needed) if plan.sales_days is not None else '?'} sales-day zip(s) needed")

    failures: list[Problem] = []
    profile = profile or profile_dir()
    try:
        # Headless first: a valid session, or one the credentials can open, means
        # no window ever opens.
        creds = credentials()
        with _session(session_factory, profile, headless=True) as page:
            live = session_is_live(page, PAYOUTS_URL)
            if not live and creds:
                live = login_with_credentials(page, *creds, say)
            if live:
                failures = _download_all(page, inputs_dir, plan, say)
        if not live:
            # Toast wants more than the credentials: that needs a visible window, once.
            if not allow_window:
                raise AuthTimeout(NO_WINDOW_MESSAGE)
            with _session(session_factory, profile, headless=False) as page:
                ensure_logged_in(page, PAYOUTS_URL, say, creds=creds)
            with _session(session_factory, profile, headless=True) as page:
                if not session_is_live(page, PAYOUTS_URL):
                    raise AuthTimeout("login did not persist into the export profile")
                failures = _download_all(page, inputs_dir, plan, say)
    except AuthTimeout as e:
        say(f"AUTH: {e}. Rerun `task zoho:toast-export` and finish the Toast login in the window.")
        return 3

    problems = verify_plan(inputs_dir, plan)
    total = len(plan.planned_files)
    if not problems:
        say(f"{total}/{total} verified in inputs/")
        return 0
    why = {f.name: f.reason for f in failures}
    seen = {p.name for p in problems}
    for p in problems + [f for f in failures if f.name not in seen]:
        say(f"✗ {p.name}: {why.get(p.name, p.reason)}")
    say(f"{total - len(seen)}/{total} verified in inputs/ — rerun to resume the rest")
    return 1


def _download_all(page, inputs_dir: Path, plan: ExportPlan, say) -> list[Problem]:
    """Payout file first (if needed), then every missing sales-day zip. Never raises per file."""
    failures: list[Problem] = []
    if plan.payout_needed:
        dest = inputs_dir / plan.payout_name
        try:
            download_payout(page, plan.from_date, plan.to_date, dest, say)
            say(f"✓ {plan.payout_name}")
        except Exception as e:
            _debug_shot(page, plan.payout_name)
            failures.append(Problem(plan.payout_name, f"download failed: {_short(e)}"))
    if (inputs_dir / plan.payout_name).exists():
        try:
            refresh_sales_needs(inputs_dir, plan)
        except PayoutOverviewError as e:
            failures.append(Problem(plan.payout_name, f"payout parse failed: {e}"))
        for day in plan.sales_needed:
            name = sales_filename(day)
            try:
                download_sales_summary(page, day, inputs_dir / name, say)
                say(f"✓ {name}")
            except Exception as e:
                _debug_shot(page, name)
                failures.append(Problem(name, f"download failed: {_short(e)}"))
    return failures


def _debug_shot(page, name: str) -> None:
    debug_dir = os.getenv(DEBUG_DIR_ENV)
    if not debug_dir:
        return
    try:
        Path(debug_dir).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(debug_dir) / f"{name}.png"))
    except Exception:
        pass


def _short(e: Exception) -> str:
    return str(e).splitlines()[0][:160] if str(e) else type(e).__name__


class _session:
    """Context manager yielding the page; closes the browser we launched on every path."""

    def __init__(self, factory, profile: Path, headless: bool):
        self.factory, self.profile, self.headless = factory, profile, headless
        self._pw = self._ctx = None

    def __enter__(self):
        if self.factory is not None:
            self._ctx = self.factory(self.profile, self.headless)
        else:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._ctx = open_session(self._pw, self.profile, headless=self.headless)
        return self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()

    def __exit__(self, *exc):
        try:
            self._ctx.close()
        except Exception:
            pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        return False
