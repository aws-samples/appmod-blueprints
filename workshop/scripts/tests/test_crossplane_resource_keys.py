"""Static test: configs/crossplane/values.yaml sizes the crossplane pods through the keys the
crossplane chart actually reads.

The crossplane chart (charts.crossplane.io/stable, `crossplane`) renders the resources of the
crossplane and crossplane-init containers from the top-level `resourcesCrossplane` value and
those of the RBAC manager from the top-level `resourcesRBACManager` value. A `resources:` key,
or `rbacManager.resources:`, is accepted by Helm and silently ignored: the pods then run with
the chart defaults whatever the file says. This test pins the keys so that mistake cannot
come back.

Run:  python -m pytest workshop/scripts/tests/test_crossplane_resource_keys.py -q
Set CROSSPLANE_VALUES=<path> to run the same checks against another copy of the file.
"""
import os

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
VALUES = os.environ.get("CROSSPLANE_VALUES") or os.path.join(
    REPO, "gitops", "addons", "configs", "crossplane", "values.yaml")


@pytest.fixture(scope="module")
def values():
    with open(VALUES) as f:
        return yaml.safe_load(f)


def test_no_resources_key_the_chart_ignores(values):
    assert "resources" not in values, (
        "the crossplane chart ignores a top-level `resources:` key; use resourcesCrossplane")
    assert "resources" not in (values.get("rbacManager") or {}), (
        "the crossplane chart ignores `rbacManager.resources`; use top-level resourcesRBACManager")


@pytest.mark.parametrize("key", ["resourcesCrossplane", "resourcesRBACManager"])
def test_resources_set_under_the_keys_the_chart_reads(values, key):
    res = values.get(key)
    assert isinstance(res, dict), f"{key} must be a top-level mapping"
    for part in ("requests", "limits"):
        assert (res.get(part) or {}).get("memory"), f"{key}.{part}.memory must be set"
    # A memory request above its limit is rejected by the API server at sync time.
    def mib(q):
        q = str(q)
        return int(q[:-2]) * (1024 if q.endswith("Gi") else 1) if q[-2:] in ("Mi", "Gi") else None
    req, lim = mib(res["requests"]["memory"]), mib(res["limits"]["memory"])
    if req is not None and lim is not None:
        assert req <= lim, f"{key}: memory request {req}Mi is above the limit {lim}Mi"
