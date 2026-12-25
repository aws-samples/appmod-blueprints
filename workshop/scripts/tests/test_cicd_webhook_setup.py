"""Run the webhook provisioning step against a stub GitLab API."""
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


@pytest.fixture(scope="module")
def webhook_step():
    resources = yaml.safe_load(RGD.read_text())["spec"]["resources"]
    workflow = next(r["template"] for r in resources if r["id"] == "provisioningworkflow")
    return next(step for step in workflow["spec"]["templates"] if step["name"] == "setup-gitlab-webhook")


@pytest.fixture(scope="module")
def webhook_container(webhook_step):
    return webhook_step["container"]


def run_webhook(tmp_path, webhook_container, listings, write=None):
    curl = tmp_path / "curl"
    curl.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
args = sys.argv[1:]
method = args[args.index("-X") + 1]
url = next(arg for arg in args if arg.startswith("https://"))
assert "Authorization: Bearer fixture-token" in args
body = json.load(sys.stdin) if "--data-binary" in args else None
with open("calls", "a") as log:
    print(json.dumps([method, url, body]), file=log)
replies = json.loads(os.environ["REPLIES"])
if method == "GET":
    query = parse_qs(urlsplit(url).query)
    assert query["per_page"] == ["100"]
    reply = replies["GET"][int(query["page"][0]) - 1]
else:
    reply = replies[method]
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
               REPLIES=json.dumps({"GET": listings, "POST": write, "PUT": write}))
    result = subprocess.run([*webhook_container["command"], "apk() { :; }\n" + webhook_container["args"][0]],
                            env=env, cwd=tmp_path, capture_output=True, text=True)
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    return result, calls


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
def test_webhook_setup(tmp_path, webhook_container, listing, write, methods, success):
    result, calls = run_webhook(tmp_path, webhook_container, [listing], write)
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    assert ("webhook configured" in result.stdout) == success
    assert [method for method, _, _ in calls] == methods
    base = "https://git.example/api/v4/projects/user1%2Fjava/hooks"
    for method, url, body in calls:
        assert url == base + {"GET": "?per_page=100&page=1", "PUT": "/7", "POST": ""}[method]
        if method == "PUT":
            assert body == {"url": ENDPOINT, "token": 'key"&'}
        if method == "POST":
            assert body["url"] == ENDPOINT and body["token"] == 'key"&'
            assert body["push_events"] and body["push_events_branch_filter"] == "main"


@pytest.mark.parametrize("listing,write,method,code", [
    ((500, "[]"), None, "GET", 500),
    ((200, "[]"), (400, '{"id":7}'), "POST", 400),
    ((200, EXISTING), (403, '{"id":7}'), "PUT", 403),
])
def test_webhook_rejects_http_errors_with_valid_bodies(tmp_path, webhook_container, listing, write, method, code):
    result, calls = run_webhook(tmp_path, webhook_container, [listing], write)
    assert result.returncode != 0
    assert f"webhook {method} failed" in result.stderr and f"HTTP {code}" in result.stderr
    assert calls[-1][0] == method
    assert "webhook configured" not in result.stdout


def test_webhook_reports_only_a_bounded_gitlab_message(tmp_path, webhook_container):
    detail = 'Invalid URL https://private.example/hook for fixture-token and key"&\n' + "x" * 400
    body = {"message": {"url": [detail]}, "private_field": "private response data"}
    result, _ = run_webhook(tmp_path, webhook_container, [(400, json.dumps(body))])
    header, message = result.stderr.strip().splitlines()
    assert "HTTP 400" in header
    assert message.startswith("Invalid URL [URL] for [redacted] and [redacted] ")
    assert len(message) == 240
    assert "private" not in result.stderr


@pytest.mark.parametrize("listing,expected", [
    (None, 75), ((429, "{}"), 75), ((503, "{}"), 75), ((403, "{}"), 1),
])
def test_webhook_retries_only_transient_errors(tmp_path, webhook_step, listing, expected):
    result, _ = run_webhook(tmp_path, webhook_step["container"], [listing])
    assert result.returncode == expected
    retry = webhook_step["retryStrategy"]
    assert int(retry["limit"]) == 3 and retry["backoff"] == {"duration": "5s", "factor": "2"}
    assert retry["retryPolicy"] == "Always"
    assert retry["expression"] == "lastRetry.status == 'Error' || lastRetry.exitCode == '75'"


@pytest.mark.parametrize("last_page,write,expected_method", [
    ((200, EXISTING), (200, '{"id":7}'), "PUT"),
    ((200, "[]"), (201, '{"id":7}'), "POST"),
    ((503, "[]"), None, None),
])
def test_webhook_searches_the_next_page(tmp_path, webhook_container, last_page, write, expected_method):
    first_page = [{"id": n, "url": f"https://other.example/{n}"} for n in range(100)]
    result, calls = run_webhook(tmp_path, webhook_container, [(200, json.dumps(first_page)), last_page], write)
    assert [method for method, _, _ in calls] == ["GET", "GET"] + ([expected_method] if expected_method else [])
    assert calls[0][1].endswith("?per_page=100&page=1")
    assert calls[1][1].endswith("?per_page=100&page=2")
    assert (result.returncode == 0) == bool(expected_method)
    if expected_method == "PUT":
        assert calls[-1][1].endswith("/hooks/7")
