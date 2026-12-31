"""Hermetic test: postgresql is applied, and ready, before keycloak starts.

Why: in one wave Argo CD applies postgresql and keycloak together, then waits for
keycloak to be healthy. When the postgresql create fails (etcd throttle, HTTP 429, seen on
a fresh hub) keycloak starts with no database (UnknownHostException postgresql) and the
sync waits forever. In an earlier wave a failed postgresql create fails the sync and Argo CD
retries before keycloak is created.

An earlier wave only helps if "healthy" means "accepting connections": without a
readinessProbe the postgres pod is Ready as soon as the container starts, so keycloak
(next wave) could still start before the database listens. The probe closes that gap.

Run:  python -m pytest workshop/scripts/tests/test_keycloak_postgresql_wave_order.py -q
"""
import functools
import os
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "keycloak")
WAVE = "argocd.argoproj.io/sync-wave"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


@functools.lru_cache(maxsize=1)
def render():
    out = subprocess.run(
        ["helm", "template", "x", CHART, "--set", "aws.cluster_name=peeks-hub",
         "--set", "aws.region=us-west-2", "--set", "global.ingress_domain_name=x.example"],
        check=True, capture_output=True, text=True).stdout
    return tuple(d for d in yaml.safe_load_all(out) if d)


def one(kind, name):
    docs = [d for d in render() if d.get("kind") == kind and d["metadata"]["name"] == name]
    assert len(docs) == 1, f"expected one {kind}/{name}, got {len(docs)}"
    return docs[0]


def wave(kind, name):
    return int(one(kind, name)["metadata"]["annotations"][WAVE])


def test_postgresql_syncs_before_keycloak():
    assert wave("StatefulSet", "postgresql") < wave("StatefulSet", "keycloak")


def test_keycloak_syncs_before_its_ingress():
    # The ingress is a regular resource in a later wave. The keycloak-config Job is a
    # PostSync hook, so it runs after the whole Sync phase whatever its wave number.
    assert wave("StatefulSet", "keycloak") < wave("Ingress", "keycloak")


def test_postgres_has_pg_isready_readiness_probe():
    containers = one("StatefulSet", "postgresql")["spec"]["template"]["spec"]["containers"]
    pg = [c for c in containers if c["name"] == "postgres"]
    assert len(pg) == 1
    probe = pg[0].get("readinessProbe")
    assert probe, "postgres container needs a readinessProbe"
    cmd = " ".join(probe["exec"]["command"])
    assert "pg_isready" in cmd
    # TCP, not the Unix socket: the image's first-boot init server listens on the socket only.
    assert "-h 127.0.0.1" in cmd
    # Credentials must come from the env the keycloak-config Secret injects, through a shell:
    # kubelet does not expand $(VAR) from envFrom in probe commands.
    assert probe["exec"]["command"][:2] == ["sh", "-c"]
    assert '"$POSTGRES_USER"' in cmd and '"$POSTGRES_DB"' in cmd
    env_from = [e["secretRef"]["name"] for e in pg[0].get("envFrom", []) if "secretRef" in e]
    assert "keycloak-config" in env_from


def test_keycloak_config_secret_provides_probe_env():
    data = one("ExternalSecret", "keycloak-config")["spec"]["target"]["template"]["data"]
    assert data.get("POSTGRES_USER") and data.get("POSTGRES_DB")
