"""Retry on a fresh host: the AWS SAML metadata download of ``download_retry_metadata``.

A retry that finds the identity source already switched skips the wizard, so it must
download the AWS SAML metadata itself. The old console offers it on the Identity source
tab; the multi-IdP console (2026-12) only on the identity provider's own page. These tests
serve console-shaped pages from an in-memory route to headless Chromium and are skipped
when Playwright or its browser is not installed.
"""

import asyncio
import os

import pytest

pytest.importorskip("playwright.async_api")

from idc import orchestrator  # noqa: E402

BASE = "https://console.invalid"
METADATA = '<?xml version="1.0"?><md:EntityDescriptor entityID="https://example.invalid/saml"/>'

# Identity source tab, multi-IdP layout: providers table, no download link.
SETTINGS_PROVIDERS = """<main><h2>Identity source</h2>
<div>Identity source</div><div>External identity provider</div>
<h2>Identity providers (1)</h2>
<table><tr><th>Provider name</th><th>Authentication method</th></tr>
<tr><td><a href="/provider">{name}</a></td><td>SAML 2.0</td></tr></table>
<button>Delete</button><button>Add identity provider</button></main>"""

# The provider page: the download is a button (as in the console), not a link.
PROVIDER_WITH_DOWNLOAD = """<main><h1>keycloak</h1><h2>Provider information</h2>
<h2>Service provider metadata</h2>
<button onclick="location.href='/aws-id.xml'">Download metadata file</button>
<h2>Automatic provisioning</h2><h3>Access tokens (0)</h3><button>Generate token</button></main>"""

PROVIDER_WITHOUT_DOWNLOAD = """<main><h1>keycloak</h1><h2>Provider information</h2>
<h2>Automatic provisioning</h2><h3>Access tokens (0)</h3><button>Generate token</button></main>"""

# Old single-source layout: the Identity source tab itself has the link.
SETTINGS_OLD_WITH_DOWNLOAD = """<main><h2>Identity source</h2>
<div>Identity source</div><div>External identity provider</div>
<a href="/aws-id.xml">Download metadata file</a>
<h2>Provisioning</h2><button>Enable</button></main>"""

SETTINGS_OLD_NO_DOWNLOAD = """<main><h2>Identity source</h2>
<div>Identity source</div><div>External identity provider</div>
<h2>Provisioning</h2><button>Enable</button></main>"""


def _run(settings_html, provider_html, tmp_path, monkeypatch):
    """Open the Identity source tab, call the helper, return (result-or-error, log, file)."""
    from playwright.async_api import async_playwright

    async def no_overlays(page):
        return None

    monkeypatch.setattr(orchestrator, "dismiss_overlays", no_overlays)
    out = str(tmp_path / "aws-id.xml")
    log = {"provider_opened": False, "downloaded": False}

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:  # browser binary missing
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page(accept_downloads=True)

            async def handle(route):
                path = route.request.url[len(BASE):]
                if path == "/settings":
                    await route.fulfill(content_type="text/html", body=settings_html)
                elif path == "/provider" and provider_html is not None:
                    log["provider_opened"] = True
                    await route.fulfill(content_type="text/html", body=provider_html)
                elif path == "/aws-id.xml":
                    log["downloaded"] = True
                    await route.fulfill(
                        body=METADATA,
                        headers={
                            "Content-Type": "application/xml",
                            "Content-Disposition": 'attachment; filename="aws-id.xml"',
                        },
                    )
                else:
                    await route.fulfill(status=404, body="not found")

            await page.route(f"{BASE}/**", handle)
            await page.goto(f"{BASE}/settings")
            try:
                result = await orchestrator.download_retry_metadata(page, out, timeout=500)
            except RuntimeError as e:
                result = e
            await browser.close()
            return result

    result = asyncio.run(run())
    content = open(out).read() if os.path.exists(out) else None
    return result, log, content


def test_two_page_retry_downloads_from_the_provider_page(tmp_path, monkeypatch):
    # The defect elamaran11 reproduced: Settings has no link, the provider page has it.
    result, log, content = _run(
        SETTINGS_PROVIDERS.format(name="keycloak"), PROVIDER_WITH_DOWNLOAD, tmp_path, monkeypatch
    )
    assert result == "'keycloak' provider page"
    assert log["provider_opened"] and log["downloaded"]
    assert content == METADATA


def test_provider_link_is_matched_without_case(tmp_path, monkeypatch):
    result, log, content = _run(
        SETTINGS_PROVIDERS.format(name="Keycloak"), PROVIDER_WITH_DOWNLOAD, tmp_path, monkeypatch
    )
    assert result == "'keycloak' provider page"
    assert content == METADATA


def test_settings_link_is_used_first_and_the_provider_is_not_opened(tmp_path, monkeypatch):
    # Old layout: unchanged path, the download comes from the Identity source tab.
    result, log, content = _run(SETTINGS_OLD_WITH_DOWNLOAD, PROVIDER_WITH_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab"
    assert not log["provider_opened"]
    assert content == METADATA


def test_no_link_and_no_provider_fails_clearly(tmp_path, monkeypatch):
    result, log, content = _run(SETTINGS_OLD_NO_DOWNLOAD, None, tmp_path, monkeypatch)
    assert isinstance(result, RuntimeError)
    msg = str(result)
    assert "shows no metadata download link" in msg
    assert "lists no 'keycloak' identity provider" in msg
    assert content is None and not log["downloaded"]


def test_provider_page_without_link_fails_clearly(tmp_path, monkeypatch):
    result, log, content = _run(
        SETTINGS_PROVIDERS.format(name="keycloak"), PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch
    )
    assert isinstance(result, RuntimeError)
    msg = str(result)
    assert log["provider_opened"]
    assert "neither the Identity source tab nor the 'keycloak' provider page" in msg
    assert content is None and not log["downloaded"]


def test_every_provider_link_selector_matches_the_whole_name_in_any_case():
    from playwright.async_api import async_playwright

    from idc.provisioning import provider_link_selectors

    dom = """<table>
      <tr><td><a id="ours" href="#/p/1"><span>Keycloak</span></a></td></tr>
      <tr><td><a id="old" href="#/p/2">keycloak-old</a></td></tr>
      <tr><td><a id="pre" href="#/p/3">my-keycloak</a></td></tr></table>
      <a id="docs" href="#/d">keycloak</a>"""

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page()
            await page.set_content(dom)
            hits = []
            for s in provider_link_selectors("keycloak"):
                loc = page.locator(s)
                hits.append(
                    [await loc.nth(i).evaluate("e => e.closest('[id]').id") for i in range(await loc.count())]
                )
            await browser.close()
            return hits

    assert asyncio.run(run()) == [["ours"], ["ours"]]


# --- r4: a Download control that starts no download must not end the run ---------------
# Pre-review r3 nit: the tab's first "Download" match was clicked and the run waited for
# a download that never came, instead of moving on to the provider page.

# Multi-IdP tab with an unrelated "Download" link (no file) next to the providers table.
SETTINGS_PROVIDERS_OTHER_DOWNLOAD = SETTINGS_PROVIDERS.format(name="keycloak").replace(
    "<button>Delete</button>", '<a href="#">Download</a><button>Delete</button>'
)
# A "Download metadata file" control that starts no download (broken or not yet wired).
SETTINGS_PROVIDERS_DEAD_METADATA_BUTTON = SETTINGS_PROVIDERS.format(name="keycloak").replace(
    "<button>Delete</button>", "<button>Download metadata file</button><button>Delete</button>"
)
# A documentation link whose href mentions metadata: it navigates away, no download.
SETTINGS_PROVIDERS_HELP_LINK = SETTINGS_PROVIDERS.format(name="keycloak").replace(
    "<button>Delete</button>",
    '<a href="/docs/saml-metadata">Learn about metadata</a><button>Delete</button>',
)


def _run_r4(settings_html, provider_html, tmp_path, monkeypatch):
    """Like _run, with a 1.5 s download wait and a page default timeout of 3 s."""
    from playwright.async_api import async_playwright

    async def no_overlays(page):
        return None

    monkeypatch.setattr(orchestrator, "dismiss_overlays", no_overlays)
    out = str(tmp_path / "aws-id.xml")
    log = {"provider_opened": False, "downloaded": False, "docs_opened": False,
           "wrong_downloaded": False, "settings_loads": 0}
    # A list serves one page per load of /settings (the last one repeats): the page a
    # go_back brings back may differ from the first one.
    pages = settings_html if isinstance(settings_html, list) else [settings_html]

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page(accept_downloads=True)
            page.set_default_timeout(3000)

            async def handle(route):
                path = route.request.url[len(BASE):]
                if path == "/settings":
                    body = pages[min(log["settings_loads"], len(pages) - 1)]
                    log["settings_loads"] += 1
                    # no-store: a go_back reloads the page instead of the back/forward cache
                    await route.fulfill(
                        content_type="text/html", body=body,
                        headers={"Cache-Control": "no-store"},
                    )
                elif path == "/provider":
                    log["provider_opened"] = True
                    await route.fulfill(content_type="text/html", body=provider_html)
                elif path == "/wrong.xml":
                    log["wrong_downloaded"] = True
                    await route.fulfill(
                        body="<html>not the metadata</html>",
                        headers={
                            "Content-Type": "application/xml",
                            "Content-Disposition": 'attachment; filename="wrong.xml"',
                        },
                    )
                elif path == "/docs/saml-metadata":
                    log["docs_opened"] = True
                    await route.fulfill(content_type="text/html", body="<main><h1>Docs</h1></main>")
                elif path == "/aws-id.xml":
                    log["downloaded"] = True
                    await route.fulfill(
                        body=METADATA,
                        headers={
                            "Content-Type": "application/xml",
                            "Content-Disposition": 'attachment; filename="aws-id.xml"',
                        },
                    )
                else:
                    await route.fulfill(status=404, body="not found")

            await page.route(f"{BASE}/**", handle)
            await page.goto(f"{BASE}/settings")
            try:
                result = await orchestrator.download_retry_metadata(
                    page, out, timeout=500, download_timeout=1500
                )
            except Exception as e:  # noqa: BLE001 — a timeout is the defect under test
                result = e
            await browser.close()
            return result

    result = asyncio.run(run())
    content = open(out).read() if os.path.exists(out) else None
    return result, log, content


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(SETTINGS_PROVIDERS_OTHER_DOWNLOAD, id="unrelated-download-link"),
        pytest.param(SETTINGS_PROVIDERS_DEAD_METADATA_BUTTON, id="metadata-button-no-file"),
        pytest.param(SETTINGS_PROVIDERS_HELP_LINK, id="help-link-navigates"),
    ],
)
def test_a_tab_control_without_a_download_falls_back_to_the_provider_page(
    settings, tmp_path, monkeypatch
):
    result, log, content = _run_r4(settings, PROVIDER_WITH_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "'keycloak' provider page", result
    assert log["provider_opened"] and log["downloaded"]
    assert content == METADATA


def test_no_working_download_anywhere_is_a_console_change(tmp_path, monkeypatch):
    from idc.errors import ConsoleChangedError

    result, log, content = _run_r4(
        SETTINGS_PROVIDERS_DEAD_METADATA_BUTTON, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch
    )
    assert isinstance(result, ConsoleChangedError), result
    assert result.step == "retry metadata download"
    assert log["provider_opened"] and content is None


def test_a_dead_control_is_skipped_for_the_next_one_on_the_same_tab(tmp_path, monkeypatch):
    # Old layout with two controls, the first one dead: the second one downloads, from
    # the tab itself (no providers table to fall back to).
    settings = SETTINGS_OLD_WITH_DOWNLOAD.replace(
        '<a href="/aws-id.xml">', '<button>Download metadata file</button><a href="/aws-id.xml">'
    )
    result, log, content = _run_r4(settings, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert log["downloaded"] and not log["provider_opened"]
    assert content == METADATA


# --- r7: a control that navigates away must not leave the next one detached ----------
# Pre-review r6 point 3: the candidates were looked up once; after go_back the next handle
# belonged to the replaced document and its click raised a Playwright Error (not a
# timeout), so the run ended instead of trying that control.


def test_the_control_after_one_that_navigated_away_is_looked_up_again(tmp_path, monkeypatch):
    # The first control (a button, so the semantic button selector puts it first) opens a
    # documentation page and starts no download; the second one, a link, downloads.
    settings = SETTINGS_OLD_WITH_DOWNLOAD.replace(
        '<a href="/aws-id.xml">',
        "<button onclick=\"location.href='/docs/saml-metadata'\">Download metadata file</button>"
        '<a href="/aws-id.xml">',
    )
    result, log, content = _run_r4(settings, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert log["docs_opened"] and log["downloaded"] and not log["provider_opened"]
    assert content == METADATA


# r6 point 4: a control labelled only "Download" is the last fallback.
SETTINGS_OLD_BARE_DOWNLOAD = SETTINGS_OLD_NO_DOWNLOAD.replace(
    "<h2>Provisioning</h2>",
    "<button>Download CSV</button>"
    "<button onclick=\"location.href='/aws-id.xml'\">Download</button><h2>Provisioning</h2>",
)


def test_a_control_labelled_only_download_is_the_last_fallback(tmp_path, monkeypatch):
    result, log, content = _run_r4(SETTINGS_OLD_BARE_DOWNLOAD, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert log["downloaded"] and not log["provider_opened"]
    assert content == METADATA


def test_the_known_label_still_wins_over_a_bare_download(tmp_path, monkeypatch):
    # A bare "Download" placed first in the page that would start the wrong file: the
    # "Download metadata file" control is still clicked first.
    settings = SETTINGS_OLD_WITH_DOWNLOAD.replace(
        '<a href="/aws-id.xml">', '<a href="/other.csv">Download</a><a href="/aws-id.xml">'
    )
    result, log, content = _run_r4(settings, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert content == METADATA


# --- r8 ---------------------------------------------------------------------------
# Pre-review r7 point 4: a control that downloads a file that is not SAML metadata. The
# file is deleted and the next control is tried; it never stays in place of the metadata.
WRONG_FIRST = SETTINGS_OLD_WITH_DOWNLOAD.replace(
    '<a href="/aws-id.xml">',
    "<button onclick=\"location.href='/wrong.xml'\">Download metadata file</button>"
    '<a href="/aws-id.xml">',
)


def test_a_downloaded_file_that_is_not_saml_metadata_is_replaced_by_the_next_control(
    tmp_path, monkeypatch
):
    result, log, content = _run_r4(WRONG_FIRST, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert log["wrong_downloaded"] and log["downloaded"]
    assert content == METADATA


def test_only_a_file_that_is_not_saml_metadata_is_deleted_and_a_console_change(
    tmp_path, monkeypatch
):
    from idc.errors import ConsoleChangedError

    settings = SETTINGS_OLD_NO_DOWNLOAD.replace(
        "<h2>Provisioning</h2>",
        "<button onclick=\"location.href='/wrong.xml'\">Download metadata file</button>"
        "<h2>Provisioning</h2>",
    )
    result, log, content = _run_r4(settings, PROVIDER_WITHOUT_DOWNLOAD, tmp_path, monkeypatch)
    assert isinstance(result, ConsoleChangedError), result
    assert log["wrong_downloaded"]
    assert content is None  # the wrong file is not left behind for the next run


# Pre-review r7 point 3: the page a go_back brings back shows one control fewer (an SPA
# still rendering). The loop stops on the bound instead of indexing past the list, and
# the retry goes on to the provider page.
TWO_CONTROLS = SETTINGS_PROVIDERS.format(name="keycloak").replace(
    "<button>Delete</button>",
    "<button onclick=\"location.href='/docs/saml-metadata'\">Download metadata file</button>"
    "<button>Download metadata</button><button>Delete</button>",
)
ONE_CONTROL = SETTINGS_PROVIDERS.format(name="keycloak").replace(
    "<button>Delete</button>",
    "<button onclick=\"location.href='/docs/saml-metadata'\">Download metadata file</button>"
    "<button>Delete</button>",
)


def test_one_control_fewer_after_go_back_goes_on_to_the_provider_page(tmp_path, monkeypatch):
    result, log, content = _run_r4(
        [TWO_CONTROLS, ONE_CONTROL], PROVIDER_WITH_DOWNLOAD, tmp_path, monkeypatch
    )
    assert result == "'keycloak' provider page", result
    assert log["docs_opened"] and log["settings_loads"] >= 2
    assert log["provider_opened"] and content == METADATA
