"""secrets-manager:seed-secrets reads <hub>/keycloak seconds after it was created. Secrets
Manager is eventually consistent, so that first read can answer ResourceNotFoundException
(a production install aborted on it, exit 254). The read retries that one error, and only it.

Runs the read prefix of the real task (both providers) under go-task, with a fake `aws`.

Run:  python -m pytest workshop/scripts/tests/test_seed_secrets_read_after_write.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PROVIDERS = ["kind-kro-ack", "kind-crossplane"]
END = 'USER_PASS=$(echo "$KC_JSON" | jq -r .user_password)'

FAKE_AWS = r"""#!/bin/sh
n=$(cat "$COUNT" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$COUNT"
if [ "$n" -le "$FAIL_TIMES" ]; then
  echo "An error occurred ($FAIL_CODE) when calling the GetSecretValue operation: boom" >&2
  exit 254
fi
echo '{"user_password":"pw-1"}'
"""


def _prefix(provider):
    doc = yaml.safe_load(open(os.path.join(REPO, "cluster-providers", provider, "Taskfile.yaml")))
    (cmd,) = doc["tasks"]["secrets-manager:seed-secrets"]["cmds"]
    assert END in cmd, provider
    return cmd[: cmd.index(END) + len(END)] + '\necho "USER_PASS=$USER_PASS"\n'


def _run(tmp_path, provider, fail_times, code="ResourceNotFoundException"):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "aws").write_text(FAKE_AWS)
    (b / "sleep").write_text("#!/bin/sh\nexit 0\n")  # no real waiting in the test
    for f in ("aws", "sleep"):
        (b / f).chmod(0o755)
    # Both providers run their Taskfile with `set: [errexit, nounset, pipefail]`, so the
    # snippet has to be driven the same way or the test is laxer than the install (review #1341).
    doc = {"version": "3", "set": ["errexit", "nounset", "pipefail"],
           "vars": {"HUB_CLUSTER_NAME": "acme-hub", "AWS_REGION": "us-west-2"},
           "tasks": {"t": {"cmds": [_prefix(provider)]}}}
    (tmp_path / "Taskfile.yml").write_text(yaml.safe_dump(doc, sort_keys=False))
    env = dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", COUNT=str(tmp_path / "count"),
               FAIL_TIMES=str(fail_times), FAIL_CODE=code)
    r = subprocess.run([shutil.which("task"), "-d", str(tmp_path), "t"], env=env,
                       capture_output=True, text=True, timeout=60)
    calls = int((tmp_path / "count").read_text())
    return r, calls


needs_task = pytest.mark.skipif(not (shutil.which("task") and shutil.which("jq")), reason="needs go-task and jq")


@needs_task
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("fail_times", [0, 1, 5, 23])
def test_read_retries_a_not_yet_visible_secret(tmp_path, provider, fail_times):
    r, calls = _run(tmp_path, provider, fail_times)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "USER_PASS=pw-1" in r.stdout
    assert calls == fail_times + 1


@needs_task
@pytest.mark.parametrize("provider", PROVIDERS)
def test_read_gives_up_after_the_bound(tmp_path, provider):
    r, calls = _run(tmp_path, provider, 100)
    assert r.returncode != 0
    assert calls == 24
    assert "still not readable" in r.stderr


@needs_task
@pytest.mark.parametrize("provider", PROVIDERS)
def test_any_other_error_fails_at_once(tmp_path, provider):
    r, calls = _run(tmp_path, provider, 100, code="AccessDeniedException")
    assert r.returncode != 0
    assert calls == 1
    assert "AccessDeniedException" in r.stderr
