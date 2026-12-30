"""The Backstage startup probe must fail when the backend did not start (#1275).

Paths under /backstage are answered by the web page with 200 even after "Backend startup
failed", so the probe has to use the backend's own readiness endpoint. Renders the chart
with `helm template`; no cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_backstage_startup_probe.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "backstage")

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


@pytest.fixture(scope="module")
def container():
    out = subprocess.run(["helm", "template", "x", CHART], check=True, capture_output=True, text=True).stdout
    dep = next(d for d in yaml.safe_load_all(out)
               if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "backstage")
    return next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "backstage")


def test_startup_probe_uses_backend_readiness_not_the_web_page(container):
    get = container["startupProbe"]["httpGet"]
    assert not get["path"].startswith("/backstage")
    assert get["path"] == "/.backstage/health/v1/readiness"
    assert get["port"] == "http"


def test_startup_probe_leaves_600s_for_first_boot_migrations(container):
    probe = container["startupProbe"]
    assert probe["failureThreshold"] * probe["periodSeconds"] >= 600


def test_no_liveness_probe(container):
    # The liveness endpoint stays 200 after a failed start, so it would add nothing.
    assert "livenessProbe" not in container
