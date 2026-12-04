"""`python -m toast export --no-window`: a login the credentials cannot complete exits 3
at once instead of opening a window and waiting for an operator (books cycle, §7.1)."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from toast import export as te  # noqa: E402
from tests.test_toast_export import _FakeCtx, inputs  # noqa: E402,F401  (fixture re-exported)


def _toast_wants_more(ctx):
    def side(*a, **k):
        raise TimeoutError("mfa")
    ctx.page.wait_for_url.side_effect = side


def test_no_window_exits_3_without_opening_a_window(inputs, monkeypatch):
    monkeypatch.setenv(te.USERNAME_ENV, "ops@yum.example")
    monkeypatch.setenv(te.PASSWORD_ENV, "pw")
    ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)
    _toast_wants_more(ctx)
    said = []
    code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=said.append,
                         session_factory=ctx.launch, allow_window=False)
    assert code == 3
    assert ctx.launches == [True], "headless probe and credentials only; never a window"
    assert any(te.NO_WINDOW_MESSAGE in s for s in said)
    assert te.LOGIN_INSTRUCTION not in said


def test_no_window_env_var_is_the_same_as_the_flag(inputs, monkeypatch):
    monkeypatch.delenv(te.USERNAME_ENV, raising=False)
    monkeypatch.setenv(te.NO_WINDOW_ENV, "1")
    ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)
    code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=lambda s: None,
                         session_factory=ctx.launch)
    assert code == 3 and ctx.launches == [True]


def test_window_still_allowed_by_default(inputs, monkeypatch):
    monkeypatch.delenv(te.NO_WINDOW_ENV, raising=False)
    monkeypatch.delenv(te.USERNAME_ENV, raising=False)
    ctx = _FakeCtx(inputs, [date(2026, 9, 18)], login_until_headed=True)
    code = te.run_export(inputs, date(2026, 9, 19), date(2026, 9, 27), say=lambda s: None,
                         session_factory=ctx.launch)
    assert code == 0 and ctx.launches == [True, False, True]
