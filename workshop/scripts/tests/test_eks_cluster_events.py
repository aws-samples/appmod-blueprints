"""eksclusterevents.kro.run RGD + eks-cluster-events chart + EventBridge sweep reaper.

Static checks only (no cluster, no AWS): the registry gates both apps and keeps the RGD out
of the shared kro-manifests wave chain; the kro capability may touch every ACK group the RGD
uses; the provisioning policy covers every AWS name the RGD creates and nothing is wider
than needed; every queue/topic policy admits only events.amazonaws.com from its own rule;
the chart renders one instance per entry and refuses bad input; the sweep removes rule
targets before the rule and never takes a rule it does not own.

Run:  python -m pytest workshop/scripts/tests/test_eks_cluster_events.py -q
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import types

import pytest

yaml = pytest.importorskip("yaml")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sweep.reapers import events as events_reaper  # noqa: E402
from sweep.reapers import finalnet  # noqa: E402

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD = os.path.join(REPO, "gitops/addons/charts/kro/resource-groups/manifests/eks-cluster-events/eksclusterevents-rgd.yaml")
CHART = os.path.join(REPO, "gitops/addons/charts/eks-cluster-events")
REGISTRY = os.path.join(REPO, "gitops/addons/registry/platform.yaml")
RBAC = os.path.join(REPO, "gitops/addons/charts/eks-capabilities-rbac/templates/rbac.yaml")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

ACCOUNT, REGION, PREFIX, NAME, NS = "111122223333", "eu-west-1", "acme", "ev", "eks-cluster-events"
BASE = f"{PREFIX}-{NAME}"
RULE_ARN = f"arn:aws:events:{REGION}:{ACCOUNT}:rule/{BASE}"
ALERT_RULE_ARN = RULE_ARN + "-alerts"
SUBST = {
    "${schema.spec.region}": REGION, "${schema.spec.accountId}": ACCOUNT,
    "${schema.spec.resourcePrefix}": PREFIX, "${schema.metadata.name}": NAME,
    "${schema.metadata.namespace}": NS,
}


def subst(s):
    for k, v in SUBST.items():
        s = s.replace(k, v)
    return s


@pytest.fixture(scope="module")
def rgd():
    return yaml.safe_load(open(RGD))


@pytest.fixture(scope="module")
def nodes(rgd):
    return {r["id"]: r for r in rgd["spec"]["resources"]}


def _group(api_version):
    return api_version.split("/")[0] if "/" in api_version else ""


# ── registry ───────────────────────────────────────────────────────────────────

def test_registry_gates_and_exclusions():
    reg = yaml.safe_load(open(REGISTRY))
    for app in ("kro-manifests", "kro-manifests-hub"):
        assert "eks-cluster-events/**" in reg[app]["directory"]["exclude"], app
    rgd_app, inst = reg["kro-eks-cluster-events-rgd-hub"], reg["eks-cluster-events"]
    assert rgd_app["path"].endswith("addons/charts/kro/resource-groups/manifests/eks-cluster-events")
    assert inst["path"].endswith("addons/charts/eks-cluster-events")
    for app in (rgd_app, inst):
        exprs = {e["key"]: (e["operator"], e["values"]) for e in app["selector"]["matchExpressions"]}
        assert exprs["enable_eks_cluster_events"] == ("In", ["true"])
        assert exprs["enable_kro_manifests_hub"] == ("In", ["true"])
        assert "syncPolicy" not in app
    for app in (rgd_app, inst):
        assert {e["key"]: e["values"] for e in app["selector"]["matchExpressions"]}["provider"] == ["kro-ack"]
    wave = lambda a: int(a["annotationsAppSet"]["argocd.argoproj.io/sync-wave"])  # noqa: E731
    assert wave(rgd_app) < wave(inst)
    assert set(inst["valuesObject"]["aws"]) == {"accountId", "region", "resourcePrefix"}


def test_disabled_by_default():
    ov = yaml.safe_load(open(os.path.join(REPO, "workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml")))
    assert ov["enabledAddons"]["eks_cluster_events"] is False
    for env in ("control-plane", "dev", "prod"):
        base = yaml.safe_load(open(os.path.join(REPO, f"gitops/overlays/environments/{env}/enabled-addons.yaml")))
        assert not (base.get("enabledAddons") or {}).get("eks_cluster_events")


# ── RBAC / CARM ────────────────────────────────────────────────────────────────

RBAC_CHART = os.path.dirname(os.path.dirname(RBAC))


def _kro_groups(*extra):
    r = subprocess.run([HELM, "template", "t", RBAC_CHART, "--set-string", f"global.accountId={ACCOUNT}",
                        "--set", "global.clusterName=c", *extra], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    role = next(d for d in yaml.safe_load_all(r.stdout)
                if d and d["kind"] == "ClusterRole" and d["metadata"]["name"] == "eks-capabilities-kro")
    return {g for rule in role["rules"] for g in rule["apiGroups"]}


@needs_helm
def test_kro_clusterrole_covers_every_group_only_when_enabled(nodes):
    used = {_group(n["template"]["apiVersion"]) for n in nodes.values()}
    new = {"eventbridge.services.k8s.aws", "cloudwatchlogs.services.k8s.aws"}
    assert used - _kro_groups("--set-string", "features.eksClusterEvents=true") == set()
    # Off by default (spoke variant sets nothing) and with the label rendered as "false".
    assert _kro_groups() & new == set()
    assert _kro_groups("--set-string", "features.eksClusterEvents=false") & new == set()


def test_rbac_hub_entry_passes_the_feature_label():
    reg = yaml.safe_load(open(REGISTRY))
    hub = reg["eks-capabilities-rbac-hub"]["valuesObject"]
    assert hub["features"]["eksClusterEvents"] == '{{default "false" (index .metadata.labels "enable_eks_cluster_events")}}'
    assert "features" not in reg["eks-capabilities-rbac"].get("valuesObject", {})


def test_selectors_route_every_aws_group(nodes):
    aws = {g["group"] for g in nodes["awsselector"]["template"]["spec"]["resourceTypeSelector"]}
    iam = {g["group"] for g in nodes["iamselector"]["template"]["spec"]["resourceTypeSelector"]}
    assert iam == {"iam.services.k8s.aws"}
    used = {_group(n["template"]["apiVersion"]) for i, n in nodes.items() if not i.endswith("selector")}
    assert used - {"iam.services.k8s.aws"} == aws
    for sel in ("awsselector", "iamselector"):
        labels = nodes[sel]["template"]["spec"]["resourceLabelSelector"]["matchLabels"]
        assert labels == {"eksclusterevents.kro.run/instance": "${schema.metadata.name}"}
    assert subst(nodes["awsselector"]["template"]["spec"]["arn"]).endswith(
        f":role/{PREFIX}-cluster-mgmt-evb-{NAME}")


def test_every_ack_cr_is_labelled_ordered_and_regioned(nodes):
    for i, n in nodes.items():
        if i.endswith("selector"):
            continue
        md = n["template"]["metadata"]
        assert md["labels"]["eksclusterevents.kro.run/instance"] == "${schema.metadata.name}", i
        ann = md["annotations"]
        if i == "role":
            assert ann["peeks/depends-on"] == "${iamselector.metadata.name}"
            continue
        # kro deletes by dependency order: selector and role must outlive the CR.
        assert ann["peeks/depends-on"] == "${awsselector.metadata.name}", i
        assert ann["peeks/depends-on-role"] == "${role.metadata.name}", i
        assert ann["services.k8s.aws/region"] == "${schema.spec.region}", i


# ── IAM least privilege ─────────────────────────────────────────────────────────

def _policy(nodes):
    doc = nodes["role"]["template"]["spec"]["inlinePolicies"]["eks-cluster-events-provisioning"]
    return {s["Sid"]: s for s in json.loads(subst(doc))["Statement"]}


def _res(stmt):
    r = stmt["Resource"]
    return [r] if isinstance(r, str) else r


def test_provisioning_policy_covers_every_created_name(nodes):
    pol = _policy(nodes)
    sqs = {subst(nodes[i]["template"]["spec"]["queueName"]) for i in ("queue", "dlq")}
    assert {f"arn:aws:sqs:{REGION}:{ACCOUNT}:{q}" for q in sqs} == set(_res(pol["Queues"]))
    rules = {subst(nodes[i]["template"]["spec"]["name"]) for i in ("rule", "alertrule")}
    assert {f"arn:aws:events:{REGION}:{ACCOUNT}:rule/{r}" for r in rules} == set(_res(pol["Rules"]))
    topic = subst(nodes["topic"]["template"]["spec"]["name"])
    assert _res(pol["Topic"]) == [f"arn:aws:sns:{REGION}:{ACCOUNT}:{topic}"]
    lg = subst(nodes["loggroup"]["template"]["spec"]["name"])
    lg_arn = f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{lg}"
    assert set(_res(pol["LogGroup"])) == {lg_arn, lg_arn + ":*"}
    # The only "*" is the account-level resource-policy API, which has no resource ARN.
    wild = [sid for sid, s in pol.items() if "*" in _res(s)]
    assert wild == ["LogsResourcePolicy"]
    assert pol["LogsResourcePolicy"]["Action"] == [
        "logs:PutResourcePolicy", "logs:DeleteResourcePolicy", "logs:DescribeResourcePolicies"]
    for s in pol.values():
        acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert not any(a.endswith(":*") or a == "*" for a in acts)


# Every AWS API call each ACK controller makes for the kinds this RGD uses (sdkapi calls in
# pkg/resource/<kind> at eventbridge v1.11.0, sqs v1.11.0, sns v1.15.0, cloudwatchlogs v1.12.0),
# plus the tag-sync calls of the log group. A missing action means a reconcile or a delete fails.
CONTROLLER_ACTIONS = {
    "Rules": {"events:PutRule", "events:DescribeRule", "events:DeleteRule", "events:PutTargets",
              "events:RemoveTargets", "events:ListTargetsByRule", "events:TagResource",
              "events:UntagResource", "events:ListTagsForResource"},
    "Queues": {"sqs:CreateQueue", "sqs:DeleteQueue", "sqs:GetQueueAttributes", "sqs:SetQueueAttributes",
               "sqs:GetQueueUrl", "sqs:ListQueueTags", "sqs:TagQueue", "sqs:UntagQueue"},
    "Topic": {"sns:CreateTopic", "sns:DeleteTopic", "sns:GetTopicAttributes", "sns:SetTopicAttributes",
              "sns:ListTagsForResource", "sns:TagResource", "sns:UntagResource"},
    "LogGroup": {"logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy",
                 "logs:DeleteRetentionPolicy", "logs:DescribeSubscriptionFilters", "logs:TagResource",
                 "logs:UntagResource", "logs:ListTagsForResource"},
    "LogGroupRead": {"logs:DescribeLogGroups"},
    "LogsResourcePolicy": {"logs:PutResourcePolicy", "logs:DeleteResourcePolicy", "logs:DescribeResourcePolicies"},
}


def test_provisioning_policy_actions_match_the_controllers(nodes):
    pol = _policy(nodes)
    got = {sid: set(s["Action"] if isinstance(s["Action"], list) else [s["Action"]]) for sid, s in pol.items()}
    assert got == CONTROLLER_ACTIONS


def test_role_name_and_trust(nodes):
    spec = nodes["role"]["template"]["spec"]
    assert subst(spec["name"]) == f"{PREFIX}-cluster-mgmt-evb-{NAME}"  # AssumeWorkloadRoles: <prefix>-cluster-mgmt-*
    trust = json.loads(subst(spec["assumeRolePolicyDocument"]))["Statement"][0]
    assert trust["Principal"] == {"AWS": f"arn:aws:iam::{ACCOUNT}:root"}
    assert set(trust["Condition"]["ArnLike"]["aws:PrincipalArn"]) == {
        f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-ack-*", f"arn:aws:iam::{ACCOUNT}:role/*-ack-capability-role"}


# ── resource policies: events.amazonaws.com from this rule only ──────────────────

@pytest.mark.parametrize("node,action,source", [
    ("queue", "sqs:SendMessage", [RULE_ARN]),
    ("dlq", "sqs:SendMessage", [RULE_ARN, ALERT_RULE_ARN]),
    ("topic", "sns:Publish", [ALERT_RULE_ARN]),
])
def test_target_policies_scoped_to_rule(nodes, node, action, source):
    st = json.loads(subst(nodes[node]["template"]["spec"]["policy"]))["Statement"]
    assert len(st) == 1
    st = st[0]
    assert st["Principal"] == {"Service": "events.amazonaws.com"} and st["Action"] == action
    got = st["Condition"]["ArnEquals"]["aws:SourceArn"]
    assert (got if isinstance(got, list) else [got]) == source
    assert st["Condition"]["StringEquals"]["aws:SourceAccount"] == ACCOUNT


def test_log_policy_scoped_to_its_log_group(nodes):
    st = json.loads(subst(nodes["logpolicy"]["template"]["spec"]["policyDocument"]))["Statement"]
    assert len(st) == 1
    lg = subst(nodes["loggroup"]["template"]["spec"]["name"])
    assert st[0]["Resource"] == f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{lg}:*"
    assert st[0]["Action"] == ["logs:CreateLogStream", "logs:PutLogEvents"]
    assert subst(nodes["logpolicy"]["template"]["spec"]["policyName"]) == BASE


def test_optional_nodes_share_their_gate(nodes):
    assert nodes["loggroup"]["includeWhen"] == nodes["logpolicy"]["includeWhen"]
    assert nodes["topic"]["includeWhen"] == nodes["alertrule"]["includeWhen"]
    always = [i for i, n in nodes.items() if "includeWhen" not in n]
    assert sorted(always) == ["awsselector", "dlq", "iamselector", "queue", "role", "rule"]
    # The always-present rule must not reference an optional node (kro would skip it).
    rule = json.dumps(nodes["rule"])
    assert "loggroup." not in rule and "topic." not in rule


def test_rgds_read_queue_arns_from_ack_resource_metadata():
    # Found by a live run: sqs-controller v1.11.0 declares status.queueARN in the Queue CRD but
    # never sets it (the QueueArn attribute goes to status.ackResourceMetadata.arn), so a read of
    # queueARN leaves kro waiting ("no such key: queueARN") and the rules are never created.
    for path in sorted(glob.glob(os.path.join(os.path.dirname(RGD), "*-rgd.yaml"))):
        text = open(path).read()
        assert "queueARN" not in text and "queueArn}" not in text, path
        for node in yaml.safe_load(text)["spec"]["resources"]:
            if node["template"]["kind"] == "Queue":
                ref = node["id"] + ".status.ackResourceMetadata.arn"
                assert ref in text, (path, ref)


def test_rule_on_default_bus_with_dlq_on_every_target(nodes):
    for i in ("rule", "alertrule"):
        spec = nodes[i]["template"]["spec"]
        assert spec["eventBusName"] == "default" and spec["state"] == "ENABLED"
        assert spec["targets"].count('"deadLetterConfig": {"arn": dlq.status.ackResourceMetadata.arn}') == spec["targets"].count('"id":')
        assert '{"source":["aws.eks"]' in spec["eventPattern"]


def test_alert_rule_follows_the_event_groups(nodes):
    pat = nodes["alertrule"]["template"]["spec"]["eventPattern"]
    life = 'schema.spec.?events.?lifecycle.orValue(true) ? ["EKS Cluster Creation Failed", "EKS Cluster Update Failed"] : []'
    mu = ('schema.spec.?events.?managedUpdates.orValue(true) ? ["EKS Managed Update Started", '
          '"EKS Managed Update Succeeded", "EKS Managed Update Failed"] : []')
    assert life in pat and mu in pat
    assert '"detail-type":["EKS' not in pat  # no literal list left


def test_detail_types_are_the_twelve_documented(nodes):
    pat = nodes["rule"]["template"]["spec"]["eventPattern"]
    found = set(re.findall(r'"(EKS (?:Cluster|Managed) [A-Za-z ]+?)"', pat))
    assert found == {
        "EKS Cluster Creation Started", "EKS Cluster Creation Succeeded", "EKS Cluster Creation Failed",
        "EKS Cluster Deletion Started", "EKS Cluster Deletion Succeeded",
        "EKS Cluster Update Started", "EKS Cluster Update Succeeded", "EKS Cluster Update Failed",
        "EKS Cluster Update Cancelled",
        "EKS Managed Update Started", "EKS Managed Update Succeeded", "EKS Managed Update Failed"}


# ── chart ──────────────────────────────────────────────────────────────────────

CHART_BASE = ["--set-string", f"aws.accountId={ACCOUNT}", "--set", f"aws.region={REGION}",
              "--set", f"aws.resourcePrefix={PREFIX}"]


def helm(*extra, values=None, tmp_path=None):
    args = [HELM, "template", "t", CHART, "--namespace", NS, *CHART_BASE, *extra]
    if values is not None:
        p = tmp_path / "v.yaml"
        p.write_text(yaml.safe_dump(values))
        args += ["-f", str(p)]
    return subprocess.run(args, capture_output=True, text=True)


@needs_helm
def test_chart_default_renders_one_instance():
    r = helm()
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert len(docs) == 1
    d = docs[0]
    assert (d["apiVersion"], d["kind"], d["metadata"]["name"]) == ("kro.run/v1alpha1", "EksClusterEvents", "eks-events")
    assert d["spec"]["accountId"] == ACCOUNT and d["spec"]["clusters"] == {"namePrefixes": [], "names": []}
    assert d["spec"]["logs"]["enabled"] is False and d["spec"]["alerts"]["enabled"] is False
    # every field the chart writes exists in the RGD schema
    schema = yaml.safe_load(open(RGD))["spec"]["schema"]["spec"]
    for k, v in d["spec"].items():
        assert k in schema, k
        if isinstance(v, dict):
            assert set(v) <= set(schema[k]), k


@needs_helm
def test_chart_instances_override_key_by_key(tmp_path):
    r = helm(values={"instances": [
        {"name": "ev-dev", "clusters": {"namePrefixes": ["acme-spoke-dev"]}, "events": {"managedUpdates": False}},
        {"name": "ev-prod", "clusters": {"names": ["acme-spoke-prod"]}, "logs": {"enabled": True, "retentionDays": 14}},
    ]}, tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    dev, prod = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert dev["spec"]["events"] == {"lifecycle": True, "managedUpdates": False}  # false overrides a true default
    assert dev["spec"]["clusters"] == {"namePrefixes": ["acme-spoke-dev"], "names": []}
    assert prod["spec"]["logs"] == {"enabled": True, "retentionDays": 14}
    assert prod["spec"]["events"] == {"lifecycle": True, "managedUpdates": True}


@needs_helm
@pytest.mark.parametrize("values,extra,msg", [
    (None, ["--set-string", "aws.accountId=12345"], "12 digits"),
    ({"instances": [{"name": "x" * 43}]}, [], "longer than 64"),
    ({"instances": [{"name": "Bad_Name"}]}, [], "lowercase"),
    ({"instances": [{"name": "a", "clusters": {"names": ["bad\"name"]}}]}, [], "not a valid EKS cluster name"),
    ({"instances": [{"name": "a", "events": {"lifecycle": False, "managedUpdates": False}}]}, [], "match nothing"),
    ({"instances": [{"name": "a", "logs": {"retentionDays": 10}}]}, [], "retention"),
    ({"instances": [{"name": "a", "cluster": {"names": ["x"]}}]}, [], "not a known setting"),
    ({"instances": [{"name": "a", "logs": {"retention": 7}}]}, [], "not a known setting"),
    ({"instances": [{"name": "a"}, {"name": "a"}]}, [], "used twice"),
])
def test_chart_refuses_bad_input(tmp_path, values, extra, msg):
    r = helm(*extra, values=values, tmp_path=tmp_path)
    assert r.returncode != 0 and msg in r.stderr, r.stderr


def _render_file(tmp_path, text):
    # Raw YAML (not yaml.safe_dump) so an unquoted 1209600 reaches Helm as a float64, as from a
    # values file in the fleet overlay.
    p = tmp_path / "raw.yaml"
    p.write_text(text)
    return subprocess.run([HELM, "template", "t", CHART, "--namespace", NS, *CHART_BASE, "-f", str(p)],
                          capture_output=True, text=True)


@needs_helm
@pytest.mark.parametrize("text,retention,visibility", [
    ("queue:\n  messageRetentionPeriod: 1209600\n  visibilityTimeout: 43200\n", "1209600", "43200"),
    ("instances:\n  - name: ev\n    queue: {messageRetentionPeriod: 1209600, visibilityTimeout: 120}\n", "1209600", "120"),
    ("queue:\n  messageRetentionPeriod: \"86400\"\n", "86400", "60"),
])
def test_chart_renders_sqs_seconds_as_integer_strings(tmp_path, text, retention, visibility):
    r = _render_file(tmp_path, text)
    assert r.returncode == 0, r.stderr
    (d,) = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert d["spec"]["queue"]["messageRetentionPeriod"] == retention
    assert d["spec"]["queue"]["visibilityTimeout"] == visibility
    assert "e+" not in r.stdout


@needs_helm
def test_chart_accepts_visibility_timeout_from_set():
    # --set gives an int64, not the float64 of a values file: the kind check must keep it.
    r = helm("--set", "queue.visibilityTimeout=90")
    assert r.returncode == 0, r.stderr
    (d,) = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert d["spec"]["queue"]["visibilityTimeout"] == "90"


@needs_helm
@pytest.mark.parametrize("text,msg", [
    ("queue:\n  messageRetentionPeriod: 1.5\n", "not a whole number"),
    ("queue:\n  messageRetentionPeriod: \"4d\"\n", "not a whole number"),
    ("queue:\n  messageRetentionPeriod: true\n", "not a whole number"),
    ("queue:\n  messageRetentionPeriod: 30\n", "outside the SQS range"),
    ("queue:\n  messageRetentionPeriod: 1209601\n", "outside the SQS range"),
    ("queue:\n  visibilityTimeout: 43201\n", "outside the SQS range"),
    # null, a list or a map used to render as "0", which SQS accepts: a received message would
    # be visible again at once (#1436 review).
    ("queue:\n  visibilityTimeout: null\n", "not a whole number"),
    ("queue:\n  visibilityTimeout: [120]\n", "not a whole number"),
    ("queue:\n  visibilityTimeout: {seconds: 120}\n", "not a whole number"),
    ("instances:\n  - name: ev\n    queue: {visibilityTimeout: null}\n", "not a whole number"),
    ("instances:\n  - name: ev\n    queue: {visibilityTimeout: [120]}\n", "not a whole number"),
    ("instances:\n  - name: ev\n    queue: {visibilityTimeout: {seconds: 120}}\n", "not a whole number"),
])
def test_chart_refuses_bad_sqs_seconds(tmp_path, text, msg):
    r = _render_file(tmp_path, text)
    assert r.returncode != 0 and msg in r.stderr, r.stderr


@needs_helm
@pytest.mark.parametrize("names,claim", [
    (["eks-events", "eks-events-dlq"], "Queue acme-eks-events-dlq"),
    (["eks-events-dlq", "eks-events"], "Queue acme-eks-events-dlq"),
    (["ev", "ev-alerts"], "Rule acme-ev-alerts"),
    (["ev-alerts", "ev"], "Rule acme-ev-alerts"),
])
def test_chart_refuses_names_whose_derived_names_collide(tmp_path, names, claim):
    # The -alerts rule is reserved whether or not alerts are on.
    r = helm(values={"instances": [{"name": n} for n in names]}, tmp_path=tmp_path)
    assert r.returncode != 0 and claim in r.stderr and "rename one" in r.stderr, r.stderr


@needs_helm
def test_chart_accepts_distinct_derived_names(tmp_path):
    r = helm(values={"instances": [{"name": "ev"}, {"name": "ev-dev"}, {"name": "ev-prod", "alerts": {"enabled": True}}]},
             tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr


# ── sweep ──────────────────────────────────────────────────────────────────────

class _Pager:
    def __init__(self, pages):
        self._pages = pages

    def paginate(self, **kw):
        return iter(self._pages(kw))


class FakeEvents:
    def __init__(self, rules, tags, targets):
        self.rules, self.tags, self.targets, self.calls = rules, tags, targets, []

    def get_paginator(self, name):
        if name == "list_rules":
            return _Pager(lambda kw: [{"Rules": [r for r in self.rules if r["Name"].startswith(kw["NamePrefix"])]}])
        return _Pager(lambda kw: [{"Targets": [{"Id": i} for i in self.targets.get(kw["Rule"], [])]}])

    def list_tags_for_resource(self, ResourceARN):
        t = self.tags[ResourceARN]
        if isinstance(t, Exception):
            raise t
        return {"Tags": [{"Key": k, "Value": v} for k, v in t.items()]}

    def remove_targets(self, **kw):
        self.calls.append(("remove_targets", kw["Rule"], tuple(kw["Ids"])))

    def delete_rule(self, **kw):
        self.calls.append(("delete_rule", kw["Name"]))


class FakeLogs:
    def __init__(self, pages):
        self.pages, self.deleted = pages, []

    def describe_resource_policies(self, nextToken=None):
        i = int(nextToken or 0)
        out = {"resourcePolicies": self.pages[i]}
        if i + 1 < len(self.pages):
            out["nextToken"] = str(i + 1)
        return out

    def delete_resource_policy(self, policyName):
        self.deleted.append(policyName)


def _ctx(**kw):
    ns = types.SimpleNamespace(prefix="peeks", OWNER_PREFIX_TAG="platform.gitops.io/prefix", **kw)
    ns.lines = []
    ns.log = ns.lines.append
    return ns


def _arn(n):
    return f"arn:aws:events:{REGION}:{ACCOUNT}:rule/{n}"


def test_reaper_removes_targets_then_deletes_only_owned_rules():
    own = {"platform.gitops.io/prefix": "peeks", "platform.gitops.io/component": "eks-cluster-events"}
    rules = [{"Name": n, "Arn": _arn(n)} for n in (
        "peeks-eks-events", "peeks-other", "peeks-cfn", "peeks2-eks-events", "peeks-unreadable", "unrelated")]
    tags = {_arn("peeks-eks-events"): own, _arn("peeks-other"): {"platform.gitops.io/prefix": "someone"},
            _arn("peeks-cfn"): {**own, "aws:cloudformation:stack-name": "s"},
            _arn("peeks2-eks-events"): {"platform.gitops.io/prefix": "peeks2"},
            _arn("peeks-unreadable"): RuntimeError("denied"), _arn("unrelated"): own}
    ids = [f"t{i}" for i in range(12)]
    ev = FakeEvents(rules, tags, {"peeks-eks-events": ids})
    ctx = _ctx(events=ev, logs=FakeLogs([[]]))
    events_reaper.reap(ctx)
    assert ev.calls == [("remove_targets", "peeks-eks-events", tuple(ids[:10])),
                        ("remove_targets", "peeks-eks-events", tuple(ids[10:])),
                        ("delete_rule", "peeks-eks-events")]
    assert any("deleted 1/1 rule" in l for l in ctx.lines)
    assert any("peeks-unreadable: tags unreadable" in l for l in ctx.lines)


def test_reaper_deletes_only_our_events_log_policies():
    doc = lambda lg: json.dumps({"Statement": [{"Resource": f"arn:aws:logs:r:a:log-group:{lg}:*"}]})  # noqa: E731
    logs = FakeLogs([
        [{"policyName": "peeks-eks-events", "policyDocument": doc("/aws/events/peeks-eks-events")},
         {"policyName": "peeks-route53", "policyDocument": doc("/aws/route53/peeks")}],
        [{"policyName": "peeks2-eks-events", "policyDocument": doc("/aws/events/peeks2-eks-events")},
         {"policyName": "EventBridgeToCWLogsPolicy", "policyDocument": doc("/aws/events/*")}],
    ])
    ctx = _ctx(events=FakeEvents([], {}, {}), logs=logs)
    events_reaper.reap(ctx)
    assert logs.deleted == ["peeks-eks-events"]


def test_log_group_reaper_takes_the_events_journal():
    from sweep.reapers import logs as logs_reaper
    asked = []

    class Pager:
        def paginate(self, logGroupNamePrefix):
            asked.append(logGroupNamePrefix)
            groups = ["/aws/events/peeks-eks-events", "/aws/events/peeks2-eks-events", "/aws/events/other"]
            return iter([{"logGroups": [{"logGroupName": g} for g in groups if g.startswith(logGroupNamePrefix)]}])

    deleted = []
    logs = types.SimpleNamespace(get_paginator=lambda name: Pager(),
                                 delete_log_group=lambda logGroupName: deleted.append(logGroupName))
    ctx = _ctx(logs=logs, hub="peeks-hub", spokes=["peeks-spoke-dev"])
    logs_reaper.reap_log_groups(ctx)
    assert "/aws/events/peeks-" in asked
    assert deleted == ["/aws/events/peeks-eks-events"]


def test_finalnet_dispatches_rgd_leftovers():
    h = finalnet._HANDLERS
    for arn, handler in (
        (f"arn:aws:events:{REGION}:{ACCOUNT}:rule/peeks-eks-events", events_reaper.del_rule_handler),
        (f"arn:aws:sqs:{REGION}:{ACCOUNT}:peeks-eks-events-dlq", events_reaper.del_queue_handler),
        (f"arn:aws:sns:{REGION}:{ACCOUNT}:peeks-eks-events-alerts", events_reaper.del_topic_handler),
    ):
        service, rtype, _ = finalnet._parse_arn(arn)
        assert (h.get((service, rtype)) or h.get((service, "*"))) is handler, arn
    service, rtype, _ = finalnet._parse_arn(f"arn:aws:sns:{REGION}:{ACCOUNT}:peeks-eks-events-alerts:1b2c")
    assert (service, rtype) not in h and (service, "*") not in h  # subscriptions are left to the gate


def test_queue_and_rule_handlers_call_the_right_api():
    calls = []
    sqs = types.SimpleNamespace(
        get_queue_url=lambda **kw: calls.append(("url", kw)) or {"QueueUrl": "https://q"},
        delete_queue=lambda **kw: calls.append(("delete_queue", kw)))
    ev = FakeEvents([], {}, {"peeks-eks-events-alerts": ["sns"]})
    ctx = _ctx(sqs=sqs, events=ev)
    events_reaper.del_queue_handler(ctx, "peeks-eks-events", f"arn:aws:sqs:{REGION}:{ACCOUNT}:peeks-eks-events")
    assert calls == [("url", {"QueueName": "peeks-eks-events", "QueueOwnerAWSAccountId": ACCOUNT}),
                     ("delete_queue", {"QueueUrl": "https://q"})]
    events_reaper.del_rule_handler(ctx, "peeks-eks-events-alerts", _arn("peeks-eks-events-alerts"))
    assert ev.calls == [("remove_targets", "peeks-eks-events-alerts", ("sns",)), ("delete_rule", "peeks-eks-events-alerts")]


def test_reaper_takes_only_component_tagged_queues_and_topics():
    own = {"platform.gitops.io/prefix": "peeks", "platform.gitops.io/component": "eks-cluster-events"}
    q = lambda n: f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/{n}"  # noqa: E731
    qtags = {q("peeks-eks-events"): own, q("peeks-eks-events-dlq"): own,
             q("peeks-amp-incidents"): {}, q("peeks-other"): {"platform.gitops.io/prefix": "peeks"},
             q("peeks2-eks-events"): {**own, "platform.gitops.io/prefix": "peeks2"}}
    deleted = []
    sqs = types.SimpleNamespace(
        list_queues=lambda **kw: {"QueueUrls": [u for u in qtags if u.rsplit("/", 1)[1].startswith(kw["QueueNamePrefix"])]},
        list_queue_tags=lambda QueueUrl: {"Tags": qtags[QueueUrl]},
        delete_queue=lambda QueueUrl: deleted.append(QueueUrl))
    t = lambda n: f"arn:aws:sns:{REGION}:{ACCOUNT}:{n}"  # noqa: E731
    ttags = {t("peeks-eks-events-alerts"): own, t("peeks-amp-incidents"): {}, t("other-alerts"): own}
    sns = types.SimpleNamespace(
        get_paginator=lambda name: _Pager(lambda kw: [{"Topics": [{"TopicArn": a} for a in ttags]}]),
        list_tags_for_resource=lambda ResourceArn: {"Tags": [{"Key": k, "Value": v} for k, v in ttags[ResourceArn].items()]},
        delete_topic=lambda TopicArn: deleted.append(TopicArn))
    ctx = _ctx(events=FakeEvents([], {}, {}), logs=FakeLogs([[]]), sqs=sqs, sns=sns)
    events_reaper.reap(ctx)
    assert deleted == [q("peeks-eks-events"), q("peeks-eks-events-dlq"), t("peeks-eks-events-alerts")]


# ── other Regions: per-Region instances (option 1) and forward mode (option 2) ──

FWD_RGD = os.path.join(os.path.dirname(RGD), "eksclustereventsforwarder-rgd.yaml")
HUB_REGION, FNAME = "us-west-2", "ev-fwd-eu-west-1"
FBASE = f"{PREFIX}-{FNAME}"
FWD_RULE_ARN = f"arn:aws:events:{REGION}:{ACCOUNT}:rule/{FBASE}"
HUB_BUS_ARN = f"arn:aws:events:{HUB_REGION}:{ACCOUNT}:event-bus/default"
FWD_LABEL = "eksclustereventsforwarder.kro.run/instance"


def fsubst(s):
    return subst(s.replace("${schema.spec.hubRegion}", HUB_REGION).replace("${schema.metadata.name}", FNAME))


@pytest.fixture(scope="module")
def fnodes():
    return {r["id"]: r for r in yaml.safe_load(open(FWD_RGD))["spec"]["resources"]}


def test_forwarder_rgd_ships_with_the_rgd_app():
    # Same folder: the gated kro-eks-cluster-events-rgd-hub app (directory.recurse) ships it,
    # and the folder is excluded from the always-applied kro-manifests apps.
    assert os.path.dirname(FWD_RGD) == os.path.dirname(RGD)
    rgd = yaml.safe_load(open(FWD_RGD))
    assert rgd["metadata"]["name"] == "eksclustereventsforwarder.kro.run"
    assert rgd["spec"]["schema"]["kind"] == "EksClusterEventsForwarder"


def test_main_rgd_forwarded_regions_extend_both_patterns(nodes, rgd):
    assert rgd["spec"]["schema"]["spec"]["forwardedRegions"] == "[]string | default=[]"
    for i in ("rule", "alertrule"):
        pat = nodes[i]["template"]["spec"]["eventPattern"]
        assert "([schema.spec.region] + schema.spec.?forwardedRegions.orValue([])).map(r," in pat, i
        # every cluster ARN of the resources filter is built from the iterated Region
        assert "arn:aws:eks:' + schema.spec.region" not in pat
        assert pat.count("arn:aws:eks:' + r + ':'") == 3, i


def test_forwarder_selectors_labels_and_regions(fnodes):
    aws = {g["group"] for g in fnodes["awsselector"]["template"]["spec"]["resourceTypeSelector"]}
    iam = {g["group"] for g in fnodes["iamselector"]["template"]["spec"]["resourceTypeSelector"]}
    assert iam == {"iam.services.k8s.aws"} and aws == {"eventbridge.services.k8s.aws", "sqs.services.k8s.aws"}
    used = {_group(n["template"]["apiVersion"]) for i, n in fnodes.items() if not i.endswith("selector")}
    assert used == aws | iam
    for sel in ("awsselector", "iamselector"):
        assert fnodes[sel]["template"]["spec"]["resourceLabelSelector"]["matchLabels"] == {FWD_LABEL: "${schema.metadata.name}"}
    assert fsubst(fnodes["awsselector"]["template"]["spec"]["arn"]).endswith(f":role/{PREFIX}-cluster-mgmt-evbf-{FNAME}")
    for i, n in fnodes.items():
        if i.endswith("selector"):
            continue
        md = n["template"]["metadata"]
        assert md["labels"] == {FWD_LABEL: "${schema.metadata.name}"}, i
        if i in ("role", "deliveryrole"):
            assert md["annotations"] == {"peeks/depends-on": "${iamselector.metadata.name}"}, i
            continue
        assert md["annotations"]["services.k8s.aws/region"] == "${schema.spec.region}", i  # spoke Region
        assert md["annotations"]["peeks/depends-on-role"] == "${role.metadata.name}", i


def test_forwarder_delivery_role_puts_only_on_the_hub_bus(fnodes):
    spec = fnodes["deliveryrole"]["template"]["spec"]
    assert fsubst(spec["name"]) == FBASE
    trust = json.loads(fsubst(spec["assumeRolePolicyDocument"]))["Statement"]
    assert len(trust) == 1 and trust[0]["Principal"] == {"Service": "events.amazonaws.com"}
    assert trust[0]["Condition"] == {"ArnEquals": {"aws:SourceArn": FWD_RULE_ARN},
                                     "StringEquals": {"aws:SourceAccount": ACCOUNT}}
    (pol,) = spec["inlinePolicies"].values()
    st = json.loads(fsubst(pol))["Statement"]
    assert st == [{"Sid": "HubDefaultBus", "Effect": "Allow", "Action": "events:PutEvents", "Resource": HUB_BUS_ARN}]
    tags = {t["key"]: t["value"] for t in spec["tags"]}
    assert tags == {"platform.gitops.io/prefix": "${schema.spec.resourcePrefix}",
                    "platform.gitops.io/component": "eks-cluster-events"}


def test_forwarder_provisioning_policy_is_exact(fnodes):
    spec = fnodes["role"]["template"]["spec"]
    assert fsubst(spec["name"]) == f"{PREFIX}-cluster-mgmt-evbf-{FNAME}"
    trust = json.loads(fsubst(spec["assumeRolePolicyDocument"]))["Statement"][0]
    assert set(trust["Condition"]["ArnLike"]["aws:PrincipalArn"]) == {
        f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-ack-*", f"arn:aws:iam::{ACCOUNT}:role/*-ack-capability-role"}
    (doc,) = spec["inlinePolicies"].values()
    pol = {s["Sid"]: s for s in json.loads(fsubst(doc))["Statement"]}
    assert set(pol) == {"Rules", "Queues", "PassDeliveryRole"}
    assert set(pol["Rules"]["Action"]) == CONTROLLER_ACTIONS["Rules"]
    assert set(pol["Queues"]["Action"]) == CONTROLLER_ACTIONS["Queues"]
    assert pol["Rules"]["Resource"] == FWD_RULE_ARN
    assert pol["Queues"]["Resource"] == f"arn:aws:sqs:{REGION}:{ACCOUNT}:{FBASE}-dlq"
    assert fsubst(fnodes["rule"]["template"]["spec"]["name"]) == FBASE
    assert fsubst(fnodes["dlq"]["template"]["spec"]["queueName"]) == f"{FBASE}-dlq"
    assert pol["PassDeliveryRole"]["Action"] == "iam:PassRole"
    assert pol["PassDeliveryRole"]["Resource"] == f"arn:aws:iam::{ACCOUNT}:role/{FBASE}"
    assert pol["PassDeliveryRole"]["Condition"] == {"StringEquals": {"iam:PassedToService": "events.amazonaws.com"}}


def test_forwarder_rule_targets_the_hub_bus_with_role_and_dlq(fnodes):
    spec = fnodes["rule"]["template"]["spec"]
    assert spec["eventBusName"] == "default" and spec["state"] == "ENABLED"
    t = spec["targets"]
    assert '"arn": "arn:aws:events:" + schema.spec.hubRegion + ":" + schema.spec.accountId + ":event-bus/default"' in t
    assert '"roleARN": deliveryrole.status.ackResourceMetadata.arn' in t
    assert '"deadLetterConfig": {"arn": dlq.status.ackResourceMetadata.arn}' in t
    pat = spec["eventPattern"]
    # Only the clusters of its own Region: an event forwarded from elsewhere is never sent on.
    assert "hubRegion" not in pat and pat.count("arn:aws:eks:' + schema.spec.region + ':'") == 3
    dlq = json.loads(fsubst(fnodes["dlq"]["template"]["spec"]["policy"]))["Statement"]
    assert len(dlq) == 1 and dlq[0]["Condition"]["ArnEquals"]["aws:SourceArn"] == FWD_RULE_ARN
    assert dlq[0]["Principal"] == {"Service": "events.amazonaws.com"}


@needs_helm
def test_chart_region_per_instance(tmp_path):
    r = helm(values={"instances": [{"name": "ev"}, {"name": "ev-ap", "region": "ap-southeast-2"}]}, tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    a, b = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert a["spec"]["region"] == REGION and b["spec"]["region"] == "ap-southeast-2"
    assert "forwardedRegions" not in a["spec"] and "forwardedRegions" not in b["spec"]


@needs_helm
def test_chart_forward_from_renders_one_forwarder_per_region(tmp_path):
    r = helm(values={"instances": [{"name": "ev", "forwardFrom": ["us-east-1", "ap-southeast-2"],
                                    "clusters": {"names": ["acme-spoke-prod"]}, "events": {"managedUpdates": False}}]},
             tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert [d["kind"] for d in docs] == ["EksClusterEvents", "EksClusterEventsForwarder", "EksClusterEventsForwarder"]
    hub, f1, f2 = docs
    assert hub["spec"]["forwardedRegions"] == ["us-east-1", "ap-southeast-2"]
    schema = yaml.safe_load(open(FWD_RGD))["spec"]["schema"]["spec"]
    for f, reg in ((f1, "us-east-1"), (f2, "ap-southeast-2")):
        assert f["metadata"]["name"] == f"ev-fwd-{reg}"
        assert f["spec"]["region"] == reg and f["spec"]["hubRegion"] == REGION
        assert f["spec"]["clusters"] == hub["spec"]["clusters"] and f["spec"]["events"] == hub["spec"]["events"]
        assert set(f["spec"]) <= set(schema), set(f["spec"]) - set(schema)


@needs_helm
@pytest.mark.parametrize("instances,msg", [
    ([{"name": "a", "region": "eu-west"}], "not an AWS Region name"),
    ([{"name": "a", "forwardFrom": ["EU-WEST-1"]}], "not an AWS Region name"),
    ([{"name": "a", "forwardFrom": "us-east-1"}], "must be a list"),
    ([{"name": "a", "forwardFrom": [REGION]}], "own Region"),
    ([{"name": "a", "region": "us-east-1", "forwardFrom": ["us-east-1"]}], "own Region"),
    ([{"name": "a", "forwardFrom": ["us-east-1", "us-east-1"]}], "listed twice"),
    ([{"name": "a", "forwardFrom": ["us-east-1"]}, {"name": "b", "forwardFrom": ["us-east-1"]}], "reach the bus twice"),
    ([{"name": "a", "forwardFrom": ["us-east-1"]}, {"name": "a-fwd-us-east-1"}], "used twice"),
    ([{"name": "x" * 23, "forwardFrom": ["ap-southeast-2"]}], "longer than 64"),
    ([{"name": "a", "forwardFrom": ["us-east-1", "us-east-2", "ap-southeast-2", "ap-northeast-1", "sa-east-1"],
       "clusters": {"names": [f"acme-cluster-{i:02d}" for i in range(12)]}}], "over eventPatternMaxLength 2048"),
    ([{"name": "a", "forwardfrom": ["us-east-1"]}], "not a known setting"),
])
def test_chart_refuses_bad_region_input(tmp_path, instances, msg):
    r = helm(values={"instances": instances}, tmp_path=tmp_path)
    assert r.returncode != 0 and msg in r.stderr, r.stderr


def _regional(clients):
    """A ctx whose regional_client returns fakes per (service, Region)."""
    ctx = _ctx(events=FakeEvents([], {}, {}), logs=FakeLogs([[]]), region=REGION,
               sqs=types.SimpleNamespace(list_queues=lambda **kw: {}), sns=types.SimpleNamespace(
                   get_paginator=lambda name: _Pager(lambda kw: [{"Topics": []}])))
    ctx.regional_client = lambda service, region: clients[region][service]
    return ctx


def test_other_regions_choice(monkeypatch):
    ec2 = types.SimpleNamespace(describe_regions=lambda: {"Regions": [{"RegionName": r} for r in (REGION, "us-east-1", "ap-southeast-2")]})
    ctx = _regional({})
    ctx.ec2 = ec2
    monkeypatch.delenv("SWEEP_EVENTS_REGIONS", raising=False)
    assert events_reaper.other_regions(ctx) == ["ap-southeast-2", "us-east-1"]
    monkeypatch.setenv("SWEEP_EVENTS_REGIONS", "home")
    assert events_reaper.other_regions(ctx) == []
    monkeypatch.setenv("SWEEP_EVENTS_REGIONS", f"us-east-1, {REGION}")
    assert events_reaper.other_regions(ctx) == ["us-east-1"]
    monkeypatch.delenv("SWEEP_EVENTS_REGIONS")
    ctx.ec2 = types.SimpleNamespace(describe_regions=lambda: (_ for _ in ()).throw(RuntimeError("denied")))
    assert events_reaper.other_regions(ctx) == []
    assert any("home Region only" in l for l in ctx.lines)
    assert events_reaper.other_regions(_ctx()) == []  # fakes without regional_client


class FakeRegionLogs(FakeLogs):
    def __init__(self, groups, tags):
        super().__init__([[]])
        self.groups, self.tags, self.deleted_groups = groups, tags, []

    def get_paginator(self, name):
        assert name == "describe_log_groups"
        return _Pager(lambda kw: [{"logGroups": [{"logGroupName": g, "arn": f"arn:aws:logs:r:a:log-group:{g}:*"}
                                                 for g in self.groups if g.startswith(kw["logGroupNamePrefix"])]}])

    def list_tags_for_resource(self, resourceArn):
        assert not resourceArn.endswith(":*")
        return {"tags": self.tags.get(resourceArn.split("log-group:", 1)[1], {})}

    def delete_log_group(self, logGroupName):
        self.deleted_groups.append(logGroupName)


def test_reaper_sweeps_every_other_region(monkeypatch):
    own = {"platform.gitops.io/prefix": "peeks", "platform.gitops.io/component": "eks-cluster-events"}
    other = "ap-southeast-2"
    arn = f"arn:aws:events:{other}:{ACCOUNT}:rule/peeks-eks-events-fwd-{other}"
    ev = FakeEvents([{"Name": f"peeks-eks-events-fwd-{other}", "Arn": arn}], {arn: own},
                    {f"peeks-eks-events-fwd-{other}": ["hub-bus"]})
    q = f"https://sqs.{other}.amazonaws.com/{ACCOUNT}/peeks-eks-events-fwd-{other}-dlq"
    deleted = []
    sqs = types.SimpleNamespace(list_queues=lambda **kw: {"QueueUrls": [q]}, list_queue_tags=lambda QueueUrl: {"Tags": own},
                                delete_queue=lambda QueueUrl: deleted.append(QueueUrl))
    sns = types.SimpleNamespace(get_paginator=lambda name: _Pager(lambda kw: [{"Topics": []}]))
    logs = FakeRegionLogs(["/aws/events/peeks-eks-events-ap", "/aws/events/peeks-untagged", "/aws/events/peeks2-x"],
                          {"/aws/events/peeks-eks-events-ap": own, "/aws/events/peeks2-x": {"platform.gitops.io/prefix": "peeks"}})
    ctx = _regional({other: {"events": ev, "sqs": sqs, "sns": sns, "logs": logs}})
    monkeypatch.setenv("SWEEP_EVENTS_REGIONS", other)
    events_reaper.reap(ctx)
    assert ev.calls == [("remove_targets", f"peeks-eks-events-fwd-{other}", ("hub-bus",)),
                        ("delete_rule", f"peeks-eks-events-fwd-{other}")]
    assert deleted == [q]
    assert logs.deleted_groups == ["/aws/events/peeks-eks-events-ap"]  # name AND prefix tag
    assert any(l.startswith(f"[{other}] EventBridge: deleted 1/1 rule") for l in ctx.lines)


def test_reaper_survives_a_failing_region(monkeypatch):
    def boom(service, region):
        raise RuntimeError("UnrecognizedClientException")
    ctx = _regional({})
    ctx.regional_client = boom
    monkeypatch.setenv("SWEEP_EVENTS_REGIONS", "us-east-1")
    events_reaper.reap(ctx)
    assert any(l.startswith("[us-east-1] EventBridge sweep: RuntimeError") for l in ctx.lines)


def test_sweep_context_has_a_regional_client():
    from sweep import context
    assert callable(getattr(context.SweepContext, "regional_client", None))


# ── review fixes: pattern size against the 2048 quota, forwarder names, non-overlapping entries ──

DETAIL_TYPES = [
    "EKS Cluster Creation Started", "EKS Cluster Creation Succeeded", "EKS Cluster Creation Failed",
    "EKS Cluster Deletion Started", "EKS Cluster Deletion Succeeded", "EKS Cluster Update Started",
    "EKS Cluster Update Succeeded", "EKS Cluster Update Failed", "EKS Cluster Update Cancelled",
    "EKS Managed Update Started", "EKS Managed Update Succeeded", "EKS Managed Update Failed"]


def _main_pattern(regions, prefixes=(), names=()):
    """The main rule's pattern as the RGD's CEL builds it (prefixes, then names, per Region)."""
    res = []
    for r in regions:
        if not prefixes and not names:
            res.append('{"prefix":"arn:aws:eks:%s:%s:cluster/%s-"}' % (r, ACCOUNT, PREFIX))
        res += ['{"prefix":"arn:aws:eks:%s:%s:cluster/%s"}' % (r, ACCOUNT, p) for p in prefixes]
        res += ['"arn:aws:eks:%s:%s:cluster/%s"' % (r, ACCOUNT, n) for n in names]
    return ('{"source":["aws.eks"],"detail-type":[' + ",".join('"%s"' % d for d in DETAIL_TYPES)
            + '],"resources":[' + ",".join(res) + "]}")


# The reviewer's case: 8 cluster names and 3 forwarded Regions (2,273 characters with their names).
EIGHT = [f"acme-spoke-{env}-{i:02d}" for env in ("dev", "prod") for i in range(1, 5)]
FWD3 = ["us-east-1", "ap-southeast-2", "sa-east-1"]


@needs_helm
def test_chart_pattern_limit_defaults_to_the_2048_quota(tmp_path):
    want = len(_main_pattern([REGION] + FWD3, names=EIGHT))
    assert 2048 < want <= 4096
    entry = {"name": "ev", "forwardFrom": FWD3, "clusters": {"names": EIGHT}}
    r = helm(values={"instances": [entry]}, tmp_path=tmp_path)
    assert r.returncode != 0 and f"would be {want} characters, over eventPatternMaxLength 2048" in r.stderr, r.stderr
    # The exact length is what is compared: the limit set to it renders, one less refuses.
    ok = helm(values={"instances": [entry], "eventPatternMaxLength": want}, tmp_path=tmp_path)
    assert ok.returncode == 0, ok.stderr
    ko = helm(values={"instances": [entry], "eventPatternMaxLength": want - 1}, tmp_path=tmp_path)
    assert ko.returncode != 0 and "over eventPatternMaxLength" in ko.stderr
    # The template falls back to 2048 too when an overlay removes the key (null).
    nul = helm(values={"instances": [entry], "eventPatternMaxLength": None}, tmp_path=tmp_path)
    assert nul.returncode != 0 and "over eventPatternMaxLength 2048" in nul.stderr, nul.stderr


@needs_helm
@pytest.mark.parametrize("entry,regions,prefixes,names", [
    ({"name": "ev"}, [REGION], (), ()),
    ({"name": "ev", "forwardFrom": ["us-east-1"], "clusters": {"namePrefixes": ["acme-spoke-"], "names": ["acme-hub"]}},
     [REGION, "us-east-1"], ("acme-spoke-",), ("acme-hub",)),
    ({"name": "ev", "region": "ap-southeast-2", "clusters": {"names": ["a", "b"]}}, ["ap-southeast-2"], (), ("a", "b")),
])
def test_chart_pattern_length_matches_the_rgd_pattern(tmp_path, entry, regions, prefixes, names):
    want = len(_main_pattern(regions, prefixes, names))
    r = helm(values={"instances": [entry], "eventPatternMaxLength": 1}, tmp_path=tmp_path)
    assert f"would be {want} characters" in r.stderr, r.stderr


def test_values_default_pattern_limit_is_2048():
    assert yaml.safe_load(open(os.path.join(CHART, "values.yaml")))["eventPatternMaxLength"] == 2048


@needs_helm
@pytest.mark.parametrize("instances,claim", [
    ([{"name": "a", "forwardFrom": ["us-east-1"]}, {"name": "a-fwd-us-east-1-dlq", "region": "us-east-1"}],
     "Queue acme-a-fwd-us-east-1-dlq"),
    ([{"name": "a-fwd-us-east-1-dlq", "region": "us-east-1"}, {"name": "a", "forwardFrom": ["us-east-1"]}],
     "Queue acme-a-fwd-us-east-1-dlq"),
    ([{"name": "cluster-mgmt-evb-x", "forwardFrom": ["us-east-1"]}, {"name": "x-fwd-us-east-1"}],
     "Role acme-cluster-mgmt-evb-x-fwd-us-east-1"),
])
def test_chart_refuses_forwarder_derived_name_collisions(tmp_path, instances, claim):
    r = helm(values={"instances": instances}, tmp_path=tmp_path)
    assert r.returncode != 0 and claim in r.stderr and "rename one" in r.stderr, r.stderr


@needs_helm
def test_chart_allows_two_forwarders_of_one_region_with_disjoint_filters(tmp_path):
    r = helm(values={"instances": [
        {"name": "ev-dev", "clusters": {"namePrefixes": ["acme-spoke-dev"]}, "forwardFrom": ["us-east-1"]},
        {"name": "ev-prod", "clusters": {"names": ["acme-spoke-prod"]}, "forwardFrom": ["us-east-1"]},
    ]}, tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    kinds = [(d["kind"], d["metadata"]["name"]) for d in yaml.safe_load_all(r.stdout) if d]
    assert ("EksClusterEventsForwarder", "ev-dev-fwd-us-east-1") in kinds
    assert ("EksClusterEventsForwarder", "ev-prod-fwd-us-east-1") in kinds


@needs_helm
@pytest.mark.parametrize("a,b", [
    ({"namePrefixes": ["acme-spoke"]}, {"names": ["acme-spoke-prod"]}),      # prefix covers the name
    ({"names": ["acme-spoke-prod"]}, {"namePrefixes": ["acme-spoke"]}),      # same, other order
    ({"namePrefixes": ["acme-spoke"]}, {"namePrefixes": ["acme-spoke-dev"]}),  # nested prefixes
    ({"names": ["acme-x"]}, {"names": ["acme-x"]}),                           # same name
    ({}, {"names": ["acme-spoke-prod"]}),                                     # default acme- prefix
])
def test_chart_refuses_two_forwarders_of_one_region_with_overlapping_filters(tmp_path, a, b):
    r = helm(values={"instances": [
        {"name": "ev-a", "clusters": a, "forwardFrom": ["us-east-1"]},
        {"name": "ev-b", "clusters": b, "forwardFrom": ["us-east-1"]},
    ]}, tmp_path=tmp_path)
    assert r.returncode != 0 and "overlapping cluster filters" in r.stderr, r.stderr


@needs_helm
def test_chart_allows_disjoint_names_that_share_no_prefix(tmp_path):
    r = helm(values={"instances": [
        {"name": "ev-a", "clusters": {"names": ["acme-x"]}, "forwardFrom": ["us-east-1"]},
        {"name": "ev-b", "clusters": {"names": ["acme-xy"]}, "forwardFrom": ["us-east-1"]},
    ]}, tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr  # exact names: acme-x does not match acme-xy
