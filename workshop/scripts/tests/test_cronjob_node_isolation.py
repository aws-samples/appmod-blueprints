"""Frequent platform CronJobs are pinned to the system node pool.

The podidentity-pod-restart (*/2) and keycloak-split-brain-detector (*/10) jobs used to carry
no nodeSelector, so the scheduler put every run on the emptiest node. On a workshop hub that
is a near-empty general-purpose node: each run resets Karpenter's consolidateAfter there, its
NodeClaim never turns Consolidatable, and the node is never consolidated.

This test pins:

1. podidentity-pod-restart: no nodeSelector by default (opt-in, generic solution unchanged),
   and `global.systemNodepool` pins the job pods with a CriticalAddonsOnly toleration.
2. The workshop overlay opts podidentity-pod-restart in to system-peeks.
3. keycloak-split-brain-detector follows the Keycloak pods' own pool (`global.systemNodepool`,
   default `system`) with the same toleration, and the workshop overlay lands it on system-peeks.
4. The generic chart files name no workshop pool.

Run:  python -m pytest workshop/scripts/tests/test_cronjob_node_isolation.py -q
"""
import os
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")
PODID = os.path.join(CHARTS, "podidentity-pod-restart")
KEYCLOAK = os.path.join(CHARTS, "keycloak")
PODID_OVERLAY = os.path.join(REPO, "workshop", "overlay", "configs", "podidentity-pod-restart", "values.yaml")
KEYCLOAK_OVERLAY = os.path.join(REPO, "workshop", "overlay", "overlays", "environments",
                                "control-plane", "keycloak", "values.yaml")
TOLERATION = {"key": "CriticalAddonsOnly", "operator": "Exists", "effect": "NoSchedule"}

helm = shutil.which("helm")
needs_helm = pytest.mark.skipif(not helm, reason="helm not installed")


def cronjob_pod_spec(chart, name, *args):
    out = subprocess.run([helm, "template", "t", chart, *args], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    for d in yaml.safe_load_all(out.stdout):
        if d and d.get("kind") == "CronJob" and d["metadata"]["name"] == name:
            return d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    raise AssertionError(f"CronJob {name} not rendered")


@needs_helm
def test_podidentity_unpinned_by_default():
    spec = cronjob_pod_spec(PODID, "podidentity-pod-restart")
    assert "nodeSelector" not in spec and "tolerations" not in spec


@needs_helm
def test_podidentity_pinned_when_pool_set():
    spec = cronjob_pod_spec(PODID, "podidentity-pod-restart", "--set", "global.systemNodepool=pool-a")
    assert spec["nodeSelector"] == {"karpenter.sh/nodepool": "pool-a"}
    assert spec["tolerations"] == [TOLERATION]


@needs_helm
def test_podidentity_workshop_overlay_pins_system_peeks():
    spec = cronjob_pod_spec(PODID, "podidentity-pod-restart", "-f", PODID_OVERLAY)
    assert spec["nodeSelector"] == {"karpenter.sh/nodepool": "system-peeks"}


@needs_helm
@pytest.mark.parametrize("extra,pool", [([], "system"), (["-f", KEYCLOAK_OVERLAY], "system-peeks")])
def test_keycloak_detector_follows_keycloak_pool(extra, pool):
    spec = cronjob_pod_spec(KEYCLOAK, "keycloak-split-brain-detector",
                            "--set", "aws.cluster_name=c", "--set", "aws.region=us-west-2", *extra)
    assert spec["nodeSelector"] == {"karpenter.sh/nodepool": pool}
    assert TOLERATION in spec["tolerations"]


@pytest.mark.parametrize("path", [
    os.path.join(PODID, "values.yaml"),
    os.path.join(PODID, "templates", "cronjob.yaml"),
    os.path.join(KEYCLOAK, "templates", "split-brain-detector.yaml"),
])
def test_generic_chart_names_no_workshop_pool(path):
    assert "-peeks" not in open(path).read()
