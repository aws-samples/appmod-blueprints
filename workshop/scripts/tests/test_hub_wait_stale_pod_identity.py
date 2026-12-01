"""hub:wait-for-eks, retried install: pod identity associations a previous build created block
this kind cluster's ACK (eks-controller 1.13 cannot adopt them: its ReadOne needs the
associationID). The wait deletes the live association behind a CR that ACK never created and that
reports ResourceInUseException, so ACK recreates it; it never touches a CR ACK already holds.

Runs the reconcile snippet of the real task with fake kubectl/aws.

Run:  python -m pytest workshop/scripts/tests/test_hub_wait_stale_pod_identity.py -q
"""
import json
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _snippet():
    doc = yaml.safe_load(open(os.path.join(REPO, "cluster-providers", "kind-kro-ack", "Taskfile.yaml")))
    cmd = doc["tasks"]["hub:wait-for-eks"]["cmds"][0]
    start = cmd.index("STUCK=$(kubectl get podidentityassociations")
    end = cmd.index("\n    done\n", start) + len("\n    done\n")
    return (cmd[start:end].replace("{{.HUB_CLUSTER_NAME}}", "acme-hub").replace("{{.AWS_REGION}}", "us-west-2")
            .replace("{{.C_INFO}}", "").replace("{{.C_RESET}}", ""))


def _cr(name, ns, sa, assoc_id=None, msg=None):
    st = {"conditions": [{"type": "ACK.Recoverable", "status": "True", "message": msg}] if msg else []}
    if assoc_id:
        st["associationID"] = assoc_id
    return {"metadata": {"name": name}, "spec": {"clusterName": "acme-hub", "namespace": ns, "serviceAccount": sa}, "status": st}


FAKE_AWS = r"""#!/bin/sh
echo "aws $*" >> "$LOG"
case "$1 $2" in
  "eks list-pod-identity-associations") echo "a-live$(echo "$*" | sed -n 's/.*--service-account \([^ ]*\).*/\1/p')" ;;
esac
exit 0
"""


def _run(tmp_path, items):
    b = tmp_path / "bin"
    b.mkdir()
    (tmp_path / "crs.json").write_text(json.dumps({"items": items}))
    (b / "kubectl").write_text(f'#!/bin/sh\ncat {tmp_path / "crs.json"}\n')
    (b / "aws").write_text(FAKE_AWS)
    for f in ("kubectl", "aws"):
        (b / f).chmod(0o755)
    (tmp_path / "log").write_text("")
    env = dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", LOG=str(tmp_path / "log"))
    r = subprocess.run(["bash", "-ec", _snippet()], env=env, capture_output=True, text=True, timeout=30)
    return r, (tmp_path / "log").read_text()


needs_jq = pytest.mark.skipif(not shutil.which("jq"), reason="needs jq")


@needs_jq
def test_deletes_only_the_association_behind_a_stuck_cr(tmp_path):
    r, log = _run(tmp_path, [
        _cr("stuck", "external-secrets", "external-secrets-sa",
            msg="ResourceInUseException: Association already exists: a-j2wn"),
        _cr("held", "kube-system", "cni-metrics-helper", assoc_id="a-held",
            msg="ResourceInUseException: Association already exists"),  # ACK holds it: never touched
        _cr("pending", "kyverno", "policy-reporter"),                       # no error yet: left alone
    ])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "delete-pod-identity-association --cluster-name acme-hub --association-id a-liveexternal-secrets-sa" in log
    assert log.count("delete-pod-identity-association") == 1, log
    assert "cni-metrics-helper" not in log and "policy-reporter" not in log


@needs_jq
def test_healthy_rerun_does_nothing(tmp_path):
    r, log = _run(tmp_path, [_cr("a", "external-secrets", "external-secrets-sa", assoc_id="a-1")])
    assert r.returncode == 0 and log == "", log


@needs_jq
def test_no_crs_yet_does_nothing(tmp_path):
    r, log = _run(tmp_path, [])
    assert r.returncode == 0 and log == "", log
