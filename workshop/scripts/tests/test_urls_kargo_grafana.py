"""Hermetic go-task test: `task urls` prints the real Kargo and Grafana URLs.

Kargo is served under /kargo on the platform ingress ("/" is Langfuse). Grafana is the Amazon
Managed Grafana (AMG) workspace <prefix>-observability with its own endpoint: <ingress>/grafana
is a 404. Both providers (kind-kro-ack, kind-crossplane) carry the same printout.

Run:  python -m pytest workshop/scripts/tests/test_urls_kargo_grafana.py -q
"""
import os
import shutil
import subprocess

import pytest

TASK = shutil.which("task")
if not TASK or not shutil.which("yq") or not shutil.which("jq"):
    pytest.skip("go-task, yq and jq are needed", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

# FAKE_AMG: ok = workspace exists, none = list-workspaces returns None, denied = every
# `aws grafana` call fails (expired token), dwdenied = only describe-workspace fails,
# badep = endpoint with shell characters.
FAKE_AWS = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "eks describe-capability") echo "https://argocd.example.invalid" ;;
  "grafana list-workspaces")
    case "$FAKE_AMG" in
      denied) echo "An error occurred (ExpiredTokenException) when calling the ListWorkspaces operation" >&2; exit 254 ;;
      none) echo None ;;
      *) echo g-0123456789 ;;
    esac ;;
  "grafana describe-workspace")
    if [ "$FAKE_AMG" = dwdenied ]; then echo "An error occurred (AccessDeniedException) when calling the DescribeWorkspace operation" >&2; exit 254; fi
    if [ "$FAKE_AMG" = badep ]; then echo "g-1.example.com';touch $FAKE_PWN;'"; else echo g-0123456789.grafana-workspace.us-west-2.amazonaws.com; fi ;;
  *) echo ok ;;
esac
"""

PROVIDERS = ["kind-kro-ack", "kind-crossplane"]


def _run(tmp_path, provider, amg, task_name=None, prepare=None, prepare_bin=None, exe=None, path=None):
    r = tmp_path / "repo"
    r.mkdir()
    shutil.copy(os.path.join(REPO, "Taskfile.yaml"), r / "Taskfile.yaml")
    shutil.copytree(os.path.join(REPO, "cluster-providers"), r / "cluster-providers")
    (r / "scripts").mkdir()
    shutil.copy(os.path.join(REPO, "scripts", "install-timing.sh"), r / "scripts" / "install-timing.sh")
    shutil.copytree(os.path.join(REPO, "gitops", "addons", "registry"), r / "gitops" / "addons" / "registry")
    (r / "workshop").mkdir()
    shutil.copy(os.path.join(REPO, "workshop", "Taskfile.yaml"), r / "workshop" / "Taskfile.yaml")
    (r / "config.local.yaml").write_text(
        f"clusterProvider: {provider}\nresourcePrefix: acme\ndomain: dxyz.cloudfront.example\n"
        "aws: {region: us-west-2}\nhub: {clusterName: acme-hub}\n")
    if prepare:
        prepare(r)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "aws").write_text(FAKE_AWS)
    (bindir / "aws").chmod(0o755)
    if prepare_bin:
        prepare_bin(bindir)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = dict(os.environ, PATH=f"{bindir}:{path or os.environ['PATH']}", FAKE_AWS_LOG=str(log),
               FAKE_AMG=amg, FAKE_PWN=str(tmp_path / "pwned"), HOME=str(tmp_path), TMPDIR=str(tmp_path))
    for k in ("AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_DEFAULT_PROFILE", "KUBECONFIG"):
        env.pop(k, None)
    # The root test runs with -v so stderr logs `task: "<name>" started`. -v also echoes every
    # command (both if/else branches) to stderr, so verbose output must not be asserted on as a whole.
    verbose = ["-v"] if task_name else []
    res = subprocess.run([exe or TASK, *verbose, "-d", str(r), task_name or f"{provider}:urls"], env=env,
                         capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    return res, res.stdout + res.stderr


@pytest.mark.parametrize("provider", PROVIDERS)
def test_kargo_path_and_amg_endpoint(tmp_path, provider):
    res, out = _run(tmp_path, provider, "ok")
    assert res.returncode == 0, out
    assert "Kargo:      https://dxyz.cloudfront.example/kargo\n" in out, out
    assert ("Grafana:    https://g-0123456789.grafana-workspace.us-west-2.amazonaws.com\n") in out, out
    assert "dxyz.cloudfront.example/grafana" not in out, out
    assert "ArgoCD:     https://argocd.example.invalid" in out, out
    # still no passwords in the printout
    assert "get-secret-value" in out and "password: key" in out, out


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("amg", ["none", "denied", "dwdenied", "badep"])
def test_no_amg_prints_a_clear_fallback_not_a_404_path(tmp_path, provider, amg):
    res, out = _run(tmp_path, provider, amg)
    assert res.returncode == 0, out
    assert "Grafana:    (Amazon Managed Grafana acme-observability not found or not readable" in out, out
    assert "dxyz.cloudfront.example/grafana" not in out, out
    assert "Kargo:      https://dxyz.cloudfront.example/kargo\n" in out, out
    assert not (tmp_path / "pwned").exists(), "endpoint was evaluated by a shell"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_root_urls_dispatches_to_configured_provider(tmp_path, provider):
    # The no-AMG fallback tells the user to "re-run task urls": that root task must exist and
    # reach the provider named by clusterProvider.
    res, out = _run(tmp_path, provider, "none", task_name="urls")
    assert res.returncode == 0, out
    assert "re-run task urls once it exists" in res.stdout, out
    assert "Kargo:      https://dxyz.cloudfront.example/kargo\n" in res.stdout, out
    assert f'task: "{provider}:urls" started' in res.stderr, out


@pytest.mark.parametrize("provider", ["byoc", "terraform"])
def test_root_urls_refuses_a_provider_that_has_no_urls_task(tmp_path, provider):
    # byoc and terraform have a status task but no urls task, and the root usage line lists
    # `task urls` unqualified. Without the precondition go-task ends in a bare "task does not
    # exist" (rc 200 on go-task 3.50+), which reads as a broken repo. go-task uses 201 for
    # "precondition not met": assert the exact code so the bare error cannot come back.
    res, out = _run(tmp_path, provider, "ok", task_name="urls")
    assert res.returncode == 201, out
    assert "precondition not met" in out, out
    assert "does not exist" not in out, out
    assert f"provider {provider} has no urls task" in out, out
    # the dispatcher must not have reached the provider
    assert f'task: "{provider}:urls" started' not in res.stderr, out


def _root_urls_task_block():
    with open(os.path.join(REPO, "Taskfile.yaml")) as f:
        text = f.read()
    start = text.index("\n  urls:\n")
    end = text.index("\n  backstage-catalog:", start)
    return text[start:end]


def test_root_urls_does_not_branch_on_provider_names():
    # A shared root task must not list provider names: the precondition asks go-task whether
    # <provider>:urls exists, so a provider that adds urls needs no change here.
    block = _root_urls_task_block()
    code = "\n".join(l for l in block.splitlines() if not l.lstrip().startswith("#"))
    # the only provider name allowed is the clusterProvider default every root task shares
    code = code.replace('"kind-kro-ack"', "")
    for name in ("kind-kro-ack", "kind-crossplane", "byoc", "terraform"):
        assert name not in code, (name, block)
    assert "--list-all --json" in block and ":urls" in block, block


def test_root_urls_picks_up_a_provider_that_adds_a_urls_task(tmp_path):
    # Dynamic existence check: give byoc a urls task and the root task must dispatch to it.
    res, out = _run(tmp_path, "byoc", "ok", task_name="urls", prepare=_add_byoc_urls)
    assert res.returncode == 0, out
    assert "BYOC-URLS-OK" in res.stdout, out
    assert 'task: "byoc:urls" started' in res.stderr, out


def _add_byoc_urls(repo):
    tf = repo / "cluster-providers" / "byoc" / "Taskfile.yaml"
    subprocess.run(["yq", "-i", '.tasks.urls = {"cmds": ["echo BYOC-URLS-OK"]}', str(tf)], check=True)


# A tooling failure must not read as "this provider has no urls task": go-task hides the
# precondition's stderr, so the message is all the user sees. kind-kro-ack does have urls.
TOOLING = "tooling problem, not a missing task"


def _assert_tooling_refusal(res, out):
    assert res.returncode == 201, out
    assert TOOLING in out, out
    assert "has no urls task" not in out, out
    assert 'task: "kind-kro-ack:urls" started' not in res.stderr, out


def _failing_jq(bindir):
    (bindir / "jq").write_text("#!/usr/bin/env bash\nexit 127\n")
    (bindir / "jq").chmod(0o755)


def test_root_urls_reports_a_failing_jq_not_a_missing_task(tmp_path):
    res, out = _run(tmp_path, "kind-kro-ack", "ok", task_name="urls", prepare_bin=_failing_jq)
    _assert_tooling_refusal(res, out)
    assert "could not read the task list" in out, out


def test_root_urls_reports_a_missing_jq_not_a_missing_task(tmp_path):
    # PATH = every command on the current PATH except jq (first match wins, as in a shell).
    tools = tmp_path / "tools"
    tools.mkdir()
    for d in os.environ["PATH"].split(os.pathsep):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            src = os.path.join(d, name)
            if name != "jq" and not (tools / name).exists() and os.access(src, os.X_OK) \
                    and os.path.isfile(src):
                (tools / name).symlink_to(src)
    res, out = _run(tmp_path, "kind-kro-ack", "ok", task_name="urls", path=str(tools))
    _assert_tooling_refusal(res, out)
    assert "task urls needs jq on PATH" in out, out


def test_root_urls_works_when_task_is_invoked_by_a_relative_path(tmp_path):
    # TASK_EXE is argv[0] as typed ("./reltask"); the precondition runs from the repo root,
    # so it must resolve the path against the directory the user ran it from.
    (tmp_path / "reltask").symlink_to(TASK)
    res, out = _run(tmp_path, "kind-kro-ack", "none", task_name="urls", exe="./reltask")
    assert res.returncode == 0, out
    assert 'task: "kind-kro-ack:urls" started' in res.stderr, out


def _listing_fails(tmp_path, code=3):
    # A go-task wrapper that runs the real binary but fails on --list-all. exec -a keeps
    # argv[0], so TASK_EXE (and the precondition's listing) is this wrapper. go-task runs
    # preconditions without pipefail, so with jq 1.6 (`jq -e` on empty input exits 0) only
    # an explicit `set -o pipefail` in the precondition catches this failure.
    w = tmp_path / "wtask"
    w.write_text(f'#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = --list-all ] && exit {code}; done\n'
                 f'exec -a "$0" "{TASK}" "$@"\n')
    w.chmod(0o755)
    return str(w)


@pytest.mark.parametrize("provider", ["byoc", "kind-kro-ack"])
def test_root_urls_reports_a_failing_listing_not_a_missing_task(tmp_path, provider):
    res, out = _run(tmp_path, provider, "ok", task_name="urls", exe=_listing_fails(tmp_path))
    assert res.returncode == 201, out
    assert "could not read the task list" in out, out
    assert TOOLING in out, out
    assert "has no urls task" not in out, out
    assert "does not exist" not in out, out
    assert f'task: "{provider}:urls" started' not in res.stderr, out
