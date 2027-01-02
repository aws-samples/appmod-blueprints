"""Grafana dashboards loaded by URL come from a fixed release, never from a branch (#1372).

A URL with a branch name lets a change in another repository reach our Grafana without review.
These tests render the grafana-dashboards chart and read the URLs. Nothing is downloaded, so they
do not show that a tag exists or what a dashboard contains.

Run:  python -m pytest workshop/scripts/tests/test_dashboard_urls_pinned.py -q
"""
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
if not shutil.which("helm"):
    pytest.skip("helm not available", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "grafana-dashboards")
RAW = "https://raw.githubusercontent.com/"
ACCELERATOR = "aws-observability/aws-observability-accelerator"
# A release tag such as v0.3.2 or v1.0.3-beta7, or a full commit ID.
PINNED = re.compile(re.escape(RAW) + r"[^/]+/[^/]+/(?:refs/tags/)?"
                    r"(?:v?\d+\.\d+\.\d+(?:-[\w.]+)?|[0-9a-f]{40})/.+")


def _urls(chart):
    """Name and URL of every dashboard that the chart loads by URL, with DevLake on."""
    res = subprocess.run(["helm", "template", "t", str(chart), "--set", "devlake.enabled=true",
                          "--set", "resourcePrefix=acme"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return {d["metadata"]["name"]: d["spec"]["url"] for d in yaml.safe_load_all(res.stdout)
            if d and d["kind"] == "GrafanaDashboard" and "url" in d["spec"]}


def _unpinned(urls):
    return {name: url for name, url in urls.items() if not PINNED.fullmatch(url)}


def test_every_dashboard_url_is_pinned():
    urls = _urls(CHART)
    assert any(ACCELERATOR in url for url in urls.values()), "no accelerator dashboard was read"
    assert not _unpinned(urls), "use a release tag or a full commit ID"


def test_accelerator_dashboards_share_one_release_not_older_than_v0_3_2():
    # v0.2.0 has an older cluster dashboard: other network queries, another cluster preselected.
    refs = {url.removeprefix(f"{RAW}{ACCELERATOR}/").split("/")[0]
            for url in _urls(CHART).values() if ACCELERATOR in url}
    assert len(refs) == 1, refs
    version = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", refs.pop())
    assert version, "not a release tag"
    assert tuple(map(int, version.groups())) >= (0, 3, 2)


@pytest.mark.parametrize("url", [
    f"{RAW}{ACCELERATOR}/main/artifacts/new.json",
    f"{RAW}{ACCELERATOR}/refs/heads/main/artifacts/new.json",
    f"{RAW}{ACCELERATOR}/refs/heads/v0.3.2/artifacts/new.json",
    f"{RAW}{ACCELERATOR}/release-0.3/artifacts/new.json",
    f"{RAW}{ACCELERATOR}/v0.3/artifacts/new.json",
    f"https://github.com/{ACCELERATOR}/raw/main/artifacts/new.json",
    f"{RAW}another/repository/main/new.json",
], ids=["main", "refs-heads", "branch-named-like-a-tag", "release-branch", "short-version",
        "github-raw", "other-repository"])
def test_a_new_dashboard_on_a_branch_is_found(tmp_path, url):
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    with open(chart / "templates" / "observability-dashboards.yaml", "a") as f:
        f.write(f"""
---
apiVersion: grafana.integreatly.org/v1beta1
kind: GrafanaDashboard
metadata:
  name: eleventh
spec:
  url: "{url}"
""")
    assert _unpinned(_urls(chart)) == {"eleventh": url}
