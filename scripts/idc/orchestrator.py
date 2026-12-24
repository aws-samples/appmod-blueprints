"""Orchestration of the end-to-end IDC ↔ Keycloak configuration flow.

Drives the AWS console browser automation (identity-source change, SCIM
enablement, token extraction) and stitches together the credentials, keycloak,
and scim modules. The transient-wait for the Keycloak SAML descriptor now uses
the shared ``resilience.poll_until`` helper instead of a hand-rolled
``while deadline`` loop.
"""

from __future__ import annotations

import json
import os
import re
import sys

import requests

from .browser import (
    async_playwright,
    click_first_visible,
    dismiss_overlays,
    ensure_playwright_browsers,
    find_first_visible,
    goto_with_retry,
    screenshot,
    wait_for_stable,
)
from .constants import (
    AWS_METADATA_FILE,
    ERROR_SCREENSHOT,
    KEYCLOAK_SAML_FILE,
    SCIM_DATA_FILE,
    STORAGE_STATE_FILE,
)
from .credentials import get_console_signin_url
from .evidence import should_take_error_screenshot
from .keycloak import create_keycloak_saml_client
from .provisioning import (
    ENABLE,
    EXTERNAL,
    GENERATE_TOKEN_SELECTORS,
    PROVIDER_NAME,
    PROVIDER_NAME_INPUT_SELECTORS,
    REGENERATE,
    UNREAD_TOKEN_HINT,
    VISIBLE_BUTTON_TEXTS_JS,
    decide_provider_scim_action,
    decide_provisioning_action,
    enable_button_xpath,
    identity_source_state,
    is_identity_providers_layout,
    provider_link_selectors,
    token_dialog_ready,
    undecided_source_error,
    wizard_did_not_advance,
)
from .resilience import poll_until
from .scim import export_to_aws_scim, verify_federation_active


# AWS SAML metadata download link: the wizard's step 5, and the Identity source tab when
# a retry skips the wizard.
METADATA_DOWNLOAD_SELECTORS = [
    '[data-testid="saml-metadata"]',
    'a:has-text("Download metadata file")',
    'button:has-text("Download metadata file")',
    'a:has-text("Download metadata")',
    'button:has-text("Download metadata")',
    'a:has-text("Download")',
    'a[href*="metadata"]',
]


async def download_retry_metadata(page, path, timeout=10000):
    """Download the AWS SAML metadata when a retry skipped the wizard; return its source.

    The old console offers the download on the Identity source tab. The multi-IdP console
    (2026-12) offers it only on the identity provider's own page, so when the tab has no
    link, open the provider (its link in the Identity providers table) and take it there.
    Raise when neither page offers it. Runs before any SCIM token exists: no screenshot
    policy is involved.
    """
    download_btn = await find_first_visible(page, METADATA_DOWNLOAD_SELECTORS, timeout=timeout)
    source = "Identity source tab"
    if not download_btn:
        provider_link = await find_first_visible(
            page, provider_link_selectors(PROVIDER_NAME), timeout=timeout
        )
        if not provider_link:
            raise RuntimeError(
                f"Identity source already switched, but {path} from the earlier run is "
                "missing, the Identity source tab shows no metadata download link and lists "
                f"no '{PROVIDER_NAME}' identity provider to download it from"
            )
        print(
            f"No metadata download link on the Identity source tab: opening the "
            f"'{PROVIDER_NAME}' provider page...",
            file=sys.stderr,
        )
        await provider_link.click()
        await wait_for_stable(page)
        await dismiss_overlays(page)
        download_btn = await find_first_visible(
            page, METADATA_DOWNLOAD_SELECTORS, timeout=timeout
        )
        if not download_btn:
            raise RuntimeError(
                f"Identity source already switched, but {path} from the earlier run is "
                "missing and neither the Identity source tab nor the "
                f"'{PROVIDER_NAME}' provider page shows a metadata download link"
            )
        source = f"'{PROVIDER_NAME}' provider page"
    async with page.expect_download() as dl:
        await download_btn.click()
    await (await dl.value).save_as(path)
    print(f"Saved AWS metadata to {path} (from the {source})", file=sys.stderr)
    return source


async def configure_identity_center(
    region: str,
    keycloak_dns: str,
    instance_id: str,
    keycloak_admin_password: str,
    headless: bool = True,
    debug: bool = False,
    reuse_session: bool = True,
    scim_only: bool = False,
    keycloak_client_only: bool = False,
    verify_username: str = "user1",
) -> dict:

    if scim_only:
        data = json.load(open(SCIM_DATA_FILE))
        export_to_aws_scim(keycloak_dns, keycloak_admin_password, data["endpoint"], data["token"])
        verify_federation_active(region, expected_username=verify_username)
        return data

    if keycloak_client_only:
        create_keycloak_saml_client(
            keycloak_dns, keycloak_admin_password, open(AWS_METADATA_FILE).read()
        )
        # Truthy, so main() exits 0: an empty dict made a successful run exit 1. The client
        # was created or already existed (409); any other Keycloak error has raised.
        return {"keycloak_client": "ok"}

    sso_url = f"https://{region}.console.aws.amazon.com/singlesignon/home?region={region}"
    settings_url = f"{sso_url}#/instances/{instance_id}/settings"

    ensure_playwright_browsers()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        storage_state = (
            STORAGE_STATE_FILE if reuse_session and os.path.exists(STORAGE_STATE_FILE) else None
        )
        context = await browser.new_context(ignore_https_errors=True, storage_state=storage_state)
        page = await context.new_page()
        page.set_default_timeout(60000)
        token_exposed = False

        try:
            # --- Step 1: Sign in to AWS Console ---
            logged_in = False
            if storage_state:
                print("Reusing existing session...", file=sys.stderr)
                await goto_with_retry(page, sso_url, wait_until="domcontentloaded")
                await wait_for_stable(page)
                # Check if we're actually logged in (look for account menu)
                logged_in = (
                    "console.aws" in page.url
                    and "signin" not in page.url.lower()
                    and await page.locator(
                        '[data-testid="awsc-nav-account-menu-button"], #nav-usernameMenu, [data-testid="account-menu"]'
                    ).count()
                    > 0
                )
            if not logged_in:
                print("Signing into AWS Console...", file=sys.stderr)
                await goto_with_retry(
                    page, get_console_signin_url(sso_url), wait_until="domcontentloaded"
                )
                await wait_for_stable(page)
                await context.storage_state(path=STORAGE_STATE_FILE)
                print(f"Session saved to {STORAGE_STATE_FILE}", file=sys.stderr)
            await dismiss_overlays(page)
            await screenshot(page, "/tmp/step1.png", debug)

            # --- Step 2: Navigate to Settings → Identity source tab ---
            print("Navigating to Identity source settings...", file=sys.stderr)
            await goto_with_retry(page, settings_url, wait_until="domcontentloaded")
            await wait_for_stable(page)
            await dismiss_overlays(page)
            # Click the Identity source tab — try data-testid first, then text
            await click_first_visible(
                page,
                [
                    '[data-testid="identity-source"]',
                    'button:has-text("Identity source")',
                    'a:has-text("Identity source")',
                    '[role="tab"]:has-text("Identity source")',
                ],
                description="Identity source tab",
            )
            await wait_for_stable(page)
            await screenshot(page, "/tmp/step2.png", debug)

            # --- Step 2b: identity source already switched by an earlier run? ---
            # A retry of task install (or of idc:configure) must not reopen the Change
            # identity source wizard once a first pass has switched to Keycloak: resume at
            # SCIM instead. The providers table may render after the tab, so poll.
            source = None
            for _ in range(10):
                tab_text = await page.evaluate("() => document.body.innerText")
                provider_listed = is_identity_providers_layout(tab_text) and (
                    await find_first_visible(
                        page, provider_link_selectors(PROVIDER_NAME), timeout=2000
                    )
                    is not None
                )
                source = identity_source_state(tab_text, provider_listed)
                if source is not None:
                    break
                await page.wait_for_timeout(1000)
            if source is None:
                # Fail closed: an undecided tab (a providers table whose rows never showed
                # our provider, or no known signal) must not reopen the wizard.
                raise RuntimeError(undecided_source_error(tab_text, PROVIDER_NAME))
            already_external = source == EXTERNAL
            if already_external:
                print(
                    "Identity source already set to the external identity provider "
                    f"'{PROVIDER_NAME}' (earlier run): skipping the Change identity source "
                    "wizard, resuming at automatic provisioning.",
                    file=sys.stderr,
                )
                # Step 11 needs the AWS SAML metadata the wizard downloads. A retry on a
                # fresh host (new CodeBuild build) no longer has it: download it now, and
                # fail now, before a SCIM token is generated (IDC allows at most 2), when
                # no page offers it.
                if not os.path.exists(AWS_METADATA_FILE):
                    await download_retry_metadata(page, AWS_METADATA_FILE)

            if not already_external:
                # --- Step 3: Actions → Change identity source ---
                print("Opening 'Change identity source'...", file=sys.stderr)
                await click_first_visible(
                    page,
                    [
                        '[data-testid="identity-source-actions"]',
                        'button:has-text("Actions")',
                    ],
                    description="Actions button",
                )
                await page.wait_for_timeout(1000)
                await click_first_visible(
                    page,
                    [
                        '[data-testid="CHANGE_IDENTITY_SOURCE"]',
                        'li:has-text("Change identity source")',
                        'a:has-text("Change identity source")',
                        '[role="menuitem"]:has-text("Change identity source")',
                        'button:has-text("Change identity source")',
                    ],
                    description="Change identity source menu item",
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step3.png", debug)

                # --- Step 4: Select "External identity provider" → Next ---
                print("Selecting 'External identity provider'...", file=sys.stderr)
                # Click the radio/card for external IdP — try multiple patterns
                await click_first_visible(
                    page,
                    [
                        'text="External identity provider"',
                        ':has-text("External identity provider") >> input[type="radio"]',
                        'label:has-text("External identity provider")',
                        '[class*="card"]:has-text("External identity provider")',
                    ],
                    description="External identity provider option",
                )
                await page.wait_for_timeout(500)
                # Click Next — avoid tutorial overlay "Next" by targeting the wizard/form area
                await click_first_visible(
                    page,
                    [
                        '[data-testid="wizard-next-button"]',
                        'main button:has-text("Next")',
                        '[class*="wizard"] button:has-text("Next")',
                        'form button:has-text("Next")',
                        'button:has-text("Next")',
                    ],
                    description="Next button",
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step4.png", debug)

                # --- Step 5: Download AWS SAML metadata ---
                print("Downloading AWS SAML metadata...", file=sys.stderr)
                download_btn = await find_first_visible(
                    page, METADATA_DOWNLOAD_SELECTORS, timeout=10000
                )
                if not download_btn:
                    await screenshot(page, "/tmp/step5_fail.png", debug)
                    raise RuntimeError("Could not find AWS metadata download button")
                async with page.expect_download() as dl:
                    await download_btn.click()
                await (await dl.value).save_as(AWS_METADATA_FILE)
                print(f"Saved AWS metadata to {AWS_METADATA_FILE}", file=sys.stderr)
                await screenshot(page, "/tmp/step5.png", debug)

                # --- Step 6: Wait for Keycloak SAML descriptor ---
                print("Waiting for Keycloak SAML descriptor...", file=sys.stderr)
                saml_url = (
                    f"https://{keycloak_dns}/keycloak/realms/platform/protocol/saml/descriptor"
                )

                # 5 min is ample: the caller (task idc:configure) already waits for the
                # SAML descriptor (HTTP 200) before invoking this script, so the realm
                # exists and the descriptor responds in seconds. Fail fast otherwise
                # (was 1800s / 30 min — a 30-minute hang on failure, see #821/#856).
                def _fetch_saml_descriptor():
                    resp = requests.get(saml_url, verify=False, timeout=10)
                    if resp.status_code == 200 and "EntityDescriptor" in resp.text:
                        return resp.text
                    return None

                descriptor = poll_until(
                    _fetch_saml_descriptor,
                    timeout=300,
                    interval=30,
                    retry_on=(requests.RequestException,),
                    description="Keycloak SAML endpoint",
                )
                with open(KEYCLOAK_SAML_FILE, "w") as f:
                    f.write(descriptor)
                print(f"Saved Keycloak SAML descriptor to {KEYCLOAK_SAML_FILE}", file=sys.stderr)

                # --- Step 7: Upload Keycloak SAML metadata → Next ---
                print("Uploading Keycloak SAML metadata...", file=sys.stderr)
                file_input = await find_first_visible(
                    page,
                    [
                        'input[type="file"]',
                    ],
                    timeout=10000,
                )
                if not file_input:
                    # Sometimes the file input is hidden; find it without visibility check
                    file_input = await page.query_selector('input[type="file"]')
                if file_input:
                    await file_input.set_input_files(KEYCLOAK_SAML_FILE)
                else:
                    raise RuntimeError("Could not find file upload input")
                await page.wait_for_timeout(2000)
                # The multi-IdP wizard requires a "Provider name" before Next; the old wizard
                # has no such field, so skip it there.
                provider_name_input = await find_first_visible(
                    page, PROVIDER_NAME_INPUT_SELECTORS, timeout=5000
                )
                if provider_name_input:
                    await provider_name_input.fill(PROVIDER_NAME)
                await click_first_visible(
                    page,
                    [
                        '[data-testid="wizard-next-button"]',
                        'main button:has-text("Next")',
                        '[class*="wizard"] button:has-text("Next")',
                        'button:has-text("Next")',
                    ],
                    description="Next button after upload",
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step7.png", debug)

                # --- Step 8: Confirm — type ACCEPT and click confirm button ---
                print("Confirming identity source change...", file=sys.stderr)
                # Find the ACCEPT text input — try multiple selectors
                accept_input = await find_first_visible(
                    page,
                    [
                        'input[placeholder*="ACCEPT"]',
                        'input[placeholder*="accept"]',
                        'input[placeholder*="CONFIRM"]',
                    ],
                    timeout=5000,
                )
                # Only the confirmation field: a generic text input may be another field of a
                # wizard step that did not advance (e.g. Provider name). When the field is
                # missing, a wizard that refused Next stays on its page, with "<Field> is
                # required." or with any other message, and still shows Next: say so.
                if not accept_input:
                    stuck = wizard_did_not_advance(
                        await page.evaluate("() => document.body.innerText"),
                        await page.evaluate(VISIBLE_BUTTON_TEXTS_JS),
                    )
                    if stuck:
                        raise RuntimeError(f"Change identity source wizard did not advance: {stuck}")
                    raise RuntimeError("Could not find the ACCEPT confirmation input")
                await accept_input.fill("ACCEPT")

                await page.wait_for_timeout(500)
                # Click the confirm button — try many variations
                await click_first_visible(
                    page,
                    [
                        'button:has-text("Change identity source")',
                        'button:has-text("Confirm")',
                        'button:has-text("Submit")',
                        '[data-testid="wizard-submit-button"]',
                        'main button.awsui-button--primary:not(:has-text("Cancel")):not(:has-text("Previous"))',
                        'button.awsui-button--primary',
                    ],
                    timeout=15000,
                    description="Change identity source confirm button",
                )
                await wait_for_stable(page)
                await page.wait_for_timeout(3000)
                await screenshot(page, "/tmp/step8.png", debug)

                # Verify success — look for success banner or check we're back on settings
                page_text = await page.evaluate("() => document.body.innerText")
                if (
                    "successfully changed" in page_text.lower()
                    or "external identity provider" in page_text.lower()
                ):
                    print("Identity source change confirmed!", file=sys.stderr)
                else:
                    print(
                        f"WARNING: Could not confirm success. Page text snippet: {page_text[:200]}",
                        file=sys.stderr,
                    )

            # --- Step 9: Enable automatic provisioning ---
            print("Enabling automatic provisioning...", file=sys.stderr)
            # Dismiss any overlays/tooltips aggressively
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)
            await page.evaluate(
                "document.querySelectorAll('[class*=\"popover\"], [class*=\"hotspot\"], [class*=\"tutorial-overlay\"]').forEach(e => e.remove())"
            )
            await dismiss_overlays(page)
            # Click Settings in left nav (use CSS selector for the nav link)
            settings_clicked = False
            for sel in [
                'nav a:text-is("Settings")',
                'aside a:text-is("Settings")',
                '[class*="navigation"] a:text-is("Settings")',
                'a:text-is("Settings")',
            ]:
                try:
                    link = await page.wait_for_selector(sel, state="visible", timeout=3000)
                    if link:
                        await link.click()
                        await wait_for_stable(page)
                        settings_clicked = True
                        break
                except Exception:
                    continue
            if not settings_clicked:
                # Try direct URL navigation
                await goto_with_retry(
                    page,
                    f"{sso_url}#/instances/{instance_id}/settings",
                    wait_until="domcontentloaded",
                )
                await wait_for_stable(page)
            await dismiss_overlays(page)
            await page.wait_for_timeout(2000)
            # The multi-IdP console (2026-12) lists an "Identity providers" table on the
            # Identity source tab and moved SCIM to each provider's own page. Open that tab
            # (it is the default one) to tell the two layouts apart.
            for tab_sel in [
                'role=tab[name="Identity source"]',
                '[data-testid="identity-source"]',
                'button:has-text("Identity source")',
            ]:
                try:
                    tab = await page.wait_for_selector(tab_sel, state="visible", timeout=3000)
                    if tab:
                        await tab.click()
                        await wait_for_stable(page)
                        break
                except Exception:
                    continue
            # The Identity providers table may render after the tab: give it a few seconds
            # before taking the old Settings-level path.
            providers_layout = False
            for _ in range(10):
                if is_identity_providers_layout(
                    await page.evaluate("() => document.body.innerText")
                ):
                    providers_layout = True
                    break
                await page.wait_for_timeout(1000)
            if providers_layout:
                print("Identity providers layout: opening the provider page...", file=sys.stderr)
                await click_first_visible(
                    page,
                    provider_link_selectors(PROVIDER_NAME),
                    timeout=10000,
                    description=f"identity provider '{PROVIDER_NAME}' link",
                )
                await wait_for_stable(page)
                await dismiss_overlays(page)
                await screenshot(page, "/tmp/step9_before_enable.png", debug)
                action, reason = decide_provider_scim_action(
                    await page.evaluate("() => document.body.innerText")
                )
                print(f"Provisioning state: {reason}", file=sys.stderr)
                if action not in (ENABLE, REGENERATE):
                    raise RuntimeError(f"Cannot enable automatic provisioning: {reason}")
                # Generate token opens the token dialog (idc.evidence: set before the click).
                token_exposed = True
                await click_first_visible(
                    page,
                    GENERATE_TOKEN_SELECTORS,
                    timeout=15000,
                    description="Generate token button",
                )
            else:
                # Click Provisioning tab/link
                for tab_sel in [
                    'a:text-is("Provisioning")',
                    'button:text-is("Provisioning")',
                    '[role="tab"]:has-text("Provisioning")',
                    'a:has-text("Provisioning")',
                    'span:text-is("Provisioning")',
                ]:
                    try:
                        tab = await page.wait_for_selector(tab_sel, state="visible", timeout=3000)
                        if tab:
                            await tab.click()
                            await wait_for_stable(page)
                            break
                    except Exception:
                        continue
                await page.wait_for_timeout(2000)
                await dismiss_overlays(page)

                # Click Enable — scoped to the provisioning section ("Automatic provisioning"
                # in the older console, "Provisioning" in the current one). The Settings page
                # has other Enable buttons (Identity-enhanced sessions comes first in the
                # DOM), so a bare 'button:has-text("Enable")' clicks the wrong one (#967).
                await screenshot(page, "/tmp/step9_before_enable.png", debug)
                enable_btn = page.locator(enable_button_xpath()).first
                try:
                    await enable_btn.wait_for(state="visible", timeout=10000)
                    enable_visible = True
                except Exception:
                    enable_visible = False
                action, reason = decide_provisioning_action(
                    await page.evaluate("() => document.body.innerText"), enable_visible
                )
                print(f"Provisioning state: {reason}", file=sys.stderr)
                if action == ENABLE:
                    # Enable opens the SCIM token dialog: from the click on, the page may
                    # show the bearer token, even if the click itself then raises, so no
                    # always-on error screenshot from here (idc.evidence).
                    token_exposed = True
                    await enable_btn.click()
                elif action == REGENERATE:
                    # Already enabled (a genuine re-run, proven by the page): the one-time
                    # token shown at enablement is gone, so generate a new one via
                    # Actions → Manage provisioning.
                    print(
                        "Automatic provisioning already enabled — generating a new SCIM token.",
                        file=sys.stderr,
                    )
                    await click_first_visible(
                        page,
                        [
                            '[data-testid="identity-source-actions"]',
                            'button:has-text("Actions")',
                        ],
                        description="Actions button",
                    )
                    await page.wait_for_timeout(1000)
                    await click_first_visible(
                        page,
                        [
                            '[role="menuitem"]:has-text("Manage provisioning")',
                            'li:has-text("Manage provisioning")',
                            'a:has-text("Manage provisioning")',
                        ],
                        description="Manage provisioning menu item",
                    )
                    await wait_for_stable(page)
                    await page.wait_for_timeout(2000)
                    # Same as Enable: set before the click (idc.evidence).
                    token_exposed = True
                    await click_first_visible(
                        page,
                        ['button:has-text("Generate token")'],
                        timeout=15000,
                        description="Generate token button (IDC allows at most 2 SCIM tokens)",
                    )
                else:
                    raise RuntimeError(f"Cannot enable automatic provisioning: {reason}")
            await wait_for_stable(page)
            await page.wait_for_timeout(2000)
            await screenshot(page, "/tmp/step9.png", debug)

            # --- Step 10: Extract SCIM endpoint and token from the token dialog ---
            print("Extracting SCIM token...", file=sys.stderr)
            dialog = page.locator('[role="dialog"]:visible').last
            try:
                await dialog.wait_for(state="visible", timeout=15000)
            except Exception as e:
                raise RuntimeError(f"SCIM token dialog did not open; {UNREAD_TOKEN_HINT}") from e
            # The provider page's "Generate new access token" dialog opens first with its
            # title and Close only, and fills the token in a few seconds later: wait for a
            # token-like value (or a Show token control) before reading it.
            for _ in range(30):
                pending = await dialog.evaluate(
                    """d => {
                        const out = [];
                        const w = document.createTreeWalker(d, NodeFilter.SHOW_TEXT);
                        while (w.nextNode()) out.push(w.currentNode.data);
                        d.querySelectorAll("input, textarea").forEach(e => out.push(e.value));
                        return out;
                    }"""
                )
                if token_dialog_ready(pending):
                    break
                await page.wait_for_timeout(1000)
            # Click "Show token" inside the dialog (if the token is masked)
            for sel in [
                'button:has-text("Show token")',
                'button:has-text("Show access token")',
                'a:has-text("Show token")',
            ]:
                show_btn = dialog.locator(sel)
                if await show_btn.count() > 0:
                    await show_btn.first.click()
                    await page.wait_for_timeout(2000)
                    break
            await screenshot(page, "/tmp/step10.png", debug)

            # Read only the dialog: the rest of the console page holds other long
            # strings (e.g. the assumed-role session name) that look like tokens. Take
            # its text nodes and field values one by one, so adjacent labels/buttons
            # never get glued onto the token.
            dialog_strings = [
                t.strip()
                for t in await dialog.evaluate(
                    """d => {
                        const out = [];
                        const w = document.createTreeWalker(d, NodeFilter.SHOW_TEXT);
                        while (w.nextNode()) out.push(w.currentNode.data);
                        d.querySelectorAll("input, textarea").forEach(e => out.push(e.value));
                        return out;
                    }"""
                )
                if t.strip()
            ]
            dialog_text = "\n".join(dialog_strings)

            # Find SCIM endpoint — match any scim URL pattern. The Enable dialog shows
            # it; after "Generate token" it is on the Manage provisioning page instead.
            page_text = await page.evaluate("() => document.body.innerText")
            scim_endpoint = None
            for text in (dialog_text, page_text):
                for pattern in [
                    r"(https://scim[^\s]+/scim/v2[^\s]*)",
                    r"(https://[^\s]*scim[^\s]*/v2[^\s]*)",
                ]:
                    m = re.search(pattern, text)
                    if m:
                        scim_endpoint = m.group(1).strip().rstrip(".")
                        break
                if scim_endpoint:
                    break

            # Find SCIM token — data-testid first, then a token-like string in the dialog.
            # Tokens are long base64-ish strings (usually UUID-prefixed, with colons).
            token_re = r"[A-Za-z0-9+/=:_\-]{60,}"
            scim_token = None
            token_el = dialog.locator('[data-testid="scim-token"]')
            if await token_el.count() > 0:
                text = (await token_el.first.text_content() or "").strip()
                if re.fullmatch(token_re, text):
                    scim_token = text

            if not scim_token:
                candidates = {
                    t
                    for t in dialog_strings
                    if re.fullmatch(token_re, t) and not t.startswith(("arn:", "http"))
                }
                if len(candidates) == 1:
                    scim_token = candidates.pop()
                elif candidates:
                    raise RuntimeError(
                        f"Found {len(candidates)} token-like strings in the SCIM token "
                        f"dialog; refusing to guess; {UNREAD_TOKEN_HINT}"
                    )

            if not scim_token:
                raise RuntimeError(
                    f"Failed to extract SCIM access token from the token dialog; {UNREAD_TOKEN_HINT}"
                )
            if not scim_endpoint:
                raise RuntimeError(f"Failed to extract SCIM endpoint from page; {UNREAD_TOKEN_HINT}")

            scim_data = {"endpoint": scim_endpoint, "token": scim_token}
            json.dump(scim_data, open(SCIM_DATA_FILE, "w"))
            print(f"SCIM endpoint: {scim_endpoint}", file=sys.stderr)
            print(f"SCIM data saved to {SCIM_DATA_FILE}", file=sys.stderr)

            # --- Step 11: Create Keycloak SAML client ---
            print("Creating Keycloak SAML client...", file=sys.stderr)
            create_keycloak_saml_client(
                keycloak_dns, keycloak_admin_password, open(AWS_METADATA_FILE).read()
            )

            # --- Step 12: Export users and groups via SCIM ---
            print("Exporting users and groups to AWS IAM Identity Center...", file=sys.stderr)
            export_to_aws_scim(keycloak_dns, keycloak_admin_password, scim_endpoint, scim_token)

            # --- Step 13: Verify federation is actually active (defence in depth) ---
            # The steps above can each "succeed" in the browser while IDC silently
            # ends up unfederated (identity source reverted, SCIM not provisioning).
            # Assert against AWS state so a broken SSO never ships as success.
            verify_federation_active(region, expected_username=verify_username)

            return scim_data

        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            # Keep evidence of a failure even without --debug (the page state is lost
            # when the browser closes), but never a capture that may show the SCIM token.
            if should_take_error_screenshot(debug, token_exposed):
                if await screenshot(page, ERROR_SCREENSHOT, True):
                    print(f"Error screenshot saved to {ERROR_SCREENSHOT}", file=sys.stderr)
            else:
                print(
                    "Error screenshot skipped: the SCIM token dialog was open "
                    "(re-run with --debug to capture it).",
                    file=sys.stderr,
                )
            raise
        finally:
            await browser.close()
