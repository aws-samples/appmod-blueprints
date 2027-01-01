"""seed-observability reports the X-Ray plugin as installed only when Grafana confirms it (#1199).

The plugin block of seed-observability is read verbatim from both provider Taskfiles and run
under go-task with the Taskfile's `set:` options. `curl` records its arguments and then runs
the real curl against an HTTP server on 127.0.0.1, so each test sees both what `ps` would show
and what Grafana receives. `sleep` is a fake. No AWS, no outside network.

Run:  python -m pytest workshop/scripts/tests/test_amg_xray_plugin.py -q
"""
import http.server
import json
import os
import shutil
import subprocess
import threading

import pytest

yaml = pytest.importorskip("yaml")
TASK = shutil.which("task") or shutil.which("go-task")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                   "grafana", "amg-workspace-rgd.yaml")
PROVIDERS = ["kind-kro-ack", "kind-crossplane"]
TOKEN = "glsa_invented-TOKEN"
API = "/api/plugins/grafana-x-ray-datasource"
INSTALLED = (200, json.dumps({"id": "grafana-x-ray-datasource", "name": "X-Ray"}))
MISSING = (404, '{"message":"Plugin not found, no installed plugin with that id"}')
NO_ANSWER = (0, "")
TRIES = 18

CURL = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "$FAKE_T/argv.log"
args=()
for a in "$@"; do args+=("${a/#https:\\/\\/amg.example/$SERVER}"); done
exec "$REAL_CURL" "${args[@]}"
"""

needs_tools = pytest.mark.skipif(not all((TASK, shutil.which("curl"), shutil.which("jq"))),
                                 reason="go-task, curl and jq are required")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self):
        s = self.server
        s.requests.append((self.command, self.path, self.headers.get("Authorization")))
        if self.command == "POST":
            code, body = s.install
        else:
            code, body = s.checks.pop(0) if len(s.checks) > 1 else s.checks[0]
        if not code:
            self.close_connection = True   # no answer: curl reports 000
            return
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    do_GET = do_POST = answer


@pytest.fixture
def server():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.requests = []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def seed(tmp_path, server, provider, install, checks, url=None):
    """Run the plugin block, then the step after it. Returns (output, GET count, sleep count)."""
    server.install, server.checks = install, list(checks)
    with open(os.path.join(REPO, "cluster-providers", provider, "Taskfile.yaml")) as f:
        doc = yaml.safe_load(f)
    text = next(c for c in doc["tasks"]["secrets-manager:seed-observability"]["cmds"]
                if isinstance(c, str) and "# Install required Grafana plugins" in c)
    block = text[text.index("# Install required Grafana plugins"):
                 text.index("# Merge into existing secret")]
    b = tmp_path / "bin"
    b.mkdir()
    for name, body in (("curl", CURL), ("sleep", '#!/bin/sh\necho "$1" >> "$FAKE_T/sleep.log"\n')):
        (b / name).write_text(body)
        (b / name).chmod(0o755)
    (tmp_path / "scripts").symlink_to(os.path.join(REPO, "scripts"))
    tf = tmp_path / "Taskfile.yaml"
    tf.write_text(yaml.safe_dump({
        "version": "3", "set": doc["set"],
        "vars": {c: "" for c in ("C_STEP", "C_INFO", "C_OK", "C_ERR", "C_RESET")},
        "tasks": {"run": {"cmds": [
            f'AMG_API_KEY="{TOKEN}"\nAMG_ENDPOINT="amg.example"\n{block}\necho NEXT-STEP\n']}}}))
    env = dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", REAL_CURL=shutil.which("curl"),
               FAKE_T=str(tmp_path), HOME=str(tmp_path), no_proxy="127.0.0.1",
               SERVER=url or f"http://127.0.0.1:{server.server_port}")
    r = subprocess.run([TASK, "-s", "-t", str(tf), "run"], cwd=tmp_path, env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr
    # Whatever Grafana answers, the seed goes on, and the token stays off argv and out of the log.
    assert r.returncode == 0 and "NEXT-STEP" in r.stdout, out
    assert TOKEN not in (tmp_path / "argv.log").read_text(), "the token is a curl argument"
    assert TOKEN not in out
    assert all(auth == f"Bearer {TOKEN}" for _, _, auth in server.requests), server.requests
    if url is None:
        assert server.requests[0][:2] == ("POST", f"{API}/install")
    gets = [p for m, p, _ in server.requests if m == "GET"]
    assert set(gets) <= {f"{API}/settings"}
    sleeps = tmp_path / "sleep.log"
    return out, len(gets), len(sleeps.read_text().split()) if sleeps.exists() else 0


def check_success(out):
    assert "X-Ray plugin installed (confirmed by Grafana)" in out
    assert "WARNING" not in out


def check_warning(out, install, last):
    assert "WARNING: X-Ray plugin NOT confirmed" in out
    assert f"install request: HTTP {install}, last check: HTTP {last}" in out
    assert "pluginAdminEnabled" in out
    assert "plugin installed" not in out and "install requested" not in out


@needs_tools
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("install, checks, polls", [
    ((200, "{}"), [INSTALLED], 1),
    ((409, '{"message":"Plugin already installed"}'), [INSTALLED], 1),
    ((200, "{}"), [MISSING, INSTALLED], 2),
    ((200, "{}"), [MISSING] * (TRIES - 1) + [INSTALLED], TRIES),
    ((504, "<html>timeout</html>"), [MISSING, INSTALLED], 2),
    (NO_ANSWER, [NO_ANSWER, INSTALLED], 2),
], ids=["installed", "already-installed", "404-then-200", "slow", "gateway-timeout", "restarting"])
def test_confirmed_install(tmp_path, server, provider, install, checks, polls):
    out, gets, sleeps = seed(tmp_path, server, provider, install, checks)
    check_success(out)
    assert (gets, sleeps) == (polls, polls - 1)


@needs_tools
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("install, check, polls", [
    ((200, "{}"), MISSING, TRIES),
    ((200, ""), (200, ""), TRIES),
    ((200, "<html>login</html>"), (200, "<html>login</html>"), TRIES),
    ((200, "{}"), (200, '{"id":"another-plugin"}'), TRIES),
    ((200, "{}"), (200, "[]"), TRIES),
    # Refused, so nothing was started: no 3-minute wait.
    ((403, '{"message":"Access denied","accessErrorId":"x"}'), MISSING, 1),
    ((404, '{"message":"Not found"}'), MISSING, 1),
    ((401, '{"message":"Expired API key"}'), (401, '{"message":"Expired API key"}'), 1),
    # The token expires after the install request.
    ((200, "{}"), (401, '{"message":"Expired API key"}'), 1),
], ids=["always-404", "empty", "html", "other-plugin", "json-array", "denied",
        "plugin-admin-off", "expired-token", "token-expires-later"])
def test_unconfirmed_install_warns_and_continues(tmp_path, server, provider, install, check, polls):
    out, gets, sleeps = seed(tmp_path, server, provider, install, [check])
    check_warning(out, install[0], check[0])
    assert (gets, sleeps) == (polls, polls - 1)
    assert "<html>" not in out


@needs_tools
@pytest.mark.parametrize("provider", PROVIDERS)
def test_no_network(tmp_path, server, provider):
    # Port 1 on the loopback address refuses the connection.
    out, _, sleeps = seed(tmp_path, server, provider, NO_ANSWER, [NO_ANSWER], "http://127.0.0.1:1")
    check_warning(out, "000", "000")
    assert sleeps == TRIES - 1


def test_workspace_allows_plugin_installs_and_keeps_unified_alerting():
    with open(RGD) as f:
        resources = yaml.safe_load(f)["spec"]["resources"]
    workspace, = [r["template"] for r in resources
                  if r.get("template", {}).get("apiVersion", "").startswith("grafana.")
                  and r["template"]["kind"] == "Workspace"]
    assert json.loads(workspace["spec"]["forProvider"]["configuration"]) == {
        "unifiedAlerting": {"enabled": True}, "plugins": {"pluginAdminEnabled": True}}
