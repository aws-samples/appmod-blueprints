"""No password or token may be a curl argument in the cluster-provider Taskfiles (#1326).

Follow-up to test_curl_secrets_stdin.py, which covers scripts/validation and
workshop/Taskfile.yaml. kind-kro-ack and kind-crossplane send the Keycloak admin password,
the Keycloak and Grafana bearer tokens, and the IMDSv2 session token to curl on stdin. Each test takes the commands from the Taskfile, runs them in go-task with a `curl`
that records its arguments and then runs the real curl against an HTTP server on 127.0.0.1,
so it sees both what `ps` would show and what the server receives. All secrets are invented;
aws is a fake.

Run:  python -m pytest workshop/scripts/tests/test_cluster_provider_curl_secrets_stdin.py -q
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.parse

import pytest

yaml = pytest.importorskip("yaml")
for tool in ("bash", "curl", "jq"):
    if not shutil.which(tool):
        pytest.skip(f"{tool} not available", allow_module_level=True)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
KRO_ACK = os.path.join(REPO, "cluster-providers", "kind-kro-ack", "Taskfile.yaml")
CROSSPLANE = os.path.join(REPO, "cluster-providers", "kind-crossplane", "Taskfile.yaml")
PROVIDERS = [KRO_ACK, CROSSPLANE]
IDS = ["kind-kro-ack", "kind-crossplane"]

PASSWORDS = ["a&b+c%d e", "plain-Passw0rd", "q\"u\\o'te$x`y`", " =@lead;#é "]
KC_TOKEN, AMG_KEY, IMDS_TOKEN = "kc.tok-SECRET", "glsa_amg-SECRET", "imds-SECRET"
KC_TOKEN_PATH = "/keycloak/realms/master/protocol/openid-connect/token"
CLIENTS = "/keycloak/admin/realms/platform/clients"

# Records its arguments, then sends the hosts the tests use to the local server.
CURL = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "$FAKE_T/argv.log"
args=()
for a in "$@"; do
  a=${a/#https:\\/\\/kc.example/$SERVER}; a=${a/#https:\\/\\/amg.example/$SERVER}
  args+=("${a/#http:\\/\\/169.254.169.254/$SERVER}")
done
exec "$REAL_CURL" "${args[@]}"
"""
# `aws secretsmanager get-secret-value` returns the Keycloak secret JSON.
AWS = """#!/usr/bin/env bash
printf '{"keycloak_admin_password": %s}\\n' "$(jq -n --arg p "$KC_PASS_FAKE" '$p')"
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, body="", code=200):
        body = body if isinstance(body, str) else json.dumps(body)
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def handle_any(self):
        path = self.path
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.requests.append((self.command, path, self.headers.items(), body))
        if path == KC_TOKEN_PATH:
            self.answer({"access_token": KC_TOKEN})
        elif path == CLIENTS:
            self.answer([{"name": "amazon-managed-grafana", "protocol": "saml", "id": "c1"}])
        elif path == f"{CLIENTS}/c1" and self.command == "GET":
            self.answer({"id": "c1", "clientId": "old"})
        elif path == f"{CLIENTS}/c1":
            self.answer(code=204)
        elif path.endswith("/security-credentials/"):
            self.answer("role1")
        elif path.endswith("/security-credentials/role1"):
            self.answer({"AccessKeyId": "AKI", "SecretAccessKey": "SAK", "Token": "ST"})
        else:
            self.answer({"message": "ok"})

    do_GET = do_POST = do_PUT = handle_any


@pytest.fixture
def server():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.url = f"http://127.0.0.1:{s.server_port}"
    s.requests = []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def environment(tmp_path, server, password=""):
    b = tmp_path / "bin"
    b.mkdir()
    for name, text in {"curl": CURL, "aws": AWS}.items():
        (b / name).write_text(text)
        (b / name).chmod(0o755)
    return dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", REAL_CURL=shutil.which("curl"),
                FAKE_T=str(tmp_path), HOME=str(tmp_path), SERVER=server.url,
                KC_PASS_FAKE=password)


def part(taskfile, task, start, end):
    """A task's commands from the first line matching `start` to the next matching `end`."""
    text = "\n".join(c for c in yaml.safe_load(open(taskfile))["tasks"][task]["cmds"] if isinstance(c, str))
    found = re.findall(rf"^[^\n]*(?:{start}).*?(?:{end})[^\n]*$", text, re.S | re.M)
    assert len(found) == 1, f"{task}: {start!r} .. {end!r} found {len(found)} times"
    return found[0]


def go_task(tmp_path, server, taskfile, cmd, password=""):
    task = os.environ.get("TASK_BIN") or shutil.which("task") or shutil.which("go-task")
    if not task:
        pytest.skip("go-task binary not available (set TASK_BIN)")
    d = tmp_path / "tf"
    d.mkdir()
    (d / "Taskfile.yaml").write_text(yaml.safe_dump({
        "version": "3", "set": yaml.safe_load(open(taskfile))["set"],
        "vars": {"KC_DOMAIN": "kc.example", "HUB_CLUSTER_NAME": "hub", "AWS_REGION": "r"},
        "tasks": {"a": {"cmds": [cmd]}}}))
    r = subprocess.run([task, "-s", "-d", str(d), "a"], env=environment(tmp_path, server, password),
                       cwd=str(tmp_path), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def check_arguments(tmp_path, *secrets):
    argv = (tmp_path / "argv.log").read_text()
    for s in secrets:
        for form in {s, urllib.parse.quote(s, safe=""), urllib.parse.quote_plus(s)}:
            assert form not in argv, f"{form!r} is a curl argument"


def sent(server, header="Authorization"):
    """(method, path, value of the header) of every request that carries it."""
    return [(m, p, v) for m, p, hs, _ in server.requests for k, v in hs if k == header]


# ── Keycloak SAML client update (secrets-manager:seed-observability) ───────────────────
@pytest.mark.parametrize("password", PASSWORDS)
@pytest.mark.parametrize("taskfile", PROVIDERS, ids=IDS)
def test_keycloak_saml_client_update(tmp_path, server, taskfile, password):
    cmd = part(taskfile, "secrets-manager:seed-observability", r"set \+e$", "SAML client not updated")
    out = go_task(tmp_path, server, taskfile, f"AMG_ENDPOINT=amg.example\n{cmd}\nfi", password)
    assert "Keycloak SAML client updated for AMG: amg.example" in out, out
    (method, _, headers, body), = [r for r in server.requests if r[1] == KC_TOKEN_PATH]
    assert method == "POST"
    assert ("Content-Type", "application/x-www-form-urlencoded") in headers
    # Byte for byte the form the old -d sent for a plain password; others now URL-encoded.
    assert body == (b"grant_type=password&client_id=admin-cli&username=admin&password="
                    + urllib.parse.quote_plus(password).encode())
    bearer = f"Bearer {KC_TOKEN}"
    assert sent(server) == [("GET", CLIENTS, bearer), ("GET", f"{CLIENTS}/c1", bearer),
                            ("PUT", f"{CLIENTS}/c1", bearer)]
    put, = [r for r in server.requests if r[0] == "PUT"]
    assert ("Content-Type", "application/json") in put[2]
    assert json.loads(put[3])["clientId"] == "https://amg.example/saml/metadata"
    check_arguments(tmp_path, password, KC_TOKEN)


# ── Grafana X-Ray plugin install (secrets-manager:seed-observability) ──────────────────
@pytest.mark.parametrize("taskfile,end", [(KRO_ACK, "esac"), (CROSSPLANE, "X-Ray plugin installed")], ids=IDS)
def test_grafana_plugin_install(tmp_path, server, taskfile, end):
    cmd = part(taskfile, "secrets-manager:seed-observability", r"Installing AMG plugins \(X-Ray\)", end)
    go_task(tmp_path, server, taskfile, f"AMG_ENDPOINT=amg.example; AMG_API_KEY='{AMG_KEY}'\n{cmd}")
    assert sent(server) == [("POST", "/api/plugins/grafana-x-ray-datasource/install", f"Bearer {AMG_KEY}")]
    check_arguments(tmp_path, AMG_KEY)


# ── IMDS (credentials:refresh) ─────────────────────────────────────────────────────────
# Both providers share the same `imds_get` helper.
@pytest.mark.parametrize("taskfile", PROVIDERS, ids=IDS)
def test_instance_metadata_token(tmp_path, server, taskfile):
    cmd = part(taskfile, "credentials:refresh", r"imds_get\(\) \{|from_imds\(\) \{", r'SOURCE="EC2 instance role')
    out = go_task(tmp_path, server, taskfile, f"TOKEN='{IMDS_TOKEN}'\n{cmd}\n}}\nfrom_imds\necho \"$AKI $SAK $ST\"")
    assert out.strip().endswith("AKI SAK ST"), out
    creds = "/latest/meta-data/iam/security-credentials/"
    assert sent(server, "X-aws-ec2-metadata-token") == [
        ("GET", creds, IMDS_TOKEN), ("GET", creds + "role1", IMDS_TOKEN)]
    check_arguments(tmp_path, IMDS_TOKEN)


# ── No new one ─────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", PROVIDERS, ids=IDS)
def test_no_secret_in_a_curl_command(path):
    code = "\n".join(line for line in open(path).read().split("\n") if not line.lstrip().startswith("#"))
    code = re.sub(r"\\\n|(?<=\|)\n", " ", code)   # one line per command
    secret = re.compile(r"(PRIVATE-TOKEN|Authorization|metadata-token): |\$\{?\w*(TOKEN|PASSWORD|PASS|_PAT|API_KEY)\b"
                        r"|\{\{\s*\.\w*(TOKEN|PASSWORD)")
    # A pipe ends a command, so `printf ... "$TOKEN" | curl -H @-` is two parts.
    parts = [p[p.index("curl "):] for line in code.split("\n") for p in line.split("|") if re.search(r"\bcurl ", p)]
    assert parts
    assert [p for p in parts if secret.search(p)] == []
