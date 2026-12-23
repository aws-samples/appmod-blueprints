"""The platform-cluster Composition must put the EKS cluster on its private subnets only.

EKS Auto Mode's default NodeClass places nodes in the cluster's subnets. When the cluster
selector matched the public subnets too (mapPublicIpOnLaunch), nodes got a public IP and
egressed through the internet gateway, not the NAT gateway. A kind-crossplane hub with
albInboundCidrs then timed out reaching its own ALB, whose allowlist holds the NAT address.
The kro EksCluster (rg-eks-vpc.yaml) already uses the private subnets only.

The selector is evaluated against the rendered Subnet labels the way Crossplane resolves a
matchControllerRef + matchLabels selector (every label must match). No cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_crossplane_cluster_private_subnets.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
HELM = shutil.which("helm")
pytestmark = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "abstractions", "crossplane", "platform-cluster")
RG_EKS_VPC = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups",
                          "manifests", "eks", "rg-eks-vpc.yaml")


def _resources():
    out = subprocess.run(
        [HELM, "template", "x", CHART, "--set", "clusters.hub.region=us-west-2",
         "--set", "clusters.hub.clusterName=hub", "--show-only", "templates/composition.yaml"],
        check=True, capture_output=True, text=True).stdout
    comp = next(d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Composition")
    step = next(s for s in comp["spec"]["pipeline"] if s["step"] == "patch-and-transform")
    return {r["name"]: r["base"] for r in step["input"]["resources"]}


def _selected(res, selector):
    want = selector.get("matchLabels") or {}
    assert selector.get("matchControllerRef") is True
    return sorted(n for n, b in res.items() if b.get("kind") == "Subnet"
                  and all(b["metadata"]["labels"].get(k) == v for k, v in want.items()))


def test_eks_cluster_selects_only_the_private_subnets():
    res = _resources()
    sel = res["eks-cluster"]["spec"]["forProvider"]["vpcConfig"]["subnetIdSelector"]
    assert _selected(res, sel) == ["private-subnet-a", "private-subnet-b"]


def test_selected_subnets_span_two_zones_and_get_no_public_ip():
    # EKS needs subnets in at least two AZs; a node in them must not get a public address.
    res = _resources()
    sel = res["eks-cluster"]["spec"]["forProvider"]["vpcConfig"]["subnetIdSelector"]
    names = _selected(res, sel)
    assert {res[n]["metadata"]["labels"]["zone"] for n in names} == {"a", "b"}
    assert not any(res[n]["spec"]["forProvider"].get("mapPublicIpOnLaunch") for n in names)


def test_public_subnets_keep_the_elb_tag_for_internet_facing_load_balancers():
    res = _resources()
    for n in ("public-subnet-a", "public-subnet-b"):
        assert res[n]["spec"]["forProvider"]["tags"]["kubernetes.io/role/elb"] == "1"


def test_cluster_and_managed_node_group_use_the_same_subnets():
    res = _resources()
    cluster = res["eks-cluster"]["spec"]["forProvider"]["vpcConfig"]["subnetIdSelector"]
    mng = res["managed-nodegroup"]["spec"]["forProvider"]["subnetIdSelector"]
    assert _selected(res, cluster) == _selected(res, mng)


def test_parity_with_the_kro_eks_cluster_subnets():
    text = open(RG_EKS_VPC).read()
    block = text[text.index("controlplane:"):text.index("workers:")]
    assert "privateSubnet1ID" in block and "privateSubnet2ID" in block
    assert "public" not in block.lower()


def test_selector_has_no_resolve_always_policy():
    # shortcut: no policy.resolve: Always on purpose. It would move the control-plane ENIs of
    # every live cluster at the next reconcile, which is not tested live. Without it the
    # provider keeps the cached subnetIds, so an existing cluster is unchanged until its
    # Cluster MR's subnetIds and subnetIdRefs are removed. Revisit once tested on a live hub.
    res = _resources()
    sel = res["eks-cluster"]["spec"]["forProvider"]["vpcConfig"]["subnetIdSelector"]
    assert "policy" not in sel


def test_cluster_usage_protects_the_private_subnets():
    # The Usage that blocks Subnet deletion must select a subnet the cluster uses.
    res = _resources()
    sel = res["cluster-uses-subnets"]["spec"]["of"]["resourceSelector"]
    assert _selected(res, sel) == ["private-subnet-a", "private-subnet-b"]
