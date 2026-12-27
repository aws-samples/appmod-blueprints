"""Round 18 (pre-review of round 17 on #1392).

1. With WORKSHOP_STACK_NAME set, a pinned stack without its own KeycloakIDCIntegration
   function (none in the stack, or a resource listing that failed, and no
   KeycloakIDCCredentialsLambdaArn output) fell back by name on both sides. The only
   function by name is then another stack's, since the pinned one has none. The Python
   refresh now stops and invokes nothing; idc:configure skips the by-name lookup and takes
   its not-found path. That path stops idc:configure where there is no instance profile to
   fall back to (no IMDS, or IDC_CONSOLE_ROLE_ARN set), and a local `task install` then
   stops at post-install.
2. Round 17 made idc:configure stop on several root stacks, which also stopped a local
   `task install` at post-install, whatever IDC_STRICT said. idc:configure is back to its
   main behaviour there (a warning and the first stack): the install tail runs.
3. A pin with a failed describe-stacks said "is not a root stack (found: )"; it now says
   the pin could not be checked.

Round 20 changed points 1 and 3: without a pin too, the Python refresh stops on a stack
without the function; in idc:configure an unresolved pin stops before the not-found path,
records FAILED and honours IDC_STRICT (test_idc_r20_inconclusive_stops_and_region.py).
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
from test_idc_r13_lambda_pages_and_hints import _FakeLambda, _FakeSSM  # noqa: E402
from test_idc_r16_stack_lambda_and_hints import (  # noqa: E402
    OURS, THEIRS, _FakeCFN, _res, _run, _stack)
from test_idc_r17_pin_prefix_parity import (  # noqa: E402
    FAKE_AWS, FN, TASK, _DeniedResources, _fn, _lookup_script)
from idc import credentials  # noqa: E402

ONLY_THEIRS = {None: {"Functions": [{"FunctionName": THEIRS}]}}


def _python(monkeypatch, tmp_path, cfn, pinned):
    lam = _FakeLambda(ONLY_THEIRS)
    clients = {"lambda": lam, "ssm": _FakeSSM(), "cloudformation": cfn}
    monkeypatch.setattr(credentials.boto3, "client", lambda name, **k: clients[name])
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(tmp_path / "c.json"))
    if pinned:
        monkeypatch.setenv("WORKSHOP_STACK_NAME", pinned)
    else:
        monkeypatch.delenv("WORKSHOP_STACK_NAME", raising=False)
    monkeypatch.delenv("RESOURCE_PREFIX", raising=False)
    return lam


# --- 1. Python: a pin never falls back by name ---------------------------------------


def test_pin_without_stack_function_stops(monkeypatch, tmp_path):
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": [
                       _res("OtherFn", "x")]}})
    lam = _python(monkeypatch, tmp_path, cfn, "peeks-workshop")
    with pytest.raises(RuntimeError, match="stack peeks-workshop has no KeycloakIDCIntegration "
                                           "function with a physical ID"):
        credentials._refresh_credentials_via_lambda("us-west-2")
    assert lam.invoked == [] and lam.markers == []
    assert not (tmp_path / "c.json").exists()


def test_pin_with_denied_listing_and_no_output_stops(monkeypatch, tmp_path):
    cfn = _DeniedResources({None: {"Stacks": [_stack("peeks-workshop")]}})
    lam = _python(monkeypatch, tmp_path, cfn, "peeks-workshop")
    with pytest.raises(RuntimeError, match="stack peeks-workshop could not be "
                                           "checked") as e:
        credentials._refresh_credentials_via_lambda("us-west-2")
    assert "nothing was invoked" in str(e.value)
    assert lam.invoked == [] and lam.markers == []


def test_no_pin_single_root_without_function_stops(monkeypatch, tmp_path):
    # Round 20: without a pin too, a selected stack without the function stops.
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": []}})
    lam = _python(monkeypatch, tmp_path, cfn, None)
    with pytest.raises(RuntimeError, match="Set WORKSHOP_STACK_NAME to the stack"):
        credentials._refresh_credentials_via_lambda("us-west-2")
    assert lam.invoked == [] and lam.markers == []


# --- Taskfile: the lookup under go-task, with the workshop Taskfile's shell options ---


@pytest.fixture
def chain(tmp_path):
    """install -> post-install -> idc:configure (the lookup block), as in the workshop."""
    if not (TASK and shutil.which("jq")):
        pytest.skip("needs go-task and jq on PATH")
    ws = tmp_path / "ws"
    ws.mkdir()
    taskfile = {
        "version": "3", "silent": True, "set": ["errexit", "nounset", "pipefail"],
        "vars": {"AWS_REGION": "us-west-2", "RESOURCE_PREFIX": "peeks"},
        "tasks": {
            "install": {"cmds": [{"task": "post-install"}, "echo AFTER-POST-INSTALL"]},
            "post-install": {"cmds": [{"task": "idc:configure",
                                       "vars": {"IDC_STRICT": "false"}}]},
            "idc:configure": {"cmds": [_lookup_script(tmp_path)]},
        },
    }
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(taskfile, sort_keys=False))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "aws").write_text(FAKE_AWS.format(python=sys.executable))
    (bindir / "aws").chmod(0o755)
    log, fixture = tmp_path / "aws.log", tmp_path / "fixture.json"

    def run(fx, pin=None, task="install"):
        fixture.write_text(json.dumps(fx))
        log.write_text("")
        env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"),  # go-task cache too
                   PATH=f"{bindir}:{os.environ['PATH']}", FAKE_AWS_LOG=str(log),
                   FAKE_AWS_FIXTURE=str(fixture), IDC_STATUS_FILE=str(tmp_path / "idc-status"))
        env.pop("WORKSHOP_STACK_NAME", None)
        if pin:
            env["WORKSHOP_STACK_NAME"] = pin
        res = subprocess.run([TASK, task], cwd=ws, env=env, capture_output=True, text=True,
                             timeout=120)
        return res.returncode, res.stdout + res.stderr, log.read_text().splitlines()
    return run


ROOT, OTHER = _stack("peeks-workshop"), _stack("peeks-workshop-other")


def test_install_with_two_roots_runs_the_tail(chain):
    rc, out, _ = chain({"stacks": [ROOT, OTHER], "resources": {"peeks-workshop": FN}})
    assert rc == 0, out
    assert "WARN: several workshop stacks" in out and f"LAMBDA={OURS}" in out, out
    assert "AFTER-POST-INSTALL" in out, out


def test_install_with_one_root_one_function_is_unchanged(chain):
    rc, out, calls = chain({"stacks": [ROOT], "resources": {"peeks-workshop": FN},
                            "functions": [_fn(THEIRS, "o")]})
    assert rc == 0 and f"LAMBDA={OURS}" in out and "AFTER-POST-INSTALL" in out, out
    assert "WARN" not in out and "lambda list-functions" not in calls, out


@pytest.mark.parametrize("fx", [
    {"stacks": [ROOT], "resources": {"peeks-workshop": [_res("OtherFn", "x")]}},
    {"stacks": [ROOT], "fail": ["cloudformation list-stack-resources"]},
], ids=["no-function", "denied-listing"])
def test_taskfile_pin_never_looks_up_by_name(chain, fx):
    fx = dict(fx, functions=[_fn(THEIRS, "o")])
    rc, out, calls = chain(fx, pin="peeks-workshop")
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    # Round 20: the IdC step stops here (IDC_STRICT=false: exit 0), before the not-found path.
    assert not any(x.startswith("LAMBDA=") for x in out.splitlines()), out
    assert "lambda list-functions" not in calls, calls
    assert "not looked up by name" in out, out


def test_taskfile_no_pin_single_root_without_function_takes_the_first_by_name(chain):
    rc, out, _ = chain({"stacks": [ROOT], "resources": {"peeks-workshop": []},
                        "functions": [_fn(THEIRS, "o")]})
    assert rc == 0 and f"LAMBDA=arn:{THEIRS}" in out, out
    assert "WARN: stack peeks-workshop has no KeycloakIDCIntegration function or output" in out


def test_taskfile_pin_with_failed_describe_stacks_says_could_not_be_checked(chain):
    rc, out, calls = chain({"fail": ["cloudformation describe-stacks"]},
                           pin="peeks-workshop", task="idc:configure")
    assert rc != 0, out
    assert "WORKSHOP_STACK_NAME=peeks-workshop could not be checked" in out, out
    assert "is not a peeks-workshop root stack" not in out, out
    assert "lambda list-functions" not in calls


# --- the texts say how the two sides differ -------------------------------------------


def test_credentials_texts_say_stricter_than_idc_configure():
    src = open(credentials.__file__).read()
    assert "same rules as idc:configure" not in src
    assert "as idc:configure does" not in src
    assert src.count("stricter than idc:configure, which takes the first") == 2, src
