"""Round 23 (review 6510529453 of 475eab7cf on #1392).

1. One region served both IAM Identity Center (sso-admin, identitystore, the console URL)
   and the workshop stack (CloudFormation, the credentials Lambda, its SSM parameter).
   configure_identity_center.py now takes --workshop-region for the second, and
   idc:configure passes identityCenter.region (the workshop's when unset) as --region and
   the workshop region as --workshop-region. The status: gate reads Identity Center in its
   own region too.
2. The Python refresh sent a CloudFormation-like event (with a ResponseURL): the Lambda then
   answers CloudFormation, returns null and hides its own failure, and the refresh read the
   parameter anyway. It now sends the direct payload idc:configure sends and, like the
   shell, stops on a FunctionError, an errorMessage, no result object or a ParameterName
   other than /<prefix>/keycloak-idc-integration-credentials, before reading SSM. The shell
   now compares the name too.
3. The stop marker was one fixed name per status file: a run started in parallel removed the
   other run's marker at its start, or skipped its own steps on the other run's marker. The
   marker now carries the go-task process id, and the run removes it when it ends.
"""

import asyncio
import io
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("tenacity")
yaml = pytest.importorskip("yaml")
pytest.importorskip("jmespath")

import test_idc_resume  # noqa: E402  (installs the Playwright stub when needed)
from idc import credentials, orchestrator  # noqa: E402
from test_idc_r13_lambda_pages_and_hints import _FakeSSM  # noqa: E402
from test_idc_r16_stack_lambda_and_hints import _FakeCFN, _stack  # noqa: E402
from test_idc_r17_pin_prefix_parity import FN as STACK_FN  # noqa: E402
from test_idc_r21_pinned_console_role import (  # noqa: E402,F401  (workshop is a fixture)
    CONSOLE, FN, NEVER_SAID, ROOT, workshop)

PARAM = "/peeks/keycloak-idc-integration-credentials"
CRED_READ = f"get-parameter --name {PARAM}"


# --- 2. Python refresh: the direct result is checked before SSM is read ------------------

class _Lambda:
    def __init__(self, result, function_error=None):
        self.result, self.function_error, self.payloads = result, function_error, []

    def invoke(self, FunctionName, Payload):
        self.payloads.append(json.loads(Payload))
        body = self.result if isinstance(self.result, bytes) else json.dumps(self.result).encode()
        resp = {"StatusCode": 200, "Payload": io.BytesIO(body)}
        if self.function_error:
            resp["FunctionError"] = self.function_error
        return resp


class _SSM(_FakeSSM):
    def __init__(self):
        super().__init__()
        self.reads = []

    def get_parameter(self, **kwargs):
        self.reads.append(kwargs["Name"])
        return super().get_parameter(**kwargs)


def _refresh(monkeypatch, tmp_path, lam):
    ssm = _SSM()
    cfn = _FakeCFN({None: {"Stacks": [_stack("peeks-workshop")]}},
                   {("peeks-workshop", None): {"StackResourceSummaries": STACK_FN}})
    clients = {"lambda": lam, "ssm": ssm, "cloudformation": cfn}
    monkeypatch.setattr(credentials.boto3, "client", lambda name, **k: clients[name])
    out = tmp_path / "c.json"
    monkeypatch.setattr(credentials, "ASSUME_ROLE_CREDENTIALS_FILE", str(out))
    monkeypatch.delenv("WORKSHOP_STACK_NAME", raising=False)
    monkeypatch.delenv("RESOURCE_PREFIX", raising=False)
    return ssm, out


FAILURES = {
    "function-error": ({"errorMessage": "x", "errorType": "AccessDenied"}, "Unhandled"),
    # a FunctionError alone fails, whatever the body says
    "function-error, body with the name": ({"ParameterName": PARAM}, "Unhandled"),
    # an errorMessage alone fails, even next to the expected name
    "error-message": ({"errorMessage": "x", "ParameterName": PARAM}, None),
    "null (CloudFormation-style answer)": (None, None),
    "not json": (b"<html>", None),
    "no ParameterName": ({"Expiration": "e"}, None),
    "another parameter": ({"ParameterName": "/other/keycloak-idc-integration-credentials"}, None),
}


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_python_refresh_stops_on_a_failed_result_and_reads_nothing(monkeypatch, tmp_path, case):
    result, ferr = FAILURES[case]
    lam = _Lambda(result, ferr)
    ssm, out = _refresh(monkeypatch, tmp_path, lam)
    with pytest.raises(RuntimeError, match="returned no credentials") as err:
        credentials._refresh_credentials_via_lambda("us-west-2")
    assert ssm.reads == [] and not out.exists()
    # a FunctionError or no direct answer is what a stack before v0.3.0 gives: say so
    hint = "a stack before v0.3.0 has no direct answer"
    old_stack = ferr is not None or not isinstance(result, dict)
    assert (hint in str(err.value)) == old_stack, str(err.value)


def test_python_refresh_sends_the_direct_payload_and_reads_the_named_parameter(monkeypatch,
                                                                                tmp_path):
    lam = _Lambda({"ParameterName": PARAM, "Expiration": "e"})
    ssm, out = _refresh(monkeypatch, tmp_path, lam)
    credentials._refresh_credentials_via_lambda("us-west-2")
    (payload,) = lam.payloads
    # the shape idc:configure sends: no ResponseURL, so the Lambda returns its result
    assert "ResponseURL" not in payload and "ResourceProperties" not in payload, payload
    assert payload["ParameterPrefix"] == PARAM and payload["RoleArn"].startswith("arn:aws:iam::")
    assert ssm.reads == [PARAM] and out.exists()


def test_python_refresh_reads_the_role_in_every_partition(monkeypatch, tmp_path):
    lam = _Lambda({"ParameterName": PARAM})
    ssm, _ = _refresh(monkeypatch, tmp_path, lam)
    ssm.pages = {None: {"Parameters": [
        {"Description": "role arn:aws-us-gov:iam::000000000000:role/r"}]}}
    credentials._refresh_credentials_via_lambda("us-gov-west-1")
    assert lam.payloads[0]["RoleArn"] == "arn:aws-us-gov:iam::000000000000:role/r"


# --- 1. Python: Identity Center region and workshop region kept apart --------------------

class _SignedIn(Exception):
    pass


def _configure(monkeypatch, tmp_path, **kw):
    seen = {}
    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(tmp_path / "scim-data.json"))
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(tmp_path / "aws-id.xml"))
    monkeypatch.setattr(orchestrator, "STORAGE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(orchestrator, "find_instance",
                        lambda region, iid: seen.setdefault("instance", region))
    monkeypatch.setattr(orchestrator, "ensure_playwright_browsers", lambda: None)
    monkeypatch.setattr(orchestrator, "async_playwright", test_idc_resume.FakePlaywright)

    async def anoop(*a, **k):
        return []

    for name in ("goto_with_retry", "wait_for_stable", "dismiss_overlays", "screenshot",
                 "save_failure_evidence"):
        monkeypatch.setattr(orchestrator, name, anoop)

    def signin(url, region):
        seen["signin"], seen["url"] = region, url
        raise _SignedIn()

    monkeypatch.setattr(orchestrator, "get_console_signin_url", signin)
    with pytest.raises(_SignedIn):
        asyncio.run(orchestrator.configure_identity_center(
            "eu-west-1", "kc", "0000000000000000", "pw", reuse_session=False, **kw))
    return seen


def test_identity_center_and_workshop_regions_are_used_apart(monkeypatch, tmp_path):
    seen = _configure(monkeypatch, tmp_path, workshop_region="us-west-2")
    assert seen["instance"] == "eu-west-1"
    # Parse the URL instead of a substring check, which CodeQL flags
    # (py/incomplete-url-substring-sanitization) and which also passes when that host
    # appears later in the URL.
    url = urlsplit(seen["url"])
    assert (url.scheme, url.netloc) == ("https", "eu-west-1.console.aws.amazon.com"), seen
    assert url.path == "/singlesignon/home", seen
    assert parse_qs(url.query) == {"region": ["eu-west-1"]}, seen
    assert seen["signin"] == "us-west-2", seen


def test_without_a_workshop_region_one_region_serves_both(monkeypatch, tmp_path):
    seen = _configure(monkeypatch, tmp_path)
    assert seen["instance"] == seen["signin"] == "eu-west-1", seen


def test_cli_passes_the_workshop_region(monkeypatch):
    import configure_identity_center as cli

    got = {}

    async def fake(**kw):
        got.update(kw)
        return {"ok": 1}

    monkeypatch.setattr(cli, "configure_identity_center", fake)
    monkeypatch.setenv("KC_ADMIN_PASSWORD", "pw")
    for argv, want in ((["--workshop-region", "us-west-2"], "us-west-2"), ([], "")):
        got.clear()
        monkeypatch.setattr(sys, "argv", ["x", "--region", "eu-west-1", "--instance-id", "i",
                                          "--keycloak-dns", "kc", *argv])
        cli.main()
        assert (got["region"], got["workshop_region"]) == ("eu-west-1", want), got


# --- go-task: regions, the shell's result check, the per-run marker ----------------------

ARGV_SCRIPT = "import sys\nprint('CONFIGURE ' + ' '.join(sys.argv[1:]))\n"


def _set_vars(tmp_path, **vars_):
    path = tmp_path / "ws" / "Taskfile.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["vars"].update(vars_)
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    (tmp_path / "repo" / "scripts" / "configure_identity_center.py").write_text(ARGV_SCRIPT)


OK = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}, "lambda_ok": True}


@pytest.mark.parametrize(
    "idc_region,want", [("eu-west-1", "eu-west-1"), ("null", "us-west-2"), ("", "us-west-2")]
)
def test_taskfile_passes_both_regions(workshop, tmp_path, idc_region, want):
    _set_vars(tmp_path, IDC_REGION=idc_region)
    rc, out, log, status = workshop(OK, task="idc:configure")
    assert rc == 0 and status.startswith("SUCCESS "), out
    assert f"CONFIGURE --region {want} --workshop-region us-west-2 " in out, out
    invoke = [ln for ln in log.splitlines() if ln.startswith("lambda invoke")]
    assert invoke and all("--region us-west-2" in ln for ln in invoke), log
    # the admin-group sync reads Identity Center in its region, with the same fallback
    idc = [ln for ln in log.splitlines() if ln.startswith(("sso-admin", "identitystore"))]
    assert idc and all(f"--region {want}" in ln for ln in idc), log


def test_status_gate_reads_identity_center_in_its_own_region():
    from test_idc_r16_stack_lambda_and_hints import TASKFILE

    gate = yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]["status"][0]
    assert "--region {{.AWS_REGION}}" not in gate, gate
    assert gate.count('--region "$R"') == 2 and "R='{{.IDC_REGION}}'" in gate, gate


@pytest.mark.parametrize("name", ["/peeks/x", "/other/keycloak-idc-integration-credentials"])
def test_shell_another_parameter_name_is_no_credentials(workshop, name):
    fx = dict(OK, lambda_name=name)
    rc, out, log, status = workshop(fx)  # pinned, install (IDC_STRICT=false)
    assert rc == 0 and "AFTER-POST-INSTALL" in out and status.startswith("FAILED "), out
    assert "the Lambda of stack peeks-workshop returned no credentials" in out, out
    assert CRED_READ not in log, log
    rc, out, log, status = workshop(fx, pin=None, task="idc:configure")  # main's behaviour
    assert "WARN: Lambda invocation did not return credentials" in out and CRED_READ in log, out


def test_shell_an_error_message_is_no_credentials_even_with_the_name(workshop):
    fx = dict(OK, lambda_extra={"errorMessage": "x"})
    rc, out, log, status = workshop(fx)
    assert status.startswith("FAILED ") and CRED_READ not in log, out
    assert "the Lambda of stack peeks-workshop returned no credentials" in out, out


def test_shell_the_expected_parameter_name_is_credentials(workshop):
    rc, out, log, status = workshop(dict(OK, lambda_name=PARAM), task="idc:configure")
    assert rc == 0 and "Credentials refreshed via Lambda" in out and CRED_READ in log, out


def _markers(tmp_path):
    return sorted(p for p in os.listdir(tmp_path) if p.startswith("status.stopped"))


def test_another_runs_markers_are_neither_read_nor_removed(workshop, tmp_path):
    foreign = ("status.stopped", "status.stopped.1")
    for name in foreign:
        (tmp_path / name).write_text("")
    rc, out, log, status = workshop(OK, task="idc:configure")
    assert rc == 0 and status.startswith("SUCCESS ") and "CONFIGURE" in out, out
    assert _markers(tmp_path) == sorted(foreign)


def test_the_run_removes_its_own_marker(workshop, tmp_path):
    fx = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}}  # invoke fails
    for args in ((), ("IDC_STRICT=true",)):
        rc, out, log, status = workshop(fx, args=args)
        assert status.startswith("FAILED ") and CRED_READ not in log, out
        assert _markers(tmp_path) == [], (args, _markers(tmp_path))


# A rm that holds a stop marker in place until the other run has finished: run A keeps its
# marker for the whole of run B.
HOLD_RM = """#!/bin/sh
for last; do :; done
case "$last" in *.stopped*) [ -e "$last" ] && while [ ! -e "$HOLD_UNTIL" ]; do sleep 0.1; done ;; esac
exec /bin/rm "$@"
"""


def test_overlapping_runs_keep_their_decisions_apart(workshop, tmp_path):
    """Run A (pinned, its Lambda fails) stops while run B (healthy) is under way; B goes on."""
    _set_vars(tmp_path)
    # B waits, at its invoke, for A's marker: B's start (and any reset) came before A's stop.
    fx_a = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}}
    fx_b = dict(OK, wait_for_marker=str(tmp_path / "status.stopped"))
    hold = tmp_path / "bin-hold"
    hold.mkdir()
    (hold / "rm").write_text(HOLD_RM)
    (hold / "rm").chmod(0o755)
    done = tmp_path / "b-done"
    a = workshop.popen(fx_a, task="idc:configure", log="a.log", fixture="a.json",
                       extra_path=str(hold), extra_env={"HOLD_UNTIL": str(done)})
    try:
        rc, out, log, _ = workshop(fx_b, task="idc:configure")
    finally:
        done.write_text("")
        a_out = a.communicate(timeout=120)[0]
    assert "the Lambda of stack peeks-workshop returned no credentials" in a_out, a_out
    assert a.returncode == 201, a_out
    assert rc == 0, out
    for step in ("Installing Playwright", "Running IDC", "Syncing admin group members",
                 "CONFIGURE --region"):
        assert step in out, (step, out)
    assert CRED_READ in log, log
    deadline = time.time() + 10
    while _markers(tmp_path) and time.time() < deadline:
        time.sleep(0.1)
    assert _markers(tmp_path) == []
