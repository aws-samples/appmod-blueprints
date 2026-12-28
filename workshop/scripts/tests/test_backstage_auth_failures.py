"""Hermetic tests for a Backstage login that fails (scripts/validation/backstage-auth.sh).

set -e is ignored on the call paths that matter (`|| true`, an `if` condition), so a login
used to run on after a failed step and end in an empty token or a Python traceback. These
tests pin that:

1. a login that fails at any step names that step on stderr, exits 1, requests nothing
   further, and prints no password, token, URL or page;
2. answers that are unusual but valid still log in, also with a grep that has no -P;
3. the callers keep their contract: a sourcing shell survives with an empty BS_TOKEN,
   backstage_template_status prints one HTTP code, and backstage_scaffolder exits 1
   (2 means the POST was refused) without a POST.

Run:  python -m pytest workshop/scripts/tests/test_backstage_auth_failures.py -q
"""
import json
import os
import shutil
import subprocess
import urllib.parse

import pytest

from test_backstage_auth_tmpdir import BSAUTH, SHELLS, run_exec, run_sourced, setup, steps

SETUP = "login setup"
S1 = "login step 1 (open Backstage)"
S2 = "login step 2 (start OIDC)"
S3 = "login step 3 (get the Keycloak login page)"
S4 = "login step 4 (submit credentials)"
S5 = "login step 5 (Backstage callback)"
S6 = "login step 6 (read the token)"


def frame(payload):
    """A Backstage callback page: the URL-encoded JSON payload inside the page's script."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return f"<script>decodeURIComponent('{urllib.parse.quote(text)}')</script>"


def identity(value):
    return frame({"response": {"backstageIdentity": value}})


REDIRECT = "HTTP/2 302\r\n"
# id: (message, last step requested, {file: content}). See answer.<step> and exit.<step>
# in the fake curl.
FAILURES = {
    "1-unreachable": (S1, 1, {"exit.1": "7"}),
    "1-bad-host": (S1, 1, {"exit.1": "6"}),
    "2-unreachable": (S2, 2, {"exit.2": "7"}),
    "2-no-redirect": (S2, 2, {"answer.2": "HTTP/2 503\r\nx-id: SECRET-ID\r\n"}),
    "2-empty-headers": (S2, 2, {"answer.2": ""}),
    "2-empty-location": (S2, 2, {"answer.2": REDIRECT + "Location:\r\n"}),
    "2-blank-location": (S2, 2, {"answer.2": REDIRECT + "location:  \r\n"}),
    "3-unreachable": (S3, 3, {"exit.3": "6"}),
    "3-empty-page": (S3, 3, {"answer.3": ""}),
    "3-no-page": (S3, 3, {"exit.3": "0"}),
    "3-no-form": (S3, 3, {"answer.3": "<html>SECRET-PAGE</html>"}),
    "3-empty-action": (S3, 3, {"answer.3": '<form action="">SECRET-PAGE'}),
    "4-unreachable": (S4, 4, {"exit.4": "7"}),
    "4-wrong-password": (S4, 4, {"answer.4": "HTTP/2 200\r\nset-cookie: a=SECRET-COOKIE\r\n"}),
    "4-empty-location": (S4, 4, {"answer.4": REDIRECT + "Location: \r\n"}),
    "5-unreachable": (S5, 5, {"exit.5": "7"}),
    "5-empty-page": (S5, 5, {"answer.5": ""}),
    "6-no-payload": (S6, 5, {"answer.5": "<html>SECRET-PAGE</html>"}),
    "6-empty-payload": (S6, 5, {"answer.5": "decodeURIComponent('')SECRET-PAGE"}),
    "6-not-json": (S6, 5, {"answer.5": frame('{"token": "SECRET-TOKEN')}),
    "6-not-an-object": (S6, 5, {"answer.5": frame(["SECRET-TOKEN"])}),
    "6-error-payload": (S6, 5, {"answer.5": frame({"error": {"message": "SECRET-ERROR"}})}),
    "6-null-response": (S6, 5, {"answer.5": frame({"response": None, "x": "SECRET"})}),
    "6-null-identity": (S6, 5, {"answer.5": identity(None)}),
    "6-no-token": (S6, 5, {"answer.5": identity({"id": "SECRET-ID"})}),
    "6-empty-token": (S6, 5, {"answer.5": identity({"token": ""})}),
    "6-blank-token": (S6, 5, {"answer.5": identity({"token": " "})}),
    "6-token-not-text": (S6, 5, {"answer.5": identity({"token": {"a": "SECRET-TOKEN"}})}),
    "6-binary-page": (S6, 5, {"answer.5": b"\xff\xfe\x00SECRET-PAGE"}),
}
CALLER_CASES = ["1-unreachable", "2-no-redirect", "3-no-form", "4-wrong-password", "5-unreachable", "6-error-payload"]


def failing(tmp_path, case):
    message, last, files = FAILURES[case]
    env, td = setup(tmp_path)
    env["USER1_PASSWORD"] = "SECRET-PASSWORD"
    for name, content in files.items():
        (tmp_path / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    return env, td, message, [str(n) for n in range(1, last + 1)]


def check_failure(tmp_path, r, td, message, requested):
    named = [line for line in r.stderr.splitlines() if line.startswith("backstage-auth: login ")]
    assert len(named) == 1 and named[0].startswith(f"backstage-auth: {message} failed: "), r.stderr
    assert "SECRET" not in r.stdout + r.stderr, (r.stdout, r.stderr)
    assert "Traceback" not in r.stderr, r.stderr
    assert steps(tmp_path) == requested, "a later step ran after the failure"
    assert not (tmp_path / "bad-urls.log").exists()
    assert os.listdir(td) == [], "login files left behind"


def run_caller(tmp_path, shell, env, expr):
    """Source the helper as the prewarm tasks do (output discarded), then run expr."""
    return subprocess.run([shell, "-c", f'. "$1" >/dev/null 2>&1; : > "$FAKE_T/steps.log"; set +e; {expr}', "_", BSAUTH],
                          env=env, capture_output=True, text=True, timeout=60)


# ── A failed login names its step ──────────────────────────────────────────────────────
@pytest.mark.parametrize("case", FAILURES)
@pytest.mark.parametrize("shell", SHELLS)
def test_failed_step_is_named_when_sourced(tmp_path, shell, case):
    env, td, message, requested = failing(tmp_path, case)
    r = run_sourced(shell, env)
    assert (r.returncode, r.stdout) == (0, "tok=[]\n"), (r.stdout, r.stderr)
    assert "no Backstage token (check BACKSTAGE_URL and USER1_PASSWORD); BS_TOKEN is empty" in r.stderr
    check_failure(tmp_path, r, td, message, requested)


@pytest.mark.parametrize("case", FAILURES)
def test_failed_step_exits_1_when_executed(tmp_path, case):
    env, td, message, requested = failing(tmp_path, case)
    r = run_exec(env)
    assert (r.returncode, r.stdout) == (1, ""), (r.stdout, r.stderr)
    check_failure(tmp_path, r, td, message, requested)


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize("name", ["BACKSTAGE_URL", "USER1_PASSWORD"])
@pytest.mark.parametrize("shell", SHELLS)
def test_missing_setting_stops_before_any_request(tmp_path, shell, name, value):
    env, td = setup(tmp_path)
    del env[name]
    if value is not None:
        env[name] = value
    r = run_sourced(shell, env)
    assert (r.returncode, r.stdout) == (0, "tok=[]\n"), (r.stdout, r.stderr)
    check_failure(tmp_path, r, td, SETUP, [])


# ── Unusual but valid answers still log in ─────────────────────────────────────────────
@pytest.mark.parametrize("name", ["location: ", "Location: ", "LOCATION: ", "Location:", "Location:\t"])
@pytest.mark.parametrize("shell", SHELLS)
def test_location_header_spelling(tmp_path, shell, name):
    env, _ = setup(tmp_path)
    for step, url in (("2", "https://kc.example/auth?state=SECRET-STATE"),
                      ("4", "https://bs.example/api/auth/keycloak-oidc/handler/frame?code=SECRET-CODE")):
        (tmp_path / f"answer.{step}").write_bytes(f"HTTP/1.1 302\r\n{name}{url}\r\n".encode())
    r = run_sourced(shell, env)
    assert "tok=[TOK]" in r.stdout, (r.stdout, r.stderr)


@pytest.mark.parametrize("shell", SHELLS)
def test_complete_callback_page_is_used_when_curl_reports_an_error(tmp_path, shell):
    # E.g. curl exit 56: the connection was reset after the whole page had arrived.
    env, _ = setup(tmp_path)
    (tmp_path / "answer.5").write_text(identity({"token": "TOK"}))
    (tmp_path / "exit.5").write_text("56")
    r = run_sourced(shell, env)
    assert "tok=[TOK]" in r.stdout, (r.stdout, r.stderr)


@pytest.mark.parametrize("shell", SHELLS)
def test_login_works_without_grep_perl_regex(tmp_path, shell):
    # BSD grep (macOS) has no -P. This fake stands in for it; it is not a run on macOS.
    env, _ = setup(tmp_path)
    fake = tmp_path / "bin" / "grep"
    fake.write_text('#!/usr/bin/env bash\n'
                    'case "$1" in --perl-regexp|-[!-]*P*|-P*) echo "grep: invalid option -- P" >&2; exit 2 ;; esac\n'
                    f'exec "{shutil.which("grep")}" "$@"\n')
    os.chmod(fake, 0o755)
    r = run_sourced(shell, env)
    assert "tok=[TOK]" in r.stdout, (r.stdout, r.stderr)


# ── The callers after a failed login ───────────────────────────────────────────────────
@pytest.mark.parametrize("case", CALLER_CASES)
@pytest.mark.parametrize("shell", SHELLS)
def test_template_status_prints_401_and_names_the_step(tmp_path, shell, case):
    env, td, message, requested = failing(tmp_path, case)
    r = run_caller(tmp_path, shell, env, "backstage_template_status")
    assert (r.returncode, r.stdout) == (0, "401\n"), (r.stdout, r.stderr)
    check_failure(tmp_path, r, td, message, requested)


@pytest.mark.parametrize("shell", SHELLS)
def test_template_status_is_quiet_after_a_good_login(tmp_path, shell):
    env, _ = setup(tmp_path)
    r = run_caller(tmp_path, shell, env, "backstage_template_status")
    assert (r.returncode, r.stdout, r.stderr) == (0, "200\n", "")


@pytest.mark.parametrize("case", CALLER_CASES)
@pytest.mark.parametrize("expr", ["CALL", "if CALL; then exit 0; else exit $?; fi"], ids=["plain", "condition"])
@pytest.mark.parametrize("shell", SHELLS)
def test_scaffolder_exits_1_without_a_post(tmp_path, shell, expr, case):
    # The prewarm tasks retry on exit code 2 (POST refused), so a failed login must not use it.
    env, td, message, requested = failing(tmp_path, case)
    r = run_caller(tmp_path, shell, env, expr.replace("CALL", "backstage_scaffolder template:default/t '{}'"))
    assert (r.returncode, r.stdout) == (1, ""), (r.returncode, r.stdout, r.stderr)
    assert not (tmp_path / "scaffolder.log").exists(), "the POST ran without a token"
    check_failure(tmp_path, r, td, message, requested)
