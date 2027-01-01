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
    PlaywrightTimeoutError,
    async_playwright,
    click_first_visible,
    dismiss_overlays,
    download_metadata,
    ensure_playwright_browsers,
    find_first_visible,
    goto_with_retry,
    is_saml_metadata,
    save_failure_evidence,
    screenshot,
    visible_texts,
    wait_for_stable,
)
from .evidence import write_private
from .constants import (
    AWS_METADATA_FILE,
    KEYCLOAK_SAML_FILE,
    SCIM_DATA_FILE,
    STORAGE_STATE_FILE,
)
from .credentials import get_console_signin_url
from .errors import ConsoleChangedError, as_console_change
from .keycloak import create_keycloak_saml_client
from .provisioning import (
    DIRECTORY,
    ENABLE,
    EXTERNAL,
    MAX_SCIM_TOKENS,
    GENERATE_TOKEN_SELECTORS,
    IDC_RETRY_HINT,
    PROVIDER_NAME,
    PROVIDER_NAME_INPUT_SELECTORS,
    REGENERATE,
    TOKEN_SLOT_HINT,
    UNREAD_TOKEN_HINT,
    VISIBLE_BUTTON_TEXTS_JS,
    decide_provider_scim_action,
    decide_provisioning_action,
    enable_button_xpath,
    identity_source_state,
    is_identity_providers_layout,
    page_excerpt,
    provider_link_selectors,
    provider_scim_failure,
    token_dialog_ready,
    undecided_source_exception,
    wizard_confirm_error,
    wizard_did_not_advance,
)
from .resilience import poll_until
from .scim import (
    bare_instance_id,
    export_to_aws_scim,
    find_instance,
    verify_federation_active,
    verify_scim_token,
    verify_users_provisioned,
)
from .selectors import OVERLAY_REMOVE_JS, selectors_for

# How long one page action may take. The "Actions" clicks and the first click after a page
# change pass it explicitly: click_first_visible has its own 10 s default, which overrides
# the page default.
PAGE_TIMEOUT_MS = 60000


async def read_identity_source(page, attempts=10, keep_polling=()):
    """Poll the open Identity source tab; return (source, tab_text).

    ``source`` is EXTERNAL, DIRECTORY or None (undecided at the end of the polling), as
    ``identity_source_state`` decides it. The providers table may render after the tab.
    A state in ``keep_polling`` does not end the polling early: the last read is returned
    when the budget runs out.
    """
    source, tab_text = None, ""
    for _ in range(attempts):
        tab_text = await page.evaluate("() => document.body.innerText")
        provider_listed = is_identity_providers_layout(tab_text) and (
            await find_first_visible(page, provider_link_selectors(PROVIDER_NAME), timeout=2000)
            is not None
        )
        source = identity_source_state(tab_text, provider_listed)
        if source is not None and source not in keep_polling:
            break
        await page.wait_for_timeout(1000)
    return source, tab_text


async def open_identity_source(page, settings_url, keep_polling=()):
    """Open Settings > Identity source and read it; return (source, tab_text)."""
    await goto_with_retry(page, settings_url, wait_until="domcontentloaded")
    await wait_for_stable(page)
    await dismiss_overlays(page)
    await click_first_visible(
        page,
        selectors_for("identity_source_tab"),
        timeout=PAGE_TIMEOUT_MS,
        description="Identity source tab",
    )
    await wait_for_stable(page)
    return await read_identity_source(page, keep_polling=keep_polling)


async def wizard_confirm_failure(page):
    """The Change identity source wizard's own error after Confirm, or None."""
    return wizard_confirm_error(
        await page.evaluate("() => document.body.innerText"),
        await visible_texts(page, selectors_for("error_alert")),
        await page.evaluate(VISIBLE_BUTTON_TEXTS_JS),
    )


async def confirm_identity_source_switched(page, settings_url):
    """Fail unless the identity source change took effect; return the confirmation text.

    The wizard's error flash is read first: its failure page ("3 of 3 failed to
    complete") still contains "External identity provider", so no phrase on the page
    proves success. Success is the Identity source tab, reloaded, showing the external
    provider (the same decision as step 2b). No AWS API reads the identity source type.
    """
    error = await wizard_confirm_failure(page)
    if error:
        raise RuntimeError(f"Change identity source wizard failed: {error}")
    # Right after Confirm the tab may still show the directory for a moment: keep polling
    # while it reads DIRECTORY, until the poll budget runs out.
    source, tab_text = await open_identity_source(page, settings_url, keep_polling=(DIRECTORY,))
    if source != EXTERNAL:
        shown = {None: "neither the provider nor a known source"}.get(source, source)
        raise RuntimeError(
            "Change identity source not confirmed: after Confirm, the Identity source tab "
            f"shows {shown}, not the external identity provider '{PROVIDER_NAME}'. "
            f"Page: {page_excerpt(tab_text)!r}"
        )
    return f"the Identity source tab shows the external identity provider '{PROVIDER_NAME}'"


async def download_retry_metadata(page, path, timeout=10000, download_timeout=10000):
    """Download the AWS SAML metadata when a retry skipped the wizard; return its source.

    The old console offers the download on the Identity source tab. The multi-IdP console
    (2026-12) offers it only on the identity provider's own page, so when no control on
    the tab downloads it (none shown, or one that starts no download), open the provider
    (its link in the Identity providers table) and take it there. Raise when neither page
    gives it. Runs before any SCIM token exists: no screenshot policy is involved.
    """
    source = "Identity source tab"
    # Only this lookup leaves out the providers table: on the tab, a provider's name link
    # ("Partner-Downloads") can match a metadata selector. The provider page has no such
    # table, so its lookup below takes every match, as the wizard's does.
    if not await download_metadata(page, path, timeout, download_timeout, skip_in_table=True):
        provider_link = await find_first_visible(
            page, provider_link_selectors(PROVIDER_NAME), timeout=timeout
        )
        if not provider_link:
            raise ConsoleChangedError(
                "retry metadata download",
                f"identity source already switched, but no usable {path} from an earlier "
                "run for this instance (see above), the Identity source tab shows no "
                f"metadata download link that downloads and lists no '{PROVIDER_NAME}' identity provider to download it from",
            )
        print(
            f"No metadata download on the Identity source tab: opening the "
            f"'{PROVIDER_NAME}' provider page...",
            file=sys.stderr,
        )
        await provider_link.click()
        await wait_for_stable(page)
        await dismiss_overlays(page)
        # A new page: it may render late, unlike the tab above, which is already open.
        if not await download_metadata(page, path, PAGE_TIMEOUT_MS, download_timeout):
            raise ConsoleChangedError(
                "retry metadata download",
                f"identity source already switched, but no usable {path} from an earlier "
                "run for this instance (see above) and neither the Identity source tab nor the "
                f"'{PROVIDER_NAME}' provider page shows a metadata download link that downloads",
            )
        source = f"'{PROVIDER_NAME}' provider page"
    print(f"Saved AWS metadata to {path} (from the {source})", file=sys.stderr)
    return source


def cache_binding(region, instance_id):
    """What the saved metadata and SCIM token belong to: the region, instance and provider.

    The files sit at fixed /tmp paths, so a reused runner (a CodeBuild host, an IDE that
    configured an earlier IdC instance) can still hold another installation's files. A
    resume takes a file only when its binding equals this one.
    """
    return {
        "region": region,
        "instance_id": bare_instance_id(instance_id),
        "provider": PROVIDER_NAME,
    }


def metadata_binding_path(path):
    """The side file that records which instance and provider the metadata at ``path`` is for."""
    return f"{path}.binding.json"


def read_metadata_binding(path):
    """The binding saved next to the metadata at ``path``; None when there is none.

    An unreadable side file gives a value that equals no binding, so it counts as a
    mismatch, never as a match.
    """
    try:
        with open(metadata_binding_path(path)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unreadable": True}


def unbind_metadata(path):
    """Remove the binding before a new download, so a failed one never keeps an old binding."""
    try:
        os.remove(metadata_binding_path(path))
    except FileNotFoundError:
        pass


def bind_metadata(path, binding):
    write_private(metadata_binding_path(path), json.dumps(binding))


def cached_metadata_problem(path, binding):
    """Why the metadata at ``path`` cannot be reused for ``binding``; None when it can."""
    if not is_saml_metadata(path):
        return "missing or not SAML metadata"
    saved = read_metadata_binding(path)
    if saved is None:
        return "saved without an instance binding (earlier version)"
    if saved != binding:
        return "saved for another IdC instance or provider"
    return None


def check_manual_binding(saved, binding, what, missing=False):
    """The manual flags (--scim-only, --keycloak-client-only) take only this run's file.

    These flags fetch nothing: they use the file a failed run left at a fixed /tmp path.
    On a reused runner that file can belong to another installation, so it is taken only
    when its binding (see ``cache_binding``) equals this run's. A file with no binding
    (written by main or before round 10) cannot be told apart from another
    installation's, so it is refused too, and the run must fetch the file again.

    The refusal names the command that does that. A full refresh is a run without either
    flag, and the workshop task is no such run once the git user is in the identity
    store (its status: gate skips it), so the hint is the guarded --force
    retry (``IDC_RETRY_HINT``), plus the token-slot advice, since that run generates a token.
    ``missing`` says the file itself is absent, which gets the same advice under its own name.
    """
    if missing:
        raise RuntimeError(
            f"{what} is missing: no earlier run of this flow saved it on this runner. "
            f"Fetch it for {binding['instance_id']} in {binding['region']} with a full "
            f"refresh, without --scim-only or --keycloak-client-only: {IDC_RETRY_HINT}. "
            f"{TOKEN_SLOT_HINT[0].upper()}{TOKEN_SLOT_HINT[1:]}"
        )
    if saved is None:
        raise RuntimeError(
            f"{what} has no instance binding (saved by an earlier version), so it may "
            f"belong to another IAM Identity Center instance. Fetch it again for "
            f"{binding['instance_id']} in {binding['region']} with a full refresh, without "
            f"--scim-only or --keycloak-client-only: {IDC_RETRY_HINT}. "
            f"{TOKEN_SLOT_HINT[0].upper()}{TOKEN_SLOT_HINT[1:]}"
        )
    if saved != binding:
        raise RuntimeError(
            f"{what} was saved for another IAM Identity Center instance or provider "
            f"({saved!r}, this run: {binding!r}). Fetch it again with a full refresh, "
            f"without --scim-only or --keycloak-client-only: {IDC_RETRY_HINT}. "
            f"{TOKEN_SLOT_HINT[0].upper()}{TOKEN_SLOT_HINT[1:]}"
        )


def persist_scim_data(endpoint, token, path=None, verify=verify_scim_token, binding=None):
    """Save the endpoint and token owner-only, check them by API, then mark them verified.

    The token is written (0600, ``"verified": false``) before the check: IDC allows only
    2 SCIM tokens, so a failed check must not throw away one that was generated. On
    success the file is rewritten with ``"verified": true``. ``binding`` (see
    ``cache_binding``) is saved with them, so a resume can tell whose token it is.
    """
    path = path or SCIM_DATA_FILE
    data = {"endpoint": endpoint, "token": token}
    saved = {**data, **({"binding": binding} if binding is not None else {})}
    write_private(path, json.dumps({**saved, "verified": False}))
    try:
        verify(endpoint, token)
    except (RuntimeError, requests.RequestException) as e:
        raise RuntimeError(f"{e}; {saved_token_hint(path)}") from e
    write_private(path, json.dumps({**saved, "verified": True}))
    return data


def saved_token_hint(path):
    return (
        f"the endpoint and token read from the console are kept, unverified, in {path} "
        "(owner-only). Once the endpoint answers, finish with that token: re-run, from the "
        "repository root, python3 scripts/configure_identity_center.py with the arguments task idc:configure gives it "
        "(--region, --workshop-region, --instance-id, --keycloak-dns, --verify-username), "
        "KC_ADMIN_PASSWORD and "
        "RESOURCE_PREFIX (the resourcePrefix of the workshop config, which idc:configure passes) "
        "set, plus --scim-only (never for a stack run with IDC_CONFIGURE_SKIP=true). If the "
        "value is not the token, delete that token on the identity provider page (Access "
        "tokens) once you have confirmed it is the newest one, created by this run, or the "
        f"next run stops at the {MAX_SCIM_TOKENS}-token maximum; then, {IDC_RETRY_HINT}"
    )


def load_scim_data(path=None, verify=verify_scim_token, binding=None):
    """Read the saved endpoint and token; check by API one saved unverified, then mark it.

    With ``binding``, a file saved for another instance or provider is refused before any
    request (``check_manual_binding``).
    """
    path = path or SCIM_DATA_FILE
    what = f"The SCIM token in {path}"
    try:
        with open(path) as f:
            saved = json.load(f)
    except FileNotFoundError:
        if binding is None:
            raise
        check_manual_binding(None, binding, what, missing=True)
    if binding is not None:
        # an unbound or another installation's token: refused before any request
        check_manual_binding(saved.get("binding"), binding, what)
    data = {"endpoint": saved["endpoint"], "token": saved["token"]}
    if saved.get("verified") is False:
        try:
            verify(data["endpoint"], data["token"])
        except (RuntimeError, requests.RequestException) as e:
            raise RuntimeError(f"{e}; {saved_token_hint(path)}") from e
        kept = {k: saved[k] for k in ("binding",) if k in saved}
        write_private(path, json.dumps({**data, **kept, "verified": True}))
    return data


def export_and_verify(region, instance_id, keycloak_dns, keycloak_password, data, verify_username):
    """SCIM export, then the API checks on the selected instance's identity store."""
    usernames = export_to_aws_scim(keycloak_dns, keycloak_password, data["endpoint"], data["token"])
    verify_users_provisioned(region, instance_id, usernames or [])
    verify_federation_active(region, instance_id, expected_username=verify_username)


def finish_federation(region, instance_id, keycloak_dns, keycloak_password, data, verify_username):
    """Steps 11-13: the Keycloak SAML client, then the SCIM export and the API checks."""
    create_keycloak_saml_client(keycloak_dns, keycloak_password, open(AWS_METADATA_FILE).read())
    export_and_verify(region, instance_id, keycloak_dns, keycloak_password, data, verify_username)


def resume_scim_data(binding, path=None, verify=None):
    """The endpoint and token an earlier run checked and saved for ``binding``, or None.

    A run that failed after its token was checked (Keycloak client, SCIM export, users or
    federation check) saved it with ``"verified": true``. A full re-run would generate
    another token, and IDC allows only MAX_SCIM_TOKENS: finish with the saved one instead.
    Only a file marked verified and saved for this region, instance and provider
    (``cache_binding``) is taken: a token of an earlier installation still answers its
    own SCIM endpoint, so the API check alone cannot tell it apart. A file with no
    binding (written before round 10) is not taken, without any request. Its token is
    then checked again by API, since it may have been deleted on the provider page. Any
    doubt gives None, and the run generates a token as before. A file saved unverified
    is left to --scim-only (see saved_token_hint).
    """
    path = path or SCIM_DATA_FILE
    try:
        with open(path) as f:
            saved = json.load(f)
        if saved.get("verified") is not True:
            return None
        if saved.get("binding") != binding:
            print(
                f"The SCIM token saved in {path} is not bound to this IdC instance and "
                f"provider ({binding['instance_id']}, '{binding['provider']}'): "
                "generating a new one.",
                file=sys.stderr,
            )
            return None
        data = {"endpoint": saved["endpoint"], "token": saved["token"]}
        if not all(isinstance(v, str) and v for v in data.values()):
            return None  # verify_scim_token would raise AttributeError on a non-string
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    try:
        (verify or verify_scim_token)(data["endpoint"], data["token"])
    except (RuntimeError, requests.RequestException) as e:
        print(f"The SCIM token saved in {path} no longer works ({e}): generating a new one.",
              file=sys.stderr)
        return None
    return data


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
    workshop_region: str = "",
) -> dict:
    # One form from here on: the bare id, whether the caller gave it, the ssoins- id or
    # the instance ARN (the console URL and find_instance both take the bare id).
    instance_id = bare_instance_id(instance_id)
    # Two regions: ``region`` is IAM Identity Center's (sso-admin, identitystore, the console
    # URL, the saved-file binding); ``workshop_region`` is the workshop stack's, where the
    # credentials Lambda, its stack and its SSM parameter live. Unset, it is ``region`` (one
    # region for both, as before --workshop-region existed).
    workshop_region = workshop_region or region
    # The saved metadata and SCIM token are reused only for this region, instance and
    # provider (a reused runner can hold another installation's files).
    binding = cache_binding(region, instance_id)

    if scim_only:
        data = load_scim_data(binding=binding)
        export_and_verify(
            region, instance_id, keycloak_dns, keycloak_admin_password, data, verify_username
        )
        return data

    if keycloak_client_only:
        check_manual_binding(
            read_metadata_binding(AWS_METADATA_FILE), binding,
            f"The AWS SAML metadata in {AWS_METADATA_FILE}",
            missing=not os.path.exists(AWS_METADATA_FILE),
        )
        create_keycloak_saml_client(
            keycloak_dns, keycloak_admin_password, open(AWS_METADATA_FILE).read()
        )
        # Truthy, so main() exits 0: an empty dict made a successful run exit 1. The client
        # was created or already existed (409); any other Keycloak error has raised.
        return {"keycloak_client": "ok"}

    sso_url = f"https://{region}.console.aws.amazon.com/singlesignon/home?region={region}"
    settings_url = f"{sso_url}#/instances/{instance_id}/settings"

    # API check before any page: a wrong instance id stops here, not in the console.
    find_instance(region, instance_id)

    ensure_playwright_browsers()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        storage_state = (
            STORAGE_STATE_FILE if reuse_session and os.path.exists(STORAGE_STATE_FILE) else None
        )
        context = await browser.new_context(ignore_https_errors=True, storage_state=storage_state)
        page = await context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)
        token_exposed = False
        step = "sign-in"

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
                    and await find_first_visible(page, selectors_for("signed_in"), timeout=2000)
                    is not None
                )
            if not logged_in:
                print("Signing into AWS Console...", file=sys.stderr)
                await goto_with_retry(
                    page, get_console_signin_url(sso_url, workshop_region), wait_until="domcontentloaded"
                )
                await wait_for_stable(page)
                await context.storage_state(path=STORAGE_STATE_FILE)
                print(f"Session saved to {STORAGE_STATE_FILE}", file=sys.stderr)
            await dismiss_overlays(page)
            await screenshot(page, "/tmp/step1.png", debug)

            # --- Step 2: Navigate to Settings → Identity source tab ---
            step = "identity source tab"
            print("Navigating to Identity source settings...", file=sys.stderr)
            # --- Step 2b: identity source already switched by an earlier run? ---
            # A retry of task install (or of idc:configure) must not reopen the Change
            # identity source wizard once a first pass has switched to Keycloak: resume at
            # SCIM instead. The providers table may render after the tab, so poll.
            source, tab_text = await open_identity_source(page, settings_url)
            await screenshot(page, "/tmp/step2.png", debug)
            if source is None:
                # Fail closed: an undecided tab (a providers table whose rows never showed
                # our provider, or no known signal) must not reopen the wizard. Neither
                # signal at all is a console change; a table without our provider is not.
                raise undecided_source_exception(tab_text, PROVIDER_NAME)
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
                # A file that is not SAML metadata, or that is not bound to this
                # instance and provider (another installation on a reused runner, or an
                # earlier version that saved no binding), is downloaded again: a
                # download costs no SCIM token.
                problem = cached_metadata_problem(AWS_METADATA_FILE, binding)
                if problem:
                    print(f"{AWS_METADATA_FILE}: {problem}: downloading it again.",
                          file=sys.stderr)
                    unbind_metadata(AWS_METADATA_FILE)
                    await download_retry_metadata(page, AWS_METADATA_FILE)
                    bind_metadata(AWS_METADATA_FILE, binding)
                # A run that failed after its token was checked: finish with that token
                # (steps 11-13), do not generate another one.
                resumed = resume_scim_data(binding)
                if resumed:
                    print(
                        f"Using the SCIM token checked by an earlier run ({SCIM_DATA_FILE}): "
                        "skipping automatic provisioning, resuming at the Keycloak SAML client.",
                        file=sys.stderr,
                    )
                    step = "keycloak saml client"
                    finish_federation(
                        region, instance_id, keycloak_dns, keycloak_admin_password, resumed,
                        verify_username,
                    )
                    return resumed

            if not already_external:
                # --- Step 3: Actions → Change identity source ---
                step = "change identity source"
                print("Opening 'Change identity source'...", file=sys.stderr)
                await click_first_visible(
                    page,
                    selectors_for("actions_button"),
                    timeout=PAGE_TIMEOUT_MS,
                    description="Actions button",
                )
                await page.wait_for_timeout(1000)
                await click_first_visible(
                    page,
                    selectors_for("change_identity_source_item"),
                    description="Change identity source menu item",
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step3.png", debug)

                # --- Step 4: Select "External identity provider" → Next ---
                print("Selecting 'External identity provider'...", file=sys.stderr)
                # Click the radio/card for external IdP — try multiple patterns
                await click_first_visible(
                    page,
                    selectors_for("external_idp_option"),
                    timeout=PAGE_TIMEOUT_MS,
                    description="External identity provider option",
                )
                await page.wait_for_timeout(500)
                # Click Next — avoid tutorial overlay "Next" by targeting the wizard/form area
                await click_first_visible(
                    page, selectors_for("wizard_next"), description="Next button"
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step4.png", debug)

                # --- Step 5: Download AWS SAML metadata ---
                step = "wizard metadata download"
                print("Downloading AWS SAML metadata...", file=sys.stderr)
                unbind_metadata(AWS_METADATA_FILE)
                if not await download_metadata(page, AWS_METADATA_FILE, timeout=PAGE_TIMEOUT_MS):
                    raise ConsoleChangedError(
                        step, "no metadata download control on the wizard page downloaded the SAML metadata"
                    )
                bind_metadata(AWS_METADATA_FILE, binding)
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
                step = "wizard idp metadata upload"
                print("Uploading Keycloak SAML metadata...", file=sys.stderr)
                file_selectors = selectors_for("idp_metadata_file_input")
                file_input = await find_first_visible(page, file_selectors, timeout=10000)
                if not file_input:
                    # Sometimes the file input is hidden; find it without visibility check
                    for sel in file_selectors:
                        file_input = await page.query_selector(sel)
                        if file_input:
                            break
                if file_input:
                    await file_input.set_input_files(KEYCLOAK_SAML_FILE)
                else:
                    raise ConsoleChangedError(step, f"no file upload input: {file_selectors}")
                await page.wait_for_timeout(2000)
                # The multi-IdP wizard requires a "Provider name" before Next; the old wizard
                # has no such field, so skip it there.
                provider_name_input = await find_first_visible(
                    page, PROVIDER_NAME_INPUT_SELECTORS, timeout=5000
                )
                if provider_name_input:
                    await provider_name_input.fill(PROVIDER_NAME)
                await click_first_visible(
                    page, selectors_for("wizard_next"), description="Next button after upload"
                )
                await wait_for_stable(page)
                await screenshot(page, "/tmp/step7.png", debug)

                # --- Step 8: Confirm — type ACCEPT and click confirm button ---
                step = "wizard confirm"
                print("Confirming identity source change...", file=sys.stderr)
                # Find the ACCEPT text input — try multiple selectors
                accept_input = await find_first_visible(
                    page,
                    selectors_for("accept_input"),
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
                    raise ConsoleChangedError(step, "Could not find the ACCEPT confirmation input")
                await accept_input.fill("ACCEPT")

                await page.wait_for_timeout(500)
                # Click the confirm button — try many variations
                await click_first_visible(
                    page,
                    selectors_for("confirm_change"),
                    timeout=15000,
                    description="Change identity source confirm button",
                )
                await wait_for_stable(page)
                await page.wait_for_timeout(3000)
                await screenshot(page, "/tmp/step8.png", debug)

                # Verify success: the wizard's error flash first, then the Identity source
                # tab, reloaded, must show the provider. Its failure page also says
                # "External identity provider", so no phrase is proof (canary 2026-12-24).
                step = "identity source confirmation"
                confirmed = await confirm_identity_source_switched(page, settings_url)
                print(f"Identity source change confirmed: {confirmed}.", file=sys.stderr)

            # --- Step 9: Enable automatic provisioning ---
            step = "automatic provisioning"
            print("Enabling automatic provisioning...", file=sys.stderr)
            # Dismiss any overlays/tooltips aggressively
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)
            await page.evaluate(
                OVERLAY_REMOVE_JS
            )
            await dismiss_overlays(page)
            # Click Settings in left nav (use CSS selector for the nav link)
            settings_clicked = False
            for sel in selectors_for("settings_nav"):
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
            for tab_sel in selectors_for("identity_source_tab"):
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
                    timeout=PAGE_TIMEOUT_MS,
                    description=f"identity provider '{PROVIDER_NAME}' link",
                )
                await wait_for_stable(page)
                await dismiss_overlays(page)
                await screenshot(page, "/tmp/step9_before_enable.png", debug)
                provider_text = await page.evaluate("() => document.body.innerText")
                action, reason = decide_provider_scim_action(provider_text)
                print(f"Provisioning state: {reason}", file=sys.stderr)
                if action not in (ENABLE, REGENERATE):
                    raise provider_scim_failure(provider_text)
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
                for tab_sel in selectors_for("provisioning_tab"):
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
                        selectors_for("actions_button"),
                        timeout=PAGE_TIMEOUT_MS,
                        description="Actions button",
                    )
                    await page.wait_for_timeout(1000)
                    await click_first_visible(
                        page,
                        selectors_for("manage_provisioning_item"),
                        description="Manage provisioning menu item",
                    )
                    await wait_for_stable(page)
                    await page.wait_for_timeout(2000)
                    # Same as Enable: set before the click (idc.evidence).
                    token_exposed = True
                    await click_first_visible(
                        page,
                        GENERATE_TOKEN_SELECTORS,
                        timeout=PAGE_TIMEOUT_MS,
                        description="Generate token button (IDC allows at most 2 SCIM tokens)",
                    )
                else:
                    raise RuntimeError(f"Cannot enable automatic provisioning: {reason}")
            await wait_for_stable(page)
            await page.wait_for_timeout(2000)
            await screenshot(page, "/tmp/step9.png", debug)

            # --- Step 10: Extract SCIM endpoint and token from the token dialog ---
            step = "scim token dialog"
            print("Extracting SCIM token...", file=sys.stderr)
            dialog = page.locator(selectors_for("token_dialog")[0]).last
            try:
                await dialog.wait_for(state="visible", timeout=15000)
            except Exception as e:
                raise ConsoleChangedError(
                    step, f"the SCIM token dialog did not open; {UNREAD_TOKEN_HINT}"
                ) from e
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
            for sel in selectors_for("show_token"):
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
            token_el = dialog.locator(selectors_for("scim_token_value")[0])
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

            # API check of what the page gave: the token must open the SCIM endpoint.
            scim_data = persist_scim_data(scim_endpoint, scim_token, binding=binding)
            print(f"SCIM endpoint: {scim_endpoint}", file=sys.stderr)
            print(f"SCIM data saved to {SCIM_DATA_FILE}", file=sys.stderr)

            # --- Step 11: Create Keycloak SAML client ---
            # --- Step 12: Export users and groups via SCIM ---
            # --- Step 13: Verify by API: every user present, federation active ---
            # The steps above can each "succeed" in the browser while IDC silently
            # ends up unfederated (identity source reverted, SCIM not provisioning).
            # Assert against AWS state so a broken SSO never ships as success.
            step = "keycloak saml client"
            print("Creating the Keycloak SAML client, then exporting users and groups to "
                  "AWS IAM Identity Center...", file=sys.stderr)
            finish_federation(
                region, instance_id, keycloak_dns, keycloak_admin_password, scim_data,
                verify_username,
            )

            return scim_data

        except Exception as e:
            # A bare Playwright timeout becomes a console change naming the step.
            changed = as_console_change(e, step, (PlaywrightTimeoutError,))
            print(f"Error: {changed or e}", file=sys.stderr)
            # Keep evidence of a failure even without --debug (the page state is lost
            # when the browser closes), but never a capture that may show the SCIM token.
            saved = await save_failure_evidence(page, debug, token_exposed)
            if saved:
                print(f"Failure evidence saved: {', '.join(saved)}", file=sys.stderr)
            elif token_exposed and not debug:
                print(
                    "Error screenshot and page HTML skipped: the SCIM token dialog was open "
                    "(re-run with --debug to capture it).",
                    file=sys.stderr,
                )
            if changed:
                raise changed from e
            raise
        finally:
            await browser.close()
