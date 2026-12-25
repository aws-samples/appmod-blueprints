"""Option B (v0.5): `idc:configure` (Identity Center SAML + SCIM through Playwright/Chromium) runs
in the CodeBuild install under the install role, so the IDE role needs no sso/identitystore right.

Pins, without AWS or network:
* install:remote runs idc:configure after the CloudFront join (Keycloak is reachable) and before the
  pivot, tolerant (IDC_STRICT=false: the status file says what happened); install:ide does not run it;
* idc:configure can run as root in a build container: no bare `sudo`, the console role comes from
  IDC_CONSOLE_ROLE_ARN when the build sets it, Lambda failure is not hidden;
* the Chromium system-deps helper of the idc package has no bare sudo.

Run:  python -m pytest workshop/scripts/tests/test_idc_in_build.py -q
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
WS = yaml.safe_load(open(os.path.join(REPO, "workshop", "Taskfile.yaml")))["tasks"]


def _flat(cmds):
    out = []
    for c in cmds:
        if isinstance(c, str):
            out.append(c)
        elif "task" in c:
            out.append("task: " + c["task"] + " " + str(c.get("vars", "")))
        else:
            out.append(c.get("cmd", ""))
    return out


def _index(lines, needle):
    hits = [i for i, ln in enumerate(lines) if needle in ln]
    assert hits, needle
    return hits[0]


REMOTE = _flat(WS["install:remote"]["cmds"])
IDE = _flat(WS["install:ide"]["cmds"])
IDC = _flat(WS["idc:configure"]["cmds"])


def test_remote_runs_idc_after_keycloak_and_before_the_pivot():
    order = ["task install:complete", "join cloudfront:attach", "task: install:remote:idc", "task: wait-for-spokes", ":hub:pivot"]
    idx = [_index(REMOTE, n) for n in order]
    assert idx == sorted(idx), dict(zip(order, idx))
    assert "IDC_STRICT=false" in IDC_WRAPPER


def test_remote_retries_idc_once_after_the_spokes_wait_and_before_the_pivot():
    calls = [i for i, ln in enumerate(REMOTE) if ln.startswith("task: install:remote:idc")]
    assert len(calls) == 2, calls
    first, retry = (REMOTE[i] for i in calls)
    assert "IDC_RETRY" not in first and "'IDC_RETRY': 'true'" in retry
    assert calls[0] < _index(REMOTE, "task: wait-for-spokes") < calls[1] < _index(REMOTE, ":hub:pivot")


def test_remote_records_the_idc_step():
    assert "step=idc:configure" in IDC_WRAPPER


def test_ide_half_does_not_configure_identity_center():
    text = "\n".join(IDE)
    # it only reads the build's /<prefix>/idc-status
    assert "idc:" not in text and "post-install" not in text and "configure_identity_center" not in text


def test_default_install_still_runs_post_install():
    assert "post-install" in "\n".join(_flat(WS["install"]["cmds"]))


def _yum_cmd():
    (c,) = [c for c in IDC if "yum install" in c]
    return c


def test_chromium_deps_install_works_as_root_without_sudo(tmp_path):
    (tmp_path / "bin").mkdir()
    for n, body in (("yum", 'echo "yum $*" >> "$LOG"'), ("id", 'echo 0')):
        (tmp_path / "bin" / n).write_text("#!/bin/sh\n" + body + "\n")
        (tmp_path / "bin" / n).chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin", LOG=str(tmp_path / "log"))
    r = subprocess.run(["bash", "-c", _yum_cmd()], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "yum install -y atk" in (tmp_path / "log").read_text() and "mesa-libgbm" in (tmp_path / "log").read_text()


def test_chromium_deps_install_still_uses_sudo_for_a_normal_user(tmp_path):
    (tmp_path / "bin").mkdir()
    for n, body in (("sudo", 'echo "sudo $*" >> "$LOG"'), ("yum", 'echo "yum $*" >> "$LOG"'), ("id", 'echo 1000')):
        (tmp_path / "bin" / n).write_text("#!/bin/sh\n" + body + "\n")
        (tmp_path / "bin" / n).chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin", LOG=str(tmp_path / "log"))
    subprocess.run(["bash", "-c", _yum_cmd()], env=env, check=True, timeout=30)
    assert "sudo yum install -y atk" in (tmp_path / "log").read_text()


def test_pip_goes_through_the_interpreter_and_is_not_silenced():
    (c,) = [c for c in IDC if "pip install playwright" in c]
    assert c.startswith("python3 -m pip install") and "2>/dev/null" not in c


def test_console_role_comes_from_the_build_when_set():
    big = "\n".join(IDC)
    assert 'IDC_CONSOLE_ROLE_ARN' in big
    # the SharedRole lookup stays as the fallback for the inline install
    assert "SharedRoleArn" in big


def test_idc_package_has_no_bare_sudo():
    sys.path.insert(0, os.path.join(REPO, "scripts"))
    try:
        import idc.constants as c
    finally:
        sys.path.pop(0)
    real = os.geteuid
    try:
        os.geteuid = lambda: 0
        assert c.privilege_prefix() == []
        os.geteuid = lambda: 1000
        assert c.privilege_prefix() == ["sudo"]
    finally:
        os.geteuid = real
    src = open(os.path.join(REPO, "scripts", "idc", "browser.py")).read()
    assert '["sudo"' not in src and "privilege_prefix()" in src


# ---------------------------------------------------------------- idc:configure never stops the pivot

IDC_WRAPPER = WS["install:remote:idc"]["cmds"][0]


def _run_wrapper(tmp_path, task_rc, status=None, skip="false", retry="false"):
    (tmp_path / "bin").mkdir(exist_ok=True)
    f = tmp_path / "bin" / "task"
    body = "#!/bin/sh\necho called >> \"$IDC_STATUS_FILE.calls\"\n"
    if status:
        body += f'echo "{status}" > "$IDC_STATUS_FILE"\n'
    body += f"exit {task_rc}\n"
    f.write_text(body)
    f.chmod(0o755)
    sf = tmp_path / "idc-configure-status"
    block = (IDC_WRAPPER.replace("/tmp/idc-configure-status", str(sf)).replace('{{.IDC_CONFIGURE_SKIP | default "false"}}', skip)
             .replace('{{.IDC_RETRY | default "false"}}', retry).replace("{{.STATE}}", "true"))
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", IDC_STATUS_FILE=str(sf))
    r = subprocess.run(["bash", "-c", "set -e\n(\n" + block + "\n)\necho AFTER"], env=env, capture_output=True, text=True, timeout=30)
    return r, (sf.read_text() if sf.exists() else "")


@pytest.mark.parametrize("rc,status,skip,want", [
    (1, None, "false", "FAILED rc=1"),          # early exit 1 (no domain, Keycloak down, pip, no credentials)
    (0, "SUCCESS 2026-11-16T00:00:00Z", "false", "SUCCESS"),
    (0, "FAILED 2026-11-16T00:00:00Z", "false", "FAILED"),  # tolerant failure inside the task
    (0, None, "true", "SKIPPED"),               # IDC_CONFIGURE_SKIP
    (0, None, "false", "UP-TO-DATE"),           # status: block says nothing to do
])
def test_idc_wrapper_never_fails_the_build_and_always_leaves_a_status(tmp_path, rc, status, skip, want):
    r, out = _run_wrapper(tmp_path, rc, status, skip)
    assert r.returncode == 0 and "AFTER" in r.stdout, r.stdout + r.stderr  # the pivot step after it still runs
    assert out.startswith(want), out


@pytest.mark.parametrize("before,called,want", [
    ("FAILED rc=201 2026-11-30T20:07:37Z", True, "SUCCESS"),   # first pass failed: retried, outcome replaced
    ("FAILED 2026-11-30T18:50:31Z", True, "SUCCESS"),          # tolerant failure inside the task: retried too
    ("SUCCESS 2026-11-30T18:00:07Z", False, "SUCCESS 2026-11-30T18:00:07Z"),  # no retry, status kept
    ("SKIPPED 2026-11-30T18:00:07Z", False, "SKIPPED"),
    ("UP-TO-DATE 2026-11-30T18:00:07Z", False, "UP-TO-DATE"),
])
def test_idc_retry_runs_only_after_a_failed_first_pass(tmp_path, before, called, want):
    sf = tmp_path / "idc-configure-status"
    sf.write_text(before + "\n")
    r, out = _run_wrapper(tmp_path, 0, "SUCCESS 2026-11-30T21:00:00Z", "false", retry="true")
    assert r.returncode == 0 and "AFTER" in r.stdout, r.stdout + r.stderr
    assert (tmp_path / "idc-configure-status.calls").exists() is called
    assert out.startswith(want), out


def test_idc_retry_that_fails_again_leaves_the_new_failure(tmp_path):
    sf = tmp_path / "idc-configure-status"
    sf.write_text("FAILED rc=201 old\n")
    r, out = _run_wrapper(tmp_path, 1, None, "false", retry="true")
    assert r.returncode == 0 and "AFTER" in r.stdout, r.stdout + r.stderr
    assert out.startswith("FAILED rc=1") and "old" not in out, out


def test_idc_wrapper_clears_a_stale_status_file(tmp_path):
    sf = tmp_path / "idc-configure-status"
    sf.write_text("SUCCESS stale\n")
    r, out = _run_wrapper(tmp_path, 1, None, "false")
    assert out.startswith("FAILED rc=1"), out


@pytest.mark.skipif(not (shutil.which("task") and shutil.which("yq")), reason="needs go-task and yq on PATH")
@pytest.mark.parametrize("args,env_skip,want", [
    (["IDC_CONFIGURE_SKIP=true"], None, "true"),   # CLI var: a nested task does not inherit it
    ([], "true", "true"),                          # env form
    ([], None, "false"),
])
def test_idc_wrapper_forwards_the_skip_knob_to_the_nested_task(tmp_path, args, env_skip, want):
    """Real go-task: the wrapper's nested `task idc:configure` must see IDC_CONFIGURE_SKIP."""
    doc = yaml.safe_load(open(os.path.join(REPO, "workshop", "Taskfile.yaml")))
    sf = tmp_path / "idc-configure-status"
    seen = tmp_path / "seen"
    doc["tasks"]["idc:configure"] = {"cmds": [f'printf "%s" "{{{{.IDC_CONFIGURE_SKIP}}}}" > {seen}']}
    doc["tasks"]["probe"] = {"vars": {"STATE": "true"}, "cmds": [IDC_WRAPPER.replace("/tmp/idc-configure-status", str(sf))]}
    ws = tmp_path / "workshop"
    ws.mkdir()
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    (tmp_path / "config.local.yaml").write_text("aws: {region: us-west-2}\nhub: {clusterName: acme-hub}\n")
    env = {k: v for k, v in os.environ.items() if k != "IDC_CONFIGURE_SKIP"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")  # go-task's cache inside tmp_path
    if env_skip:
        env["IDC_CONFIGURE_SKIP"] = env_skip
    r = subprocess.run([shutil.which("task"), "-d", str(ws), "probe", *args], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert seen.read_text() == want
    if want == "true":
        assert sf.read_text().startswith("SKIPPED")


@pytest.mark.skipif(not (shutil.which("task") and shutil.which("yq")), reason="needs go-task and yq on PATH")
@pytest.mark.parametrize("skip,body_runs,want", [
    ("false", True, "SUCCESS"),   # the status: gate says up to date, the retry must still run the body
    ("true", False, "SKIPPED"),   # the skip knob is never forced
])
def test_idc_retry_is_not_skipped_by_the_status_gate(tmp_path, skip, body_runs, want):
    """Real go-task: first pass FAILED but left the git user in the identity store, so the
    status: gate of idc:configure reports up to date. The retry must run the task body, not
    publish UP-TO-DATE for work that never ran."""
    doc = yaml.safe_load(open(os.path.join(REPO, "workshop", "Taskfile.yaml")))
    sf = tmp_path / "idc-configure-status"
    ran = tmp_path / "ran"
    doc["tasks"]["idc:configure"] = {"status": ["true"], "cmds": [
        f"touch {ran}", f'echo "SUCCESS 2026-12-03T00:00:00Z" > {sf}']}
    doc["tasks"]["probe"] = {"vars": {"STATE": "true"}, "cmds": [IDC_WRAPPER.replace("/tmp/idc-configure-status", str(sf))]}
    ws = tmp_path / "workshop"
    ws.mkdir()
    (ws / "Taskfile.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    (tmp_path / "config.local.yaml").write_text("aws: {region: us-west-2}\nhub: {clusterName: acme-hub}\n")
    sf.write_text("FAILED 2026-11-30T18:50:31Z\n")
    env = {k: v for k, v in os.environ.items() if k not in ("IDC_CONFIGURE_SKIP", "IDC_RETRY")}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")  # go-task's cache inside tmp_path
    r = subprocess.run([shutil.which("task"), "-d", str(ws), "probe", "IDC_RETRY=true", f"IDC_CONFIGURE_SKIP={skip}"],
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ran.exists() is body_runs, r.stdout + r.stderr
    assert sf.read_text().startswith(want), sf.read_text()


# ---------------------------------------------------------------- credentials step of idc:configure

CRED = [c for c in IDC if "DEBUG: LAMBDA_ARN" in c][0]

FAKE_AWS_IDC = r"""#!/bin/sh
echo "aws $*" >> "$LOG"
case "$1 $2" in
  "cloudformation describe-stacks") echo '[{"StackName": "acme-workshop", "Outputs": [{"OutputKey": "SharedRoleArn", "OutputValue": "arn:aws:iam::000000000000:role/shared"}]}]' ;;
  "cloudformation list-stack-resources") echo null ;;
  "lambda list-functions") [ "$FAKE_LAMBDA" = 1 ] && echo '"arn:aws:lambda:us-west-2:000000000000:function:kc"' || echo null ;;
  "lambda invoke") for last; do :; done; p=$(printf '%s' "$*" | sed -n 's/.*"ParameterPrefix": "\([^"]*\)".*/\1/p'); echo "{\"ParameterName\":\"$p\"}" > "$last" ; echo "payload=$*" >> "$LOG" ;;
esac
exit 0
"""


def _run_cred(tmp_path, lambda_found, role_env):
    (tmp_path / "bin").mkdir(exist_ok=True)
    for n, body in (("aws", FAKE_AWS_IDC), ("curl", 'echo "curl $*" >> "$LOG"')):
        (tmp_path / "bin" / n).write_text(body if body.startswith("#!") else "#!/bin/sh\n" + body + "\n")
        (tmp_path / "bin" / n).chmod(0o755)
    block = CRED.replace("/tmp/", str(tmp_path) + "/").replace("{{.AWS_REGION}}", "us-west-2").replace("{{.RESOURCE_PREFIX}}", "acme").replace('{{.IDC_STRICT | default "true"}}', "true")
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", LOG=str(tmp_path / "log"),
               TMPDIR=str(tmp_path), FAKE_LAMBDA="1" if lambda_found else "0")
    env.pop("IDC_CONSOLE_ROLE_ARN", None)
    if role_env:
        env["IDC_CONSOLE_ROLE_ARN"] = role_env
    (tmp_path / "log").write_text("")
    r = subprocess.run(["bash", "-c", block], env=env, capture_output=True, text=True, timeout=30)
    return r, (tmp_path / "log").read_text()


def test_credentials_use_the_console_role_of_the_build(tmp_path):
    role = "arn:aws:iam::000000000000:role/idc-console"
    r, log = _run_cred(tmp_path, True, role)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"'RoleArn': '{role}'" in log or role in log.split("payload=")[1]
    assert "SharedRoleArn" not in log and "iam list-roles" not in log  # no lookup of the IDE role


def test_credentials_without_the_build_role_still_use_the_ide_role(tmp_path):
    r, log = _run_cred(tmp_path, True, None)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "role/shared" in log.split("payload=")[1]


# Fake CLI that applies --query with jmespath, as the real CLI does, to a 144-resource stack: a
# wrong filter or resource type in the lookup picks a decoy or nothing, and the test fails.
# describe-stack-resources is not faked (it returns only the first 100 resources).
# list-stack-resources (100 per page), describe-stacks (1 stack per page here) and list-functions
# (50 per page) are paginated like the real CLI: with --output json/yaml it merges the pages
# before --query; with --output text it applies --query to each page and prints one line per
# page, so a text lookup sees "None" for a page without the match.
# describe-stacks lists, before the workshop stack, a nested stack of it and another prefix's
# workshop stack (xacme vs acme), each with its own outputs and resources. FAKE_SHAPE:
#   outputs     the workshop stack exports SharedRoleArn and KeycloakIDCCredentialsLambdaArn
#               (stacks before v0.3.0);
#   no-outputs  the current template shape: neither output, the Lambda is a stack resource;
#   two-roots   no-outputs plus a sibling root stack "acme-workshop-test" listed first;
#   two-roots-outputs  outputs plus that sibling root stack.
# FAKE_FAIL=<op> makes that operation fail like an expired session (exit 254).
FAKE_AWS_IDC_STACK = r'''#!{python} -I
import json, os, sys
import jmespath
svc, op, rest = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(os.environ["LOG"], "a") as f:
    f.write("aws " + " ".join(sys.argv[1:]) + "\n")
opts, i = {}, 0
while i < len(rest):
    if rest[i].startswith("--") and i + 1 < len(rest) and not rest[i + 1].startswith("--"):
        opts[rest[i][2:]] = rest[i + 1]; i += 2
    else:
        opts[rest[i][2:]] = ""; i += 1
if os.environ.get("FAKE_FAIL") == op:
    sys.stderr.write(f"An error occurred (ExpiredToken) when calling the {op} operation: expired\n")
    sys.exit(254)
console = os.environ["FAKE_CONSOLE"] == "1"
shape = os.environ.get("FAKE_SHAPE", "outputs")
stack = "acme-workshop-team-stack"
def fn(tag):
    return f"{stack}-KeycloakIDCIntegrationFun-{tag}"
def resources(tag, with_console):
    res = [{"LogicalResourceId": f"ACMERole{n:03d}", "ResourceType": "AWS::IAM::Role",
            "PhysicalResourceId": f"{tag}-ACMERole{n:03d}-y"} for n in range(110)]
    # decoys before the real ones: a policy whose logical ID contains the name, another role
    # type, the Lambda's own service role and the custom resource that calls it
    res.append({"LogicalResourceId": "ACMEIdcConsoleRoleDefaultPolicy1A2B", "ResourceType": "AWS::IAM::Policy",
                "PhysicalResourceId": "decoy-policy"})
    res.append({"LogicalResourceId": "ACMEIdcConsoleRoleProfile", "ResourceType": "AWS::IAM::InstanceProfile",
                "PhysicalResourceId": "decoy-profile"})
    res.append({"LogicalResourceId": "KeycloakIDCIntegrationFunctionServiceRole9B2E5182",
                "ResourceType": "AWS::IAM::Role", "PhysicalResourceId": f"{tag}-KeycloakServiceRole"})
    res.append({"LogicalResourceId": "KeycloakIDCIntegrationResource", "ResourceType": "AWS::CloudFormation::CustomResource",
                "PhysicalResourceId": "decoy-custom"})
    res.append({"LogicalResourceId": "KeycloakIDCIntegrationFunction6062B9EC", "ResourceType": "AWS::Lambda::Function",
                "PhysicalResourceId": fn(tag)})
    # the stack's OWN SharedRole, so the by-name search in the account is a last resort
    if os.environ.get("FAKE_STACK_SHARED", "1") == "1":
        res.append({"LogicalResourceId": "ACMESharedRole5F6A", "ResourceType": "AWS::IAM::Role",
                    "PhysicalResourceId": f"{tag}-ACMESharedRole-s"})
    if with_console:
        res.append({"LogicalResourceId": "ACMEIdcConsoleRole1C2D3E4F", "ResourceType": "AWS::IAM::Role",
                    "PhysicalResourceId": f"{tag}-ACMEIdcConsoleRole-x"})
    res += [{"LogicalResourceId": f"ACMEBucket{n:03d}", "ResourceType": "AWS::S3::Bucket",
             "PhysicalResourceId": f"b{n}"} for n in range(144 - len(res))]
    return res
def outs(tag):
    if shape not in ("outputs", "two-roots-outputs"):
        return [{"OutputKey": "IdeUrl", "OutputValue": "https://ide.example"}]
    part = "aws-us-gov" if tag == "own" else "aws"  # the ARN pattern covers every partition
    return [{"OutputKey": "SharedRoleArn", "OutputValue": f"arn:{part}:iam::000000000000:role/shared-{tag}"},
            {"OutputKey": "KeycloakIDCCredentialsLambdaArn",
             "OutputValue": f"arn:aws:lambda:us-west-2:000000000000:function:kc-{tag}"}]
# FAKE_STACK_GEN is the generation of the stacks: a stack deleted and re-created under the same
# name gets a new StackId, as CloudFormation gives it a new UUID.
def sid(name):
    return f"arn:aws:cloudformation:us-west-2:000000000000:stack/{name}/{os.environ.get('FAKE_STACK_GEN', 'gen1')}"
stacks = [{"StackName": f"{stack}-Nested-1", "StackId": sid(f"{stack}-Nested-1"), "ParentId": "arn:parent",
           "RootId": "arn:parent", "Outputs": outs("nested")},
          {"StackName": "x" + stack, "StackId": sid("x" + stack), "Outputs": outs("other")},
          {"StackName": stack, "StackId": sid(stack), "Outputs": outs("own")}]
tags = {f"{stack}-Nested-1": "nested", "x" + stack: "other", stack: "own"}
if shape.startswith("two-roots"):
    stacks.insert(0, {"StackName": "acme-workshop-test", "StackId": sid("acme-workshop-test"),
                      "Outputs": outs("test")})
    tags["acme-workshop-test"] = "test"
pages = None
if (svc, op) == ("cloudformation", "describe-stacks"):
    out = {"Stacks": stacks}
    if opts.get("output") == "text":
        pages = [{"Stacks": [s]} for s in stacks]
elif (svc, op) == ("cloudformation", "list-stack-resources"):
    if opts["stack-name"] not in tags:
        sys.stderr.write(f"An error occurred (ValidationError) when calling the ListStackResources operation: "
                         f"Stack with id {opts['stack-name']} does not exist\n")
        sys.exit(254)
    tag = tags[opts["stack-name"]]
    res = resources(tag, console)
    out = {"StackResourceSummaries": res}
    if opts.get("output") == "text":
        pages = [{"StackResourceSummaries": res[n:n + 100]} for n in range(0, len(res), 100)]
elif (svc, op) == ("ssm", "get-parameter"):
    store = os.environ.get("SSM_STORE", "")
    db = json.load(open(store)) if store and os.path.exists(store) else {}
    if opts["name"] not in db:
        sys.stderr.write("An error occurred (ParameterNotFound) when calling the GetParameter operation\n")
        sys.exit(254)
    out = {"Parameter": {"Name": opts["name"], "Value": db[opts["name"]]}}
elif (svc, op) == ("ssm", "put-parameter"):
    store = os.environ.get("SSM_STORE", "")
    if os.environ.get("FAKE_SSM_RO") == "1":
        sys.stderr.write("An error occurred (AccessDeniedException) when calling the PutParameter operation\n")
        sys.exit(254)
    db = json.load(open(store)) if store and os.path.exists(store) else {}
    db[opts["name"]] = opts["value"]
    json.dump(db, open(store, "w"))
    out = {"Version": 1}
elif (svc, op) == ("iam", "list-roles"):
    out = {"Roles": [{"RoleName": "acme-SharedRole-z", "Arn": "arn:aws:iam::000000000000:role/acme-SharedRole-z"}]}
elif (svc, op) == ("iam", "get-role"):
    out = {"Role": {"Arn": "arn:aws:iam::000000000000:role/" + opts["role-name"]}}
elif (svc, op) == ("lambda", "list-functions"):
    # another stack's integration function is the first match, on page 2
    funcs = [{"FunctionName": f"f{n}", "FunctionArn": f"arn:aws:lambda:us-west-2:000000000000:function:f{n}"}
             for n in range(55)]
    funcs.append({"FunctionName": fn("other"),
                  "FunctionArn": "arn:aws:lambda:us-west-2:000000000000:function:" + fn("other")})
    out = {"Functions": funcs}
    if opts.get("output") == "text":
        pages = [{"Functions": funcs[n:n + 50]} for n in range(0, len(funcs), 50)]
elif (svc, op) == ("lambda", "invoke"):
    # the outfile, as the CLI does; the direct result names the parameter it was given
    open(sys.argv[-1], "w").write(json.dumps({"ParameterName": json.loads(opts["payload"])["ParameterPrefix"]}))
    with open(os.environ["LOG"], "a") as f:
        f.write("payload=" + opts.get("payload", "") + "\n")
    sys.exit(0)
else:
    sys.stderr.write(f"fake aws: {svc} {op} not faked\n"); sys.exit(254)
def text(v):
    if v is None:
        return "None"
    if isinstance(v, list):
        return "\t".join(text(x) for x in v)
    return json.dumps(v) if isinstance(v, dict) else str(v)
if pages is not None:
    for page in pages:
        print(text(jmespath.search(opts["query"], page) if "query" in opts else page))
    sys.exit(0)
if "query" in opts:
    out = jmespath.search(opts["query"], out)
print(json.dumps(out) if opts.get("output") == "json" else text(out))
'''


def _run_stack(tmp_path, console, shape="outputs", fail=None, stack_env=None, rc=0,
               stack_shared=True, ssm_seed=None, ssm_readonly=False, role_env=None,
               stack_gen="gen1"):
    pytest.importorskip("jmespath")
    (tmp_path / "bin").mkdir(exist_ok=True)
    for n, body in (("aws", FAKE_AWS_IDC_STACK.replace("{python}", sys.executable)),
                    ("curl", '#!/bin/sh\necho "curl $*" >> "$LOG"\n')):
        (tmp_path / "bin" / n).write_text(body)
        (tmp_path / "bin" / n).chmod(0o755)
    block = CRED.replace("/tmp/", str(tmp_path) + "/").replace("{{.AWS_REGION}}", "us-west-2").replace("{{.RESOURCE_PREFIX}}", "acme").replace('{{.IDC_STRICT | default "true"}}', "true")
    store = tmp_path / "ssm.json"
    if ssm_seed is not None:
        store.write_text(json.dumps({"/acme/idc-console-role-arn": ssm_seed}))
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", LOG=str(tmp_path / "log"),
               TMPDIR=str(tmp_path), FAKE_CONSOLE="1" if console else "0",
               FAKE_SHAPE=shape, FAKE_FAIL=fail or "", SSM_STORE=str(store),
               FAKE_STACK_SHARED="1" if stack_shared else "0",
               FAKE_SSM_RO="1" if ssm_readonly else "0", FAKE_STACK_GEN=stack_gen)
    env.pop("IDC_CONSOLE_ROLE_ARN", None)
    env.pop("WORKSHOP_STACK_NAME", None)
    if role_env:
        env["IDC_CONSOLE_ROLE_ARN"] = role_env
    if stack_env:
        env["WORKSHOP_STACK_NAME"] = stack_env
    (tmp_path / "log").write_text("")
    # the Taskfile's own shell options (set: [errexit, nounset, pipefail])
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", block], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == rc, r.stdout + r.stderr
    log = (tmp_path / "log").read_text()
    if rc:
        assert "lambda invoke" not in log, log
        return r.stdout + r.stderr, log, None, None
    (invoke,) = [line for line in log.splitlines() if line.startswith("aws lambda invoke")]
    return r.stdout + r.stderr, log, invoke, log.split("payload=")[1]


@pytest.mark.parametrize("shape", ["outputs", "no-outputs"])
@pytest.mark.parametrize("console,want", [(True, "own-ACMEIdcConsoleRole-x"), (False, None)])
def test_operator_rerun_finds_the_console_role_of_the_stack(tmp_path, shape, console, want):
    """`task idc:configure` re-run without IDC_CONSOLE_ROLE_ARN: a stack with an IdcConsoleRole
    uses it (the Lambda may assume only that role); an older stack keeps the SharedRole fallback.
    The role and the Lambda come from the workshop stack, not from a nested stack of it nor from
    another prefix's stack listed first, and not from the first match by name in the account."""
    out, log, invoke, payload = _run_stack(tmp_path, console, shape)
    if want is None:
        # the stack's SharedRoleArn output where it exports one, else the stack's OWN SharedRole
        # resource -- never the first SharedRole by name in the account
        want = "role/shared-own" if shape == "outputs" else "role/own-ACMESharedRole-s"
    assert want in payload, log
    assert "--function-name acme-workshop-team-stack-KeycloakIDCIntegrationFun-own " in invoke, log
    assert "lambda list-functions" not in log, log
    assert "iam list-roles" not in log, log  # every case resolves inside the stack
    assert "WARN" not in out, out


def test_several_root_stacks_warn_and_can_be_chosen(tmp_path):
    out, log, invoke, _ = _run_stack(tmp_path, True, "two-roots")
    assert "WARN: several workshop stacks (acme-workshop-test, acme-workshop-team-stack)" in out, out
    assert "WORKSHOP_STACK_NAME" in out and "KeycloakIDCIntegrationFun-test " in invoke, log
    out, log, invoke, payload = _run_stack(tmp_path, True, "two-roots", stack_env="acme-workshop-team-stack")
    assert "WARN" not in out, out
    assert "KeycloakIDCIntegrationFun-own " in invoke and "own-ACMEIdcConsoleRole-x" in payload, log


def test_the_chosen_stack_gives_its_own_outputs(tmp_path):
    out, log, invoke, payload = _run_stack(tmp_path, False, "two-roots-outputs", stack_env="acme-workshop-team-stack")
    assert "arn:aws-us-gov:iam::000000000000:role/shared-own" in payload and "WARN" not in out, log


@pytest.mark.parametrize("name", ["acme-workshop-tem-stack", "acme-workshop-team-stack-Nested-1"])
def test_unknown_workshop_stack_name_stops_before_the_lambda(tmp_path, name):
    out, log, _, _ = _run_stack(tmp_path, True, "no-outputs", stack_env=name, rc=1)
    assert f"ERROR: WORKSHOP_STACK_NAME={name} is not a acme-workshop root stack (found: " in out, out


@pytest.mark.parametrize("fail,what", [("describe-stacks", "describe-stacks"),
                                       ("list-stack-resources", "list-stack-resources acme-workshop-team-stack"),
                                       ("get-role", "iam get-role own-ACMEIdcConsoleRole-x")])
def test_a_failed_lookup_warns_before_the_fallback(tmp_path, fail, what):
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs", fail=fail)
    assert f"WARN: {what} failed: An error occurred (ExpiredToken)" in out, out
    assert "role/acme-SharedRole-z" in payload, log  # the fallback still runs, as before


def test_by_name_lambda_fallback_reads_every_page(tmp_path):
    # describe-stacks fails, so no stack is known: the Lambda comes from list-functions, whose
    # first match is on page 2
    out, log, invoke, _ = _run_stack(tmp_path, False, "no-outputs", fail="describe-stacks")
    assert invoke.startswith("aws lambda invoke --function-name arn:aws:lambda:us-west-2:000000000000:function:"
                             "acme-workshop-team-stack-KeycloakIDCIntegrationFun-other "), log


def test_no_lambda_in_the_build_is_an_error_not_an_instance_profile_fallback(tmp_path):
    r, log = _run_cred(tmp_path, False, "arn:aws:iam::000000000000:role/idc-console")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "curl" not in log and "ssm put-parameter" not in log


# ------------------------------------------------- the stack's own SharedRole, and the role cache

CACHE_PARAM = "/acme/idc-console-role-arn"


def _sid(name, gen="gen1"):
    """The StackId the fake CLI gives stack `name` in generation `gen`."""
    return f"arn:aws:cloudformation:us-west-2:000000000000:stack/{name}/{gen}"


OWN_ID = _sid("acme-workshop-team-stack")


def _cache(tmp_path):
    f = tmp_path / "ssm.json"
    return json.loads(f.read_text()).get(CACHE_PARAM) if f.exists() else None


def test_shared_role_comes_from_the_stack_not_the_first_one_in_the_account(tmp_path):
    """A current stack exports no SharedRoleArn output, so before this the role was the first
    `SharedRole` by name in the ACCOUNT -- with two root stacks, possibly the other stack's, and
    with no warning. The stack's own SharedRole resource is tried first."""
    out, log, invoke, payload = _run_stack(tmp_path, False, "two-roots",
                                           stack_env="acme-workshop-team-stack")
    assert "role/own-ACMESharedRole-s" in payload, log
    assert "acme-SharedRole-z" not in payload, log
    assert "iam list-roles" not in log, log
    assert "console role: SharedRole of stack acme-workshop-team-stack" in out, out


def test_account_wide_shared_role_is_the_last_resort_and_warns(tmp_path):
    """With no SharedRole in the stack the by-name search still runs, as before -- but it now
    says the role may belong to another stack, and it is not cached."""
    out, log, invoke, payload = _run_stack(tmp_path, False, "no-outputs", stack_shared=False)
    assert "role/acme-SharedRole-z" in payload, log
    assert "WARN: console role is the first SharedRole by name in the account" in out, out
    assert _cache(tmp_path) is None, "an account-wide guess must not be cached"


def test_a_stack_scoped_role_is_cached_for_the_next_run(tmp_path):
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs")
    assert "own-ACMEIdcConsoleRole-x" in payload, log
    assert _cache(tmp_path) == f"{OWN_ID} arn:aws:iam::000000000000:role/own-ACMEIdcConsoleRole-x"
    assert "cached console role (IdcConsoleRole of acme-workshop-team-stack)" in out, out


def test_the_build_role_is_cached_so_a_rerun_needs_no_search(tmp_path):
    """The review's ask: the build sets IDC_CONSOLE_ROLE_ARN, so record it for a re-run."""
    role = "arn:aws:iam::000000000000:role/from-the-build"
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs", role_env=role)
    assert role in payload, log
    assert _cache(tmp_path) == f"{OWN_ID} {role}"
    assert "iam get-role" not in log, log  # the build's value is used as is


def test_a_second_run_reads_the_cache_instead_of_searching_the_stack(tmp_path):
    role = "arn:aws:iam::000000000000:role/cached-console"
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs",
                                           ssm_seed=f"{OWN_ID} {role}")
    assert role in payload, log
    assert "cached for stack acme-workshop-team-stack" in out, out
    assert "iam get-role" not in log, log            # no role lookup
    assert "ssm put-parameter" not in log, log       # nothing to rewrite


def test_a_cache_written_for_another_stack_is_ignored(tmp_path):
    """The stickiness trap: a run that picked one of several workshop stacks must not pin its
    role once WORKSHOP_STACK_NAME names another."""
    stale = "arn:aws:iam::000000000000:role/test-stack-console"
    out, log, invoke, payload = _run_stack(tmp_path, True, "two-roots",
                                           stack_env="acme-workshop-team-stack",
                                           ssm_seed=f"{_sid('acme-workshop-test')} {stale}")
    assert stale not in payload, log
    assert "own-ACMEIdcConsoleRole-x" in payload, log
    assert f"cached console role ignored: it was written for stack {_sid('acme-workshop-test')}" in out, out
    assert _cache(tmp_path).startswith(OWN_ID + " "), _cache(tmp_path)


def test_a_cache_written_for_a_deleted_stack_of_the_same_name_is_ignored(tmp_path):
    """Review #1361: the stack is deleted and re-created under the same name. Keyed on the name,
    the cache still matched and the re-created stack was handed the deleted stack's role, which
    no longer exists (or, worse, the Lambda may not assume it). Keyed on the StackId it does not
    match, the role is looked up in the new stack and the cache is rewritten for it."""
    stale = "arn:aws:iam::000000000000:role/deleted-stack-console"
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs", stack_gen="gen2",
                                           ssm_seed=f"{OWN_ID} {stale}")
    assert stale not in payload, log
    assert "own-ACMEIdcConsoleRole-x" in payload, log
    assert "iam get-role" in log, log  # looked up again in the re-created stack
    assert f"cached console role ignored: it was written for stack {OWN_ID}" in out, out
    assert _cache(tmp_path) == (f"{_sid('acme-workshop-team-stack', 'gen2')} "
                                "arn:aws:iam::000000000000:role/own-ACMEIdcConsoleRole-x")


def test_a_cache_in_the_old_name_keyed_format_is_ignored_and_rewritten(tmp_path):
    """A cache written by the name-keyed version ("<stack-name> <arn>") cannot tell a re-created
    stack apart, so it is not trusted: one more lookup, then the StackId-keyed value."""
    stale = "arn:aws:iam::000000000000:role/name-keyed"
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs",
                                           ssm_seed=f"acme-workshop-team-stack {stale}")
    assert stale not in payload, log
    assert "own-ACMEIdcConsoleRole-x" in payload, log
    assert _cache(tmp_path).startswith(OWN_ID + " "), _cache(tmp_path)


def test_a_cache_write_that_is_denied_is_not_fatal(tmp_path):
    out, log, invoke, payload = _run_stack(tmp_path, True, "no-outputs", ssm_readonly=True)
    assert "own-ACMEIdcConsoleRole-x" in payload, log  # the run still configures IdC
    assert "WARN: ssm put-parameter idc-console-role-arn failed" in out, out


def test_no_root_stack_warns_that_the_lookups_fall_back_by_name(tmp_path):
    """describe-stacks finds no `<prefix>-workshop` root stack: every lookup below is
    stack-scoped, so the task silently used the first match by name in the account."""
    out, log, invoke, _ = _run_stack(tmp_path, False, "no-outputs", fail="describe-stacks")
    assert "WARN: no acme-workshop root stack found" in out, out
    assert "FIRST MATCH BY NAME in the account" in out, out
    assert _cache(tmp_path) is None, "nothing stack-scoped was resolved, so nothing to cache"


# ---------------------------------------------------------------- console credentials lifetime, pins

def _idc_task():
    return yaml.safe_load(open(os.path.join(REPO, "workshop", "Taskfile.yaml")))["tasks"]["idc:configure"]


def _creds_cmds():
    cmds = _idc_task()["cmds"]
    # the parameter delete, not the stop-marker cleanup (round 23) which is also a defer
    (defer,) = [c for c in cmds if isinstance(c, dict) and "defer" in c and "delete-parameter" in c["defer"]]
    # the credentials read, not the console-role cache read which is also an ssm get-parameter
    (get,) = [c for c in cmds if isinstance(c, str)
              and 'get-parameter --name "/{{.RESOURCE_PREFIX}}/keycloak-idc-integration-credentials"' in c]
    return defer, get


FAKE_AWS_SSM = r"""#!/bin/sh
echo "aws $*" >> "$LOG"
case "$1 $2" in
  "ssm get-parameter") echo '{"AccessKeyId":"x"}' ;;
  "ssm delete-parameter") [ "${FAKE_DELETE_FAIL:-0}" = 1 ] && exit 254 ;;
esac
exit 0
"""


@pytest.mark.skipif(not shutil.which("task"), reason="needs go-task on PATH")
@pytest.mark.parametrize("later_rc,delete_fail", [(3, False), (0, False), (0, True)])
def test_console_credentials_are_deleted_when_the_task_ends(tmp_path, later_rc, delete_fail):
    defer, get = _creds_cmds()
    local = tmp_path / "creds.json"
    sub = lambda s: (s.replace("/tmp/keycloak-idc-integration-credentials.json", str(local))
                     .replace("{{.RESOURCE_PREFIX}}", "acme").replace("{{.AWS_REGION}}", "us-west-2"))
    doc = {"version": "3", "tasks": {"t": {"cmds": [
        {"defer": sub(defer["defer"])}, sub(get), f"stat -c %a {local} > {tmp_path / 'mode'}", f"exit {later_rc}"]}}}
    (tmp_path / "Taskfile.yml").write_text(yaml.safe_dump(doc, sort_keys=False))
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "aws").write_text(FAKE_AWS_SSM)
    (tmp_path / "bin" / "aws").chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", LOG=str(tmp_path / "log"),
               FAKE_DELETE_FAIL="1" if delete_fail else "0", IDC_STATUS_FILE=str(tmp_path / "status"),
               XDG_CACHE_HOME=str(tmp_path / "cache"))
    r = subprocess.run([shutil.which("task"), "-d", str(tmp_path), "t"], env=env, capture_output=True,
                       text=True, timeout=60)
    assert (r.returncode == 0) is (later_rc == 0), r.stdout + r.stderr  # a failed delete is not fatal
    assert (tmp_path / "mode").read_text().strip() == "600"
    assert not local.exists()
    assert "ssm delete-parameter --name /acme/keycloak-idc-integration-credentials" in (tmp_path / "log").read_text()
    assert ("could not delete" in r.stdout) is delete_fail


def test_python_packages_are_pinned():
    (pip,) = [c for c in _flat(_idc_task()["cmds"]) if "pip install" in c]
    assert pip.startswith("python3 -m pip install") and "2>/dev/null" not in pip
    pkgs = [w for w in pip.split()[4:] if not w.startswith("-")]
    assert sorted(p.split("==")[0] for p in pkgs) == ["boto3", "playwright", "requests", "tenacity"]
    assert all(re.fullmatch(r"[a-z0-9]+==\d+(\.\d+)+", p) for p in pkgs), pkgs
