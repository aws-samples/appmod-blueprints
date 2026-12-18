"""Crossplane minimal footprint: what the crossplane-base chart renders on a hub and on a spoke,
and the requests it asks for.

Two things are pinned here.

1. Which providers and functions run where. The registry (addons/registry/platform.yaml,
   crossplane-base) turns off, with `enabled: false` (everywhere) and `spokeEnabled: false`
   (spokes only), the providers that own no managed resource on the measured hub and spokes.
   Flags must be reversible: with the flags removed the chart renders every provider again.
2. What those pods request. Memory requests sit above the measured p95 (providers 304-367Mi, core
   crossplane leader 598Mi) and below the provider GOMEMLIMIT; CPU requests are the chosen
   values, stated in values.yaml.

The render tests need `helm` and skip without it; they render the chart with the registry's own
valuesObject (aws values replaced by placeholders), once with clusterRole hub and once spoke.

Run:  python -m pytest workshop/scripts/tests/test_crossplane_minimal_footprint.py -q
"""
import copy
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "crossplane-base")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
CORE_VALUES = os.path.join(REPO, "gitops", "addons", "configs", "crossplane", "values.yaml")

HUB_OFF = {"providers": {"rds", "dynamodb", "kubernetes"}, "functions": {"environmentConfigs", "celFilter"}}
SPOKE_OFF = {"providers": {"rds", "dynamodb", "kubernetes", "amp", "ec2", "grafana"},
             "functions": {"environmentConfigs", "celFilter", "patchAndTransform"}}
PROVIDER_PKG = {"family": "upbound-provider-family-aws", "iam": "provider-aws-iam", "ec2": "provider-aws-ec2",
                "eks": "provider-aws-eks", "rds": "provider-aws-rds", "dynamodb": "provider-aws-dynamodb",
                "amp": "provider-aws-amp", "grafana": "provider-aws-grafana", "kubernetes": "provider-kubernetes"}
FUNCTION_PKG = {"patchAndTransform": "function-patch-and-transform",
                "environmentConfigs": "function-environment-configs", "celFilter": "function-cel-filter"}

needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def mi(q):
    q = str(q)
    assert q[-2:] in ("Mi", "Gi"), f"unexpected memory unit {q}"
    return int(q[:-2]) * (1024 if q.endswith("Gi") else 1)


def registry_values():
    v = copy.deepcopy(load(REGISTRY)["crossplane-base"]["valuesObject"])
    v["aws"] = {"region": "us-west-2", "clusterName": "c", "accountId": "111111111111"}
    v.pop("clusterRole")  # a go template of the cluster secret; the tests set the role themselves
    return v


def render(tmp_path, values, role=None, name="v"):
    values = copy.deepcopy(values)
    if role:
        values["clusterRole"] = role
    f = tmp_path / f"{name}.yaml"
    f.write_text(yaml.safe_dump(values))
    out = subprocess.run(["helm", "template", "cb", CHART, "-f", str(f)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def names(docs, kind):
    return {d["metadata"]["name"] for d in docs if d["kind"] == kind}


def drc_container(docs, name):
    d = next(d for d in docs if d["kind"] == "DeploymentRuntimeConfig" and d["metadata"]["name"] == name)
    return d["spec"]["deploymentTemplate"]["spec"]["template"]["spec"]["containers"][0]


def strip_flags(values):
    values = copy.deepcopy(values)
    for sec in ("providers", "functions"):
        for v in values[sec].values():
            v.pop("enabled", None)
            v.pop("spokeEnabled", None)
    return values


def pkg_names(keys, table):
    return {table[k] for k in keys}


# ---- the flags in the registry -------------------------------------------------------------

def test_registry_flags_are_the_measured_set():
    v = load(REGISTRY)["crossplane-base"]["valuesObject"]
    for sec, key in (("providers", "providers"), ("functions", "functions")):
        everywhere = {k for k, p in v[sec].items() if p.get("enabled") is False}
        spokes = {k for k, p in v[sec].items() if p.get("spokeEnabled") is False}
        assert everywhere == HUB_OFF[key], f"{sec} off on the hub: {everywhere}"
        assert everywhere | spokes == SPOKE_OFF[key], f"{sec} off on the spokes: {everywhere | spokes}"
    assert "fleet_member" in v["clusterRole"] and "control-plane" in v["clusterRole"]


@needs_helm
def test_hub_renders_only_what_the_hub_uses(tmp_path):
    docs = render(tmp_path, registry_values(), "hub")
    on_p = set(PROVIDER_PKG) - HUB_OFF["providers"]
    on_f = set(FUNCTION_PKG) - HUB_OFF["functions"]
    assert names(docs, "Provider") == pkg_names(on_p, PROVIDER_PKG)
    assert names(docs, "Function") == pkg_names(on_f, FUNCTION_PKG)
    assert names(docs, "PodIdentityAssociation") == {"ec2-provider-pod-identity", "amp-provider-pod-identity",
                                                      "grafana-provider-pod-identity"}
    assert "function-drc" in names(docs, "DeploymentRuntimeConfig")


@needs_helm
def test_spoke_renders_only_iam_eks_and_family(tmp_path):
    docs = render(tmp_path, registry_values(), "spoke")
    assert names(docs, "Provider") == {"upbound-provider-family-aws", "provider-aws-iam", "provider-aws-eks"}
    assert names(docs, "Function") == set()
    # No runtime config, service account, identity or role is left behind for a disabled provider
    assert names(docs, "DeploymentRuntimeConfig") == {"iam-drc", "eks-drc"}
    assert names(docs, "PodIdentityAssociation") == set()
    assert names(docs, "ServiceAccount") >= {"provider-aws-iam", "provider-aws-eks"}
    assert not {"provider-aws-ec2", "provider-aws-amp", "provider-aws-grafana", "provider-aws-rds",
                "provider-aws-dynamodb", "provider-kubernetes"} & names(docs, "ServiceAccount")


@needs_helm
def test_removing_the_flags_brings_every_provider_back_on_hub_and_spoke(tmp_path):
    base = strip_flags(registry_values())
    for role in ("hub", "spoke"):
        docs = render(tmp_path, base, role, name=role)
        assert names(docs, "Provider") == set(PROVIDER_PKG.values()), role
        assert names(docs, "Function") == set(FUNCTION_PKG.values()), role
        assert {"rds-provider-pod-identity", "dynamodb-provider-pod-identity"} <= names(docs, "PodIdentityAssociation")


@needs_helm
def test_flag_true_renders_the_same_as_no_flag(tmp_path):
    base = strip_flags(registry_values())
    on = copy.deepcopy(base)
    for sec in ("providers", "functions"):
        for v in on[sec].values():
            v["enabled"] = True
            v["spokeEnabled"] = True
    for role in ("hub", "spoke"):
        assert render(tmp_path, base, role, "a") == render(tmp_path, on, role, "b")


@needs_helm
def test_spoke_flag_only_applies_on_a_spoke_and_a_string_false_is_off(tmp_path):
    v = strip_flags(registry_values())
    v["providers"]["rds"]["spokeEnabled"] = "false"  # a templated value arrives as a string
    assert "provider-aws-rds" in names(render(tmp_path, v, "hub", "h"), "Provider")
    assert "provider-aws-rds" not in names(render(tmp_path, v, "spoke", "s"), "Provider")
    v["providers"]["rds"].pop("spokeEnabled")
    v["providers"]["rds"]["enabled"] = "false"
    assert "provider-aws-rds" not in names(render(tmp_path, v, "hub", "h2"), "Provider")


@needs_helm
def test_no_role_means_hub(tmp_path):
    """kind-crossplane renders the chart directly, with no clusterRole: it must behave as a hub."""
    assert render(tmp_path, registry_values(), None, "n") == render(tmp_path, registry_values(), "hub", "h")


# ---- requests ------------------------------------------------------------------------------

P95_PROVIDER_MI = {"amp": 304, "bedrockagentcore": 344, "dynamodb": 344, "ec2": 325, "eks": 311,
                   "grafana": 367, "iam": 354, "rds": 344, "family": 345}


@needs_helm
def test_provider_requests_cover_the_measured_p95_and_stay_under_gomemlimit(tmp_path):
    docs = render(tmp_path, strip_flags(registry_values()), "hub")
    for key in ("iam", "ec2", "eks", "amp", "grafana", "rds", "dynamodb"):
        c = drc_container(docs, f"{key}-drc")
        req = mi(c["resources"]["requests"]["memory"])
        lim = mi(c["resources"]["limits"]["memory"])
        gml = next(int(e["value"][:-3]) for e in c["env"] if e["name"] == "GOMEMLIMIT")
        assert req >= P95_PROVIDER_MI[key], f"{key}: request {req}Mi is below its measured p95"
        assert req < gml <= lim, f"{key}: need request {req} < GOMEMLIMIT {gml} <= limit {lim}"
        assert gml == lim * 9 // 10, f"{key}: GOMEMLIMIT is not 90% of the limit"
        assert c["resources"]["requests"]["cpu"] == "100m", key
    assert max(P95_PROVIDER_MI.values()) <= 384
    assert mi(drc_container(docs, "ec2-drc")["resources"]["limits"]["memory"]) == 640


@needs_helm
def test_template_defaults_equal_values_defaults(tmp_path):
    """provider-config.yaml repeats the defaults of providerResources; they must not drift."""
    v = strip_flags(registry_values())
    docs_values = render(tmp_path, v, "hub", "a")
    v["providerResources"] = None  # drop the values.yaml block: the template's own defaults apply
    docs_template = render(tmp_path, v, "hub", "b")
    for key in ("iam", "eks", "amp"):
        a, b = drc_container(docs_values, f"{key}-drc"), drc_container(docs_template, f"{key}-drc")
        assert a["resources"] == b["resources"], key
        assert a["env"] == b["env"], key


@needs_helm
def test_function_requests_are_unchanged(tmp_path):
    c = drc_container(render(tmp_path, registry_values(), "hub"), "function-drc")
    assert c["resources"]["requests"] == {"cpu": "10m", "memory": "32Mi"}
    assert "limits" not in c["resources"]


def test_core_requests_follow_the_measured_leader():
    v = load(CORE_VALUES)
    crossplane, rbac = v["resourcesCrossplane"], v["resourcesRBACManager"]
    # leader p95 598Mi, max 601Mi: the request must cover it
    assert mi(crossplane["requests"]["memory"]) >= 640
    assert mi(crossplane["requests"]["memory"]) <= mi(crossplane["limits"]["memory"]) == 1024
    assert crossplane["requests"]["cpu"] == "100m"
    # rbac-manager p95 31Mi; its limits are not lowered (install-time use is unmeasured)
    assert mi(rbac["requests"]["memory"]) == 64
    assert rbac["requests"]["cpu"] == "50m"
    assert mi(rbac["limits"]["memory"]) == 512 and rbac["limits"]["cpu"] == "100m"
