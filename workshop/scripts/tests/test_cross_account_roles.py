"""scripts/create-cross-account-roles.sh --target-only, run against a stub aws CLI.

The script creates the <prefix>-cluster-mgmt-<service> roles in a spoke account. Every
service the hub's IAMRoleSelectors route to must get its role, including sqs (the
DevlakeSpokeQueue's queue is created in the spoke's account), and the loop must not stop
part-way under set -u.
"""
import json
import os
import shutil
import subprocess

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SCRIPT = os.path.join(REPO, "scripts", "create-cross-account-roles.sh")
TARGET, HUB = "222222222222", "111111111111"


def _bash4():
    # The script uses associative arrays (bash 4+); macOS /bin/bash is 3.2.
    for cand in (os.environ.get("BASH4"), shutil.which("bash"), "/opt/homebrew/bin/bash", "/usr/local/bin/bash"):
        if cand and os.path.exists(cand):
            v = subprocess.run([cand, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout.strip()
            if v.isdigit() and int(v) >= 4:
                return cand
    return None


BASH = _bash4()
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash 4+ (associative arrays)")

STUB = """#!/usr/bin/env bash
printf '%s\\036' "$*" >> "$AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo "$STUB_ACCOUNT" ;;
  "iam get-role") exit 254 ;;
esac
exit 0
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(STUB)
    (bin_dir / "aws").chmod(0o755)
    log = tmp_path / "aws.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", AWS_LOG=str(log),
               STUB_ACCOUNT=TARGET, HUB_ACCOUNT_ID=HUB, RESOURCE_PREFIX="peeks")
    r = subprocess.run([BASH, SCRIPT, "--target-only"], env=env, capture_output=True, text=True)
    return r, [c for c in log.read_text().split("\x1e") if c]


def _policies(calls):
    out = {}
    for c in calls:
        if c.startswith("iam put-role-policy"):
            args = c.split()
            role = args[args.index("--role-name") + 1]
            doc = c.split("--policy-document ", 1)[1]
            out[role] = json.loads(doc)
    return out


def test_every_service_gets_its_role_without_stopping(run):
    r, calls = run
    assert r.returncode == 0, r.stderr
    created = {c.split("--role-name ")[1].split()[0] for c in calls if c.startswith("iam create-role")}
    assert created == {f"peeks-cluster-mgmt-{s}" for s in
                       ("ec2", "eks", "iam", "ecr", "s3", "dynamodb", "secretsmanager", "rds", "sqs")}


def test_sqs_role_may_manage_this_accounts_dora_queues_only(run):
    _, calls = run
    (stmt,) = _policies(calls)["peeks-cluster-mgmt-sqs"]["Statement"]
    assert stmt["Resource"] == f"arn:aws:sqs:*:{TARGET}:peeks-dora-*"
    assert all(a.startswith("sqs:") and a != "sqs:*" for a in stmt["Action"])
    # No account-wide managed policy (AmazonSQSFullAccess) on the role.
    assert not [c for c in calls if c.startswith("iam attach-role-policy") and "cluster-mgmt-sqs" in c]


def test_rds_role_gets_no_policy_here(run):
    # Only the sqs role is added for DORA; granting rds more in cross-account spokes is
    # out of scope (review).
    _, calls = run
    rds = [c for c in calls if "cluster-mgmt-rds" in c and c.split()[:2] in (["iam", "attach-role-policy"], ["iam", "put-role-policy"])]
    assert rds == []


def test_roles_trust_only_the_hubs_ack_roles(run):
    _, calls = run
    trust = json.loads(next(c for c in calls if c.startswith("iam create-role") and "cluster-mgmt-sqs" in c)
                       .split("--assume-role-policy-document ", 1)[1].split(" --no-cli-pager")[0])
    (stmt,) = trust["Statement"]
    assert stmt["Principal"] == {"AWS": f"arn:aws:iam::{HUB}:root"}
    assert all(a.startswith(f"arn:aws:iam::{HUB}:role/peeks-") for a in stmt["Condition"]["ArnLike"]["aws:PrincipalArn"])
