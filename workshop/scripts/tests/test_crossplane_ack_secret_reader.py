"""Hermetic test for kind-crossplane hub:seed: the hub ACK capability role must get
AmazonEKSSecretReaderPolicy (cluster scope), as kind-kro-ack hub:seed does.

Without it the ACK secretsmanager controller cannot read <spoke>/config ("kubernetes secret
not found"), so no spoke is registered as an Argo CD cluster on a kind-crossplane hub.

The shell block runs with bash against a fake `aws`. No cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_crossplane_ack_secret_reader.py -q
"""
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")
if not shutil.which("bash"):
    pytest.skip("bash not available", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PROVIDERS = os.path.join(REPO, "cluster-providers")
POLICY = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSSecretReaderPolicy"


def _seed_cmds(provider):
    path = os.path.join(PROVIDERS, provider, "Taskfile.yaml")
    return yaml.safe_load(open(path))["tasks"]["hub:seed"]["cmds"]


def _text(c):
    return c if isinstance(c, str) else (c.get("cmd") or "") if isinstance(c, dict) else ""


def _index(cmds, pred):
    for i, c in enumerate(cmds):
        if pred(c):
            return i
    return -1


def _block():
    cmds = _seed_cmds("kind-crossplane")
    b = [_text(c) for c in cmds if "AmazonEKSSecretReaderPolicy" in _text(c)]
    assert len(b) == 1, "kind-crossplane hub:seed must grant AmazonEKSSecretReaderPolicy once"
    b = (b[0].replace("{{.HUB_CLUSTER_NAME}}", "hub").replace("{{.AWS_REGION}}", "r-1")
         .replace("{{.AWS_ACCOUNT_ID}}", "000000000000"))
    assert "{{" not in b, b
    return b


def _run(tmp_path, describe_rc=0, describe_out="", associate_rc=0):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "aws").write_text(
        '#!/usr/bin/env bash\n'
        'echo "$*" >> "$T/calls"\n'
        'case "$*" in\n'
        f'  *describe-capability*) printf "%s\\n" "{describe_out}"; exit {describe_rc};;\n'
        f'  *associate-access-policy*) exit {associate_rc};;\n'
        'esac\nexit 0\n')
    os.chmod(bin_ / "aws", 0o755)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", T=str(tmp_path))
    r = subprocess.run(["bash", "-e", "-c", _block()], env=env, capture_output=True, text=True,
                       timeout=30)
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return r, [c for c in calls if "associate-access-policy" in c]


def _arg(call, flag):
    parts = call.split()
    return parts[parts.index(flag) + 1]


def test_grant_runs_after_capabilities_and_before_secrets_seed():
    cmds = _seed_cmds("kind-crossplane")
    caps = _index(cmds, lambda c: "capabilities.eks.aws.upbound.io" in _text(c))
    grant = _index(cmds, lambda c: "AmazonEKSSecretReaderPolicy" in _text(c))
    seed = _index(cmds, lambda c: isinstance(c, dict) and c.get("task") == "secrets-manager:seed")
    assert -1 < caps < grant < seed, (caps, grant, seed)


def test_associates_secret_reader_to_the_capability_role(tmp_path):
    role = "arn:aws:iam::000000000000:role/custom-ack-role"
    r, calls = _run(tmp_path, describe_out=role)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(calls) == 1, calls
    assert _arg(calls[0], "--principal-arn") == role
    assert _arg(calls[0], "--policy-arn") == POLICY
    assert _arg(calls[0], "--access-scope") == "type=cluster"
    assert _arg(calls[0], "--cluster-name") == "hub"


def test_falls_back_to_the_composition_role_name(tmp_path):
    r, calls = _run(tmp_path, describe_rc=254, describe_out="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _arg(calls[0], "--principal-arn") == \
        "arn:aws:iam::000000000000:role/hub-ack-capability-role"


def test_failure_warns_and_does_not_abort_seed(tmp_path):
    # Same non-fatal contract as kind-kro-ack, but the message must not claim success.
    r, _ = _run(tmp_path, describe_out="arn:aws:iam::000000000000:role/x", associate_rc=255)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "✓" not in r.stdout
    assert "Could not associate AmazonEKSSecretReaderPolicy" in r.stderr


def test_composition_role_name_matches_fallback():
    comp = open(os.path.join(REPO, "gitops", "abstractions", "crossplane", "platform-cluster",
                             "templates", "composition.yaml")).read()
    assert re.search(r'fmt: "%s-ack-capability-role"', comp)


@pytest.mark.parametrize("provider", ["kind-kro-ack", "kind-crossplane"])
def test_both_providers_grant_secret_reader(provider):
    assert any(POLICY in _text(c) for c in _seed_cmds(provider)), provider
