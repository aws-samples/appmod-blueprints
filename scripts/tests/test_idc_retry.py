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
    page_excerpt,
    undecided_source_error,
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


def test_empty_multi_idp_table_runs_the_wizard():
    assert identity_source_state(MULTI_IDP_FRESH, provider_listed=False) == DIRECTORY


# Header and count rendered, rows not yet (the console's loading state).
MULTI_IDP_LOADING = """Settings
Identity source
Identity providers (1)
Loading identity providers
"""


def test_counted_table_without_our_provider_link_is_undecided():
    # Review on c1dfabfab: a still-loading "Identity providers (1)" table was read as the
    # directory on the first poll, so a retry reopened the wizard. The page text alone
    # (even naming "keycloak") does not count: only the link does, else keep polling.
    assert identity_source_state(MULTI_IDP_LOADING, provider_listed=False) is None
    assert identity_source_state(MULTI_IDP_SWITCHED, provider_listed=False) is None
    assert identity_source_state(MULTI_IDP_LOADING, provider_listed=True) == EXTERNAL


# Header rendered with a zero count while the rows load: not proof of an empty table.
MULTI_IDP_LOADING_ZERO = """Settings
Identity source
Identity providers (0)
Loading identity providers
"""

MULTI_IDP_LOADING_ZERO_SHORT = """Identity source
Identity providers (0)
Loading
"""

# Two-digit count, no link to our provider (another provider is configured).
MULTI_IDP_TWELVE = """Settings
Identity source
Identity providers (12)
Provider name
Type
other-idp
SAML 2.0
"""


def test_loading_zero_table_is_undecided():
    # Pre-review of efe2a8cb6 (C1): "(0)" shown while the rows load returned DIRECTORY.
    assert identity_source_state(MULTI_IDP_LOADING_ZERO, provider_listed=False) is None
    assert identity_source_state(MULTI_IDP_LOADING_ZERO_SHORT, provider_listed=False) is None
    # Loading row rendered above the header.
    above = "Identity source\nLoading identity providers\nIdentity providers (0)\n"
    assert identity_source_state(above, provider_listed=False) is None
    # Once loaded and empty, it is the directory.
    assert identity_source_state(MULTI_IDP_FRESH, provider_listed=False) == DIRECTORY


def test_multi_digit_count_without_link_is_undecided():
    assert identity_source_state(MULTI_IDP_TWELVE, provider_listed=False) is None
    assert "lists 12 identity provider(s)" in undecided_source_error(MULTI_IDP_TWELVE, "keycloak")


def test_undecided_error_excerpt_masks_ids():
    page = (
        "Settings\nIdentity source\nInstance ssoins-1234567890abcdef\n"
        "Account 123456789012\nStore d-1234567890\n" + "x" * 400
    )
    ex = page_excerpt(page)
    assert ex.startswith("Identity source Instance ssoins-<id> Account <account-id> Store d-<id>")
    assert len(ex) == 200
    for leaked in ("1234567890abcdef", "123456789012", "d-1234567890"):
        assert leaked not in ex
    assert "Page: 'Identity source" in undecided_source_error(page, "keycloak")


def test_undecided_error_names_the_cause():
    msg = undecided_source_error(MULTI_IDP_LOADING_ZERO, "keycloak")
    assert "identity providers table was still loading" in msg
    msg = undecided_source_error(MULTI_IDP_SWITCHED, "keycloak")
    assert "lists 1 identity provider(s) but no 'keycloak' provider link" in msg
    assert "refusing to open the Change identity source wizard" in msg
    msg = undecided_source_error("Loading", "keycloak")
    assert "neither an 'Identity providers (N)' table" in msg
    assert "refusing to open the Change identity source wizard" in msg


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


def _helper(name):
    src = open(_ORCH).read()
    fn = next(
        n for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == name
    )
    return ast.get_source_segment(src, fn)


def test_detection_runs_before_the_wizard_and_sets_the_guard():
    src, _ = _orch()
    step2 = src.index("# --- Step 2: Navigate to Settings")
    detect = src.index("source, tab_text = await open_identity_source(page, settings_url)", step2)
    flag = src.index("already_external = source == EXTERNAL")
    guard = src.index("            if not already_external:\n")
    assert step2 < detect < flag < guard
    assert guard < src.index('description="Change identity source menu item"')
    # Poll until the tab shows either signal, then stop (idc.orchestrator.read_identity_source).
    poll = _helper("read_identity_source")
    loop = poll.index("for _ in range(attempts):")
    assert loop < poll.index("source = identity_source_state(") < poll.index(
        "if source is not None and source not in keep_polling:\n            break"
    ) < poll.index("await page.wait_for_timeout(1000)")
    assert "attempts=10" in poll
    # The provider counts only through its link in the providers table.
    assert (
        "provider_link_selectors(PROVIDER_NAME), timeout=2000)\n"
        "            is not None"
    ) in poll
    # open_identity_source opens the tab, then reads it.
    opened = _helper("open_identity_source")
    assert opened.index('selectors_for("identity_source_tab")') < opened.index(
        "return await read_identity_source(page, keep_polling=keep_polling)"
    )


def test_undecided_tab_at_timeout_stops_before_the_wizard():
    # After the poll, an undecided source raises; it never falls through to the wizard
    # (already_external would be False and steps 3-8 would run).
    src, fn = _orch()
    loop = src.index(
        "source, tab_text = await open_identity_source(page, settings_url)",
        src.index("# --- Step 2: Navigate to Settings"),
    )
    stop = src.index(
        "            if source is None:\n"
        "                # Fail closed",
        loop,
    )
    raise_at = src.index(
        "raise undecided_source_exception(tab_text, PROVIDER_NAME)", stop
    )
    flag = src.index("already_external = source == EXTERNAL")
    guard = src.index("            if not already_external:\n")
    assert loop < stop < raise_at < flag < guard
    # The raise sits directly in the `if source is None:` block, not behind another test.
    ifs = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name)
        and n.test.left.id == "source"
        and isinstance(n.test.ops[0], ast.Is)
    ]
    assert len(ifs) == 1
    assert isinstance(ifs[0].body[0], ast.Raise)


def test_retry_on_a_fresh_host_gets_the_metadata_before_any_token():
    # Step 11 needs the AWS SAML metadata; a skipped wizard did not download it. Fetch or
    # fail before Generate token, so a failed retry does not burn one of the 2 SCIM tokens.
    src, _ = _orch()
    flag = src.index("already_external = source == EXTERNAL")
    guard = src.index("            if not already_external:\n")
    skip = src[flag:guard]
    assert "problem = cached_metadata_problem(AWS_METADATA_FILE, binding)" in skip
    assert "await download_retry_metadata(page, AWS_METADATA_FILE)" in skip
    # the download comes before the saved token is read (resume_scim_data) or generated
    assert skip.index("download_retry_metadata(") < skip.index("resume_scim_data(binding)")
    # Its behaviour (tab, then provider page, else raise) is in test_idc_retry_metadata.
    assert guard < src.rindex("GENERATE_TOKEN_SELECTORS,")  # the step-9 click, not the import
