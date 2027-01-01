"""Playwright/Chromium console-navigation helpers.

Browser bootstrap (install Chromium + system deps on demand) and the resilient
page-interaction primitives used by the orchestrator. ``goto_with_retry`` now
delegates its backoff to the shared ``resilience.retry_nav`` policy rather than
hand-rolling the attempt loop.

Importing this module bootstraps Playwright (pip-installing it and Chromium if
absent), mirroring the original script's import-time behaviour. Keep it out of
unit tests that only need the pure resilience layer.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from .constants import ERROR_PAGE_HTML, ERROR_SCREENSHOT, privilege_prefix
from .errors import ConsoleChangedError
from .evidence import should_take_error_screenshot, write_private
from .resilience import retry_nav
from .selectors import IN_TABLE_JS, selectors_for

_CHROMIUM_YUM_DEPS = [
    "atk", "at-spi2-atk", "cups-libs", "libdrm", "libxkbcommon",
    "libXcomposite", "libXdamage", "libXrandr", "mesa-libgbm", "pango",
    "alsa-lib", "nss", "nspr", "libXScrnSaver", "libXtst", "gtk3",
]


def _install_system_deps():
    print("Installing Chromium system dependencies via yum...", file=sys.stderr)
    subprocess.run(privilege_prefix() + ["yum", "install", "-y"] + _CHROMIUM_YUM_DEPS, capture_output=True)


def ensure_playwright_browsers():
    """Install the Chromium browser + system deps if not already present."""
    try:
        from playwright._impl._driver import compute_driver_executable

        driver = compute_driver_executable()
        result = subprocess.run(
            [str(driver), "install", "--dry-run", "chromium"], capture_output=True, text=True
        )
        needs_install = result.returncode != 0
    except Exception:
        needs_install = True
    if needs_install:
        _install_system_deps()
        subprocess.check_call([sys.executable, "-m", "playwright", "install", "chromium"])


# Bootstrap the Playwright package itself (import-time, matches original script).
try:
    from playwright.async_api import async_playwright
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "playwright"])
    _install_system_deps()
    subprocess.check_call([sys.executable, "-m", "playwright", "install", "chromium"])
    from playwright.async_api import async_playwright

try:
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:  # a unit-test stub of playwright.async_api

    class PlaywrightTimeoutError(Exception):
        pass


async def first_visible(page, selectors, timeout=5000, poll_ms=250):
    """The first visible element of the first selector (in list order) that has one.

    All selectors race for one ``timeout`` in all: each round checks every selector, the
    earliest one in the list wins, and the wait ends at the first round that finds one.
    Awaiting each selector for the full timeout in turn added a dead wait per selector
    that did not match the page. Returns None at timeout.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout / 1000
    while True:
        for sel in selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return el
            except Exception:
                continue
        if loop.time() >= deadline:
            return None
        await page.wait_for_timeout(poll_ms)


async def click_first_visible(page, selectors, timeout=10000, description="element"):
    """Click the first visible element of ``selectors`` (see ``first_visible``).

    Raises ConsoleChangedError (exit code 3) naming ``description`` when none is visible:
    the page does not have the form idc.selectors knows for that step.
    """
    el = await first_visible(page, selectors, timeout)
    if el:
        await el.click()
        return el
    raise ConsoleChangedError(
        description,
        f"none of {len(selectors)} known selectors became visible within "
        f"{timeout / 1000:g}s: {selectors}",
    )


async def find_first_visible(page, selectors, timeout=5000):
    """Return the first visible element matching any selector, or None."""
    return await first_visible(page, selectors, timeout)


async def visible_texts(page, selectors):
    """The inner text of every visible element matching ``selectors``, deduplicated."""
    out = []
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(await loc.count()):
                el = loc.nth(i)
                if await el.is_visible():
                    text = (await el.inner_text()).strip()
                    if text and text not in out:
                        out.append(text)
        except Exception:
            continue
    return out


async def goto_with_retry(page, url, *, wait_until="domcontentloaded", retries=5, base_delay=3):
    """``page.goto()`` with retry/backoff on transient network errors.

    Chromium surfaces flaky IDE-network conditions (notably
    ``net::ERR_NETWORK_CHANGED`` when the network is reconfigured/saturated
    mid-request) as ``goto()`` exceptions. A single failure would otherwise abort
    the whole IDC federation. Transient errors (see
    ``resilience.TRANSIENT_NAV_ERROR_TOKENS``) are retried with exponential
    backoff; anything else re-raises immediately.
    """

    @retry_nav(retries=retries, base_delay=base_delay)
    async def _do():
        return await page.goto(url, wait_until=wait_until)

    return await _do()


async def wait_for_stable(page, timeout=10000):
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=timeout)
        except Exception:
            pass
    await page.wait_for_timeout(2000)
    # Wait for spinners to disappear. One that stays is reported, not fatal: the next step
    # may still find what it needs, and if it does not, the log says the page was loading.
    still_loading = []
    for spinner_sel in selectors_for("loading_spinner"):
        try:
            await page.wait_for_selector(spinner_sel, state="hidden", timeout=5000)
        except PlaywrightTimeoutError:
            still_loading.append(spinner_sel)
        except Exception:
            pass
    if still_loading:
        print(
            f"The page still shows a loading spinner ({', '.join(still_loading)}): going on.",
            file=sys.stderr,
        )


async def screenshot(page, path, debug):
    """Save a screenshot owner-only when ``debug`` is set. Returns True if written.

    The image is taken in memory and written by ``write_private`` (0600 before the first
    byte, O_NOFOLLOW), so neither a new nor an existing file is ever readable by others.
    """
    if not debug:
        return False
    try:
        write_private(path, await page.screenshot())
        return True
    except Exception:
        return False


async def dismiss_overlays(page):
    """Dismiss tutorial overlays, notification banners, cookie consents, etc."""
    for _ in range(10):
        dismissed = False
        for sel in selectors_for("overlay_dismiss"):
            try:
                btn = await page.wait_for_selector(sel, state="visible", timeout=1500)
                if btn:
                    await btn.click()
                    await page.wait_for_timeout(500)
                    dismissed = True
                    break
            except Exception:
                continue
        if not dismissed:
            break


# Every AWS SAML metadata document is an EntityDescriptor (as the Keycloak one step 6
# checks): any other downloaded file is not the metadata.
SAML_METADATA_MARKER = b"EntityDescriptor"


async def visible_candidates(page, selectors, timeout=5000, skip_in_table=False):
    """Every distinct visible element matching any selector, in selector order.

    Waits up to ``timeout`` for the first one; returns [] when none shows up. With
    ``skip_in_table``, an element inside a table, grid or row is left out.
    """
    if await find_first_visible(page, selectors, timeout=timeout) is None:
        return []
    seen, out = set(), []
    for sel in selectors:
        try:
            handles = await page.query_selector_all(sel)
        except Exception:
            continue
        for el in handles:
            try:
                if not await el.is_visible():
                    continue
                if skip_in_table and await el.evaluate(IN_TABLE_JS):
                    continue
                key = await el.evaluate(
                    "e => { if (!e.dataset.idcCandidate) "
                    "e.dataset.idcCandidate = String(Math.random()); "
                    "return e.dataset.idcCandidate; }"
                )
            except Exception:
                continue
            if key not in seen:
                seen.add(key)
                out.append(el)
    return out


def is_saml_metadata(path):
    """True when ``path`` is a file holding SAML metadata (an ``EntityDescriptor``)."""
    try:
        with open(path, "rb") as f:
            return SAML_METADATA_MARKER in f.read()
    except OSError:
        return False


async def download_metadata(page, path, timeout=10000, download_timeout=10000,
                            skip_in_table=False):
    """Click each visible metadata-download control until one downloads the SAML metadata.

    With ``skip_in_table`` (the Identity source tab of a retry), a match inside a table,
    grid or row is never clicked: on that tab it is an identity provider's name link in
    the providers table ("Partner-Downloads", "Download"). The wizard and the provider
    page have no providers table, so there every match counts. A control that starts no
    download within ``download_timeout`` (a help link) is skipped, and when it navigated
    away the page is brought back. A downloaded file that is not SAML metadata (no
    ``EntityDescriptor``) is discarded and the next control is tried; it never replaces
    a file already at ``path``. Returns True once ``path`` holds the metadata from this
    call, False when no control gave it.

    The controls are looked up again before each click: a navigation (and the go_back)
    replaces the document, so a handle taken before it is detached and its click raises.
    The i-th control of the fresh lookup is the next one. The first lookup only bounds
    the number of clicks.
    """
    selectors = selectors_for("metadata_download")
    part = path + ".part"
    count = len(await visible_candidates(page, selectors, timeout, skip_in_table))
    for i in range(count):
        candidates = await visible_candidates(page, selectors, timeout, skip_in_table)
        if i >= len(candidates):
            break
        url = page.url
        try:
            async with page.expect_download(timeout=download_timeout) as dl:
                await candidates[i].click()
            await (await dl.value).save_as(part)
        except PlaywrightTimeoutError:
            print("A metadata download control started no download: trying the next one.",
                  file=sys.stderr)
            if page.url != url:
                await page.go_back()
                await wait_for_stable(page, timeout=download_timeout)
            continue
        if is_saml_metadata(part):
            os.replace(part, path)
            return True
        os.remove(part)
        print("A metadata download control downloaded a file that is not SAML metadata: "
              "discarded it, trying the next one.", file=sys.stderr)
    return False


async def save_failure_evidence(page, debug, token_exposed):
    """Save a screenshot and the page HTML of a failure, owner-only. Returns the paths.

    Both are skipped once the SCIM token dialog was open, unless --debug (idc.evidence):
    the HTML holds the token as much as the screenshot does.
    """
    if not should_take_error_screenshot(debug, token_exposed):
        return []
    saved = []
    if await screenshot(page, ERROR_SCREENSHOT, True):
        saved.append(ERROR_SCREENSHOT)
    try:
        # Local only, owner-only: the HTML also holds console session metadata (CSRF
        # values, the account id in the navigation), not only what the screenshot shows.
        write_private(ERROR_PAGE_HTML, await page.content())
        saved.append(ERROR_PAGE_HTML)
    except Exception:
        pass
    return saved
