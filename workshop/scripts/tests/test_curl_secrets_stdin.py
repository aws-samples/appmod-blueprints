"""No password or token may be a curl argument: any local user can read those in `ps` (#1326).

backstage-auth.sh, cleanup-modules-20-30.sh and workshop/Taskfile.yaml send secrets to curl
on stdin. The commands run here with a `curl` that records its arguments and then runs the
real curl against an HTTP server on 127.0.0.1, so each test sees both what `ps` would show
and what the server receives. All secrets are invented. kubectl, aws, git, date and sleep are
fakes. The Taskfile's commands run in go-task, whose shell is not bash.

Run:  python -m pytest workshop/scripts/tests/test_curl_secrets_stdin.py -q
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
BSAUTH = os.path.join(REPO, "scripts", "validation", "backstage-auth.sh")
CLEANUP = os.path.join(REPO, "scripts", "validation", "cleanup-modules-20-30.sh")
TASKFILE = os.path.join(REPO, "workshop", "Taskfile.yaml")
SHELLS = ["bash"] + (["zsh"] if shutil.which("zsh") else [])

PASSWORDS = ["a&b+c%d e", "plain-Passw0rd", "q\"u\\o'te$x`y`", " =@lead;#é "]
BS_TOKEN, GL_TOKEN, CODE = "bs.tok-SECRET", "glpat-SECRET", 'code-SECRET"\\x'
BEARER_BS, BEARER_GL = f"Bearer {BS_TOKEN}", f"Bearer {GL_TOKEN}"

# Records its arguments, then sends hosts the Taskfile hardcodes to the local server.
CURL = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "$FAKE_T/argv.log"
args=()
for a in "$@"; do
  a=${a/#https:\\/\\/git.example/$SERVER}; args+=("${a/#http:\\/\\/169.254.169.254/$SERVER}")
done
exec "$REAL_CURL" "${args[@]}"
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, body="", code=200, **headers):
        body = body if isinstance(body, str) else json.dumps(body)
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def handle_any(self):
        s, path, base = self.server, self.path, self.server.url
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        s.requests.append((self.command, path, self.headers.items(), body))
        if (self.command, path) in s.drop:
            self.close_connection = True   # no answer: curl exits 52
        elif "/keycloak-oidc/start" in path:
            self.answer(code=302, Location=f"{base}/kc/auth?state=S", Set_Cookie="sid=1; Path=/")
        elif path.startswith("/kc/auth"):
            self.answer(f'<form action="{base}/kc/login?session_code=C&amp;execution=E">')
        elif path.startswith("/kc/login"):
            self.answer(code=302, Location=f"{base}/api/auth/keycloak-oidc/handler/frame?code={CODE}")
        elif "/handler/frame" in path:
            frame = {"response": {"backstageIdentity": {"token": BS_TOKEN}}}
            self.answer(f"decodeURIComponent('{urllib.parse.quote(json.dumps(frame))}')")
        elif path == "/oauth/token":
            self.answer({"access_token": GL_TOKEN})
        elif path == "/api/scaffolder/v2/tasks":
            self.answer({"id": "t1"}, 201)
        elif path == "/api/scaffolder/v2/tasks/t1":
            self.answer({"status": s.task_status})
        elif path.endswith("/events"):
            self.answer([{"body": {"stepId": "publish"}}])
        elif path.startswith("/api/catalog/entities/by-name/component/"):
            self.answer({"metadata": {"uid": "u1", "annotations": {
                "backstage.io/managed-by-origin-location": "url:http://loc"}}})
        elif path == "/api/catalog/locations":
            self.answer([{"data": {"id": "l1", "target": "http://loc"}}])
        elif path.startswith(("/api/v4/projects?search=", "/api/v4/users?")):
            self.answer([{"id": 7}])
        elif path.startswith("/latest/"):
            self.answer("imds-SECRET" if path.endswith("/api/token") else "role1")
        else:
            self.answer({"id": 42})

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


@pytest.fixture
def server():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.url = f"http://127.0.0.1:{s.server_port}"
    s.requests, s.drop, s.task_status = [], set(), "completed"
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def environment(tmp_path, server, password=""):
    b = tmp_path / "bin"
    b.mkdir()
    fakes = {"curl": CURL,
             # Each reading is 400 s later, so the 600 s status poll ends after one request.
             "date": '#!/bin/sh\nn=$(($(cat "$FAKE_T/clock" 2>/dev/null || echo 0) + 400)); echo $n | tee "$FAKE_T/clock"\n'}
    for name in ("kubectl", "aws", "git", "sleep"):
        fakes[name] = "#!/bin/sh\nexit 0\n"
    for name, text in fakes.items():
        (b / name).write_text(text)
        (b / name).chmod(0o755)
    (tmp_path / "tmp").mkdir()
    return dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", REAL_CURL=shutil.which("curl"),
                FAKE_T=str(tmp_path), HOME=str(tmp_path), TMPDIR=str(tmp_path / "tmp"), SERVER=server.url,
                BACKSTAGE_URL=server.url, GITLAB_URL=server.url, AWS_REGION="r", USER1_PASSWORD=password)


def run(argv, env, cwd):
    return subprocess.run(argv, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)


def check_arguments(tmp_path, *secrets):
    argv = (tmp_path / "argv.log").read_text()
    for s in secrets:
        for form in {s, urllib.parse.quote(s, safe=""), urllib.parse.quote_plus(s)}:
            assert form not in argv, f"{form!r} is a curl argument"


def sent(server, header="Authorization"):
    """(method, path, value of the header) of every request that carries it."""
    return [(m, p, v) for m, p, hs, _ in server.requests for k, v in hs if k == header]


def form_body(server, path):
    (method, _, headers, body), = [r for r in server.requests if r[1].startswith(path)]
    assert method == "POST"
    assert ("Content-Type", "application/x-www-form-urlencoded") in headers
    return body


def check_login(server, password):
    body = form_body(server, "/kc/login")
    # Byte for byte what curl sent for "password=<value>": no newline, nothing cut at & or +.
    assert body == b"username=user1&password=" + urllib.parse.quote_plus(password).encode()
    frame, = [p for _, p, _, _ in server.requests if "/handler/frame" in p]
    assert frame.endswith(f"?code={CODE}"), "the callback URL changed on the way through stdin"


# ── backstage-auth.sh ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("password", PASSWORDS)
@pytest.mark.parametrize("shell", SHELLS)
def test_backstage_login(tmp_path, server, shell, password):
    env = environment(tmp_path, server, password)
    r = run([shell, "-c", '. "$1"; printf "tok=[%s]" "$BS_TOKEN"', "_", BSAUTH], env, tmp_path)
    assert r.stdout == f"tok=[{BS_TOKEN}]", r.stderr
    check_login(server, password)
    check_arguments(tmp_path, password, CODE, BS_TOKEN)
    assert os.listdir(tmp_path / "tmp") == [], "the secret was left in a temporary file"


@pytest.mark.parametrize("shell", SHELLS)
def test_backstage_api_calls(tmp_path, server, shell):
    env = environment(tmp_path, server, PASSWORDS[0])
    server.task_status = "processing"
    r = run([shell, "-c", '. "$1"; backstage_scaffolder template:default/t \'{"a":"b"}\'; '
             "echo rc=$?; backstage_template_status t", "_", BSAUTH], env, tmp_path)
    assert r.stdout.split() == ["t1", "rc=1", "200"], (r.stdout, r.stderr)
    assert "Last recorded scaffold step: publish" in r.stderr
    task = "/api/scaffolder/v2/tasks"
    assert sent(server) == [("POST", task, BEARER_BS), ("GET", f"{task}/t1", BEARER_BS),
                            ("GET", f"{task}/t1/events", BEARER_BS),
                            ("GET", "/api/catalog/entities/by-name/template/default/t", BEARER_BS)]
    post, = [q for q in server.requests if q[:2] == ("POST", task)]
    assert post[3] == b'{"templateRef": "template:default/t", "values": {"a":"b"}}'
    assert ("Content-Type", "application/json") in post[2]
    check_arguments(tmp_path, PASSWORDS[0], CODE, BS_TOKEN)


# ── cleanup-modules-20-30.sh ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("password", PASSWORDS)
def test_cleanup_script(tmp_path, server, password):
    env = environment(tmp_path, server, password)
    lib = tmp_path / "environment" / "platform-on-eks-workshop" / "scripts" / "validation"
    lib.mkdir(parents=True)
    shutil.copy(BSAUTH, lib)
    for app in ("rust", "java"):
        (tmp_path / "environment" / "applications" / app).mkdir(parents=True)
    r = run(["bash", CLEANUP], env, tmp_path)
    assert r.returncode == 0 and "Cleanup Complete!" in r.stdout, r.stdout + r.stderr
    assert form_body(server, "/oauth/token") == (
        b"grant_type=password&username=user1&password=" + urllib.parse.quote_plus(password).encode())
    want = []
    for app in ("rust", "java"):
        entity = ("GET", f"/api/catalog/entities/by-name/component/default/{app}-cicd-pipeline", BEARER_BS)
        want += [entity, entity, ("GET", "/api/catalog/locations", BEARER_BS),
                 ("DELETE", "/api/catalog/locations/l1", BEARER_BS),
                 ("DELETE", "/api/catalog/entities/by-uid/u1", BEARER_BS)]
    for app in ("rust", "java"):
        want += [("GET", f"/api/v4/projects?search={app}-cicd", BEARER_GL),
                 ("DELETE", "/api/v4/projects/7", BEARER_GL)]
    assert sent(server) == want
    check_arguments(tmp_path, password, CODE, BS_TOKEN, GL_TOKEN)


# ── workshop/Taskfile.yaml ─────────────────────────────────────────────────────────────
def taskfile_parts(task, start, end):
    """The pieces of a task's commands from a line holding `start` to the next holding `end`."""
    text = "\n".join(c for c in yaml.safe_load(open(TASKFILE))["tasks"][task]["cmds"] if isinstance(c, str))
    parts = re.findall(rf"^[^\n]*{re.escape(start)}.*?{re.escape(end)}[^\n]*$", text, re.S | re.M)
    assert parts, f"{task}: {start!r} not found"
    return parts


def go_task(tmp_path, server, cmd):
    task = os.environ.get("TASK_BIN") or shutil.which("task") or shutil.which("go-task")
    if not task:
        pytest.skip("go-task binary not available (set TASK_BIN)")
    d = tmp_path / "tf"
    d.mkdir()
    (d / "Taskfile.yaml").write_text(yaml.safe_dump({
        "version": "3", "set": yaml.safe_load(open(TASKFILE))["set"],
        "vars": {"GIT_DOMAIN": "git.example", "GIT_TOKEN": GL_TOKEN, "GIT_USERNAME": "user1", "REPOS": "r1"},
        "tasks": {"a": {"cmds": [cmd]}}}))
    r = run([task, "-s", "-d", str(d), "a"], environment(tmp_path, server), tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


@pytest.mark.parametrize("task,number", [
    ("prewarm-rust-cicd-phase-a", 0), ("prewarm-rust-cicd", 0), ("prewarm-rust-cicd", 1)])
def test_prewarm_repo_checks(tmp_path, server, task, number):
    part = taskfile_parts(task, '[ -n "{{.GIT_TOKEN}}" ]; then', "REPO_EXISTS=yes")[number]
    out = go_task(tmp_path, server, f'APP=rust; REPO_EXISTS=\n{part}\nfi\necho "$RC $REPO_EXISTS"')
    assert out == "200 yes\n"
    assert sent(server, "PRIVATE-TOKEN") == [("GET", "/api/v4/projects/user1%2Frust-cicd", GL_TOKEN)]
    check_arguments(tmp_path, GL_TOKEN)


def test_gitlab_unprotect_main(tmp_path, server):
    part, = taskfile_parts("gitlab:init-ec2", 'if [ -n "$ROOT_TOKEN" ]; then', "|| true")
    go_task(tmp_path, server, f"ROOT_TOKEN={GL_TOKEN}; REPO=r1\n{part}\nfi")
    assert sent(server, "PRIVATE-TOKEN") == [
        ("DELETE", "/api/v4/projects/user1%2Fr1/protected_branches/main", GL_TOKEN)]
    check_arguments(tmp_path, GL_TOKEN)


@pytest.mark.parametrize("post_fails", [False, True])
def test_gitlab_bot_membership_and_protection(tmp_path, server, post_fails):
    part, = taskfile_parts("gitlab:init-ec2", "# Resolve the bot id", "# Authoritative write")
    members = "/api/v4/projects/42/members"
    if post_fails:
        server.drop.add(("POST", members))
    out = go_task(tmp_path, server, f"ROOT_TOKEN={GL_TOKEN}; BOT_USERNAME=bot\n{part}")
    assert "r1: main protected" in out
    protect = "/api/v4/projects/42/protected_branches"
    want = [("GET", "/api/v4/users?username=bot"), ("GET", "/api/v4/projects/user1%2Fr1"), ("POST", members)]
    # The PUT after `||` needs its own token: the POST has used up its stdin.
    want += [("PUT", f"{members}/7")] if post_fails else []
    want += [("DELETE", f"{protect}/main"),
             ("POST", f"{protect}?name=main&push_access_level=40&merge_access_level=40&allow_force_push=false")]
    assert sent(server, "PRIVATE-TOKEN") == [(m, p, GL_TOKEN) for m, p in want]
    bodies = {m: b for m, p, _, b in server.requests if p.startswith(members)}
    assert bodies["POST"] == b'{"user_id": 7, "access_level": 30}'
    assert bodies.get("PUT") == (b'{"access_level": 30}' if post_fails else None)
    check_arguments(tmp_path, GL_TOKEN)


def test_instance_metadata_token(tmp_path, server):
    part, = taskfile_parts("idc:configure", 'TOKEN=$(curl -s -X PUT', "CREDS=")
    go_task(tmp_path, server, part)
    creds = "/latest/meta-data/iam/security-credentials/"
    assert sent(server, "X-aws-ec2-metadata-token") == [("GET", creds, "imds-SECRET"), ("GET", creds + "role1", "imds-SECRET")]
    check_arguments(tmp_path, "imds-SECRET")


# ── No new one ─────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [BSAUTH, CLEANUP, TASKFILE], ids=os.path.basename)
def test_no_secret_in_a_curl_command(path):
    code = "\n".join(line for line in open(path).read().split("\n") if not line.lstrip().startswith("#"))
    code = re.sub(r"\\\n|(?<=\|)\n", " ", code)   # one line per command
    secret = re.compile(r"(PRIVATE-TOKEN|Authorization|metadata-token): |\$\{?\w*(TOKEN|PASSWORD|_PAT)\b"
                        r"|\{\{\s*\.\w*(TOKEN|PASSWORD)|\$\{?CALLBACK\b")
    # A pipe ends a command, so `printf ... "$TOKEN" | curl -H @-` is two parts.
    parts = [p[p.index("curl "):] for line in code.split("\n") for p in line.split("|") if re.search(r"\bcurl ", p)]
    assert parts
    assert [p for p in parts if secret.search(p)] == []
