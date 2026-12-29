"""Hermetic test: the postgresql StatefulSet syncs in an earlier wave than keycloak.

Why: in one wave Argo CD applies postgresql and keycloak together, then waits for
keycloak to be healthy. When the postgresql create fails (etcd throttle, HTTP 429, seen on
a fresh hub) keycloak starts with no database (UnknownHostException postgresql) and the
sync waits forever. In an earlier wave a failed postgresql create fails the sync and Argo CD
retries before keycloak is created.

Run:  python -m pytest workshop/scripts/tests/test_keycloak_postgresql_wave_order.py -q
"""
import os
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "keycloak")
WAVE = "argocd.argoproj.io/sync-wave"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def wave(name):
    out = subprocess.run(
        ["helm", "template", "x", CHART, "--set", "aws.cluster_name=peeks-hub",
         "--set", "aws.region=us-west-2", "--set", "global.ingress_domain_name=x.example"],
        check=True, capture_output=True, text=True).stdout
    sts = [d for d in yaml.safe_load_all(out)
           if d and d.get("kind") == "StatefulSet" and d["metadata"]["name"] == name]
    assert len(sts) == 1
    return int(sts[0]["metadata"]["annotations"][WAVE])


def test_postgresql_syncs_before_keycloak():
    assert wave("postgresql") < wave("keycloak")


def test_keycloak_syncs_before_its_config_job():
    # keycloak-config Job and ingress sit at wave 10
    assert wave("keycloak") < 10
