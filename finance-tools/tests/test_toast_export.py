"""add-toast-export-automation — plan / verify / session / orchestration."""
from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from toast import export as te


PAYOUT_CSV_HEADER = (
    "Settled date,Name,Location,Type,Sales period start,Sales period end,\"# Txns\","
    "Payments,Refunds,Fees,Withholdings,Chargebacks,External,Payout,External Ref. ID,Status\n"
)


def _payout_zip(path: Path, sales_days: list[date]) -> None:
    """Minimal by-payout CSV the parser accepts: one row per sales day."""
    rows = [PAYOUT_CSV_HEADER]
    for d in sales_days:
        us = d.strftime("%m/%d/%Y")
        rows.append(f"{us},Yum,Plaza,PAYOUT,{us} 16:00:00,{us} 23:00:00,10,100.00,0.0,4.00,0.0,0.0,0.0,96.00,ref{d.day},SENT\n")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Payout overview (By payout).csv", "".join(rows))


def _sales_zip(path: Path, members=te.SALES_SUMMARY_REQUIRED_MEMBERS) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for m in members:
            zf.writestr(m, "a,b\n1,2\n")


@pytest.fixture(autouse=True)
def _no_real_credentials(monkeypatch):
    """The operator's .env is loaded at package import; tests opt in to credentials explicitly."""
    monkeypatch.delenv(te.USERNAME_ENV, raising=False)
    monkeypatch.delenv(te.PASSWORD_ENV, raising=False)


@pytest.fixture
def inputs(tmp_path: Path) -> Path:
    d = tmp_path / "inputs"
    d.mkdir()
    return d


# ---------- plan ----------

class TestPlan:
    def test_default_from_continues_after_latest_payout(self, inputs):
        _payout_zip(inputs / te.payout_filename(date(2026, 7, 1), date(2026, 9, 18)), [])
        _payout_zip(inputs / te.payout_filename(date(2026, 5, 1), date(2026, 5, 31)), [])
        assert te.default_from(inputs) == date(2026, 9, 19)

    def test_default_from_none_when_no_payout_files(self, inputs):
        assert te.default_from(inputs) is None

    def test_partial_overlap_refused_with_contiguous_suggestion(self, inputs):
        _payout_zip(inputs / te.payout_filename(date(2026, 7, 1), date(2026, 9, 18)), [])
        with pytest.raises(te.PreflightError) as ei:
            te.build_plan(inputs, date(2026, 9, 10), date(2026, 9, 27))
        assert "PayoutOverviewByPayout_2026-07-01_2026-09-18.zip" in str(ei.value)
        assert "--from 2026-09-19" in str(ei.value)

    def test_identical_range_is_a_permitted_reexport(self, inputs):
        name = te.payout_filename(date(2026, 9, 19), date(2026, 9, 27))
        _payout_zip(inputs / name, [date(2026, 9, 18)])
        plan = te.build_plan(inputs, date(2026, 9, 19), date(2026, 9, 27))
        assert plan.payout_needed is False

    def test_from_after_to_refused(self, inputs):
        with pytest.raises(te.PreflightError):
            te.build_plan(inputs, date(2026, 9, 27), date(2026, 9, 19))

    def test_sales_days_come_from_payout_file_not_calendar(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19), date(2026, 9, 20), date(2026, 9, 21)]
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), days)
        _sales_zip(inputs / te.sales_filename(date(2026, 9, 18)))
        plan = te.build_plan(inputs, date(2026, 9, 19), date(2026, 9, 27))
        assert plan.sales_days == days
        assert plan.sales_needed == days[1:]
        assert plan.is_empty is False

    def test_empty_plan_when_everything_present(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19)]
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), days)
        for d in days:
            _sales_zip(inputs / te.sales_filename(d))
        plan = te.build_plan(inputs, date(2026, 9, 19), date(2026, 9, 27))
        assert plan.is_empty is True
        assert len(plan.planned_files) == 3

    def test_payout_missing_means_sales_days_unknown(self, inputs):
        plan = te.build_plan(inputs, date(2026, 9, 19), date(2026, 9, 27))
        assert plan.payout_needed is True
        assert plan.sales_days is None


# ---------- verify ----------

class TestVerify:
    def _plan(self, inputs, days):
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), days)
        return te.build_plan(inputs, date(2026, 9, 19), date(2026, 9, 27))

    def test_clean(self, inputs):
        days = [date(2026, 9, 18)]
        plan = self._plan(inputs, days)
        _sales_zip(inputs / te.sales_filename(days[0]))
        assert te.verify_plan(inputs, plan) == []

    def test_missing_member_csv_flagged(self, inputs):
        days = [date(2026, 9, 18)]
        plan = self._plan(inputs, days)
        _sales_zip(inputs / te.sales_filename(days[0]),
                   members=[m for m in te.SALES_SUMMARY_REQUIRED_MEMBERS if "Payments" not in m])
        problems = te.verify_plan(inputs, plan)
        assert problems == [te.Problem(te.sales_filename(days[0]), "missing Payments summary CSV")]

    def test_bad_zip_and_missing_flagged(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19)]
        plan = self._plan(inputs, days)
        (inputs / te.sales_filename(days[0])).write_text("not a zip")
        reasons = {p.name: p.reason for p in te.verify_plan(inputs, plan)}
        assert reasons[te.sales_filename(days[0])] == "not a zip archive"
        assert reasons[te.sales_filename(days[1])] == "missing"

    def test_payout_missing_flagged(self, inputs):
        plan = te.ExportPlan(date(2026, 9, 19), date(2026, 9, 27),
                             te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), payout_needed=True)
        assert te.verify_plan(inputs, plan) == [te.Problem(plan.payout_name, "missing")]


# ---------- session ----------

class TestSession:
    def test_no_prompt_when_already_logged_in(self):
        page = MagicMock()
        page.url = te.PAYOUTS_URL
        said = []
        te.ensure_logged_in(page, te.PAYOUTS_URL, said.append, timeout_s=1)
        assert said == []
        page.wait_for_url.assert_not_called()

    def test_prompt_once_and_wait_when_redirected_to_login(self):
        page = MagicMock()
        page.url = "https://www.toasttab.com/login?next=/restaurants/admin"
        said = []
        te.ensure_logged_in(page, te.PAYOUTS_URL, said.append, timeout_s=1)
        assert said == [te.LOGIN_INSTRUCTION]
        page.wait_for_url.assert_called_once()

    def test_auth_timeout_raises(self):
        page = MagicMock()
        page.url = "https://auth.toasttab.com/u/login"
        page.wait_for_url.side_effect = TimeoutError("slow")
        with pytest.raises(te.AuthTimeout):
            te.ensure_logged_in(page, te.PAYOUTS_URL, lambda s: None, timeout_s=1)

    def test_credentials_none_unless_both_set(self, monkeypatch):
        assert te.credentials() is None
        monkeypatch.setenv(te.USERNAME_ENV, "ops@yum.example")
        assert te.credentials() is None
        monkeypatch.setenv(te.PASSWORD_ENV, "pw")
        assert te.credentials() == ("ops@yum.example", "pw")

    def test_login_with_credentials_fills_username_then_password(self):
        page = MagicMock()
        page.url = "https://auth.toasttab.com/u/login/identifier?state=x"
        page.wait_for_url.side_effect = lambda *a, **k: setattr(page, "url", te.PAYOUTS_URL)
        said = []
        assert te.login_with_credentials(page, "ops@yum.example", "pw", said.append) is True
        assert [c.args[:2] for c in page.fill.call_args_list] == [
            (te.USERNAME_FIELD, "ops@yum.example"), (te.PASSWORD_FIELD, "pw")]
        assert page.click.call_count == 2
        assert said == [te.CREDENTIAL_INSTRUCTION]

    def test_login_with_credentials_false_when_toast_still_asks(self):
        page = MagicMock()
        page.url = "https://auth.toasttab.com/u/login/password?state=x"
        page.wait_for_url.side_effect = TimeoutError("mfa page")   # never reached the admin page
        said = []
        assert te.login_with_credentials(page, "u", "p", said.append) is False
        assert said[0] == te.CREDENTIAL_INSTRUCTION and "did not reach" in said[1]

    def test_ensure_logged_in_tries_credentials_before_asking_the_operator(self):
        page = MagicMock()
        page.url = "https://auth.toasttab.com/u/login/identifier?state=x"
        page.wait_for_url.side_effect = lambda *a, **k: setattr(page, "url", te.PAYOUTS_URL)
        said = []
        te.ensure_logged_in(page, te.PAYOUTS_URL, said.append, timeout_s=1, creds=("u", "p"))
        assert te.LOGIN_INSTRUCTION not in said
        page.fill.assert_called()

    def test_set_custom_range_types_dates_and_applies(self):
        page = MagicMock()
        page.get_by_test_id.return_value.inner_text.return_value = "Custom | Sep 18, 2026 - Sep 18, 2026"
        text = te.set_custom_range(page, te.SALES_PICKER_TESTID, date(2026, 9, 18), date(2026, 9, 18))
        assert text.startswith("Custom")
        labels = [c.args[0] for c in page.get_by_label.call_args_list]
        assert labels == [te.START_DATE_LABEL, te.END_DATE_LABEL]
        typed = [c.args[0] for c in page.get_by_label.return_value.type.call_args_list]
        assert typed == ["09/18/2026", "09/18/2026"]

    def test_set_custom_range_raises_when_picker_ignores_input(self):
        page = MagicMock()
        page.get_by_test_id.return_value.inner_text.return_value = "Today | Sep 27, 2026"
        with pytest.raises(RuntimeError, match="did not accept"):
            te.set_custom_range(page, te.SALES_PICKER_TESTID, date(2026, 9, 18), date(2026, 9, 18))

    def test_download_saved_under_canonical_name_even_if_toast_names_it_differently(self, tmp_path):
        page = MagicMock()
        download = MagicMock()
        download.suggested_filename = "Payout overview (By payout).zip"
        page.expect_download.return_value.__enter__.return_value.value = download
        dest = tmp_path / "PayoutOverviewByPayout_2026-09-19_2026-09-27.zip"
        said = []
        te.download_to(page, lambda: None, dest, said.append)
        download.save_as.assert_called_once_with(str(dest))
        assert any("saved as PayoutOverviewByPayout_2026-09-19_2026-09-27.zip" in s for s in said)

    def test_login_url_markers(self):
        assert te.is_login_url("https://www.toasttab.com/login")
        assert te.is_login_url("https://auth.toasttab.com/u/login?state=x")
        assert not te.is_login_url(te.PAYOUTS_URL)


# ---------- orchestration ----------

class _FakeCtx:
    """launch_persistent_context stand-in that 'downloads' by writing fixture zips."""

    def __init__(self, inputs: Path, sales_days, fail_days=(), login_until_headed=False):
        self.inputs, self.sales_days, self.fail_days = inputs, sales_days, set(fail_days)
        self.login_until_headed = login_until_headed
        self.launches: list[bool] = []   # headless flag per launch
        self.headed_seen = False
        self.closed = False
        self.page = MagicMock()
        self.page.url = te.PAYOUTS_URL
        self.pages = [self.page]
        self.page.goto.side_effect = self._goto
        self.page.wait_for_url.side_effect = self._operator_logs_in
        self.page.get_by_test_id.return_value.inner_text.return_value = "Custom | Sep 19 – Sep 27, 2026"
        self._dest = None
        self.page.expect_download.side_effect = self._expect

    def _goto(self, url, **kw):
        self.current = url
        # Session behaves like a profile with no cookies until a headed login happened.
        if self.login_until_headed and not self.headed_seen:
            self.page.url = "https://auth.toasttab.com/u/login?state=x"
        else:
            self.page.url = url

    def launch(self, profile, headless):
        self.launches.append(headless)
        return self

    def _operator_logs_in(self, *a, **kw):
        # wait_for_url is only reached from the headed window; the operator finishing
        # the login is what makes the profile's session live from here on.
        self.headed_seen = True

    def _expect(self, timeout=None):
        ctx = MagicMock()
        download = MagicMock()
        download.suggested_filename = "whatever.zip"

        def save_as(dest):
            dest = Path(dest)
            if dest.name.startswith("PayoutOverviewByPayout_"):
                _payout_zip(dest, self.sales_days)
            else:
                day = date.fromisoformat(dest.name.split("_")[1])
                if day in self.fail_days:
                    raise RuntimeError("Toast control missing")
                _sales_zip(dest)
        download.save_as.side_effect = save_as
        ctx.__enter__.return_value.value = download
        ctx.__exit__.return_value = False
        return ctx

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class TestRunExport:
    def test_nothing_to_do_exits_0_without_browser(self, inputs):
        days = [date(2026, 9, 18)]
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), days)
        _sales_zip(inputs / te.sales_filename(days[0]))
        said = []
        factory = MagicMock()
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=factory)
        assert code == 0
        factory.assert_not_called()
        assert said[-1].startswith("All 2 files present")

    def test_full_run_downloads_payout_then_days_and_verifies(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19), date(2026, 9, 20), date(2026, 9, 21)]
        ctx = _FakeCtx(inputs, days)
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.closed is True
        assert said[-1] == "5/5 verified in inputs/"
        assert (inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27))).exists()
        assert all((inputs / te.sales_filename(d)).exists() for d in days)
        # payout first, then days in order
        checks = [s for s in said if s.startswith("✓ ")]
        assert checks[0].endswith(".zip") and "PayoutOverview" in checks[0]
        assert [c for c in checks[1:]] == [f"✓ {te.sales_filename(d)}" for d in days]

    def test_one_day_failing_continues_and_exits_1(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19), date(2026, 9, 20)]
        ctx = _FakeCtx(inputs, days, fail_days=[date(2026, 9, 19)])
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 1
        assert ctx.closed is True
        assert (inputs / te.sales_filename(date(2026, 9, 20))).exists()   # kept going
        assert any(s.startswith(f"✗ {te.sales_filename(date(2026, 9, 19))}: download failed: Toast control missing") for s in said)
        assert said[-1].startswith("3/4 verified")

    def test_rerun_resumes_only_missing(self, inputs):
        days = [date(2026, 9, 18), date(2026, 9, 19)]
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), days)
        _sales_zip(inputs / te.sales_filename(days[0]))
        ctx = _FakeCtx(inputs, days)
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.page.expect_download.call_count == 1                   # only the missing day
        gotos = [c.args[0] for c in ctx.page.goto.call_args_list]
        assert sum("sales-summary" in u for u in gotos) == 1

    def test_default_from_already_current_exits_0_without_browser(self, inputs):
        _payout_zip(inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27)), [])
        said = []
        factory = MagicMock()
        code = te.run_export(inputs, None, None, today=date(2026, 9, 27), say=said.append, session_factory=factory)
        assert code == 0
        factory.assert_not_called()
        assert "already cover through 2026-09-27" in said[-1]

    def test_default_from_missing_exits_2(self, inputs):
        said = []
        assert te.run_export(inputs, None, date(2026, 9, 27), say=said.append, session_factory=MagicMock()) == 2

    def test_overlap_exits_2(self, inputs):
        _payout_zip(inputs / te.payout_filename(date(2026, 7, 1), date(2026, 9, 18)), [])
        said = []
        code = te.run_export(inputs, date(2026, 9, 10), date(2026, 9, 27), say=said.append,
                             session_factory=MagicMock())
        assert code == 2 and said[-1].startswith("PREFLIGHT")

    def test_auth_timeout_exits_3_and_closes_browser(self, inputs):
        ctx = _FakeCtx(inputs, [], login_until_headed=True)
        ctx.page.wait_for_url.side_effect = TimeoutError()   # operator never completes the login
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 3
        assert ctx.closed is True
        assert ctx.launches == [True, False]            # headless probe, then the headed login attempt
        assert not (inputs / te.payout_filename(date(2026, 9, 19), date(2026, 9, 27))).exists()

    def test_valid_session_runs_headless_only(self, inputs):
        ctx = _FakeCtx(inputs, [date(2026, 9, 18)])
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=lambda s: None,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.launches == [True]                    # never opened a window

    def test_credentials_log_in_headless_without_a_window(self, inputs, monkeypatch):
        monkeypatch.setenv(te.USERNAME_ENV, "ops@yum.example")
        monkeypatch.setenv(te.PASSWORD_ENV, "pw")
        ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)

        def toast_accepts(*a, **k):      # the password page leads straight to the admin page
            ctx.headed_seen = True
            ctx.page.url = te.PAYOUTS_URL
        ctx.page.wait_for_url.side_effect = toast_accepts
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.launches == [True]                    # never opened a window
        assert te.CREDENTIAL_INSTRUCTION in said and te.LOGIN_INSTRUCTION not in said
        assert ctx.page.fill.call_args_list[0].args[:2] == (te.USERNAME_FIELD, "ops@yum.example")
        assert (inputs / te.sales_filename(date(2026, 9, 18))).exists()

    def test_credentials_rejected_falls_back_to_the_window(self, inputs, monkeypatch):
        monkeypatch.setenv(te.USERNAME_ENV, "ops@yum.example")
        monkeypatch.setenv(te.PASSWORD_ENV, "pw")
        ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)
        attempts = []

        def toast_wants_more(*a, **k):
            attempts.append(ctx.launches[-1])
            if len(attempts) <= 2:                       # headless, then in the window: Toast asks for a code
                raise TimeoutError("mfa")
            ctx.headed_seen = True                       # operator types the code in the window
            ctx.page.url = te.PAYOUTS_URL
        ctx.page.wait_for_url.side_effect = toast_wants_more
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.launches == [True, False, True]       # probe + credentials, window, downloads
        assert attempts == [True, False, False]       # credentials twice, then the operator wait
        assert said.count(te.LOGIN_INSTRUCTION) == 1

    def test_login_needed_opens_headed_once_then_downloads_headless(self, inputs):
        ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)
        said = []
        code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                             session_factory=ctx.launch)
        assert code == 0
        assert ctx.launches == [True, False, True]       # probe, login window, headless downloads
        assert said.count(te.LOGIN_INSTRUCTION) == 1
        assert (inputs / te.sales_filename(date(2026, 9, 18))).exists()
