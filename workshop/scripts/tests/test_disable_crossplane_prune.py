"""Hermetic tests for workshop `spokes:disable-crossplane` (issue #1093) and for how
`spokes:disable-all` treats a Crossplane spoke that failed.

With no Argo CD session the task used to print a sign-in hint and exit 0 while the cluster
kept running. It must delete the named spoke through kubectl, prove it on that spoke's
PlatformCluster in crossplane-system, and fail when the spoke stays live. All Crossplane
spokes share the Application clusters-workshop, so it must also leave that Application, the
hub and other tenants' clusters alone.

The cmds are read verbatim from workshop/Taskfile.yaml and run under go-task with the
Taskfile's `set:` options (real jq and yq). git, kubectl, aws, argocd and sleep are fakes on
PATH; `sleep` only adds to a virtual clock. PATH holds nothing but the fakes and the few
real tools named in REAL, so no real cloud or cluster CLI can be reached.

Run:  python -m pytest workshop/scripts/tests/test_disable_crossplane_prune.py -q
Set WORKSHOP_TASKFILE=<path> to run the same checks against another Taskfile.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
TASKFILE = os.environ.get("WORKSHOP_TASKFILE") or os.path.join(REPO, "workshop", "Taskfile.yaml")
SPOKE, OTHER, HUB = "acme-spoke-dev", "acme-spoke-prod", "acme-hub"
APP, NS, KIND = "clusters-workshop", "crossplane-system", "platformclusters.platform.gitops.io"
SYNC_OPTIONS = ["CreateNamespace=true", "ServerSideApply=true"]
REAL = ["task", "yq", "jq", "sh", "bash", "env", "cat", "grep", "sed", "seq", "mktemp", "mkdir",
        "rm", "mv", "tr", "cut", "head", "tail", "echo", "printf", "date", "cksum", "awk"]

pytestmark = pytest.mark.skipif(not all(shutil.which(t) for t in ("task", "yq", "jq")),
                                reason="needs go-task, yq and jq")

# One fake for all five CLIs. State: pcs = PlatformClusters by name (state live|deleting, app
# = the Application that tracks it), git = clusters in the overlay, plus the knobs set by a test.
FAKE = r'''#!{python} -I
import json, os, sys
D = os.environ["FAKE_DIR"]
st = json.load(open(D + "/state.json"))
me, a = os.path.basename(sys.argv[0]), sys.argv[1:]
KIND, NS, APP = "platformclusters.platform.gitops.io", "crossplane-system", "clusters-workshop"
OVERLAY = "gitops/fleet/spoke-values/tenants/workshop/crossplane-clusters/values.yaml"
def log(*e):
    open(D + "/log.jsonl", "a").write(json.dumps(list(e)) + "\n")
def done(rc=0, err=""):
    json.dump(st, open(D + "/state.json", "w"))
    sys.stderr.write(err)
    sys.exit(rc)
def prune():
    # Argo CD deletes every PlatformCluster of the app that Git no longer declares.
    for n, pc in st["pcs"].items():
        if pc["app"] == APP and n not in st["git"]:
            pc["state"] = "deleting"
if me == "sleep":
    st["clock"] += float(a[0]); done()
if me == "git":
    if a[0] == "clone" and st.get("clone_fails"):
        done(128, "fatal: unable to access\n")
    if a[0] == "clone":
        os.makedirs(a[2] + "/.git"); os.makedirs(os.path.dirname(a[2] + "/" + OVERLAY))
        # JSON is YAML; the key differs from clusterName only where a test sets `keys`.
        json.dump({"clusters": {st.get("keys", {}).get(n, n): {"clusterName": n} for n in st["git"]}},
                  open(a[2] + "/" + OVERLAY, "w"))
    if a[0] == "push":
        log("push")
        if st.get("push_fails"):
            done(1, "rejected\n")
        text = open(OVERLAY).read()
        st["git"] = [n for n in st["git"] if '"%s"' % st.get("keys", {}).get(n, n) in text or n + ":" in text]
    done()
if me == "aws":
    if a[:2] == ["eks", "update-kubeconfig"]:
        open(a[a.index("--kubeconfig") + 1], "w").write("fresh\n"); done()
    if a[:2] == ["eks", "describe-cluster"]:
        pc = st["pcs"].get(a[a.index("--name") + 1])
        done(0 if pc and pc["state"] == "live" else 254)
    done()
if me == "argocd":
    log("argocd", *a)
    if a[:2] == ["account", "get-user-info"]:
        print(json.dumps({"loggedIn": st.get("session", False)}))
    if a[:2] == ["app", "sync"]:
        if not st.get("session") or st.get("cli_sync_fails"):
            done(20, "Unauthenticated\n")
        prune()
    done()
# kubectl
assert a[0] == "--kubeconfig" and open(a[1]).read() == "fresh\n", "hub kubeconfig not written first"
a = a[2:]
ns = a[a.index("-n") + 1] if "-n" in a else None
if st.get("hub_down"):
    done(1, "Unable to connect to the server\n")
if a[:2] == ["get", "crd"]:
    done(0 if a[2] == KIND else 1)
if a[:3] == ["get", KIND, "-A"]:
    print(json.dumps({"items": [{"metadata": {"name": n, "namespace": NS}, "spec": {"clusterName": n}}
                                for n in st["pcs"]]})); done()
if a[1] == KIND:
    pc = st["pcs"].get(a[2]) if ns == NS else None
    if a[0] == "delete":
        log("delete-pc", a[2])
        if pc and st.get("delete_works", True):
            pc["state"] = "deleting"
        done(1 if st.get("delete_errors") else 0)
    if pc is None:
        done(1, 'Error from server (NotFound): %s "%s" not found\n' % (KIND, a[2]))
    md = {"name": a[2], "annotations": {"argocd.argoproj.io/tracking-id":
          "%s:platform.gitops.io/PlatformCluster:%s/%s" % (pc["app"], NS, a[2])}}
    if pc["state"] == "deleting":
        md["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    print(json.dumps({"metadata": md})); done()
if a[1] == "application" and a[2] == APP and ns == "argocd":
    if a[0] == "get":
        print(json.dumps({"spec": {"syncPolicy": {"syncOptions": st["sync_options"]}}}))
    if a[0] == "annotate":
        log("annotate", a[5])
    if a[0] == "patch":
        log("patch", json.loads(a[a.index("-p") + 1]), list(st["git"]))
        if st.get("patch_works", True):
            prune()
    done()
log("unexpected", *a); done(1)
'''


def _pc(state="live", app=APP):
    return {"state": state, "app": app}


def _cmd(src, name):
    c = src["tasks"][name]["cmds"][0]
    return c.get("cmd") if isinstance(c, dict) else c


def _run(tmp, name=SPOKE, which="spokes:disable-crossplane", argocd=True, **state):
    src = yaml.safe_load(open(TASKFILE))
    bindir = tmp / "bin"
    bindir.mkdir()
    for t in REAL:
        if shutil.which(t):
            os.symlink(shutil.which(t), bindir / t)
    for t in ["git", "kubectl", "aws", "sleep"] + (["argocd"] if argocd else []):
        (bindir / t).write_text(FAKE.replace("{python}", sys.executable))
        (bindir / t).chmod(0o755)
    st = {"clock": 0, "git": [SPOKE], "pcs": {SPOKE: _pc()}, "sync_options": SYNC_OPTIONS, **state}
    (tmp / "state.json").write_text(json.dumps(st))
    (tmp / "log.jsonl").write_text("")
    (tmp / "private").mkdir()
    gvars = {k: "" for k in ("C_ERR", "C_RESET", "C_OK", "C_INFO", "C_STEP")}
    gvars.update(GIT_USERNAME="user1", GIT_PASSWORD="pw", GIT_DOMAIN="git.example.test", REPO=str(tmp),
                 HUB_CLUSTER_NAME=HUB, AWS_REGION="us-west-2", RESOURCE_PREFIX="acme")
    tasks = {"spokes:disable-crossplane": {"vars": {"CLUSTER": "{{.CLI_ARGS}}"},
                                           "cmds": [_cmd(src, "spokes:disable-crossplane")]},
             "spokes:disable-all": {"cmds": [_cmd(src, "spokes:disable-all")]}}
    (tmp / "Taskfile.yml").write_text(yaml.safe_dump(
        {"version": "3", "set": src["set"], "vars": gvars, "tasks": tasks}, sort_keys=False))
    args = ["task", "-s", which] + (["--", name] if which == "spokes:disable-crossplane" else [])
    env = {"PATH": str(bindir), "HOME": str(tmp), "TMPDIR": str(tmp), "FAKE_DIR": str(tmp)}
    res = subprocess.run(args, cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
    out = res.stdout + res.stderr
    events = [json.loads(x) for x in (tmp / "log.jsonl").read_text().splitlines()]
    assert not [e for e in events if e[0] == "unexpected"], events
    assert "argocd-refresh-token" not in out
    return res.returncode, out, events, json.loads((tmp / "state.json").read_text())


def _names(events):
    return [e[0] for e in events]


def _synced(events):
    return [e for e in events if e[:3] == ["argocd", "app", "sync"]]


def test_no_sign_in_advice_in_the_task():
    text = _cmd(yaml.safe_load(open(TASKFILE)), "spokes:disable-crossplane")
    assert "argocd-refresh-token" not in text and "argocd_token_automation" not in text


@pytest.mark.parametrize("argocd", [True, False], ids=["no-session", "cli-missing"])
def test_without_a_session_the_spoke_is_pruned_with_kubectl(tmp_path, argocd):
    rc, out, events, st = _run(tmp_path, argocd=argocd)
    assert rc == 0, out
    assert st["pcs"][SPOKE]["state"] == "deleting"
    assert not _synced(events), events
    # pushed, then a hard refresh, then the operation, which carries the app's sync options
    assert [n for n in _names(events) if n != "argocd"] == ["push", "annotate", "patch"], events
    assert ["annotate", "argocd.argoproj.io/refresh=hard"] in events
    _, body, git_at_patch = next(e for e in events if e[0] == "patch")
    assert git_at_patch == []
    assert body["operation"]["sync"] == {"revision": "HEAD", "prune": True, "syncOptions": SYNC_OPTIONS}


def test_app_without_sync_options_still_gets_a_prune(tmp_path):
    rc, out, events, _ = _run(tmp_path, sync_options=[])
    assert rc == 0, out
    assert next(e for e in events if e[0] == "patch")[1]["operation"]["sync"] == {"revision": "HEAD", "prune": True}


def test_with_a_session_the_cli_prunes(tmp_path):
    rc, out, events, st = _run(tmp_path, session=True)
    assert rc == 0, out
    assert len(_synced(events)) == 1 and "patch" not in _names(events), events
    assert st["pcs"][SPOKE]["state"] == "deleting"


def test_failed_cli_sync_falls_back_to_kubectl(tmp_path):
    rc, out, events, st = _run(tmp_path, session=True, cli_sync_fails=True)
    assert rc == 0, out
    assert "patch" in _names(events)
    assert st["pcs"][SPOKE]["state"] == "deleting"


def test_ineffective_prune_deletes_only_the_named_spoke(tmp_path):
    rc, out, events, st = _run(tmp_path, patch_works=False, git=[SPOKE, OTHER],
                               pcs={SPOKE: _pc(), OTHER: _pc()})
    assert rc == 0, out
    assert [e for e in events if e[0] == "delete-pc"] == [["delete-pc", SPOKE]]
    assert st["pcs"] == {SPOKE: _pc("deleting"), OTHER: _pc()}


def test_spoke_that_stays_live_fails(tmp_path):
    rc, out, _, st = _run(tmp_path, patch_works=False, delete_works=False)
    assert rc != 0
    assert "is NOT confirmed as being deleted" in out and st["pcs"][SPOKE]["state"] == "live"


def test_unreadable_hub_is_not_reported_as_deleted(tmp_path):
    rc, out, _, _ = _run(tmp_path, hub_down=True)
    assert rc != 0 and "is NOT confirmed as being deleted" in out, out


def test_failed_push_deletes_nothing(tmp_path):
    rc, out, events, st = _run(tmp_path, push_fails=True)
    assert rc != 0, out
    assert set(_names(events)) == {"push"} and st["pcs"][SPOKE]["state"] == "live"


@pytest.mark.parametrize("pcs,git", [({}, []), ({}, [SPOKE]), ({SPOKE: _pc("deleting")}, [])],
                         ids=["gone", "gone-but-in-overlay", "deleting"])
def test_already_gone_succeeds_without_a_prune(tmp_path, pcs, git):
    # OTHER is live but no longer in Git: a needless prune of the shared app would delete it.
    rc, out, events, st = _run(tmp_path, pcs={**pcs, OTHER: _pc()}, git=git)
    assert rc == 0, out
    assert not {"patch", "delete-pc"} & set(_names(events)) and not _synced(events), events
    assert st["pcs"][OTHER]["state"] == "live" and SPOKE not in st["git"]


def test_wrong_name_deletes_nothing_and_says_so(tmp_path):
    rc, out, events, st = _run(tmp_path, name="acme-spoke-dve")
    assert rc == 0 and "check the name" in out, out
    assert events == [] and st["git"] == [SPOKE] and st["pcs"] == {SPOKE: _pc()}


def test_cluster_of_another_app_is_refused(tmp_path):
    rc, out, events, st = _run(tmp_path, name=OTHER, pcs={OTHER: _pc(app="clusters-control-plane")})
    assert rc != 0 and "Nothing deleted" in out, out
    assert events == [] and st["pcs"][OTHER]["state"] == "live"


def test_hub_name_is_refused(tmp_path):
    rc, out, events, st = _run(tmp_path, name=HUB, git=[HUB], pcs={HUB: _pc()})
    assert rc != 0 and "is the hub" in out, out
    assert events == [] and st["pcs"][HUB]["state"] == "live"


def test_rerun_after_the_overlay_was_already_cleaned(tmp_path):
    rc, out, events, st = _run(tmp_path, git=[])
    assert rc == 0, out
    assert "push" not in _names(events) and st["pcs"][SPOKE]["state"] == "deleting"


def test_overlay_key_that_differs_from_cluster_name(tmp_path):
    rc, out, _, st = _run(tmp_path, name="dev", keys={SPOKE: "dev"})
    assert rc == 0, out
    assert st["pcs"][SPOKE]["state"] == "deleting"


def test_disable_all_deletes_each_spoke(tmp_path):
    rc, out, events, st = _run(tmp_path, which="spokes:disable-all", git=[SPOKE, OTHER],
                               pcs={SPOKE: _pc(), OTHER: _pc()})
    assert rc == 0, out
    assert _names(events).count("patch") == 2 and "NOT started" not in out
    assert {p["state"] for p in st["pcs"].values()} == {"deleting"}


def test_disable_all_does_not_wait_for_a_failed_spoke(tmp_path):
    rc, out, _, st = _run(tmp_path, which="spokes:disable-all", patch_works=False, delete_works=False)
    assert rc == 0, out
    assert f"Spoke deletion NOT started for: {SPOKE}" in out and "disable-crossplane -- <name>" in out
    assert st["clock"] < 600, f"waited {st['clock']}s (virtual) for a deletion that never started"


def test_disable_all_hub_fallback_does_not_wait_for_a_failed_delete(tmp_path):
    rc, out, events, st = _run(tmp_path, which="spokes:disable-all", clone_fails=True,
                               delete_works=False, delete_errors=True)
    assert rc == 0, out
    assert events == [["delete-pc", SPOKE]]
    assert f"Spoke deletion NOT started for: {SPOKE}" in out and st["clock"] < 600
