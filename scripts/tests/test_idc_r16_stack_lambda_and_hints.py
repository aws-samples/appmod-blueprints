"""Round 16 (review 6508352943 on #1392).

1. The credentials refresh invoked the first KeycloakIDCIntegration function of the region,
   which can belong to another workshop. It now takes the physical ID of the selected
   workshop stack's function (list-stack-resources, as idc:configure), and stops when
   the choice is ambiguous: several root stacks with no WORKSHOP_STACK_NAME, or, with no
   stack, several functions of that name.
2. The --scim-only resume cites ``python3 scripts/configure_identity_center.py``: the script
   is not executable, so the bare path gives "Permission denied".
3. Every idc:configure message that gives the guarded retry, the final failure included,
   says to export IDC_CONFIGURE_SKIP=true in a fresh retry shell when the stack used it.
"""

import os
import subprocess
import sys

import pytest

pytest.importorskip("tenacity")
yaml = pytest.importorskip("yaml")

import test_idc_resume  # noqa: E402,F401  (installs the Playwright stub when needed)
from botocore.exceptions import ClientError  # noqa: E402
from idc import credentials, orchestrator  # noqa: E402
from test_idc_r13_lambda_pages_and_hints import _FakeLambda, _FakeSSM, _others  # noqa: E402

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TASKFILE = os.path.join(REPO, "workshop", "Taskfile.yaml")

OURS = "peeks-workshop-KeycloakIDCIntegrationFn-ours"
THEIRS = "peeks-workshop-other-KeycloakIDCIntegrationFn-theirs"
# Both workshops' functions in the region, the other one listed first.
REGION_FUNCTIONS = {None: {"Functions": _others("x", 10) + [{"FunctionName": THEIRS}]
                           + _others("y", 10) + [{"FunctionName": OURS}]}}


def _stack(name, parent=None, outputs=None):
    s = {"StackName": name, "StackId": f"id-{name}"}
    if parent:
        s["ParentId"] = parent
    if outputs:
        s["Outputs"] = outputs
    return s


def _res(logical, physical, kind="AWS::Lambda::Function"):
    return {"LogicalResourceId": logical, "PhysicalResourceId": physical, "ResourceType": kind}


class _FakeCFN:
    def __init__(self, stack_pages, resource_pages=None, error=None):
        self.stack_pages = stack_pages
        self.resource_pages = resource_pages or {}
        self.error = error
        self.tokens, self.resource_calls = [], []

    def describe_stacks(self, **kwargs):
        if self.error:
            raise self.error
        token = kwargs.get("NextToken")
        assert token not in self.tokens, f"page {token!r} requested twice"
        self.tokens.append(token)
        return self.stack_pages[token]

    def list_stack_resources(self, StackName, **kwargs):
        key = (StackName, kwargs.get("NextToken"))
        assert key not in self.resource_calls, f"page {key!r} requested twice"
        self.resource_calls.append(key)
        return self.resource_pages[key]


def _run(monkeypatch, tmp_path, cfn, functions=REGION_FUNCTIONS, pinned=None):
    lam = _FakeLambda(functions)
    clients = {"lambda": lam, "ssm": _FakeSSM(), "cloudformation": cfn}
    monkeypatch.setattr(credentials.boto3, "client", lambda name, **k: clients[name])
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    if pinned:
        monkeypatch.setenv("WORKSHOP_STACK_NAME", pinned)
    else:
        monkeypatch.delenv("WORKSHOP_STACK_NAME", raising=False)
    monkeypatch.delenv("RESOURCE_PREFIX", raising=False)
    credentials._refresh_credentials_via_lambda("us-west-2")
    return lam


# Decoys around the stack's own function: a non-Lambda resource and another Lambda.
DECOYS = [_res("KeycloakIDCIntegrationRole", "role-x", "AWS::IAM::Role"),
          _res("OtherFn", "peeks-workshop-OtherFn")]


# --- 1. the selected stack's function ------------------------------------------------


def test_refresh_invokes_the_stack_function_not_the_first_by_name(monkeypatch, tmp_path):
    # the only root stack of the prefix; a nested stack and another prefix's are no candidates
    cfn = _FakeCFN(
        {None: {"Stacks": [_stack("xpeeks-workshop"), _stack("peeks-workshop"),
                           _stack("peeks-workshop-Nested", parent="id-peeks-workshop")]}},
        {("peeks-workshop", None): {"StackResourceSummaries":
                                    DECOYS + [_res("KeycloakIDCIntegrationFnABC", OURS)] + DECOYS}},
    )
    lam = _run(monkeypatch, tmp_path, cfn)
    assert lam.invoked == [OURS]
    assert lam.markers == []  # no by-name lookup when the stack has the function


def test_refresh_finds_the_stack_function_on_a_later_resources_page(monkeypatch, tmp_path):
    cfn = _FakeCFN(
        {None: {"Stacks": [_stack("peeks-workshop")]}},
        {("peeks-workshop", None): {"StackResourceSummaries": DECOYS * 50, "NextToken": "r1"},
         ("peeks-workshop", "r1"): {"StackResourceSummaries":
                                    DECOYS * 10 + [_res("KeycloakIDCIntegrationFnABC", OURS)]
                                    + DECOYS * 10}},
    )
    lam = _run(monkeypatch, tmp_path, cfn)
    assert cfn.resource_calls == [("peeks-workshop", None), ("peeks-workshop", "r1")]
    assert lam.invoked == [OURS]


def test_refresh_takes_the_pinned_root_stack_on_a_later_stacks_page(monkeypatch, tmp_path):
    # page 1: a nested stack and another prefix's stack, neither a candidate
    cfn = _FakeCFN(
        {None: {"Stacks": [_stack("peeks-workshop-Nested", parent="id-peeks-workshop"),
                           _stack("xpeeks-workshop"), _stack("unrelated")],
                "NextToken": "s1"},
         "s1": {"Stacks": [_stack("unrelated-2"), _stack("peeks-workshop-other"),
                           _stack("peeks-workshop"), _stack("unrelated-3")]}},
        {("peeks-workshop", None): {"StackResourceSummaries":
                                    [_res("KeycloakIDCIntegrationFnABC", OURS)]}},
    )
    lam = _run(monkeypatch, tmp_path, cfn, pinned="peeks-workshop")
    assert cfn.tokens == [None, "s1"]
    assert lam.invoked == [OURS]


def test_refresh_uses_the_legacy_output_when_the_stack_has_no_such_resource(monkeypatch, tmp_path):
    out = [{"OutputKey": "Other", "OutputValue": "x"},
           {"OutputKey": "KeycloakIDCCredentialsLambdaArn", "OutputValue": OURS}]
    cfn = _FakeCFN(
        {None: {"Stacks": [_stack("peeks-workshop", outputs=out)]}},
        {("peeks-workshop", None): {"StackResourceSummaries": DECOYS}},
    )
    lam = _run(monkeypatch, tmp_path, cfn)
    assert lam.invoked == [OURS]


# --- 1. ambiguity stops the run ----------------------------------------------------------


def test_refresh_stops_on_several_workshop_stacks_without_a_pin(monkeypatch, tmp_path):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")], "NextToken": "s1"},
                    "s1": {"Stacks": [_stack("unrelated"), _stack("peeks-workshop-other")]}})
    with pytest.raises(RuntimeError, match="Several peeks-workshop stacks") as e:
        _run(monkeypatch, tmp_path, cfn)
    assert "WORKSHOP_STACK_NAME" in str(e.value)
    assert cfn.resource_calls == []


def test_refresh_stops_when_the_pin_is_not_a_root_stack(monkeypatch, tmp_path):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop"),
                                      _stack("peeks-workshop-N", parent="id-peeks-workshop")]}})
    with pytest.raises(RuntimeError, match="is not a peeks-workshop root stack"):
        _run(monkeypatch, tmp_path, cfn, pinned="peeks-workshop-N")


def test_refresh_stops_on_two_functions_by_name_without_a_stack(monkeypatch, tmp_path):
    # the second match sits mid-page on page 2
    functions = {None: {"Functions": _others("a", 20) + [{"FunctionName": THEIRS}]
                        + _others("b", 29), "NextMarker": "m1"},
                 "m1": {"Functions": _others("c", 25) + [{"FunctionName": OURS}]
                        + _others("d", 5)}}
    cfn = _FakeCFN({None: {"Stacks": [_stack("unrelated")]}})
    with pytest.raises(RuntimeError, match="Several KeycloakIDCIntegration functions") as e:
        _run(monkeypatch, tmp_path, cfn, functions=functions)
    assert THEIRS in str(e.value) and OURS in str(e.value)


def test_refresh_stops_on_two_integration_functions_in_the_stack(monkeypatch, tmp_path):
    cfn = _FakeCFN(
        {None: {"Stacks": [_stack("peeks-workshop")]}},
        {("peeks-workshop", None): {"StackResourceSummaries":
                                    [_res("KeycloakIDCIntegrationFnA", OURS)] + DECOYS,
                                    "NextToken": "r1"},
         ("peeks-workshop", "r1"): {"StackResourceSummaries":
                                    DECOYS + [_res("KeycloakIDCIntegrationFnB", THEIRS)]}},
    )
    with pytest.raises(RuntimeError, match="several KeycloakIDCIntegration functions"):
        _run(monkeypatch, tmp_path, cfn)


def test_refresh_by_name_finds_the_only_match_on_page_two(monkeypatch, tmp_path):
    functions = {None: {"Functions": _others("a", 50), "NextMarker": "m1"},
                 "m1": {"Functions": _others("b", 25) + [{"FunctionName": OURS}]
                        + _others("c", 24)}}
    cfn = _FakeCFN({None: {"Stacks": []}})
    lam = _run(monkeypatch, tmp_path, cfn, functions=functions)
    assert lam.markers == [None, "m1"]
    assert lam.invoked == [OURS]


def test_refresh_stops_when_the_stack_lookup_is_denied(monkeypatch, tmp_path):
    # Round 20: an inconclusive stack lookup never falls back by name, pin or not.
    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DescribeStacks")
    functions = {None: {"Functions": _others("a", 5) + [{"FunctionName": OURS}]}}
    with pytest.raises(RuntimeError, match="the peeks-workshop stack could not be checked"):
        _run(monkeypatch, tmp_path, _FakeCFN({}, error=denied), functions=functions)


# --- 2. the --scim-only resume command runs as cited ----------------------------------

CITED_CLI = "python3 scripts/configure_identity_center.py"


def test_scim_only_resume_cites_python3_and_the_cited_command_runs():
    hint = orchestrator.saved_token_hint("/tmp/scim-data.json")
    assert f"from the repository root, {CITED_CLI} with" in hint, hint
    # Every cite of the script in the hint goes through python3.
    assert hint.count("scripts/configure_identity_center.py") == hint.count(CITED_CLI)
    # The command as cited, from the repository root (the script is not executable).
    res = subprocess.run(CITED_CLI.split() + ["--help"], cwd=REPO, capture_output=True,
                         text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert "--scim-only" in res.stdout


def test_no_idc_message_cites_the_script_without_an_interpreter():
    idc_dir = os.path.join(REPO, "scripts", "idc")
    bad = []
    for f in sorted(os.listdir(idc_dir)):
        if not f.endswith(".py"):
            continue
        for i, line in enumerate(open(os.path.join(idc_dir, f)), 1):
            if line.strip().startswith("#"):
                continue
            if "scripts/configure_identity_center.py" in line.replace(CITED_CLI, ""):
                bad.append(f"{f}:{i}: {line.strip()}")
    assert not bad, "\n".join(bad)


# --- 3. every guarded retry of idc:configure carries the export advice ----------------

GUARDED = '[ "${IDC_CONFIGURE_SKIP:-false}" = "true" ] || task --force idc:configure'
EXPORT_ADVICE = ("If the stack was installed with IDC_CONFIGURE_SKIP=true, run export "
                 "IDC_CONFIGURE_SKIP=true in this shell first.")


def test_every_idc_configure_retry_message_says_to_export_the_skip_knob():
    cmds = yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]["cmds"]
    lines = [line for c in cmds if isinstance(c, str) for line in c.splitlines()
             if GUARDED in line and not line.strip().startswith("#")]
    assert len(lines) == 5, len(lines)  # the five retry messages of idc:configure
    missing = [line.strip()[:100] for line in lines if EXPORT_ADVICE not in line]
    assert not missing, "\n".join(missing)


def test_the_final_failure_message_says_to_export_the_skip_knob():
    with open(TASKFILE, encoding="utf-8") as f:
        (line,) = [x for x in f if "IDC configuration failed. Federation is NOT active" in x]
    assert EXPORT_ADVICE in line
    assert GUARDED in line
