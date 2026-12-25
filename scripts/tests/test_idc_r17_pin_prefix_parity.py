"""Round 17 (pre-review of round 16 on #1392).

1. With WORKSHOP_STACK_NAME set, a failed stack lookup (denied, expired or missing
   credentials) made the Python refresh fall back by name and invoke another stack's
   Lambda. It now stops, naming the pin, and invokes nothing. A failed resource listing
   still tries the stack's KeycloakIDCCredentialsLambdaArn output.
2. idc:configure resolves the stack with the config's resourcePrefix, but did not pass it to
   configure_identity_center.py, which read RESOURCE_PREFIX from the environment (default
   "peeks"). The call now sets RESOURCE_PREFIX, and the --scim-only resume says to set it.
3. idc:configure took the first candidate where the Python refresh stops: several root
   stacks without a pin, two KeycloakIDCIntegration functions in the stack, two functions
   by name. It now stops too, with the same messages. Tested under go-task with a fake
   `aws` that applies each --query with jmespath, as the CLI does.
"""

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
from botocore.exceptions import ClientError, NoCredentialsError  # noqa: E402
from idc import credentials, orchestrator  # noqa: E402
from test_idc_r13_lambda_pages_and_hints import _others  # noqa: E402
from test_idc_r16_stack_lambda_and_hints import (  # noqa: E402
    OURS, THEIRS, TASKFILE, _FakeCFN, _res, _run, _stack)

TASK = shutil.which("task")


def _err(code, op="DescribeStacks"):
    return ClientError({"Error": {"Code": code, "Message": "no"}}, op)


# --- 1. a pin that cannot be checked stops the refresh --------------------------------


@pytest.mark.parametrize("error", [_err("AccessDenied"), _err("ExpiredToken"),
                                   NoCredentialsError()], ids=["denied", "expired", "nocreds"])
def test_refresh_stops_when_the_pin_cannot_be_checked(monkeypatch, tmp_path, error):
    # The only function in the region belongs to another stack.
    functions = {None: {"Functions": _others("a", 5) + [{"FunctionName": THEIRS}]}}
    with pytest.raises(RuntimeError, match="WORKSHOP_STACK_NAME=peeks-workshop could not "
                                           "be checked") as e:
        _run(monkeypatch, tmp_path, _FakeCFN({}, error=error), functions=functions,
             pinned="peeks-workshop")
    assert "nothing was invoked" in str(e.value)
    assert not (tmp_path / "c.json").exists()


def test_pin_check_failure_lists_no_function(monkeypatch, tmp_path):
    from test_idc_r13_lambda_pages_and_hints import _FakeLambda, _FakeSSM

    lam = _FakeLambda({None: {"Functions": [{"FunctionName": THEIRS}]}})
    clients = {"lambda": lam, "ssm": _FakeSSM(),
               "cloudformation": _FakeCFN({}, error=_err("AccessDenied"))}
    monkeypatch.setattr(credentials.boto3, "client", lambda name, **k: clients[name])
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    monkeypatch.setenv("WORKSHOP_STACK_NAME", "peeks-workshop")
    monkeypatch.delenv("RESOURCE_PREFIX", raising=False)
    with pytest.raises(RuntimeError):
        credentials._refresh_credentials_via_lambda()
    assert lam.markers == [] and lam.invoked == []


class _DeniedResources(_FakeCFN):
    def list_stack_resources(self, StackName, **kwargs):
        raise _err("AccessDenied", "ListStackResources")


def test_a_denied_resource_listing_uses_the_stack_output(monkeypatch, tmp_path):
    out = [{"OutputKey": "KeycloakIDCCredentialsLambdaArn", "OutputValue": OURS}]
    cfn = _DeniedResources({None: {"Stacks": [_stack("peeks-workshop", outputs=out)]}})
    functions = {None: {"Functions": [{"FunctionName": THEIRS}, {"FunctionName": OURS}]}}
    lam = _run(monkeypatch, tmp_path, cfn, functions=functions, pinned="peeks-workshop")
    assert lam.invoked == [OURS]
    assert lam.markers == []


def test_two_by_name_after_a_stack_without_the_function_names_the_stack(monkeypatch, tmp_path):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": []}})
    functions = {None: {"Functions": [{"FunctionName": THEIRS}, {"FunctionName": OURS}]}}
    with pytest.raises(RuntimeError, match="stack peeks-workshop has no such function"):
        _run(monkeypatch, tmp_path, cfn, functions=functions)


# --- 2. the resource prefix reaches the script ----------------------------------------


def _python_call():
    (cmd,) = [c for c in yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]["cmds"]
              if isinstance(c, str) and "configure_identity_center.py" in c]
    (line,) = [x for x in cmd.splitlines() if "configure_identity_center.py" in x]
    return line


def test_idc_configure_passes_the_resource_prefix_to_the_script():
    line = _python_call()
    assert "RESOURCE_PREFIX={{.RESOURCE_PREFIX}} python3 " in line, line


def test_scim_only_resume_says_to_set_the_resource_prefix():
    hint = orchestrator.saved_token_hint("/tmp/scim-data.json")
    resume = hint[:hint.index("--scim-only")]
    assert "RESOURCE_PREFIX" in resume, resume


# --- 3. idc:configure stops where the Python refresh stops ----------------------------

FAKE_AWS = """#!{python}
import json, os, sys
import jmespath
args = sys.argv[1:]
with open(os.environ["FAKE_AWS_LOG"], "a") as f:
    f.write(" ".join(args[:2]) + "\\n")
fx = json.load(open(os.environ["FAKE_AWS_FIXTURE"]))
op = " ".join(args[:2])
if op in fx.get("fail", []):
    sys.stderr.write("An error occurred (AccessDenied) when calling %s\\n" % op)
    sys.exit(254)
def opt(name):
    return args[args.index(name) + 1] if name in args else None
if op == "cloudformation describe-stacks":
    data = {{"Stacks": fx.get("stacks", [])}}
elif op == "cloudformation list-stack-resources":
    data = {{"StackResourceSummaries": fx.get("resources", {{}}).get(opt("--stack-name"), [])}}
elif op == "lambda list-functions":
    data = {{"Functions": fx.get("functions", [])}}
else:
    sys.stderr.write("unexpected aws call: %s\\n" % op)
    sys.exit(1)
q = opt("--query")
print(json.dumps(jmespath.search(q, data) if q else data))
"""

END = 'case "$LAMBDA_ARN" in\n  ""|None)\n    # In the CodeBuild'


def _lookup_script():
    """The stack and Lambda lookup of idc:configure, up to the chosen LAMBDA_ARN."""
    (cmd,) = [c for c in yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]["cmds"]
              if isinstance(c, str) and "idc-configure-lookup.err" in c]
    assert cmd.count(END) == 1, "lookup block end not found"
    return cmd[:cmd.index(END)] + 'echo "LAMBDA=$LAMBDA_ARN"\n'


def _fn(name, stack):
    return {"FunctionName": name, "FunctionArn": f"arn:{name}", "_stack": stack}


@pytest.fixture
def lookup(tmp_path):
    if not (TASK and shutil.which("jq")):
        pytest.skip("needs go-task and jq on PATH")
    ws = tmp_path / "ws"
    ws.mkdir()
    # silent: go-task would print the script, whose text holds every message checked here.
    taskfile = {"version": "3", "silent": True,
                "vars": {"AWS_REGION": "us-west-2", "RESOURCE_PREFIX": "peeks"},
                "tasks": {"lookup": {"cmds": [_lookup_script()]}}}
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(taskfile, sort_keys=False))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "aws").write_text(FAKE_AWS.format(python=sys.executable))
    (bindir / "aws").chmod(0o755)
    log, fixture = tmp_path / "aws.log", tmp_path / "fixture.json"

    def run(fx, pin=None):
        fixture.write_text(json.dumps(fx))
        log.write_text("")
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_AWS_LOG=str(log),
                   FAKE_AWS_FIXTURE=str(fixture))
        env.pop("WORKSHOP_STACK_NAME", None)
        if pin:
            env["WORKSHOP_STACK_NAME"] = pin
        res = subprocess.run([TASK, "lookup"], cwd=ws, env=env, capture_output=True,
                             text=True, timeout=120)
        out = res.stdout + res.stderr
        assert "idc-configure-lookup.err" not in out  # the script itself is not echoed
        return res.returncode, out, log.read_text().splitlines()
    return run


ROOT, OTHER = _stack("peeks-workshop"), _stack("peeks-workshop-other")
FN = [_res("KeycloakIDCIntegrationFnABC", OURS), _res("OtherFn", "x")]


def test_taskfile_one_stack_one_function_is_unchanged(lookup):
    rc, out, calls = lookup({"stacks": [ROOT, _stack("peeks-workshop-N", parent="id-p")],
                             "resources": {"peeks-workshop": FN},
                             "functions": [_fn(THEIRS, "o"), _fn(OURS, "p")]})
    assert rc == 0, out
    assert f"LAMBDA={OURS}" in out, out
    assert "lambda list-functions" not in calls


def test_taskfile_stops_on_several_root_stacks_without_a_pin(lookup, monkeypatch, tmp_path):
    rc, out, calls = lookup({"stacks": [ROOT, OTHER], "resources": {"peeks-workshop": FN}})
    assert rc != 0, out
    assert "cloudformation list-stack-resources" not in calls
    # The same message as the Python refresh.
    with pytest.raises(RuntimeError) as e:
        _run(monkeypatch, tmp_path, _FakeCFN({None: {"Stacks": [ROOT, OTHER]}}))
    assert f"ERROR: {e.value}" in out, (out, str(e.value))


def test_taskfile_takes_the_pinned_stack_among_several(lookup):
    rc, out, _ = lookup({"stacks": [OTHER, ROOT],
                         "resources": {"peeks-workshop": FN,
                                       "peeks-workshop-other": [
                                           _res("KeycloakIDCIntegrationFnX", THEIRS)]}},
                        pin="peeks-workshop")
    assert rc == 0 and f"LAMBDA={OURS}" in out, out


def test_taskfile_stops_on_two_integration_functions_in_the_stack(lookup):
    rc, out, calls = lookup({"stacks": [ROOT],
                             "resources": {"peeks-workshop": FN + [
                                 _res("KeycloakIDCIntegrationFnB", THEIRS)]}})
    assert rc != 0, out
    assert "has several KeycloakIDCIntegration functions" in out, out
    assert "lambda list-functions" not in calls


def test_taskfile_stops_on_two_functions_by_name(lookup):
    rc, out, _ = lookup({"stacks": [], "functions": [_fn(THEIRS, "o"), _fn("x", "-"),
                                                     _fn(OURS, "p")]})
    assert rc != 0, out
    assert ("Several KeycloakIDCIntegration functions in the region" in out
            and "no workshop stack to choose from" in out), out


def test_taskfile_takes_the_only_function_by_name(lookup):
    rc, out, _ = lookup({"stacks": [], "functions": [_fn("x", "-"), _fn(OURS, "p")]})
    assert rc == 0 and f"LAMBDA=arn:{OURS}" in out, out


def test_taskfile_pin_with_a_failed_stack_lookup_stops(lookup):
    rc, out, calls = lookup({"fail": ["cloudformation describe-stacks"],
                             "functions": [_fn(THEIRS, "o")]}, pin="peeks-workshop")
    assert rc != 0 and "WORKSHOP_STACK_NAME=peeks-workshop" in out, out
    assert "lambda list-functions" not in calls


def test_taskfile_denied_listing_uses_the_stack_output(lookup):
    out_ = [{"OutputKey": "KeycloakIDCCredentialsLambdaArn", "OutputValue": OURS}]
    rc, out, _ = lookup({"stacks": [_stack("peeks-workshop", outputs=out_)],
                         "fail": ["cloudformation list-stack-resources"],
                         "functions": [_fn(THEIRS, "o"), _fn(OURS, "p")]})
    assert rc == 0 and f"LAMBDA={OURS}" in out, out
