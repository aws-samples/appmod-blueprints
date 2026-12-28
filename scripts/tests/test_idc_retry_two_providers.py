"""Retry metadata download with two identity providers on the Identity source tab.

elamaran11's review of #1392: a provider whose name contains "Download"
(Partner-Downloads) was taken for the metadata download control. The retry opened that
provider's page and timed out before it reached keycloak's. The Settings lookup must
take only a SAML metadata download control, never a link in the providers table, and
then open the keycloak provider. Headless Chromium on in-memory pages; skipped when
Playwright or its browser is not installed.
"""

import asyncio
import os
import sys

import pytest

pytest.importorskip("playwright.async_api")

from idc import orchestrator  # noqa: E402

BASE = "https://console.invalid"
METADATA = '<?xml version="1.0"?><md:EntityDescriptor entityID="https://example.invalid/saml"/>'

# Multi-IdP Identity source tab: two providers, no metadata download on the tab.
SETTINGS_TWO_PROVIDERS = """<main><h2>Identity source</h2>
<div>Identity source</div><div>External identity provider</div>
<h2>Identity providers (2)</h2>
<table><tr><th>Provider name</th><th>Authentication method</th></tr>
<tr><td><a href="{other_href}">{other_name}</a></td><td>SAML 2.0</td></tr>
<tr><td><a href="/keycloak">keycloak</a></td><td>SAML 2.0</td></tr></table>
<button>Delete</button><button>Add identity provider</button></main>"""

OTHER_PROVIDER = """<main><h1>other</h1><h2>Provider information</h2>
<h2>Automatic provisioning</h2><h3>Access tokens (0)</h3><button>Generate token</button></main>"""

KEYCLOAK_PROVIDER = """<main><h1>keycloak</h1><h2>Provider information</h2>
<h2>Service provider metadata</h2>
<button onclick="location.href='/aws-id.xml'">Download metadata file</button>
<h2>Automatic provisioning</h2><h3>Access tokens (0)</h3><button>Generate token</button></main>"""


def _run(other_name, other_href, tmp_path, monkeypatch):
    from playwright.async_api import async_playwright

    async def no_overlays(page):
        return None

    monkeypatch.setattr(orchestrator, "dismiss_overlays", no_overlays)
    out = str(tmp_path / "aws-id.xml")
    log = {"other_opened": False, "keycloak_opened": False, "downloaded": False}
    settings = SETTINGS_TWO_PROVIDERS.format(other_name=other_name, other_href=other_href)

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
                    await route.fulfill(content_type="text/html", body=settings)
                elif path == other_href:
                    log["other_opened"] = True
                    await route.fulfill(content_type="text/html", body=OTHER_PROVIDER)
                elif path == "/keycloak":
                    log["keycloak_opened"] = True
                    await route.fulfill(content_type="text/html", body=KEYCLOAK_PROVIDER)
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
                result = await asyncio.wait_for(
                    orchestrator.download_retry_metadata(page, out, timeout=500), 25
                )
            except Exception as e:  # noqa: BLE001 - the result is asserted below
                result = e
            await browser.close()
            return result

    result = asyncio.run(run())
    content = open(out).read() if os.path.exists(out) else None
    return result, log, content


@pytest.mark.parametrize(
    "other_name,other_href",
    [
        ("Partner-Downloads", "/partner"),  # the review's case: "Download" in the name
        ("Download", "/partner"),  # matches a control labelled exactly "Download"
        ("Partner", "/providers/metadata"),  # matches a[href*="metadata"]
        ("Download metadata", "/partner"),  # matches the metadata labels themselves
    ],
)
def test_a_provider_link_is_never_taken_for_the_metadata_download(
    other_name, other_href, tmp_path, monkeypatch
):
    result, log, content = _run(other_name, other_href, tmp_path, monkeypatch)
    assert result == "'keycloak' provider page", result
    assert not log["other_opened"]
    assert log["keycloak_opened"] and log["downloaded"]
    assert content == METADATA


def test_a_tab_control_after_a_matching_provider_link_is_the_one_clicked(
    tmp_path, monkeypatch
):
    # The tab has a page-level control labelled only "Download" (the last fallback) and
    # the providers table lists "Download metadata", which a link selector tried earlier
    # matches. Every lookup, the first and the one before each click, leaves the table
    # out, so the tab's own control downloads and no provider page opens.
    monkeypatch.setattr(
        sys.modules[__name__],
        "SETTINGS_TWO_PROVIDERS",
        SETTINGS_TWO_PROVIDERS.replace(
            "<button>Delete</button>",
            "<button onclick=\"location.href='/aws-id.xml'\">Download</button>"
            "<button>Delete</button>",
        ),
    )
    result, log, content = _run("Download metadata", "/partner", tmp_path, monkeypatch)
    assert result == "Identity source tab", result
    assert not log["other_opened"] and not log["keycloak_opened"]
    assert content == METADATA
