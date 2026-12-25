"""Round 21 (pre-review of 0994f9181 on #1392).

With WORKSHOP_STACK_NAME set and its Lambda found, idc:configure still took the console role
by name when the stack-scoped lookups returned nothing (iam get-role denied, or a stack with
no role resource): `iam list-roles` gave the account's first SharedRole, possibly another
workshop's, and the pinned Lambda stored that role's session in this workshop's credentials
parameter. Under a pin the task now stops instead (FAILED, IDC_STRICT honoured) and never
lists roles. The same holds when the pinned Lambda returns no credentials, including when a
response file from an earlier run is still on disk: the parameter would hold an earlier
session. Without a pin, main's behaviour is kept.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml")
pytest.importorskip("jmespath")

from test_idc_r16_stack_lambda_and_hints import OURS, _res, _stack  # noqa: E402
from test_idc_r17_pin_prefix_parity import TASK  # noqa: E402
from test_idc_r20_inconclusive_stops_and_region import FAKE_PY, _idc_cmds  # noqa: E402

# Answers an earlier run could have left, written in the run's TMPDIR (inside tmp_path):
# the fixed name before r22 and a name of the mktemp pattern. Neither is ever read.
STALE_RESPONSES = ("lambda-response.json", "lambda-response.AAAAAA")
OTHER = "arn:aws:iam::000000000000:role/peeks-workshop-OTHER-SharedRole"
OWN_CONSOLE = "arn:aws:iam::000000000000:role/peeks-workshop-IdcConsoleRole-x"

# Logs every call with its arguments; answers from the fixture.
FAKE_AWS = r"""#!{python}
import json, os, sys
import jmespath
args = sys.argv[1:]
with open(os.environ["FAKE_AWS_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")
fx = json.load(open(os.environ["FAKE_AWS_FIXTURE"]))
op = " ".join(args[:2])
def opt(name):
    return args[args.index(name) + 1] if name in args else None
def fail():
    sys.stderr.write("An error occurred (AccessDenied) when calling %s\n" % op)
    sys.exit(254)
if op in fx.get("fail", []):
    fail()
if op == "cloudformation describe-stacks":
    data = {"Stacks": fx.get("stacks", [])}
elif op == "cloudformation list-stack-resources":
    data = {"StackResourceSummaries": fx.get("resources", {}).get(opt("--stack-name"), [])}
elif op == "iam get-role":
    data = {"Role": {"Arn": "arn:aws:iam::000000000000:role/" + opt("--role-name")}}
elif op == "iam list-roles":
    data = {"Roles": [{"RoleName": OTHER.split("/")[-1], "Arn": OTHER}]}
elif op == "ssm get-parameter":
    if opt("--name").endswith("/idc-console-role-arn"):
        fail()  # no cache
    data = {"Parameter": {"Value": json.dumps({"AccessKeyId": "AKIDEXAMPLE"})}}
elif op in ("ssm put-parameter", "ssm delete-parameter"):
    sys.exit(0)
elif op == "lambda invoke":
    if fx.get("wait_for_marker"):  # round 23: hold this run until another run has stopped
        import glob, time
        end = time.time() + 60
        while not glob.glob(fx["wait_for_marker"] + "*") and time.time() < end:
            time.sleep(0.1)
    if fx.get("lambda_funcerr"):  # the function ran and failed: the CLI exits 0
        open(args[-1], "w").write(json.dumps({"errorMessage": "x", "errorType": "AccessDenied"}))
        sys.exit(0)
    if not fx.get("lambda_ok"):
        fail()
    # the Lambda's direct result names the parameter it was given (ParameterPrefix)
    name = json.loads(opt("--payload"))["ParameterPrefix"]
    open(args[-1], "w").write(json.dumps(dict({"ParameterName": fx.get("lambda_name", name)},
                                              **fx.get("lambda_extra", {}))))
    sys.exit(0)
elif op in ("sso-admin list-instances", "identitystore list-groups"):
    print("None")
    sys.exit(0)
else:
    sys.stderr.write("unexpected aws call: %s\n" % op)
    sys.exit(1)
q = opt("--query")
r = jmespath.search(q, data) if q else data
print(r if opt("--output") == "text" and isinstance(r, str) else json.dumps(r))
""".replace("OTHER", repr(OTHER))
FAKE_CURL = """#!/bin/sh
echo "curl $*" >> "$FAKE_AWS_LOG"
case " $* " in *" -w "*) echo 200 ;; *) echo '{}' ;; esac
"""

ROOT = _stack("peeks-workshop")
FN = _res("KeycloakIDCIntegrationFnABC", OURS)
CONSOLE = {"LogicalResourceId": "IdcConsoleRoleABC", "ResourceType": "AWS::IAM::Role",
           "PhysicalResourceId": "peeks-workshop-IdcConsoleRole-x"}
CASES = {
    # IdcConsoleRole in the stack, but iam get-role is denied
    "get-role-denied": {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]},
                        "fail": ["iam get-role"], "lambda_ok": True},
    # neither IdcConsoleRole nor SharedRole in the stack, no SharedRoleArn output, no cache
    "no-role-resource": {"stacks": [ROOT], "resources": {"peeks-workshop": [FN]},
                         "lambda_ok": True},
}
NEVER = ("iam list-roles", "lambda invoke", "ssm put-parameter", "ssm delete-parameter",
         "get-parameter --name /peeks/keycloak-idc-integration-credentials", "curl ",
         "python3 -m pip", "python3 -m playwright", "yum ", "sso-admin", "identitystore")
NEVER_SAID = ("Installing Playwright", "Running IDC", "Syncing admin group members", "CONFIGURE")


@pytest.fixture
def workshop(tmp_path):
    if not (TASK and shutil.which("jq")):
        pytest.skip("needs go-task and jq on PATH")
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = tmp_path / "repo" / "scripts"
    repo.mkdir(parents=True)
    (repo / "configure_identity_center.py").write_text("print('CONFIGURE')\n")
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
    for name, body in (("aws", FAKE_AWS.replace("{python}", sys.executable)),
                       ("python3", FAKE_PY.format(python=sys.executable)),
                       ("curl", FAKE_CURL),
                       ("yum", '#!/bin/sh\necho "yum $*" >> "$FAKE_AWS_LOG"\n'),
                       ("sudo", '#!/bin/sh\n"$@"\n')):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    log, fixture, status = tmp_path / "aws.log", tmp_path / "fixture.json", tmp_path / "status"
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    def env_for(fx, pin, log, fixture, extra_path=None, extra_env=None):
        fixture.write_text(json.dumps(fx))
        log.write_text("")
        path = f"{bindir}:{os.environ['PATH']}"
        if extra_path:
            path = f"{extra_path}:{path}"
        env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"),  # go-task cache too
                   PATH=path, FAKE_AWS_LOG=str(log),
                   FAKE_AWS_FIXTURE=str(fixture), IDC_STATUS_FILE=str(status), TMPDIR=str(tmpdir),
                   **(extra_env or {}))
        env.pop("IDC_CONSOLE_ROLE_ARN", None)
        env.pop("WORKSHOP_STACK_NAME", None)
        if pin:
            env["WORKSHOP_STACK_NAME"] = pin
        return env

    def run(fx, pin="peeks-workshop", task="install", args=(), stale_response=False):
        status.unlink(missing_ok=True)
        if stale_response:
            for name in STALE_RESPONSES:
                (tmpdir / name).write_text(
                    json.dumps({"ParameterName": "/peeks/keycloak-idc-integration-credentials"}))
        env = env_for(fx, pin, log, fixture)
        res = subprocess.run([TASK, task, *args], cwd=ws, env=env, capture_output=True,
                             text=True, timeout=120)
        st = status.read_text() if status.exists() else ""
        return res.returncode, res.stdout + res.stderr, log.read_text(), st

    def popen(fx, pin="peeks-workshop", task="install", log="b.log", fixture="b.json",
              extra_path=None, extra_env=None):
        """A run in the background (round 23: overlapping runs), with its own log and fixture."""
        env = env_for(fx, pin, tmp_path / log, tmp_path / fixture, extra_path, extra_env)
        return subprocess.Popen([TASK, task], cwd=ws, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
    run.tmpdir, run.bindir, run.popen = tmpdir, bindir, popen
    return run


def _assert_stopped_before_invoke(out, log):
    for call in NEVER:
        assert call not in log, (call, log)
    for line in NEVER_SAID:
        assert line not in out, (line, out)
    assert "/peeks/keycloak-idc-integration-credentials was not written" in out, out


@pytest.mark.parametrize("case", sorted(CASES))
def test_pinned_unresolved_console_role_stops_in_install(workshop, case):
    rc, out, log, status = workshop(CASES[case])
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    assert status.startswith("FAILED "), (status, out)
    assert "the console role of stack peeks-workshop could not be resolved" in out, out
    _assert_stopped_before_invoke(out, log)


@pytest.mark.parametrize("case", sorted(CASES))
def test_pinned_unresolved_console_role_fails_standalone(workshop, case):
    rc, out, log, status = workshop(CASES[case], task="idc:configure")
    assert rc == 201, (rc, out)
    assert status.startswith("FAILED "), (status, out)
    _assert_stopped_before_invoke(out, log)


@pytest.mark.parametrize("stale", [False, True])
def test_pinned_lambda_without_credentials_does_not_read_the_parameter(workshop, stale):
    fx = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}}  # invoke fails
    rc, out, log, status = workshop(fx, stale_response=stale)
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    assert status.startswith("FAILED "), (status, out)
    assert "lambda invoke" in log and "Credentials refreshed via Lambda" not in out, out
    assert "the Lambda of stack peeks-workshop returned no credentials" in out, out
    assert "is not read: it would hold an earlier session" in out, out
    for call in ("get-parameter --name /peeks/keycloak-idc-integration-credentials",
                 "iam list-roles", "python3 -m pip", "yum "):
        assert call not in log, (call, log)
    for line in NEVER_SAID:
        assert line not in out, (line, out)
    rc, out, log, status = workshop(fx, task="idc:configure", stale_response=stale)
    assert rc == 201 and status.startswith("FAILED "), (rc, status, out)


def test_pinned_resolved_console_role_runs_every_step(workshop):
    """Control: the same harness with the role and the Lambda resolved runs to the end."""
    fx = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}, "lambda_ok": True}
    rc, out, log, status = workshop(fx, task="idc:configure")
    assert rc == 0, out
    assert status.startswith("SUCCESS "), (status, out)
    assert f"--function-name {OURS}" in log and OWN_CONSOLE in log, log
    assert "iam list-roles" not in log, log
    assert "get-parameter --name /peeks/keycloak-idc-integration-credentials" in log, log
    assert "CONFIGURE" in out and "Credentials refreshed via Lambda" in out, out


def test_without_a_pin_the_console_role_is_still_taken_by_name(workshop):
    """No pin: main's account-wide fallback is kept (residual risk, stated in the PR)."""
    fx = dict(CASES["no-role-resource"])
    rc, out, log, status = workshop(fx, pin=None, task="idc:configure")
    assert rc == 0, out
    assert "iam list-roles" in log and OTHER in log, log
    assert "WARN: console role is the first SharedRole by name in the account" in out, out
