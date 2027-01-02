"""Static test for #1151: the CICDPipeline RGD creates the EventBus its EventSource and
Sensor bind to, so an instance works without a second manifest applied by Argo CD.

The kro capability can only create what the eks-capabilities-rbac ClusterRole allows, so
the role must cover every Argo Events kind in the RGD. App repos scaffolded earlier still
hold a bus.yaml that Argo CD tracks, so the RGD must not overwrite the tracking-id.

Run:  python -m pytest workshop/scripts/tests/test_cicd_rgd_eventbus.py -q
"""
import glob
import os
import re

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")
RGD = os.path.join(CHARTS, "kro", "resource-groups", "manifests", "cicd-pipeline",
                   "cicd-pipeline.yaml")
RBAC = os.path.join(CHARTS, "eks-capabilities-rbac", "templates", "rbac.yaml")
SKELETON = os.path.join(REPO, "platform", "backstage", "templates", "cicd-pipeline", "skeleton")
# RBAC uses plural resource names; the EventBus CRD's plural is "eventbus".
PLURALS = {"EventBus": "eventbus", "EventSource": "eventsources", "Sensor": "sensors"}
VERBS = {"get", "list", "watch", "create", "update", "patch", "delete"}


def _templates(kind):
    with open(RGD) as f:
        resources = yaml.safe_load(f)["spec"]["resources"]
    return [r["template"] for r in resources if r.get("template", {}).get("kind") == kind]


def _bus():
    buses = _templates("EventBus")
    assert len(buses) == 1, f"the RGD declares {len(buses)} EventBuses, expected 1"
    return buses[0]


def test_the_rgd_creates_the_default_eventbus():
    bus = _bus()
    assert bus["metadata"]["name"] == "default"
    assert bus["spec"]["jetstream"]["replicas"] == 3


@pytest.mark.parametrize("kind", ["EventSource", "Sensor"])
def test_event_resources_wait_for_the_eventbus(kind):
    # The reference is what makes kro create the bus first and delete it last.
    (template,) = _templates(kind)
    assert template["spec"].get("eventBusName") == "${eventbus.metadata.name}"


def test_the_rgd_leaves_the_argocd_tracking_id_alone():
    assert "argocd.argoproj.io/tracking-id" not in _bus()["metadata"].get("annotations", {})


@pytest.mark.parametrize("kind", sorted(PLURALS))
def test_kro_may_manage_every_argo_events_kind(kind):
    with open(RBAC) as f:
        # Helm comments and if/end lines are not YAML; the rules themselves are static.
        role = next(yaml.safe_load_all(re.sub(r"\{\{.*?\}\}", "", f.read(), flags=re.S)))
    granted = set()
    for rule in role["rules"]:
        if {"argoproj.io"} <= set(rule["apiGroups"]) and PLURALS[kind] in rule["resources"]:
            granted |= set(rule["verbs"])
    assert VERBS <= granted, f"kro lacks {sorted(VERBS - granted)} on {PLURALS[kind]}"


def test_the_skeleton_does_not_ship_a_second_eventbus():
    files = glob.glob(os.path.join(SKELETON, "**", "*.yaml"), recursive=True)
    assert files, "no skeleton manifests found"
    found = []
    for path in files:
        with open(path) as f:
            if re.search(r"^kind:\s*EventBus\b", f.read(), re.M):
                found.append(os.path.relpath(path, REPO))
    assert not found, f"Argo CD and kro would both own the EventBus: {found}"
