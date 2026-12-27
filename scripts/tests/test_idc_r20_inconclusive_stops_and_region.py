"""Round 20 (review of 05789f976 on #1392).

1. The Python refresh fell back to the function name after an inconclusive stack lookup
   when WORKSHOP_STACK_NAME was not set: a failed DescribeStacks, a failed
   ListStackResources of the selected stack without the legacy output, or a selected stack
   with neither a physical ID for the function nor the output. The function found by name
   may be another workshop's. Each case now stops and invokes nothing. The name is used only
   when the stack lookup succeeded and found no root stack.
2. In idc:configure, a pin that did not resolve to its stack's own Lambda reached the
   instance-profile fallback, which writes the IDE profile's credentials into the workshop's
   credentials parameter. It now stops before that fallback, records FAILED in the status
   file, and honours IDC_STRICT: true exits 1, false exits 0 and the later steps of the task
   do nothing, so a local `task install` goes on.
3. The refresh created its CloudFormation, Lambda and SSM clients in the SDK's default
   region. They now use the workshop region (--region).
"""

import ast
import json
import os
import shutil
import subprocess
import sys

import pytest

pytest.importorskip("tenacity")
yaml = pytest.importorskip("yaml")
pytest.importorskip("jmespath")

import test_idc_resume  # noqa: E402,F401  (installs the Playwright stub when needed)
from botocore.exceptions import ClientError, EndpointConnectionError  # noqa: E402
from idc import credentials  # noqa: E402
from test_idc_r13_lambda_pages_and_hints import _FakeLambda, _FakeSSM  # noqa: E402
from test_idc_r16_stack_lambda_and_hints import (  # noqa: E402
    OURS, THEIRS, TASKFILE, _FakeCFN, _res, _stack)
from test_idc_r17_pin_prefix_parity import (  # noqa: E402
    FAKE_AWS, FN, TASK, _lookup_script, in_test_dir)

ONLY_THEIRS = {None: {"Functions": [{"FunctionName": THEIRS}]}}


def _denied(op):
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, op)


class _PagedThenDenied(_FakeCFN):
    """DescribeStacks: page 1 holds a stack, page 2 fails."""

    def describe_stacks(self, **kwargs):
        if kwargs.get("NextToken") == "t2":
            raise _denied("DescribeStacks")
        return {"Stacks": [_stack("peeks-workshop-a", parent="p")], "NextToken": "t2"}


class _DeniedListing(_FakeCFN):
    def list_stack_resources(self, StackName, **kwargs):
        raise _denied("ListStackResources")


def _clients(monkeypatch, tmp_path, cfn, functions=ONLY_THEIRS, pinned=None):
    lam = _FakeLambda(functions)
    made = []
    clients = {"lambda": lam, "ssm": _FakeSSM(), "cloudformation": cfn}

    def client(name, **kwargs):
        made.append((name, kwargs.get("region_name")))
        return clients[name]

    monkeypatch.setattr(credentials.boto3, "client", client)
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    if pinned:
        monkeypatch.setenv("WORKSHOP_STACK_NAME", pinned)
    else:
        monkeypatch.delenv("WORKSHOP_STACK_NAME", raising=False)
    monkeypatch.delenv("RESOURCE_PREFIX", raising=False)
    return lam, made


# --- 1. Python: no fallback by name after an inconclusive lookup ------------------------

INCONCLUSIVE = {
    "describe-denied": lambda: _FakeCFN({}, error=_denied("DescribeStacks")),
    "describe-unreachable": lambda: _FakeCFN({}, error=EndpointConnectionError(
        endpoint_url="https://cloudformation.example")),
    "describe-page2-denied": lambda: _PagedThenDenied({}),
    "listing-denied-no-output": lambda: _DeniedListing(
        {None: {"Stacks": [_stack("peeks-workshop")]}}),
    "no-function": lambda: _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                                    {("peeks-workshop", None): {"StackResourceSummaries": [
                                        _res("OtherFn", "x")]}}),
    "function-without-physical-id": lambda: _FakeCFN(
        {None: {"Stacks": [_stack("peeks-workshop")]}},
        {("peeks-workshop", None): {"StackResourceSummaries": [
            {"LogicalResourceId": "KeycloakIDCIntegrationFnABC",
             "ResourceType": "AWS::Lambda::Function"}]}}),
}


@pytest.mark.parametrize("case,pinned", [(c, p) for c in sorted(INCONCLUSIVE)
                                         for p in (None, "peeks-workshop")])
def test_inconclusive_lookup_stops_and_lists_no_function(monkeypatch, tmp_path, case, pinned):
    lam, _ = _clients(monkeypatch, tmp_path, INCONCLUSIVE[case](), pinned=pinned)
    with pytest.raises(RuntimeError, match="nothing was invoked"):
        credentials._refresh_credentials_via_lambda("us-west-2")
    assert lam.markers == [] and lam.invoked == []
    assert not (tmp_path / "c.json").exists()


def test_no_root_stack_without_pin_still_takes_the_one_function_by_name(monkeypatch, tmp_path):
    lam, _ = _clients(monkeypatch, tmp_path, _FakeCFN({None: {"Stacks": []}}))
    credentials._refresh_credentials_via_lambda("us-west-2")
    assert lam.invoked == [THEIRS]


def test_function_without_physical_id_uses_the_legacy_output(monkeypatch, tmp_path):
    out = [{"OutputKey": "KeycloakIDCCredentialsLambdaArn", "OutputValue": OURS}]
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop", outputs=out)]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": [
                       {"LogicalResourceId": "KeycloakIDCIntegrationFnABC",
                        "ResourceType": "AWS::Lambda::Function"}]}})
    lam, _ = _clients(monkeypatch, tmp_path, cfn)
    credentials._refresh_credentials_via_lambda("us-west-2")
    assert lam.invoked == [OURS] and lam.markers == []


def test_stop_messages_do_not_promise_a_lookup_by_name():
    src = open(credentials.__file__).read()
    assert "unset WORKSHOP_STACK_NAME to look the Lambda up by name" not in src
    assert "falling back to the function name" not in src


# --- 3. the refresh uses the workshop region -------------------------------------------


@pytest.mark.parametrize("region", ["us-east-1", "eu-west-1"])
def test_refresh_clients_use_the_given_region(monkeypatch, tmp_path, region):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": FN}})
    lam, made = _clients(monkeypatch, tmp_path, cfn)
    credentials._refresh_credentials_via_lambda(region)
    assert lam.invoked == [OURS]
    assert sorted(made) == [("cloudformation", region), ("lambda", region), ("ssm", region)]


def test_refresh_without_a_region_creates_no_client(monkeypatch, tmp_path):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}})
    lam, made = _clients(monkeypatch, tmp_path, cfn)
    with pytest.raises(RuntimeError, match="no region"):
        credentials._refresh_credentials_via_lambda("")
    assert made == [] and lam.invoked == []


def test_sign_in_url_refreshes_in_the_given_region(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))

    def refresh(region):
        seen.append(region)
        (tmp_path / "c.json").write_text(json.dumps(
            {"AccessKeyId": "AKIDEXAMPLE", "SecretAccessKey": "s", "SessionToken": "t"}))

    monkeypatch.setattr(credentials, "_refresh_credentials_via_lambda", refresh)
    monkeypatch.setattr(credentials, "_fetch_signin_token", lambda params: "TOKEN")
    url = credentials.get_console_signin_url("https://x.example/", "ap-south-1")
    assert seen == ["ap-south-1"] and "SigninToken=TOKEN" in url


def test_orchestrator_passes_the_workshop_region_to_the_sign_in():
    """Round 23: the refresh runs in the workshop region, not Identity Center's."""
    from idc import orchestrator

    tree = ast.parse(open(orchestrator.__file__).read())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "get_console_signin_url"]
    assert calls and all(len(c.args) == 2 and getattr(c.args[1], "id", None) == "workshop_region"
                         for c in calls), [ast.dump(c) for c in calls]


# --- 2. idc:configure under go-task: an unresolved pin never writes the parameter -------

# python3 runs as usual except pip and playwright installs, which are only logged.
FAKE_PY = """#!/bin/sh
case "$1 $2" in
  "-m pip"|"-m playwright") echo "python3 $*" >> "$FAKE_AWS_LOG"; exit 0 ;;
esac
exec {python} "$@"
"""
# IMDS answers with credentials, so a run that reaches the instance-profile fallback writes
# them with ssm put-parameter (which the fake aws logs, then refuses).
FAKE_CURL = """#!/bin/sh
echo "curl $*" >> "$FAKE_AWS_LOG"
echo '{"AccessKeyId":"AKIDEXAMPLE","SecretAccessKey":"s","Token":"t","Expiration":"e"}'
"""


def _idc_cmds(tmp_path):
    """idc:configure without its Keycloak wait (the first command), as in the workshop, with
    its /tmp/ paths under tmp_path."""
    task = yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]
    return in_test_dir(task["cmds"][1:], tmp_path)


@pytest.fixture
def workshop(tmp_path):
    if not (TASK and shutil.which("jq")):
        pytest.skip("needs go-task and jq on PATH")
    ws = tmp_path / "ws"
    ws.mkdir()
    taskfile = {
        "version": "3", "silent": True, "set": ["errexit", "nounset", "pipefail"],
        "vars": {"AWS_REGION": "us-west-2", "IDC_REGION": "us-west-2", "RESOURCE_PREFIX": "peeks",
                 "KEYCLOAK_DNS": "kc.example", "IDC_INSTANCE_ID": "0000000000000000",
                 "REPO": str(tmp_path / "repo"), "GIT_USERNAME": "user1",
                 "IDC_ADMIN_GROUP_ID": "g"},
        "tasks": {
            "install": {"cmds": [{"task": "post-install"}, "echo AFTER-POST-INSTALL"]},
            "post-install": {"cmds": [{"task": "idc:configure", "vars": {
                "IDC_STRICT": '{{.IDC_STRICT | default "false"}}'}}]},
            "idc:configure": {"cmds": _idc_cmds(tmp_path)},
        },
    }
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(taskfile, sort_keys=False))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("aws", FAKE_AWS.format(python=sys.executable)),
                       ("python3", FAKE_PY.format(python=sys.executable)),
                       ("curl", FAKE_CURL),
                       ("yum", '#!/bin/sh\necho "yum $*" >> "$FAKE_AWS_LOG"\n'),
                       ("sudo", '#!/bin/sh\n"$@"\n')):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    log, fixture, status = tmp_path / "aws.log", tmp_path / "fixture.json", tmp_path / "status"

    def run(fx, pin, task="install", args=()):
        fixture.write_text(json.dumps(fx))
        log.write_text("")
        status.unlink(missing_ok=True)
        env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"),  # go-task cache too
                   PATH=f"{bindir}:{os.environ['PATH']}", FAKE_AWS_LOG=str(log),
                   FAKE_AWS_FIXTURE=str(fixture), IDC_STATUS_FILE=str(status))
        env.pop("IDC_CONSOLE_ROLE_ARN", None)
        env["WORKSHOP_STACK_NAME"] = pin
        res = subprocess.run([TASK, task, *args], cwd=ws, env=env, capture_output=True,
                             text=True, timeout=120)
        st = status.read_text() if status.exists() else ""
        return res.returncode, res.stdout + res.stderr, log.read_text(), st
    return run


ROOT = _stack("peeks-workshop")
UNRESOLVED = {
    "no-function": {"stacks": [ROOT], "resources": {"peeks-workshop": [_res("OtherFn", "x")]}},
    "denied-listing": {"stacks": [ROOT], "fail": ["cloudformation list-stack-resources"]},
    "not-a-root-stack": {"stacks": [_stack("peeks-workshop-other")]},
    "describe-failed": {"fail": ["cloudformation describe-stacks"]},
}
NEVER = ("ssm put-parameter", "curl ", "ssm get-parameter", "ssm delete-parameter",
         "lambda list-functions", "lambda invoke", "sso-admin", "identitystore",
         "python3 -m pip", "python3 -m playwright", "yum ")
# The progress lines of the skipped steps.
NEVER_SAID = ("Installing Playwright", "Running IDC", "Syncing admin group members")


def _assert_nothing_written(log, out=""):
    for call in NEVER:
        assert call not in log, (call, log)
    for line in NEVER_SAID:
        assert line not in out, (line, out)


@pytest.mark.parametrize("case", sorted(UNRESOLVED))
def test_install_records_the_failure_and_goes_on(workshop, case):
    rc, out, log, status = workshop(UNRESOLVED[case], pin="peeks-workshop")
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    assert status.startswith("FAILED "), (status, out)
    assert "/peeks/keycloak-idc-integration-credentials was not written" in out, out
    _assert_nothing_written(log, out)


@pytest.mark.parametrize("case", sorted(UNRESOLVED))
@pytest.mark.parametrize("how", ["standalone", "install-strict"])
def test_strict_run_records_the_failure_and_exits_1(workshop, case, how):
    task, args = ("idc:configure", ()) if how == "standalone" else ("install", ("IDC_STRICT=true",))
    rc, out, log, status = workshop(UNRESOLVED[case], pin="peeks-workshop", task=task, args=args)
    assert rc != 0 and "AFTER-POST-INSTALL" not in out, out
    assert status.startswith("FAILED "), (status, out)
    _assert_nothing_written(log, out)


@pytest.fixture
def lookup(tmp_path):
    """The lookup command alone, with a status file in tmp_path."""
    if not (TASK and shutil.which("jq")):
        pytest.skip("needs go-task and jq on PATH")
    ws = tmp_path / "ws"
    ws.mkdir()
    doc = {"version": "3", "silent": True, "set": ["errexit", "nounset", "pipefail"],
           "vars": {"AWS_REGION": "us-west-2", "RESOURCE_PREFIX": "peeks"},
           "tasks": {"lookup": {"cmds": [_lookup_script(tmp_path)]}}}
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "aws").write_text(FAKE_AWS.format(python=sys.executable))
    (bindir / "aws").chmod(0o755)
    status = tmp_path / "status"

    def run(fx, pin=None, args=()):
        (tmp_path / "fx.json").write_text(json.dumps(fx))
        (tmp_path / "aws.log").write_text("")
        env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"),  # go-task cache too
                   PATH=f"{bindir}:{os.environ['PATH']}",
                   FAKE_AWS_LOG=str(tmp_path / "aws.log"),
                   FAKE_AWS_FIXTURE=str(tmp_path / "fx.json"), IDC_STATUS_FILE=str(status))
        env.pop("WORKSHOP_STACK_NAME", None)
        if pin:
            env["WORKSHOP_STACK_NAME"] = pin
        res = subprocess.run([TASK, "lookup", *args], cwd=ws, env=env, capture_output=True,
                             text=True, timeout=120)
        return res.returncode, res.stdout + res.stderr, status
    return run


def test_a_stale_stop_marker_does_not_stop_the_next_run(lookup, tmp_path):
    # Round 23: a run's marker carries its go-task pid, so a marker left by another run (the
    # pre-r23 name here) is neither read nor removed; the run's own is removed when it ends.
    marker = tmp_path / "status.stopped"
    marker.write_text("")
    rc, out, _ = lookup({"stacks": [ROOT], "resources": {"peeks-workshop": FN}},
                        pin="peeks-workshop")
    assert rc == 0 and f"LAMBDA={OURS}" in out, out
    assert sorted(p.name for p in tmp_path.glob("status.stopped*")) == ["status.stopped"]


def test_without_a_pin_the_taskfile_keeps_mains_first_match(lookup, tmp_path):
    rc, out, status = lookup({"stacks": [ROOT], "resources": {"peeks-workshop": []},
                              "functions": [{"FunctionName": THEIRS,
                                             "FunctionArn": f"arn:{THEIRS}"}]})
    assert rc == 0 and f"LAMBDA=arn:{THEIRS}" in out, out
    assert not status.exists() and not (tmp_path / "status.stopped").exists()
