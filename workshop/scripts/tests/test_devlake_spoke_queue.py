"""Hermetic tests for DORA deployment tracking per spoke: the DevlakeSpokeQueue RGD, the
devlake-spoke-queue chart that instantiates it, and their registry entries.

They pin the contracts between the pieces that are built separately:
  * the RGD <-> the devlake chart (EventBus, Sensor identity, WorkflowTemplate and its
    parameters);
  * the RGD <-> the teardown sweeps (queue name, namespace and ownership tag);
  * the RGD <-> the cluster-mgmt-sqs role (queue ARN scope) and teardown ordering
    (every ACK resource depends on its IAMRoleSelector);
  * the chart <-> the registry (environment mapping and selector).

Run:  python -m pytest workshop/scripts/tests/test_devlake_spoke_queue.py -q
"""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                   "devlake-spoke-queue", "devlake-spoke-queue-rgd.yaml")
CHART = os.path.join(REPO, "gitops", "addons", "charts", "devlake-spoke-queue")
DEVLAKE = os.path.join(REPO, "gitops", "addons", "charts", "devlake")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
KRO_ACK_TASKFILE = os.path.join(REPO, "cluster-providers", "kind-kro-ack", "Taskfile.yaml")

sys.path.insert(0, os.path.join(REPO, "scripts"))
import sweep_lib as sl  # noqa: E402

GROUP_OF_SELECTOR = {"selectorSqs": "sqs.services.k8s.aws", "selectorIam": "iam.services.k8s.aws",
                     "selectorEks": "eks.services.k8s.aws"}


@pytest.fixture(scope="module")
def rgd():
    return yaml.safe_load(open(RGD))


@pytest.fixture(scope="module")
def res(rgd):
    return {r["id"]: r["template"] for r in rgd["spec"]["resources"] if "template" in r}


def _devlake_docs(tmp):
    """The devlake chart's own dora-* templates, rendered (without the upstream subchart)."""
    root = tmp / "devlake"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: devlake\nversion: 0.1.0\n")
    shutil.copy(os.path.join(DEVLAKE, "values.yaml"), root / "values.yaml")
    with open(root / "values.yaml", "a") as v:  # set by the devlake registry entry
        v.write('\nawsAccountId: "111111111111"\n')
    for f in os.listdir(os.path.join(DEVLAKE, "templates")):
        if f.startswith("dora-"):
            shutil.copy(os.path.join(DEVLAKE, "templates", f), root / "templates" / f)
    out = subprocess.run(["helm", "template", "t", str(root)], capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


# ── RGD <-> devlake chart ────────────────────────────────────────────────────────

needs_helm = pytest.mark.skipif(not shutil.which("helm"), reason="helm is required")


@needs_helm
def test_eventsource_and_sensor_use_the_devlake_chart_bus_identity_and_template(res, tmp_path):
    docs = _devlake_docs(tmp_path)
    bus = next(d for d in docs if d["kind"] == "EventBus")["metadata"]["name"]
    sensor_sa = next(d for d in docs if d["kind"] == "ServiceAccount"
                     and "sensor" in d["metadata"]["name"])["metadata"]["name"]
    wt = next(d for d in docs if d["kind"] == "WorkflowTemplate")
    assert res["eventsource"]["spec"]["eventBusName"] == bus == res["sensor"]["spec"]["eventBusName"]
    assert res["sensor"]["spec"]["template"]["serviceAccountName"] == sensor_sa
    trig = res["sensor"]["spec"]["triggers"][0]["template"]["argoWorkflow"]
    wf = trig["source"]["resource"]
    assert wf["spec"]["workflowTemplateRef"]["name"] == wt["metadata"]["name"]
    # The trigger fills exactly the template's required parameters, body first.
    required = [p["name"] for p in wt["spec"]["arguments"]["parameters"] if "value" not in p]
    sent = [p["name"] for p in wf["spec"]["arguments"]["parameters"]]
    assert sent == required == ["body", "environment"]
    assert trig["parameters"] == [{"src": {"dependencyName": "rollout", "dataKey": "body"},
                                   "dest": "spec.arguments.parameters.0.value"}]
    assert wf["spec"]["arguments"]["parameters"][1]["value"] == "${schema.spec.environment}"
    # The dependency reads this instance's EventSource and its one source.
    dep = res["sensor"]["spec"]["dependencies"][0]
    assert dep["eventSourceName"] == "${eventsource.metadata.name}"
    assert dep["eventName"] in res["eventsource"]["spec"]["sqs"]


def test_eventsource_polls_this_queue_in_the_spoke_region_as_the_consumer(res):
    src = res["eventsource"]["spec"]["sqs"]["rollout"]
    assert src["queue"] == "${queue.spec.queueName}" and src["region"] == "${schema.spec.region}"
    assert src["jsonBody"] is True and src["waitTimeSeconds"] == 20
    assert res["eventsource"]["spec"]["template"]["serviceAccountName"] == "${consumerServiceAccount.metadata.name}"
    assert res["consumerPodIdentity"]["spec"]["serviceAccount"] == "${consumerServiceAccount.metadata.name}"
    assert res["consumerPodIdentity"]["spec"]["clusterName"] == "${schema.spec.hubClusterName}"
    # No static keys: the default chain picks up the Pod Identity credentials.
    assert not {"accessKey", "secretKey", "roleARN"} & set(src)


# ── RGD <-> IAM and teardown ─────────────────────────────────────────────────────

def test_every_ack_resource_depends_on_the_selector_for_its_group(res):
    for rid, t in res.items():
        group = t["apiVersion"].split("/")[0]
        if not group.endswith(".services.k8s.aws"):
            continue
        dep = t["metadata"].get("annotations", {}).get("peeks/depends-on", "")
        sel = re.fullmatch(r"\$\{(\w+)\.metadata\.name\}", dep)
        assert sel, f"{rid} has no peeks/depends-on on its IAMRoleSelector"
        assert GROUP_OF_SELECTOR[sel.group(1)] == group, rid


def test_selectors_are_scoped_to_this_instance_and_route_to_cluster_mgmt_roles(res):
    for sid, group in GROUP_OF_SELECTOR.items():
        spec = res[sid]["spec"]
        assert spec["resourceTypeSelector"] == [{"group": group, "kind": "", "version": ""}]
        assert spec["resourceLabelSelector"] == {"matchLabels": {"kro.run/instance-name": "${schema.metadata.name}"}}
        svc = group.split(".")[0]
        assert spec["arn"].endswith(f":role/${{schema.spec.resourcePrefix}}-cluster-mgmt-{svc}")


def test_queue_is_what_the_cluster_mgmt_sqs_role_and_the_sweeps_expect(res):
    q = res["queue"]
    name = q["spec"]["queueName"]
    assert name == q["metadata"]["name"] == "${schema.spec.resourcePrefix}-dora-${schema.spec.clusterName}"
    assert q["metadata"]["annotations"]["services.k8s.aws/region"] == "${schema.spec.region}"
    # cluster-mgmt-sqs may only manage <prefix>-dora-* queues.
    assert '{{.RESOURCE_PREFIX}}-dora-*' in open(KRO_ACK_TASKFILE).read()
    # The task destroy sweep keeps <prefix>-dora-<spoke> queues recorded in devlake...
    assert sl.is_dora_queue({"name": "peeks-dora-spoke-a", "namespace": sl.DORA_QUEUE_NAMESPACE}, "peeks")
    # ...and the workshop sweep's final net deletes queues tagged with the prefix.
    assert q["spec"]["tags"]["platform.gitops.io/prefix"] == "${schema.spec.resourcePrefix}"
    # Standard queue, encrypted, TLS only, held 4 days.
    assert "fifoQueue" not in q["spec"]
    assert q["spec"]["sqsManagedSSEEnabled"] == "true" and q["spec"]["messageRetentionPeriod"] == "345600"
    assert '"aws:SecureTransport":"false"' in q["spec"]["policy"] and '"Effect":"Deny"' in q["spec"]["policy"]


def test_consumer_may_only_read_and_delete_on_its_own_queue(res):
    doc = res["consumerPolicy"]["spec"]["policyDocument"]
    actions = set(re.search(r'"Action":\[([^\]]*)\]', doc).group(1).replace('"', "").split(","))
    assert actions == {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueUrl", "sqs:GetQueueAttributes"}
    assert f'"Resource":"{QUEUE_ARN}"' in doc
    assert '"Service":"pods.eks.amazonaws.com"' in res["consumerRole"]["spec"]["assumeRolePolicyDocument"]


QUEUE_ARN = ("arn:aws:sqs:${schema.spec.region}:${schema.spec.accountId}:"
             "${schema.spec.resourcePrefix}-dora-${schema.spec.clusterName}")


def test_queue_is_in_the_spoke_account_and_the_consumer_in_the_hub_account(rgd, res):
    # A spoke in another account: its queue next to its Rollouts controller, the consumer
    # where it runs. The hub account is read from the devlake chart, never from the spoke.
    assert res["selectorSqs"]["spec"]["arn"].startswith("arn:aws:iam::${schema.spec.accountId}:")
    for sid in ("selectorIam", "selectorEks"):
        assert res[sid]["spec"]["arn"].startswith("arn:aws:iam::${hubSettings.data.hubAccountId}:"), sid
    ref = next(r for r in rgd["spec"]["resources"] if r["id"] == "hubSettings")["externalRef"]
    assert ref["kind"] == "ConfigMap" and ref["metadata"] == {
        "name": "dora-deployment-tracking-hub", "namespace": "${schema.metadata.namespace}"}
    assert res["consumerPodIdentity"]["spec"]["clusterName"] == "${schema.spec.hubClusterName}"
    # The hub's EventSource finds the queue in the spoke's account, not its own.
    assert res["eventsource"]["spec"]["sqs"]["rollout"]["queueAccountId"] == "${schema.spec.accountId}"


@needs_helm
def test_the_hub_account_configmap_is_the_one_the_devlake_chart_publishes(rgd, tmp_path):
    ref = next(r for r in rgd["spec"]["resources"] if r["id"] == "hubSettings")["externalRef"]
    cm = next(d for d in _devlake_docs(tmp_path) if d["kind"] == "ConfigMap"
              and d["metadata"]["name"] == ref["metadata"]["name"])
    assert "hubAccountId" in cm["data"] and cm["metadata"]["namespace"] == "devlake"


CONSUMER_ROLE_ARN = ("arn:aws:iam::${hubSettings.data.hubAccountId}:role/"
                     "${schema.spec.resourcePrefix}-dora-${schema.spec.clusterName}-consumer")


def test_queue_policy_lets_only_the_consumer_role_read_it(res):
    stmts = {st["Sid"]: st for st in json.loads(res["queue"]["spec"]["policy"])["Statement"]}
    allow = stmts["HubConsumerReads"]
    # The hub account as principal, narrowed to the role by condition. A role ARN as
    # principal is resolved by SQS when the policy is set, and a role created a second
    # earlier is rejected (InvalidAttributeValue, ACK.Terminal, never retried).
    assert allow["Effect"] == "Allow" and allow["Principal"] == {"AWS": "arn:aws:iam::${hubSettings.data.hubAccountId}:root"}
    assert allow["Condition"] == {"ArnEquals": {"aws:PrincipalArn": CONSUMER_ROLE_ARN}}
    assert res["consumerRole"]["spec"]["name"] == "${schema.spec.resourcePrefix}-dora-${schema.spec.clusterName}-consumer"
    assert res["consumerRole"]["spec"]["path"] == "/"
    assert set(allow["Action"]) == {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueUrl", "sqs:GetQueueAttributes"}
    assert allow["Resource"] == QUEUE_ARN
    assert stmts["DenyInsecureTransport"]["Effect"] == "Deny"
    assert [st for st in stmts.values() if st["Effect"] == "Allow"] == [allow]


def test_resource_graph_has_no_cycle_and_the_queue_does_not_wait_for_the_role(rgd):
    ids = [r["id"] for r in rgd["spec"]["resources"]]
    deps = {r["id"]: {i for i in ids if i != r["id"] and re.search(r"\$\{" + i + r"\b", json.dumps(r))}
            for r in rgd["spec"]["resources"]}
    # The queue policy names the role by its built ARN: reading consumerRole.status there
    # would put the role's ARN in the policy a second after IAM created it.
    assert "consumerRole" not in deps["queue"] and "consumerPolicy" not in deps["queue"]
    assert "queue" not in deps["consumerPolicy"] and "queue" not in deps["consumerRole"]
    seen, done = set(), set()

    def visit(n):
        assert n not in seen or n in done, f"cycle through {n}"
        if n in done:
            return
        seen.add(n)
        for d in deps[n]:
            visit(d)
        done.add(n)
    for n in ids:
        visit(n)


def test_sensor_retries_a_failed_submit_and_exposes_the_loss(res):
    spec = res["sensor"]["spec"]
    (trig,) = spec["triggers"]
    # Argo Events v1.9: without atLeastOnce the trigger runs in the background, so
    # retryStrategy never sees its error and nothing is retried.
    assert trig["atLeastOnce"] is True
    rs = trig["retryStrategy"]
    assert rs["steps"] > 1 and rs["duration"] and float(rs["factor"]) > 1
    # Scraped by AMP's kubernetes-pods job (argo_events_action_retries_failed_total).
    ann = spec["template"]["metadata"]["annotations"]
    assert ann == {"prometheus.io/scrape": "true", "prometheus.io/port": "7777", "prometheus.io/path": "/metrics"}


OBS = os.path.join(REPO, "gitops", "addons", "charts", "observability-aws")
AMP_INCIDENT = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                            "amp-incident", "ampincident-rgd.yaml")


def _dora_alert(*sets):
    out = subprocess.run(["helm", "template", "t", OBS, "--show-only", "templates/amp-alerting-rules.yaml",
                          "--set", ",".join(("resourcePrefix=peeks", "aws.region=us-west-2") + sets)],
                         capture_output=True, text=True, check=True).stdout
    groups = yaml.safe_load(yaml.safe_load(out)["spec"]["forProvider"]["data"])["groups"]
    return [r for g in groups for r in g["rules"] if r["alert"] == "DoraDeploymentNotRecorded"]


@needs_helm
def test_lost_record_alert_matches_the_sensors_and_is_not_routed_to_the_agent(res):
    (rule,) = _dora_alert()
    assert "argo_events_action_retries_failed_total" in rule["expr"]
    sensor_re = re.search(r'sensor_name=~"([^"]+)"', rule["expr"]).group(1)
    sensor = res["sensor"]["metadata"]["name"].replace("${schema.spec.clusterName}", "peeks-spoke-dev")
    assert re.fullmatch(sensor_re, sensor)
    # The AMP AlertManager routes only warning|critical to the AIOps agent.
    route = re.search(r'severity=~"([^"]+)"', open(AMP_INCIDENT).read()).group(1)
    assert not re.fullmatch(route, rule["labels"]["severity"])


needs_promtool = pytest.mark.skipif(not shutil.which("promtool"), reason="promtool is required")


@needs_helm
@needs_promtool
@pytest.mark.parametrize("name,values,eval_time,fires", [
    # Argo Events creates the series at 1 on the first exhausted retry: increase() alone
    # has no earlier sample and missed it (found in promtool by review).
    ("first loss: series created at 1", "_x20 1x20", "22m", True),
    ("later loss: 1 to 2", "1x30 2x20", "32m", True),
    ("no new loss within the window", "1x30 2x20", "20m", False),
    ("quiet after the window", "_x5 1x60", "40m", False),
])
def test_lost_record_alert_fires_on_each_loss_in_promtool(tmp_path, name, values, eval_time, fires):
    (rule,) = _dora_alert()
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump({"groups": [{"name": "dora", "rules": [rule]}]}))
    labels = {"cluster": "hub", "sensor_name": "dora-deployments-peeks-spoke-dev"}
    exp = []
    if fires:
        lab = dict(labels, **rule["labels"])
        exp = [{"exp_labels": lab, "exp_annotations": {
            k: v.replace("{{ $labels.sensor_name }}", labels["sensor_name"]).replace("{{ $labels.cluster }}", labels["cluster"])
            for k, v in rule["annotations"].items()}}]
    series = ('argo_events_action_retries_failed_total{cluster="hub",'
              'sensor_name="dora-deployments-peeks-spoke-dev",trigger_name="record-deployment"}')
    (tmp_path / "test.yaml").write_text(yaml.safe_dump({
        "rule_files": ["rules.yaml"], "evaluation_interval": "1m",
        "tests": [{"name": name, "interval": "1m", "input_series": [{"series": series, "values": values}],
                   "alert_rule_test": [{"eval_time": eval_time, "alertname": rule["alert"], "exp_alerts": exp}]}]}))
    r = subprocess.run(["promtool", "test", "rules", "test.yaml"], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@needs_helm
def test_lost_record_alert_can_be_turned_off():
    assert _dora_alert("amp.alerting.doraDeployment.enabled=false") == []


def test_every_resource_is_labeled_part_of_devlake(res):
    assert all(t["metadata"]["labels"]["app.kubernetes.io/part-of"] == "devlake" for t in res.values())


# ── chart and registry ─────────────────────────────────────────────────────────────

VALUES = ["--set", "clusterName=acme-eu-dev,resourcePrefix=peeks,accountId=111122223333,"
          "region=eu-west-1,hubClusterName=peeks-hub"]


def _render(*args):
    return subprocess.run(["helm", "template", "t", CHART, *VALUES, *args], capture_output=True, text=True)


@needs_helm
@pytest.mark.parametrize("label,env", [("dev", "DEVELOPMENT"), ("prod", "PRODUCTION")])
def test_mapped_environment_renders_one_instance_in_the_spoke_region(label, env):
    r = _render("--set", f"environment={label}")
    assert r.returncode == 0, r.stderr
    (inst,) = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert inst["kind"] == "DevlakeSpokeQueue" and inst["metadata"]["namespace"] == "devlake"
    assert inst["metadata"]["name"] == "acme-eu-dev"   # the customer-supplied spoke name
    assert inst["spec"]["environment"] == env and inst["spec"]["region"] == "eu-west-1"


@needs_helm
def test_unmapped_environment_renders_nothing():
    r = _render("--set", "environment=staging")
    assert r.returncode == 0 and not [d for d in yaml.safe_load_all(r.stdout) if d]


@needs_helm
def test_missing_cluster_secret_value_fails_to_render():
    r = subprocess.run(["helm", "template", "t", CHART, "--set", "environment=dev,clusterName=x"],
                       capture_output=True, text=True)
    assert r.returncode != 0 and "is empty" in r.stderr


def test_registry_gates_orders_and_targets_the_hub():
    reg = yaml.safe_load(open(REGISTRY))
    e = reg["devlake_spoke_queue"]
    assert e["destinationHub"] is True and e["namespace"] == "devlake"
    assert int(e["annotationsAppSet"]["argocd.argoproj.io/sync-wave"]) > \
        int(reg["devlake"]["annotationsAppSet"]["argocd.argoproj.io/sync-wave"])
    sel = {m["key"]: m["values"] for m in e["selector"]["matchExpressions"]}
    assert sel["enable_devlake_spoke_queue"] == ["true"] and sel["fleet_member"] == ["spoke"]
    env_map = yaml.safe_load(open(os.path.join(CHART, "values.yaml")))["environmentMap"]
    assert sorted(sel["environment"]) == sorted(env_map)
    # The queue goes in the spoke's own region.
    assert e["valuesObject"]["region"] == "{{.metadata.annotations.aws_region}}"


def test_rgd_ships_on_its_own_not_with_the_shared_rgd_apps():
    reg = yaml.safe_load(open(REGISTRY))
    for shared in ("kro-manifests", "kro-manifests-hub"):
        assert "devlake-spoke-queue/**" in reg[shared]["directory"]["exclude"], shared
    own = reg["kro-devlake-spoke-queue-rgd-hub"]
    assert own["path"].endswith("resource-groups/manifests/devlake-spoke-queue")
    assert {m["key"] for m in own["selector"]["matchExpressions"]} == {"enable_kro_manifests_hub", "enable_devlake"}
    assert int(own["annotationsAppSet"]["argocd.argoproj.io/sync-wave"]) < \
        int(reg["devlake_spoke_queue"]["annotationsAppSet"]["argocd.argoproj.io/sync-wave"])


def test_spoke_queue_is_off_generically_and_on_where_the_hub_runs_devlake():
    """The registry selector sees only the spoke's labels, so the generic overlays leave it
    off (a hub without devlake would get degraded apps). The workshop overlay, layered after
    the generic one and on a hub that runs devlake, turns it on for dev and prod."""
    generic = os.path.join(REPO, "gitops", "overlays", "environments")
    workshop = os.path.join(REPO, "workshop", "overlay", "overlays", "environments")
    load = lambda root, e: yaml.safe_load(open(os.path.join(root, e, "enabled-addons.yaml")))["enabledAddons"]
    for e in ("dev", "prod"):
        assert load(generic, e)["devlake_spoke_queue"] is False, e
        assert load(workshop, e)["devlake_spoke_queue"] is True, e
        assert load(generic, e)["argo_rollouts"] is True, e
    assert load(generic, "control-plane")["devlake"] is True
