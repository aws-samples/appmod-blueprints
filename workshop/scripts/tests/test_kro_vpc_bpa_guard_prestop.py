"""Hermetic tests: the kro Vpc graph's BPA exclusion guard preStop.

The preStop is extracted from rg-vpc.yaml and run under bash with stub `curl`,
`aws` and `sleep` on PATH. It must:
- read deletionPolicy from the live instance, not from its own env;
- delete both exclusions when the instance is deleted (policy delete) or the flag is off;
- keep them on retain, on a 404, and when the instance is not being deleted;
- request every delete before it polls, so a slow first delete does not hold back
  the second one.

No cluster, no AWS, no real sleeping.

Run:  python -m pytest workshop/scripts/tests/test_kro_vpc_bpa_guard_prestop.py -q
"""
import json
import os
import stat
import subprocess

import pytest
import yaml

RG = os.path.join(
    os.path.dirname(__file__), "..", "..", "..",
    "gitops/addons/charts/kro/resource-groups/manifests/eks/rg-vpc.yaml",
)


def _guard():
    with open(RG) as f:
        doc = yaml.safe_load(f)
    for res in doc["spec"]["resources"]:
        if res["id"] == "vpcBpaExclusionGuard":
            return res["template"]["spec"]["containers"][0]
    raise AssertionError("vpcBpaExclusionGuard not found")


def _write_exe(path, body):
    with open(path, "w") as f:
        f.write("#!/bin/bash\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


def _run(tmp_path, code, instance, slow_polls=0, compact=True):
    """Run the preStop; return the ordered list of stub aws calls and the output.

    compact=True writes the JSON the way the API server returns it (no spaces)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "aws.log"
    log.touch()
    inst = tmp_path / "instance.json"
    fixture = tmp_path / "fixture.json"
    seps = (",", ":") if compact else (", ", ": ")
    fixture.write_text(json.dumps(instance, separators=seps) if instance is not None else "{}")
    _write_exe(bin_dir / "curl", f"""
out=""
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
cp "{fixture}" "$out"
printf '%s' "{code}"
""")
    # ex-a stays delete-in-progress for slow_polls describes after its delete; ex-b
    # completes at once.
    _write_exe(bin_dir / "aws", f"""
echo "$*" >> "{log}"
case "$*" in
  *--filters*) echo "ex-a ex-b" ;;
  *delete-vpc-block-public-access-exclusion*) ;;
  *"--exclusion-ids ex-a"*)
    n=$(grep -c -- '--exclusion-ids ex-a' "{log}")
    if [ "$n" -le {slow_polls} ]; then echo delete-in-progress; else echo delete-complete; fi ;;
  *"--exclusion-ids ex-b"*) echo delete-complete ;;
esac
""")
    _write_exe(bin_dir / "sleep", "exit 0\n")

    container = _guard()
    env_names = {e["name"] for e in container["env"]}
    assert "DELETION_POLICY" not in env_names
    script = container["lifecycle"]["preStop"]["exec"]["command"][2]
    script = script.replace("exec >/proc/1/fd/1 2>&1\n", "")
    script = script.replace("/tmp/instance.json", str(inst))
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "VPC_ID": "vpc-1",
        "AWS_REGION": "us-west-2",
        "CLUSTER": "spoke",
        "INSTANCE": "spoke",
        "INSTANCE_NAMESPACE": "spoke",
        # A stale env value must not matter any more.
        "DELETION_POLICY": "delete",
    }
    res = subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                         text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr
    return log.read_text().splitlines(), res.stdout


def _instance(policy="delete", deleting=True, flag=True):
    meta = {"name": "spoke", "namespace": "spoke"}
    if deleting:
        meta["deletionTimestamp"] = "2026-12-07T00:00:00Z"
    return {"metadata": meta,
            "spec": {"deletionPolicy": policy, "vpcBlockPublicAccessExclusion": flag}}


def _deletes(calls):
    return [c for c in calls if c.startswith("ec2 delete-vpc-block-public-access-exclusion")]


@pytest.mark.parametrize("compact", [True, False])
def test_retain_on_live_instance_keeps_both(tmp_path, compact):
    calls, out = _run(tmp_path, "200", _instance(policy="retain"), compact=compact)
    assert _deletes(calls) == []
    assert "deletionPolicy retain" in out


def test_delete_policy_deletes_both(tmp_path):
    calls, _ = _run(tmp_path, "200", _instance(policy="delete"))
    assert len(_deletes(calls)) == 2


def test_flag_off_deletes_both_even_with_retain(tmp_path):
    calls, _ = _run(tmp_path, "200", _instance(policy="retain", deleting=False, flag=False))
    assert len(_deletes(calls)) == 2


def test_404_keeps_both(tmp_path):
    calls, _ = _run(tmp_path, "404", None)
    assert calls == []


def test_not_deleting_keeps_both(tmp_path):
    calls, _ = _run(tmp_path, "200", _instance(deleting=False))
    assert calls == []


def test_api_error_keeps_both(tmp_path):
    calls, _ = _run(tmp_path, "403", None)
    assert calls == []


def test_both_deletes_requested_before_polling_a_slow_first(tmp_path):
    calls, out = _run(tmp_path, "200", _instance(), slow_polls=20)
    idx = [i for i, c in enumerate(calls) if "delete-vpc-block-public-access-exclusion" in c]
    first_poll = next(i for i, c in enumerate(calls) if "--exclusion-ids" in c)
    assert len(idx) == 2 and max(idx) < first_poll
    # ex-b is done after the first round and is not polled again.
    assert sum("--exclusion-ids ex-b" in c for c in calls) == 1
    assert "exclusion ex-a state=delete-complete" in out
