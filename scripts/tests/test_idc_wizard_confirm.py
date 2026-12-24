"""Step 8: a failed Change identity source must never read as a success.

The canary run of 2026-12-24 hit a wizard failure ("3 of 3 failed to complete ...
Unable to build attributes from provided metadata"): that page still says "External
identity provider" (the wizard's step names), and the old phrase check printed
"Identity source change confirmed!", so the run failed later at SCIM with a misleading
cause. Now the wizard's error flash is read first, and success needs the Identity source
tab, reloaded, to show the external provider. The page is the synthetic fixture
``fixtures/idc_console/error_alert.new.html`` transcribed from that run (no identifiers).
"""

import ast
import asyncio
import os
import sys
import types

import pytest

pytest.importorskip("tenacity")

try:  # real Playwright if installed, else a stub (never pip-install from a unit test)
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw = types.ModuleType("playwright")
    _api = types.ModuleType("playwright.async_api")
    _api.async_playwright = None
    _pw.async_api = _api
    sys.modules["playwright"] = _pw
    sys.modules["playwright.async_api"] = _api

from idc import orchestrator  # noqa: E402
from idc.provisioning import DIRECTORY, EXTERNAL, wizard_confirm_error  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FAILED = os.path.join(HERE, "fixtures", "idc_console", "error_alert.new.html")
FAILED_TEXT = """Confirm change
3 of 3 failed to complete.
Creating external identity provider configuration: Unable to build attributes from provided metadata object as url validation failed
Setting up provisioning
Enabling external identity provider
Cancel
Previous
Retry failed steps"""
OK_HTML = """<html><body><main><h1>Settings</h1>
<div>Identity source</div><div>External identity provider</div></main></body></html>"""


def test_the_failure_page_contains_the_old_success_phrase():
    # Why the old check passed it: the failed page says "external identity provider".
    assert "external identity provider" in FAILED_TEXT.lower()


def test_wizard_error_is_read_from_the_page_text_and_buttons():
    err = wizard_confirm_error(FAILED_TEXT, [], ["Cancel", "Previous", "Retry failed steps"])
    assert err.startswith("3 of 3 failed to complete.")
    assert "Unable to build attributes from provided metadata" in err
    assert "Retry failed steps" not in err and "Cancel" not in err
    # the Retry failed steps button alone is an error too
    assert wizard_confirm_error("Confirm change", [], ["Retry failed steps"])


def test_wizard_error_is_read_from_an_error_alert():
    err = wizard_confirm_error("x", ["We couldn't change it. Unable to validate the metadata."])
    assert "Unable to validate the metadata" in err


def test_a_success_page_and_a_cookie_notice_are_not_errors():
    assert wizard_confirm_error(
        "Identity source\nExternal identity provider\nIdentity source successfully changed",
        ["Unable to save cookie preferences", "Identity source successfully changed"],
        ["Actions"],
    ) is None


def test_wizard_error_masks_ids():
    err = wizard_confirm_error("1 of 3 failed to complete. ssoins-0123abcdef456789 123456789012")
    assert "ssoins-<id>" in err and "<account-id>" in err and "0123abcdef" not in err


class _Page:
    """Text-only fake for the orchestrator helpers (no Playwright)."""

    def __init__(self, text, alerts=(), buttons=()):
        self.text, self.alerts, self.buttons = text, list(alerts), list(buttons)

    async def evaluate(self, js):
        return self.text if "innerText" in js and "button" not in js else self.buttons


def _patch(monkeypatch, alerts, source, tab="Identity source"):
    async def texts(page, sels):
        return alerts

    async def open_tab(page, url, keep_polling=()):
        assert keep_polling == (DIRECTORY,)  # the confirmation keeps polling a directory
        return source, tab

    monkeypatch.setattr(orchestrator, "visible_texts", texts)
    monkeypatch.setattr(orchestrator, "open_identity_source", open_tab)


def test_a_failed_wizard_raises_with_its_own_cause_even_if_the_tab_looks_switched(monkeypatch):
    _patch(monkeypatch, [], EXTERNAL)
    page = _Page(FAILED_TEXT, buttons=["Cancel", "Previous", "Retry failed steps"])
    with pytest.raises(RuntimeError, match="wizard failed: 3 of 3 failed.*Unable to build"):
        asyncio.run(orchestrator.confirm_identity_source_switched(page, "u"))


@pytest.mark.parametrize("source", [DIRECTORY, None])
def test_no_error_but_the_tab_not_switched_raises(monkeypatch, source):
    _patch(monkeypatch, [], source, tab="Identity source\nIdentity Center directory")
    with pytest.raises(RuntimeError, match="not confirmed") as ei:
        asyncio.run(orchestrator.confirm_identity_source_switched(_Page("Settings"), "u"))
    assert "Identity Center directory" in str(ei.value)
    assert not isinstance(ei.value, orchestrator.ConsoleChangedError)  # exit 1, not 3


def test_the_tab_showing_the_provider_confirms(monkeypatch):
    _patch(monkeypatch, [], EXTERNAL)
    got = asyncio.run(orchestrator.confirm_identity_source_switched(_Page("Settings"), "u"))
    assert "keycloak" in got


class _PollPage:
    async def evaluate(self, js):
        return "Identity source"

    async def wait_for_timeout(self, ms):
        pass


def _poll(monkeypatch, states):
    seq = iter(states)
    reads = []

    def state(text, listed):
        reads.append(1)
        return next(seq)

    async def no_link(page, sels, timeout=0):
        return None

    monkeypatch.setattr(orchestrator, "identity_source_state", state)
    monkeypatch.setattr(orchestrator, "find_first_visible", no_link)
    return reads


def test_confirmation_keeps_polling_while_the_tab_still_shows_the_directory(monkeypatch):
    # Pre-review r5 Smaller 4: right after Confirm, the tab may show the directory a moment.
    reads = _poll(monkeypatch, [DIRECTORY, DIRECTORY, EXTERNAL])
    source, _ = asyncio.run(orchestrator.read_identity_source(_PollPage(), keep_polling=(DIRECTORY,)))
    assert source == EXTERNAL and len(reads) == 3


def test_confirmation_gives_up_on_a_directory_at_the_end_of_the_budget(monkeypatch):
    reads = _poll(monkeypatch, [DIRECTORY] * 10)
    source, _ = asyncio.run(orchestrator.read_identity_source(_PollPage(), keep_polling=(DIRECTORY,)))
    assert source == DIRECTORY and len(reads) == 10


def test_step_2_still_stops_at_the_first_decided_state(monkeypatch):
    reads = _poll(monkeypatch, [DIRECTORY, EXTERNAL])
    source, _ = asyncio.run(orchestrator.read_identity_source(_PollPage()))
    assert source == DIRECTORY and len(reads) == 1


INFO_FLASH_HTML = """<html><body><main><h1>Settings</h1>
<div role="alert" data-testid="flash" class="awsui-flash-type-info">Users will be unable to
sign in until the identity provider is configured.</div>
<div role="alert" data-testid="flash" class="awsui_flash-type-success_1q84n">Identity source
successfully changed</div>
<div>Identity source</div><div>External identity provider</div></main></body></html>"""


def test_error_alert_selectors_only_take_error_flashes():
    from idc.selectors import selectors_for

    sels = selectors_for("error_alert")
    assert "role=alert" not in sels and '[data-testid*="flash"]' not in sels
    assert all("error" in s for s in sels), sels


def test_an_info_flash_saying_unable_to_is_not_a_failure_in_chromium():
    # Pre-review r5 Smaller 5: an info/success role=alert with "unable to" failed a good run.
    assert _run_on(INFO_FLASH_HTML, orchestrator.wizard_confirm_failure) is None


def _run_on(html, coro_fn):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            try:
                return await coro_fn(page)
            finally:
                await browser.close()

    return asyncio.run(run())


def test_the_real_failure_page_is_read_as_a_failure_in_chromium():
    err = _run_on(open(FAILED).read(), orchestrator.wizard_confirm_failure)
    assert err and "3 of 3 failed to complete" in err
    assert "Unable to build attributes" in err and "cookie" not in err.lower()


def test_a_success_page_is_not_a_failure_in_chromium():
    assert _run_on(OK_HTML, orchestrator.wizard_confirm_failure) is None


def test_step_8_has_no_phrase_check_left_and_confirms_by_the_tab():
    src = open(orchestrator.__file__).read()
    assert '"external identity provider" in page_text' not in src
    assert '"successfully changed" in' not in src
    assert "WARNING: Could not confirm success" not in src
    fn = next(
        n for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    calls = [ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert calls.count("confirm_identity_source_switched") == 1
