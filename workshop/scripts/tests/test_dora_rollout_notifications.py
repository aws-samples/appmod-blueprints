"""Hermetic tests for the spoke side of DORA deployment tracking: the Argo Rollouts
notifications (configs/argo-rollouts/values.yaml + registry/gitops.yaml) and the
argo-rollouts IAM grant (ack-pod-identity / crossplane-pod-identity).

Go templates are evaluated with Helm's `tpl`, which has the same text/template and sprig
functions the ApplicationSet controller (registry strings) and the Rollouts notification
engine (message templates) use. The rendered event is then fed to the real
dora-record-deployment script, so producer and consumer are tested together.

Run:  python -m pytest workshop/scripts/tests/test_dora_rollout_notifications.py -q
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CONFIG = os.path.join(REPO, "gitops", "addons", "configs", "argo-rollouts", "values.yaml")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "gitops.yaml")
RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                   "devlake-spoke-queue", "devlake-spoke-queue-rgd.yaml")
CHARTS = os.path.join(REPO, "gitops", "addons", "charts")

if not shutil.which("helm"):
    pytest.skip("helm is required", allow_module_level=True)

sys.path.insert(0, os.path.dirname(__file__))
import test_dora_record_deployment as consumer  # noqa: E402

UID = consumer.UID
SHA = consumer.SHA
APP_IMAGE = f"{consumer.REPO_ECR}:{SHA}"


def tpl(template, ctx, tmp_path):
    """Evaluate one Go template string against ctx, as Helm's tpl does."""
    chart = tmp_path / "tpl"
    (chart / "templates").mkdir(parents=True, exist_ok=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: tpl\nversion: 0.1.0\n")
    (chart / "templates" / "out.yaml").write_text("out: {{ tpl .Values.t .Values.ctx | b64enc }}\n")
    vals = tmp_path / "vals.yaml"
    vals.write_text(yaml.safe_dump({"t": template, "ctx": ctx}))
    out = subprocess.run(["helm", "template", "t", str(chart), "-f", str(vals)],
                         capture_output=True, text=True, check=True).stdout
    # An empty result renders as "out: " (YAML null).
    return base64.b64decode(yaml.safe_load(out.split("\n", 1)[1])["out"] or "").decode()


def notifications():
    return yaml.safe_load(open(CONFIG))["notifications"]


def registry_notifiers():
    return yaml.safe_load(open(REGISTRY))["argo-rollouts"]["valuesObject"]["notifications"]["notifiers"]


def spoke(enabled="true", environment="dev", name="acme-eu-dev", prefix="peeks"):
    return {"metadata": {
        "labels": {"enable_devlake_spoke_queue": enabled, "environment": environment},
        "annotations": {"resource_prefix": prefix, "aws_cluster_name": name, "aws_region": "eu-west-1",
                        "aws_account_id": "111122223333"}}}


def rollout(conditions, containers=None, revision="3"):
    return {"rollout": {
        "metadata": {"name": "rust", "uid": UID, "namespace": "team-rust",
                     "annotations": {"rollout.argoproj.io/revision": revision}},
        "spec": {"template": {"spec": {"containers": containers or [
            {"name": "istio-proxy", "image": "public.ecr.aws/docker/library/busybox:1.36"},
            {"name": "rust", "image": APP_IMAGE}]}}},
        "status": {"currentPodHash": "5d8f6c", "conditions": conditions}}}


# ── per-cluster half (registry) ──────────────────────────────────────────────────

@pytest.mark.parametrize("labels,expected", [
    (dict(enabled="true", environment="dev"), True),
    (dict(enabled="true", environment="prod"), True),
    (dict(enabled="false", environment="dev"), False),     # not opted in
    (dict(enabled="true", environment="staging"), False),  # no DevLake mapping
])
def test_subscription_exists_only_where_the_spoke_has_a_queue(tmp_path, labels, expected):
    subs = yaml.safe_load(tpl(registry_notifiers()["subscriptions"], spoke(**labels), tmp_path)) or []
    if not expected:
        assert subs == []
        return
    (sub,) = subs
    assert sub["recipients"] == ["awssqs:peeks-dora-acme-eu-dev"]
    assert sub["selector"] == "!dora.platform/exclude"
    # The subscribed triggers exist, and send the dora templates.
    trig = notifications()["triggers"]
    for t in sub["triggers"]:
        (cond,) = yaml.safe_load(trig[f"trigger.{t}"])
        for tmpl in cond["send"]:
            assert f"template.{tmpl}" in notifications()["templates"]


def test_subscription_gate_matches_the_hub_side_addon(tmp_path):
    hub = yaml.safe_load(open(os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")))
    sel = {m["key"]: m["values"] for m in hub["devlake_spoke_queue"]["selector"]["matchExpressions"]}
    for env in ("dev", "prod", "staging", "qa"):
        has_sub = bool(yaml.safe_load(tpl(registry_notifiers()["subscriptions"], spoke(environment=env), tmp_path)))
        assert has_sub == (env in sel["environment"]), env


def test_recipient_is_the_queue_the_hub_creates_in_the_spoke_region(tmp_path):
    q = next(r["template"] for r in yaml.safe_load(open(RGD))["spec"]["resources"] if r["id"] == "queue")
    want = q["spec"]["queueName"].replace("${schema.spec.resourcePrefix}", "peeks") \
                                 .replace("${schema.spec.clusterName}", "acme-eu-dev")
    (sub,) = yaml.safe_load(tpl(registry_notifiers()["subscriptions"], spoke(), tmp_path))
    assert sub["recipients"] == [f"awssqs:{want}"]
    notifier = yaml.safe_load(tpl(registry_notifiers()["service.awssqs"], spoke(), tmp_path))
    assert notifier == {"region": "eu-west-1"}           # the spoke's own region
    assert q["metadata"]["annotations"]["services.k8s.aws/region"] == "${schema.spec.region}"


# ── shared half (configs): triggers and the event message ─────────────────────────

def test_triggers_fire_once_per_revision():
    trig = notifications()["triggers"]
    for name in ("trigger.on-dora-success", "trigger.on-dora-failure"):
        (cond,) = yaml.safe_load(trig[name])
        assert cond["oncePer"] == "rollout.metadata.annotations['rollout.argoproj.io/revision']"
    assert "phase == 'Healthy'" in trig["trigger.on-dora-success"]
    assert "phase == 'Degraded'" in trig["trigger.on-dora-failure"] and "abort == true" in trig["trigger.on-dora-failure"]


def test_triggers_ignore_a_status_that_describes_the_previous_spec():
    # Right after a spec change the revision is new but the status is not: without these
    # guards a bad image was recorded as SUCCESS on a cluster.
    trig = notifications()["triggers"]
    fresh = "rollout.status.observedGeneration == string(rollout.metadata.generation)"
    for name in ("trigger.on-dora-success", "trigger.on-dora-failure"):
        assert fresh in yaml.safe_load(trig[name])[0]["when"], name
    assert "rollout.status.currentPodHash == rollout.status.stableRS" in trig["trigger.on-dora-success"]


def _message(name, ctx, tmp_path):
    msg = yaml.safe_load(notifications()["templates"][name])["message"]
    return json.loads(tpl(msg, ctx, tmp_path))


NOW_UTC = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"


def test_success_event_is_valid_json(tmp_path):
    ev = _message("template.dora-event-success", rollout([
        {"type": "Healthy", "lastTransitionTime": "2026-11-30T12:00:00Z"}]), tmp_path)
    assert re.fullmatch(NOW_UTC, ev.pop("finishedAt"))
    assert ev == {"result": "SUCCESS", "rollout": "rust", "uid": UID, "namespace": "team-rust",
                  "images": ["public.ecr.aws/docker/library/busybox:1.36", APP_IMAGE],
                  "revision": "3", "podHash": "5d8f6c"}


@pytest.mark.parametrize("name,cond", [("template.dora-event-success", "Healthy"),
                                       ("template.dora-event-failure", "Progressing")])
def test_finished_at_is_the_send_time_not_a_stale_condition_time(tmp_path, name, cond):
    # The trigger fires in the reconcile that reaches the state, before the condition is
    # updated: on a cluster, revision 2 carried revision 1's Healthy lastTransitionTime.
    ev = _message(name, rollout([{"type": cond, "lastTransitionTime": "2020-01-01T00:00:00Z"}]), tmp_path)
    assert re.fullmatch(NOW_UTC, ev["finishedAt"]) and ev["finishedAt"] != "2020-01-01T00:00:00Z"


def test_odd_names_are_escaped_not_spliced_into_the_json(tmp_path):
    ctx = rollout([{"type": "Healthy", "lastTransitionTime": "2026-11-30T12:00:00Z"}],
                  containers=[{"name": "x", "image": 'evil"},"result":"FAILURE'}])
    ev = _message("template.dora-event-success", ctx, tmp_path)
    assert ev["result"] == "SUCCESS" and ev["images"] == ['evil"},"result":"FAILURE']


# ── end to end: the spoke's event, recorded by the hub's script ────────────────────

def test_spoke_event_is_recorded_by_dora_record_deployment(tmp_path):
    ev = _message("template.dora-event-success", rollout([
        {"type": "Healthy", "lastTransitionTime": "2026-11-30T12:00:00Z"}]), tmp_path / "m")
    chart = consumer._dora_chart(tmp_path / "c")
    docs = [d for d in yaml.safe_load_all(consumer._template(
        chart, "--show-only", "templates/dora-record-deployment-workflowtemplate.yaml")) if d]
    script = next(d for d in docs if d["kind"] == "WorkflowTemplate")["spec"]["templates"][0]["script"]["source"]
    (tmp_path / "r").mkdir()
    r, posted, _ = consumer.run(tmp_path / "r", script, ev, env="PRODUCTION")
    assert r.returncode == 0, r.stderr
    assert posted["id"] == f"{UID}-3-success" and posted["deploymentCommits"][0]["commitSha"] == SHA


@pytest.mark.parametrize("annotations,expected", [
    ({"eks_oidc_provider": "https://oidc.p", "eks_oidc_issuer": "https://oidc.i"}, "https://oidc.p"),
    ({"eks_oidc_provider": "https://oidc.p"}, "https://oidc.p"),   # platform-cluster Composition
    ({"eks_oidc_issuer": "https://oidc.i"}, "https://oidc.i"),     # kro-ack
    ({}, ""),                                                      # Pod Identity trust kept
])
def test_notifier_irsa_issuer_prefers_the_composition_annotation(tmp_path, annotations, expected):
    core = yaml.safe_load(open(os.path.join(REPO, "gitops", "addons", "registry", "core.yaml")))
    expr = next(v for v in _walk(core) if isinstance(v, dict) and "oidcIssuer" in v)["oidcIssuer"]
    assert tpl(expr, {"metadata": {"annotations": annotations}}, tmp_path).strip() == expected


def _walk(node):
    yield node
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    for c in children:
        yield from _walk(c)


# ── IAM: each spoke may send to its own queue only ─────────────────────────────────

def _rollouts_policy(chart, prefix):
    out = subprocess.run(
        ["helm", "template", "t", os.path.join(CHARTS, chart), "--show-only", "templates/policy.yaml", "--set",
         "aws.clusterName=acme-eu-dev,aws.accountId=111122223333,aws.region=eu-west-1,"
         f"aws.resourcePrefix={prefix},identities.argo-rollouts.enabled=true"],
        capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and "argo-rollouts" in d["metadata"]["name"]]
    (pol,) = docs
    spec = pol["spec"]
    return json.loads(spec.get("policyDocument") or spec["forProvider"]["policy"])


@pytest.mark.parametrize("chart", ["ack-pod-identity", "crossplane-pod-identity"])
def test_without_a_prefix_grant_subscription_and_queue_all_default_to_peeks(chart, tmp_path):
    # Not "-dora-<cluster>" (a legal queue name that would fail only at send time): the
    # repo-wide default prefix, on the spoke's grant and subscription and the hub's queue.
    (grant,) = [st for st in _rollouts_policy(chart, "")["Statement"] if st.get("Sid") == "DoraRolloutEvents"]
    assert grant["Resource"] == "arn:aws:sqs:eu-west-1:111122223333:peeks-dora-acme-eu-dev"
    (sub,) = yaml.safe_load(tpl(registry_notifiers()["subscriptions"], spoke(prefix=""), tmp_path))
    assert sub["recipients"] == ["awssqs:peeks-dora-acme-eu-dev"]
    out = subprocess.run(
        ["helm", "template", "t", os.path.join(CHARTS, "devlake-spoke-queue"), "--set",
         "environment=dev,clusterName=acme-eu-dev,accountId=111122223333,region=eu-west-1,"
         "hubClusterName=peeks-hub,resourcePrefix="],
        capture_output=True, text=True, check=True).stdout
    (inst,) = [d for d in yaml.safe_load_all(out) if d]
    assert inst["spec"]["resourcePrefix"] == "peeks"


@pytest.mark.parametrize("chart", ["ack-pod-identity", "crossplane-pod-identity"])
def test_argo_rollouts_role_may_send_to_this_clusters_queue_only(chart):
    doc = _rollouts_policy(chart, "peeks")
    (sqs,) = [s for s in doc["Statement"] if s.get("Sid") == "DoraRolloutEvents"]
    assert sorted(sqs["Action"]) == ["sqs:GetQueueUrl", "sqs:SendMessage"]
    assert sqs["Resource"] == "arn:aws:sqs:eu-west-1:111122223333:peeks-dora-acme-eu-dev"
