"""Hermetic tests for the empty identityCenter.adminGroupId guard in kind-kro-ack `hub:claim`.

hub:claim always enables the Argo CD capability and maps adminGroupId to ADMIN. Root
`task install` validates the config first, but `task kind-kro-ack:hub:claim` and
`task kind-kro-ack:install` do not, and the schema accepts a string of spaces. An empty value
must stop the task before any kubectl call; a set value must reach the claim unchanged.

go-task runs the real task from a copy of the repo layout. `aws`, `kubectl` and `curl` are
fakes: kubectl records its calls and the manifests it is given. No AWS, no cluster, no network.

Run:  python -m pytest workshop/scripts/tests/test_hub_claim_admin_group_guard.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
TASK = shutil.which("task")
GROUP = "11111111-2222-3333-4444-555555555555"

pytestmark = pytest.mark.skipif(not (TASK and shutil.which("yq")), reason="go-task and yq required")

CONFIG = """aws: {region: us-west-2, accountId: "111122223333"}
repo: {url: "https://example.com/acme/appmod", revision: main, basepath: gitops}
resourcePrefix: acme
"""
HUB = "hub: {clusterName: acme-hub}\n"
HUB_EXISTING_VPC = "hub: {clusterName: acme-hub, network: {vpcId: vpc-1, subnetIds: [s-1, s-2]}}\n"
IDC = """identityCenter:
  instanceArn: arn:aws:sso:::instance/ssoins-1111111111111111
  region: us-west-2
"""
FAKES = {
    "aws": """case "$1 $2" in
  "sts get-caller-identity") echo "arn:aws:sts::111122223333:assumed-role/Admin/x" ;;
esac
""",
    "kubectl": """echo "$*" >> "$FAKE_LOG_DIR/kubectl.log"
if [ "$1" = apply ]; then { echo "---"; cat; } >> "$FAKE_LOG_DIR/applied.yaml"; fi
""",
    "curl": "exit 1\n",  # the Taskfile's IMDS probe
}


def _claim(tmp_path, identity_center, hub=HUB):
    """Run kind-kro-ack:hub:claim; return (result, kubectl calls, applied manifests)."""
    root = tmp_path / "repo"
    root.mkdir()
    shutil.copy(os.path.join(REPO, "Taskfile.yaml"), root / "Taskfile.yaml")
    shutil.copytree(os.path.join(REPO, "cluster-providers"), root / "cluster-providers")
    shutil.copytree(os.path.join(REPO, "gitops", "addons", "registry"), root / "gitops" / "addons" / "registry")
    (root / "config.local.yaml").write_text(CONFIG + hub + identity_center)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in FAKES.items():
        (bindir / name).write_text("#!/usr/bin/env bash\n" + body)
        (bindir / name).chmod(0o755)
    calls, applied = tmp_path / "kubectl.log", tmp_path / "applied.yaml"
    calls.touch()
    applied.touch()
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_LOG_DIR=str(tmp_path))
    res = subprocess.run([TASK, "-d", str(root), "kind-kro-ack:hub:claim"],
                         env=env, capture_output=True, text=True, timeout=120)
    return res, calls.read_text().splitlines(), [d for d in yaml.safe_load_all(applied.read_text()) if d]


@pytest.mark.parametrize("identity_center", [
    pytest.param(IDC + '  adminGroupId: ""\n', id="empty"),
    pytest.param(IDC, id="missing-key"),
    pytest.param(IDC + "  adminGroupId:\n", id="null-bare"),
    pytest.param(IDC + "  adminGroupId: null\n", id="null-word"),
    pytest.param(IDC + "  adminGroupId: ~\n", id="null-tilde"),
    pytest.param(IDC + '  adminGroupId: "   "\n', id="spaces"),
    pytest.param(IDC + '  adminGroupId: "\\t"\n', id="tab"),
    pytest.param(IDC + '  adminGroupId: "\\n"\n', id="newline"),
    pytest.param("", id="no-identityCenter-block"),
])
def test_empty_admin_group_stops_before_kubectl(tmp_path, identity_center):
    res, calls, _ = _claim(tmp_path, identity_center)
    assert res.returncode != 0, res.stdout
    assert calls == [], calls
    assert "identityCenter.adminGroupId is empty in" in res.stdout, res.stdout + res.stderr
    assert "config.local.yaml" in res.stdout and "task kind-kro-ack:idc:setup" in res.stdout, res.stdout


@pytest.mark.parametrize("hub, kind", [(HUB, "EksclusterWithVpc"), (HUB_EXISTING_VPC, "EksCluster")])
def test_set_admin_group_reaches_the_claim_unchanged(tmp_path, hub, kind):
    res, _, docs = _claim(tmp_path, IDC + f'  adminGroupId: "{GROUP}"\n', hub)
    assert res.returncode == 0, res.stdout + res.stderr
    (claim,) = [d for d in docs if d.get("apiVersion") == "kro.run/v1alpha1"]
    assert claim["kind"] == kind
    assert claim["spec"]["argocdCapability"] == {
        "enabled": "true", "idcInstanceArn": "arn:aws:sso:::instance/ssoins-1111111111111111",
        "idcRegion": "us-west-2", "adminGroupId": GROUP}
