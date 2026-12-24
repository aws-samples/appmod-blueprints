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

import os
import subprocess
import sys

from .constants import ERROR_PAGE_HTML, ERROR_SCREENSHOT, privilege_prefix
from .errors import ConsoleChangedError
from .evidence import private_umask, should_take_error_screenshot
from .resilience import retry_nav
from .selectors import selectors_for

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


async def click_first_visible(page, selectors, timeout=10000, description="element"):
    """Try multiple selectors, click the first visible one.

    Raises ConsoleChangedError (exit code 3) naming ``description`` when none is visible:
    the console no longer shows any layout idc.selectors knows for that step.
    """
    for sel in selectors:
        try:
            el = await page.wait_for_selector(sel, state="visible", timeout=timeout)
            if el:
                await el.click()
                return el
        except Exception:
            continue
    raise ConsoleChangedError(
        description,
        f"none of {len(selectors)} known selectors became visible within "
        f"{timeout / 1000:g}s each: {selectors}",
    )


async def find_first_visible(page, selectors, timeout=5000):
    """Return the first visible element matching any selector, or None."""
    for sel in selectors:
        try:
            el = await page.wait_for_selector(sel, state="visible", timeout=timeout)
            if el:
                return el
        except Exception:
            continue
    return None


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
    # Wait for spinners to disappear
    for spinner_sel in selectors_for("loading_spinner"):
        try:
            await page.wait_for_selector(spinner_sel, state="hidden", timeout=5000)
        except Exception:
            pass


async def screenshot(page, path, debug):
    """Save a screenshot owner-only when ``debug`` is set. Returns True if written.

    The umask covers a file this call creates; the chmod also covers a file that
    already existed (an earlier run, another user), whose mode the write keeps.
    """
    if not debug:
        return False
    try:
        with private_umask():
            await page.screenshot(path=path)
        os.chmod(path, 0o600)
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


async def visible_candidates(page, selectors, timeout=5000):
    """Every distinct visible element matching any selector, in selector order.

    Waits up to ``timeout`` for the first one; returns [] when none shows up.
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


async def download_metadata(page, path, timeout=10000, download_timeout=10000):
    """Click each visible metadata-download control until one starts a download.

    A control that starts no download within ``download_timeout`` (another "Download"
    on the page, a help link) is skipped, and when it navigated away the page is brought
    back. Returns True once ``path`` is saved, False when no control downloaded.
    """
    for el in await visible_candidates(page, selectors_for("metadata_download"), timeout):
        url = page.url
        try:
            async with page.expect_download(timeout=download_timeout) as dl:
                await el.click()
            await (await dl.value).save_as(path)
            return True
        except PlaywrightTimeoutError:
            print("A metadata download control started no download: trying the next one.",
                  file=sys.stderr)
            if page.url != url:
                await page.go_back()
                await wait_for_stable(page, timeout=download_timeout)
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
        html = await page.content()
        with private_umask():
            with open(ERROR_PAGE_HTML, "w") as f:
                f.write(html)
        os.chmod(ERROR_PAGE_HTML, 0o600)
        saved.append(ERROR_PAGE_HTML)
    except Exception:
        pass
    return saved
