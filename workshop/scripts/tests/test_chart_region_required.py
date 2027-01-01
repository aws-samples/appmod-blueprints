"""No chart guesses an AWS region (#1270).

kro-clusters, platform-cluster-kro and keycloak used to fall back to us-west-2 when no region
was given, so a platform in another region silently created or called resources in us-west-2.

1. Without a region (missing, empty or null) each chart stops and names the value to set.
2. With a region, that region is rendered: the cluster's own value wins over the global one.
3. Every in-repo caller passes the region from the hub's aws_region annotation, and no
   ApplicationSet uses platform-cluster-kro (so it has no caller to check).

Renders with the local helm only: no cluster, no AWS, no network.

Run:  python -m pytest workshop/scripts/tests/test_chart_region_required.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
GITOPS = os.path.join(REPO, "gitops")
KRO = os.path.join(GITOPS, "abstractions", "kro", "kro-clusters")
CLAIM = os.path.join(GITOPS, "abstractions", "resource-groups-kro", "platform-cluster-kro")
KEYCLOAK = os.path.join(GITOPS, "addons", "charts", "keycloak")
ANNOTATION = "{{.metadata.annotations.aws_region}}"
ACCT = "111122223333"
UNSET = object()
NO_REGION = pytest.mark.parametrize("empty", [UNSET, "", None], ids=["missing", "empty", "null"])

HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")


def helm(chart, values, tmp_path):
    f = tmp_path / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    return subprocess.run([HELM, "template", "x", chart, "-f", str(f)],
                          capture_output=True, text=True, timeout=60)


def rendered(r):
    assert r.returncode == 0, r.stderr
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def with_region(d, key, value):
    return d if value is UNSET else {**d, key: value}


def claim_regions(docs):
    return {d["metadata"]["name"]: (d["spec"]["region"], d["spec"]["managementRegion"])
            for d in docs if d["kind"] == "EksclusterWithVpc"}


# --- kro-clusters ---------------------------------------------------------------------------
def kro_values(clusters, default_region=UNSET, **extra):
    g = {"accountId": ACCT, "resourcePrefix": "acme", **extra}
    return {"global": with_region(g, "defaultRegion", default_region), "clusters": clusters}


@needs_helm
@NO_REGION
def test_kro_clusters_without_a_region_stops_and_names_the_cluster(tmp_path, empty):
    r = helm(KRO, kro_values({"dev": with_region({}, "region", empty)}, empty), tmp_path)
    assert r.returncode != 0, "rendered without a region"
    assert 'cluster "dev" has no AWS region' in r.stderr
    assert "clusters.dev.region or global.defaultRegion" in r.stderr


@needs_helm
def test_kro_clusters_region_precedence(tmp_path):
    clusters = {"own": {"region": "eu-west-1"}, "inherits": {}, "empty": {"region": ""}}
    docs = rendered(helm(KRO, kro_values(clusters, "ap-south-1"), tmp_path))
    assert claim_regions(docs) == {
        "own": ("eu-west-1", "eu-west-1"),
        "inherits": ("ap-south-1", "ap-south-1"),
        "empty": ("ap-south-1", "ap-south-1"),
    }


@needs_helm
def test_kro_clusters_own_region_needs_no_global(tmp_path):
    docs = rendered(helm(KRO, kro_values({"dev": {"region": "eu-west-1"}}), tmp_path))
    assert claim_regions(docs) == {"dev": ("eu-west-1", "eu-west-1")}


@needs_helm
def test_kro_clusters_region_gap_fails_only_its_own_application(tmp_path):
    # One Application per cluster (global.targetCluster): a cluster without a region must not
    # stop the others.
    clusters = {"good": {"region": "eu-west-1"}, "bad": {}}
    docs = rendered(helm(KRO, kro_values(clusters, targetCluster="good"), tmp_path))
    assert claim_regions(docs) == {"good": ("eu-west-1", "eu-west-1")}
    r = helm(KRO, kro_values(clusters, targetCluster="bad"), tmp_path)
    assert r.returncode != 0 and 'cluster "bad" has no AWS region' in r.stderr


# --- platform-cluster-kro -------------------------------------------------------------------
def claim_values(region=UNSET, global_region=UNSET):
    g = {"accountId": ACCT, "repoUrl": "https://git.example/r.git", "repoRevision": "main"}
    return with_region({"clusterName": "dev", "global": with_region(g, "region", global_region)},
                       "region", region)


@needs_helm
@NO_REGION
def test_platform_cluster_kro_without_a_region_stops(tmp_path, empty):
    r = helm(CLAIM, claim_values(empty, empty), tmp_path)
    assert r.returncode != 0, "rendered without a region"
    assert "Set region or global.region" in r.stderr


@needs_helm
def test_platform_cluster_kro_without_any_global_names_the_region(tmp_path):
    r = helm(CLAIM, {"clusterName": "dev"}, tmp_path)
    assert r.returncode != 0
    assert "Set region or global.region" in r.stderr


@needs_helm
@pytest.mark.parametrize("region,global_region,want", [
    ("eu-west-1", "ap-south-1", "eu-west-1"),
    ("eu-west-1", UNSET, "eu-west-1"),
    (UNSET, "ap-south-1", "ap-south-1"),
    ("", "ap-south-1", "ap-south-1"),
], ids=["own-wins", "own-only", "global-only", "empty-own"])
def test_platform_cluster_kro_region_precedence(tmp_path, region, global_region, want):
    docs = rendered(helm(CLAIM, claim_values(region, global_region), tmp_path))
    assert claim_regions(docs) == {"dev": (want, want)}


# --- keycloak -------------------------------------------------------------------------------
def keycloak_values(region=UNSET, backend="crossplane"):
    return {"aws": with_region({"cluster_name": "acme-hub"}, "region", region),
            "clientProvisioner": {"identityBackend": backend}}


@needs_helm
@pytest.mark.parametrize("backend", ["crossplane", "ack"])
@NO_REGION
def test_keycloak_without_a_region_stops(tmp_path, empty, backend):
    r = helm(KEYCLOAK, keycloak_values(empty, backend), tmp_path)
    assert r.returncode != 0, "rendered without a region"
    assert "aws.region is required" in r.stderr


@needs_helm
@pytest.mark.parametrize("backend", ["crossplane", "ack"])
def test_keycloak_renders_only_the_given_region(tmp_path, backend):
    r = helm(KEYCLOAK, keycloak_values("eu-west-1", backend), tmp_path)
    rendered(r)
    assert "--region eu-west-1" in r.stdout      # the Secrets Manager calls of the config Job
    assert "us-west-2" not in r.stdout


# --- callers --------------------------------------------------------------------------------
def load(*path):
    with open(os.path.join(GITOPS, *path)) as f:
        return yaml.safe_load(f)


def squeeze(s):
    return s.replace(" ", "")


def test_clusters_kro_appset_passes_the_hub_region():
    def helm_sources(node):
        if isinstance(node, dict):
            if str(node.get("path", "")).endswith("abstractions/kro/kro-clusters") and "helm" in node:
                yield node
            for v in node.values():
                yield from helm_sources(v)
        elif isinstance(node, list):
            for v in node:
                yield from helm_sources(v)
    sources = list(helm_sources(load("bootstrap", "clusters-kro.yaml")))
    assert len(sources) == 1
    got = sources[0]["helm"]["valuesObject"]["global"]["defaultRegion"]
    assert squeeze(got) == ANNOTATION


def test_keycloak_registry_entry_passes_the_hub_region():
    entry = load("addons", "registry", "security.yaml")["keycloak"]
    assert entry["path"].endswith("addons/charts/keycloak")
    assert squeeze(entry["valuesObject"]["aws"]["region"]) == ANNOTATION


def test_no_applicationset_uses_platform_cluster_kro():
    # If one is added, it must pass region or global.region: check it here then.
    users = []
    for sub in ("bootstrap", os.path.join("addons", "registry"), "fleet"):
        for root, _, files in os.walk(os.path.join(GITOPS, sub)):
            for name in files:
                if name.endswith((".yaml", ".yml", ".json")):
                    p = os.path.join(root, name)
                    with open(p) as f:
                        if any("platform-cluster-kro" in ln and not ln.lstrip().startswith("#") for ln in f):
                            users.append(os.path.relpath(p, REPO))
    assert users == []
