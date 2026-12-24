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
