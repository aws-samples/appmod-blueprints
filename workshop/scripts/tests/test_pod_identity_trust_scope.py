"""The IAM role behind a PodIdentity claim trusts only that claim's pods (#1400).

EKS Pod Identity sends the pod's namespace and ServiceAccount as session tags, and the
role trust must match both. The values come from the same claim fields as the
PodIdentityAssociation; if they differed, every workload would lose its credentials.

Renders the chart with helm, then formats the policy the way
function-patch-and-transform does (Go's %q equals a JSON string for plain names).

Run:  python -m pytest workshop/scripts/tests/test_pod_identity_trust_scope.py -q
"""
import json
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "abstractions", "crossplane", "pod-identity")
CLAIM = {"namespace": "team-a", "serviceAccount": "my.app-1", "roleName": "hub-app-role"}


@pytest.fixture(scope="module")
def resources():
    if not shutil.which("helm"):
        pytest.skip("helm not available")
    out = subprocess.run(["helm", "template", "t", CHART], check=True,
                         capture_output=True, text=True).stdout
    comp = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "Composition")
    step = next(s for s in comp["spec"]["pipeline"] if s["step"] == "patch-and-transform")
    return {r["name"]: r for r in step["input"]["resources"]}


def patch_to(resource, field):
    found = [p for p in resource["patches"] if p.get("toFieldPath") == field]
    assert len(found) == 1, f"expected one patch to {field}, found {len(found)}"
    return found[0]


def claim_value(path):
    return CLAIM[path.removeprefix("spec.")]


@pytest.fixture(scope="module")
def trust_patch(resources):
    return patch_to(resources["iam-role"], "spec.forProvider.assumeRolePolicy")


def test_trust_matches_the_association(resources, trust_patch):
    values = [claim_value(v["fromFieldPath"]) for v in trust_patch["combine"]["variables"]]
    fmt = trust_patch["combine"]["string"]["fmt"]
    policy = json.loads(fmt.replace("%q", "%s") % tuple(json.dumps(v) for v in values))

    association = resources["pod-identity-association"]
    bound = {f: claim_value(patch_to(association, f"spec.forProvider.{f}")["fromFieldPath"])
             for f in ("namespace", "serviceAccount")}
    assert bound == {"namespace": "team-a", "serviceAccount": "my.app-1"}
    assert policy["Statement"] == [{
        "Effect": "Allow",
        "Principal": {"Service": "pods.eks.amazonaws.com"},
        "Action": ["sts:AssumeRole", "sts:TagSession"],
        "Condition": {"StringEquals": {
            "aws:RequestTag/kubernetes-namespace": bound["namespace"],
            "aws:RequestTag/kubernetes-service-account": bound["serviceAccount"],
        }},
    }]


def test_names_are_escaped(trust_patch):
    # %s would let a quote in a name end the string and add to the policy.
    fmt = trust_patch["combine"]["string"]["fmt"]
    assert fmt.count("%") == fmt.count("%q") == 2


def test_missing_field_does_not_fall_back_to_another_trust(resources, trust_patch):
    # Required stops a new role; for an existing one the function ignores it and keeps
    # whatever the base says, so the base must not carry a policy.
    assert trust_patch["policy"]["fromFieldPath"] == "Required"
    base = resources["iam-role"]["base"]["spec"]
    assert "assumeRolePolicy" not in base.get("forProvider", {})
