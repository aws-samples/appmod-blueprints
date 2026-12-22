"""A retry after the identity source was switched must not reopen the Change identity
source wizard: ``idc.provisioning.identity_source_state`` reads the Identity source tab,
and the orchestrator skips steps 3-8 and resumes at automatic provisioning (SCIM).

Page texts mirror the console's body innerText (identifiers removed). The orchestrator
needs Playwright, so its wiring is checked on the source (AST), as in the sibling tests.
"""

import ast
import os

from idc.provisioning import (
    DIRECTORY,
    EXTERNAL,
    identity_source_state,
)

MULTI_IDP_SWITCHED = """Settings
Identity source
Authentication
Identity providers (1)
Provider name
Type
keycloak
SAML 2.0
"""

MULTI_IDP_FRESH = """Settings
Identity source
Identity providers (0)
No identity providers
"""

OLD_SWITCHED = """Identity source
Identity source
External identity provider
Authentication method
SAML 2.0
"""

OLD_FRESH = """Identity source
Identity source
Identity Center directory
Actions
"""


def test_multi_idp_table_listing_our_provider_is_external():
    assert identity_source_state(MULTI_IDP_SWITCHED, provider_listed=True) == EXTERNAL


def test_multi_idp_table_without_our_provider_runs_the_wizard():
    # The page text alone (here even naming "keycloak") does not count: only the link.
    assert identity_source_state(MULTI_IDP_SWITCHED, provider_listed=False) == DIRECTORY
    assert identity_source_state(MULTI_IDP_FRESH, provider_listed=False) == DIRECTORY


def test_old_layout_reads_the_identity_source_field():
    assert identity_source_state(OLD_SWITCHED, provider_listed=False) == EXTERNAL
    assert identity_source_state(OLD_FRESH, provider_listed=False) == DIRECTORY


def test_unrendered_tab_keeps_polling():
    assert identity_source_state("", provider_listed=False) is None
    assert identity_source_state("Loading", provider_listed=False) is None
    # Wizard help text that merely mentions external IdPs is not the field value.
    assert (
        identity_source_state(
            "Choose an identity source\nExternal identity provider\n", provider_listed=False
        )
        is None
    )


_ORCH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "idc", "orchestrator.py"
)


def _orch():
    src = open(_ORCH).read()
    fn = next(
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    return src, fn


def _strings(node):
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _skip_if(fn):
    ifs = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.UnaryOp)
        and isinstance(n.test.op, ast.Not)
        and isinstance(n.test.operand, ast.Name)
        and n.test.operand.id == "already_external"
    ]
    assert len(ifs) == 1
    return ifs[0]


def test_retry_skips_every_wizard_step():
    _, fn = _orch()
    guarded = _strings(_skip_if(fn))
    for wizard_step in (
        "Change identity source menu item",
        "External identity provider option",
        "Next button after upload",
        "Could not find the ACCEPT confirmation input",
        "Change identity source confirm button",
    ):
        assert wizard_step in guarded


def test_retry_still_reaches_scim_and_the_keycloak_client():
    # Steps 9-13 sit after the guard, not inside it: a skipped wizard resumes at SCIM.
    _, fn = _orch()
    guarded = _strings(_skip_if(fn))
    for later in (
        "Enabling automatic provisioning...",
        "Generate token button",
        "Extracting SCIM token...",
        "Creating Keycloak SAML client...",
    ):
        assert later not in guarded
    src, _ = _orch()
    guard = src.index("            if not already_external:\n")
    assert guard < src.index('print("Enabling automatic provisioning..."')


def test_detection_runs_before_the_wizard_and_sets_the_guard():
    src, _ = _orch()
    detect = src.index("source = identity_source_state(tab_text, provider_listed)")
    flag = src.index("already_external = source == EXTERNAL")
    guard = src.index("            if not already_external:\n")
    assert src.index("# --- Step 2: Navigate to Settings") < detect < flag < guard
    assert guard < src.index('description="Change identity source menu item"')
    # Poll until the tab shows either signal, then stop.
    loop = src.index("for _ in range(10):", src.index("# --- Step 2b:"))
    poll = src[loop:flag]
    assert poll.index("source = identity_source_state(") < poll.index(
        "if source is not None:\n                    break"
    ) < poll.index("await page.wait_for_timeout(1000)")
    # The provider counts only through its link in the providers table.
    assert (
        "provider_link_selectors(PROVIDER_NAME), timeout=2000\n"
        "                    )\n"
        "                    is not None"
    ) in src[detect - 600 : detect]


def test_retry_on_a_fresh_host_gets_the_metadata_before_any_token():
    # Step 11 needs the AWS SAML metadata; a skipped wizard did not download it. Fetch or
    # fail before Generate token, so a failed retry does not burn one of the 2 SCIM tokens.
    src, _ = _orch()
    flag = src.index("already_external = source == EXTERNAL")
    guard = src.index("            if not already_external:\n")
    skip = src[flag:guard]
    assert "if not os.path.exists(AWS_METADATA_FILE):" in skip
    assert "METADATA_DOWNLOAD_SELECTORS" in skip
    assert "save_as(AWS_METADATA_FILE)" in skip
    assert "if not download_btn:\n                        raise RuntimeError(" in skip
    assert guard < src.rindex("GENERATE_TOKEN_SELECTORS,")  # the step-9 click, not the import
