"""Decide how to (re)enable SCIM automatic provisioning from what the console shows.

Import-light (stdlib only) so the decision is unit-testable without Playwright.

The IAM Identity Center Settings page has changed layout over time:

* older: an "Automatic provisioning" section with an Enable button;
* current (2026-11): a "Provisioning" section with an Enable button and a
  "Provisioning method" field that reads "Manual" until SCIM is enabled, then "SCIM".

The previous code treated "no Enable button found" as "already enabled" and went to
Actions → Manage provisioning, which does not exist on a never-provisioned instance.
The "already enabled" path now needs positive proof on the page (method = SCIM).
"""

from __future__ import annotations

import re

from .errors import ConsoleChangedError
from .selectors import (  # noqa: F401  (re-exported for the callers and tests)
    PROVIDER_NAME,
    PROVISIONING_HEADINGS,
    enable_button_xpath,
    provider_link_selectors,
    selectors_for,
)

ENABLE = "enable"
REGENERATE = "regenerate"
ERROR = "error"


_METHOD_RE = re.compile(r"Provisioning method\s*\n\s*([^\n]+)", re.IGNORECASE)


def provisioning_method(page_text: str) -> str | None:
    """Return the "Provisioning method" value shown on the page, lower-cased, or None."""
    m = _METHOD_RE.search(page_text or "")
    return m.group(1).strip().lower() if m else None


def decide_provisioning_action(page_text: str, enable_visible: bool) -> tuple[str, str]:
    """Return (action, reason).

    * ENABLE      — a scoped Enable button is visible and the page does not say SCIM.
    * REGENERATE  — no Enable button AND the page positively shows method SCIM
                    (a genuine re-run: generate a new token via Manage provisioning).
    * ERROR       — anything else; never guess "already enabled".
    """
    method = provisioning_method(page_text)
    is_scim = method is not None and "scim" in method
    if enable_visible and not is_scim:
        return ENABLE, f"Enable button visible (provisioning method: {method or 'not shown'})"
    if not enable_visible and is_scim:
        return REGENERATE, "provisioning method is SCIM (already enabled)"
    if enable_visible and is_scim:
        return ERROR, "Enable button visible but provisioning method is SCIM: inconsistent page"
    return ERROR, (
        f"no provisioning Enable button found and provisioning method is "
        f"{method!r}, not SCIM: refusing to assume it is already enabled"
    )


# --- Multi-IdP console (2026-12) ---------------------------------------------------------
# Settings > Identity source now lists an "Identity providers (N)" table. The "Change
# identity source" wizard requires a "Provider name", and automatic provisioning (SCIM)
# moved from a Settings-level Enable button to the identity provider's own page: an
# "Automatic provisioning" section with a Status field, an "Access tokens (N)" table and a
# "Generate token" button. IAM Identity Center allows at most 2 SCIM access tokens.

MAX_SCIM_TOKENS = 2

# How an operator re-runs the whole flow. Plain `task idc:configure` is no retry: its
# status: gate skips the task as soon as the git user is in the identity store, which a
# failed run can leave behind. --force skips that gate, so it is guarded by the skip knob
# exactly as install:remote:idc guards its own retry (workshop/Taskfile.yaml): a stack run
# with IDC_CONFIGURE_SKIP=true must never federate the account's IdC to its Keycloak.
# Run from the workshop directory. The Taskfile messages quote the same command, and
# scripts/tests/test_idc_cited_commands.py checks both against the Taskfile.
GUARDED_IDC_RETRY = '[ "${IDC_CONFIGURE_SKIP:-false}" = "true" ] || task --force idc:configure'
IDC_RETRY_HINT = (
    f"from the workshop directory, with credentials that may invoke the IDC credentials "
    f"Lambda, run: {GUARDED_IDC_RETRY} (plain `task idc:configure` skips once the git user "
    f"is in the identity store; with IDC_CONFIGURE_SKIP=true this stack must not touch the "
    f"IdC and the command does nothing; if the stack was installed with "
    f"IDC_CONFIGURE_SKIP=true, run `export IDC_CONFIGURE_SKIP=true` in the retry shell "
    f"first, since the command reads the variable from that shell)"
)
# A full run generates a new SCIM token, and the provider holds at most MAX_SCIM_TOKENS.
TOKEN_SLOT_HINT = (
    f"it generates a new SCIM access token: if the identity provider already holds "
    f"{MAX_SCIM_TOKENS}, free a slot on its page (Access tokens) by deleting only a token "
    f"you have confirmed unused, never one a running SCIM sync still uses"
)

# The selectors live in idc.selectors; these names stay for the callers and tests.
PROVIDER_NAME_INPUT_SELECTORS = selectors_for("provider_name_input")
GENERATE_TOKEN_SELECTORS = selectors_for("generate_token")


_IDP_TABLE_RE = re.compile(r"Identity providers\s*\((\d+)\)")
_TOKENS_RE = re.compile(r"Access tokens\s*\((\d+)\)")
_REQUIRED_RE = re.compile(r"([A-Z][\w ]{0,60} is required\.)")


def is_identity_providers_layout(page_text: str) -> bool:
    """True on the multi-IdP Settings page (an "Identity providers (N)" table)."""
    return bool(_IDP_TABLE_RE.search(page_text or ""))


def identity_providers_count(page_text: str) -> int | None:
    """N from the multi-IdP "Identity providers (N)" header, None when it is absent."""
    m = _IDP_TABLE_RE.search(page_text or "")
    return int(m.group(1)) if m else None


EXTERNAL = "external"
DIRECTORY = "directory"

_OLD_SOURCE_RE = re.compile(
    r"Identity source\s*\n\s*(External identity provider|Identity Center directory)"
)
_LOADING_RE = re.compile(r"\bLoading\b")


def providers_table_loading(page_text: str) -> bool:
    """True while the multi-IdP providers table still shows its loading row.

    The header and its count can render before the rows, so "(0)" alone is not proof
    of an empty table.
    """
    text = page_text or ""
    if "Loading identity providers" in text:
        return True
    m = _IDP_TABLE_RE.search(text)
    return bool(m and _LOADING_RE.search(text, m.end()))


def identity_source_state(page_text: str, provider_listed: bool) -> str | None:
    """What the Identity source tab shows before the wizard is opened.

    * EXTERNAL  — an earlier run already switched to Keycloak: the multi-IdP table lists
                  the provider (``provider_listed``), or the old layout's "Identity source"
                  field reads "External identity provider". A retry must not reopen the
                  Change identity source wizard: it goes straight to SCIM.
    * DIRECTORY — still the Identity Center directory: an empty providers table that
                  has finished loading ("Identity providers (0)"), or the old layout's field reads "Identity
                  Center directory". Run the wizard.
    * None      — undecided, keep polling: the tab has not rendered either signal yet, or
                  the table counts providers but our provider's link is not there. The
                  header and its count render before the rows, so a table still loading
                  must not be read as the directory (that would reopen the wizard on an
                  instance already switched). The caller stops at timeout.
    """
    text = page_text or ""
    if provider_listed:
        return EXTERNAL
    if providers_table_loading(text):
        return None
    count = identity_providers_count(text)
    if count is not None:
        return DIRECTORY if count == 0 else None
    m = _OLD_SOURCE_RE.search(text)
    if m:
        return EXTERNAL if m.group(1) == "External identity provider" else DIRECTORY
    return None


_MASKS = (
    (re.compile(r"ssoins-[0-9A-Za-z]+"), "ssoins-<id>"),
    (re.compile(r"\bd-[0-9A-Za-z]{10}\b"), "d-<id>"),
    (re.compile(r"\b\d{12}\b"), "<account-id>"),
)


def page_excerpt(page_text: str, limit: int = 200) -> str:
    """Up to ``limit`` characters from "Identity source" on, one line, ids masked."""
    text = page_text or ""
    i = text.find("Identity source")
    text = " ".join(text[i if i >= 0 else 0 :].split())
    for rx, repl in _MASKS:
        text = rx.sub(repl, text)
    return text[:limit]


def undecided_source_error(page_text: str, name: str = PROVIDER_NAME) -> str:
    """Why the Identity source tab stayed undecided, for the error raised at timeout.

    The run stops there instead of opening the Change identity source wizard: on an
    instance an earlier pass already switched, the wizard would add a second provider.
    """
    count = identity_providers_count(page_text)
    if providers_table_loading(page_text):
        cause = (
            "Identity source tab's identity providers table was still loading: "
            "refusing to open the Change identity source wizard"
        )
    elif count:
        cause = (
            f"Identity source tab lists {count} identity provider(s) but no '{name}' "
            "provider link appeared (table still loading, or another provider is "
            "configured): refusing to open the Change identity source wizard"
        )
    else:
        cause = (
            "Identity source tab showed neither an 'Identity providers (N)' table nor "
            "the Identity source field: refusing to open the Change identity source "
            "wizard on an unknown source"
        )
    return f"{cause}. Page: {page_excerpt(page_text)!r}"


def undecided_source_exception(page_text: str, name: str = PROVIDER_NAME) -> RuntimeError:
    """The exception for an undecided Identity source tab at timeout.

    A tab with neither signal (no providers table, no Identity source field) is a console
    change (ConsoleChangedError, exit code 3); a table still loading or without our
    provider is not.
    """
    msg = undecided_source_error(page_text, name)
    if identity_providers_count(page_text) is None and not providers_table_loading(page_text):
        return ConsoleChangedError("identity source state", msg)
    return RuntimeError(msg)


def provider_scim_status(page_text: str) -> str | None:
    """The "Status" under the provider page's "Automatic provisioning" section, lower-cased."""
    text = page_text or ""
    i = text.find("Automatic provisioning")
    if i < 0:
        return None
    m = re.search(r"\nStatus\s*\n\s*([^\n]+)", text[i:])
    return m.group(1).strip().lower() if m else None


def scim_token_count(page_text: str) -> int | None:
    m = _TOKENS_RE.search(page_text or "")
    return int(m.group(1)) if m else None


def decide_provider_scim_action(page_text: str) -> tuple[str, str]:
    """Return (action, reason) on the identity provider's page. Both ENABLE and
    REGENERATE mean "click Generate token"; they only differ in what the page proves.

    * ENABLE     — status Disabled: the first token enables SCIM.
    * REGENERATE — status Enabled (a re-run): a new token, the old one cannot be read again.
    * ERROR      — status or token count not on the page, an unknown status, or the
                   provider already holds the maximum number of tokens (never delete one).
    """
    status = provider_scim_status(page_text)
    count = scim_token_count(page_text)
    if status is None or count is None:
        return ERROR, (
            f"automatic provisioning status ({status!r}) or access token count ({count!r}) "
            "not found on the identity provider page"
        )
    if count >= MAX_SCIM_TOKENS:
        return ERROR, (
            f"the identity provider already has {count} SCIM access tokens (maximum "
            f"{MAX_SCIM_TOKENS}): delete on its page only a token you have confirmed unused, "
            f"never one a running SCIM sync still uses, then {IDC_RETRY_HINT}"
        )
    if status == "disabled":
        return ENABLE, f"automatic provisioning disabled, {count} token(s): generate the first one"
    if status == "enabled":
        return REGENERATE, f"automatic provisioning enabled, {count} token(s): generate a new one"
    return ERROR, f"unknown automatic provisioning status {status!r}"


def provider_scim_failure(page_text: str) -> RuntimeError:
    """The exception when the provider page gives no ENABLE/REGENERATE decision.

    A page without the Status field or the Access tokens count is a console change
    (ConsoleChangedError, exit code 3); a full token table or an unknown status is not.
    """
    action, reason = decide_provider_scim_action(page_text)
    msg = f"Cannot enable automatic provisioning: {reason}"
    if action == ERROR and (provider_scim_status(page_text) is None or scim_token_count(page_text) is None):
        return ConsoleChangedError("identity provider page", msg)
    return RuntimeError(msg)


def wizard_validation_error(page_text: str) -> str | None:
    """The first "<Field> is required." message on a console wizard page, or None."""
    m = _REQUIRED_RE.search(page_text or "")
    return m.group(1) if m else None


def wizard_did_not_advance(page_text: str, button_texts: list[str]) -> str | None:
    """Why the Change identity source wizard is still on its "Configure external identity
    provider" step after Next, or None when it moved on.

    Only the last (confirm) step has no Next button, so a visible Next means the click did
    nothing, whatever validation message the console shows (or does not show).
    """
    required = wizard_validation_error(page_text)
    if required:
        return required
    if any((t or "").strip() == "Next" for t in button_texts):
        return "the Next button is still shown"
    return None


# Text of the page's visible buttons, for wizard_did_not_advance().
VISIBLE_BUTTON_TEXTS_JS = """() => Array.from(document.querySelectorAll("button"))
    .filter(b => b.getClientRects().length > 0 && getComputedStyle(b).visibility !== "hidden")
    .map(b => b.innerText.trim())"""


_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=:_\-]{60,}")
_SHOW_TOKEN_LABELS = ("Show token", "Show access token")


def token_dialog_ready(strings: list[str]) -> bool:
    """True once the SCIM token dialog holds a token-like value or a Show token control.

    The provider page's dialog opens with its title and Close only and fills the token in
    a few seconds later.
    """
    for s in strings:
        s = (s or "").strip()
        if _TOKEN_RE.fullmatch(s) or s in _SHOW_TOKEN_LABELS:
            return True
    return False


# A step-10 failure happens after Generate token (or Enable) was clicked: the new token
# counts toward the 2-token maximum even though nobody read it.
UNREAD_TOKEN_HINT = (
    "a SCIM access token may have been generated but not read: delete it on the identity "
    "provider page (Access tokens) once you have confirmed it is that unread token (the "
    "newest, created by this run) and nothing uses it, before re-running, or the next run "
    f"stops at the {MAX_SCIM_TOKENS}-token maximum. To re-run, {IDC_RETRY_HINT}"
)


# --- Step 8: did the Change identity source wizard actually succeed? --------------------
# On failure the wizard stays on "Confirm change" with an error flash such as
# "3 of 3 failed to complete." and one line per failed step ("Creating external identity
# provider configuration: Unable to build attributes from provided metadata ..."), plus a
# "Retry failed steps" button. That page still contains "External identity provider" (the
# wizard step names), so the phrase is no proof of success (canary 2026-12-24).
_STEPS_FAILED_RE = re.compile(r"\b\d+\s+of\s+\d+\s+failed to complete\b", re.IGNORECASE)
_FAILURE_WORDS_RE = re.compile(r"failed to complete|\bunable to\b|\bfailed\b|\berror\b", re.IGNORECASE)
_WIZARD_BUTTONS = ("Cancel", "Previous", "Retry failed steps", "Retry")


def wizard_confirm_error(page_text: str, alert_texts=(), button_texts=()) -> str | None:
    """The wizard's own error after Confirm, one line with ids masked, or None.

    ``alert_texts`` are the texts of the page's error flashes/alerts; ``button_texts``
    those of its visible buttons. A "Retry failed steps" button, an "N of M failed to
    complete" line, or an alert that reads as a failure is an error. Cookie-consent
    notices ("Unable to save cookie preferences") are not the wizard's and are ignored.
    """
    def one_line(text):
        lines = []
        for ln in (text or "").splitlines():
            ln = ln.strip()
            if not ln or ln in _WIZARD_BUTTONS:
                continue
            lines.append(ln)
        out = " ".join(" | ".join(lines).split())
        for rx, repl in _MASKS:
            out = rx.sub(repl, out)
        return out[:500]

    for alert in alert_texts or ():
        if "cookie" in (alert or "").lower():
            continue
        if _FAILURE_WORDS_RE.search(alert or ""):
            return one_line(alert)
    text = page_text or ""
    m = _STEPS_FAILED_RE.search(text)
    retry = any((t or "").strip() == "Retry failed steps" for t in button_texts or ())
    if m or retry:
        start = m.start() if m else 0
        tail = text[start:]
        stop = min((i for i in (tail.find("\nCancel"), tail.find("\nRetry failed steps"))
                    if i > 0), default=len(tail))
        return one_line(tail[:stop]) or "the wizard shows 'Retry failed steps'"
    return None

