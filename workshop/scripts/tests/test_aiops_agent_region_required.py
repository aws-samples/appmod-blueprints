"""The aiops-agent chart never guesses an AWS region (#1270, rows 9 and 10).

The registry entry and the chart both fell back to us-west-2, so a hub in another region whose
secret had no aws_region annotation silently got us-west-2 ARNs and IAM names.

1. Without a region (missing, empty or null) the chart stops and names the value, whichever of
   its templates renders first.
2. With a region, only that region is rendered, and the IAM names hash it.
3. The registry entry passes the hub's aws_region annotation with no default, so a hub secret
   without it ends in the chart's error.
4. Every cluster provider writes aws_region for the hub.

Renders with the local helm only: no cluster, no AWS, no network.

Run:  python -m pytest workshop/scripts/tests/test_aiops_agent_region_required.py -q
"""
import hashlib
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "workshop", "aiops-agent", "chart")
PLATFORM = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
PROVIDERS = os.path.join(REPO, "cluster-providers")
MESSAGE = "aiops-agent: region is required"
AWS_REGION = re.compile(r"\b(?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:[a-z]+-)+\d\b")
UNSET = object()
BASE = {"accountId": "111122223333", "clusterPrefix": "acme"}
GITLAB = {"gitlabDomain": "gitlab.example.invalid",
          "fleetRepoUrl": "https://gitlab.example.invalid/user1/fleet-config.git"}

HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")


def read(path):
    with open(path) as f:
        return f.read()


def helm(tmp_path, values, chart=CHART):
    f = tmp_path / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    return subprocess.run([HELM, "template", "aiops-agent", str(chart), "-f", str(f)],
                          capture_output=True, text=True, timeout=60)


def entry_region():
    return yaml.safe_load(read(PLATFORM))["aiops-agent"]["valuesObject"]["region"]


# --- no region: stop ------------------------------------------------------------------------
@needs_helm
@pytest.mark.parametrize("template", ["application.yaml", "spoke-access.yaml"])
@pytest.mark.parametrize("empty", [UNSET, "", None], ids=["missing", "empty", "null"])
def test_each_template_alone_stops_without_a_region(tmp_path, template, empty):
    # Helm picks the render order, so keep one template at a time.
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    manifests = [p for p in (chart / "templates").iterdir() if p.suffix == ".yaml"]
    assert {p.name for p in manifests} == {"application.yaml", "spoke-access.yaml"}
    for p in manifests:
        if p.name != template:
            p.unlink()
    values = BASE if empty is UNSET else {**BASE, "region": empty}
    r = helm(tmp_path, values, chart)
    assert r.returncode != 0, "rendered without a region"
    assert MESSAGE in r.stderr and "aws_region" in r.stderr


def test_templates_read_the_region_only_through_the_checked_helper():
    reads = []
    for name in os.listdir(os.path.join(CHART, "templates")):
        text = read(os.path.join(CHART, "templates", name))
        reads += [(name, ln.strip()) for ln in text.splitlines() if re.search(r"\.region\b(?!\")", ln)]
    assert [n for n, _ in reads] == ["_helpers.tpl"], reads
    assert "required" in reads[0][1]


# --- a region: only that one ----------------------------------------------------------------
@needs_helm
@pytest.mark.parametrize("forge", [{}, GITLAB], ids=["none", "gitlab"])
def test_only_the_given_region_is_rendered(tmp_path, forge):
    r = helm(tmp_path, {**BASE, **forge, "region": "eu-west-1"})
    assert r.returncode == 0, r.stderr
    assert set(AWS_REGION.findall(r.stdout)) == {"eu-west-1"}


@needs_helm
@pytest.mark.parametrize("region", ["us-west-2", "eu-west-1"])
@pytest.mark.parametrize("key,name", [
    ("aiops-agent/eks-read-mcp", "acme-hub-eks-read-mcp-{}-role"),
    ("aiops-agent/aiops-agent-hub/eks-read-access", "acme-hub-aiops-agent-hub-eks-read-access-{}-iam-policy"),
], ids=["role", "policy"])
def test_iam_names_hash_the_given_region(tmp_path, region, key, name):
    # Same rule as the platform traits; a changed name would replace the IAM role or policy.
    digest = hashlib.sha256(f"{region}/acme-hub/{key}".encode()).hexdigest()[:8]
    r = helm(tmp_path, {**BASE, "region": region})
    assert r.returncode == 0, r.stderr
    assert name.format(digest) in r.stdout


# --- registry entry -------------------------------------------------------------------------
def test_registry_entry_passes_the_annotation_without_a_default():
    assert entry_region().replace(" ", "") == '{{index.metadata.annotations"aws_region"}}'


@needs_helm
@pytest.mark.parametrize("annotations,want", [
    ({"aws_region": "eu-west-1"}, "eu-west-1"),
    ({"aws_region": ""}, None),
    ({"aws_cluster_name": "acme-hub"}, None),
], ids=["set", "empty", "missing"])
def test_hub_secret_without_the_annotation_ends_in_the_chart_error(tmp_path, annotations, want):
    # Helm's tpl stands in for Argo CD's goTemplate: `index` on a missing annotation gives "" in both.
    filler = tmp_path / "filler"
    (filler / "templates").mkdir(parents=True)
    (filler / "Chart.yaml").write_text("apiVersion: v2\nname: filler\nversion: 0.1.0\n")
    (filler / "templates" / "out.yaml").write_text('region: {{ tpl .Values.t .Values.p | quote }}\n')
    r = helm(tmp_path, {"t": entry_region(), "p": {"metadata": {"annotations": annotations}}}, filler)
    assert r.returncode == 0, r.stderr
    region = yaml.safe_load(r.stdout)["region"]
    r = helm(tmp_path, {**BASE, "region": region})
    if want:
        assert region == want and r.returncode == 0, r.stderr
    else:
        assert r.returncode != 0 and MESSAGE in r.stderr


# --- where the annotation comes from ----------------------------------------------------------
@pytest.mark.parametrize("provider", sorted(
    d for d in os.listdir(PROVIDERS) if os.path.isfile(os.path.join(PROVIDERS, d, "Taskfile.yaml"))
    and d != "common"))
def test_every_cluster_provider_writes_the_hub_region(provider):
    text = read(os.path.join(PROVIDERS, provider, "Taskfile.yaml"))
    assert re.search(r'"?aws_region"?: ?"(?:\{\{\.AWS_REGION\}\}|AWS_REGION)"', text)
