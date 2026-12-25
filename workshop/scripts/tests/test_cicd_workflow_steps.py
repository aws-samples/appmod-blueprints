"""Exercise the CI/CD checkout WorkflowTemplate on a reused workflow volume."""
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
REPO = Path(__file__).resolve().parents[3]
RGD = REPO / "gitops/addons/charts/kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml"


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
