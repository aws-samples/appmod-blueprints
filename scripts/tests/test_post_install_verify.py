"""Unit tests for ``scripts/post_install_verify.py``.

Hermetic: no AWS, no cluster, no network beyond a loopback HTTP server. The command
runner, HTTP fetcher and DNS resolver are injected fakes. Besides the per-check logic,
two contracts are asserted:

  * read-only: every command the verifier issues is ``aws eks describe-cluster``,
    ``aws eks update-kubeconfig --kubeconfig <private tmp file>``, ``kubectl get`` or
    ``kubectl logs``;
  * no secret value (cluster-secret ``data``, credential-like annotations) ever appears
    in the rendered output or the JSON results.

Run:  python -m pytest scripts/tests/test_post_install_verify.py -q
"""

import http.server
import json
import threading
import time

import pytest

import post_install_verify as piv

SECRET = "s3cr3t-v4lue-never-printed"
NOW = time.time()


def ts(seconds_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - seconds_ago))


# ---------------------------------------------------------------------------------------
# config / inputs
# ---------------------------------------------------------------------------------------


def test_inputs_require_hub_and_region():
    with pytest.raises(ValueError):
        piv.inputs_from_config({"aws": {"region": "r1"}}, env={})
    with pytest.raises(ValueError):
        piv.inputs_from_config({"hub": {"clusterName": "h"}}, env={})


@pytest.mark.parametrize("override,env,expected", [
    ("cli", {"AWS_PROFILE": "envp"}, "cli"),
    (None, {"AWS_PROFILE": "envp"}, None),    # the AWS CLI picks AWS_PROFILE up itself
    (None, {}, "cfgp"),
])
def test_profile_precedence(override, env, expected):
    cfg = {"hub": {"clusterName": "h"}, "aws": {"region": "r1", "profile": "cfgp"}}
    assert piv.inputs_from_config(cfg, override, env=env).profile == expected


def test_load_config_reads_yaml(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("hub:\n  clusterName: h\naws:\n  region: r1\ndomain: d.example.test\n")
    inp = piv.inputs_from_config(piv.load_config(str(p)), env={})
    assert (inp.hub, inp.region, inp.domain) == ("h", "r1", "d.example.test")


def test_main_config_error_exits_2(tmp_path, capsys):
    assert piv.main(["--config", str(tmp_path / "missing.yaml")]) == 2


# ---------------------------------------------------------------------------------------
# cluster secrets
# ---------------------------------------------------------------------------------------


def secret_item(name, labels=None, ann=None):
    return {"metadata": {"name": name, "labels": labels or {}, "annotations": ann or {}},
            "data": {"config": SECRET}}


HUB_ANN = {
    "aws_cluster_name": "h", "aws_region": "r1", "aws_account_id": "000000000000",
    "resource_prefix": "p", "addonsRepoURL": "https://git.test/a.git", "addonsRepoRevision": "main",
    "ingress_domain_name": "d.test", "aws_grafana_url": "g-1.grafana.test",
    "aws_argocd_url": "argocd-1.caps.test", "git_token": SECRET,
}


def hub_secret(**overrides):
    ann = dict(HUB_ANN, **overrides)
    return piv.parse_cluster_secrets({"items": [secret_item("h", {"fleet_member": "control-plane"}, ann)]})[0]


def test_parse_drops_data_and_splits_hub_spokes():
    doc = {"items": [secret_item("h", {"fleet_member": "control-plane"}, {"aws_cluster_name": "h"}),
                     secret_item("s1", {"fleet_member": "spoke"}, {"aws_cluster_name": "s1-eks", "aws_region": "r2"}),
                     secret_item("in-cluster")]}
    secrets = piv.parse_cluster_secrets(doc)
    assert all("data" not in d for d in doc["items"])
    hub, spokes = piv.split_hub_spokes(secrets, "h")
    assert hub.name == "h"
    assert [(s.cluster_name, s.region) for s in spokes] == [("s1-eks", "r2")]


def test_parse_drops_only_kubectl_prefixed_annotations():
    ann = {"kubectl.kubernetes.io/last-applied-configuration": "{}",
           "x.kubectl.kubernetes.io/keep": "1",
           "kubectl.kubernetes.io": "keep-unprefixed",
           "aws_cluster_name": "h"}
    sec = piv.parse_cluster_secrets({"items": [secret_item("h", {}, ann)]})[0]
    assert sorted(sec.annotations) == ["aws_cluster_name", "kubectl.kubernetes.io", "x.kubectl.kubernetes.io/keep"]


def test_secret_values_clean_hub_passes():
    inp = piv.Inputs("h", "r1", None, "d.test", "p", False)
    r = piv.check_secret_values(hub_secret(), True, inp)
    assert r.status == piv.PASS, r.details


@pytest.mark.parametrize("key,value,needle", [
    ("aws_grafana_url", "d.test/grafana", "aws_grafana_url"),           # managed service routed via ingress
    ("aws_argocd_url", "https://argocd-1.caps.test/argocd", "aws_argocd_url"),
    ("ingress_domain_name", "REPLACE_WITH_RESERVED_DOMAIN", "ingress_domain_name"),
    ("aws_region", "<region>", "aws_region"),
    ("addonsRepoRevision", "", "addonsRepoRevision: missing"),
    ("nat_egress_cidrs", "NAT_LOOKUP_FAILED", "nat_egress_cidrs"),
    ("resource_prefix", "other", "resource_prefix: differs"),
])
def test_secret_values_findings(key, value, needle):
    inp = piv.Inputs("h", "r1", None, "d.test", "p", False)
    r = piv.check_secret_values(hub_secret(**{key: value}), True, inp)
    assert r.status == piv.FAIL
    assert any(needle in d for d in r.details), r.details
    if value:
        assert all(value not in d for d in r.details)   # key names only, never the value


def test_secret_values_never_print_a_credential_placeholder():
    r = piv.check_secret_values(hub_secret(git_token="CHANGEME-" + SECRET), True, None)
    assert r.status == piv.FAIL
    assert SECRET not in json.dumps(r.__dict__)


def test_spoke_secret_needs_only_spoke_keys():
    s = piv.parse_cluster_secrets({"items": [secret_item("s", {}, {"aws_cluster_name": "s", "aws_region": "r",
                                                                    "amp_endpoint_url": ""})]})[0]
    assert piv.check_secret_values(s, False, None).status == piv.PASS


# ---------------------------------------------------------------------------------------
# ArgoCD / Crossplane / kro
# ---------------------------------------------------------------------------------------


def app(name, sync, health, dest="h"):
    return {"metadata": {"name": name, "namespace": "argocd"}, "spec": {"destination": {"name": dest}},
            "status": {"sync": {"status": sync}, "health": {"status": health}}}


def test_bad_applications_lists_each_problem():
    doc = {"items": [app("ok", "Synced", "Healthy"), app("deg", "Synced", "Degraded"),
                     app("miss", "OutOfSync", "Missing", "s1"), {"metadata": {"name": "new"}}]}
    bad = piv.bad_applications(doc)
    assert len(bad) == 3
    assert any("deg" in b and "health=Degraded" in b for b in bad)
    assert any("miss" in b and "sync=OutOfSync" in b and "dest=s1" in b for b in bad)
    assert any("new" in b and "Unknown" in b for b in bad)


def test_appset_errors_only_true_error_conditions():
    doc = {"items": [
        {"metadata": {"name": "a"}, "status": {"conditions": [{"type": "ErrorOccurred", "status": "True", "message": "boom"}]}},
        {"metadata": {"name": "b"}, "status": {"conditions": [{"type": "ErrorOccurred", "status": "False"}]}},
        {"metadata": {"name": "c"}},
    ]}
    assert piv.appset_errors(doc) == ["a: boom"]


def pkg(name, installed="True", healthy="True"):
    return {"metadata": {"name": name}, "status": {"conditions": [
        {"type": "Installed", "status": installed}, {"type": "Healthy", "status": healthy}]}}


def test_unhealthy_packages_and_rgds():
    assert piv.unhealthy_packages({"items": [pkg("ok"), pkg("bad", healthy="False")]}, "provider") == \
        ["provider/bad Installed=True Healthy=False"]
    assert piv.inactive_rgds({"items": [{"metadata": {"name": "x"}, "status": {"state": "Active"}},
                                        {"metadata": {"name": "y"}, "status": {"state": "Inactive"}}]}) == \
        ["rgd/y state=Inactive"]


# ---------------------------------------------------------------------------------------
# pods / workloads
# ---------------------------------------------------------------------------------------


def pod(name, phase="Running", waiting=None, age=60, owner=None, reason=None, sched=None, init=False):
    cs = [{"name": "c", "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}}}]
    st = {"phase": phase}
    st["initContainerStatuses" if init else "containerStatuses"] = cs
    if reason:
        st["reason"] = reason
    if sched:
        st["conditions"] = [{"type": "PodScheduled", "status": sched}]
    md = {"name": name, "namespace": "ns", "creationTimestamp": ts(age)}
    if owner:
        md["ownerReferences"] = [{"kind": owner}]
    return {"metadata": md, "status": st}


def test_failing_pods_classification():
    doc = {"items": [
        pod("ok"),
        pod("crash", waiting="CrashLoopBackOff"),
        pod("pull", phase="Pending", waiting="ImagePullBackOff"),
        pod("initpull", phase="Pending", waiting="ErrImagePull", init=True),
        pod("young-pending", phase="Pending", age=60),
        pod("old-pending", phase="Pending", age=3600, sched="False"),
        pod("job-failed", phase="Failed", owner="Job"),
        pod("wf-failed", phase="Failed", owner="Workflow"),
        pod("spark-failed", phase="Failed", owner="SparkApplication"),
        pod("rs-failed", phase="Failed", owner="ReplicaSet"),
        pod("sts-failed", phase="Failed", owner="StatefulSet"),
        pod("evicted", phase="Failed", owner="ReplicaSet", reason="Evicted"),
        pod("bare-failed", phase="Failed"),
        pod("done", phase="Succeeded"),
        pod("creating", waiting="ContainerCreating"),
    ]}
    got = {(p, why) for _, p, _, why in piv.failing_pods(doc, now=NOW, pending_grace=900)}
    assert got == {("crash", "CrashLoopBackOff"), ("pull", "ImagePullBackOff"), ("initpull", "ErrImagePull"),
                   ("old-pending", "Pending > 15m (unschedulable)"), ("bare-failed", "phase=Failed (no reason)"),
                   ("rs-failed", "phase=Failed (no reason)"), ("sts-failed", "phase=Failed (no reason)")}


def test_unready_workloads():
    doc = {"items": [
        {"kind": "Deployment", "metadata": {"name": "ok", "namespace": "n"}, "spec": {"replicas": 2}, "status": {"readyReplicas": 2}},
        {"kind": "Deployment", "metadata": {"name": "half", "namespace": "n"}, "spec": {"replicas": 2}, "status": {"readyReplicas": 1}},
        {"kind": "Deployment", "metadata": {"name": "zero", "namespace": "n"}, "spec": {"replicas": 0}, "status": {}},
        {"kind": "StatefulSet", "metadata": {"name": "sts", "namespace": "n"}, "spec": {"replicas": 1}, "status": {}},
        {"kind": "DaemonSet", "metadata": {"name": "ds", "namespace": "n"}, "status": {"desiredNumberScheduled": 3, "numberReady": 2}},
    ]}
    assert piv.unready_workloads(doc) == ["daemonset/n/ds ready 2/3", "deployment/n/half ready 1/2",
                                          "statefulset/n/sts ready 0/1"]


def test_crashloop_exec_format_error_is_flagged():
    calls = []

    def run(argv):
        calls.append(argv)
        if "logs" in argv:
            return 0, "standard_init_linux.go:228: exec user process caused: exec format error\n", ""
        if argv[-4:-2] == ["get", "pods"] or "pods" in argv:
            return 0, json.dumps({"items": [pod("crash", waiting="CrashLoopBackOff")]}), ""
        return 1, "", "error: the server doesn't have a resource type \"x\""

    c = piv.Cluster("c1", "r", "/tmp/kc", None, run)
    res = {r.check: r for r in piv.cluster_checks(c)}
    assert res["pods.failing"].status == piv.FAIL
    assert "exec format error" in res["pods.failing"].details[0]
    assert res["crossplane.packages"].status == piv.SKIP
    assert res["kro.rgds"].status == piv.SKIP


# ---------------------------------------------------------------------------------------
# ingress / endpoints
# ---------------------------------------------------------------------------------------


def ingress(ns, name, rules, lb=None):
    return {"metadata": {"namespace": ns, "name": name},
            "spec": {"rules": [{**({"host": h} if h else {}),
                                "http": {"paths": [{"path": p, "backend": {"service": {"name": s}}} for p, s in paths]}}
                               for h, paths in rules]},
            "status": {"loadBalancer": {"ingress": [{"hostname": lb}] if lb else []}}}


INGRESSES = {"items": [
    ingress("argo", "argo-workflows", [("", [("/argo-workflows", "argo-server")])], "lb-public.test"),
    ingress("backstage", "backstage", [("d.test", [("/backstage", "backstage")])], "lb-public.test"),
    ingress("jupyterhub", "jupyterhub", [("", [("/jupyterhub", "proxy-public")])], "lb-public.test"),
    ingress("keycloak", "keycloak", [("", [("/keycloak", "keycloak")])], "lb-public.test"),
    ingress("agentgateway-system", "agentgateway", [("d.test", [("/sse", "agentgateway-ingress"),
                                                                 ("/.well-known/oauth-protected-resource", "agentgateway-ingress")])], "lb-public.test"),
    ingress("agentgateway-system", "agentgateway-agents", [("agents.d.test", [("/", "agentgateway-ingress")])], "lb-public.test"),
    ingress("misc", "thing", [("", [("/thing", "thing-svc")])], "lb-public.test"),
]}


def test_endpoint_targets_and_agentgateway_targets():
    paths = piv.ingress_paths(INGRESSES)
    known, unknown = piv.endpoint_targets(paths, "d.test")
    assert {a: [h for h, _ in v] for a, v in known.items()} == {
        "argo-workflows": ["d.test/argo-workflows"], "backstage": ["d.test/backstage"],
        "jupyterhub": ["d.test/jupyterhub"], "keycloak": ["d.test/keycloak"]}
    assert [u.service for u in unknown] == ["thing-svc"]
    assert piv.agentgateway_targets(paths, "d.test") == ["agents.d.test/mcp", "d.test/sse"]


@pytest.mark.parametrize("app,status,chain,body,ok", [
    ("argo-workflows", 200, ["u"], "<html><title>Argo</title>", True),
    ("argo-workflows", 200, ["u"], "<title>404: This page could not be found.</title>", False),
    ("kargo", 404, ["u"], "<title>Kargo</title>", False),
    ("langfuse", 502, ["u"], "langfuse", False),
    ("jupyterhub", 200, ["https://d/jupyterhub",
                         "https://d/keycloak/realms/r/protocol/openid-connect/auth?response_type=code&client_id=jupyterhub"],
     "<title>Sign in</title>", True),
    ("jupyterhub", 200, ["https://d/jupyterhub/hub/login"], "<title>JupyterHub</title>", True),
    # empty authorize_url: oauth_login redirects to itself, never reaching the IdP
    ("jupyterhub", 0, ["https://d/jupyterhub/hub/oauth_login?response_type=code&client_id=jupyterhub"], "", False),
])
def test_content_matches(app, status, chain, body, ok):
    assert piv.content_matches(piv.APPS[app], status, chain, body) is ok


def fake_fetch(table):
    def fetch(url, timeout=15.0, follow=True, **_):
        for prefix, resp in table.items():
            if url.startswith(prefix):
                return resp
        return piv.HttpResponse(404, [url], "<title>404</title>")
    return fetch


def test_endpoint_checks_enabled_without_ingress_fails_disabled_skips():
    sec = piv.parse_cluster_secrets({"items": [secret_item("h", {"fleet_member": "control-plane",
                                                                   "enable_kargo": "true", "enable_backstage": "true"},
                                                                  dict(HUB_ANN))]})[0]
    fetch = fake_fetch({
        "https://d.test/backstage": piv.HttpResponse(200, ["https://d.test/backstage"], "<title>Backstage</title>"),
        "https://d.test/argo-workflows": piv.HttpResponse(200, ["x"], "<title>404: This page could not be found.</title>"),
        "https://d.test/jupyterhub": piv.HttpResponse(0, ["x"], "", "redirect loop at /jupyterhub/hub/oauth_login"),
        "https://d.test/keycloak": piv.HttpResponse(200, ["x"], "Keycloak"),
        "https://g-1.grafana.test": piv.HttpResponse(200, ["x"], "<title>Amazon Managed Grafana</title>"),
        "https://argocd-1.caps.test": piv.HttpResponse(200, ["x"], "<title>Argo CD</title>"),
    })
    res = {r.check: r for r in piv.endpoint_checks(sec, piv.ingress_paths(INGRESSES), "d.test", fetch)}
    assert res["endpoint.backstage"].status == piv.PASS
    assert res["endpoint.argo-workflows"].status == piv.FAIL          # 200 but wrong content
    assert res["endpoint.jupyterhub"].status == piv.FAIL
    assert "redirect loop" in res["endpoint.jupyterhub"].details[0]
    assert res["endpoint.kargo"].status == piv.FAIL                   # enabled, no ingress
    assert res["endpoint.langfuse"].status == piv.SKIP                # not enabled, no ingress
    assert res["endpoint.unclassified"].status == piv.SKIP
    assert res["endpoint.grafana"].status == piv.PASS
    assert res["endpoint.argocd"].status == piv.PASS


def kc_doc(issuer):
    return json.dumps({"issuer": issuer, "authorization_endpoint": issuer + "/auth",
                       "token_endpoint": issuer + "/token", "jwks_uri": issuer + "/certs"})


@pytest.mark.parametrize("doc_issuer,keys,status", [
    ("https://d.test/keycloak/realms/platform", [{"kid": "1"}], piv.PASS),
    ("https://other.test/keycloak/realms/platform", [{"kid": "1"}], piv.FAIL),
    ("https://d.test/keycloak/realms/platform", [], piv.FAIL),
])
def test_keycloak_check(doc_issuer, keys, status):
    sec = hub_secret()
    sec.labels["enable_keycloak"] = "true"
    iss = "https://d.test/keycloak/realms/platform"
    fetch = fake_fetch({
        iss + "/.well-known": piv.HttpResponse(200, ["x"], kc_doc(doc_issuer)),
        doc_issuer + "/certs": piv.HttpResponse(200, ["x"], json.dumps({"keys": keys})),
    })
    r = piv.keycloak_check(sec, [sec], piv.ingress_paths(INGRESSES), "d.test", "platform", fetch)
    assert r.status == status, r.reason


def test_keycloak_issuer_prefers_annotation():
    s = piv.parse_cluster_secrets({"items": [secret_item("s", {}, {"oidc_issuer_url": "https://x.test/kc/realms/r/"})]})
    assert piv.expected_issuer(s, [], "d.test", "platform") == "https://x.test/kc/realms/r"
    assert piv.expected_issuer([], piv.ingress_paths(INGRESSES), "d.test", "platform") == \
        "https://d.test/keycloak/realms/platform"


def test_keycloak_skip_when_disabled():
    sec = hub_secret()
    assert piv.keycloak_check(sec, [sec], [], "d.test", "platform", fake_fetch({})).status == piv.SKIP


@pytest.mark.parametrize("code,status", [(401, piv.PASS), (404, piv.PASS), (200, piv.FAIL), (403, piv.FAIL),
                                         (500, piv.FAIL), (0, piv.FAIL)])
def test_agentgateway_check(code, status):
    sec = hub_secret()
    sec.labels["enable_agent_gateway"] = "true"
    fetch = fake_fetch({"https://": piv.HttpResponse(code, ["x"], "")})
    assert piv.agentgateway_check(sec, piv.ingress_paths(INGRESSES), "d.test", fetch).status == status


def test_agentgateway_check_mixed_401_404_passes_and_one_200_fails():
    # Without mcpBackend.targets the gateway answers 404 on /mcp and /sse while other
    # paths still answer 401; a single endpoint reachable without a token must fail.
    sec = hub_secret()
    sec.labels["enable_agent_gateway"] = "true"
    paths = piv.ingress_paths(INGRESSES)
    mixed = fake_fetch({"https://agents.d.test/mcp": piv.HttpResponse(404, ["x"], ""),
                        "https://d.test/sse": piv.HttpResponse(401, ["x"], "")})
    assert piv.agentgateway_check(sec, paths, "d.test", mixed).status == piv.PASS
    open_one = fake_fetch({"https://agents.d.test/mcp": piv.HttpResponse(404, ["x"], ""),
                           "https://d.test/sse": piv.HttpResponse(200, ["x"], "")})
    r = piv.agentgateway_check(sec, paths, "d.test", open_one)
    assert r.status == piv.FAIL and "1 of 2" in r.reason


def test_agentgateway_skip_when_disabled_fail_when_enabled_without_ingress():
    sec = hub_secret()
    assert piv.agentgateway_check(sec, [], "d.test", fake_fetch({})).status == piv.SKIP
    sec.labels["enable_agent_gateway"] = "true"
    assert piv.agentgateway_check(sec, [], "d.test", fake_fetch({})).status == piv.FAIL


def test_external_dns_check():
    sec = hub_secret()
    sec.labels["enable_external_dns"] = "true"
    paths = piv.ingress_paths(INGRESSES)
    good = {"d.test": ["1.1.1.1"], "agents.d.test": ["1.1.1.1"], "lb-public.test": ["1.1.1.1", "2.2.2.2"]}
    assert piv.external_dns_check(sec, paths, "d.test", lambda h: good.get(h, [])).status == piv.PASS
    stale = dict(good, **{"agents.d.test": ["9.9.9.9"]})
    r = piv.external_dns_check(sec, paths, "d.test", lambda h: stale.get(h, []))
    assert r.status == piv.FAIL and any("agents.d.test" in d for d in r.details)
    missing = {"d.test": ["1.1.1.1"], "lb-public.test": ["1.1.1.1"]}
    assert piv.external_dns_check(sec, paths, "d.test", lambda h: missing.get(h, [])).status == piv.FAIL
    assert piv.external_dns_check(sec, paths, "abc.cloudfront.net", lambda h: []).status == piv.SKIP
    assert piv.external_dns_check(sec, paths, "", lambda h: []).status == piv.SKIP
    internal = piv.ingress_paths({"items": [ingress("k", "k", [("", [("/keycloak", "keycloak")])], "internal-x.test")]})
    assert piv.external_dns_check(sec, internal, "d.test", lambda h: ["3.3.3.3"] if h == "d.test" else []).status == piv.PASS
    sec.labels["enable_external_dns"] = "false"
    assert piv.external_dns_check(sec, paths, "d.test", lambda h: []).status == piv.SKIP


# ---------------------------------------------------------------------------------------
# http_get against a loopback server
# ---------------------------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    n = 0

    def do_GET(self):  # noqa: N802
        _Handler.n += 1
        if self.path.startswith("/loop"):
            self.send_response(302)
            self.send_header("Location", f"?state={_Handler.n}")   # empty authorize_url pattern
            self.end_headers()
        elif self.path == "/go":
            self.send_response(302)
            self.send_header("Location", "/app")
            self.end_headers()
        else:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<title>App</title>")

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_http_get_follows_and_records_chain(server):
    r = piv.http_get(server + "/go")
    assert r.status == 200 and r.chain[-1].endswith("/app") and "App" in r.body


def test_http_get_detects_self_redirect_loop(server):
    r = piv.http_get(server + "/loop")
    assert r.error and "redirect loop at /loop" in r.error


def test_http_get_no_follow_returns_redirect(server):
    assert piv.http_get(server + "/go", follow=False).status == 302


# ---------------------------------------------------------------------------------------
# end to end with a fake runner: read-only + no secret leak + exit code
# ---------------------------------------------------------------------------------------


NETPOL_CM_ON = {"metadata": {"name": "amazon-vpc-cni", "namespace": "kube-system"},
                "data": {"enable-network-policy-controller": "true"}}


def fake_env(app_health="Healthy"):
    secrets = {"items": [
        secret_item("h", {"fleet_member": "control-plane", "enable_keycloak": "true",
                          "enable_agent_gateway": "true", "enable_backstage": "true"}, dict(HUB_ANN)),
        secret_item("s1", {"fleet_member": "spoke"}, {"aws_cluster_name": "s1", "aws_region": "r1",
                                                      "git_token": SECRET}),
    ]}
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "aws":
            if "describe-cluster" in argv:
                return 0, json.dumps(["ACTIVE", "1.37"]), ""
            if "update-kubeconfig" in argv:
                return 0, "", ""
        if argv[0] == "kubectl":
            res = argv[argv.index("get") + 1] if "get" in argv else None
            if res == "secrets":
                return 0, json.dumps(secrets), ""
            if res == "applications.argoproj.io":
                return 0, json.dumps({"items": [app("a", "Synced", app_health)]}), ""
            if res == "ingresses.networking.k8s.io":
                return 0, json.dumps(INGRESSES), ""
            if res == "configmap":
                # every fake cluster honours the NetworkPolicy contract (#1239)
                return 0, json.dumps(NETPOL_CM_ON), ""
            if res in ("pods", "deployments", "statefulsets", "daemonsets", "applicationsets.argoproj.io"):
                return 0, json.dumps({"items": []}), ""
            return 1, "", f"error: the server doesn't have a resource type \"{res}\""
        return 127, "", "unexpected"

    iss = "https://d.test/keycloak/realms/platform"
    fetch = fake_fetch({
        "https://d.test/backstage": piv.HttpResponse(200, ["x"], "<title>Backstage</title>"),
        "https://d.test/argo-workflows": piv.HttpResponse(200, ["x"], "<title>Argo</title>"),
        "https://d.test/jupyterhub": piv.HttpResponse(200, ["x"], "<title>JupyterHub</title>"),
        "https://d.test/keycloak/realms/platform/.well-known": piv.HttpResponse(200, ["x"], kc_doc(iss)),
        iss + "/certs": piv.HttpResponse(200, ["x"], json.dumps({"keys": [{"kid": "1"}]})),
        "https://d.test/keycloak": piv.HttpResponse(200, ["x"], "Keycloak"),
        "https://agents.d.test/mcp": piv.HttpResponse(401, ["x"], ""),
        "https://d.test/sse": piv.HttpResponse(401, ["x"], ""),
        "https://g-1.grafana.test": piv.HttpResponse(200, ["x"], "Grafana"),
        "https://argocd-1.caps.test": piv.HttpResponse(200, ["x"], "<title>Argo CD</title>"),
    })
    return run, fetch, calls


def test_verify_end_to_end_read_only_and_no_secret(tmp_path):
    run, fetch, calls = fake_env()
    inp = piv.Inputs("h", "r1", "prof", "d.test", "p", False)
    results = piv.verify(inp, run, fetch, lambda h: [], str(tmp_path))
    out = piv.render(results) + json.dumps([r.__dict__ for r in results])
    assert SECRET not in out
    assert piv.exit_code(results) == 0, piv.render(results)
    checks = {(r.check, r.scope) for r in results}
    assert ("eks.cluster-active", "s1") in checks and ("pods.failing", "s1") in checks
    for argv in calls:
        if argv[0] == "aws":
            assert argv[1:3] == ["--profile", "prof"]
            assert argv[5:7] in (["eks", "describe-cluster"], ["eks", "update-kubeconfig"])
            if "update-kubeconfig" in argv:
                assert argv[argv.index("--kubeconfig") + 1].startswith(str(tmp_path))
        else:
            assert argv[0] == "kubectl"
            verb = next(a for a in argv[1:] if not a.startswith("-") and "/" not in a and a != "kubectl")
            assert verb in ("get", "logs"), argv


def test_verify_exit_code_on_degraded_app(tmp_path):
    run, fetch, _ = fake_env(app_health="Degraded")
    inp = piv.Inputs("h", "r1", None, "d.test", "p", False)
    results = piv.verify(inp, run, fetch, lambda h: [], str(tmp_path))
    assert piv.exit_code(results) == 1
    bad = [r for r in results if r.status == piv.FAIL]
    assert [r.check for r in bad] == ["argocd.applications"]


def test_verify_stops_when_hub_not_active(tmp_path):
    def run(argv):
        return 0, json.dumps(["CREATING", "1.37"]), ""
    results = piv.verify(piv.Inputs("h", "r1", None, "", "", False), run, fake_fetch({}), lambda h: [], str(tmp_path))
    assert [(r.check, r.status) for r in results] == [("eks.cluster-active", piv.FAIL)]


def test_placeholder_config_domain_fails_and_falls_back(tmp_path):
    run, fetch, _ = fake_env()
    inp = piv.Inputs("h", "r1", None, "REPLACE_WITH_RESERVED_CLOUDFRONT_DOMAIN", "p", False)
    results = piv.verify(inp, run, fetch, lambda h: [], str(tmp_path))
    by = {r.check: r for r in results}
    assert by["config.domain"].status == piv.FAIL
    assert by["endpoint.backstage"].status == piv.PASS   # used the hub ingress_domain_name


def test_root_taskfile_exposes_verify():
    yaml = pytest.importorskip("yaml")
    import os
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    with open(os.path.join(root, "Taskfile.yaml"), encoding="utf-8") as fh:
        tf = yaml.safe_load(fh)
    cmd = " ".join(tf["tasks"]["verify"]["cmds"])
    assert "scripts/post_install_verify.py" in cmd and "--config {{.CONFIG_FILE}}" in cmd


# ---------------------------------------------------------------------------------------
# review fixes (#1207): Workflow pods, cross-account spokes, Keycloak gating, profile, CRDs
# ---------------------------------------------------------------------------------------


def _env_with_pods(pods, spoke_ann=None, hub_labels=None, kinds_ok=()):
    """fake_env variant: custom pods on every cluster, optional spoke annotations / hub labels."""
    run0, fetch, calls = fake_env()

    def run(argv):
        if argv[0] == "kubectl" and "get" in argv:
            res = argv[argv.index("get") + 1]
            if res == "pods":
                return 0, json.dumps({"items": pods}), ""
            if res == "secrets":
                _, out, _ = run0(argv)
                doc = json.loads(out)
                if spoke_ann is not None:
                    doc["items"][1]["metadata"]["annotations"].update(spoke_ann)
                if hub_labels is not None:
                    doc["items"][0]["metadata"]["labels"].update(hub_labels)
                return 0, json.dumps(doc), ""
            if res in kinds_ok:
                return 0, json.dumps({"items": []}), ""
        return run0(argv)
    return run, fetch, calls


def test_healthy_hub_with_failed_workflow_pods_passes(tmp_path):
    pods = [pod(f"mysql-setup-{i}", phase="Failed", owner="Workflow") for i in range(5)]
    run, fetch, _ = _env_with_pods(pods)
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    assert piv.exit_code(results) == 0, piv.render(results)
    assert all(r.status == piv.PASS for r in results if r.check == "pods.failing")


@pytest.mark.parametrize("bad", [pod("bare", phase="Failed"),
                                 pod("rs", phase="Failed", owner="ReplicaSet"),
                                 pod("crash", waiting="CrashLoopBackOff", owner="Workflow")])
def test_real_failing_pod_still_fails(tmp_path, bad):
    run, fetch, _ = _env_with_pods([pod("mysql-setup-1", phase="Failed", owner="Workflow"), bad])
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    assert piv.exit_code(results) == 1
    fails = [r for r in results if r.status == piv.FAIL]
    assert [r.check for r in fails] == ["pods.failing", "pods.failing"]
    assert all(bad["metadata"]["name"] in " ".join(r.details) for r in fails)
    assert all("mysql-setup-1" not in " ".join(r.details) for r in fails)


def test_cross_account_spoke_is_skipped_not_failed(tmp_path):
    run, fetch, calls = _env_with_pods([], spoke_ann={"aws_account_id": "111111111111"})
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    by = {(r.check, r.scope): r for r in results}
    assert by[("eks.cluster-active", "s1")].status == piv.SKIP
    assert ("pods.failing", "s1") not in by
    assert not any("s1" in a for argv in calls if argv[0] == "aws" for a in argv)
    assert piv.exit_code(results) == 0


def test_same_account_spoke_is_still_checked(tmp_path):
    run, fetch, _ = _env_with_pods([], spoke_ann={"aws_account_id": "000000000000"})
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    assert {(r.check, r.scope): r.status for r in results}[("eks.cluster-active", "s1")] == piv.PASS


def test_keycloak_off_ignores_spoke_oidc_issuer():
    hub = hub_secret()
    spoke = piv.parse_cluster_secrets({"items": [secret_item("s", {"fleet_member": "spoke"},
                                                             {"oidc_issuer_url": "https://x.test/kc/realms/r"})]})[0]
    r = piv.keycloak_check(hub, [hub, spoke], piv.ingress_paths(INGRESSES), "d.test", "platform", fake_fetch({}))
    assert r.status == piv.SKIP


@pytest.mark.parametrize("cfg_profile,expected", [("default", None), ("", None), (None, None), ("real", "real")])
def test_config_profile_default_is_unset(cfg_profile, expected):
    cfg = {"hub": {"clusterName": "h"}, "aws": {"region": "r1", "profile": cfg_profile}}
    assert piv.inputs_from_config(cfg, env={}).profile == expected
    assert piv.inputs_from_config(cfg, "default", env={}).profile == "default"   # explicit --profile is honoured


def test_missing_crossplane_kro_crd_fails_only_when_enabled():
    def run(argv):
        return 1, "", "error: the server doesn't have a resource type \"x\""
    c = piv.Cluster("c1", "r", "/tmp/kc", None, run)
    off = {r.check: r.status for r in piv.cluster_checks(c)}
    assert off["crossplane.packages"] == piv.SKIP and off["kro.rgds"] == piv.SKIP
    on = {r.check: r.status for r in piv.cluster_checks(c, expect_crossplane=True, expect_kro=True)}
    assert on["crossplane.packages"] == piv.FAIL and on["kro.rgds"] == piv.FAIL


def test_verify_fails_when_hub_enables_crossplane_without_crd(tmp_path):
    run, fetch, _ = _env_with_pods([], hub_labels={"enable_crossplane": "true", "enable_kro": "true"})
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    fails = {(r.check, r.scope) for r in results if r.status == piv.FAIL}
    assert fails == {("crossplane.packages", "h"), ("kro.rgds", "h")}


def test_verify_fails_when_shipped_hub_ships_rgds_without_kro_crd(tmp_path):
    # Shipped hubs: kro: false (EKS capability), kro_manifests_hub: true (control-plane enabled-addons).
    run, fetch, _ = _env_with_pods([], hub_labels={"enable_kro_manifests_hub": "true"})
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    fails = {(r.check, r.scope) for r in results if r.status == piv.FAIL}
    assert fails == {("kro.rgds", "h")}


def test_kro_crd_missing_skips_when_hub_enables_no_kro_label(tmp_path):
    run, fetch, _ = _env_with_pods([], hub_labels={})
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    kro = [r for r in results if r.check == "kro.rgds"]
    assert kro and all(r.status == piv.SKIP for r in kro)


# ---------------------------------------------------------------------------------------
# NetworkPolicy enforcement contract (#1239): read-only config check + opt-in deny-all probe
# ---------------------------------------------------------------------------------------


def _cm_cluster(rc, out="", err=""):
    calls = []

    def run(argv):
        calls.append(argv)
        return rc, out, err
    return piv.Cluster("c1", "r", "/tmp/kc", None, run), calls


def test_netpol_config_pass_reads_one_configmap_read_only():
    c, calls = _cm_cluster(0, json.dumps(NETPOL_CM_ON))
    r = piv.netpol_config_check(c, opted_out=False)
    assert r.status == piv.PASS
    assert len(calls) == 1 and calls[0][calls[0].index("get"):] == [
        "get", "configmap", "amazon-vpc-cni", "-n", "kube-system", "-o", "json"]


@pytest.mark.parametrize("data", [{}, {"enable-network-policy-controller": "false"},
                                  {"enable-network-policy-controller": ""}])
def test_netpol_config_fails_when_controller_not_on(data):
    c, _ = _cm_cluster(0, json.dumps({"data": data}))
    assert piv.netpol_config_check(c, opted_out=False).status == piv.FAIL


def test_netpol_config_fails_when_configmap_absent():
    c, _ = _cm_cluster(1, "", 'Error from server (NotFound): configmaps "amazon-vpc-cni" not found')
    r = piv.netpol_config_check(c, opted_out=False)
    assert r.status == piv.FAIL and "absent" in r.reason


def test_netpol_config_other_kubectl_error_is_a_fail_not_a_crash():
    c, _ = _cm_cluster(1, "", "Unable to connect to the server: timeout")
    r = piv.netpol_config_check(c, opted_out=False)
    assert r.status == piv.FAIL and "kubectl error" in r.reason


def test_netpol_opt_out_only_on_explicit_false():
    mk = lambda labels: piv.ClusterSecret("s", labels, {})
    assert piv.netpol_opted_out(mk({"enable_network_policy_enforcement": "false"}))
    assert not piv.netpol_opted_out(mk({}))
    assert not piv.netpol_opted_out(mk({"enable_network_policy_enforcement": "true"}))
    assert not piv.netpol_opted_out(None)
    c, calls = _cm_cluster(0, "")
    assert piv.netpol_config_check(c, opted_out=True).status == piv.SKIP and calls == []


def test_verify_flags_every_cluster_without_the_configmap(tmp_path):
    run0, fetch, _ = fake_env()

    def run(argv):
        if argv[0] == "kubectl" and "get" in argv and argv[argv.index("get") + 1] == "configmap":
            return 1, "", 'Error from server (NotFound): configmaps "amazon-vpc-cni" not found'
        return run0(argv)
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    fails = {(r.check, r.scope) for r in results if r.status == piv.FAIL}
    assert fails == {("networkpolicy.enforcement", "h"), ("networkpolicy.enforcement", "s1")}


def test_verify_without_probe_flag_writes_nothing(tmp_path):
    run, fetch, calls = fake_env()
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [], str(tmp_path))
    assert not any(r.check == "networkpolicy.deny-all" for r in results)
    assert not any(v in argv for argv in calls for v in ("create", "run", "apply", "delete", "exec"))


class FakeNetpolCluster:
    """kubectl double for the deny-all probe: enforcement kicks in after `enforce_after` probes."""

    def __init__(self, enforce_after=None, baseline_ok=True, fail_on=None):
        self.calls, self.policy, self.wgets = [], False, 0
        self.enforce_after, self.baseline_ok, self.fail_on = enforce_after, baseline_ok, fail_on

    def run(self, argv):
        self.calls.append(argv)
        args = argv[argv.index("--request-timeout=60s") + 1:]
        verb = args[0]
        if verb == self.fail_on:
            return 1, "", "boom"
        if verb == "apply":
            with open(args[args.index("-f") + 1], encoding="utf-8") as fh:
                doc = json.load(fh)
            assert doc["kind"] == "NetworkPolicy" and doc["spec"] == {"podSelector": {}, "policyTypes": ["Ingress"]}
            self.policy = True
            return 0, "created", ""
        if verb == "get":
            return 0, "10.0.0.7", ""
        if verb == "exec":
            if not self.policy:
                return (0, "ok", "") if self.baseline_ok else (1, "", "timeout")
            self.wgets += 1
            blocked = self.enforce_after is not None and self.wgets > self.enforce_after
            return (1, "", "download timed out") if blocked else (0, "ok", "")
        return 0, "", ""

    def verbs(self):
        return [a[a.index("--request-timeout=60s") + 1] for a in self.calls]


def _probe(f, tmp_path, timeout=30):
    c = piv.Cluster("c1", "r", "/tmp/kc", None, f.run)
    return piv.netpol_probe(c, str(tmp_path), "t1", timeout=timeout, interval=10, sleep=lambda s: None)


@pytest.mark.parametrize("after", [0, 2])
def test_netpol_probe_passes_once_deny_all_blocks(tmp_path, after):
    f = FakeNetpolCluster(enforce_after=after)
    r = _probe(f, tmp_path)
    assert r.status == piv.PASS, r.reason
    assert f.verbs()[-1] == "delete"


def test_netpol_probe_fails_when_policy_is_ignored(tmp_path):
    f = FakeNetpolCluster(enforce_after=None)
    r = _probe(f, tmp_path)
    assert r.status == piv.FAIL and "NOT enforced" in r.reason
    assert f.verbs()[-1] == "delete"


def test_netpol_probe_baseline_unreachable_is_inconclusive_fail(tmp_path):
    f = FakeNetpolCluster(enforce_after=0, baseline_ok=False)
    r = _probe(f, tmp_path)
    assert r.status == piv.FAIL and "inconclusive" in r.reason and not f.policy
    assert f.verbs()[-1] == "delete"


@pytest.mark.parametrize("verb", ["create", "run", "wait", "apply"])
def test_netpol_probe_errors_still_clean_up(tmp_path, verb):
    f = FakeNetpolCluster(enforce_after=0, fail_on=verb)
    r = _probe(f, tmp_path)
    assert r.status == piv.FAIL and "probe error" in r.reason
    last = f.calls[-1]
    assert f.verbs()[-1] == "delete" and "np-conformance-t1-srv" in last and "np-conformance-t1-cli" in last


def test_netpol_probe_only_touches_scratch_namespaces(tmp_path):
    f = FakeNetpolCluster(enforce_after=0)
    _probe(f, tmp_path)
    for argv in f.calls:
        args = argv[argv.index("--request-timeout=60s") + 1:]
        if args[0] in ("create", "run", "wait", "exec", "get"):
            assert any(a.startswith("np-conformance-t1-") for a in args), args


def test_verify_probe_flag_runs_probe_per_cluster_and_skips_opted_out(tmp_path):
    run0, fetch, calls = fake_env()
    f = FakeNetpolCluster(enforce_after=0)

    def run(argv):
        if argv[0] == "kubectl":
            args = argv[argv.index("--request-timeout=60s") + 1:]
            if args[0] == "get" and args[1] == "secrets":
                _, out, _ = run0(argv)
                doc = json.loads(out)
                doc["items"][1]["metadata"]["labels"]["enable_network_policy_enforcement"] = "false"
                return 0, json.dumps(doc), ""
            if args[0] in ("create", "run", "wait", "apply", "exec", "delete") or (
                    args[0] == "get" and args[1] == "pod"):
                return f.run(argv)
        return run0(argv)
    results = piv.verify(piv.Inputs("h", "r1", None, "d.test", "p", False), run, fetch, lambda h: [],
                         str(tmp_path), probe_netpol=True, sleep=lambda s: None)
    by = {(r.check, r.scope): r.status for r in results if r.check.startswith("networkpolicy.")}
    assert by == {("networkpolicy.enforcement", "h"): piv.PASS,
                  ("networkpolicy.deny-all", "h"): piv.PASS,
                  ("networkpolicy.enforcement", "s1"): piv.SKIP,
                  ("networkpolicy.deny-all", "s1"): piv.SKIP}
