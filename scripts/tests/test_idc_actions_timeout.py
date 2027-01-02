"""The first click after a page change waits as long as the page may take (#1354).

The console run gives a page action 60 s, but these clicks used a 10 s or 15 s limit of their
own (10 s is the default of ``click_first_visible``), so one slow console page failed the run.
``wait_for_stable`` also hid a loading spinner that never went away, so the log did not say
the page was still loading.

The orchestrator runs on the fake browser of test_idc_resume, on a simulated clock.
"""

import asyncio
import types

import pytest

pytest.importorskip("tenacity")

import test_idc_resume as resume  # noqa: E402  (also stubs Playwright when it is missing)
from idc import browser  # noqa: E402
from idc.errors import ConsoleChangedError  # noqa: E402
from idc.provisioning import DIRECTORY, EXTERNAL, GENERATE_TOKEN_SELECTORS  # noqa: E402
from idc.selectors import provider_link_selectors, selectors_for  # noqa: E402

NEVER = float("inf")
SCIM_ENABLED = "Provisioning method\nSCIM"


class Ready:
    """An element that is already on the page."""

    async def is_visible(self):
        return True

    async def click(self):
        pass


class NotOnThisPage:
    @property
    def first(self):
        return self

    async def wait_for(self, **kw):
        raise browser.PlaywrightTimeoutError("not visible")


class SlowPage(resume.FakePage):
    """A console page where the element matching ``late`` shows ``shows_at`` seconds after
    the first look for it. Everything else is there. A click on the late element ends the run."""

    def __init__(self, late, shows_at, text=SCIM_ENABLED):
        self.late, self.shows_at, self.text = late, shows_at, text
        self.now, self.page_timeout, self.first_look, self.clicked = 0.0, None, None, False
        self.keyboard = types.SimpleNamespace(press=self._noop)

    async def _noop(self, *a, **kw):
        return None

    @property
    def waited(self):
        return self.now - self.first_look

    def set_default_timeout(self, ms):
        self.page_timeout = ms

    def time(self):
        return self.now

    async def wait_for_timeout(self, ms):
        self.now += ms / 1000

    async def evaluate(self, js):
        return self.text

    async def wait_for_selector(self, sel, **kw):
        raise browser.PlaywrightTimeoutError(sel)

    def locator(self, sel):
        return NotOnThisPage()

    async def query_selector(self, sel):
        if sel not in self.late:
            return Ready()
        if self.first_look is None:
            self.first_look = self.now
        return self if self.waited >= self.shows_at else None

    async def query_selector_all(self, sel):
        el = await self.query_selector(sel)
        return [el] if el is self else []

    async def is_visible(self):
        return True

    def expect_download(self, **kw):  # the step before the click on a download control
        self.clicked = True
        raise resume.Step9Reached("late element clicked")

    async def click(self):
        self.clicked = True
        raise resume.Step9Reached("late element clicked")


# id: (identity source, late element, page text, name of the failing step)
CASES = {
    "actions-change-source": (
        DIRECTORY, selectors_for("actions_button"), SCIM_ENABLED, "Actions button",
    ),
    "wizard-external-provider": (
        DIRECTORY, selectors_for("external_idp_option"), SCIM_ENABLED,
        "External identity provider option",
    ),
    "wizard-metadata-download": (
        DIRECTORY, selectors_for("metadata_download"), SCIM_ENABLED, "wizard metadata download",
    ),
    "actions-manage-provisioning": (
        EXTERNAL, selectors_for("actions_button"), SCIM_ENABLED, "Actions button",
    ),
    "generate-token-after-manage-provisioning": (
        EXTERNAL, GENERATE_TOKEN_SELECTORS, SCIM_ENABLED, "Generate token button",
    ),
    "provider-link": (  # the table heading is there, its row is late
        EXTERNAL, provider_link_selectors(), "Identity providers (1)", "identity provider",
    ),
}
EACH_CLICK = pytest.mark.parametrize("case", CASES)


def _run_until_late_click(monkeypatch, tmp_path, case, shows_at):
    source, late, text, _ = CASES[case]
    page = SlowPage(late, shows_at, text)
    monkeypatch.setattr(resume, "FakePage", lambda: page)
    monkeypatch.setattr(browser, "asyncio", types.SimpleNamespace(get_running_loop=lambda: page))
    try:
        resume._run(monkeypatch, tmp_path, None, source=source)
    except ConsoleChangedError as e:
        return page, e
    return page, None


@EACH_CLICK
@pytest.mark.parametrize("shows_at", [0, 9, 11, 30, 59])
def test_a_late_element_is_clicked_within_the_page_timeout(monkeypatch, tmp_path, case, shows_at):
    page, error = _run_until_late_click(monkeypatch, tmp_path, case, shows_at)
    assert error is None and page.clicked
    assert page.waited == shows_at
    assert page.page_timeout == 60000


@EACH_CLICK
def test_an_element_that_never_shows_still_fails_as_a_console_change(monkeypatch, tmp_path, case):
    page, error = _run_until_late_click(monkeypatch, tmp_path, case, NEVER)
    assert CASES[case][3] in str(error) and not page.clicked
    assert page.waited == 60


@pytest.mark.parametrize("shows_at", [0, 9, 11, 30, 59, NEVER])
def test_the_identity_source_tab_gets_the_page_timeout(monkeypatch, shows_at):
    # The first click of the run, and again when the switch is confirmed: _run replaces
    # open_identity_source, so call it here.
    page = SlowPage(selectors_for("identity_source_tab"), shows_at)
    monkeypatch.setattr(browser, "asyncio", types.SimpleNamespace(get_running_loop=lambda: page))
    for name in ("goto_with_retry", "wait_for_stable", "dismiss_overlays"):
        monkeypatch.setattr(resume.orchestrator, name, page._noop)
    expected = ConsoleChangedError if shows_at == NEVER else resume.Step9Reached
    with pytest.raises(expected):
        asyncio.run(resume.orchestrator.open_identity_source(page, "https://console.invalid/"))
    assert page.waited == min(shows_at, 60)


class RetryPage(SlowPage):
    """The tab offers no metadata; the provider page it links to shows the download late."""

    opened = False

    async def query_selector(self, sel):
        if sel in self.late and not self.opened:
            return None
        if sel in provider_link_selectors():
            return types.SimpleNamespace(is_visible=self.is_visible, click=self._open)
        return await super().query_selector(sel)

    async def _open(self):
        self.opened = True


@pytest.mark.parametrize("shows_at", [0, 9, 11, 30, 59, NEVER])
def test_a_retry_waits_the_page_timeout_for_the_provider_page(monkeypatch, tmp_path, shows_at):
    page = RetryPage(selectors_for("metadata_download"), shows_at)
    monkeypatch.setattr(browser, "asyncio", types.SimpleNamespace(get_running_loop=lambda: page))
    for name in ("wait_for_stable", "dismiss_overlays"):
        monkeypatch.setattr(resume.orchestrator, name, page._noop)
    expected = ConsoleChangedError if shows_at == NEVER else resume.Step9Reached
    with pytest.raises(expected):
        asyncio.run(
            resume.orchestrator.download_retry_metadata(page, str(tmp_path / "aws-id.xml"))
        )
    assert page.opened and page.waited == min(shows_at, 60)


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
