"""Unit tests for the multi-IdP IAM Identity Center console (2026-12) in ``idc.provisioning``:
the required "Provider name" of the Change identity source wizard, the "Identity providers"
table on Settings, and SCIM provisioning on the identity provider's own page.

Page texts mirror the console's body innerText (identifiers removed). The selector test
renders a small DOM shaped like the console in headless Chromium and is skipped when
Playwright or its browser is not installed.
"""

import asyncio
import os

import pytest

from idc.provisioning import (
    ENABLE,
    ERROR,
    GENERATE_TOKEN_SELECTORS,
    MAX_SCIM_TOKENS,
    PROVIDER_NAME,
    PROVIDER_NAME_INPUT_SELECTORS,
    REGENERATE,
    UNREAD_TOKEN_HINT,
    VISIBLE_BUTTON_TEXTS_JS,
    decide_provider_scim_action,
    is_identity_providers_layout,
    provider_link_selectors,
    provider_scim_status,
    scim_token_count,
    token_dialog_ready,
    wizard_did_not_advance,
    wizard_validation_error,
)

# Wizard step 2 after Next was clicked with an empty Provider name.
WIZARD_PROVIDER_NAME_MISSING = (
    "Configure external identity provider\n\nProvider information\nProvider name\n"
    "Use a unique name to identify this provider.\nProvider name is required.\n"
    "Service provider metadata\n...\nIdentity provider metadata\nIdP SAML metadata\n"
    "Choose file\nkeycloak-saml.xml\nCancel\nPrevious\nNext\n"
)
WIZARD_STEP3 = (
    "Confirm the switch from the Identity Center directory to the external identity provider\n"
    "Review and confirm\nCancel\nPrevious\nChange identity source\n"
)

SETTINGS_MULTI_IDP = (
    "Identity source\nChoose the directory where you want to manage your users and groups.\n"
    "Identity source\nExternal identity provider\nIdentity Store ID\nd-0000000000\n"
    "Identity providers (1)\nDelete\nAdd identity provider\n"
    "Provider name\nAuthentication method\nProvisioning method\n\nkeycloak\nSAML 2.0\nManual\n"
)
SETTINGS_SINGLE_SOURCE = (
    "Identity source\nIdentity source\nIdentity Center directory\nProvisioning\nEnable\n"
    "Provisioning method\nManual\n"
)


def provider_page(status, tokens):
    # Note: the page's "Provider information" block has no "Status" field; only the
    # "Automatic provisioning" section does.
    return (
        "keycloak\nDelete provider\nProvider information\nProvider name - \nEdit\nkeycloak\n"
        "Identity source\nExternal identity provider\nAuthentication method\nSAML 2.0\n"
        "Provisioning method\nManual\nSAML authentication\n...\n"
        "Automatic provisioning\n\nAutomatic provisioning relies on the protocol System for "
        "Cross-domain Identity Management (SCIM).\n\nConfiguration\nSCIM endpoint - IPv4 Only\n"
        "https://scim.example.invalid/x/scim/v2\nStatus\n"
        f"{status}\nAccess tokens ({tokens})\nDelete\nGenerate token\n"
    )


def test_wizard_validation_error_names_the_field():
    assert wizard_validation_error(WIZARD_PROVIDER_NAME_MISSING) == "Provider name is required."
    assert wizard_validation_error(WIZARD_STEP3) is None
    assert wizard_validation_error("") is None


def test_multi_idp_layout_detected_only_with_the_providers_table():
    assert is_identity_providers_layout(SETTINGS_MULTI_IDP)
    assert not is_identity_providers_layout(SETTINGS_SINGLE_SOURCE)
    assert not is_identity_providers_layout("")
    # The heading without its "(N)" count (e.g. help text or a loading table) does not count.
    assert not is_identity_providers_layout(
        "Identity source\nIdentity providers\nLoading identity providers\nIdentity provider\n"
    )


# Visible wizard buttons, from the console captures of 2026-12-20: after Next on the
# "Configure external identity provider" step without a Provider name, and on the confirm step.
BUTTONS_STUCK = ["Choose identity source", "Cancel", "Previous", "Next"]
BUTTONS_CONFIRM = ["Choose identity source", "Cancel", "Previous", "Change identity source"]


def test_wizard_did_not_advance():
    assert wizard_did_not_advance(WIZARD_PROVIDER_NAME_MISSING, BUTTONS_STUCK) == "Provider name is required."
    # Another validation message (here none this code knows): Next is still there.
    other = "Configure external identity provider\nA provider with this name already exists.\n"
    assert wizard_did_not_advance(other, BUTTONS_STUCK) == "the Next button is still shown"
    assert wizard_did_not_advance(other, [" Next "]) == "the Next button is still shown"
    assert wizard_did_not_advance(WIZARD_STEP3, BUTTONS_CONFIRM) is None
    # "Next" only as part of another label does not count.
    assert wizard_did_not_advance(WIZARD_STEP3, BUTTONS_CONFIRM + ["Next steps"]) is None


def test_token_dialog_ready():
    token = "a1b2c3d4-0000-0000-0000-000000000000:" + "Z" * 40
    assert not token_dialog_ready([])
    assert not token_dialog_ready(["Generate new access token", "Close", ""])
    # Labels that only contain "Show" are not the Show token control.
    assert not token_dialog_ready(["Show more", "Shows the token once"])
    assert not token_dialog_ready(["short:value"])
    assert token_dialog_ready(["Generate new access token", token])
    assert token_dialog_ready([" " + token + " "])
    assert token_dialog_ready(["Show token"])
    assert token_dialog_ready(["Show access token"])


def test_unread_token_hint_names_the_cleanup_and_the_maximum():
    assert "delete it on the identity provider page" in UNREAD_TOKEN_HINT
    assert f"{MAX_SCIM_TOKENS}-token maximum" in UNREAD_TOKEN_HINT


def test_status_is_read_from_the_automatic_provisioning_section():
    assert provider_scim_status(provider_page("Disabled", 0)) == "disabled"
    assert provider_scim_status(provider_page("Enabled", 1)) == "enabled"
    # A Status elsewhere on the page must not count.
    assert provider_scim_status("Provider information\nStatus\nEnabled\nno provisioning section\n") is None
    # A Status before the section (here Enabled) must not win over the section's own one.
    before = "Provider information\nStatus\nEnabled\n" + provider_page("Disabled", 0)
    assert provider_scim_status(before) == "disabled"
    assert decide_provider_scim_action(before)[0] == ENABLE


def test_token_count():
    assert scim_token_count(provider_page("Disabled", 0)) == 0
    assert scim_token_count(provider_page("Enabled", 2)) == 2
    assert scim_token_count("Generate token\n") is None


def test_first_run_enables_with_the_first_token():
    action, reason = decide_provider_scim_action(provider_page("Disabled", 0))
    assert action == ENABLE, reason


def test_rerun_generates_a_new_token():
    action, reason = decide_provider_scim_action(provider_page("Enabled", 1))
    assert action == REGENERATE, reason


@pytest.mark.parametrize("status", ["Enabled", "Disabled"])
def test_refuses_at_the_token_maximum(status):
    action, reason = decide_provider_scim_action(provider_page(status, MAX_SCIM_TOKENS))
    assert action == ERROR
    assert "maximum" in reason


@pytest.mark.parametrize(
    "text",
    [
        "",
        SETTINGS_MULTI_IDP,  # not the provider page
        provider_page("Disabled", 0).replace("Access tokens (0)", "Access tokens"),
        provider_page("Pending", 0),
    ],
)
def test_anything_else_is_an_error(text):
    assert decide_provider_scim_action(text)[0] == ERROR


def test_selectors_prefer_role_and_name_and_keep_a_fallback():
    assert MAX_SCIM_TOKENS == 2
    assert PROVIDER_NAME == "keycloak"
    assert PROVIDER_NAME_INPUT_SELECTORS[0] == 'role=textbox[name="Provider name"]'
    assert 'input[placeholder="Enter provider name"]' in PROVIDER_NAME_INPUT_SELECTORS
    assert GENERATE_TOKEN_SELECTORS[0] == 'role=button[name="Generate token"]'
    assert len(GENERATE_TOKEN_SELECTORS) >= 2
    links = provider_link_selectors("keycloak")
    assert links[0] == 'table >> role=link[name="keycloak" i]'
    assert all(s.startswith("table") for s in links)


# DOM shaped like the console: Cloudscape labels the input through aria-labelledby, the
# provider link sits in the Identity providers table, and the page has other buttons.
_DOM = """
<main>
  <div><label id="pn-label">Provider name</label>
       <input type="text" id="pn" aria-labelledby="pn-label" placeholder="Enter provider name"></div>
  <div><span>Choose file</span><input type="file"></div>
  <h2>Identity providers (1)</h2>
  <table><tr><td><input type="radio"></td><td><a id="idp" href="#/p/1"><span>keycloak</span></a></td></tr><tr><td><input type="radio"></td><td><a id="other" href="#/p/2">keycloak-old</a></td></tr></table>
  <a href="#/other">keycloak docs</a>
  <h3>Access tokens (0)</h3>
  <button>Delete</button><button id="gen" data-testid="generate-token">Generate token</button>
</main>
"""


def _first_hit_ids(selector_lists):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:  # browser binary missing
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page()
            await page.set_content(_DOM)
            out = []
            for sels in selector_lists:
                ids = []
                for s in sels:
                    loc = page.locator(s)
                    n = await loc.count()
                    # A text= selector returns the innermost element (the link's label):
                    # clicking it clicks the link, so compare the nearest element with an id.
                    ids.append([await loc.nth(i).evaluate("e => e.closest('[id]').id") for i in range(n)])
                out.append(ids)
            await browser.close()
            return out

    return asyncio.run(run())


_ORCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "idc", "orchestrator.py")


def _orch_src():
    return open(_ORCH).read()


def test_orchestrator_fills_provider_name_before_the_next_click():
    # Static (the orchestrator needs Playwright): the fill sits between the metadata
    # upload and the "Next button after upload" click.
    src = _orch_src()
    upload = src.index("set_input_files(KEYCLOAK_SAML_FILE)")
    fill = src.index("await provider_name_input.fill(PROVIDER_NAME)")
    nxt = src.index('description="Next button after upload"')
    assert upload < fill < nxt
    assert "find_first_visible(\n                    page, PROVIDER_NAME_INPUT_SELECTORS" in src


def test_orchestrator_fails_on_a_wizard_that_did_not_advance():
    src = _orch_src()
    # The ACCEPT field is looked for first (it waits up to 5 s, so a slow but healthy
    # transition still passes); the stuck check only names the failure when it is missing.
    find = src.index("accept_input = await find_first_visible(")
    missing = src.index("if not accept_input:", find)
    check = src.index("stuck = wizard_did_not_advance(")
    fill = src.index('await accept_input.fill("ACCEPT")')
    assert src.index('description="Next button after upload"') < find < missing < check < fill
    assert src.count("stuck = wizard_did_not_advance(") == 1
    # No stuck check between Next and the ACCEPT search: it would fail a wizard that is
    # still moving to the confirm step.
    assert "wizard_did_not_advance(" not in src[src.index('description="Next button after upload"'):find]
    assert "timeout=5000," in src[find:missing]
    # Fed with the page text and the visible buttons, not with a constant, and both
    # outcomes raise before ACCEPT is typed.
    assert (
        "                if not accept_input:\n"
        "                    stuck = wizard_did_not_advance(\n"
        '                        await page.evaluate("() => document.body.innerText"),\n'
        "                        await page.evaluate(VISIBLE_BUTTON_TEXTS_JS),\n"
        "                    )\n"
        "                    if stuck:\n"
        '                        raise RuntimeError(f"Change identity source wizard did not advance: {stuck}")\n'
        '                    raise ConsoleChangedError(step, "Could not find the ACCEPT confirmation input")\n'
        '                await accept_input.fill("ACCEPT")'
    ) in src


def test_orchestrator_types_accept_only_into_the_confirmation_field():
    src = _orch_src()
    start = src.index('print("Confirming identity source change..."')
    end = src.index('description="Change identity source confirm button"')
    step8 = src[start:end]
    assert 'input[type="text"]' not in step8
    assert "keyboard.type" not in step8
    assert 'raise ConsoleChangedError(step, "Could not find the ACCEPT confirmation input")' in step8


def test_orchestrator_waits_for_the_providers_table_before_the_old_path():
    src = _orch_src()
    loop = src.index("for _ in range(10):", src.index("providers_layout = False"))
    end = src.index("if providers_layout:", loop)
    # Only the poll loop itself: a later sleep (step 10) must not satisfy the checks.
    poll = src[loop:end]
    check = poll.index("if is_identity_providers_layout(")
    flag = poll.index("providers_layout = True")
    brk = poll.index("break", flag)
    sleep = poll.index("await page.wait_for_timeout(1000)")
    assert check < flag < brk < sleep
    # rindex: the step-9 provider click (step 2b also looks for the link)
    assert end < src.rindex("provider_link_selectors(PROVIDER_NAME)")


def test_orchestrator_adds_the_unread_token_hint_to_every_step10_failure():
    src = _orch_src()
    start = src.index("# --- Step 10:")
    end = src.index("# --- Step 11:")
    step10 = src[start:end]
    raises = step10.count("raise RuntimeError(") + step10.count("raise ConsoleChangedError(")
    assert raises == 4
    assert step10.count("{UNREAD_TOKEN_HINT}") == raises


def test_orchestrator_uses_the_provider_page_on_the_multi_idp_layout():
    src = _orch_src()
    branch = src.index("if is_identity_providers_layout(")
    link = src.index("provider_link_selectors(PROVIDER_NAME)", branch)
    decide = src.index("decide_provider_scim_action(", branch)
    gen = src.index("GENERATE_TOKEN_SELECTORS,", branch)
    old = src.index("enable_btn = page.locator(enable_button_xpath()).first", branch)
    # new path first, the old Settings-level Enable path kept as the fallback
    assert branch < link < decide < gen < old
    assert "if action not in (ENABLE, REGENERATE):" in src


def test_orchestrator_waits_for_the_token_to_fill_the_dialog():
    src = _orch_src()
    wait = src.index("for _ in range(30):")
    assert src.index('f"the SCIM token dialog did not open; {UNREAD_TOKEN_HINT}"') < wait
    check = src.index("if token_dialog_ready(pending):\n                    break", wait)
    assert check < src.index("await page.wait_for_timeout(1000)", wait)
    assert check < src.index('selectors_for("show_token")')


def test_visible_button_texts_skip_hidden_buttons():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page()
            await page.set_content(
                '<main><button>Cancel</button><button><span>Previous</span></button>'
                '<button style="display:none">Next</button>'
                '<button style="visibility:hidden">Next</button>'
                '<button><span> Change identity source </span></button></main>'
            )
            texts = await page.evaluate(VISIBLE_BUTTON_TEXTS_JS)
            await browser.close()
            return texts

    texts = asyncio.run(run())
    assert texts == ["Cancel", "Previous", "Change identity source"]
    assert wizard_did_not_advance(WIZARD_STEP3, texts) is None


def test_every_selector_finds_exactly_its_element_in_a_console_like_dom():
    name, link, gen = _first_hit_ids(
        [PROVIDER_NAME_INPUT_SELECTORS, provider_link_selectors("keycloak"), GENERATE_TOKEN_SELECTORS]
    )
    assert name == [["pn"]] * len(PROVIDER_NAME_INPUT_SELECTORS)
    assert link == [["idp"]] * len(provider_link_selectors("keycloak"))
    assert gen == [["gen"]] * len(GENERATE_TOKEN_SELECTORS)
