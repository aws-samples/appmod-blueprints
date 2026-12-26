"""IDC_CONFIGURE_SKIP reaches the IDE: `setup-env` (workshop/Taskfile.yaml) writes it to
~/.bashrc.d/platform.sh, and the `argocd-refresh-token` shell function
(hack/.bashrc.d/ssm-setup-ide-logs.sh) then never runs its Identity Center fallback.

When the SSO token sign-in fails, that fallback runs scripts/configure_identity_center.py,
which re-points the account's single IAM Identity Center to this stack's Keycloak. On a
second stack (installed with IDC_CONFIGURE_SKIP=true) the sign-in fails because Identity
Center federates to the first stack's Keycloak, so the fallback would break that stack's SSO.
The self-paced template's IDE timer runs the function every 6h.

The function is sourced from the repo file and run with bash. `aws`, `kubectl`, `python3`
and `argocd` are fakes on PATH that record their calls. setup-env's cmd is read verbatim from
the Taskfile, its go-task variables filled in, and run with bash; one test also runs go-task
itself on a copy of the Taskfile (skipped if go-task, yq or jq is not on PATH). No AWS, no
network.

Run:  python -m pytest workshop/scripts/tests/test_argocd_refresh_token_idc_skip.py -q
"""
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
if not shutil.which("bash"):
    pytest.skip("bash not available", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
FUNCTIONS = os.path.join(REPO, "hack", ".bashrc.d", "ssm-setup-ide-logs.sh")
TASKFILE = os.path.join(REPO, "workshop", "Taskfile.yaml")
TASK = shutil.which("task")
TEMPLATE_VAR = re.compile(r'\{\{\s*\.([A-Z0-9_]+)\s*(?:\|\s*default\s+"([^"]*)"\s*)?\}\}')
NOTICE = "IDC_CONFIGURE_SKIP=true: IDC-Keycloak federation not reconfigured, IAM Identity Center not touched."
FAKES = {
    "aws": """echo "aws $*" >> "$FAKE_LOG"
case "$1 $2" in
  "eks describe-capability") echo "https://argocd-0123abcd.eks-capabilities.us-west-2.amazonaws.com" ;;
  "sso-admin list-instances") echo "arn:aws:sso:::instance/ssoins-1111111111111111" ;;
  "cloudfront list-distributions") echo "d111111abcdef8.cloudfront.net" ;;
  "grafana list-workspaces") echo "g-0123456789" ;;
  "grafana describe-workspace") echo "g-0123456789.grafana-workspace.us-west-2.amazonaws.com" ;;
  "secretsmanager get-secret-value")
    echo '{"user_password":"not-a-real-password","keycloak_admin_password":"not-a-real-admin","git_token":"glpat-not-a-real-token"}' ;;
  *) echo "unexpected aws call: $*" >&2; exit 1 ;;
esac""",
    "kubectl": """echo "kubectl $*" >> "$FAKE_LOG"
case "$*" in
  *"get secret keycloak-config "*) printf '%s' "$(printf not-a-real-admin | base64)" ;;
  *"get secret acme-hub-cluster "*) echo "d111111abcdef8.cloudfront.net" ;;
  *) echo "unexpected kubectl call: $*" >&2; exit 1 ;;
esac""",
    "python3": """echo "python3 ${1##*/} ${*:2}" >> "$FAKE_LOG"
case "${1##*/}" in
  argocd_token_automation.py)
    if [ -n "${FAKE_TOKEN:-}" ]; then echo "$FAKE_TOKEN"; else echo "Failed to retrieve token" >&2; exit 1; fi ;;
  configure_identity_center.py) echo "IDC configured" ;;
  *) echo "unexpected python3 call: $*" >&2; exit 1 ;;
esac""",
    "argocd": 'echo "argocd $1" >> "$FAKE_LOG"',
}
SETUP_ENV_VARS = {"C_OK": "", "C_RESET": "", "CF_DOMAIN": "d111111abcdef8.cloudfront.net",
                  "GIT_DOMAIN_VAR": "", "ARGOCD_URL": "https://argocd-0123abcd.example.com",
                  "USER_PASSWORD": "not-a-real-password", "KC_ADMIN_PASSWORD": "not-a-real-admin",
                  "AWS_REGION": "us-west-2", "AWS_ACCOUNT_ID": "111122223333",
                  "RESOURCE_PREFIX": "acme", "HUB_CLUSTER_NAME": "acme-hub",
                  "ROOT_DIR": os.path.join(REPO, "workshop")}
CONFIG = """aws: {region: us-west-2, accountId: "111122223333"}
hub: {clusterName: acme-hub}
domain: d111111abcdef8.cloudfront.net
resourcePrefix: acme
"""


def _env(tmp_path, **extra):
    bindir, home = tmp_path / "bin", tmp_path / "home"
    bindir.mkdir(exist_ok=True)
    (home / ".bashrc.d").mkdir(parents=True, exist_ok=True)
    for name, body in FAKES.items():
        (bindir / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
        (bindir / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {k: v for k, v in os.environ.items() if k not in ("IDC_CONFIGURE_SKIP", "FAKE_TOKEN")}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(home), FAKE_LOG=str(log),
               WORKSPACE_PATH=str(tmp_path), WORKING_REPO="repo", RESOURCE_PREFIX="acme",
               AWS_REGION="us-west-2", USER1_PASSWORD="not-the-right-password", **extra)
    return env, log, home / ".bashrc.d" / "platform.sh"


def _bash(tmp_path, script, env):
    (tmp_path / "run.sh").write_text(script)
    return subprocess.run(["bash", str(tmp_path / "run.sh")], env=env, capture_output=True,
                          text=True, timeout=60)


def _functions(tmp_path):
    """A copy of the functions file with every /tmp/ path moved under tmp_path, so a test writes
    nothing outside its own directory (the function logs to /tmp/argocd-token-debug.log)."""
    (tmp_path / "tmp").mkdir(exist_ok=True)
    copy = tmp_path / "ssm-setup-ide-logs.sh"
    copy.write_text(open(FUNCTIONS).read().replace("/tmp/", f"{tmp_path}/tmp/"))
    return copy


def _refresh(tmp_path, preamble="", **extra):
    """Run `argocd-refresh-token` in a fresh bash; returns (result, recorded calls)."""
    env, log, _ = _env(tmp_path, **extra)
    res = _bash(tmp_path, f'{preamble}\nsource "{_functions(tmp_path)}"\nargocd-refresh-token\n', env)
    return res, log.read_text().splitlines()


def _idc_calls(calls):
    return [c for c in calls if c.startswith(("aws sso-admin", "aws identitystore", "kubectl"))
            or "configure_identity_center.py" in c]


def test_knob_skips_the_identity_center_fallback(tmp_path):
    res, calls = _refresh(tmp_path, IDC_CONFIGURE_SKIP="true")
    assert res.returncode == 1, res.stderr
    # it still tries a token, once, and touches nothing of Identity Center
    assert sum("argocd_token_automation.py" in c for c in calls) == 1, calls
    assert _idc_calls(calls) == [], calls
    assert NOTICE in res.stderr and "set USER1_PASSWORD" in res.stderr, res.stderr
    assert "Running IDC-Keycloak federation setup" not in res.stderr


def test_knob_still_gets_a_token(tmp_path):
    res, calls = _refresh(tmp_path, IDC_CONFIGURE_SKIP="true", FAKE_TOKEN="not-a-real-token")
    assert res.returncode == 0, res.stderr
    assert "ArgoCD token refreshed" in res.stdout
    assert _idc_calls(calls) == [] and NOTICE not in res.stderr, (calls, res.stderr)


@pytest.mark.parametrize("knob", [None, "false"])
def test_without_knob_the_fallback_still_configures_identity_center(tmp_path, knob):
    extra = {"IDC_CONFIGURE_SKIP": knob} if knob else {}
    res, calls = _refresh(tmp_path, **extra)
    assert res.returncode == 1, res.stderr  # the fake's retry fails too
    assert "aws sso-admin list-instances --region us-west-2 --query Instances[0].InstanceArn --output text" in calls
    (idc,) = [c for c in calls if "configure_identity_center.py" in c]
    assert "--instance-id 1111111111111111" in idc and "--keycloak-dns d111111abcdef8.cloudfront.net" in idc
    assert sum("argocd_token_automation.py" in c for c in calls) == 2, calls
    assert "Running IDC-Keycloak federation setup" in res.stderr and NOTICE not in res.stderr


def _setup_env(tmp_path, **task_vars):
    """setup-env's cmd, verbatim from the Taskfile, with its go-task variables filled in."""
    (block,) = yaml.safe_load(open(TASKFILE))["tasks"]["setup-env"]["cmds"]
    values = dict(SETUP_ENV_VARS, **task_vars)

    def fill(m):
        name, default = m.group(1), m.group(2)
        return values[name] if name in values else (default if default is not None else "")

    script = TEMPLATE_VAR.sub(fill, block)
    assert "{{" not in script, re.findall(r"\{\{[^}]*\}\}", script)
    env, _, platform_sh = _env(tmp_path)
    res = _bash(tmp_path, script, env)
    assert res.returncode == 0, res.stderr
    return platform_sh.read_text()


def test_setup_env_persists_the_knob_for_the_ide_shell(tmp_path):
    out = _setup_env(tmp_path, IDC_CONFIGURE_SKIP="true")
    assert re.findall(r"^export IDC_CONFIGURE_SKIP=.*$", out, re.M) == ['export IDC_CONFIGURE_SKIP="true"']
    out = _setup_env(tmp_path, IDC_CONFIGURE_SKIP="true")  # a re-run keeps one line
    assert out.count("IDC_CONFIGURE_SKIP") == 1
    # ...so a new IDE shell (or the template's token timer, which sources platform.sh) skips
    res, calls = _refresh(tmp_path, preamble='source "$HOME/.bashrc.d/platform.sh"')
    assert res.returncode == 1 and _idc_calls(calls) == [] and NOTICE in res.stderr, (calls, res.stderr)


@pytest.mark.parametrize("knob", [None, "false"])
def test_setup_env_without_knob_writes_nothing(tmp_path, knob):
    out = _setup_env(tmp_path, **({"IDC_CONFIGURE_SKIP": knob} if knob else {}))
    assert "export USER1_PASSWORD=" in out and "IDC_CONFIGURE_SKIP" not in out


@pytest.mark.skipif(not (TASK and shutil.which("yq") and shutil.which("jq")),
                    reason="needs go-task, yq and jq on PATH")
def test_setup_env_persists_the_knob_under_go_task(tmp_path):
    ws = tmp_path / "workshop"
    ws.mkdir()
    shutil.copy(TASKFILE, ws / "Taskfile.yaml")
    (ws / "scripts").mkdir()
    shutil.copy(os.path.join(REPO, "workshop", "scripts", "resolve-grafana-url.sh"), ws / "scripts")
    (tmp_path / "config.local.yaml").write_text(CONFIG)
    for args, extra, persisted in ((["setup-env", "IDC_CONFIGURE_SKIP=true"], {}, True),  # CLI form
                                   (["setup-env"], {"IDC_CONFIGURE_SKIP": "true"}, True),  # env form
                                   (["setup-env"], {}, False)):
        env, _, platform_sh = _env(tmp_path, **extra)
        if platform_sh.exists():
            platform_sh.unlink()
        res = subprocess.run([TASK, "-d", str(ws), *args], env=env, capture_output=True,
                             text=True, timeout=120)
        assert res.returncode == 0, res.stdout + res.stderr
        out = platform_sh.read_text()
        assert "export USER1_PASSWORD=" in out, out
        assert ('export IDC_CONFIGURE_SKIP="true"' in out) == persisted, (args, extra)


# ---------------------------------------------------------------- idc:configure runs in the CodeBuild install
# Remote install (config privilegedSteps: external on the IDE): the IDE role has no sso/identitystore
# right, so the IDE must never try to (re)configure Identity Center.
NOTICE_REMOTE = "IDC_CONFIGURE_REMOTE=true: Identity Center is configured by the CodeBuild install"


def test_remote_knob_skips_the_identity_center_fallback(tmp_path):
    res, calls = _refresh(tmp_path, IDC_CONFIGURE_REMOTE="true")
    assert res.returncode == 1, res.stderr
    assert sum("argocd_token_automation.py" in c for c in calls) == 1, calls
    assert _idc_calls(calls) == [], calls
    assert NOTICE_REMOTE in res.stderr and "idc-status" in res.stderr, res.stderr
    assert "Running IDC-Keycloak federation setup" not in res.stderr


def test_remote_knob_still_gets_a_token(tmp_path):
    res, calls = _refresh(tmp_path, IDC_CONFIGURE_REMOTE="true", FAKE_TOKEN="not-a-real-token")
    assert res.returncode == 0, res.stderr
    assert _idc_calls(calls) == [] and NOTICE_REMOTE not in res.stderr, (calls, res.stderr)


def test_setup_env_marks_the_ide_when_the_install_is_remote(tmp_path):
    # only install:ide passes IDC_CONFIGURE_REMOTE=true; a config with privilegedSteps: external
    # alone (install:codebuild of #1296, which runs idc:configure on the IDE) must not mark it
    out = _setup_env(tmp_path, IDC_CONFIGURE_REMOTE="true")
    assert re.findall(r"^export IDC_CONFIGURE_REMOTE=.*$", out, re.M) == ['export IDC_CONFIGURE_REMOTE="true"']
    # ...and a new IDE shell then leaves Identity Center alone
    res, calls = _refresh(tmp_path, preamble='source "$HOME/.bashrc.d/platform.sh"')
    assert res.returncode == 1 and _idc_calls(calls) == [] and NOTICE_REMOTE in res.stderr, (calls, res.stderr)


def test_setup_env_does_not_mark_an_offload_only_install(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(CONFIG + "privilegedSteps: external\n")
    assert "IDC_CONFIGURE_REMOTE" not in _setup_env(tmp_path, CONFIG_FILE=str(cfg))


def test_setup_env_does_not_mark_an_inline_install(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(CONFIG)
    assert "IDC_CONFIGURE_REMOTE" not in _setup_env(tmp_path, CONFIG_FILE=str(cfg))


def test_install_ide_is_the_only_caller_that_marks_the_ide():
    tasks = yaml.safe_load(open(TASKFILE))["tasks"]
    step = [c for c in tasks["install:ide"]["cmds"] if isinstance(c, dict) and c.get("task") == "setup-env"]
    assert step and step[0]["vars"]["IDC_CONFIGURE_REMOTE"] == "true", step
    for name in ("install", "install:codebuild"):
        for c in tasks[name]["cmds"]:
            assert not (isinstance(c, dict) and c.get("task") == "setup-env" and "IDC_CONFIGURE_REMOTE" in (c.get("vars") or {})), name


# ---------------------------------------------------------------- the fallback's two regions
# Identity Center can live in another region than the workshop stack (identityCenter.region in
# config.local.yaml). The fallback looks the instance up and passes --region in Identity Center's
# region, the workshop's when the key is unset, empty or null (as idc:configure does), and always
# passes the workshop's region as --workshop-region (credentials Lambda and parameter).
YQ = shutil.which("yq")


def _fallback_regions(tmp_path, config, path=None):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    if config is not None:
        (repo / "config.local.yaml").write_text(config)
    env, log, _ = _env(tmp_path)
    if path:
        env["PATH"] = f"{tmp_path / 'bin'}:{path}"
    res = _bash(tmp_path, f'source "{_functions(tmp_path)}"\nargocd-refresh-token\n', env)
    calls = log.read_text().splitlines()
    (lookup,) = [c for c in calls if c.startswith("aws sso-admin list-instances")]
    (idc,) = [c for c in calls if "configure_identity_center.py" in c]
    return res, lookup, idc


@pytest.mark.skipif(not YQ, reason="needs yq on PATH")
@pytest.mark.parametrize("config, expected", [
    ("identityCenter:\n  region: eu-west-1\n", "eu-west-1"),         # set, differs from the workshop's
    ("aws: {region: us-west-2}\n", "us-west-2"),                        # key unset
    ("identityCenter:\n  region: null\n", "us-west-2"),                # null
    ("identityCenter:\n  region: \"\"\n", "us-west-2"),              # empty
    (None, "us-west-2"),                                                 # no config file
])
def test_fallback_uses_the_identity_center_region(tmp_path, config, expected):
    res, lookup, idc = _fallback_regions(tmp_path, config)
    assert f" --region {expected} " in f"{lookup} ", lookup
    assert f"--region {expected} --workshop-region us-west-2 " in idc, idc
    assert idc.count("--region ") == 1 and idc.count("--workshop-region ") == 1, idc
    assert "--region null" not in lookup + idc and "--region  " not in lookup + idc, (lookup, idc)


def test_fallback_without_yq_uses_the_workshop_region(tmp_path):
    # no yq on PATH: Identity Center's region cannot be read, so the workshop's is used
    bare = tmp_path / "sysbin"
    bare.mkdir()
    for tool in ("bash", "grep", "awk", "sed", "base64", "cat", "tail", "printf", "env"):
        found = shutil.which(tool)
        if found:
            (bare / tool).symlink_to(found)
    res, lookup, idc = _fallback_regions(tmp_path, "identityCenter:\n  region: eu-west-1\n",
                                         path=str(bare))
    assert " --region us-west-2 " in f"{lookup} ", lookup
    assert "--region us-west-2 --workshop-region us-west-2 " in idc, idc
