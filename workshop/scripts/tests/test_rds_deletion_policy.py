"""The DevLake Aurora database can be kept or deleted with its Kubernetes object (#1054 Part A).

- The RelationalDatabase RGD has a `deletionPolicy` field, "delete" by default, and stamps it as
  the ACK deletion-policy annotation on exactly the four AWS resources it creates.
- The devlake chart passes `rds.deletionPolicy` on only when it is set, and refuses a value other
  than "delete" or "retain": ACK keeps the AWS resource for any value that is not exactly
  "delete", so a typo would leave a database behind.
- The chart has no fallback for a missing `resourcePrefix` (#585).

Static checks and `helm template` only. The chart is rendered from a copy without its DevLake
sub-chart, which would have to be downloaded. No cluster, no network.

Run:  python -m pytest workshop/scripts/tests/test_rds_deletion_policy.py -q
"""
import json
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")
RGD = os.path.join(CHARTS, "kro", "resource-groups", "manifests", "rds", "rds-aurora-mysql-ack-rgd.yaml")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

ANNOTATION = "services.k8s.aws/deletion-policy"
ACK_GROUPS = {"rds.services.k8s.aws", "ec2.services.k8s.aws"}


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _annotation_by_id():
    return {r["id"]: r["template"]["metadata"].get("annotations", {}).get(ANNOTATION)
            for r in _load(RGD)["spec"]["resources"]}


def test_rgd_field_defaults_to_delete_and_allows_only_the_two_ack_values():
    field = _load(RGD)["spec"]["schema"]["spec"].get("deletionPolicy")
    assert field == 'string | default="delete" enum="delete,retain"'


def test_rgd_annotates_exactly_the_four_aws_resources():
    annotated = {i for i, v in _annotation_by_id().items() if v is not None}
    assert annotated == {"subnetgroup", "securitygroup", "cluster", "clusterinstance"}
    # A new AWS resource in this RGD must carry the annotation too.
    aws = {r["id"] for r in _load(RGD)["spec"]["resources"]
           if r["template"]["apiVersion"].split("/")[0] in ACK_GROUPS}
    assert aws == annotated


def test_rgd_annotation_value_is_the_field():
    values = {v for v in _annotation_by_id().values() if v is not None}
    assert values == {"${schema.spec.deletionPolicy}"}


@pytest.fixture
def render(tmp_path):
    chart = tmp_path / "devlake"
    shutil.copytree(os.path.join(CHARTS, "devlake"), chart)
    meta = _load(chart / "Chart.yaml")
    meta.pop("dependencies", None)  # only this chart's own templates are needed
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta))

    def run(prefix="acme", **rds):
        values = {"clusterName": "hub", "clusterRegion": "eu-west-1",
                  "rds": {"vpcId": "vpc-1", "privateSubnetIds": "subnet-a,subnet-b", **rds}}
        if prefix is not None:
            values["resourcePrefix"] = prefix
        (tmp_path / "values.json").write_text(json.dumps(values))
        return subprocess.run([HELM, "template", "devlake", str(chart), "-s", "templates/rds-ack.yaml",
                               "-f", str(tmp_path / "values.json")], capture_output=True, text=True)
    return run


def _spec(result):
    assert result.returncode == 0, result.stderr
    doc = yaml.safe_load(result.stdout)
    assert (doc["apiVersion"], doc["kind"]) == ("kro.run/v1alpha1", "RelationalDatabase")
    return doc["spec"]


@needs_helm
def test_chart_leaves_the_field_out_by_default(render):
    spec = _spec(render())
    assert "deletionPolicy" not in spec
    assert spec["resourcePrefix"] == "acme"
    for unset in ("", None):
        assert _spec(render(deletionPolicy=unset)) == spec


@needs_helm
@pytest.mark.parametrize("policy", ["delete", "retain"])
def test_chart_passes_the_policy_on_and_changes_nothing_else(render, policy):
    assert _spec(render(deletionPolicy=policy)) == {**_spec(render()), "deletionPolicy": policy}


@needs_helm
@pytest.mark.parametrize("policy", ["keep", "Retain", "Delete", "retain ", False, 0, ["retain"]])
def test_chart_refuses_any_other_policy(render, policy):
    result = render(deletionPolicy=policy)
    assert result.returncode != 0
    assert 'rds.deletionPolicy must be "delete" or "retain"' in result.stderr


@needs_helm
@pytest.mark.parametrize("prefix", [None, ""])
def test_chart_stops_without_a_resource_prefix(render, prefix):
    result = render(prefix=prefix)
    assert result.returncode != 0
    assert "resourcePrefix is required" in result.stderr


def test_registry_leaves_the_policy_to_the_overlays():
    """Argo CD lets valuesObject win over value files: a key set there could not be overridden
    by overlays/<...>/devlake/values.yaml, the place values.yaml documents."""
    values = _load(REGISTRY)["devlake"]["valuesObject"]
    assert "deletionPolicy" not in values["rds"]
    assert values["resourcePrefix"]
