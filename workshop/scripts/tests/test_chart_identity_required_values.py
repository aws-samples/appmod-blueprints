"""Hermetic tests: the addon charts never guess a prefix, region, account or bucket (#585).

A missing value stops the render with an error that names it. Before, devlake,
grafana-dashboards, grafana, platform-manifests and ray-operator fell back to `peeks`,
`us-west-2`, a sample account ID or `peeks-ray-models`, which belong to another stack.

`helm template` renders each chart from a copy without its `dependencies`, so no sub-chart
download is needed: every line under test is in the chart's own templates. No cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_chart_identity_required_values.py -q
"""
import copy
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry")
RAY_SERVICE = os.path.join(CHARTS, "kro", "resource-groups", "manifests", "ray-service",
                           "ray-service.yaml")
MODEL = {"enabled": True, "repoId": "org/m", "memory": "1Gi", "storageSize": "1Gi"}

# Every value each chart needs, shaped like its registry valuesObject.
VALUES = {
    "devlake": {
        "resourcePrefix": "kfr", "clusterName": "kfr-hub", "clusterRegion": "eu-west-1",
        "awsAccountId": "111122223333", "namespace": "devlake",
        "rds": {"vpcId": "vpc-1", "privateSubnetIds": "subnet-1,subnet-2"}},
    "grafana-dashboards": {
        "resourcePrefix": "kfr", "clusterName": "kfr-hub", "grafana_url": "g.example.test",
        "devlake": {"enabled": "true"}},
    "grafana": {
        "aws": {"region": "eu-west-1", "clusterName": "kfr-hub"},
        "ingress_domain_name": "example.test"},
    "platform-manifests": {
        "global": {"resourcePrefix": "kfr", "accountId": "111122223333",
                   "region": "eu-west-1", "clusterName": "kfr-hub"}},
    "ray-operator": {
        "global": {"clusterName": "kfr-hub"},
        "modelPrestage": {"enabled": True, "s3Bucket": "kfr-ray-models-111122223333",
                          "models": {"m": MODEL}}},
}
REQUIRED = [
    ("devlake", "resourcePrefix"),
    ("grafana-dashboards", "resourcePrefix"),
    ("grafana", "aws.region"),
    ("platform-manifests", "global.accountId"),
    ("platform-manifests", "global.resourcePrefix"),
    ("ray-operator", "modelPrestage.s3Bucket"),
]
ABSENT = object()


def _with(chart, path, value):
    """VALUES[chart] with the dotted path set to value, or removed for ABSENT."""
    values = copy.deepcopy(VALUES[chart])
    *parents, key = path.split(".")
    node = values
    for parent in parents:
        node = node[parent]
    if value is ABSENT:
        del node[key]
    else:
        node[key] = value
    return values


def _helm(tmp_path, chart, values):
    if not shutil.which("helm"):
        pytest.skip("helm not available")
    target = tmp_path / chart
    shutil.copytree(os.path.join(CHARTS, chart), target,
                    ignore=shutil.ignore_patterns("charts", "Chart.lock"))
    meta = yaml.safe_load((target / "Chart.yaml").read_text())
    meta.pop("dependencies", None)
    (target / "Chart.yaml").write_text(yaml.safe_dump(meta))
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    return subprocess.run(["helm", "template", "t", str(target), "-f", str(path)],
                          capture_output=True, text=True)


def _render(tmp_path, chart, values):
    res = _helm(tmp_path, chart, values)
    assert res.returncode == 0, res.stderr
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


@pytest.mark.parametrize("value", [ABSENT, "", None], ids=["absent", "empty", "null"])
@pytest.mark.parametrize("chart,path", REQUIRED, ids=[f"{c}-{p}" for c, p in REQUIRED])
def test_missing_value_stops_the_render_and_is_named(tmp_path, chart, path, value):
    res = _helm(tmp_path, chart, _with(chart, path, value))
    assert res.returncode != 0, res.stdout
    assert f"{path} is required" in res.stderr


def test_devlake_pushes_to_its_own_prefix(tmp_path):
    docs = _render(tmp_path, "devlake", VALUES["devlake"])
    data = docs["PushSecret", "devlake-mysql-endpoint-push"]["spec"]["data"]
    assert [(d["match"]["secretKey"], d["match"]["remoteRef"]["remoteKey"]) for d in data] == [
        ("EXTERNAL_URL", "kfr-devlake/mysql-connection"),
        ("MYSQL_ROOT_PASSWORD", "kfr-devlake/mysql-connection")]


def test_grafana_dashboards_reads_its_own_prefix(tmp_path):
    docs = _render(tmp_path, "grafana-dashboards", VALUES["grafana-dashboards"])
    data = docs["ExternalSecret", "grafana-mysql-creds"]["spec"]["data"]
    keys = {d["secretKey"]: d["remoteRef"]["key"] for d in data}
    assert keys["GRAFANA_MYSQL_URL"] == "kfr-devlake/mysql-connection"


def test_grafana_dashboards_needs_no_prefix_without_devlake(tmp_path):
    values = _with("grafana-dashboards", "resourcePrefix", ABSENT)
    values["devlake"]["enabled"] = "false"
    docs = _render(tmp_path, "grafana-dashboards", values)
    assert ("ExternalSecret", "grafana-mysql-creds") not in docs


def test_grafana_queries_the_given_region(tmp_path):
    docs = _render(tmp_path, "grafana", VALUES["grafana"])
    config = docs["ConfigMap", "grafana-datasources-config"]["data"]["datasources.yaml"]
    regions = {d["name"]: d["jsonData"]["defaultRegion"]
               for d in yaml.safe_load(config)["datasources"] if "defaultRegion" in d["jsonData"]}
    assert regions == {"CloudWatch": "eu-west-1", "X-Ray": "eu-west-1"}


def test_platform_manifests_selects_its_own_roles(tmp_path):
    docs = _render(tmp_path, "platform-manifests", VALUES["platform-manifests"])
    assert {name: d["spec"]["arn"] for (_, name), d in docs.items()} == {
        "ray-system-iam": "arn:aws:iam::111122223333:role/kfr-cluster-mgmt-iam",
        "ray-system-eks": "arn:aws:iam::111122223333:role/kfr-cluster-mgmt-eks"}


def test_platform_manifests_without_global_renders_nothing(tmp_path):
    assert _render(tmp_path, "platform-manifests", {}) == {}


def test_ray_prestage_uses_the_given_bucket(tmp_path):
    docs = _render(tmp_path, "ray-operator", VALUES["ray-operator"])
    job = docs["Job", "kfr-hub-m-prestage"]
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    assert re.findall(r"s3://\S+", script) == ["s3://kfr-ray-models-111122223333/models/m/"] * 2


@pytest.mark.parametrize("prestage", [
    {"enabled": False, "models": {"m": MODEL}},
    {"enabled": True, "models": {"m": {**MODEL, "enabled": False}}},
], ids=["prestage-off", "no-model-enabled"])
def test_ray_needs_no_bucket_without_a_prestage_job(tmp_path, prestage):
    docs = _render(tmp_path, "ray-operator",
                   {"global": {"clusterName": "kfr-hub"}, "modelPrestage": prestage})
    assert not [kind for kind, _ in docs if kind == "Job"]


def test_ray_service_volume_reads_the_schema_without_a_second_default():
    with open(RAY_SERVICE) as f:
        spec = yaml.safe_load(f)["spec"]
    volume = next(r for r in spec["resources"] if r["id"] == "s3pv")["template"]["spec"]
    assert volume["mountOptions"] == ["allow-delete", "region ${schema.spec.awsRegion}"]
    assert volume["csi"]["volumeHandle"] == "${schema.spec.s3ModelBucket}"
    assert volume["csi"]["volumeAttributes"]["bucketName"] == "${schema.spec.s3ModelBucket}"
    # The plain references are safe only while the schema fills both fields in.
    assert spec["schema"]["spec"]["awsRegion"] == 'string | default="us-west-2"'
    assert spec["schema"]["spec"]["s3ModelBucket"] == 'string | default="peeks-ray-models"'


@pytest.mark.parametrize("registry,chart,path", [
    ("platform.yaml", "devlake", "resourcePrefix"),
    ("observability.yaml", "grafana-dashboards", "resourcePrefix"),
    ("observability.yaml", "grafana", "aws.region"),
    ("platform.yaml", "platform-manifests", "global.accountId"),
    ("platform.yaml", "platform-manifests", "global.resourcePrefix"),
])
def test_registry_passes_every_required_value(registry, chart, path):
    with open(os.path.join(REGISTRY, registry)) as f:
        node = yaml.safe_load(f)[chart]["valuesObject"]
    for key in path.split("."):
        node = node[key]
    assert node
