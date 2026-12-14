"""Opt-in IAM permissions boundary and Pod Identity session-tag trust conditions.

1. cluster-providers/common/iam/permissions-boundary-policy.json grants no IAM write, and no
   Organizations or account administration: a role that carries it cannot change IAM,
   whatever policies are attached to it.
2. The ack-pod-identity chart sets `permissionsBoundary` on every Role it renders when
   aws.permissionsBoundaryArn is set, and renders the roles unchanged when it is empty.
3. podIdentityTrust.sessionTagConditions=true adds the EKS Pod Identity session-tag
   conditions (eks-cluster-arn, kubernetes-namespace, kubernetes-service-account) to the
   Pod Identity trust policy only; false (default) leaves the trust unchanged.
4. The wiring: hub.iam.permissionsBoundary (default false) -> kind-kro-ack creates the policy
   and writes aws_permissions_boundary_arn to the hub config -> the registry entry passes it
   to the chart.
5. permissions-boundary.sh against a fake `aws`: create, no-op, new version (oldest
   non-default version pruned at 5), verify, delete.

Run:  python -m pytest workshop/scripts/tests/test_iam_permissions_boundary.py -q
"""
import fnmatch
import json
import os
import shutil
import subprocess
import textwrap

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
IAM_DIR = os.path.join(REPO, "cluster-providers", "common", "iam")
BOUNDARY = os.path.join(IAM_DIR, "permissions-boundary-policy.json")
SCRIPT = os.path.join(IAM_DIR, "permissions-boundary.sh")
CHART = os.path.join(REPO, "gitops", "addons", "charts", "ack-pod-identity")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

ACCT = "111111111111"
CLUSTER = "example-hub"
CLUSTER_ARN = f"arn:aws:eks:us-west-2:{ACCT}:cluster/{CLUSTER}"
BOUNDARY_ARN = f"arn:aws:iam::{ACCT}:policy/example-permissions-boundary"
IDENTITIES = ["lbc", "external-dns", "aws-for-fluentbit", "keycloak", "argo-rollouts"]

# IAM actions that change identities or policies. None may be allowed by the boundary.
IAM_WRITES = ["iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy",
              "iam:UpdateAssumeRolePolicy", "iam:PassRole", "iam:CreatePolicyVersion",
              "iam:SetDefaultPolicyVersion", "iam:CreateUser", "iam:CreateAccessKey",
              "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
              "iam:CreateLoginProfile", "iam:UpdateLoginProfile", "iam:AddUserToGroup"]


def _allowed(doc, action):
    """True when an Allow statement of doc covers action (Resource * everywhere here)."""
    for st in doc["Statement"]:
        if st["Effect"] != "Allow":
            continue
        if "Action" in st:
            acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            if any(fnmatch.fnmatch(action.lower(), a.lower()) for a in acts):
                return True
        if "NotAction" in st:
            nacts = st["NotAction"] if isinstance(st["NotAction"], list) else [st["NotAction"]]
            if not any(fnmatch.fnmatch(action.lower(), a.lower()) for a in nacts):
                return True
    return False


def test_boundary_grants_no_iam_or_org_write():
    doc = json.load(open(BOUNDARY))
    for st in doc["Statement"]:
        assert st["Resource"] == "*"
        assert "Condition" not in st
    for action in IAM_WRITES + ["organizations:LeaveOrganization", "account:PutAlternateContact"]:
        assert not _allowed(doc, action), action


def test_boundary_keeps_what_the_chart_identities_use():
    doc = json.load(open(BOUNDARY))
    for action in ["iam:CreateServiceLinkedRole", "iam:ListServerCertificates",
                   "iam:GetServerCertificate", "secretsmanager:GetSecretValue",
                   "route53:ChangeResourceRecordSets", "elasticloadbalancing:CreateLoadBalancer",
                   "logs:PutLogEvents", "sts:AssumeRole"]:
        assert _allowed(doc, action), action


def test_chart_identity_iam_actions_are_inside_the_boundary():
    """Every iam: action a chart identity is granted must stay allowed by the boundary."""
    doc = json.load(open(BOUNDARY))
    values = yaml.safe_load(open(os.path.join(CHART, "values.yaml")))
    for name, ident in values["identities"].items():
        pol = (ident.get("policy") or {}).get("document")
        if not pol:
            continue
        for st in json.loads(pol)["Statement"]:
            acts = st.get("Action", [])
            for a in acts if isinstance(acts, list) else [acts]:
                if a.lower().startswith("iam:") and st["Effect"] == "Allow":
                    assert _allowed(doc, a), f"{name}: {a} is outside the boundary"


def _render(tmp_path, extra):
    values = {"aws": {"region": "us-west-2", "clusterName": CLUSTER, "accountId": ACCT,
                      "oidcIssuer": "https://oidc.eks.us-west-2.amazonaws.com/id/EXAMPLE",
                      "ingressDomainName": "example.invalid"},
              "identities": {n: {"enabled": True} for n in IDENTITIES}}
    for k, v in extra.items():
        values.setdefault(k, {}).update(v)
    f = tmp_path / "v.yaml"
    f.write_text(yaml.safe_dump(values))
    return subprocess.run([HELM, "template", "t", CHART, "-f", str(f)],
                          capture_output=True, text=True, timeout=60)


def _roles(out):
    return [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Role"]


@needs_helm
def test_default_renders_no_boundary_and_unchanged_trust(tmp_path):
    r = _render(tmp_path, {})
    assert r.returncode == 0, r.stderr
    roles = _roles(r.stdout)
    assert len(roles) == len(IDENTITIES)
    for role in roles:
        assert "permissionsBoundary" not in role["spec"]
        trust = json.loads(role["spec"]["assumeRolePolicyDocument"])
        for st in trust["Statement"]:
            if st["Principal"].get("Service") == "pods.eks.amazonaws.com":
                assert "Condition" not in st
    assert "aws:RequestTag/eks-cluster-arn" not in r.stdout


@needs_helm
def test_boundary_on_every_role(tmp_path):
    r = _render(tmp_path, {"aws": {"permissionsBoundaryArn": BOUNDARY_ARN}})
    assert r.returncode == 0, r.stderr
    roles = _roles(r.stdout)
    assert len(roles) == len(IDENTITIES)
    for role in roles:
        assert role["spec"]["permissionsBoundary"] == BOUNDARY_ARN, role["metadata"]["name"]


@needs_helm
def test_session_tag_conditions(tmp_path):
    r = _render(tmp_path, {"aws": {"clusterArn": CLUSTER_ARN},
                           "podIdentityTrust": {"sessionTagConditions": "true"}})
    assert r.returncode == 0, r.stderr
    values = yaml.safe_load(open(os.path.join(CHART, "values.yaml")))["identities"]
    pods = irsa = 0
    for role in _roles(r.stdout):
        name = role["metadata"]["name"][len(CLUSTER) + 1:-len("-pod-identity-role")]
        st = json.loads(role["spec"]["assumeRolePolicyDocument"])["Statement"][0]
        if st["Principal"].get("Service") == "pods.eks.amazonaws.com":
            pods += 1
            assert st["Condition"] == {"StringEquals": {
                "aws:RequestTag/eks-cluster-arn": CLUSTER_ARN,
                "aws:RequestTag/kubernetes-namespace": values[name]["namespace"],
                "aws:RequestTag/kubernetes-service-account": values[name]["serviceAccount"]}}
        else:
            irsa += 1
            assert "aws:RequestTag" not in json.dumps(st)
    assert pods == len(IDENTITIES) - 1 and irsa == 1


@needs_helm
def test_session_tag_conditions_need_the_cluster_arn(tmp_path):
    r = _render(tmp_path, {"podIdentityTrust": {"sessionTagConditions": "true"}})
    assert r.returncode != 0
    assert "aws.clusterArn is required" in r.stderr


def test_wiring():
    core = open(os.path.join(REPO, "gitops", "addons", "registry", "core.yaml")).read()
    assert ("permissionsBoundaryArn: '{{default \"\" (index .metadata.annotations "
            "\"aws_permissions_boundary_arn\")}}'") in core
    assert ("sessionTagConditions: '{{default \"false\" (index .metadata.annotations "
            "\"pod_identity_trust_session_tags\")}}'") in core
    tf = open(os.path.join(REPO, "cluster-providers", "kind-kro-ack", "Taskfile.yaml")).read()
    assert ('"aws_permissions_boundary_arn":"{{if eq .PERMISSIONS_BOUNDARY "true"}}'
            'arn:aws:iam::{{.AWS_ACCOUNT_ID}}:policy/{{.RESOURCE_PREFIX}}-permissions-boundary{{end}}"') in tf
    assert "yq '.hub.iam.permissionsBoundary // false'" in tf
    schema = json.load(open(os.path.join(REPO, "config.schema.json")))
    pb = schema["properties"]["hub"]["properties"]["iam"]["properties"]["permissionsBoundary"]
    assert pb["type"] == "boolean" and pb["default"] is False


FAKE_AWS = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, sys
    state_f = os.environ["FAKE_STATE"]
    st = json.load(open(state_f))
    st["calls"].append(sys.argv[1:])
    a = sys.argv[1:]
    def opt(n):
        return a[a.index(n) + 1]
    def save():
        json.dump(st, open(state_f, "w"))
    def nse():
        save(); sys.stderr.write("An error occurred (NoSuchEntity)\n"); sys.exit(254)
    op = a[1]
    pol = st.get("policy")
    if op == "get-policy":
        if not pol: nse()
        print(next(v["id"] for v in pol["versions"] if v["default"]))
    elif op == "get-policy-version":
        v = next(v for v in pol["versions"] if v["id"] == opt("--version-id"))
        print(json.dumps(v["doc"]))
    elif op == "create-policy":
        doc = json.load(open(opt("--policy-document")[len("file://"):]))
        st["policy"] = {"versions": [{"id": "v1", "default": True, "doc": doc, "t": 1}]}
    elif op == "list-policy-versions":
        if not pol: nse()
        q = opt("--query")
        nd = sorted([v for v in pol["versions"] if not v["default"]], key=lambda v: v["t"])
        if q.startswith("length"):
            print(nd[0]["id"] if len(pol["versions"]) >= 5 and nd else "")
        else:
            print("\t".join(v["id"] for v in nd))
    elif op == "delete-policy-version":
        pol["versions"] = [v for v in pol["versions"] if v["id"] != opt("--version-id")]
    elif op == "create-policy-version":
        if len(pol["versions"]) >= 5:
            save(); sys.stderr.write("LimitExceeded\n"); sys.exit(254)
        doc = json.load(open(opt("--policy-document")[len("file://"):]))
        for v in pol["versions"]: v["default"] = False
        n = max(int(v["id"][1:]) for v in pol["versions"]) + 1
        pol["versions"].append({"id": f"v{n}", "default": True, "doc": doc, "t": n})
    elif op == "delete-policy":
        if not pol: nse()
        st["policy"] = None
    else:
        save(); sys.stderr.write("unexpected " + op + "\n"); sys.exit(2)
    save()
''').lstrip()


@pytest.fixture
def fake(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    aws = bindir / "aws"
    aws.write_text(FAKE_AWS)
    aws.chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"calls": [], "policy": None}))
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_STATE=str(state))

    def run(*args):
        return subprocess.run(["sh", SCRIPT, *args], capture_output=True, text=True,
                              env=env, timeout=60)

    def get():
        return json.loads(state.read_text())

    def put(s):
        state.write_text(json.dumps(s))
    return run, get, put, tmp_path


def test_script_arn():
    r = subprocess.run(["sh", SCRIPT, "arn", ACCT, "example"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == BOUNDARY_ARN


def test_script_lifecycle(fake):
    run, get, put, tmp = fake
    assert run("verify", ACCT, "example", BOUNDARY).returncode == 1
    r = run("ensure", ACCT, "example", BOUNDARY)
    assert r.returncode == 0, r.stderr
    assert "created" in r.stdout
    assert get()["policy"]["versions"][0]["doc"] == json.load(open(BOUNDARY))
    n_calls = len(get()["calls"])
    r = run("ensure", ACCT, "example", BOUNDARY)
    assert r.returncode == 0 and "up to date" in r.stdout
    assert [c[1] for c in get()["calls"][n_calls:]] == ["get-policy", "get-policy-version"]
    assert run("verify", ACCT, "example", BOUNDARY).returncode == 0

    changed = tmp / "changed.json"
    changed.write_text(json.dumps({"Version": "2012-10-17", "Statement": []}))
    assert run("verify", ACCT, "example", str(changed)).returncode == 1
    r = run("ensure", ACCT, "example", str(changed))
    assert r.returncode == 0, r.stderr
    vers = get()["policy"]["versions"]
    assert len(vers) == 2 and [v["id"] for v in vers if v["default"]] == ["v2"]

    # At 5 versions the oldest non-default one goes first.
    s = get()
    for n in range(3, 6):
        for v in s["policy"]["versions"]:
            v["default"] = False
        s["policy"]["versions"].append({"id": f"v{n}", "default": True, "doc": {}, "t": n})
    put(s)
    r = run("ensure", ACCT, "example", BOUNDARY)
    assert r.returncode == 0, r.stderr
    ids = [v["id"] for v in get()["policy"]["versions"]]
    assert "v1" not in ids and ids[-1] == "v6" and len(ids) == 5

    r = run("delete", ACCT, "example")
    assert r.returncode == 0, r.stderr
    assert get()["policy"] is None
    assert run("delete", ACCT, "example").returncode == 0


def test_script_rejects_bad_document(fake):
    run, _, _, tmp = fake
    bad = tmp / "bad.json"
    bad.write_text("{not json")
    r = run("ensure", ACCT, "example", str(bad))
    assert r.returncode == 1 and "not readable JSON" in r.stderr
