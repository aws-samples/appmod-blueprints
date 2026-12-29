"""`task install` attaches no admin-like AWS managed policy.

A consumer (e.g. the PEEKS workshop) wants to deny, on the role that runs `task install`,
iam:AttachRolePolicy of AdministratorAccess / PowerUserAccess / IAMFullAccess (iam:PolicyARN
condition). That only works if the install never attaches them itself. The two places that did:

* hub:bootstrap-crossplane-identity / spokes:seed-provider-identity -> AdministratorAccess on
  the Crossplane provider-aws-iam/eks role. Now: customer-managed <role>-scoped policy with the
  document common/iam/crossplane-provider-policy.json.
* hub:create-mgmt-roles -> IAMFullAccess on <prefix>-cluster-mgmt-iam. Now: customer-managed
  <prefix>-cluster-mgmt-iam-scoped with common/iam/cluster-mgmt-iam-policy.json.

Customer-managed, not inline, and no CreatePolicyVersion: the consumer may grant
CreatePolicy/AttachRolePolicy/DeletePolicy on <prefix>-* but neither iam:PutRolePolicy on these
roles nor iam:CreatePolicyVersion. common/iam/managed-policy.sh creates the policy, replaces it on drift
(new name attached first, then the old one removed) and attaches it.
Plus the bring-your-own option (hub.iam.*): a set ARN is used as is, nothing is created.

What these tests pin:
1. static: no admin-like managed policy ARN outside comments/detach calls in the install path,
   except KNOWN_ADMIN_EXCEPTIONS (the kind-crossplane hub provider-aws-iam/eks bootstrap);
2. the two policy files are valid, grant no "*" action and no iam:* on "*"; the rg-eks
   crossplane-provider role attaches only the ACK Policy node with the same document and the
   <role>-scoped name, and that node stays spoke-only (gated on provider == "kro-ack", which
   hub:claim never sets);
3. behaviour, against a stateful fake `aws` on PATH: managed-policy.sh alone (create, identical
   = attach only, drift = create under the second name and attach before the old policy is
   detached/pruned/deleted, no inline policy calls, fatal errors, convergence after a failed
   create/attach/delete, delete of both names);
   the REAL Taskfile blocks under go-task (default, legacy detach, re-run
   on the roles a failed run left, BYO, fatal policy errors, seed tasks of both providers);
   kind-kro-ack destroy step 6b deletes the scoped policies before their roles;
4. config.schema.json hub.iam rejects unknown keys; shellcheck on the blocks and the script.

Run:  python -m pytest workshop/scripts/tests/test_install_no_admin_managed_policies.py -q
"""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
KRO = os.path.join(REPO, "cluster-providers", "kind-kro-ack", "Taskfile.yaml")
XP = os.path.join(REPO, "cluster-providers", "kind-crossplane", "Taskfile.yaml")
SCHEMA = os.path.join(REPO, "config.schema.json")
IAM_DIR = os.path.join(REPO, "cluster-providers", "common", "iam")
RG_EKS = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests", "eks", "rg-eks.yaml")
TASK = shutil.which("task")
ACCT = "111111111111"
needs_task = pytest.mark.skipif(not (TASK and shutil.which("yq")), reason="go-task/yq not on PATH")

ADMIN_ARN = re.compile(r"arn:aws[\w-]*:iam::aws:policy/(AdministratorAccess|PowerUserAccess|IAMFullAccess)\b")

# Files run (or rendered with the installing principal's creds) by `task install`.
# Not here, on purpose: cluster-providers/terraform (iam.tf, not the install path of
# kind-kro-ack/kind-crossplane) and scripts/create-cross-account-roles.sh (manual
# multi-account helper run with the TARGET account's creds). Attachments that Crossplane's
# provider-aws-iam makes in-cluster (crossplane-base, crossplane-pod-identity charts) are not
# in these files and are out of scope here. On kind-crossplane that provider runs on the
# installer's aws-credentials Secret, so crossplane-base still attaches AdministratorAccess to
# <hub>-Crossplane{IAM,EKS}ProviderRole with the installer's credentials (see
# kind-crossplane/Taskfile.yaml IAM_POLICY_DIR); scoping it is follow-up work.
INSTALL_PATH = [
    "Taskfile.yaml",
    "workshop/Taskfile.yaml",
    "cluster-providers/kind-kro-ack/Taskfile.yaml",
    "cluster-providers/kind-crossplane/Taskfile.yaml",
    "cluster-providers/common/Taskfile.ray.yaml",
    "gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml",
]


def logical_lines(path):
    """Lines with shell backslash continuations joined, so a split command is one line."""
    with open(path) as f:
        text = f.read()
    return text.replace("\\\n", " ").splitlines()


# ------------------------------------------------------------------ 1. static

@pytest.mark.parametrize("rel", INSTALL_PATH)
def test_no_admin_like_managed_policy_in_install_path(rel):
    path = os.path.join(REPO, rel)
    if not os.path.exists(path):
        pytest.skip(f"{rel} absent")
    bad = []
    excepted = 0
    for line in logical_lines(path):
        if rel in KNOWN_ADMIN_EXCEPTIONS:
            line, n = KNOWN_ADMIN_EXCEPTIONS[rel][0].subn("", line)
            excepted += n
        if not ADMIN_ARN.search(line):
            continue
        s = line.strip()
        if s.startswith("#") or "detach-role-policy" in s:
            continue
        bad.append(s[:200])
    assert not bad, f"admin-like managed policy still attached in {rel}:\n" + "\n".join(bad)
    if rel in KNOWN_ADMIN_EXCEPTIONS:
        assert excepted == KNOWN_ADMIN_EXCEPTIONS[rel][1], (rel, excepted)


# Known exception, kept visible: kind-crossplane creates its hub provider-aws-iam/eks roles from
# kind with the installer's credentials and still attaches AdministratorAccess to them (the
# crossplane:claims render and its mirror in destroy, 2 + 2). Scoping them is follow-up work.
KNOWN_ADMIN_EXCEPTIONS = {
    "cluster-providers/kind-crossplane/Taskfile.yaml": (
        re.compile(r"--set 'providers\.(iam|eks)\.policyArns=\{arn:aws:iam::aws:policy/AdministratorAccess\}'"), 4),
}


def test_scan_catches_an_attach():
    """Self-check of the scan: a joined attach line is flagged, a detach or comment is not."""
    sample = "aws iam attach-role-policy --role-name r \\\n  --policy-arn arn:aws:iam::aws:policy/AdministratorAccess"
    joined = sample.replace("\\\n", " ")
    assert ADMIN_ARN.search(joined) and "detach-role-policy" not in joined
    assert ADMIN_ARN.search("arn:aws-us-gov:iam::aws:policy/IAMFullAccess")
    assert not ADMIN_ARN.search("arn:aws:iam::aws:policy/IAMReadOnlyAccess")


# ------------------------------------------------------------------ 2. policies

def load_policy(name):
    with open(os.path.join(IAM_DIR, name)) as f:
        return json.load(f)


def as_list(v):
    return v if isinstance(v, list) else [v]


@pytest.mark.parametrize("name", ["crossplane-provider-policy.json", "cluster-mgmt-iam-policy.json"])
def test_policy_is_scoped(name):
    doc = load_policy(name)
    assert doc["Version"] == "2012-10-17"
    for st in doc["Statement"]:
        if st["Effect"] == "Deny":  # can only narrow; pinned in test_crossplane_provider_scope.py
            continue
        assert st["Effect"] == "Allow"
        actions, resources = as_list(st["Action"]), as_list(st["Resource"])
        assert "*" not in actions, st
        if "iam:*" in actions:
            assert "*" not in resources, st
            # IAM write is limited to roles, policies, instance profiles and OIDC providers:
            # no users, groups, access keys, SAML providers or account settings.
            for r in resources:
                assert re.fullmatch(r"arn:\*:iam::\*:(role|policy|instance-profile|oidc-provider)/\*", r), r
        if resources == ["*"]:
            for a in actions:
                assert a in ("iam:Get*", "iam:List*", "eks:*", "ec2:Describe*", "sts:GetCallerIdentity"), a


def test_cluster_mgmt_iam_policy_has_no_non_iam_service():
    doc = load_policy("cluster-mgmt-iam-policy.json")
    for st in doc["Statement"]:
        for a in as_list(st["Action"]):
            assert a.startswith("iam:") or a == "sts:GetCallerIdentity", a


def test_rg_eks_crossplane_provider_role_uses_the_same_policy():
    with open(RG_EKS) as f:
        rgd = yaml.safe_load(f)
    nodes = {r["id"]: r for r in rgd["spec"]["resources"]}
    role, pol = nodes["crossplaneProviderRole"], nodes["crossplaneProviderPolicy"]
    spec = role["template"]["spec"]
    # Only the scoped customer-managed policy node, no inline policy, no AWS managed ARN.
    assert spec["policies"] == ["${crossplaneProviderPolicy.status.ackResourceMetadata.arn}"], spec
    assert "inlinePolicies" not in spec, spec
    assert pol["template"]["kind"] == "Policy"
    assert pol["includeWhen"] == role["includeWhen"], "policy and role must render together"
    # Same <role>-scoped name rule as managed-policy.sh, so it matches policy/<prefix>-*.
    assert pol["template"]["spec"]["name"] == spec["name"] + "-scoped"
    assert json.loads(pol["template"]["spec"]["policyDocument"]) == load_policy("crossplane-provider-policy.json")


def test_rg_eks_crossplane_provider_role_not_rendered_for_hub():
    """The rg-eks crossplaneProviderRole node is for kro-ack spokes, never the hub.

    It is gated on spec.provider == "kro-ack", and the hub instance written by hub:claim
    sets no spec.provider (default ""). If either drifts, the hub would get an ACK-managed
    <hub>-crossplane-provider role with the same name as the bootstrap role.
    """
    with open(RG_EKS) as f:
        rgd = yaml.safe_load(f)
    node = next(r for r in rgd["spec"]["resources"] if r["id"] == "crossplaneProviderRole")
    gate = " ".join(node.get("includeWhen", []))
    assert re.search(r'schema\.spec\.provider\s*==\s*"kro-ack"', gate), gate
    with open(KRO) as f:
        claim = yaml.safe_load(f)["tasks"]["hub:claim"]["cmds"]
    heredocs = [c for c in claim if isinstance(c, str) and "kind: $KIND" in c]
    assert len(heredocs) == 1, "hub:claim instance heredoc not found"
    m = re.search(r"cat <<EOF.*?\n(.*?)\nEOF\b", heredocs[0], re.S)
    assert m, "hub:claim heredoc body not found"
    assert not re.search(r"^\s*provider\s*:", m.group(1), re.M), "hub:claim must not set spec.provider"


# ------------------------------------------------------------------ 3. behaviour

# Stateful fake `aws`: IAM roles, customer-managed policies (versions + default document),
# attachments and inline policies live in a JSON state file, so the real Taskfile blocks and
# managed-policy.sh run against something that behaves like IAM (NoSuchEntity,
# DeleteConflict, EntityAlreadyExists). Every call is logged. Failure switch:
# FAKE_FAIL="<op>:<target> ..." -> AccessDenied when the op's role name or policy name is
# <target>. FAKE_ATTACHED: extra AWS-managed ARNs listed as attached to every role (legacy).
FAKE_AWS = r'''#!__PY__
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("aws " + " ".join(args) + "\n")
svc, op = (args + ["", ""])[:2]
opt = {}
i = 2
while i < len(args):
    if args[i].startswith("--"):
        opt[args[i][2:]] = args[i + 1] if i + 1 < len(args) else ""
        i += 2
    else:
        i += 1
if svc != "iam":
    if (svc, op) == ("eks", "list-pod-identity-associations"):
        print("a-1" if os.environ.get("FAKE_PIA") else "None")
    elif (svc, op) == ("eks", "describe-cluster"):
        print("ACTIVE")
    sys.exit(0)
import fcntl
path = os.environ["FAKE_STATE"]
lock = open(path + ".lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)  # the mgmt block runs 8 role creations in parallel
st = json.load(open(path)) if os.path.exists(path) else {}
roles = st.setdefault("roles", [])
pols = st.setdefault("policies", {})
att = st.setdefault("attached", {})
inl = st.setdefault("inline", {})
role = opt.get("role-name", "")
pname = opt.get("policy-name") or opt.get("policy-arn", "").rsplit("/", 1)[-1]

def save():
    json.dump(st, open(path, "w"))

def err(code):
    sys.stderr.write(f"An error occurred ({code}) when calling the {op} operation: fake\n")
    sys.exit(254)

for spec in os.environ.get("FAKE_FAIL", "").split():
    o, _, target = spec.partition(":")
    if o == op and target in (role, pname):
        err("AccessDenied")
legacy = os.environ.get("FAKE_ATTACHED", "").split()

def managed(arn):
    return ":iam::aws:policy/" not in arn

if op == "list-roles":
    print("\t".join(roles))
elif op == "list-policies":
    print("\t".join(f"arn:aws:iam::{os.environ.get('FAKE_ACCT', '111111111111')}:policy/{n}" for n in pols))
elif op == "get-role":
    if role not in roles:
        err("NoSuchEntity")
elif op == "create-role":
    roles.append(role); save()
elif op == "put-role-policy":
    inl.setdefault(role, []).append(pname); save()
elif op == "delete-role-policy":
    if pname not in inl.get(role, []):
        err("NoSuchEntity")
    inl[role].remove(pname); save()
elif op == "list-role-policies":
    print("\t".join(inl.get(role, [])))
elif op == "list-attached-role-policies":
    if role not in roles:
        err("NoSuchEntity")
    print("\t".join(legacy + att.get(role, [])))
elif op == "attach-role-policy":
    arn = opt["policy-arn"]
    if role not in roles or (managed(arn) and pname not in pols):
        err("NoSuchEntity")
    if arn not in att.setdefault(role, []):
        att[role].append(arn)
    save()
elif op == "detach-role-policy":
    arn = opt["policy-arn"]
    if arn in legacy:
        sys.exit(0)
    if arn not in att.get(role, []):
        err("NoSuchEntity")
    att[role].remove(arn); save()
elif op == "get-policy":
    if pname not in pols:
        err("NoSuchEntity")
    print(pols[pname]["default"])
elif op == "get-policy-version":
    if pname not in pols:
        err("NoSuchEntity")
    raw = os.environ.get("FAKE_RAW_VERSION")
    print(raw if raw is not None else json.dumps(pols[pname]["docs"][opt["version-id"]]))
elif op == "list-policy-versions":
    if pname not in pols:
        err("NoSuchEntity")
    print("\t".join(v for v in pols[pname]["docs"] if v != pols[pname]["default"]))
elif op == "delete-policy-version":
    if pname not in pols or opt["version-id"] not in pols[pname]["docs"]:
        err("NoSuchEntity")
    if opt["version-id"] == pols[pname]["default"]:
        err("DeleteConflict")
    del pols[pname]["docs"][opt["version-id"]]; save()
elif op == "delete-policy":
    if pname not in pols:
        err("NoSuchEntity")
    if any(opt["policy-arn"] in a for a in att.values()) or len(pols[pname]["docs"]) > 1:
        err("DeleteConflict")
    del pols[pname]; save()
elif op == "create-policy":
    if pname in pols:
        err("EntityAlreadyExists")
    doc = json.load(open(opt["policy-document"][len("file://"):]))
    pols[pname] = {"default": "v1", "docs": {"v1": doc}}; save()
elif op == "create-policy-version":
    err("AccessDenied")  # the consumer (PEEKS) does not grant it: never called
'''.replace("__PY__", sys.executable)


def block(task, index, taskfile=KRO):
    with open(taskfile) as f:
        cmd = yaml.safe_load(f)["tasks"][task]["cmds"][index]
    return cmd["cmd"] if isinstance(cmd, dict) else cmd


def kro_var(name):
    with open(KRO) as f:
        return yaml.safe_load(f)["vars"][name]


def destroy_index():
    """The destroy cmd that holds step 6 (extended sweep, role loop 6b)."""
    with open(KRO) as f:
        cmds = yaml.safe_load(f)["tasks"]["destroy"]["cmds"]
    idx = [i for i, c in enumerate(cmds) if isinstance(c, dict) and "6b. ALL remaining" in c.get("cmd", "")]
    assert len(idx) == 1, idx
    return idx[0]


def harness(tmp_path, config="", real_byo_var=False, taskfile=KRO):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(FAKE_AWS)
    (bin_dir / "aws").chmod(0o755)
    cfg = tmp_path / "config.local.yaml"
    cfg.write_text(config or "hub:\n  clusterName: hub\n")
    gitops = tmp_path / "gitops"
    for member in ("hub", "spoke1"):
        (gitops / "fleet" / "members" / member).mkdir(parents=True)
    tf = {
        "version": "3",
        "set": ["errexit", "nounset", "pipefail"],
        "silent": True,
        "vars": {
            "CONFIG_FILE": str(cfg), "AWS_ACCOUNT_ID": ACCT, "AWS_REGION": "us-west-2",
            "HUB_CLUSTER_NAME": "hub", "RESOURCE_PREFIX": "pfx", "IAM_POLICY_DIR": IAM_DIR,
            "GITOPS_ROOT": str(gitops),
            "ACK_CAPABILITY_ROLE": "hub-ack-capability-role",
            # real_byo_var: the provider's own `sh: yq ...` read of config.local.yaml
            "CROSSPLANE_PROVIDER_ROLE_ARN": kro_var("CROSSPLANE_PROVIDER_ROLE_ARN") if real_byo_var else "",
            **{c: "" for c in ("C_INFO", "C_OK", "C_STEP", "C_ERR", "C_WARN", "C_RESET")},
        },
        "tasks": {
            "mgmt": {"cmds": [block("hub:create-mgmt-roles:apply", 1, taskfile)]},
            "seed": {"cmds": [block("spokes:seed-provider-identity", 0, taskfile)]},
        },
    }
    if taskfile == KRO:  # kind-crossplane has no hub:bootstrap-crossplane-identity
        scope = block("hub:crossplane-provider-role:apply", 0)
        tf["tasks"]["scope"] = {"cmds": [scope]}
        # install order: scope (ungated) first, then bootstrap (PIAs)
        tf["tasks"]["bootstrap"] = {"cmds": [scope, block("hub:bootstrap-crossplane-identity", 1)]}
        # destroy step 6, with its own task vars; python3 is a no-op stub here (the
        # sweep helpers it runs would call AWS) and the destroy deadline is off.
        with open(KRO) as f:
            dvars = yaml.safe_load(f)["tasks"]["destroy"]["vars"]
        tf["tasks"]["sweep"] = {
            "vars": {"DL_FN": dvars["DL_FN"], "DESTROY_DEADLINE": "0", "HUB_VPC_ID": "",
                     "DESTROY_KEEP_DATA": "false"},
            "cmds": [block("destroy", destroy_index())],
        }
        (tmp_path / "private").mkdir()
    (tmp_path / "Taskfile.yml").write_text(yaml.safe_dump(tf, sort_keys=False))
    return bin_dir


def seed_state(tmp_path, roles=(), policies=None, attached=None, inline=None):
    """policies: {name: document | [doc_v1, doc_v2, ...]} (the last one is the default)."""
    pols = {}
    for name, docs in (policies or {}).items():
        docs = docs if isinstance(docs, list) else [docs]
        pols[name] = {"default": f"v{len(docs)}", "docs": {f"v{i + 1}": d for i, d in enumerate(docs)}}
    st = {"roles": list(roles), "policies": pols, "attached": attached or {}, "inline": inline or {}}
    (tmp_path / "state.json").write_text(json.dumps(st))


def state(tmp_path):
    return json.loads((tmp_path / "state.json").read_text())


def run(tmp_path, bin_dir, task, *task_vars, existing="", attached="", fail="", stub_python=False):
    if not (tmp_path / "state.json").exists():
        seed_state(tmp_path, roles=existing.split())
    path = f"{bin_dir}:{os.environ['PATH']}"
    if stub_python:
        stub = tmp_path / "stubpy"
        stub.mkdir(exist_ok=True)
        (stub / "python3").write_text("#!/bin/sh\nexit 0\n")
        (stub / "python3").chmod(0o755)
        path = f"{stub}:{path}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(PATH=path, FAKE_LOG=str(tmp_path / "calls.log"), FAKE_STATE=str(tmp_path / "state.json"),
               FAKE_ATTACHED=attached, FAKE_FAIL=fail)
    r = subprocess.run([TASK, "-d", str(tmp_path), task, *task_vars], env=env,
                       capture_output=True, text=True, timeout=120)
    log = (tmp_path / "calls.log").read_text() if (tmp_path / "calls.log").exists() else ""
    return r, r.stdout + r.stderr, log.splitlines()


def calls_of(log, verb):
    return [c for c in log if f"aws iam {verb} " in c]


def arn(name):
    return f"arn:aws:iam::{ACCT}:policy/{name}"


XP_DOC = load_policy("crossplane-provider-policy.json")
MGMT_DOC = load_policy("cluster-mgmt-iam-policy.json")
HUB_POL = "pfx-hub-crossplane-provider-scoped"
MGMT_POL = "pfx-cluster-mgmt-iam-scoped"


def test_no_create_policy_version_and_no_inline_put_in_changed_blocks():
    """The consumer (PEEKS) grants CreatePolicy/DeletePolicy on policy/<prefix>-* but neither
    iam:CreatePolicyVersion nor iam:PutRolePolicy on these roles."""
    with open(os.path.join(IAM_DIR, "managed-policy.sh")) as f:
        assert "create-policy-version" not in f.read()
    for taskfile, task, index in BLOCKS:
        body = block(task, index, taskfile)
        assert "managed-policy.sh\" ensure" in body, (task, taskfile)
        for line in logical_lines_of(body):
            if "put-role-policy" in line and not line.strip().startswith("#"):
                assert not re.search(r"--policy-name (cluster-mgmt-iam|crossplane-provider)-scoped", line), line


def logical_lines_of(text):
    return text.replace("\\\n", " ").splitlines()


BLOCKS = [(KRO, "hub:crossplane-provider-role:apply", 0), (KRO, "hub:create-mgmt-roles:apply", 1),
          (KRO, "spokes:seed-provider-identity", 0),
          (XP, "hub:create-mgmt-roles:apply", 1), (XP, "spokes:seed-provider-identity", 0)]


# managed-policy.sh on its own (same fake aws, no go-task)

MP = os.path.join(IAM_DIR, "managed-policy.sh")


def mp(tmp_path, *args, fail="", raw_version=None):
    bin_dir = tmp_path / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        (bin_dir / "aws").write_text(FAKE_AWS)
        (bin_dir / "aws").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_LOG=str(tmp_path / "calls.log"),
               FAKE_STATE=str(tmp_path / "state.json"), FAKE_FAIL=fail, FAKE_ATTACHED="")
    if raw_version is not None:
        env["FAKE_RAW_VERSION"] = raw_version
    r = subprocess.run(["sh", MP, *args], env=env, capture_output=True, text=True, timeout=60)
    log = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return r, r.stdout + r.stderr, log


DOC_FILE = os.path.join(IAM_DIR, "crossplane-provider-policy.json")


@pytest.mark.parametrize("prefix,role,name", [
    ("pfx", "pfx-hub-crossplane-provider", "pfx-hub-crossplane-provider-scoped"),
    ("pfx", "hub-crossplane-provider", "pfx-hub-crossplane-provider-scoped"),
    ("", "hub-crossplane-provider", "hub-crossplane-provider-scoped"),
    ("pfx", "pfx-cluster-mgmt-iam", "pfx-cluster-mgmt-iam-scoped"),
])
def test_mp_name_always_carries_the_prefix(tmp_path, prefix, role, name):
    r, out, _ = mp(tmp_path, "name", prefix, role)
    assert r.returncode == 0 and out.strip() == name, out


def test_mp_create_when_absent(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"])
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert s["policies"]["pfx-r-scoped"]["docs"] == {"v1": XP_DOC}
    assert s["attached"]["pfx-r"] == [arn("pfx-r-scoped")]
    assert not calls_of(log, "create-policy-version")


def test_mp_identical_is_attach_only(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": XP_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    for verb in ("create-policy", "delete-policy", "delete-policy-version", "detach-role-policy"):
        assert not calls_of(log, verb), (verb, log)
    assert len(calls_of(log, "attach-role-policy")) == 1
    assert state(tmp_path)["policies"]["pfx-r-scoped"]["docs"] == {"v1": XP_DOC}


def test_mp_identical_but_detached_is_reattached(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": XP_DOC})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    assert not calls_of(log, "create-policy")
    assert state(tmp_path)["attached"]["pfx-r"] == [arn("pfx-r-scoped")]



def test_mp_document_compare_ignores_key_order(tmp_path):
    reordered = json.loads(json.dumps(XP_DOC))
    reordered = {"Statement": reordered["Statement"], "Version": reordered["Version"]}
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": reordered},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    assert not calls_of(log, "delete-policy"), log


@pytest.mark.parametrize("raw", ["{bad", "", '"%7Bbad"'])
def test_mp_unparseable_document_is_fatal_and_deletes_nothing(tmp_path, raw):
    """A document that cannot be compared is an error, never "drift": drift deletes the policy."""
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": XP_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, raw_version=raw)
    assert r.returncode != 0 and "cannot compare" in out, out
    for verb in ("detach-role-policy", "delete-policy", "delete-policy-version", "create-policy"):
        assert not calls_of(log, verb), (verb, log)
    assert state(tmp_path)["policies"]["pfx-r-scoped"]["docs"] == {"v1": XP_DOC}


def test_mp_invalid_desired_document_is_fatal_before_any_aws_call(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{bad")
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": XP_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", str(bad))
    assert r.returncode != 0 and "is not readable JSON" in out, out
    assert log == [], log
    assert state(tmp_path)["policies"]["pfx-r-scoped"]["docs"] == {"v1": XP_DOC}


@pytest.mark.parametrize("fail", [
    "get-policy:pfx-r-scoped", "create-policy:pfx-r-scoped", "attach-role-policy:pfx-r",
])
def test_mp_errors_are_fatal(tmp_path, fail):
    seed_state(tmp_path, roles=["pfx-r"])
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, fail=fail)
    assert r.returncode != 0, out
    # the failing call itself is reported (not a later call failing because of it)
    assert f"ERROR: aws iam {fail.split(':')[0]} failed" in out and "AccessDenied" in out, out



def test_mp_never_touches_inline_policies(tmp_path):
    """No release ever wrote the inline policies the first revisions cleaned up, so ensure must
    not call DeleteRolePolicy: a consumer without iam:DeleteRolePolicy must still pass."""
    seed_state(tmp_path, roles=["pfx-r"], inline={"pfx-r": ["other"]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, fail="delete-role-policy:pfx-r")
    assert r.returncode == 0, out
    assert not calls_of(log, "delete-role-policy"), log
    assert state(tmp_path)["inline"]["pfx-r"] == ["other"]
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, "crossplane-provider-scoped")
    assert r.returncode == 2 and "usage" in out, out  # the legacy argument is gone


def test_mp_missing_role_is_fatal(tmp_path):
    seed_state(tmp_path)
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode != 0 and "role pfx-r does not exist" in out, out
    assert not calls_of(log, "create-policy"), log  # no orphan policy for a missing role
    assert state(tmp_path)["policies"] == {}



def sha8(doc):
    import hashlib
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:8]


ALT_POL = f"pfx-r-scoped-{sha8(XP_DOC)}"
OLD_DOC = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}


def test_mp_drift_attaches_the_new_policy_before_removing_the_old(tmp_path):
    """No window without a scoped policy: the new document is created under the second name and
    attached, and only then is the old one detached and deleted. No CreatePolicyVersion."""
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": [OLD_DOC, OLD_DOC, OLD_DOC]},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    ops = [c.split()[2] for c in log if c.split()[2] in (
        "detach-role-policy", "delete-policy-version", "delete-policy", "create-policy", "attach-role-policy")]
    assert ops == ["create-policy", "attach-role-policy", "detach-role-policy",
                   "delete-policy-version", "delete-policy-version", "delete-policy"], ops
    assert f"--policy-name {ALT_POL} " in calls_of(log, "create-policy")[0] + " ", log
    assert ALT_POL in calls_of(log, "attach-role-policy")[0], log
    s = state(tmp_path)
    assert s["policies"] == {ALT_POL: {"default": "v1", "docs": {"v1": XP_DOC}}}
    assert s["attached"]["pfx-r"] == [arn(ALT_POL)]
    assert not calls_of(log, "create-policy-version")
    assert len(ALT_POL) <= 128


def test_mp_role_always_holds_a_scoped_policy_during_drift(tmp_path):
    """Replay the call log against the attachments: after every call the role has one."""
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    held = {"pfx-r-scoped"}
    for c in log:
        op, last = c.split()[2], c.split()[-1].rsplit("/", 1)[-1]
        if op == "attach-role-policy":
            held.add(last)
        elif op == "detach-role-policy":
            held.discard(last)
        assert held, (c, log)


def test_mp_drift_alternates_back_to_the_base_name_and_converges(tmp_path):
    """Second drift: the policy is under the second name, the base name is free, so the new
    document goes back to the base name. A re-run with no change is attach-only."""
    seed_state(tmp_path, roles=["pfx-r"], policies={f"pfx-r-scoped-{sha8(OLD_DOC)}": OLD_DOC},
               attached={"pfx-r": [arn(f"pfx-r-scoped-{sha8(OLD_DOC)}")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert list(s["policies"]) == ["pfx-r-scoped"] and s["policies"]["pfx-r-scoped"]["docs"] == {"v1": XP_DOC}
    assert s["attached"]["pfx-r"] == [arn("pfx-r-scoped")]
    n = len(log)
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    new = log[n:]
    for verb in ("create-policy", "delete-policy", "detach-role-policy"):
        assert not calls_of(new, verb), (verb, new)
    assert state(tmp_path)["attached"]["pfx-r"] == [arn("pfx-r-scoped")]


def test_mp_failed_create_in_drift_keeps_the_old_policy_and_converges(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, fail=f"create-policy:{ALT_POL}")
    assert r.returncode != 0 and "ERROR: aws iam create-policy failed" in out, out
    s = state(tmp_path)
    assert s["attached"]["pfx-r"] == [arn("pfx-r-scoped")] and s["policies"]["pfx-r-scoped"]["docs"] == {"v1": OLD_DOC}
    assert not calls_of(log, "detach-role-policy") and not calls_of(log, "delete-policy"), log
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert s["attached"]["pfx-r"] == [arn(ALT_POL)] and list(s["policies"]) == [ALT_POL]


def test_mp_failed_attach_in_drift_keeps_the_old_policy_and_converges(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, fail=f"attach-role-policy:{ALT_POL}")
    assert r.returncode != 0, out
    assert state(tmp_path)["attached"]["pfx-r"] == [arn("pfx-r-scoped")]
    n = len((tmp_path / "calls.log").read_text().splitlines())
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    assert not calls_of(log[n:], "create-policy"), log[n:]  # the unattached new one is reused
    s = state(tmp_path)
    assert s["attached"]["pfx-r"] == [arn(ALT_POL)] and list(s["policies"]) == [ALT_POL]


def test_mp_failed_delete_of_the_old_policy_keeps_it_attached_and_fails(tmp_path):
    """The old policy is also attached to another role, so DeletePolicy fails (DeleteConflict).
    The new policy stays attached, the old one is attached again so the next run sees it, and
    the run fails. Once the other attachment is gone, the next run removes it."""
    seed_state(tmp_path, roles=["pfx-r", "other"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")], "other": [arn("pfx-r-scoped")]})
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode != 0 and "DeleteConflict" in out and "could not remove the older scoped policy" in out, out
    s = state(tmp_path)
    assert sorted(s["attached"]["pfx-r"]) == sorted([arn(ALT_POL), arn("pfx-r-scoped")])
    assert s["policies"]["pfx-r-scoped"]["docs"] == {"v1": OLD_DOC}
    s["attached"]["other"] = []
    (tmp_path / "state.json").write_text(json.dumps(s))
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert s["attached"]["pfx-r"] == [arn(ALT_POL)] and list(s["policies"]) == [ALT_POL]


def test_mp_failed_delete_does_not_attach_an_old_policy_the_role_never_had(tmp_path):
    """The old base-name policy exists but is attached only to another role: the failed delete
    must not attach it to this role."""
    seed_state(tmp_path, roles=["pfx-r", "other"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"other": [arn("pfx-r-scoped")]})
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode != 0 and "DeleteConflict" in out, out
    assert state(tmp_path)["attached"]["pfx-r"] == [arn(ALT_POL)]


def test_mp_second_name_with_a_foreign_document_is_fatal(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": OLD_DOC, ALT_POL: OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE)
    assert r.returncode != 0 and "exists with another document" in out, out
    assert not calls_of(log, "detach-role-policy") and not calls_of(log, "create-policy"), log


def test_mp_denied_attached_read_warns_and_still_converges_by_name(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": OLD_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, _ = mp(tmp_path, "ensure", ACCT, "pfx", "pfx-r", DOC_FILE, fail="list-attached-role-policies:pfx-r")
    assert r.returncode == 0 and "could not list the policies attached to pfx-r" in out, out
    s = state(tmp_path)
    assert s["attached"]["pfx-r"] == [arn(ALT_POL)] and list(s["policies"]) == [ALT_POL]


def test_mp_name_too_long_is_fatal_before_any_write(tmp_path):
    role = "pfx-" + "r" * 120
    seed_state(tmp_path, roles=[role])
    r, out, log = mp(tmp_path, "ensure", ACCT, "pfx", role, DOC_FILE)
    assert r.returncode != 0 and "longer than 128 characters" in out, out
    assert log == [], log


def test_mp_delete_removes_both_names(tmp_path):
    other = f"pfx-r-scoped-{sha8(OLD_DOC)}"
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": [OLD_DOC, XP_DOC], other: OLD_DOC},
               attached={"pfx-r": [arn(other)]})
    r, out, log = mp(tmp_path, "delete", ACCT, "pfx", "pfx-r")
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert s["policies"] == {} and s["attached"]["pfx-r"] == []


def test_mp_delete_detaches_prunes_versions_and_deletes(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"], policies={"pfx-r-scoped": [XP_DOC, XP_DOC, XP_DOC]},
               attached={"pfx-r": [arn("pfx-r-scoped")]})
    r, out, log = mp(tmp_path, "delete", ACCT, "pfx", "pfx-r")
    assert r.returncode == 0, out
    assert state(tmp_path)["policies"] == {}
    assert state(tmp_path)["attached"]["pfx-r"] == []
    assert len(calls_of(log, "delete-policy-version")) == 2


def test_mp_delete_absent_is_a_noop(tmp_path):
    seed_state(tmp_path, roles=["pfx-r"])
    r, out, log = mp(tmp_path, "delete", ACCT, "pfx", "pfx-r")
    assert r.returncode == 0, out
    assert not calls_of(log, "delete-policy")


def test_mp_delete_refuses_a_policy_attached_elsewhere(tmp_path):
    seed_state(tmp_path, roles=["pfx-r", "other"], policies={"pfx-r-scoped": XP_DOC},
               attached={"pfx-r": [arn("pfx-r-scoped")], "other": [arn("pfx-r-scoped")]})
    r, out, _ = mp(tmp_path, "delete", ACCT, "pfx", "pfx-r")
    assert r.returncode != 0 and "DeleteConflict" in out, out
    assert state(tmp_path)["attached"]["other"] == [arn("pfx-r-scoped")]


# The real Taskfile blocks under go-task

@needs_task
def test_bootstrap_default_creates_managed_policy_and_no_admin(tmp_path):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "bootstrap")
    assert r.returncode == 0, out
    assert calls_of(log, "create-role"), log
    attaches = calls_of(log, "attach-role-policy")
    assert not [a for a in attaches if ADMIN_ARN.search(a)], attaches
    assert not calls_of(log, "put-role-policy"), log
    s = state(tmp_path)
    assert s["policies"][HUB_POL]["docs"] == {"v1": XP_DOC}
    assert s["attached"]["hub-crossplane-provider"] == [arn(HUB_POL)]
    pia = [c for c in log if "create-pod-identity-association" in c]
    assert len(pia) == 2 and all("role/hub-crossplane-provider" in c for c in pia), pia


@needs_task
def test_bootstrap_detaches_legacy_administrator_access(tmp_path):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "bootstrap", existing="hub-crossplane-provider",
                      attached="arn:aws:iam::aws:policy/AdministratorAccess")
    assert r.returncode == 0, out
    assert not calls_of(log, "create-role")
    det = [d for d in calls_of(log, "detach-role-policy") if "policy/AdministratorAccess" in d]
    assert len(det) == 1, log


def test_scope_task_is_not_gated_and_runs_before_bootstrap():
    """hub:bootstrap-crossplane-identity is skipped while both PIAs exist. The scoping must not
    live behind that gate, or a live hub keeps AdministratorAccess and never gets a later change
    of the policy document."""
    with open(KRO) as f:
        tasks = yaml.safe_load(f)["tasks"]
    scope = tasks["hub:crossplane-provider-role:apply"]
    assert "status" not in scope and "sources" not in scope and "generates" not in scope
    assert "managed-policy.sh" not in "".join(
        c if isinstance(c, str) else c.get("cmd", "") for c in tasks["hub:bootstrap-crossplane-identity"]["cmds"])
    for name, t in tasks.items():
        order = [c["task"] for c in t.get("cmds", []) if isinstance(c, dict) and "task" in c]
        if "hub:bootstrap-crossplane-identity" in order:
            assert order.index("hub:crossplane-provider-role") < order.index("hub:bootstrap-crossplane-identity"), name


@needs_task
def test_scope_runs_on_a_live_hub_whose_pias_exist(tmp_path, monkeypatch):
    """Both PIAs exist (bootstrap would be skipped) and the role keeps AdministratorAccess: the
    ungated scope task still attaches the scoped policy and detaches Admin."""
    monkeypatch.setenv("FAKE_PIA", "1")
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "scope", existing="hub-crossplane-provider",
                      attached="arn:aws:iam::aws:policy/AdministratorAccess")
    assert r.returncode == 0, out
    assert state(tmp_path)["attached"]["hub-crossplane-provider"] == [arn(HUB_POL)]
    assert len([d for d in calls_of(log, "detach-role-policy") if "policy/AdministratorAccess" in d]) == 1, log


@needs_task
def test_scope_applies_a_changed_policy_document_to_a_live_hub(tmp_path):
    b = harness(tmp_path)
    old = {"Version": "2012-10-17", "Statement": []}
    seed_state(tmp_path, roles=["hub-crossplane-provider"], policies={HUB_POL: old},
               attached={"hub-crossplane-provider": [arn(HUB_POL)]})
    r, out, _ = run(tmp_path, b, "scope")
    assert r.returncode == 0, out
    s = state(tmp_path)
    new = f"{HUB_POL}-{sha8(XP_DOC)}"
    assert s["policies"] == {new: {"default": "v1", "docs": {"v1": XP_DOC}}}, s["policies"]
    assert s["attached"]["hub-crossplane-provider"] == [arn(new)]


@needs_task
def test_scope_skips_a_bring_your_own_role(tmp_path):
    b = harness(tmp_path)
    byo = f"arn:aws:iam::{ACCT}:role/cfn-crossplane"
    r, out, log = run(tmp_path, b, "scope", f"CROSSPLANE_PROVIDER_ROLE_ARN={byo}", existing="cfn-crossplane")
    assert r.returncode == 0, out
    # read-only: only the check for a default role left by an earlier install
    assert [c.split()[2] for c in log if " iam " in c] == ["get-role"], log
    assert "still exists" not in out, out


@needs_task
def test_scope_with_byo_warns_when_the_default_role_is_still_there(tmp_path):
    """An existing hub upgraded with a BYO ARN: its PIAs still point at the default role, which
    keeps its policies. The task does not touch it, but must say so."""
    b = harness(tmp_path)
    byo = f"arn:aws:iam::{ACCT}:role/cfn-crossplane"
    r, out, log = run(tmp_path, b, "scope", f"CROSSPLANE_PROVIDER_ROLE_ARN={byo}",
                      existing="cfn-crossplane hub-crossplane-provider",
                      attached="arn:aws:iam::aws:policy/AdministratorAccess")
    assert r.returncode == 0, out
    assert "hub-crossplane-provider still exists" in out and "bring-your-own role" in out, out
    for verb in ("create-policy", "attach-role-policy", "detach-role-policy", "create-role"):
        assert not calls_of(log, verb), (verb, log)


@needs_task
def test_bootstrap_byo_role_is_used_as_is(tmp_path):
    b = harness(tmp_path)
    byo = f"arn:aws:iam::{ACCT}:role/cfn-crossplane"
    r, out, log = run(tmp_path, b, "bootstrap", f"CROSSPLANE_PROVIDER_ROLE_ARN={byo}", existing="cfn-crossplane")
    assert r.returncode == 0, out
    for verb in ("create-role", "put-role-policy", "attach-role-policy", "detach-role-policy",
                 "create-policy", "get-policy"):
        assert not calls_of(log, verb), (verb, log)
    pia = [c for c in log if "create-pod-identity-association" in c]
    assert len(pia) == 2 and all(byo in c for c in pia), pia


@needs_task
@pytest.mark.parametrize("byo,existing,msg", [
    ("arn:aws:iam::222222222222:role/cfn-crossplane", "cfn-crossplane", "is not an IAM role ARN in account"),
    (f"arn:aws:iam::{ACCT}:role/missing", "", "does not exist"),
])
def test_bootstrap_byo_role_is_validated(tmp_path, byo, existing, msg):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "bootstrap", f"CROSSPLANE_PROVIDER_ROLE_ARN={byo}", existing=existing)
    assert r.returncode != 0 and msg in out, out
    assert not [c for c in log if "create-pod-identity-association" in c]


@needs_task
def test_mgmt_default_no_iam_full_access(tmp_path):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "mgmt")
    assert r.returncode == 0, out
    created = calls_of(log, "create-role")
    assert len(created) == 9, created
    attaches = calls_of(log, "attach-role-policy")
    assert attaches and not [a for a in attaches if ADMIN_ARN.search(a)], attaches
    assert any("AmazonS3FullAccess" in a for a in attaches)  # other services unchanged
    s = state(tmp_path)
    assert s["attached"]["pfx-cluster-mgmt-iam"] == [arn(MGMT_POL)], s["attached"]
    assert s["policies"][MGMT_POL]["docs"] == {"v1": MGMT_DOC}
    assert not [p for p in calls_of(log, "put-role-policy") if "pfx-cluster-mgmt-iam " in p + " "], log


@needs_task
def test_mgmt_rerun_on_existing_roles_without_policy_converges(tmp_path):
    """A failed earlier run left the 9 roles with no scoped policy: the re-run creates it."""
    b = harness(tmp_path)
    roles = [f"pfx-cluster-mgmt-{s}" for s in ("ec2", "eks", "iam", "ecr", "s3", "dynamodb", "secretsmanager", "rds", "sqs")]
    seed_state(tmp_path, roles=roles)
    r, out, log = run(tmp_path, b, "mgmt")
    assert r.returncode == 0, out
    assert not calls_of(log, "create-role"), log
    assert state(tmp_path)["attached"]["pfx-cluster-mgmt-iam"] == [arn(MGMT_POL)]
    # and a second run is a no-op for the policy
    r, out, log2 = run(tmp_path, b, "mgmt")
    assert r.returncode == 0, out
    new = log2[len(log):]
    assert not calls_of(new, "create-policy") and not calls_of(new, "delete-policy"), new


@needs_task
def test_mgmt_detaches_legacy_iam_full_access(tmp_path):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "mgmt", existing="pfx-cluster-mgmt-iam",
                      attached="arn:aws:iam::aws:policy/IAMFullAccess")
    assert r.returncode == 0, out
    det = [d for d in calls_of(log, "detach-role-policy") if "IAMFullAccess" in d]
    assert len(det) == 1 and "pfx-cluster-mgmt-iam" in det[0], log


@needs_task
@pytest.mark.parametrize("task,role,legacy", [
    ("scope", "hub-crossplane-provider", "AdministratorAccess"),
    ("mgmt", "pfx-cluster-mgmt-iam", "IAMFullAccess"),
])
def test_denied_attached_policy_read_warns_that_the_legacy_policy_may_stay(tmp_path, task, role, legacy):
    """ListAttachedRolePolicies denied: the legacy policy may still be attached. That read
    failing is not "nothing attached", so the run must say so instead of passing silently."""
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, task, existing=role,
                      attached=f"arn:aws:iam::aws:policy/{legacy}",
                      fail=f"list-attached-role-policies:{role}")
    assert r.returncode == 0, out
    assert f"could not list the policies attached to {role}: {legacy}, if attached, is left attached" in out, out
    assert not [d for d in calls_of(log, "detach-role-policy") if legacy in d], log


@needs_task
def test_mgmt_byo_roles_are_used_as_is(tmp_path):
    cfg = ("hub:\n  clusterName: hub\n  iam:\n    clusterMgmtRoleArns:\n"
           f"      iam: arn:aws:iam::{ACCT}:role/pfx-cluster-mgmt-iam\n"
           f"      eks: arn:aws:iam::{ACCT}:role/pfx-cluster-mgmt-eks\n")
    b = harness(tmp_path, cfg)
    r, out, log = run(tmp_path, b, "mgmt", existing="pfx-cluster-mgmt-iam pfx-cluster-mgmt-eks")
    assert r.returncode == 0, out
    touched = [c for c in log if re.search(r"--role-name pfx-cluster-mgmt-(iam|eks) ", c + " ")
               and " get-role " not in c and "list-attached" not in c]
    assert not touched, touched
    assert not calls_of(log, "create-policy"), log
    assert len(calls_of(log, "create-role")) == 7, log
    # rds and sqs are not BYO here, so their inline policies are still put
    assert [p for p in calls_of(log, "put-role-policy") if "pfx-cluster-mgmt-rds" in p]
    assert [p for p in calls_of(log, "put-role-policy") if "pfx-cluster-mgmt-sqs" in p]


@needs_task
@pytest.mark.parametrize("byo,existing,msg", [
    (f"arn:aws:iam::{ACCT}:role/cfn-iam", "cfn-iam", "must be arn:aws:iam::"),
    (f"arn:aws:iam::{ACCT}:role/pfx-cluster-mgmt-iam", "", "does not exist"),
])
def test_mgmt_byo_roles_are_validated(tmp_path, byo, existing, msg):
    cfg = f"hub:\n  clusterName: hub\n  iam:\n    clusterMgmtRoleArns:\n      iam: {byo}\n"
    b = harness(tmp_path, cfg)
    r, out, log = run(tmp_path, b, "mgmt", existing=existing)
    assert r.returncode != 0 and msg in out, out
    assert not calls_of(log, "create-role"), log


@needs_task
@pytest.mark.parametrize("fail", [f"create-policy:{HUB_POL}", "attach-role-policy:hub-crossplane-provider"])
def test_bootstrap_policy_failure_is_fatal(tmp_path, fail):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "bootstrap", fail=fail)
    assert r.returncode != 0, out
    assert not [c for c in log if "create-pod-identity-association" in c], log


@needs_task
def test_bootstrap_byo_role_read_from_config(tmp_path):
    """The real `sh: yq` global var reads hub.iam.crossplaneProviderRoleArn from config.local.yaml."""
    byo = f"arn:aws:iam::{ACCT}:role/cfn-crossplane"
    cfg = f"hub:\n  clusterName: hub\n  iam:\n    crossplaneProviderRoleArn: {byo}\n"
    b = harness(tmp_path, cfg, real_byo_var=True)
    r, out, log = run(tmp_path, b, "bootstrap", existing="cfn-crossplane")
    assert r.returncode == 0, out
    assert not calls_of(log, "create-role") and not calls_of(log, "create-policy"), log
    pia = [c for c in log if "create-pod-identity-association" in c]
    assert len(pia) == 2 and all(byo in c for c in pia), pia


@needs_task
@pytest.mark.parametrize("fail", [f"create-policy:{MGMT_POL}", "attach-role-policy:pfx-cluster-mgmt-iam"])
def test_mgmt_policy_failure_is_fatal(tmp_path, fail):
    b = harness(tmp_path)
    r, out, log = run(tmp_path, b, "mgmt", fail=fail)
    assert r.returncode != 0, out


SPOKE_ROLES = ["spoke1-CrossplaneEKSProviderRole", "spoke1-CrossplaneIAMProviderRole"]


@needs_task
@pytest.mark.parametrize("taskfile", [KRO, XP])
def test_seed_provider_identity_creates_managed_policies(tmp_path, taskfile):
    b = harness(tmp_path, taskfile=taskfile)
    r, out, log = run(tmp_path, b, "seed")
    assert r.returncode == 0, out
    assert not calls_of(log, "put-role-policy"), log
    s = state(tmp_path)
    for role in SPOKE_ROLES:
        assert s["attached"][role] == [arn(f"pfx-{role}-scoped")], s["attached"]
        assert s["policies"][f"pfx-{role}-scoped"]["docs"] == {"v1": XP_DOC}
    assert not [c for c in log if "--role-name hub-" in c], log  # the hub is excluded


@needs_task
@pytest.mark.parametrize("taskfile", [KRO, XP])
def test_seed_provider_identity_policy_failure_is_fatal(tmp_path, taskfile):
    b = harness(tmp_path, taskfile=taskfile)
    r, out, log = run(tmp_path, b, "seed", fail="create-policy:pfx-spoke1-CrossplaneIAMProviderRole-scoped")
    assert r.returncode != 0, out
    assert not [c for c in log if "create-pod-identity-association" in c], log


@needs_task
def test_kind_crossplane_mgmt_creates_managed_policy_and_no_admin(tmp_path):
    b = harness(tmp_path, taskfile=XP)
    r, out, log = run(tmp_path, b, "mgmt")
    assert r.returncode == 0, out
    attaches = calls_of(log, "attach-role-policy")
    assert not [a for a in attaches if ADMIN_ARN.search(a)], attaches
    s = state(tmp_path)
    assert s["attached"]["pfx-cluster-mgmt-iam"] == [arn(MGMT_POL)]


@needs_task
def test_kind_crossplane_mgmt_policy_failure_is_fatal(tmp_path):
    b = harness(tmp_path, taskfile=XP)
    r, out, log = run(tmp_path, b, "mgmt", fail=f"create-policy:{MGMT_POL}")
    assert r.returncode != 0, out


# Teardown: kind-kro-ack destroy step 6b deletes the scoped managed policies of the roles
# it deletes (detach, non-default versions, delete), before the role itself.

@needs_task
def test_destroy_sweep_deletes_scoped_managed_policies(tmp_path):
    b = harness(tmp_path)
    roles = ["pfx-cluster-mgmt-iam", "pfx-hub-crossplane-provider", "pfx-spoke1-CrossplaneIAMProviderRole"]
    pols = {f"{r}-scoped": [XP_DOC, XP_DOC] for r in roles}
    seed_state(tmp_path, roles=roles, policies=pols, attached={r: [arn(f"{r}-scoped")] for r in roles})
    r, out, log = run(tmp_path, b, "sweep", stub_python=True)
    assert r.returncode == 0, out
    s = state(tmp_path)
    assert s["policies"] == {}, s["policies"]
    for role in roles:
        assert s["attached"][role] == []
        order = [c.split()[2] for c in log if (f"policy/{role}-scoped" in c) or (f"--role-name {role}" in c and " delete-role " in c + " ")]
        assert "delete-policy" in order and order.index("delete-policy") < order.index("delete-role"), order
        assert order.index("delete-policy-version") < order.index("delete-policy"), order
    assert "iam-scoped-policy(6b)" not in ((tmp_path / "private" / "destroy-sweep-failures").read_text()
                                           if (tmp_path / "private" / "destroy-sweep-failures").exists() else "")


@needs_task
def test_destroy_sweep_deletes_a_scoped_policy_under_the_second_name(tmp_path):
    """After a drift the policy is <base>-<sha8>: 6b deletes it before the role too."""
    b = harness(tmp_path)
    alt = f"{MGMT_POL}-{sha8(MGMT_DOC)}"
    seed_state(tmp_path, roles=["pfx-cluster-mgmt-iam"], policies={alt: MGMT_DOC},
               attached={"pfx-cluster-mgmt-iam": [arn(alt)]})
    r, out, log = run(tmp_path, b, "sweep", stub_python=True)
    assert r.returncode == 0, out
    assert state(tmp_path)["policies"] == {}
    order = [c.split()[2] for c in log if f"policy/{alt}" in c or (" delete-role " in c + " ")]
    assert order.index("delete-policy") < order.index("delete-role"), order


@needs_task
def test_destroy_sweep_records_a_failed_scoped_policy_delete(tmp_path):
    b = harness(tmp_path)
    seed_state(tmp_path, roles=["pfx-cluster-mgmt-iam"], policies={MGMT_POL: MGMT_DOC},
               attached={"pfx-cluster-mgmt-iam": [arn(MGMT_POL)]})
    r, out, log = run(tmp_path, b, "sweep", stub_python=True, fail=f"delete-policy:{MGMT_POL}")
    assert "could not delete the scoped managed policy of pfx-cluster-mgmt-iam" in out, out
    assert "iam-scoped-policy(6b)" in (tmp_path / "private" / "destroy-sweep-failures").read_text()


@needs_task
def test_destroy_sweep_skips_bring_your_own_roles(tmp_path):
    """A BYO clusterMgmtRoleArns role must be named <prefix>-cluster-mgmt-<svc>, so it matches the
    6b sweep: destroy must leave it (and its policy) alone, or the next install fails BYO validation."""
    cfg = ("hub:\n  clusterName: hub\n  iam:\n    crossplaneProviderRoleArn: "
           f"arn:aws:iam::{ACCT}:role/pfx-cfn-crossplane\n    clusterMgmtRoleArns:\n"
           f"      iam: arn:aws:iam::{ACCT}:role/pfx-cluster-mgmt-iam\n")
    b = harness(tmp_path, cfg)
    roles = ["pfx-cluster-mgmt-iam", "pfx-cluster-mgmt-eks", "pfx-cfn-crossplane"]
    seed_state(tmp_path, roles=roles, policies={MGMT_POL: MGMT_DOC},
               attached={"pfx-cluster-mgmt-iam": [arn(MGMT_POL)]})
    r, out, log = run(tmp_path, b, "sweep", stub_python=True)
    assert r.returncode == 0, out
    deleted = [c.split()[-1] for c in calls_of(log, "delete-role")]
    assert deleted == ["pfx-cluster-mgmt-eks"], deleted
    assert state(tmp_path)["attached"]["pfx-cluster-mgmt-iam"] == [arn(MGMT_POL)]
    assert "bring-your-own" in out, out


def test_destroy_role_loop_deletes_the_scoped_policy_before_the_role():
    body = block("destroy", destroy_index())
    sixb = body[body.index("6b. ALL remaining"):body.index("6b2.")]
    assert sixb.index('managed-policy.sh" delete') < sixb.index("aws iam delete-role --role-name"), sixb


# ------------------------------------------------------------------ 4. config schema

def test_schema_hub_iam_rejects_unknown_keys():
    jsonschema = pytest.importorskip("jsonschema")
    with open(SCHEMA) as f:
        iam = json.load(f)["properties"]["hub"]["properties"]["iam"]
    jsonschema.validate({"crossplaneProviderRoleArn": "", "clusterMgmtRoleArns": {"iam": "x"}}, iam)
    for bad in ({"crossplaneProviderRoleARN": "x"}, {"clusterMgmtRoleArns": {"iamm": "x"}}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, iam)


@pytest.mark.skipif(not shutil.which("shellcheck"), reason="shellcheck not on PATH")
@pytest.mark.parametrize("taskfile,task,index", [
    (KRO, "hub:crossplane-provider-role:apply", 0),
    (KRO, "hub:bootstrap-crossplane-identity", 1), (KRO, "hub:create-mgmt-roles:apply", 1),
    (KRO, "spokes:seed-provider-identity", 0),
    (XP, "hub:create-mgmt-roles:apply", 1), (XP, "spokes:seed-provider-identity", 0)])
def test_blocks_shellcheck(tmp_path, taskfile, task, index):
    # go-task templates are not shell; replace them with a variable first (a literal word
    # would trip SC2157 on `[ -z "{{.VAR}}" ]` guards).
    body = re.sub(r"\{\{[^}]*\}\}", "${X}", block(task, index, taskfile))
    p = tmp_path / "b.sh"
    p.write_text("#!/bin/bash\n" + body)
    r = subprocess.run(["shellcheck", "-S", "error", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


@pytest.mark.skipif(not shutil.which("shellcheck"), reason="shellcheck not on PATH")
def test_managed_policy_script_shellcheck():
    r = subprocess.run(["shellcheck", "-s", "sh", MP], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_kro_ack_crossplane_provider_path_never_attaches_admin():
    """Integration of the scoped policy (#1292) and the apply/verify split (#1296): no
    attach-role-policy of AdministratorAccess is left in the kind-kro-ack Taskfile, and
    hub:crossplane-provider-role:apply ensures the scoped policy instead."""
    with open(KRO) as f:
        text = f.read()
    # Logical lines: a `\`-continued attach (`attach-role-policy ... \` then
    # `--policy-arn .../AdministratorAccess`) is one command.
    for line in logical_lines_of(text):
        if "attach-role-policy" in line and "detach-role-policy" not in line:
            assert "AdministratorAccess" not in line, line
    with open(KRO) as f:
        tasks = yaml.safe_load(f)["tasks"]
    apply_cmds = "".join(c if isinstance(c, str) else c.get("cmd", "") for c in tasks["hub:crossplane-provider-role:apply"]["cmds"])
    assert "managed-policy.sh\" ensure" in apply_cmds
