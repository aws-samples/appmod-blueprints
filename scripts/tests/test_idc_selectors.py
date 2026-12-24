"""``idc.selectors``: every console selector in one file, semantic first, old and new
layout per step, and each step resolving on its layout fixtures.

The fixtures under ``fixtures/idc_console`` are synthetic DOMs shaped like each layout
(``<step>.<layout>.html``, the element to click carries ``id="target"``, a decoy that a
looser selector would hit comes first). The fixture test runs headless Chromium and is
skipped when Playwright or its browser is not installed.
"""

import ast
import asyncio
import glob
import os

import pytest

from idc import selectors
from idc.selectors import GROUPS, STEPS, selectors_for

HERE = os.path.dirname(os.path.abspath(__file__))
IDC = os.path.join(os.path.dirname(HERE), "idc")
FIXTURES = os.path.join(HERE, "fixtures", "idc_console")

# Steps with no semantic form: the session marker (a role query could match another
# "Account" button), raw inputs/containers, and the overlay list (class-based by nature).
NO_SEMANTIC = {
    "signed_in",
    "loading_spinner",
    "idp_metadata_file_input",
    "token_dialog",
    "scim_token_value",
    "overlay_dismiss",
    "error_alert",  # error-type flashes only: role=alert also matches info/success flashes
}


def test_every_step_declares_the_three_groups():
    for step, groups in STEPS.items():
        assert set(groups) == set(GROUPS), step
        assert selectors_for(step), step


def test_semantic_selectors_come_first_without_duplicates():
    for step, groups in STEPS.items():
        out = selectors_for(step)
        assert len(out) == len(set(out)), step
        assert out[: len(groups["semantic"])] == groups["semantic"], step
        if step not in NO_SEMANTIC:
            assert groups["semantic"], f"{step}: no semantic (role/label) selector"
            assert all(s.split(" >> ")[-1].startswith("role=") for s in groups["semantic"]), step


def test_metadata_download_never_matches_a_bare_download_link():
    # Pre-review r3 nit: 'a:has-text("Download")' took any download on the tab and the
    # click then timed out instead of moving on to the provider page.
    for s in selectors_for("metadata_download"):
        assert "Download metadata" in s or "metadata" in s, s


# --- no selector outside idc/selectors.py ---------------------------------------------
_MARKERS = (":has-text(", "data-testid", "role=", ":text-is(", "input[type", "[class*=", "xpath=")


def _selector_literals(path):
    tree = ast.parse(open(path).read())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(
                node.body[0].value, ast.Constant
            ):
                docstrings.add(id(node.body[0].value))
        if isinstance(node, ast.JoinedStr):  # its parts are scanned as one string below
            docstrings.update(id(v) for v in node.values)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            if any(m in node.value for m in _MARKERS):
                hits.append(node.value)
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
            if any(m in text for m in _MARKERS):
                hits.append(text)
    return hits


@pytest.mark.parametrize("module", sorted(glob.glob(os.path.join(IDC, "*.py"))))
def test_no_selector_literal_outside_the_selectors_file(module):
    if os.path.basename(module) == "selectors.py":
        pytest.skip("the selectors file itself")
    assert _selector_literals(module) == [], os.path.basename(module)


def test_the_scan_sees_a_selector_literal(tmp_path):
    # Guard on the guard: an inline selector in a module is reported.
    p = tmp_path / "m.py"
    p.write_text('X = [\'button:has-text("Next")\']\ny = f"role=tab[name={1}]"\n')
    assert len(_selector_literals(str(p))) == 2


# --- fixtures: each step resolves on its old and its new layout -----------------------
def _fixtures():
    out = []
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.html"))):
        step, layout, _ = os.path.basename(path).split(".")
        out.append(pytest.param(step, path, id=f"{step}-{layout}"))
    return out


def test_fixtures_cover_both_layouts_of_the_changed_steps():
    names = {os.path.basename(p) for p in glob.glob(os.path.join(FIXTURES, "*.html"))}
    for step in (
        "identity_source_tab", "actions_button", "change_identity_source_item",
        "external_idp_option", "wizard_next", "metadata_download", "provider_name_input",
        "accept_input", "confirm_change", "settings_nav", "generate_token", "show_token",
    ):
        assert {f"{step}.old.html", f"{step}.new.html"} <= names, step
    for path in glob.glob(os.path.join(FIXTURES, "*.html")):
        step = os.path.basename(path).split(".")[0]
        assert step in STEPS, path


async def _first_visible_id(page, sels):
    """Like browser.find_first_visible: the first selector with a visible match wins."""
    for s in sels:
        loc = page.locator(s)
        for i in range(await loc.count()):
            el = loc.nth(i)
            if await el.is_visible():
                return await el.evaluate("e => e.id || e.tagName")
    return None


@pytest.mark.parametrize("step,path", _fixtures())
def test_step_selectors_resolve_on_the_layout_fixture(step, path):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    html = open(path).read()
    expected = "target" if 'id="target"' in html else None

    async def run():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"chromium not available: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            got = await _first_visible_id(page, selectors_for(step))
            await browser.close()
            return got

    assert asyncio.run(run()) == expected


def test_provider_names_reexported_from_provisioning():
    from idc import provisioning

    assert provisioning.GENERATE_TOKEN_SELECTORS == selectors_for("generate_token")
    assert provisioning.PROVIDER_NAME_INPUT_SELECTORS == selectors_for("provider_name_input")
    assert provisioning.provider_link_selectors is selectors.provider_link_selectors
