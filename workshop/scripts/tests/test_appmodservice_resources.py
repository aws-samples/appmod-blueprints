"""AppmodService container resources are optional and reach every Rollout variant (#714).

The AppmodService RGD renders one of four Rollouts (gates on/off x DynamoDB on/off). Each must
pass spec.resources to its container, or the field disappears when a gate or DynamoDB is turned
on. The field must have no default: the API server fills a default into existing instances, which
changes their pod template and rolls out every app.

Static parse of the RGD (kro/CEL cannot be rendered here).

Run:  python -m pytest workshop/scripts/tests/test_appmodservice_resources.py -q
"""
import os

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                   "appmod-service.yaml")
ROLLOUTS = ["rolloutWithDynamoDB", "rolloutWithoutDynamoDB",
            "rolloutWithGatesAndDynamoDB", "rolloutWithGatesWithoutDynamoDB"]


def _spec():
    with open(RGD) as f:
        return yaml.safe_load(f)["spec"]


def _rollouts():
    return {r["id"]: r["template"] for r in _spec()["resources"]
            if r["template"]["kind"] == "Rollout"}


def test_resources_field_is_optional_without_a_default():
    # Exact match: a "| default=" or "| required=true" marker on either map fails here.
    assert _spec()["schema"]["spec"]["resources"] == {
        "requests": "map[string]string",
        "limits": "map[string]string",
    }


def test_the_rgd_has_exactly_the_four_known_rollouts():
    assert sorted(_rollouts()) == sorted(ROLLOUTS)


@pytest.mark.parametrize("rollout", ROLLOUTS)
def test_rollout_container_gets_requests_and_limits(rollout):
    containers = _rollouts()[rollout]["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    # orValue({}): an unset map renders empty, which Argo Rollouts leaves out of the
    # pod-template hash, so an app that sets nothing keeps its ReplicaSet.
    assert containers[0]["resources"] == {
        "requests": "${schema.spec.?resources.?requests.orValue({})}",
        "limits": "${schema.spec.?resources.?limits.orValue({})}",
    }
