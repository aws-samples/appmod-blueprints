"""Run the CI/CD WorkflowTemplate shell steps with a local Git repo and a stub GitLab API."""
import json
import os
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
REPO = Path(__file__).resolve().parents[3]
RGD = REPO / "gitops/addons/charts/kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml"
ENDPOINT = "https://hub.example/argo-events/java-cicd"
EXISTING = json.dumps([{"id": 3, "url": "https://other.example"}, {"id": 7, "url": ENDPOINT}])


def workflow_step(resource_id, name):
    resources = yaml.safe_load(RGD.read_text())["spec"]["resources"]
    workflow = next(resource["template"] for resource in resources if resource["id"] == resource_id)
    return next(step["container"] for step in workflow["spec"]["templates"] if step["name"] == name)


def test_checkout_retries_on_the_same_volume(tmp_path):
    repo = tmp_path / "origin"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "version").write_text("committed")
    subprocess.run(["git", "add", "version"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], cwd=repo, check=True)

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    (workdir / "other-step-output").touch()
    token = tmp_path / "token"
    token.write_text("fixture")
    script = workflow_step("cicdworkflow", "git-checkout")["args"][0]
    script = (script.replace("{{workflow.parameters.git-url}}", repo.as_uri())
              .replace("{{workflow.parameters.git-username}}", "user1")
              .replace("{{workflow.parameters.git-revision}}", "refs/heads/main")
              .replace("/etc/gitlab-secret/GITLAB_TOKEN", str(token))
              .replace("/workdir", str(workdir)))
    subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True)
    checkout = workdir / "source"
    (checkout / "version").write_text("modified by previous build")
    (checkout / ".stale").touch()

    subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True)
    assert (checkout / "version").read_text() == "committed"
    assert not (checkout / ".stale").exists()
    assert (workdir / "other-step-output").exists()


@pytest.mark.parametrize("listing,write,methods,success", [
    ((200, "[]"), (201, '{"id":7}'), ["GET", "POST"], True),
    ((200, EXISTING), (200, '{"id":7}'), ["GET", "PUT"], True),
    ((403, "{}"), None, ["GET"], False),
    ((200, "{}"), None, ["GET"], False),
    ((200, ""), None, ["GET"], False),
    ((200, "[]"), (404, "{}"), ["GET", "POST"], False),
    ((200, "[]"), (201, "{}"), ["GET", "POST"], False),
    ((200, EXISTING), (500, "{}"), ["GET", "PUT"], False),
    ((200, EXISTING), None, ["GET", "PUT"], False),
])
def test_webhook_setup(tmp_path, listing, write, methods, success):
    container = workflow_step("provisioningworkflow", "setup-gitlab-webhook")
    curl = tmp_path / "curl"
    curl.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
method = args[args.index("-X") + 1]
url = next(arg for arg in args if arg.startswith("https://"))
assert "Authorization: Bearer fixture-token" in args
body = json.load(sys.stdin) if "--data-binary" in args else None
with open("calls", "a") as log:
    print(json.dumps([method, url, body]), file=log)
reply = json.loads(os.environ["REPLIES"])[method]
if reply is None:
    sys.exit(7)
status, content = reply
Path(args[args.index("-o") + 1]).write_text(content)
print(status, end="")
""")
    curl.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TMPDIR=str(tmp_path),
               GITLAB_HOSTNAME="git.example", GITLAB_USERNAME="user1", APPLICATION_NAME="java",
               GITLAB_TOKEN="fixture-token", WEBHOOK_ENDPOINT=ENDPOINT, WEBHOOK_SECRET_TOKEN='key"&',
               REPLIES=json.dumps({"GET": listing, "POST": write, "PUT": write}))
    result = subprocess.run([*container["command"], "apk() { :; }\n" + container["args"][0]],
                            env=env, cwd=tmp_path, capture_output=True, text=True)
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    assert ("webhook configured" in result.stdout) == success
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert [method for method, _, _ in calls] == methods
    base = "https://git.example/api/v4/projects/user1%2Fjava/hooks"
    for method, url, body in calls:
        assert url == (base + "/7" if method == "PUT" else base)
        if method == "PUT":
            assert body == {"url": ENDPOINT, "token": env["WEBHOOK_SECRET_TOKEN"]}
        if method == "POST":
            assert body["url"] == ENDPOINT and body["token"] == env["WEBHOOK_SECRET_TOKEN"]
            assert body["push_events"] and body["push_events_branch_filter"] == "main"
