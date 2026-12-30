"""Hermetic tests for kind-kro-ack `hub:destroy-addons` step 7 (#1335): the AWS Load
Balancer Controller outlives the addons whose Ingresses it fronts with an ALB.

In reverse sync-wave order the controller and its IngressClass (wave 5) went before the
Ingress owners of wave 4 (backstage, kargo) and together with those of wave 5 (jupyterhub).
An Ingress pruned after the controller keeps its finalizer, its ALB stays in AWS and only
the tag sweep finds it. Step 7 now holds the load balancer stack back and deletes it at
the first wave boundary where the controller has nothing left to delete, or at the end of
step 7 after a bounded wait.

Steps 7-10 are read verbatim from cluster-providers/kind-kro-ack/Taskfile.yaml and run
under go-task with the fake `kubectl` of test_destroy_addons_nodepools.py, extended with
Ingresses, Services and TargetGroupBindings. In the fake, an Ingress is removed with its
ALB when its owner is pruned while the controller's Application exists, and is logged as
orphaned otherwise. The Ingress owners are found from the repo (every addon whose chart
renders `kind: Ingress`), not from a list of names. No cluster, no network.

Run:  python -m pytest workshop/scripts/tests/test_destroy_addons_lbc_order.py -q
Set DESTROY_ADDONS_TASKFILE=<path> to run the same checks against another Taskfile.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml")

sys.path.insert(0, os.path.dirname(__file__))
import test_destroy_addons_nodepools as base  # noqa: E402

TASK = shutil.which("task")
LBC, CLASS = "aws-load-balancer-controller", "ingress-class-alb"
POD_IDENTITY = "ack-pod-identities"  # holds the controller's IAM role (LBCPodIdentityRole)

LB_FAKE = base.FAKE_KUBECTL.replace(
    'kind = "appset" if kind.startswith("applicationset") else "app"\n',
    'RAW = kind\n'
    'kind = "appset" if kind.startswith("applicationset") else "app"\n', 1,
).replace(
    'def remove_app(n, why):\n',
    'K8S = {"ingress": "ingress", "ingresses": "ingress", "service": "service",\n'
    '       "services": "service", "targetgroupbindings": "tgb",\n'
    '       "targetgroupbindings.elbv2.k8s.aws": "tgb"}\n'
    'def lb_effect(owner):\n'
    '    lbc = any(x.get("owner") == "aws-load-balancer-controller" for x in st["apps"].values())\n'
    '    for ing in [i for i in st["k8s"]["ingress"] if owner and i.get("owner") == owner]:\n'
    '        if lbc:\n'
    '            st["k8s"]["ingress"].remove(ing)\n'
    '            st["k8s"]["tgb"] = [b for b in st["k8s"]["tgb"] if b.get("ingress") != ing["name"]]\n'
    '            log("alb-deleted", ing["name"], owner)\n'
    '        else:\n'
    '            log("alb-orphaned", ing["name"], owner)\n'
    'def remove_app(n, why):\n', 1,
).replace(
    '    del st["apps"][n]\n',
    '    del st["apps"][n]\n    lb_effect(a.get("owner", ""))\n', 1,
).replace(
    'rc = 0\nif verb == "get":',
    'if RAW in K8S:\n'
    '    objs = st["k8s"][K8S[RAW]]\n'
    '    log("get-k8s", K8S[RAW])\n'
    '    out = opt("-o") or ""\n'
    '    if verb == "get" and out == "name":\n'
    '        print("\\n".join(RAW + "/" + o["name"] for o in objs))\n'
    '    elif verb == "get" and out.startswith("jsonpath="):\n'
    '        jsonpath([{"metadata": {"name": o["name"], "finalizers": o.get("finalizers", [])}}\n'
    '                  for o in objs], out[len("jsonpath="):])\n'
    '    sys.exit(0)\n'
    'rc = 0\nif verb == "get":', 1,
)
assert all(s in LB_FAKE for s in ("RAW = kind", "lb_effect(a.get", "if RAW in K8S:", "def lb_effect"))

ING_FIN = ["ingress.k8s.aws/resources"]


def _ingress_owners():
    """Hub addons whose chart renders an Ingress, read from the charts (not by name)."""
    out = []
    for name in base.HUB_ADDONS:
        chart = base.REGISTRY[name][1]
        for f in glob.glob(os.path.join(base.REPO, "gitops", "addons", "charts", chart, "templates", "*")):
            if os.path.isfile(f) and re.search(r"^kind:\s*Ingress\s*$", open(f).read(), re.M):
                out.append(name)
                break
    return out


OWNERS = _ingress_owners()


def _state(leftover=False):
    st = base._state()
    del st["apps"][f"{base.POOLS}-{base.HUB}"]  # step 4.7 removed it (see nodepools tests)
    for s in base.SPOKES:
        del st["apps"][f"{base.POOLS}-{s}"]
    del st["appsets"][base.POOLS]
    st["k8s"] = {"ingress": [], "service": [], "tgb": []}
    for owner in OWNERS:
        st["k8s"]["ingress"].append({"name": owner, "owner": owner, "finalizers": list(ING_FIN)})
        st["k8s"]["tgb"].append({"name": f"k8s-{owner}", "ingress": owner})
    if leftover:  # an Ingress no addon owns: the controller never finishes
        st["k8s"]["ingress"].append({"name": "stray", "owner": "", "finalizers": list(ING_FIN)})
    return st


def _run(tmp_path, state, **tvars_over):
    if not TASK:
        pytest.skip("go-task not on PATH")
    with open(base.TASKFILE) as f:
        task = yaml.safe_load(f)["tasks"]["hub:destroy-addons"]
    text = lambda c: c.get("cmd", "") if isinstance(c, dict) else c  # noqa: E731
    cmds = task["cmds"]
    start = next(i for i, c in enumerate(cmds) if 'SKIP="{{.INFRA_STACK}}' in text(c))
    cmds = [c for c in cmds[start:] if not (isinstance(c, dict) and "task" in c)]
    tvars = dict(task["vars"])
    tvars.update(tvars_over)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "kubectl").write_text(LB_FAKE.replace("{python}", sys.executable))
    (bindir / "sleep").write_text(base.FAKE_SLEEP)
    (bindir / "aws").write_text(base.FAKE_AWS)
    for f in ("kubectl", "sleep", "aws"):
        (bindir / f).chmod(0o755)
    st, log = tmp_path / "state.json", tmp_path / "log.jsonl"
    st.write_text(json.dumps(state))
    log.write_text("")
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
               FAKE_K8S_STATE=str(st), FAKE_K8S_LOG=str(log))
    tf = tmp_path / "Taskfile.yml"
    tf.write_text(yaml.safe_dump({
        "version": "3", "set": ["errexit", "nounset", "pipefail"],
        "vars": {k: "" for k in ("C_ERR", "C_RESET", "C_OK", "C_INFO", "C_STEP")},
        "tasks": {"run": {"vars": tvars, "cmds": cmds}}}, sort_keys=False))
    res = subprocess.run([TASK, "-s", "-t", str(tf), "run"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout + res.stderr
    return res, [json.loads(line) for line in log.read_text().splitlines()], json.loads(st.read_text())


def _first(events, kind, name):
    return next((i for i, e in enumerate(events) if e[0] == kind and e[1] == name), None)


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    return _run(tmp_path_factory.mktemp("destroy-addons-lbc"), _state())


def test_model_has_ingress_owners_around_the_controller_wave():
    # Guards the harness: owners exist below and at the controller's wave.
    waves = {n: int(base.REGISTRY[n][0]) for n in OWNERS}
    lbc = int(base.REGISTRY[LBC][0])
    assert any(w < lbc for w in waves.values()) and any(w == lbc for w in waves.values()), waves


def test_no_alb_is_orphaned(run):
    _res, events, st = run
    orphaned = [e[1] for e in events if e[0] == "alb-orphaned"]
    deleted = {e[1] for e in events if e[0] == "alb-deleted"}
    assert orphaned == [], "Ingresses pruned after the controller (ALB left in AWS): " + ", ".join(orphaned)
    assert deleted == set(OWNERS), (sorted(deleted), OWNERS)
    assert st["k8s"]["ingress"] == [] and st["k8s"]["tgb"] == []


def test_controller_and_class_go_after_every_ingress_owner(run):
    _res, events, _st = run
    last_owner = max(_first(events, "prune", f"{o}-{base.HUB}") for o in OWNERS)
    for a in (LBC, CLASS):
        i = _first(events, "delete-appset", a)
        assert i is not None and i > last_owner, f"{a} deleted before an Ingress owner was pruned"


def test_controller_released_before_its_pod_identity(run):
    # Released at the first wave boundary with no work left, not at the very end: the
    # addons of lower waves (its IAM role among them) still go after it.
    _res, events, _st = run
    lbc, pid = _first(events, "delete-appset", LBC), _first(events, "delete-appset", POD_IDENTITY)
    assert lbc is not None and pid is not None and lbc < pid, (lbc, pid)


def test_lb_stack_is_still_pruned(run):
    _res, events, st = run
    pruned = {e[1] for e in events if e[0] == "prune"}
    assert {f"{LBC}-{base.HUB}", f"{CLASS}-{base.HUB}"} <= pruned
    assert LBC not in st["appsets"] and CLASS not in st["appsets"]


def test_lb_stack_not_deleted_twice(run):
    _res, events, _st = run
    for a in (LBC, CLASS):
        assert sum(1 for e in events if e[0] == "delete-appset" and e[1] == a) == 1


def test_stray_ingress_bounded_wait_then_deleted(tmp_path):
    res, events, st = _run(tmp_path, _state(leftover=True), LBC_DRAIN_WAIT="60")
    waits = [e[1] for e in events if e[0] == "sleep" and e[1] == 10]
    assert 1 <= len(waits) <= 6, waits
    assert "deleting it anyway" in res.stdout, res.stdout
    assert LBC not in st["appsets"] and CLASS not in st["appsets"]
    # Held to the end, so every Ingress owner went first.
    assert [e[1] for e in events if e[0] == "alb-orphaned"] == []


def test_deadline_passed_still_deletes_the_lb_stack(tmp_path):
    res, events, st = _run(tmp_path, _state(leftover=True), DESTROY_DEADLINE="1")
    assert LBC not in st["appsets"] and CLASS not in st["appsets"], res.stdout
    assert [e for e in events if e[0] == "sleep" and e[1] == 10] == [], "waited past the deadline"


# kind-crossplane `hub:destroy-addons` step 5 deletes the addons one by one in reverse
# AppSet wave order: same defect, same hold (parity). The AppSets carry the registry wave
# here, so the loop orders them the way the registry intends.
XP_TASKFILE = os.path.join(base.REPO, "cluster-providers", "kind-crossplane", "Taskfile.yaml")


def _xp_run(tmp_path, state, **tvars_over):
    if not TASK:
        pytest.skip("go-task not on PATH")
    with open(XP_TASKFILE) as f:
        task = yaml.safe_load(f)["tasks"]["hub:destroy-addons"]
    text = lambda c: c.get("cmd", "") if isinstance(c, dict) else c  # noqa: E731
    cmd = next(c for c in task["cmds"] if 'SKIP="argocd crossplane crossplane-base' in text(c))
    tvars = dict(task.get("vars") or {}, ROOT_DIR=str(tmp_path))
    tvars.update(tvars_over)
    for name, a in state["appsets"].items():
        if name in base.REGISTRY:
            a["wave"] = base.REGISTRY[name][0]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "kubectl").write_text(LB_FAKE.replace("{python}", sys.executable))
    (bindir / "sleep").write_text(base.FAKE_SLEEP)
    for f in ("kubectl", "sleep"):
        (bindir / f).chmod(0o755)
    st, log = tmp_path / "state.json", tmp_path / "log.jsonl"
    st.write_text(json.dumps(state))
    log.write_text("")
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
               FAKE_K8S_STATE=str(st), FAKE_K8S_LOG=str(log))
    tf = tmp_path / "Taskfile.yml"
    tf.write_text(yaml.safe_dump({
        "version": "3", "set": ["errexit", "nounset", "pipefail"],
        "vars": {k: "" for k in ("C_ERR", "C_RESET", "C_OK", "C_INFO", "C_STEP")},
        "tasks": {"run": {"vars": tvars, "cmds": [cmd]}}}, sort_keys=False))
    res = subprocess.run([TASK, "-s", "-t", str(tf), "run"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout + res.stderr
    return res, [json.loads(line) for line in log.read_text().splitlines()], json.loads(st.read_text())


@pytest.fixture(scope="module")
def xp_run(tmp_path_factory):
    return _xp_run(tmp_path_factory.mktemp("destroy-addons-lbc-xp"), _state())


def test_crossplane_no_alb_is_orphaned(xp_run):
    _res, events, st = xp_run
    orphaned = [e[1] for e in events if e[0] == "alb-orphaned"]
    assert orphaned == [], "Ingresses pruned after the controller (ALB left in AWS): " + ", ".join(orphaned)
    assert {e[1] for e in events if e[0] == "alb-deleted"} == set(OWNERS)
    assert LBC not in st["appsets"] and CLASS not in st["appsets"]


def test_crossplane_controller_released_before_its_pod_identity(xp_run):
    _res, events, _st = xp_run
    lbc, pid = _first(events, "delete-appset", LBC), _first(events, "delete-appset", POD_IDENTITY)
    last_owner = max(_first(events, "prune", f"{o}-{base.HUB}") for o in OWNERS)
    assert lbc is not None and pid is not None and last_owner < lbc < pid, (last_owner, lbc, pid)


def test_crossplane_every_addon_deleted_once(xp_run):
    _res, events, st = xp_run
    gone = [e[1] for e in events if e[0] == "delete-appset"]
    assert len(gone) == len(set(gone)), sorted(a for a in gone if gone.count(a) > 1)
    assert "fleet-secrets" in st["appsets"]  # SKIP still honoured
    left = sorted(set(st["appsets"]) - {"fleet-secrets", "crossplane", "crossplane-base"})
    assert left == [], left


def test_crossplane_stray_ingress_bounded_wait_then_deleted(tmp_path):
    res, events, st = _xp_run(tmp_path, _state(leftover=True), LBC_DRAIN_WAIT="60")
    waits = [e[1] for e in events if e[0] == "sleep" and e[1] == 10]
    assert 1 <= len(waits) <= 6, waits
    assert "deleting it anyway" in res.stdout, res.stdout
    assert LBC not in st["appsets"] and CLASS not in st["appsets"]
