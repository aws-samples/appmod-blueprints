"""Every IAM Identity Center console selector the automation uses, in one file.

The console changes often. When a step stops finding its element, the run ends with
``ConsoleChangedError`` (exit code 3) naming the step, and the fix belongs HERE: add the
new variant to that step, keep the old one while some regions still serve it.

Each step lists three groups, tried in this order:

* ``semantic`` — Playwright role/label selectors (``role=<role>[name=...]``, the string
  form of ``getByRole``; a label or an ``aria-label`` gives the accessible name, as for
  ``getByLabel``). They survive class and test-id churn.
* ``new``      — the multi-IdP console (2026-12): ``data-testid`` and markup seen there.
* ``old``      — the single-source console, kept for regions not yet migrated.

A group may be empty when the console did not change for that step. Stdlib only, so the
selector table is unit-testable without Playwright.
"""

from __future__ import annotations

import re

PROVIDER_NAME = "keycloak"

GROUPS = ("semantic", "new", "old")

STEPS: dict[str, dict[str, list[str]]] = {
    # Step 1: an account menu proves the reused console session is signed in.
    "signed_in": {
        "semantic": [],  # a role/name query here could match another "Account" button
        "new": ['[data-testid="awsc-nav-account-menu-button"]', '[data-testid="account-menu"]'],
        "old": ["#nav-usernameMenu"],
    },
    # Step 2: Settings > Identity source tab.
    "identity_source_tab": {
        "semantic": ['role=tab[name="Identity source"]'],
        "new": ['[data-testid="identity-source"]'],
        "old": [
            'button:has-text("Identity source")',
            'a:has-text("Identity source")',
            '[role="tab"]:has-text("Identity source")',
        ],
    },
    # Step 3: Actions > Change identity source (also Actions > Manage provisioning).
    "actions_button": {
        "semantic": ['main >> role=button[name="Actions"]'],
        "new": ['[data-testid="identity-source-actions"]'],
        "old": ['button:has-text("Actions")'],
    },
    "change_identity_source_item": {
        "semantic": ['role=menuitem[name="Change identity source"]'],
        "new": ['[data-testid="CHANGE_IDENTITY_SOURCE"]'],
        "old": [
            'li:has-text("Change identity source")',
            'a:has-text("Change identity source")',
            '[role="menuitem"]:has-text("Change identity source")',
            'button:has-text("Change identity source")',
        ],
    },
    # Step 4: the External identity provider choice.
    "external_idp_option": {
        "semantic": ['role=radio[name=/^External identity provider/]'],
        "new": [],
        "old": [
            'text="External identity provider"',
            ':has-text("External identity provider") >> input[type="radio"]',
            'label:has-text("External identity provider")',
            '[class*="card"]:has-text("External identity provider")',
        ],
    },
    # Wizard Next. The bare 'button:has-text("Next")' comes last: a tutorial overlay has
    # its own Next, so the semantic selector is scoped to the page's main region.
    "wizard_next": {
        "semantic": ['main >> role=button[name="Next" s]'],
        "new": ['[data-testid="wizard-next-button"]'],
        "old": [
            'main button:has-text("Next")',
            '[class*="wizard"] button:has-text("Next")',
            'form button:has-text("Next")',
            'button:has-text("Next")',
        ],
    },
    # Step 5 (wizard) and a retry: the AWS SAML metadata download. Controls that say
    # "Download metadata" first. A control labelled exactly "Download" comes last, as a
    # fallback for a relabelled control: it may be another download on the same page, so
    # it is tried only after every metadata control. On a retry's Identity source tab,
    # download_metadata never clicks a match inside a table or row (a provider named
    # "Partner-Downloads" or "Download"); on the wizard and the provider page it does. It
    # skips a control that starts no download, and keeps a file only if it is SAML
    # metadata (EntityDescriptor).
    "metadata_download": {
        "semantic": [
            'role=button[name=/^Download metadata( file)?$/i]',
            'role=link[name=/^Download metadata( file)?$/i]',
        ],
        "new": ['[data-testid="saml-metadata"]'],
        "old": [
            'a:has-text("Download metadata file")',
            'button:has-text("Download metadata file")',
            'a:has-text("Download metadata")',
            'button:has-text("Download metadata")',
            'a[href*="metadata"]',
            'button:text-is("Download")',
            'a:text-is("Download")',
        ],
    },
    # Step 7: upload of the Keycloak SAML descriptor.
    "idp_metadata_file_input": {
        "semantic": [],
        "new": [],
        "old": ['input[type="file"]'],
    },
    # Step 7: the multi-IdP wizard's required Provider name (the old wizard has none).
    "provider_name_input": {
        "semantic": ['role=textbox[name="Provider name"]'],
        "new": ['input[placeholder="Enter provider name"]'],
        "old": [],
    },
    # Step 8: the confirmation field and button.
    "accept_input": {
        "semantic": ['role=textbox[name=/ACCEPT/]'],
        "new": [],
        "old": [
            'input[placeholder*="ACCEPT"]',
            'input[placeholder*="accept"]',
            'input[placeholder*="CONFIRM"]',
        ],
    },
    "confirm_change": {
        "semantic": ['main >> role=button[name="Change identity source"]'],
        "new": ['[data-testid="wizard-submit-button"]'],
        "old": [
            'button:has-text("Change identity source")',
            'button:has-text("Confirm")',
            'button:has-text("Submit")',
            'main button.awsui-button--primary:not(:has-text("Cancel")):not(:has-text("Previous"))',
            'button.awsui-button--primary',
        ],
    },
    # Step 9: back to Settings from the left navigation.
    "settings_nav": {
        "semantic": ['role=navigation >> role=link[name="Settings" s]'],
        "new": [],
        "old": [
            'nav a:text-is("Settings")',
            'aside a:text-is("Settings")',
            '[class*="navigation"] a:text-is("Settings")',
            'a:text-is("Settings")',
        ],
    },
    # Step 9, old layout: the Provisioning tab and Actions > Manage provisioning.
    "provisioning_tab": {
        "semantic": ['role=tab[name="Provisioning" s]'],
        "new": [],
        "old": [
            'a:text-is("Provisioning")',
            'button:text-is("Provisioning")',
            '[role="tab"]:has-text("Provisioning")',
            'a:has-text("Provisioning")',
            'span:text-is("Provisioning")',
        ],
    },
    "manage_provisioning_item": {
        "semantic": ['role=menuitem[name="Manage provisioning"]'],
        "new": [],
        "old": [
            'li:has-text("Manage provisioning")',
            'a:has-text("Manage provisioning")',
        ],
    },
    # Step 9: Generate token (provider page in the new layout, Manage provisioning in the
    # old one). IAM Identity Center allows at most 2 SCIM tokens: never click it twice.
    "generate_token": {
        "semantic": ['role=button[name="Generate token"]'],
        "new": ['[data-testid="generate-token"]'],
        "old": ['button:has-text("Generate token")'],
    },
    # Step 10: the token dialog and its Show token control.
    "token_dialog": {
        "semantic": [],
        "new": [],
        "old": ['[role="dialog"]:visible'],
    },
    # Step 10: the token's own element, when the dialog marks it (else the text is parsed).
    "scim_token_value": {
        "semantic": [],
        "new": ['[data-testid="scim-token"]'],
        "old": [],
    },
    "show_token": {
        "semantic": ['role=button[name=/^Show (access )?token$/]'],
        "new": [],
        "old": [
            'button:has-text("Show token")',
            'button:has-text("Show access token")',
            'a:has-text("Show token")',
        ],
    },
    # Step 8: the wizard's error flash after Confirm (read, never clicked). On failure the
    # "Confirm change" page shows "N of M failed to complete." in a Cloudscape error flash.
    # Error-type flashes only: a success or info flash ("users will be unable to sign in
    # until ...") is a plain role=alert too and must not fail a good run.
    "error_alert": {
        "semantic": [],
        "new": ['[class*="flash-type-error"]'],
        "old": ['[class*="alert-type-error"]', '.awsui-flash-type-error'],
    },
    # Spinners that wait_for_stable waits to see gone (a semantic form would add nothing
    # the CSS role selector misses).
    "loading_spinner": {
        "semantic": [],
        "new": ['[role="progressbar"]'],
        "old": [".awsui-spinner", '[class*="spinner"]'],
    },
    # Overlays the console shows over the page (tours, promos, cookie consent).
    "overlay_dismiss": {
        "semantic": [],
        "new": ['button[data-testid="awsc-tutorial-skip-button"]'],
        "old": [
            'button:has-text("Skip tour")',
            'button:has-text("Done")',
            'button:has-text("Got it")',
            'button:has-text("Dismiss")',
            'button:has-text("Try now")',  # "Account color" promo
            'button:has-text("Not now")',
            'button:has-text("Accept")',  # Cookie consent popup
            '[class*="hotspot"] button:has-text("Next")',  # Service menu tooltip
            '[class*="tutorial"] button:has-text("Next")',  # Tutorial tooltip
            '[class*="popover"] button:has-text("Next")',  # Popover tooltip
            '[role="dialog"] button:has-text("Next")',  # Dialog tooltip
            '[class*="awsui-popover"] button:has-text("Next")',  # CloudScape popover
        ],
    },
}


# Section headings the Enable button may sit under (old and current console layout).
PROVISIONING_HEADINGS = ("Automatic provisioning", "Provisioning")


def enable_button_xpath() -> str:
    """XPath to the Enable button scoped to a provisioning section heading.

    The Settings page has other Enable buttons (Identity-enhanced sessions comes first
    in the DOM, #967): take the nearest container of the heading that has an Enable
    button, and only a button that comes after that heading.
    """
    # "Automatic provisioning" (old layout) is distinctive enough unrestricted, as before.
    # "Provisioning" alone may also be a tab/nav label, so it only counts inside a heading.
    heading = (
        f'normalize-space(text())="{PROVISIONING_HEADINGS[0]}"'
        f' or (normalize-space(text())="{PROVISIONING_HEADINGS[1]}"'
        " and ancestor-or-self::*[self::h1 or self::h2 or self::h3 or self::h4])"
    )
    return (
        f"xpath=//*[{heading}]"
        '/ancestor::*[.//button[normalize-space()="Enable"]][1]'
        '//button[normalize-space()="Enable"]'
        f"[preceding::*[{heading}]]"
    )


# Overlays removed outright before step 9 (they can sit over the left navigation).
OVERLAY_REMOVE_CSS = '[class*="popover"], [class*="hotspot"], [class*="tutorial-overlay"]'
OVERLAY_REMOVE_JS = (
    f"document.querySelectorAll({OVERLAY_REMOVE_CSS!r}).forEach(e => e.remove())"
)


# On a retry's Identity source tab, download_metadata leaves out a match inside a
# table, grid or row: there that is a row's content (an identity provider's name link
# in the Identity providers table), never a page-level download control.
IN_TABLE_CSS = (
    'table, [role="table"], [role="grid"], [role="treegrid"], [role="row"], [role="rowgroup"]'
)
IN_TABLE_JS = f"e => !!e.closest({IN_TABLE_CSS!r})"


def selectors_for(step: str) -> list[str]:
    """The step's selectors, semantic first, then new layout, then old; no duplicate."""
    groups = STEPS[step]
    out: list[str] = []
    for g in GROUPS:
        for s in groups[g]:
            if s not in out:
                out.append(s)
    return out


def provider_link_selectors(name: str = PROVIDER_NAME) -> list[str]:
    """The identity provider's link in the "Identity providers" table (new layout only).

    Whole name, any case ("Keycloak" too, never "keycloak-old"), so every step that looks
    for the provider (retry detection, metadata download, SCIM) agrees on the same link.
    """
    return [
        f'table >> role=link[name="{name}" i]',
        # Anchored regex: the console's link nests its label, which defeats :text-is().
        f"table a >> text=/^{re.escape(name)}$/i",
    ]
