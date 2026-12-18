"""Hermetic test: a Keycloak image change recreates the StatefulSet instead of rolling it.

Why: Keycloak cannot run two minors in one Infinispan/JGroups cluster
(`kc.sh update-compatibility check` 26.8.2 vs 26.3.3 metadata: "Rolling Update is not
available"). The chart's PreSync hook (templates/upgrade-recreate-hook.yaml) scales the
2-replica StatefulSet to 0 when the image changes, so the new pods never meet the old ones.

The gate script is run for real against a fake `kubectl` that replays a cluster state.

Run:  python -m pytest workshop/scripts/tests/test_keycloak_upgrade_recreate.py -q
"""
import os
import shutil
import stat
import subprocess
import textwrap

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "keycloak")
NEW = "quay.io/keycloak/keycloak:26.8.2"
OLD = "quay.io/keycloak/keycloak:26.3.3"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def render(*sets):
    cmd = ["helm", "template", "x", CHART, "--set", "aws.cluster_name=peeks-hub",
           "--set", "global.ingress_domain_name=x.example"]
    for s in sets:
        cmd += ["--set", s]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def find(docs, kind, name):
    hits = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)} found"
    return hits[0]


@pytest.fixture(scope="module")
def docs():
    return render()


def test_build_start_and_gate_share_one_image(docs):
    sts = find(docs, "StatefulSet", "keycloak")["spec"]["template"]["spec"]
    images = {c["image"] for c in sts["initContainers"] + sts["containers"]}
    job = find(docs, "Job", "keycloak-upgrade-recreate")
    env = {e["name"]: e["value"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert images == {NEW}
    assert env["TARGET_IMAGE"] == NEW
    # One value drives all three, so an override cannot split build, start and gate.
    other = render("keycloak.image=example/kc:1")
    sts = find(other, "StatefulSet", "keycloak")["spec"]["template"]["spec"]
    assert {c["image"] for c in sts["initContainers"] + sts["containers"]} == {"example/kc:1"}
    job = find(other, "Job", "keycloak-upgrade-recreate")
    env = {e["name"]: e["value"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["TARGET_IMAGE"] == "example/kc:1"


def test_gate_is_a_presync_hook_with_scoped_rbac(docs):
    for kind in ("ServiceAccount", "Role", "RoleBinding", "Job"):
        ann = find(docs, kind, "keycloak-upgrade-recreate")["metadata"]["annotations"]
        assert ann["argocd.argoproj.io/hook"] == "PreSync"
        assert "BeforeHookCreation" in ann["argocd.argoproj.io/hook-delete-policy"]
    rules = find(docs, "Role", "keycloak-upgrade-recreate")["rules"]
    writes = [r for r in rules if set(r["verbs"]) - {"get", "list", "watch"}]
    assert writes == [{"apiGroups": ["apps"], "resources": ["statefulsets/scale"],
                       "resourceNames": ["keycloak"], "verbs": ["get", "patch", "update"]}]
    job = find(docs, "Job", "keycloak-upgrade-recreate")
    assert "ttlSecondsAfterFinished" not in job["spec"]


FAKE_KUBECTL = textwrap.dedent("""\
    #!/bin/sh
    # Replays a cluster: $STATE/sts (declared image, absent = no StatefulSet) and
    # $STATE/pods (one image per line). `scale --replicas=0` empties pods and is logged.
    echo "$*" >> "$STATE/calls"
    case "$*" in
      *"get statefulset keycloak") [ -f "$STATE/sts" ] ;;
      *"get statefulset keycloak -o jsonpath"*) cat "$STATE/sts" ;;
      *"get pods -l app=keycloak -o jsonpath"*) cat "$STATE/pods" ;;
      *"get pods -l app=keycloak -o name")
        n=0; while read -r l; do [ -n "$l" ] && n=$((n+1)) && echo "pod/keycloak-$n"; done < "$STATE/pods" ;;
      *"scale statefulset keycloak --replicas=0") : > "$STATE/pods" ;;
      *) echo "unexpected kubectl $*" >&2; exit 9 ;;
    esac
""")


def run_gate(docs, tmp_path, sts_image, pod_images):
    job = find(docs, "Job", "keycloak-upgrade-recreate")
    c = job["spec"]["template"]["spec"]["containers"][0]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
    if sts_image is not None:
        (tmp_path / "sts").write_text(sts_image)
    (tmp_path / "pods").write_text("".join(i + "\n" for i in pod_images))
    (tmp_path / "calls").write_text("")
    env = {e["name"]: e["value"] for e in c["env"]}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", STATE=str(tmp_path))
    p = subprocess.run(c["command"] + c["args"], env=env, capture_output=True, text=True,
                       timeout=60)
    scaled = "scale statefulset keycloak --replicas=0" in (tmp_path / "calls").read_text()
    return p, scaled


@pytest.mark.parametrize("sts_image,pods,want_scale", [
    (None, [], False),                 # first install: no StatefulSet yet
    (NEW, [NEW, NEW], False),          # routine sync / config-only change: rolling is safe
    (OLD, [OLD, OLD], True),           # the 26.3.3 -> 26.8.2 upgrade itself
    (NEW, [NEW, OLD], True),           # interrupted earlier roll left a mixed cluster
    (OLD, [], True),                   # retry after a scale-to-0 that already happened
])
def test_gate_recreates_only_on_image_change(docs, tmp_path, sts_image, pods, want_scale):
    p, scaled = run_gate(docs, tmp_path, sts_image, pods)
    assert p.returncode == 0, p.stdout + p.stderr
    assert scaled is want_scale, p.stdout
    if want_scale:
        assert (tmp_path / "pods").read_text() == ""
