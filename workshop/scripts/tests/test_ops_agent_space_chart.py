"""ops-agent-space addon: disabled by default, roles render with the documented trust, no hard-coded env values.

Run:  python -m pytest workshop/scripts/tests/test_ops_agent_space_chart.py -q
"""
import json
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "ops-agent-space")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")
BASE = ["--set", "aws.region=eu-west-1", "--set", "aws.clusterName=acme-hub", "--set", "aws.accountId=111122223333"]


def render(*extra):
    r = subprocess.run([HELM, "template", "t", CHART, "--namespace", "acme-hub", *BASE, *extra],
                       capture_output=True, text=True)
    return r


def test_flag_disabled_by_default_and_registry_gated():
    ov = yaml.safe_load(open(os.path.join(REPO, "workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml")))
    assert ov["enabledAddons"]["ops_agent_space"] is False
    reg = yaml.safe_load(open(os.path.join(REPO, "gitops/addons/registry/platform.yaml")))
    exprs = {e["key"]: (e["operator"], e["values"]) for e in reg["ops_agent_space"]["selector"]["matchExpressions"]}
    assert exprs["enable_ops_agent_space"] == ("In", ["true"])
    assert exprs["provider"] == ("In", ["kro-ack"])
    # no syncPolicy copy: the entry inherits _defaults.yaml (CreateNamespace etc.)
    assert "syncPolicy" not in reg["ops_agent_space"]
    # namespace routes the CRs to the hub IAMRoleSelector (multi-acct)
    assert reg["ops_agent_space"]["namespace"] == "{{.metadata.annotations.aws_cluster_name}}"


@needs_helm
def test_roles_trust_and_policies():
    r = render()
    assert r.returncode == 0, r.stderr
    roles = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert [d["metadata"]["name"] for d in roles] == ["acme-hub-ops-agent-space", "acme-hub-ops-agent-operator"]
    space, op = roles
    trust = json.loads(space["spec"]["assumeRolePolicyDocument"])["Statement"][0]
    assert trust["Principal"]["Service"] == "aidevops.amazonaws.com"
    for role in (space, op):
        t = json.loads(role["spec"]["assumeRolePolicyDocument"])["Statement"][0]
        assert t["Condition"]["StringEquals"]["aws:SourceAccount"] == "111122223333"
    assert trust["Condition"]["ArnLike"]["aws:SourceArn"] == "arn:aws:aidevops:eu-west-1:111122223333:agentspace/*"
    assert space["metadata"]["namespace"] == op["metadata"]["namespace"] == "acme-hub"
    slr = json.loads(space["spec"]["inlinePolicies"]["AllowCreateServiceLinkedRoles"])["Statement"][0]
    assert slr["Action"] == ["iam:CreateServiceLinkedRole"]
    assert slr["Resource"] == ["arn:aws:iam::111122223333:role/aws-service-role/resource-explorer-2.amazonaws.com/AWSServiceRoleForResourceExplorer"]
    assert space["spec"]["policies"] == ["arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy"]
    assert op["spec"]["policies"] == ["arn:aws:iam::aws:policy/AIDevOpsOperatorAppAccessPolicy"]
    assert json.loads(op["spec"]["assumeRolePolicyDocument"])["Statement"][0]["Action"] == ["sts:AssumeRole", "sts:TagSession"]


RETAIN = "services.k8s.aws/deletion-policy"


@needs_helm
def test_retain_by_default_and_absent_when_disabled():
    for extra, expected in (([], "retain"), (["--set", "retainRoles=false"], None)):
        r = render(*extra)
        assert r.returncode == 0, r.stderr
        for d in (x for x in yaml.safe_load_all(r.stdout) if x):
            assert d["metadata"]["annotations"].get(RETAIN) == expected


@needs_helm
def test_role_name_limit_and_underscore():
    long = "x" * 46
    r = subprocess.run([HELM, "template", "t", CHART, "--set", "aws.region=r", "--set", f"aws.clusterName={long}",
                        "--set", "aws.accountId=111122223333"], capture_output=True, text=True)
    assert r.returncode != 0 and "64 characters" in r.stderr
    r = render("--set", "operatorRoleName=Ops_Op")
    assert r.returncode == 0, r.stderr
    names = [d["metadata"]["name"] for d in yaml.safe_load_all(r.stdout) if d]
    assert "ops-op" in names


@needs_helm
def test_no_secondary_account_support():
    r = render("--set", "secondaryAccounts[0].accountId=444455556666")
    assert r.returncode == 0 and len([d for d in yaml.safe_load_all(r.stdout) if d]) == 2


@needs_helm
def test_agent_space_region_drives_source_arn():
    r = render("--set", "agentSpace.region=us-east-1")
    assert r.returncode == 0, r.stderr
    for d in (x for x in yaml.safe_load_all(r.stdout) if x):
        t = json.loads(d["spec"]["assumeRolePolicyDocument"])["Statement"][0]
        assert t["Condition"]["ArnLike"]["aws:SourceArn"] == "arn:aws:aidevops:us-east-1:111122223333:agentspace/*"


@needs_helm
def test_agent_space_role_name_limit():
    r = render("--set", "agentSpaceRoleName=" + "y" * 65)
    assert r.returncode != 0 and "64 characters" in r.stderr


@needs_helm
@pytest.mark.parametrize("bad", ["111", "1234567890123", "abcdefghijkl", "2.9e+11"])
def test_account_id_must_be_12_digits(bad):
    r = subprocess.run([HELM, "template", "t", CHART, "--set", "aws.region=eu-west-1", "--set", "aws.clusterName=acme-hub",
                        "--set-string", f"aws.accountId={bad}"], capture_output=True, text=True)
    assert r.returncode != 0 and "12 digits" in r.stderr


@needs_helm
def test_unquoted_numeric_account_id_is_rejected_or_exact():
    # --set parses 444455556666 as a number; a value that renders in scientific notation must fail, not render.
    r = subprocess.run([HELM, "template", "t", CHART, "--set", "aws.region=eu-west-1", "--set", "aws.clusterName=acme-hub",
                        "--set", "aws.accountId=444455556666"], capture_output=True, text=True)
    assert r.returncode != 0 or "e+" not in r.stdout
