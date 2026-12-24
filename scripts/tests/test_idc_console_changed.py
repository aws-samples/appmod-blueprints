"""An unknown console layout fails explicitly: ConsoleChangedError naming the step, its
own exit code (3), a screenshot plus the page HTML saved owner-only (never while the SCIM
token may be shown without --debug), and no bare Playwright timeout. Fake pages stand in
for Playwright; a stub ``playwright.async_api`` is used when it is not installed."""

import ast
import asyncio
import os
import stat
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

import configure_identity_center as cli  # noqa: E402
from idc import browser, orchestrator  # noqa: E402
from idc.errors import EXIT_CONSOLE_CHANGED, ConsoleChangedError, as_console_change  # noqa: E402
from idc.provisioning import undecided_source_exception  # noqa: E402


class NothingVisiblePage:
    async def wait_for_selector(self, sel, state, timeout):
        raise TimeoutError(f"waiting for {sel}")


def test_click_first_visible_names_the_step_and_the_selectors():
    with pytest.raises(ConsoleChangedError) as ei:
        asyncio.run(
            browser.click_first_visible(
                NothingVisiblePage(), ["a", "b"], timeout=1500, description="Actions button"
            )
        )
    e = ei.value
    assert e.step == "Actions button"
    assert "['a', 'b']" in str(e) and "1.5s" in str(e)
    assert "scripts/idc/selectors.py" in str(e)
    assert isinstance(e, RuntimeError)  # callers catching RuntimeError still do


def test_a_bare_playwright_timeout_becomes_a_console_change():
    class FakeTimeout(Exception):
        pass

    got = as_console_change(FakeTimeout("Timeout 60000ms exceeded.\n=== logs ==="), "wizard confirm", (FakeTimeout,))
    assert isinstance(got, ConsoleChangedError)
    assert got.step == "wizard confirm" and "Timeout 60000ms exceeded." in str(got)
    assert "=== logs" not in str(got)
    assert as_console_change(RuntimeError("keycloak refused"), "x", (FakeTimeout,)) is None
    already = ConsoleChangedError("s", "d")
    assert as_console_change(already, "other", (FakeTimeout,)) is None


def test_the_orchestrator_converts_timeouts_and_saves_evidence_on_any_failure():
    src = open(orchestrator.__file__).read()
    fn = next(
        n for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    handlers = [h for n in ast.walk(fn) if isinstance(n, ast.Try) for h in n.handlers]
    outer = [h for h in handlers if "save_failure_evidence" in ast.unparse(h)]
    assert len(outer) == 1
    body = ast.unparse(outer[0])
    assert "as_console_change(e, step, (PlaywrightTimeoutError,))" in body
    assert "save_failure_evidence(page, debug, token_exposed)" in body
    assert "raise changed from e" in body
    # every step names itself before it runs
    assert src.count('step = "') >= 9


@pytest.mark.parametrize(
    "text,changed",
    [
        ("Identity source\nSomething new\n", True),  # neither signal: console changed
        ("Identity source\nIdentity providers (1)\nother-idp\n", False),  # not ours
        ("Identity source\nIdentity providers (0)\nLoading identity providers\n", False),
    ],
)
def test_undecided_tab_is_a_console_change_only_without_any_signal(text, changed):
    e = undecided_source_exception(text, "keycloak")
    assert isinstance(e, RuntimeError)
    assert isinstance(e, ConsoleChangedError) is changed
    assert "refusing to open the Change identity source wizard" in str(e)


# --- exit code -------------------------------------------------------------------------
def _cli(monkeypatch, exc):
    async def fake(**kwargs):
        raise exc

    monkeypatch.setattr(cli, "configure_identity_center", fake)
    monkeypatch.setenv("KC_ADMIN_PASSWORD", "test-only")
    monkeypatch.setattr(
        sys, "argv",
        ["configure_identity_center.py", "--region", "us-west-2", "--instance-id",
         "ssoins-test", "--keycloak-dns", "keycloak.example.test"],
    )
    cli.main()


def test_console_change_exits_with_its_own_code(monkeypatch, capsys):
    with pytest.raises(SystemExit) as ei:
        _cli(monkeypatch, ConsoleChangedError("Generate token button", "none of 3 known selectors"))
    assert ei.value.code == EXIT_CONSOLE_CHANGED == 3
    err = capsys.readouterr().err
    assert "console changed at step 'Generate token button'" in err


def test_any_other_failure_keeps_raising(monkeypatch):
    with pytest.raises(RuntimeError, match="keycloak refused"):
        _cli(monkeypatch, RuntimeError("keycloak refused"))


# --- failure evidence -----------------------------------------------------------------
class EvidencePage:
    def __init__(self, html="<html><body>console</body></html>"):
        self.html = html

    async def screenshot(self, path):
        with open(path, "wb") as f:
            f.write(b"png")

    async def content(self):
        return self.html


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


@pytest.fixture
def evidence_paths(tmp_path, monkeypatch):
    png, html = str(tmp_path / "idc-error.png"), str(tmp_path / "idc-error.html")
    monkeypatch.setattr(browser, "ERROR_SCREENSHOT", png)
    monkeypatch.setattr(browser, "ERROR_PAGE_HTML", html)
    return png, html


def test_failure_saves_screenshot_and_html_owner_only(evidence_paths):
    png, html = evidence_paths
    with open(html, "w") as f:  # an earlier run's file, world-readable
        f.write("old")
    os.chmod(html, 0o644)
    saved = asyncio.run(browser.save_failure_evidence(EvidencePage(), False, False))
    assert saved == [png, html]
    assert open(html).read() == "<html><body>console</body></html>"
    assert _mode(png) == 0o600 and _mode(html) == 0o600


def test_no_evidence_while_the_token_may_show_without_debug(evidence_paths):
    png, html = evidence_paths
    assert asyncio.run(browser.save_failure_evidence(EvidencePage(), False, True)) == []
    assert not os.path.exists(png) and not os.path.exists(html)


def test_debug_keeps_the_evidence_even_after_the_token_dialog(evidence_paths):
    png, html = evidence_paths
    assert asyncio.run(browser.save_failure_evidence(EvidencePage(), True, True)) == [png, html]


def test_error_html_path():
    from idc.constants import ERROR_PAGE_HTML

    assert ERROR_PAGE_HTML == "/tmp/idc-error.html"


def _provider_page(status_block):
    return (
        "keycloak\nProvider information\nAutomatic provisioning\n\nConfiguration\n"
        f"SCIM endpoint\nhttps://scim.example.invalid/x/scim/v2\n{status_block}Delete\nGenerate token\n"
    )


@pytest.mark.parametrize(
    "block,changed",
    [
        ("", True),  # neither Status nor Access tokens: the page changed
        ("Status\nDisabled\n", True),  # no token table
        ("Access tokens (0)\n", True),  # no status
        ("Status\nEnabled\nAccess tokens (2)\n", False),  # token maximum: not a console change
        ("Status\nPending\nAccess tokens (0)\n", False),  # unknown status value
    ],
)
def test_provider_page_failure_is_a_console_change_only_when_fields_are_missing(block, changed):
    from idc.provisioning import provider_scim_failure

    e = provider_scim_failure(_provider_page(block))
    assert isinstance(e, RuntimeError)
    assert isinstance(e, ConsoleChangedError) is changed
    assert "Cannot enable automatic provisioning" in str(e)


def test_the_provider_page_branch_raises_the_classified_failure():
    src = open(orchestrator.__file__).read()
    assert (
        "                if action not in (ENABLE, REGENERATE):\n"
        "                    raise provider_scim_failure(provider_text)"
    ) in src
