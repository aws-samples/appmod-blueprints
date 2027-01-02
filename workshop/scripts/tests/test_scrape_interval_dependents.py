"""Everything that reads AMP metrics fits the scrape interval (#1321).

rate(), irate() and increase() need two samples in their window. Four scrape intervals keep two
even when a scrape is missed, so that is the shortest window allowed here. These tests render the observability-aws and
grafana-dashboards charts with their default interval and check each query window and the
interval Grafana is told.

Not covered: dashboards loaded by URL, and windows users set in metrics.evaluationCriteria.

Run:  python -m pytest workshop/scripts/tests/test_scrape_interval_dependents.py -q
"""
import json
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
if not shutil.which("helm"):
    pytest.skip("helm not available", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")
SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
WINDOW = re.compile(r"\[(\d+)([smhd])(?::[^\]]*)?\]")
CLUSTER = {"clusterArn": "arn:aws:eks:us-west-2:111122223333:cluster/acme",
           "subnetIds": "subnet-1", "securityGroupIds": "sg-1"}


def _seconds(text):
    number, unit = re.fullmatch(r"(\d+)([smhd])", text).groups()
    return int(number) * SECONDS[unit]


def _render(tmp_path, chart, values):
    path = tmp_path / f"{chart}.yaml"
    path.write_text(yaml.safe_dump(values))
    res = subprocess.run(["helm", "template", "t", os.path.join(CHARTS, chart), "-f", str(path)],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return [d for d in yaml.safe_load_all(res.stdout) if d]


@pytest.fixture
def observability(tmp_path):
    return _render(tmp_path, "observability-aws", {
        "resourcePrefix": "acme",
        "aws": {"region": "us-west-2", "accountId": "111122223333", "clusterName": "hub"},
        "scraper": {"clusterArn": CLUSTER["clusterArn"], "clusterSubnetIds": "subnet-1",
                    "clusterSecurityGroupIds": "sg-1"},
        "spokeScrapers": {"spoke-dev": CLUSTER, "spoke-prod": CLUSTER}})


@pytest.fixture
def grafana(tmp_path):
    return _render(tmp_path, "grafana-dashboards", {"devlake": {"enabled": False}})


def _scrape_configs(docs):
    return {d["metadata"]["name"]: yaml.safe_load(d["spec"]["forProvider"]["scrapeConfiguration"])
            for d in docs if d["kind"] == "Scraper"}


@pytest.fixture
def interval(observability):
    found = {c["global"]["scrape_interval"] for c in _scrape_configs(observability).values()}
    assert len(found) == 1, found
    return _seconds(found.pop())


def _rules(docs, name):
    data = next(d["spec"]["forProvider"]["data"] for d in docs
                if d["kind"] == "RuleGroupNamespace" and d["metadata"]["name"] == name)
    return [r for g in yaml.safe_load(data)["groups"] for r in g["rules"]]


def _expressions(node):
    """Every `expr` in a parsed dashboard or rule list."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "expr" and isinstance(value, str):
                yield value
            else:
                yield from _expressions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _expressions(value)


def _assert_windows_fit(expressions, interval):
    windows = [(int(n) * SECONDS[u], e) for e in expressions for n, u in WINDOW.findall(e)]
    assert windows, "no query window found: the test no longer reads the queries"
    short = [e for seconds, e in windows if seconds < 4 * interval]
    assert not short, f"window under {4 * interval}s: {short}"


def test_hub_and_spoke_scrapers_collect_every_60s(observability):
    configs = _scrape_configs(observability)
    assert sorted(configs) == ["acme-scraper-hub", "acme-scraper-spoke-dev", "acme-scraper-spoke-prod"]
    for name, config in configs.items():
        assert config["global"]["scrape_interval"] == "60s", name
        fast = [j["job_name"] for j in config["scrape_configs"]
                if _seconds(j.get("scrape_interval", "60s")) < 60]
        assert not fast, (name, fast)


@pytest.mark.parametrize("name", ["acme-recording-rules", "acme-alerting-rules"])
def test_rule_windows_survive_a_missed_scrape(observability, interval, name):
    _assert_windows_fit(_expressions(_rules(observability, name)), interval)


def test_node_cpu_rule_keeps_its_published_name(observability):
    rules = {r["record"]: r["expr"] for r in _rules(observability, "acme-recording-rules")}
    assert rules["node:node_cpu_utilisation:avg1m"] == \
        'avg by (node) (rate(node_cpu_seconds_total{mode!="idle"}[5m]))'


def test_dashboard_windows_survive_a_missed_scrape(grafana, interval):
    boards = [json.loads(d["spec"]["json"]) for d in grafana
              if d["kind"] == "GrafanaDashboard" and "json" in d["spec"]]
    assert len(boards) >= 2
    _assert_windows_fit(_expressions(boards), interval)


def test_grafana_is_told_the_scrape_interval(grafana, interval):
    source, = [d["spec"]["datasource"] for d in grafana
               if d["kind"] == "GrafanaDatasource" and d["spec"]["datasource"]["type"] == "prometheus"]
    assert _seconds(source["jsonData"]["timeInterval"]) == interval
