"""Hermetic tests for the dora-record-deployment WorkflowTemplate (devlake chart).

The script is taken from the RENDERED WorkflowTemplate (helm template), so the tests
run exactly what Argo runs. It runs with bash and the real jq; `kubectl` is a fake
that serves the dora-app-<namespace> ConfigMaps from a JSON file, and `curl` is a fake
DevLake that answers the connection lookup and records each POST. No cluster, no
network.

Run:  python -m pytest workshop/scripts/tests/test_dora_record_deployment.py -q
"""
import json
import os
import re
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "devlake")
CICD_RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                        "cicd-pipeline", "cicd-pipeline.yaml")

if not (shutil.which("helm") and shutil.which("jq")):
    pytest.skip("helm and jq are required", allow_module_level=True)

UID = "0f8fad5b-d9cb-469f-a165-70867728950e"
SHA = "a" * 40
REPO_ECR = "111122223333.dkr.ecr.us-west-2.amazonaws.com/peeks/rust"
APP_CM = {"connectionName": "rust_webhook",
          "repoUrl": "https://gitlab.example.com/user1/rust.git",
          "imageRepository": REPO_ECR}

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# kubectl get configmap <name> -n <ns> -o json
name="$3"
if [ -n "${FAKE_KUBECTL_FAIL:-}" ]; then echo "Unable to connect to the server" >&2; exit 1; fi
python3 - "$name" <<'EOF'
import json, os, sys
cms = json.load(open(os.environ["FAKE_CMS"]))
name = sys.argv[1]
if name not in cms:
    sys.stderr.write('Error from server (NotFound): configmaps "%s" not found\n' % name)
    sys.exit(1)
print(json.dumps({"data": cms[name]}))
EOF
"""

FAKE_CURL = r"""#!/usr/bin/env bash
out=""; method=GET; data=""; url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -w) shift ;;
    -X) method="$2"; shift ;;
    -H) shift ;;
    --data) data="$2"; shift ;;
    -sS) ;;
    *) url="$1" ;;
  esac
  shift
done
echo "$method $url" >> "$FAKE_CURL_LOG"
if [ "$method" = POST ]; then
  printf '%s' "$data" > "$FAKE_POSTED"
  : > "$out"; printf '%s' "${FAKE_POST_CODE:-200}"
else
  echo '{}' > "$out"; printf '%s' "${FAKE_CONN_CODE:-200}"
fi
"""


HUB_ACCOUNT = "111111111111"


def _dora_chart(tmp):
    """A copy of the devlake chart with only its own dora-* templates and values, no
    upstream DevLake subchart (which needs its own secrets to render)."""
    root = tmp / "devlake"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: devlake\nversion: 0.1.0\n")
    shutil.copy(os.path.join(CHART, "values.yaml"), root / "values.yaml")
    with open(root / "values.yaml", "a") as v:  # set by the devlake registry entry
        v.write(f"\nawsAccountId: \"{HUB_ACCOUNT}\"\n")
    for f in os.listdir(os.path.join(CHART, "templates")):
        if f.startswith("dora-"):
            shutil.copy(os.path.join(CHART, "templates", f), root / "templates" / f)
    return str(root)


def _template(chart, *args):
    return subprocess.run(["helm", "template", "t", chart, *args],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def chart(tmp_path_factory):
    return _dora_chart(tmp_path_factory.mktemp("chart"))


@pytest.fixture(scope="module")
def rendered(chart):
    docs = [d for d in yaml.safe_load_all(_template(chart, "--show-only", "templates/dora-record-deployment-workflowtemplate.yaml")) if d]
    return {d["kind"]: d for d in docs if d["kind"] in ("WorkflowTemplate", "Role")}


@pytest.fixture(scope="module")
def script(rendered):
    return rendered["WorkflowTemplate"]["spec"]["templates"][0]["script"]["source"]


def event(**over):
    e = {"result": "SUCCESS", "rollout": "rust", "uid": UID, "namespace": "team-rust",
         "images": ["public.ecr.aws/docker/library/busybox:1.36", f"{REPO_ECR}:{SHA}"],
         "revision": "3", "podHash": "5d8f6c", "finishedAt": "2026-11-30T12:00:00Z"}
    e.update(over)
    return e


def run(tmp_path, script, body, env="PRODUCTION", dry_run="false", cms=None, **fake):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, src in (("kubectl", FAKE_KUBECTL), ("curl", FAKE_CURL)):
        (bindir / name).write_text(src)
        (bindir / name).chmod(0o755)
    (tmp_path / "cms.json").write_text(json.dumps({"dora-app-team-rust": APP_CM} if cms is None else cms))
    posted = tmp_path / "posted.json"
    log = tmp_path / "curl.log"
    log.write_text("")
    environ = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path),
               "BODY": body if isinstance(body, str) else json.dumps(body),
               "ENVIRONMENT": env, "DRY_RUN": dry_run, "NAMESPACE": "devlake",
               "LAKE_URL": "http://lake:8080", "FAKE_CMS": str(tmp_path / "cms.json"),
               "FAKE_POSTED": str(posted), "FAKE_CURL_LOG": str(log)}
    environ.update({k.upper(): v for k, v in fake.items()})
    r = subprocess.run(["bash", "-c", script], env=environ, capture_output=True, text=True)
    return r, (json.loads(posted.read_text()) if posted.exists() else None), log.read_text().splitlines()


# ── the record ─────────────────────────────────────────────────────────────────

def test_records_the_app_image_commit_even_when_a_sidecar_comes_first(tmp_path, script):
    r, posted, calls = run(tmp_path, script, event())
    assert r.returncode == 0, r.stderr
    assert calls == ["GET http://lake:8080/plugins/webhook/connections/by-name/rust_webhook",
                     "POST http://lake:8080/plugins/webhook/connections/by-name/rust_webhook/deployments"]
    assert posted["id"] == f"{UID}-3-success"
    assert posted["environment"] == "PRODUCTION" and posted["result"] == "SUCCESS"
    assert posted["startedDate"] == posted["finishedDate"] == "2026-11-30T12:00:00Z"
    (c,) = posted["deploymentCommits"]
    assert c["commitSha"] == SHA and c["repoUrl"] == APP_CM["repoUrl"] and c["result"] == "SUCCESS"


def test_failure_gets_its_own_id(tmp_path, script):
    r, posted, _ = run(tmp_path, script, event(result="FAILURE"), env="DEVELOPMENT")
    assert r.returncode == 0, r.stderr
    assert posted["id"] == f"{UID}-3-failure" and posted["environment"] == "DEVELOPMENT"


def test_dry_run_prints_the_payload_and_never_posts(tmp_path, script):
    r, posted, calls = run(tmp_path, script, event(), dry_run="true")
    assert r.returncode == 0, r.stderr
    assert posted is None and not [c for c in calls if c.startswith("POST")]
    assert json.loads(r.stdout)["id"] == f"{UID}-3-success"


# ── skipped on purpose (exit 0, nothing posted, no retry) ─────────────────────────

@pytest.mark.parametrize("over", [
    {"namespace": "Team_Rust"},
    {"namespace": "a" * 64},
    {"result": "ABORTED"},
    {"finishedAt": "yesterday"},
    {"revision": "0"},
    {"revision": "3; rm -rf /"},
    {"uid": "not-a-uid"},
    {"rollout": "../etc"},
    {"images": [f"{REPO_ECR}:latest"]},                                   # not a commit SHA
    {"images": ["public.ecr.aws/docker/library/httpd:alpine"]},           # prod placeholder
    {"images": [f"111122223333.dkr.ecr.us-west-2.amazonaws.com/peeks/other:{SHA}"]},  # other app
    {"images": f"{REPO_ECR}:{SHA}"},                                      # not a list
])
def test_invalid_or_foreign_events_are_skipped(tmp_path, script, over):
    r, posted, calls = run(tmp_path, script, event(**over))
    assert r.returncode == 0, r.stderr
    assert "skip:" in r.stderr and posted is None
    assert not [c for c in calls if c.startswith("POST")]


def test_body_that_is_not_json_is_skipped(tmp_path, script):
    r, posted, _ = run(tmp_path, script, "$(touch /tmp/pwned) not json")
    assert r.returncode == 0 and "skip:" in r.stderr and posted is None


def test_namespace_without_a_dora_app_configmap_is_skipped(tmp_path, script):
    r, posted, calls = run(tmp_path, script, event(namespace="kube-system"))
    assert r.returncode == 0 and "not a pipeline namespace" in r.stderr
    assert posted is None and calls == []


def test_missing_devlake_connection_is_skipped(tmp_path, script):
    r, posted, _ = run(tmp_path, script, event(), fake_conn_code="404")
    assert r.returncode == 0 and "no DevLake connection rust_webhook" in r.stderr and posted is None


# ── failures worth retrying (non-zero) ──────────────────────────────────────────

@pytest.mark.parametrize("fake,msg", [
    ({"fake_kubectl_fail": "1"}, "reading ConfigMap"),
    ({"fake_conn_code": "503"}, "HTTP 503"),
    ({"fake_post_code": "500"}, "HTTP 500"),
])
def test_unavailable_kubernetes_or_devlake_fails_for_retry(tmp_path, script, fake, msg):
    r, _, _ = run(tmp_path, script, event(), **fake)
    assert r.returncode != 0 and msg in r.stderr


def test_incomplete_configmap_fails(tmp_path, script):
    r, posted, _ = run(tmp_path, script, event(), cms={"dora-app-team-rust": {"connectionName": "rust_webhook"}})
    assert r.returncode != 0 and "lacks" in r.stderr and posted is None


def test_bad_environment_parameter_fails(tmp_path, script):
    r, posted, _ = run(tmp_path, script, event(), env="prod")
    assert r.returncode != 0 and "invalid environment" in r.stderr and posted is None


# ── the template around the script ───────────────────────────────────────────────

def test_template_retries_counts_failures_and_posts_by_default(rendered):
    wt = rendered["WorkflowTemplate"]["spec"]
    params = {p["name"]: p.get("value") for p in wt["arguments"]["parameters"]}
    assert params["dryRun"] == "false"   # no dry-run phase: records are posted
    rs = wt["templates"][0]["retryStrategy"]
    assert rs["limit"] == 6 and rs["retryPolicy"] == "Always"
    (m,) = wt["metrics"]["prometheus"]
    assert m["name"] == "dora_record_deployment_failed_total" and m["when"] == "{{status}} == Failed"
    env = {e["name"]: e["value"] for e in wt["templates"][0]["script"]["env"]}
    assert env["BODY"] == "{{workflow.parameters.body}}"      # passed as data, never inlined
    assert "{{workflow.parameters" not in wt["templates"][0]["script"]["source"]


def test_role_only_reads_configmaps_and_reports_results(rendered):
    rules = rendered["Role"]["rules"]
    assert {(tuple(r["resources"]), tuple(r["verbs"])) for r in rules} == {
        (("configmaps",), ("get",)), (("workflowtaskresults",), ("create", "patch"))}


def test_eventbus_and_sensor_identity_are_named_for_deployment_tracking(chart):
    docs = [d for d in yaml.safe_load_all(_template(chart)) if d]
    names = {(d["kind"], d["metadata"]["name"]) for d in docs}
    assert ("EventBus", "dora-deployment-events") in names
    assert ("ServiceAccount", "dora-deployment-sensor") in names
    assert not [n for k, n in names if n == "default"]
    pdb = next(d for d in docs if d["kind"] == "PodDisruptionBudget")
    assert pdb["spec"]["selector"]["matchLabels"]["eventbus-name"] == "dora-deployment-events"
    assert all(d["metadata"]["labels"]["app.kubernetes.io/part-of"] == "devlake" for d in docs)


def test_sensor_may_submit_workflows_and_read_only_its_template(chart):
    # argo submit reads the referenced WorkflowTemplate, and the trigger lists Workflows after
    # submitting; both failed with PermissionDenied on a cluster without these rules.
    docs = [d for d in yaml.safe_load_all(_template(chart)) if d]
    role = next(d for d in docs if d["kind"] == "Role" and d["metadata"]["name"] == "dora-deployment-sensor")
    rules = {(tuple(r["resources"]), tuple(r["verbs"]), tuple(r.get("resourceNames", ()))) for r in role["rules"]}
    assert rules == {(("workflows",), ("create", "list"), ()),
                     (("workflowtemplates",), ("get",), ("dora-record-deployment",))}


def test_hub_account_is_published_for_the_spoke_queues(chart):
    docs = [d for d in yaml.safe_load_all(_template(chart)) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "dora-deployment-tracking-hub")
    assert cm["metadata"]["namespace"] == "devlake" and cm["data"] == {"hubAccountId": HUB_ACCOUNT}


def test_empty_hub_account_fails_the_render(chart):
    r = subprocess.run(["helm", "template", "t", chart, "--set", "awsAccountId="], capture_output=True, text=True)
    assert r.returncode != 0 and "awsAccountId is empty" in r.stderr


def test_dora_can_be_disabled(chart):
    out = _template(chart, "--set", "doraDeploymentTracking.enabled=false")
    assert "dora-record-deployment" not in out and "kind: EventBus" not in out


# ── the producer: cicd-pipeline writes what the script reads ─────────────────────

def _rgd_resource(rid):
    rgd = yaml.safe_load(open(CICD_RGD))
    return next(r for r in rgd["spec"]["resources"] if r["id"] == rid)


def test_cicd_pipeline_writes_the_configmap_the_script_reads(script, chart):
    cm = _rgd_resource("doraappconfig")["template"]
    # Same name the script looks up, in the namespace the devlake chart runs in.
    assert cm["metadata"]["name"] == "dora-app-${schema.spec.namespace}"
    assert 'kubectl get configmap "dora-app-$APP_NS" -n "$NAMESPACE"' in script
    assert cm["metadata"]["namespace"] == yaml.safe_load(open(os.path.join(CHART, "values.yaml")))["namespace"]
    # Exactly the keys the script reads.
    assert set(cm["data"]) == set(re.findall(r"\.data\.([A-Za-z]+) // empty", script))
    # Cross-namespace: no ownerReference (not allowed), so kro owns its lifecycle.
    assert "ownerReferences" not in cm["metadata"]


def test_configmap_points_at_the_repo_and_connection_the_pipeline_uses():
    data = _rgd_resource("doraappconfig")["template"]["data"]
    rgd = open(CICD_RGD).read()
    # repoUrl is the URL the cicd workflow clones (its git-url parameter).
    assert "value: '" + data["repoUrl"] + "'" in rgd
    # connectionName is the webhook connection the DORA setup creates for the app.
    assert data["connectionName"] == "${schema.spec.application.name}_webhook"
    assert 'webhookName="$projectName"_webhook' in rgd
    assert data["imageRepository"] == "${ecrmainrepo.status.repositoryURI}"
