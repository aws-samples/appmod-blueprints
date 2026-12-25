"""A re-run after a failure that came after the token check must not spend another token.

Pre-review r6 point 2: a run that failed at the Keycloak client, the SCIM export or the
users/federation check had saved its checked token (``"verified": true``), but a full
re-run (``task idc:configure``) read EXTERNAL at step 2b, reached step 9 and generated a
second SCIM token (IDC allows 2). Now step 2b resumes at step 11 with the saved token
when it still answers the SCIM endpoint, and only then.

The orchestrator runs against a fake browser: step 9 starts with an Escape key press on
the page, so the fake page's keyboard records whether step 9 was reached.
"""

import asyncio
import json
import sys
import types

import pytest

pytest.importorskip("tenacity")

try:
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw = types.ModuleType("playwright")
    _api = types.ModuleType("playwright.async_api")
    _api.async_playwright = None
    _pw.async_api = _api
    sys.modules["playwright"] = _pw
    sys.modules["playwright.async_api"] = _api

from idc import orchestrator  # noqa: E402
from idc.provisioning import DIRECTORY, EXTERNAL  # noqa: E402

DATA = {"endpoint": "https://scim.example.invalid/x/scim/v2", "token": "t"}
# What _run's instance and provider give (round 10: saved files are bound to them).
BINDING = orchestrator.cache_binding("us-west-2", "0000000000000000")


class Step9Reached(Exception):
    pass


class FakeKeyboard:
    async def press(self, key):
        raise Step9Reached(key)


class FakePage:
    url = "https://console.invalid/"
    keyboard = FakeKeyboard()

    def set_default_timeout(self, ms):
        pass


class FakeContext:
    async def new_page(self):
        return FakePage()

    async def storage_state(self, path=None):
        return {}


class FakeBrowser:
    async def new_context(self, **kw):
        return FakeContext()

    async def close(self):
        pass


class FakePlaywright:
    class chromium:
        @staticmethod
        async def launch(headless=True):
            return FakeBrowser()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _run(monkeypatch, tmp_path, saved, token_works=True, source=EXTERNAL, metadata_saved=True):
    """Run the browser path to its end or to step 9. Returns (result, calls)."""
    calls = []
    scim_file = tmp_path / "scim-data.json"
    if saved is not None:
        scim_file.write_text(saved if isinstance(saved, str) else json.dumps(saved))
    metadata = tmp_path / "aws-id.xml"
    if metadata_saved:
        metadata.write_text("<EntityDescriptor/>")
        orchestrator.bind_metadata(str(metadata), BINDING)

    async def anoop(*a, **kw):
        return None

    async def opened(page, url, keep_polling=()):
        return source, "Identity source"

    def verify(endpoint, token):
        calls.append(("verify", endpoint, token))
        if not token_works:
            raise RuntimeError("SCIM endpoint refused the token (HTTP 401)")
        return True

    async def evidence(*a, **kw):
        return []

    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(scim_file))
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(metadata))
    monkeypatch.setattr(orchestrator, "find_instance", lambda *a: None)
    monkeypatch.setattr(orchestrator, "ensure_playwright_browsers", lambda: None)
    monkeypatch.setattr(orchestrator, "async_playwright", FakePlaywright)
    monkeypatch.setattr(orchestrator, "get_console_signin_url", lambda url, region: url)
    for name in ("goto_with_retry", "wait_for_stable", "dismiss_overlays", "screenshot"):
        monkeypatch.setattr(orchestrator, name, anoop)
    monkeypatch.setattr(orchestrator, "save_failure_evidence", evidence)
    monkeypatch.setattr(orchestrator, "open_identity_source", opened)
    monkeypatch.setattr(orchestrator, "verify_scim_token", verify)
    monkeypatch.setattr(
        orchestrator, "create_keycloak_saml_client", lambda *a: calls.append(("client",))
    )
    monkeypatch.setattr(
        orchestrator, "export_and_verify", lambda *a: calls.append(("export", a[4]))
    )
    try:
        result = asyncio.run(
            orchestrator.configure_identity_center(
                "us-west-2", "kc", "0000000000000000", "pw", reuse_session=False
            )
        )
    except Step9Reached:
        result = "step 9"
    return result, calls


def test_a_checked_saved_token_resumes_at_the_keycloak_client(monkeypatch, tmp_path):
    result, calls = _run(monkeypatch, tmp_path, {**DATA, "binding": BINDING, "verified": True})
    assert result == DATA
    # checked again by API, then steps 11-13 with it; step 9 (Generate token) never runs
    assert calls == [("verify", DATA["endpoint"], "t"), ("client",), ("export", DATA)]


@pytest.mark.parametrize(
    "saved",
    [
        pytest.param(None, id="no-file"),
        pytest.param({**DATA, "verified": False}, id="unverified"),
        pytest.param(dict(DATA), id="no-verified-key"),
        pytest.param({**DATA, "verified": "true"}, id="verified-not-a-boolean"),
        pytest.param({"endpoint": "e", "verified": True}, id="no-token"),
        pytest.param("{not json", id="unreadable"),
        pytest.param("[]", id="not-an-object"),
    ],
)
def test_anything_but_a_checked_file_goes_on_to_generate_a_token(monkeypatch, tmp_path, saved):
    result, calls = _run(monkeypatch, tmp_path, saved)
    assert result == "step 9"
    assert not [c for c in calls if c[0] in ("client", "export")]


def test_a_saved_token_that_no_longer_works_goes_on_to_generate_one(monkeypatch, tmp_path):
    # deleted on the provider page, or from an earlier IdC instance
    result, calls = _run(
        monkeypatch, tmp_path, {**DATA, "binding": BINDING, "verified": True}, token_works=False
    )
    assert result == "step 9"
    assert calls == [("verify", DATA["endpoint"], "t")]


def test_a_fresh_install_never_reads_the_saved_token(monkeypatch, tmp_path):
    # Identity source still the directory: the wizard runs; a leftover file is not used.
    # The fake page has no wizard, so the run stops at its first click (step 3).
    async def no_click(*a, **kw):
        raise Step9Reached("step 3")

    monkeypatch.setattr(orchestrator, "click_first_visible", no_click)
    result, calls = _run(
        monkeypatch, tmp_path, {**DATA, "binding": BINDING, "verified": True}, source=DIRECTORY
    )
    assert result == "step 9" and calls == []


def test_resume_scim_data_reads_only_a_checked_file(tmp_path):
    path = tmp_path / "scim-data.json"
    path.write_text(json.dumps({**DATA, "binding": BINDING, "verified": True}))
    seen = []
    saw = lambda e, t: seen.append(t)  # noqa: E731
    assert orchestrator.resume_scim_data(BINDING, str(path), verify=saw) == DATA
    assert seen == ["t"]
    path.write_text(json.dumps({**DATA, "verified": False}))
    assert orchestrator.resume_scim_data(BINDING, str(path), verify=saw) is None
    assert seen == ["t"]  # an unverified file is not even checked: --scim-only owns it


def test_a_resumed_run_on_a_fresh_host_gets_the_metadata_before_the_client(monkeypatch, tmp_path):
    # Step 11 reads the AWS SAML metadata (the real finish_federation opens the file): a
    # resume on a fresh host must download it first, or the client step cannot read it.
    fetched = []

    async def download(page, path, *a, **kw):
        fetched.append(path)
        open(path, "w").write("<EntityDescriptor/>")

    monkeypatch.setattr(orchestrator, "download_retry_metadata", download)
    result, calls = _run(
        monkeypatch, tmp_path, {**DATA, "binding": BINDING, "verified": True}, metadata_saved=False
    )
    assert result == DATA
    assert fetched == [str(tmp_path / "aws-id.xml")] and ("client",) in calls


def test_a_metadata_file_that_is_not_saml_metadata_is_downloaded_again(monkeypatch, tmp_path):
    # Pre-review r8 Smaller 3: a wrong file left by an earlier version at the metadata
    # path is not kept until step 11 fails on it: the retry downloads the metadata again.
    fetched = []

    async def download(page, path, *a, **kw):
        fetched.append(path)
        open(path, "w").write("<EntityDescriptor/>")

    monkeypatch.setattr(orchestrator, "download_retry_metadata", download)
    (tmp_path / "aws-id.xml").write_text("<html>Partner-Downloads</html>")
    result, calls = _run(
        monkeypatch, tmp_path, {**DATA, "binding": BINDING, "verified": True}, metadata_saved=False
    )
    assert result == DATA
    assert fetched == [str(tmp_path / "aws-id.xml")] and ("client",) in calls



@pytest.mark.parametrize(
    "saved",
    [
        pytest.param({"endpoint": None, "token": "t"}, id="endpoint-null"),
        pytest.param({"endpoint": 123, "token": "t"}, id="endpoint-number"),
        pytest.param({"endpoint": DATA["endpoint"], "token": None}, id="token-null"),
        pytest.param({"endpoint": DATA["endpoint"], "token": ["t"]}, id="token-list"),
        pytest.param({"endpoint": "", "token": "t"}, id="endpoint-empty"),
    ],
)
def test_a_checked_file_with_a_non_string_value_gives_none_without_a_request(
    tmp_path, monkeypatch, saved
):
    # Pre-review r7 point 1: the real verify_scim_token raised AttributeError on a
    # non-string endpoint, so every re-run failed until the file was deleted.
    import requests

    def no_request(*a, **kw):
        raise AssertionError("no SCIM request for a malformed saved file")

    monkeypatch.setattr(requests, "get", no_request)
    path = tmp_path / "scim-data.json"
    path.write_text(json.dumps({**saved, "binding": BINDING, "verified": True}))
    assert orchestrator.resume_scim_data(BINDING, str(path)) is None
