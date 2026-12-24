"""platform-cluster Composition: patches and readiness that the bootstrap XR needs.

- Global IAM resources (iam.aws.upbound.io) have no spec.forProvider.region. A patch
  that writes it (directly or through the `common` PatchSet) fails the apply with
  "field not declared in schema" and the XR never becomes Ready.
- provider-kubernetes Objects that patch the Argo CD cluster Secret (namespace
  argocd) carry readinessChecks [{type: None}]: the argocd namespace is created by
  the EKS Argo CD Capability only after the XR is Ready, so blocking readiness on
  them is a circular wait.

Run:  python -m pytest scripts/tests/test_platform_cluster_composition.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CHART = os.path.join(REPO, "gitops", "abstractions", "crossplane", "platform-cluster")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")


def _composition():
    r = subprocess.run([HELM, "template", "hub-cluster", CHART,
                        "--show-only", "templates/composition.yaml"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert len(docs) == 1 and docs[0]["kind"] == "Composition"
    return docs[0]


def _pt_input(comp):
    steps = [s for s in comp["spec"]["pipeline"]
             if s["functionRef"]["name"] == "function-patch-and-transform"]
    assert len(steps) == 1
    return steps[0]["input"]


def _writes_region(patches, patch_sets):
    for p in patches:
        if p.get("type") == "PatchSet":
            if _writes_region(patch_sets[p["patchSetName"]], patch_sets):
                return True
        elif p.get("toFieldPath") == "spec.forProvider.region":
            return True
    return False


@needs_helm
def test_global_iam_resources_do_not_get_a_region():
    inp = _pt_input(_composition())
    patch_sets = {ps["name"]: ps["patches"] for ps in inp.get("patchSets", [])}
    iam = [r for r in inp["resources"]
           if r["base"]["apiVersion"].startswith("iam.aws.upbound.io/")]
    names = {r["name"] for r in iam}
    assert "oidc-provider" in names
    offenders = [r["name"] for r in iam
                 if _writes_region(r.get("patches", []), patch_sets)
                 or "region" in r["base"].get("spec", {}).get("forProvider", {})]
    assert offenders == []


@needs_helm
def test_argocd_secret_objects_do_not_block_xr_readiness():
    inp = _pt_input(_composition())
    objs = [r for r in inp["resources"]
            if r["base"]["apiVersion"].startswith("kubernetes.crossplane.io/")
            and r["base"]["kind"] == "Object"
            and r["base"]["spec"]["forProvider"]["manifest"]["metadata"].get("namespace") == "argocd"]
    names = {r["name"] for r in objs}
    assert {"cluster-secret-vpc-annotation", "cluster-secret-oidc-annotation"} <= names
    missing = [r["name"] for r in objs if r.get("readinessChecks") != [{"type": "None"}]]
    assert missing == []
