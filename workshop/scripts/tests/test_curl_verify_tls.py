"""Every curl in the validation scripts verifies the server's certificate (#1327).

backstage-auth.sh and cleanup-modules-20-30.sh run here with the real curl against HTTPS
servers on 127.0.0.1. The certificates are made for each run. A certificate that is
self-signed, expired or for another host must stop the request before any data is sent, with
a message that shows curl's exit code 60, also when a good server redirects to it. A private
CA works through CURL_CA_BUNDLE. kubectl, aws, git, date and sleep are fakes.

Run:  python -m pytest workshop/scripts/tests/test_curl_verify_tls.py -q
"""
import http.server
import re
import shutil
import ssl
import subprocess
import threading

import pytest

from test_curl_secrets_stdin import BS_TOKEN, BSAUTH, CLEANUP, SHELLS, Handler, environment, run

if not shutil.which("openssl"):
    pytest.skip("openssl not available", allow_module_level=True)

BAD = ["self-signed", "wrong-host", "expired"]
ENTITY = "/api/catalog/entities/by-name/component/default/rust-cicd-pipeline"
TASKS = "/api/scaffolder/v2/tasks"

OPENSSL_CNF = """
[ca]
default_ca = d
[d]
database = index.txt
new_certs_dir = .
serial = serial.txt
default_md = sha256
policy = p
unique_subject = no
[p]
commonName = supplied
[req]
distinguished_name = dn
[dn]
[root]
basicConstraints = critical,CA:TRUE
subjectKeyIdentifier = hash
[local]
subjectAltName = IP:127.0.0.1
[other]
subjectAltName = DNS:other.example
"""


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    d = tmp_path_factory.mktemp("certs")
    (d / "o.cnf").write_text(OPENSSL_CNF)
    (d / "index.txt").write_text("")
    (d / "serial.txt").write_text("01\n")

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=str(d), check=True, capture_output=True, timeout=60)

    openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "key.pem")
    for name, ext in (("ca", "root"), ("self-signed", "local")):
        openssl("req", "-x509", "-new", "-config", "o.cnf", "-extensions", ext, "-key", "key.pem",
                "-subj", f"/CN=test {name}", "-days", "2", "-out", f"{name}.pem")
    openssl("req", "-new", "-config", "o.cnf", "-key", "key.pem", "-subj", "/CN=test server", "-out", "s.csr")
    for name, ext, dates in (("good", "local", ("-days", "2")), ("wrong-host", "other", ("-days", "2")),
                             ("expired", "local", ("-startdate", "20200101000000Z", "-enddate", "20200102000000Z"))):
        openssl("ca", "-batch", "-notext", "-config", "o.cnf", "-extensions", ext, "-keyfile", "key.pem",
                "-cert", "ca.pem", "-in", "s.csr", "-out", f"{name}.pem", *dates)
    return d


class TLSHandler(Handler):
    def handle_any(self):
        s, path = self.server, self.path.split("?")[0]
        s.seen.append((self.command, path))
        if s.divert == (self.command, path, s.seen.count((self.command, path))):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.answer(code=307, Location=s.bad_url + self.path)
        elif s.bad_form and path == "/kc/auth":
            self.answer(f'<form action="{s.bad_url}/kc/login">')
        else:
            Handler.handle_any(self)

    do_GET = do_POST = do_DELETE = handle_any


class TLSServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # a refused handshake is expected


@pytest.fixture
def serve(certs):
    servers = []

    def start(cert):
        s = TLSServer(("127.0.0.1", 0), TLSHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certs / f"{cert}.pem", certs / "key.pem")
        s.socket = context.wrap_socket(s.socket, server_side=True, do_handshake_on_connect=False)
        s.url = f"https://127.0.0.1:{s.server_port}"
        s.requests, s.seen, s.drop, s.task_status = [], [], set(), "completed"
        s.divert, s.bad_form, s.bad_url = None, False, None
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s)
        return s

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def tls_environment(tmp_path, server, ca=None):
    env = environment(tmp_path, server, "SECRET-PASSWORD")
    for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        env.pop(name, None)
    if ca:
        env["CURL_CA_BUNDLE"] = str(ca)
    return env


def login(shell, env, tmp_path):
    return run([shell, "-c", '. "$1"; printf "tok=[%s]" "$BS_TOKEN"', "_", BSAUTH], env, tmp_path)


def cleanup(env, tmp_path):
    lib = tmp_path / "environment" / "platform-on-eks-workshop" / "scripts" / "validation"
    lib.mkdir(parents=True)
    shutil.copy(BSAUTH, lib)
    for app in ("rust", "java"):
        (tmp_path / "environment" / "applications" / app).mkdir(parents=True)
    return run(["bash", CLEANUP], env, tmp_path)


# ── The first request meets a bad certificate ──────────────────────────────────────────
@pytest.mark.parametrize("cert", BAD)
@pytest.mark.parametrize("shell", SHELLS)
def test_login_refuses_a_bad_certificate(tmp_path, serve, certs, shell, cert):
    server = serve(cert)
    r = login(shell, tls_environment(tmp_path, server, certs / "ca.pem"), tmp_path)
    assert r.stdout == "tok=[]", (r.stdout, r.stderr)
    assert "login step 1 (open Backstage) failed: no answer from BACKSTAGE_URL (curl exit 60)" in r.stderr
    assert server.requests == []


@pytest.mark.parametrize("cert", BAD)
@pytest.mark.parametrize("host", ["GITLAB_URL", "BACKSTAGE_URL"])
def test_cleanup_deletes_nothing_after_a_bad_certificate(tmp_path, serve, certs, host, cert):
    bad = serve(cert)
    env = tls_environment(tmp_path, serve("good"), certs / "ca.pem")
    env[host] = bad.url
    r = cleanup(env, tmp_path)
    assert r.returncode == (60 if host == "GITLAB_URL" else 1), (r.returncode, r.stderr)
    assert ("curl: (60)" if host == "GITLAB_URL" else "curl exit 60") in r.stderr, r.stderr
    assert "Deleting" not in r.stdout, r.stdout
    assert bad.requests == []


# ── A private CA ───────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cert,ca", [("good", "ca"), ("self-signed", "self-signed")])
@pytest.mark.parametrize("shell", SHELLS)
def test_login_works_with_a_private_ca(tmp_path, serve, certs, shell, cert, ca):
    r = login(shell, tls_environment(tmp_path, serve(cert), certs / f"{ca}.pem"), tmp_path)
    assert r.stdout == f"tok=[{BS_TOKEN}]", r.stderr


def test_private_ca_is_refused_without_ca_bundle(tmp_path, serve):
    server = serve("good")
    r = login("bash", tls_environment(tmp_path, server), tmp_path)
    assert r.stdout == "tok=[]" and "curl exit 60" in r.stderr, (r.stdout, r.stderr)
    assert server.requests == []


def test_api_calls_work_with_a_private_ca(tmp_path, serve, certs):
    server = serve("good")
    r = run(["bash", "-c", '. "$1"; backstage_scaffolder template:default/t "{}"; echo rc=$?; '
             "backstage_template_status t", "_", BSAUTH], tls_environment(tmp_path, server, certs / "ca.pem"), tmp_path)
    assert r.stdout.split() == ["t1", "rc=0", "200"], (r.stdout, r.stderr)
    assert "curl:" not in r.stderr


def test_cleanup_works_with_a_private_ca(tmp_path, serve, certs):
    r = cleanup(tls_environment(tmp_path, serve("good"), certs / "ca.pem"), tmp_path)
    assert r.returncode == 0 and "Cleanup Complete!" in r.stdout, r.stdout + r.stderr
    assert "curl:" not in r.stderr


# ── A good server leads to a bad one ───────────────────────────────────────────────────
@pytest.fixture
def pair(serve):
    good, bad = serve("good"), serve("self-signed")
    good.bad_url = bad.url
    return good, bad


@pytest.mark.parametrize("cert", BAD)
def test_redirect_to_each_bad_certificate(tmp_path, serve, certs, cert):
    good, bad = serve("good"), serve(cert)
    good.bad_url, good.divert = bad.url, ("GET", "/", 1)
    r = login("bash", tls_environment(tmp_path, good, certs / "ca.pem"), tmp_path)
    assert r.stdout == "tok=[]" and "curl exit 60" in r.stderr, (r.stdout, r.stderr)
    assert bad.requests == []


@pytest.mark.parametrize("divert,step", [
    (("GET", "/", 1), 1),
    (("GET", "/kc/auth", 1), 3),
    ("form", 4),                    # the login form posts to the bad server
    (("POST", "/kc/login", 1), 5),  # Keycloak sends the browser to the bad server
    (("GET", "/api/auth/keycloak-oidc/handler/frame", 1), 5),
])
@pytest.mark.parametrize("shell", SHELLS)
def test_each_login_step_names_a_bad_certificate(tmp_path, pair, certs, shell, divert, step):
    good, bad = pair
    good.bad_form, good.divert = divert == "form", divert
    r = login(shell, tls_environment(tmp_path, good, certs / "ca.pem"), tmp_path)
    assert r.stdout == "tok=[]", (r.stdout, r.stderr)
    line, = [x for x in r.stderr.splitlines() if x.startswith("backstage-auth: login ")]
    assert f"login step {step} " in line and "curl exit 60" in line, line
    assert "SECRET" not in r.stderr and bad.requests == []


@pytest.mark.parametrize("divert,call,stdout", [
    (("POST", TASKS, 1), "backstage_scaffolder t '{}'; echo rc=$?", ["rc=2"]),
    (("GET", f"{TASKS}/t1", 1), "backstage_scaffolder t '{}'; echo rc=$?", ["t1", "rc=1"]),
    (("GET", f"{TASKS}/t1/events", 1), "backstage_scaffolder t '{}'; echo rc=$?", ["t1", "rc=1"]),
    # curl prints the code of the redirect. Callers wait for 200.
    (("GET", "/api/catalog/entities/by-name/template/default/t", 1), "backstage_template_status t", ["307"]),
])
@pytest.mark.parametrize("shell", SHELLS)
def test_each_api_call_shows_a_bad_certificate(tmp_path, pair, certs, shell, divert, call, stdout):
    good, bad = pair
    good.divert, good.task_status = divert, "processing"
    r = run([shell, "-c", f'. "$1"; {call}', "_", BSAUTH],
            tls_environment(tmp_path, good, certs / "ca.pem"), tmp_path)
    assert r.stdout.split() == stdout, (r.stdout, r.stderr)
    assert "curl: (60)" in r.stderr, r.stderr
    assert "SECRET" not in r.stderr and bad.requests == []


@pytest.mark.parametrize("divert,code", [
    (("POST", "/oauth/token", 1), 60),
    (("GET", ENTITY, 1), 60),
    (("GET", ENTITY, 2), 60),
    (("GET", "/api/catalog/locations", 1), 60),
    (("GET", "/api/v4/projects", 1), 60),
    # The script goes on after a failed delete, as it did before.
    (("DELETE", "/api/catalog/locations/l1", 1), 0),
    (("DELETE", "/api/catalog/entities/by-uid/u1", 1), 0),
    (("DELETE", "/api/v4/projects/7", 1), 0),
])
def test_each_cleanup_call_shows_a_bad_certificate(tmp_path, pair, certs, divert, code):
    good, bad = pair
    good.divert = divert
    r = cleanup(tls_environment(tmp_path, good, certs / "ca.pem"), tmp_path)
    assert r.returncode == code, (r.returncode, r.stderr)
    assert "curl: (60)" in r.stderr, r.stderr
    assert "SECRET" not in r.stderr and bad.requests == []


# ── No new one ─────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [BSAUTH, CLEANUP], ids=["backstage-auth", "cleanup"])
def test_no_curl_turns_verification_off(path):
    code = "\n".join(line for line in open(path).read().split("\n") if not line.lstrip().startswith("#"))
    commands = [c for c in re.sub(r"\\\n", " ", code).split("\n") if re.search(r"\bcurl ", c)]
    assert commands
    off = re.compile(r"\s(-[a-zA-Z]*k[a-zA-Z]*|--(proxy-)?insecure)(?=\s|$)")
    assert [c for c in commands if off.search(c)] == []
