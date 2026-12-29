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
    # One attempt per sync; the deadline must cover that attempt's TIMEOUT.
    assert job["spec"]["backoffLimit"] == 0
    env = {e["name"]: e["value"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert job["spec"]["activeDeadlineSeconds"] > int(env["TIMEOUT"])
    # RollingUpdate (not OnDelete): same-image changes must still roll without a manual step.
    sts = find(docs, "StatefulSet", "keycloak")
    assert sts["spec"]["updateStrategy"] == {"type": "RollingUpdate"}


FAKE_KUBECTL = textwrap.dedent("""\
    #!/bin/sh
    # Replays a cluster: $STATE/sts (declared image, absent = no StatefulSet), $STATE/pods
    # (one image per line), $STATE/sts_error (present = `get sts` fails with Forbidden),
    # $STATE/poll_error (present = the post-scale `get pods -o name` poll fails with its text).
    # `scale --replicas=0` is logged; the pods then drain after $DRAIN name polls
    # (DRAIN=never: they never go away). Every call is logged to $STATE/calls.
    echo "$*" >> "$STATE/calls"
    case "$*" in
      *"get statefulset keycloak --ignore-not-found -o name")
        if [ -f "$STATE/sts_error" ]; then
          echo 'Error from server (Forbidden): statefulsets.apps "keycloak" is forbidden' >&2
          exit 1
        fi
        if [ -f "$STATE/sts" ]; then echo "statefulset.apps/keycloak"; fi ;;
      *"get statefulset keycloak -o jsonpath"*) cat "$STATE/sts" ;;
      *"get pods -l app=keycloak -o jsonpath"*) cat "$STATE/pods" ;;
      *"get pods -l app=keycloak -o name")
        if [ -f "$STATE/scaled" ] && [ -f "$STATE/poll_error" ]; then
          cat "$STATE/poll_error" >&2
          exit 1
        fi
        if [ -f "$STATE/scaled" ] && [ "$DRAIN" != never ]; then
          polls=$(( $(cat "$STATE/polls") + 1 )); echo "$polls" > "$STATE/polls"
          if [ "$polls" -gt "$DRAIN" ]; then : > "$STATE/pods"; fi
        fi
        n=0; while read -r l; do [ -n "$l" ] && n=$((n+1)) && echo "pod/keycloak-$n"; done < "$STATE/pods" ;;
      *"scale statefulset keycloak --replicas=0") : > "$STATE/scaled" ;;
      *) echo "unexpected kubectl $*" >&2; exit 9 ;;
    esac
""")

# The gate's poll interval, faked so the wait-loop tests run instantly and count polls.
FAKE_PAUSE = '#!/bin/sh\necho "pause $*" >> "$STATE/calls"\n'


def run_gate(docs, tmp_path, sts_image, pod_images, drain="0", timeout=None,
             sts_error=False, poll_error=None):
    job = find(docs, "Job", "keycloak-upgrade-recreate")
    c = job["spec"]["template"]["spec"]["containers"][0]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool, body in (("kubectl", FAKE_KUBECTL), ("sleep", FAKE_PAUSE)):
        f = bindir / tool
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    if sts_image is not None:
        (tmp_path / "sts").write_text(sts_image)
    if sts_error:
        (tmp_path / "sts_error").write_text("")
    if poll_error is not None:
        (tmp_path / "poll_error").write_text(poll_error + "\n")
    (tmp_path / "pods").write_text("".join(i + "\n" for i in pod_images))
    (tmp_path / "calls").write_text("")
    (tmp_path / "polls").write_text("0")
    env = {e["name"]: e["value"] for e in c["env"]}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", STATE=str(tmp_path), DRAIN=drain)
    if timeout is not None:
        env["TIMEOUT"] = timeout
    p = subprocess.run(c["command"] + c["args"], env=env, capture_output=True, text=True,
                       timeout=60)
    calls = (tmp_path / "calls").read_text().splitlines()
    scaled = any(l.endswith("scale statefulset keycloak --replicas=0") for l in calls)
    return p, scaled, calls


@pytest.mark.parametrize("sts_image,pods,want_scale", [
    (None, [], False),                 # first install: no StatefulSet yet
    (NEW, [NEW, NEW], False),          # routine sync / config-only change: rolling is safe
    (OLD, [OLD, OLD], True),           # the 26.3.3 -> 26.8.2 upgrade itself
    (NEW, [NEW, OLD], True),           # interrupted earlier roll left a mixed cluster
    (OLD, [], True),                   # retry after a scale-to-0 that already happened
])
def test_gate_recreates_only_on_image_change(docs, tmp_path, sts_image, pods, want_scale):
    p, scaled, _ = run_gate(docs, tmp_path, sts_image, pods)
    assert p.returncode == 0, p.stdout + p.stderr
    assert scaled is want_scale, p.stdout
    if want_scale:
        assert (tmp_path / "pods").read_text() == ""


def test_api_error_on_get_sts_fails_the_hook(docs, tmp_path):
    # A Forbidden (or timeout) is not NotFound: reading it as "first install" would skip the
    # scale-to-0 and let the Sync phase roll two Keycloak versions into one cluster.
    p, scaled, _ = run_gate(docs, tmp_path, OLD, [OLD, OLD], sts_error=True)
    assert p.returncode != 0, p.stdout
    assert not scaled
    assert "first install" not in p.stdout


def test_gate_waits_until_old_pods_are_gone(docs, tmp_path):
    # Pods linger for 3 polls after the scale: the gate must keep polling until they drain.
    p, scaled, calls = run_gate(docs, tmp_path, OLD, [OLD, OLD], drain="3")
    assert p.returncode == 0, p.stdout + p.stderr
    assert scaled
    polls = [l for l in calls if l.endswith("get pods -l app=keycloak -o name")]
    assert len(polls) == 4, calls
    assert sum(l.startswith("pause") for l in calls) == 3, calls
    assert calls[-1].endswith("get pods -l app=keycloak -o name")
    assert "Old Keycloak pods are gone" in p.stdout


def test_gate_fails_when_pods_never_go_away(docs, tmp_path):
    p, scaled, _ = run_gate(docs, tmp_path, OLD, [OLD, OLD], drain="never", timeout="1")
    assert scaled
    assert p.returncode != 0, p.stdout
    assert "still present after 1s" in p.stdout
    assert "Old Keycloak pods are gone" not in p.stdout


@pytest.mark.parametrize("err", [
    'Error from server (Forbidden): pods is forbidden',
    'Unable to connect to the server: i/o timeout',
])
def test_api_error_while_waiting_fails_the_hook(docs, tmp_path, err):
    # A failed poll is not "no pods left": concluding the drain on an API error would let the
    # Sync phase start a new-version pod next to an old one that is still running.
    p, scaled, _ = run_gate(docs, tmp_path, OLD, [OLD, OLD], drain="never", poll_error=err)
    assert scaled
    assert p.returncode != 0, p.stdout
    assert "Old Keycloak pods are gone" not in p.stdout
