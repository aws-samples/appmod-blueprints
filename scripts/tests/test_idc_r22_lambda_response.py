"""Round 22 (pre-review of 027bdf338 on #1392).

idc:configure read the Lambda's answer from the fixed /tmp/lambda-response.json. A file there
that this run cannot remove (left by another user: /tmp is sticky) would make a failed invoke
pass for a success. The answer now goes to a per-run mktemp file, removed in the same step,
before any stop. Also pinned here: the common real failure, where `aws lambda invoke` exits 0
and writes a FunctionError body (no ParameterName), stops under a pin; and without a pin a
failing Lambda keeps main's behaviour (the parameter is read, the run goes on).
"""

import os

import pytest

from test_idc_r21_pinned_console_role import (  # noqa: F401  (workshop is a fixture)
    CONSOLE, FN, NEVER_SAID, ROOT, workshop)

CRED_READ = "get-parameter --name /peeks/keycloak-idc-integration-credentials"
RESOLVED = {"stacks": [ROOT], "resources": {"peeks-workshop": [FN, CONSOLE]}}
LAMBDA = {
    "ok": dict(RESOLVED, lambda_ok=True),
    "cli-fails": dict(RESOLVED),                       # the CLI call fails (exit 254, no file)
    "function-error": dict(RESOLVED, lambda_funcerr=True),  # exit 0, {"errorMessage": ...}
}


def _outfile(log):
    (line,) = [ln for ln in log.splitlines() if ln.startswith("lambda invoke")]
    return line.split()[-1]


def _assert_no_response_left(run):
    assert not [p for p in os.listdir(run.tmpdir) if p.startswith("lambda-response")], \
        os.listdir(run.tmpdir)


def test_pinned_function_error_stops_and_never_reads_the_parameter(workshop):
    fx = LAMBDA["function-error"]
    rc, out, log, status = workshop(fx)
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    assert status.startswith("FAILED "), (status, out)
    assert "lambda invoke" in log and "Credentials refreshed via Lambda" not in out, out
    assert '"errorMessage": "x"' in out, out  # the Lambda's answer is still shown
    assert "the Lambda of stack peeks-workshop returned no credentials" in out, out
    assert CRED_READ not in log and "python3 -m pip" not in log, log
    for line in NEVER_SAID:
        assert line not in out, (line, out)
    _assert_no_response_left(workshop)
    rc, out, log, status = workshop(fx, args=["IDC_STRICT=true"])
    assert rc == 201 and status.startswith("FAILED "), (rc, status, out)
    assert "AFTER-POST-INSTALL" not in out and CRED_READ not in log, out
    rc, out, log, status = workshop(fx, task="idc:configure")
    assert rc == 201 and status.startswith("FAILED ") and CRED_READ not in log, (rc, out)


@pytest.mark.parametrize("case", ["cli-fails", "function-error"])
def test_without_a_pin_a_failing_lambda_keeps_mains_behaviour(workshop, case):
    rc, out, log, status = workshop(LAMBDA[case], pin=None, task="idc:configure")
    assert rc == 0, out
    assert status.startswith("SUCCESS "), (status, out)
    assert "WARN: Lambda invocation did not return credentials" in out, out
    assert "returned no credentials" not in out, out
    assert CRED_READ in log, log
    assert "CONFIGURE" in out, out
    _assert_no_response_left(workshop)


@pytest.mark.parametrize("pin", ["peeks-workshop", None])
@pytest.mark.parametrize("case", sorted(LAMBDA))
def test_the_response_file_is_per_run_and_removed(workshop, case, pin):
    rc, out, log, status = workshop(LAMBDA[case], pin=pin, task="install")
    path = _outfile(log)
    assert not path.endswith("/lambda-response.json"), log  # not the fixed name before r22
    assert path.startswith(f"{workshop.tmpdir}/lambda-response."), log
    assert not os.path.exists(path), path
    _assert_no_response_left(workshop)
    rc2, _, log2, _ = workshop(LAMBDA[case], pin=pin, task="install")
    assert _outfile(log2) != path and (rc2, status[:7]) == (rc, status[:7]), (log, log2)


@pytest.mark.parametrize("pin", ["peeks-workshop", None])
def test_a_failed_mktemp_is_read_as_no_credentials(workshop, pin):
    (workshop.bindir / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (workshop.bindir / "mktemp").chmod(0o755)
    rc, out, log, status = workshop(LAMBDA["ok"], pin=pin, task="install")
    assert rc == 0 and "AFTER-POST-INSTALL" in out, out
    assert "lambda invoke" not in log, log
    assert "WARN: Lambda invocation did not return credentials" in out, out
    if pin:
        assert status.startswith("FAILED ") and CRED_READ not in log, (status, log)
    else:
        assert status.startswith("SUCCESS ") and CRED_READ in log, (status, log)
