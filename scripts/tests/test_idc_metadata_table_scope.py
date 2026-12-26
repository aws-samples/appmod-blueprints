"""Where the "skip a match inside a table" rule applies to the SAML metadata download.

Pre-review r8 of #1392: the rule was applied on every page, so a metadata control that
the wizard (step 5, every fresh install) or the provider page renders inside a table,
grid or row was never clicked. elamaran11 asked only to restrict the lookup on the
Identity source tab, where the providers table lists provider name links. These tests
pin both halves: on the tab every table, grid and row form is left out; on the wizard
and the provider page a control inside one is still clicked. Headless Chromium on
in-memory pages; skipped when Playwright or its browser is not installed.
"""

import ast
import asyncio
import os
import pathlib

import pytest

pytest.importorskip("playwright.async_api")

from idc import browser, orchestrator  # noqa: E402
from idc.selectors import IN_TABLE_CSS  # noqa: E402

BASE = "https://console.invalid"
METADATA = '<?xml version="1.0"?><md:EntityDescriptor entityID="https://example.invalid/saml"/>'
CONTROL = "<button onclick=\"location.href='/aws-id.xml'\">Download metadata file</button>"
WRONG = "<button onclick=\"location.href='/wrong.xml'\">Download metadata file</button>"

# Each container download_metadata may skip, with the control (or link) inside it.
WRAPPERS = {
    "table": "<table><tr><td>{x}</td></tr></table>",
    "role-table": '<div role="table"><div>{x}</div></div>',
    "role-grid": '<div role="grid"><div>{x}</div></div>',
    "role-treegrid": '<div role="treegrid"><div>{x}</div></div>',
    "role-row": '<div role="row"><div>{x}</div></div>',
    "role-rowgroup": '<div role="rowgroup"><div>{x}</div></div>',
}


def test_every_skipped_container_has_a_case():
    # A new entry in IN_TABLE_CSS needs a case here, or it is not pinned by any test.
    entries = {e.strip() for e in IN_TABLE_CSS.split(",")}
    assert entries == {
        "table", '[role="table"]', '[role="grid"]', '[role="treegrid"]',
        '[role="row"]', '[role="rowgroup"]',
    }
    assert len(WRAPPERS) == len(entries)


def _serve(pages, tmp_path, call):
    """Serve ``pages`` ({path: html}), open /start, run ``call(page)``. Returns
    (result or exception, log of served paths)."""
    from playwright.async_api import async_playwright

    log = []

    async def run():
        async with async_playwright() as p:
            try:
                b = await p.chromium.launch(headless=True)
            except Exception as e:  # browser binary missing
                pytest.skip(f"chromium not available: {e}")
            page = await b.new_page(accept_downloads=True)

            async def handle(route):
                path = route.request.url[len(BASE):]
                log.append(path)
                if path in pages:
                    await route.fulfill(content_type="text/html", body=pages[path])
                elif path in ("/aws-id.xml", "/wrong.xml"):
                    body = METADATA if path == "/aws-id.xml" else "<html>not metadata</html>"
                    await route.fulfill(
                        body=body,
                        headers={"Content-Type": "application/octet-stream",
                                 "Content-Disposition": 'attachment; filename="x.xml"'},
                    )
                else:
                    await route.fulfill(status=404, body="not found")

            await page.route(f"{BASE}/**", handle)
            await page.goto(f"{BASE}/start")
            try:
                result = await asyncio.wait_for(call(page), 25)
            except Exception as e:  # noqa: BLE001 - asserted by the caller
                result = e
            await b.close()
            return result

    return asyncio.run(run()), log


@pytest.mark.parametrize("wrapper", list(WRAPPERS))
def test_the_wizard_control_inside_a_table_or_row_is_still_clicked(wrapper, tmp_path):
    # Step 5 calls download_metadata with the defaults: a control inside a table, grid
    # or row on the wizard page downloads the metadata (r8: exit 3 on a fresh install).
    out = str(tmp_path / "aws-id.xml")
    wizard = (
        "<main><h2>Step 2: Configure external identity provider</h2>"
        "<h3>Service provider metadata</h3>"
        + WRAPPERS[wrapper].format(x=CONTROL)
        + "<button>Next</button></main>"
    )
    result, _ = _serve(
        {"/start": wizard}, tmp_path,
        lambda page: browser.download_metadata(page, out, timeout=500, download_timeout=1500),
    )
    assert result is True, result
    assert open(out).read() == METADATA


# Multi-IdP Identity source tab: keycloak in the providers table, no tab control.
SETTINGS = """<main><h2>Identity source</h2>
<div>Identity source</div><div>External identity provider</div>
<h2>Identity providers (1)</h2>
<table><tr><th>Provider name</th></tr><tr><td><a href="/keycloak">keycloak</a></td></tr></table>
<button>Delete</button></main>"""


@pytest.mark.parametrize("wrapper", list(WRAPPERS))
def test_the_provider_page_control_inside_a_table_or_row_is_still_clicked(
    wrapper, tmp_path, monkeypatch
):
    async def no_overlays(page):
        return None

    monkeypatch.setattr(orchestrator, "dismiss_overlays", no_overlays)
    out = str(tmp_path / "aws-id.xml")
    provider = (
        "<main><h1>keycloak</h1><h2>Service provider metadata</h2>"
        + WRAPPERS[wrapper].format(x=CONTROL)
        + "<h2>Automatic provisioning</h2></main>"
    )
    result, _ = _serve(
        {"/start": SETTINGS, "/keycloak": provider}, tmp_path,
        lambda page: orchestrator.download_retry_metadata(
            page, out, timeout=500, download_timeout=1500
        ),
    )
    assert result == "'keycloak' provider page", result
    assert open(out).read() == METADATA


@pytest.mark.parametrize("wrapper", list(WRAPPERS))
def test_on_the_identity_source_tab_a_provider_in_any_table_form_is_never_opened(
    wrapper, tmp_path, monkeypatch
):
    # A provider named "Download metadata" in a providers list of each table, grid or
    # row form: its link matches the metadata selectors, and is left out on the tab.
    async def no_overlays(page):
        return None

    monkeypatch.setattr(orchestrator, "dismiss_overlays", no_overlays)
    out = str(tmp_path / "aws-id.xml")
    settings = (
        "<main><h2>Identity source</h2><div>External identity provider</div>"
        "<h2>Identity providers (2)</h2>"
        + WRAPPERS[wrapper].format(x='<a href="/partner">Download metadata</a>')
        # provider_link_selectors look for keycloak's link in a table.
        + '<table><tr><td><a href="/keycloak">keycloak</a></td></tr></table></main>'
    )
    provider = f"<main><h1>keycloak</h1>{CONTROL}</main>"
    result, log = _serve(
        {"/start": settings, "/keycloak": provider, "/partner": "<main>other</main>"},
        tmp_path,
        lambda page: orchestrator.download_retry_metadata(
            page, out, timeout=500, download_timeout=1500
        ),
    )
    assert result == "'keycloak' provider page", result
    assert "/partner" not in log
    assert open(out).read() == METADATA


def test_only_the_identity_source_tab_lookup_skips_tables():
    # The rule is scoped by the caller: exactly one call passes skip_in_table=True, the
    # first one in download_retry_metadata; the wizard and the provider page do not.
    src = pathlib.Path(orchestrator.__file__).read_text()
    tree = ast.parse(src)
    calls = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in ast.walk(fn):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                        and n.func.id == "download_metadata"):
                    skip = [k for k in n.keywords if k.arg == "skip_in_table"]
                    value = skip[0].value.value if skip else False
                    calls.append((fn.name, n.lineno, value))
    retry = sorted(c for c in calls if c[0] == "download_retry_metadata")
    others = [c for c in calls if c[0] not in ("download_retry_metadata",)]
    assert [c[2] for c in retry] == [True, False]  # the tab first, then the provider page
    assert others and all(c[2] is False for c in others)  # the wizard (step 5)


def test_a_wrong_download_never_replaces_a_good_file_already_there(tmp_path):
    # Pre-review r8 Smaller 5: the wrong file was saved over ``path`` and then deleted,
    # so a good file already there was lost. It now lands next to it and is discarded.
    out = tmp_path / "aws-id.xml"
    out.write_text(METADATA)
    page_html = f"<main>{WRONG}</main>"
    result, _ = _serve(
        {"/start": page_html}, tmp_path,
        lambda page: browser.download_metadata(
            page, str(out), timeout=500, download_timeout=1500
        ),
    )
    assert result is False, result
    assert out.read_text() == METADATA
    assert not os.path.exists(str(out) + ".part")


def test_is_saml_metadata(tmp_path):
    good, bad = tmp_path / "good.xml", tmp_path / "bad.xml"
    good.write_text(METADATA)
    bad.write_text("<html>not metadata</html>")
    assert browser.is_saml_metadata(str(good))
    assert not browser.is_saml_metadata(str(bad))
    assert not browser.is_saml_metadata(str(tmp_path / "missing.xml"))
