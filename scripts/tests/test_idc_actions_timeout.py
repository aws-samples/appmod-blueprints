"""The "Actions" button may render as late as any other part of the page (#1354).

The console run gives a page action 60 s, but both "Actions" clicks used the 10 s default of
``click_first_visible``, so a slow Settings page failed the run. ``wait_for_stable`` also hid
a loading spinner that never went away, so the log did not say the page was still loading.

The orchestrator runs on the fake browser of test_idc_resume, on a simulated clock.
"""

import asyncio
import types

import pytest

pytest.importorskip("tenacity")

import test_idc_resume as resume  # noqa: E402  (also stubs Playwright when it is missing)
from idc import browser  # noqa: E402
from idc.errors import ConsoleChangedError  # noqa: E402
from idc.provisioning import DIRECTORY, EXTERNAL  # noqa: E402
from idc.selectors import selectors_for  # noqa: E402

NEVER = float("inf")


class NotOnThisPage:
    @property
    def first(self):
        return self

    async def wait_for(self, **kw):
        raise browser.PlaywrightTimeoutError("not visible")


class SlowPage(resume.FakePage):
    """A Settings page with SCIM enabled. Its Actions button shows ``shows_at`` seconds after
    the first look for it."""

    def __init__(self, shows_at):
        self.shows_at, self.now, self.page_timeout = shows_at, 0.0, None
        self.first_look = self.waited = None
        self.keyboard = types.SimpleNamespace(press=self._noop)

    async def _noop(self, *a, **kw):
        return None

    def set_default_timeout(self, ms):
        self.page_timeout = ms

    def time(self):
        return self.now

    async def wait_for_timeout(self, ms):
        self.now += ms / 1000

    async def evaluate(self, js):
        return "Provisioning method\nSCIM"

    async def wait_for_selector(self, sel, **kw):
        raise browser.PlaywrightTimeoutError(sel)

    def locator(self, sel):
        return NotOnThisPage()

    async def query_selector(self, sel):
        if sel not in selectors_for("actions_button"):
            return None
        if self.first_look is None:
            self.first_look = self.now
        return self if self.now - self.first_look >= self.shows_at else None

    async def is_visible(self):
        return True

    async def click(self):
        self.waited = self.now - self.first_look
        raise resume.Step9Reached("Actions clicked")


def _run_until_actions(monkeypatch, tmp_path, source, shows_at):
    page = SlowPage(shows_at)
    monkeypatch.setattr(resume, "FakePage", lambda: page)
    monkeypatch.setattr(browser, "asyncio", types.SimpleNamespace(get_running_loop=lambda: page))
    resume._run(monkeypatch, tmp_path, None, source=source)
    return page


# DIRECTORY: Actions > Change identity source. EXTERNAL: Actions > Manage provisioning.
BOTH_CLICKS = pytest.mark.parametrize("source", [DIRECTORY, EXTERNAL])


@BOTH_CLICKS
@pytest.mark.parametrize("shows_at", [0, 9, 11, 30, 59])
def test_actions_is_clicked_when_it_shows_within_the_page_timeout(
    monkeypatch, tmp_path, source, shows_at
):
    page = _run_until_actions(monkeypatch, tmp_path, source, shows_at)
    assert page.page_timeout == 60000
    assert page.waited == shows_at


@BOTH_CLICKS
def test_actions_that_never_shows_still_fails_as_a_console_change(monkeypatch, tmp_path, source):
    with pytest.raises(ConsoleChangedError, match="Actions button.*within 60s"):
        _run_until_actions(monkeypatch, tmp_path, source, NEVER)


class SpinnerPage:
    """``error`` is what waiting for the spinners in ``stuck`` raises; others are gone."""

    def __init__(self, stuck, error=browser.PlaywrightTimeoutError):
        self.stuck, self.error = stuck, error

    async def wait_for_load_state(self, *a, **kw):
        pass

    async def wait_for_timeout(self, ms):
        pass

    async def wait_for_selector(self, sel, **kw):
        if sel in self.stuck:
            raise self.error(sel)


def _stable_stderr(capsys, page):
    asyncio.run(browser.wait_for_stable(page))
    return capsys.readouterr().err


def test_a_spinner_that_stays_is_reported_on_one_line(capsys):
    # One spinner can match more than one selector: still one line.
    stuck = selectors_for("loading_spinner")
    err = _stable_stderr(capsys, SpinnerPage(stuck))
    assert err.count("\n") == 1 and "still shows a loading spinner" in err
    assert all(sel in err for sel in stuck)


def test_a_spinner_that_goes_away_is_not_reported(capsys):
    assert _stable_stderr(capsys, SpinnerPage([])) == ""


def test_an_error_other_than_a_timeout_is_not_called_a_spinner(capsys):
    page = SpinnerPage(selectors_for("loading_spinner"), error=RuntimeError)
    assert _stable_stderr(capsys, page) == ""
