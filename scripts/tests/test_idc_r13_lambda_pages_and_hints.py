"""Round 13 (pre-review of 6165e00eb).

C1. The credentials refresh read only the first ListFunctions page (50 functions), so in
    a busier account the KeycloakIDCIntegration function on a later page was called
    absent. ``_refresh_credentials_via_lambda`` now follows NextMarker.
N1. --scim-only with no saved file raised a bare ``[Errno 2]``: it now says the file is
    missing and gives the guarded retry.
N2. --keycloak-client-only with no metadata said "no instance binding"; it now says missing.
N3. The saved-token hint says to run the script from the repository root.
N4. The retry hint says to export IDC_CONFIGURE_SKIP=true in the retry shell when the
    stack was installed with it, since the guarded command reads it from that shell.

Round 14 (pre-review of 50d554c58): the page-two target now sits mid-page behind
non-matching functions, and the "absent" case has full pages, so a loop that reads only
part of each page fails. The two Taskfile skip messages (Keycloak unreachable, SAML
descriptor missing) carry the same export advice as N4.

Round 15 (pre-review of 2bd060eef): DescribeParameters follows NextToken, since a page
can come back empty with a token; the ListFunctions tests pin the end condition (a
target on page 3, an "absent" case whose last page is non-empty with no NextMarker);
the two other Taskfile messages giving the guarded command carry the export advice.
"""

import asyncio
import io
import json
import os

import pytest

pytest.importorskip("tenacity")

import test_idc_resume as resume  # noqa: E402  (installs the Playwright stub when needed)
from idc import credentials, orchestrator, provisioning  # noqa: E402

BINDING = resume.BINDING
WANTED = "0000000000000000"
TARGET = "stack-KeycloakIDCIntegration-abc"


# --- C1. ListFunctions pagination ----------------------------------------------------


class _FakeLambda:
    def __init__(self, pages):
        self.pages = pages
        self.markers = []
        self.invoked = []

    def list_functions(self, **kwargs):
        marker = kwargs.get("Marker")
        # a loop that never passes the marker on would ask for the same page forever
        assert marker not in self.markers, f"page {marker!r} requested twice"
        self.markers.append(marker)
        return self.pages[marker]

    def invoke(self, FunctionName, Payload):
        self.invoked.append(FunctionName)
        # the direct result names the parameter it was given (round 23 checks it)
        name = json.loads(Payload)["ParameterPrefix"]
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps({"ParameterName": name}).encode())}


PARAM = {"Description": "role arn:aws:iam::111122223333:role/r"}


class _FakeSSM:
    def __init__(self, pages=None):
        # default: the parameter on the first page
        self.pages = pages or {None: {"Parameters": [PARAM]}}
        self.tokens = []

    def describe_parameters(self, **kwargs):
        token = kwargs.get("NextToken")
        assert token not in self.tokens, f"page {token!r} requested twice"
        self.tokens.append(token)
        return self.pages[token]

    def get_parameter(self, **kwargs):
        return {"Parameter": {"Value": json.dumps({"AccessKeyId": "AKIDEXAMPLE"})}}


class _NoStacks:
    """No workshop stack: the refresh falls back to the function name (round 16)."""

    def describe_stacks(self, **kwargs):
        return {"Stacks": []}


def _run_refresh(monkeypatch, tmp_path, pages, ssm=None):
    lam = _FakeLambda(pages)
    clients = {"lambda": lam, "ssm": ssm or _FakeSSM(), "cloudformation": _NoStacks()}
    monkeypatch.delenv("WORKSHOP_STACK_NAME", raising=False)
    monkeypatch.setattr(credentials.boto3, "client", lambda name, **k: clients[name])
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    credentials._refresh_credentials_via_lambda("us-west-2")
    return lam


def _others(prefix, n):
    return [{"FunctionName": f"{prefix}-{i}"} for i in range(n)]


def test_refresh_finds_the_integration_function_on_page_two(monkeypatch, tmp_path):
    # mid-page, behind 25 non-matching functions: a loop reading only the head of a page fails
    second = _others("later", 25) + [{"FunctionName": TARGET}] + _others("tail", 24)
    pages = {
        None: {"Functions": _others("other", 50), "NextMarker": "m1"},
        "m1": {"Functions": second},
    }
    lam = _run_refresh(monkeypatch, tmp_path, pages)
    assert lam.markers == [None, "m1"]
    assert lam.invoked == [TARGET]


def test_refresh_by_name_reads_every_page_to_rule_out_a_second_match(monkeypatch, tmp_path):
    # round 16: the by-name fallback refuses two matches, so it reads to the last page
    pages = {
        None: {"Functions": [{"FunctionName": TARGET}], "NextMarker": "m1"},
        "m1": {"Functions": [{"FunctionName": "not-a-match"}]},
    }
    lam = _run_refresh(monkeypatch, tmp_path, pages)
    assert lam.markers == [None, "m1"]
    assert lam.invoked == [TARGET]


def test_refresh_reads_every_page_before_saying_not_found(monkeypatch, tmp_path):
    pages = {
        None: {"Functions": _others("a", 50), "NextMarker": "m1"},
        "m1": {"Functions": _others("b", 50), "NextMarker": "m2"},
        "m2": {"Functions": []},
    }
    with pytest.raises(RuntimeError, match="not found"):
        _run_refresh(monkeypatch, tmp_path, pages)


def test_refresh_finds_the_integration_function_mid_page_one(monkeypatch, tmp_path):
    first = _others("other", 25) + [{"FunctionName": TARGET}] + _others("tail", 24)
    pages = {
        None: {"Functions": first, "NextMarker": "m1"},
        "m1": {"Functions": [{"FunctionName": "not-a-match"}]},
    }
    lam = _run_refresh(monkeypatch, tmp_path, pages)
    assert lam.markers == [None, "m1"]
    assert lam.invoked == [TARGET]


# --- r15 C2. ListFunctions end condition --------------------------------------------


def test_refresh_finds_the_integration_function_on_page_three(monkeypatch, tmp_path):
    third = _others("late", 10) + [{"FunctionName": TARGET}]
    pages = {
        None: {"Functions": _others("a", 50), "NextMarker": "m1"},
        "m1": {"Functions": _others("b", 50), "NextMarker": "m2"},
        "m2": {"Functions": third},
    }
    lam = _run_refresh(monkeypatch, tmp_path, pages)
    assert lam.markers == [None, "m1", "m2"]
    assert lam.invoked == [TARGET]


def test_refresh_not_found_when_the_last_page_is_full_and_has_no_marker(monkeypatch, tmp_path):
    # on a real account the last page is non-empty and simply has no NextMarker
    pages = {
        None: {"Functions": _others("a", 50), "NextMarker": "m1"},
        "m1": {"Functions": _others("b", 30)},
    }
    with pytest.raises(RuntimeError, match="not found"):
        _run_refresh(monkeypatch, tmp_path, pages)


# --- r15 C1. DescribeParameters pagination -------------------------------------------

LAMBDA_PAGES = {None: {"Functions": [{"FunctionName": TARGET}]}}


def test_refresh_follows_describe_parameters_next_token(monkeypatch, tmp_path):
    ssm = _FakeSSM({
        None: {"Parameters": [], "NextToken": "t1"},
        "t1": {"Parameters": [PARAM]},
    })
    lam = _run_refresh(monkeypatch, tmp_path, LAMBDA_PAGES, ssm=ssm)
    assert ssm.tokens == [None, "t1"]
    assert lam.invoked == [TARGET]


def test_refresh_stops_describe_parameters_at_the_first_match(monkeypatch, tmp_path):
    ssm = _FakeSSM({
        None: {"Parameters": [], "NextToken": "t1"},
        "t1": {"Parameters": [PARAM], "NextToken": "t2"},
        "t2": {"Parameters": [{"Description": "never read"}]},
    })
    _run_refresh(monkeypatch, tmp_path, LAMBDA_PAGES, ssm=ssm)
    assert ssm.tokens == [None, "t1"]


def test_refresh_reads_every_describe_parameters_page_before_giving_up(monkeypatch, tmp_path):
    ssm = _FakeSSM({
        None: {"Parameters": [], "NextToken": "t1"},
        "t1": {"Parameters": [], "NextToken": "t2"},
        "t2": {"Parameters": []},
    })
    with pytest.raises(RuntimeError, match="Could not determine RoleArn"):
        _run_refresh(monkeypatch, tmp_path, LAMBDA_PAGES, ssm=ssm)
    assert ssm.tokens == [None, "t1", "t2"]


# --- N1. --scim-only with no file ------------------------------------------------------


def test_scim_only_without_a_saved_file_says_missing_and_gives_the_retry(tmp_path):
    out = tmp_path / "scim-data.json"  # never written
    with pytest.raises(RuntimeError) as e:
        orchestrator.load_scim_data(str(out), verify=lambda *a: None, binding=BINDING)
    msg = str(e.value)
    assert "is missing" in msg
    assert "Errno" not in msg
    assert provisioning.GUARDED_IDC_RETRY in msg
    assert "without --scim-only or --keycloak-client-only" in msg


# --- N2. --keycloak-client-only with no metadata ---------------------------------------


def test_keycloak_client_only_without_metadata_says_missing(monkeypatch, tmp_path):
    metadata = tmp_path / "aws-id.xml"  # never written
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(metadata))
    monkeypatch.setattr(orchestrator, "create_keycloak_saml_client",
                        lambda *a: pytest.fail("client created without metadata"))
    with pytest.raises(RuntimeError) as e:
        asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", WANTED, "pw", keycloak_client_only=True))
    msg = str(e.value)
    assert "is missing" in msg
    assert "no instance binding" not in msg
    assert provisioning.GUARDED_IDC_RETRY in msg


# --- N3. repository root ----------------------------------------------------------------


def test_saved_token_hint_says_run_from_the_repository_root():
    hint = orchestrator.saved_token_hint("/tmp/scim-data.json")
    assert "from the repository root, python3 scripts/configure_identity_center.py" in hint


# --- N4. re-export the skip knob in the retry shell ------------------------------------


def test_retry_hint_says_to_export_the_skip_knob_in_the_retry_shell():
    assert "export IDC_CONFIGURE_SKIP=true" in provisioning.IDC_RETRY_HINT
    assert "retry shell" in provisioning.IDC_RETRY_HINT


# --- r14 N-b. the Taskfile skip messages carry the same export advice ------------------

TASKFILE = os.path.join(os.path.dirname(__file__), "..", "..", "workshop", "Taskfile.yaml")
EXPORT_ADVICE = ("If the stack was installed with IDC_CONFIGURE_SKIP=true, run export "
                 "IDC_CONFIGURE_SKIP=true in this shell first.")


@pytest.mark.parametrize("message", [
    "IDC skipped: Keycloak not reachable (HTTP %s)",
    "IDC skipped: Keycloak platform SAML descriptor not available after 5min",
    "Once Keycloak is up, run from the workshop directory",
    "Fix: set `domain` in config.local.yaml, then run from the workshop directory",
])
def test_taskfile_skip_message_says_to_export_the_skip_knob(message):
    with open(TASKFILE, encoding="utf-8") as f:
        lines = [line for line in f if message in line]
    assert len(lines) == 1, message
    assert EXPORT_ADVICE in lines[0]
    assert 'task --force idc:configure' in lines[0]
