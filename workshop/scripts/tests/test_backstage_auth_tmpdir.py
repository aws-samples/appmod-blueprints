"""Hermetic tests for the temporary files of backstage_get_token
(scripts/validation/backstage-auth.sh).

The login used to write its steps to four fixed files (/tmp/_bs_s2.txt, _bs_s3.txt,
_bs_s4.txt, _bs_frame.txt), so two overlapping calls on one host overwrote each other's
files and the first call's EXIT trap deleted the second's. Each call now writes into its
own `mktemp -d` directory, removed whole by the EXIT trap. These tests pin that:

1. every login file is written under a private, mode-0700 `$TMPDIR/backstage-auth.*`
   directory, a new one per call, and nothing is left in TMPDIR afterwards;
2. four calls whose login steps overlap each get their own token;
3. when `mktemp -d` fails (or returns nothing, or returns a regular file), the call stops
   before the first login request, including where set -e is ignored (sourced `if`,
   backstage_template_status's `|| true`), so nothing is written at the filesystem root;
4. a TMPDIR that contains a space or a quote still gives the token and is left empty
   (the frame path is passed to python quoted, and the trap quotes the directory);
5. with TMPDIR unset the directory is created under /tmp.

What a failed login reports is pinned in test_backstage_auth_failures.py, which reuses the
fakes here.

The fake curl refuses a request whose URL is not the one its step must use, writes the
step files the helper expects, logs every -D/-o path with the
mode of its directory, and returns the token in $FAKE_TOK. With FAKE_BARRIER=N it waits,
after writing the frame, until N calls have written theirs, so the overlap is certain.

Run:  python -m pytest workshop/scripts/tests/test_backstage_auth_tmpdir.py -q
"""
import os
import re
import shutil
import signal
import subprocess
import time

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
BSAUTH = os.path.join(REPO, "scripts", "validation", "backstage-auth.sh")
REAL_MKTEMP = shutil.which("mktemp")
ZSH = shutil.which("zsh")

FAKE_CURL = r'''#!/usr/bin/env bash
out="" hdr="" auth="" url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -D) hdr="$2"; shift ;;
    -H) h="$2"; [ "$h" != @- ] || h=$(cat)
      case "$h" in Authorization:*) auth="$h" ;; esac; shift ;;
    -K) url=$(sed -n 's/^url = "\(.*\)"$/\1/p'); shift ;;
    --data-urlencode) case "$2" in *@-) cat > /dev/null ;; esac; shift ;;
    https://*) url="$1" ;;
  esac
  shift
done
case "$url" in
  */api/catalog/*)
    printf '%s\n' "$auth" >> "$FAKE_T/catalog.log"
    case "$auth" in *"Bearer "?*) printf 200 ;; *) printf 401 ;; esac
    exit 0 ;;
esac
case "$url" in
  */api/scaffolder/*) echo "$url" >> "$FAKE_T/scaffolder.log"; printf '{}\n401'; exit 0 ;;
esac
tok="${FAKE_TOK:-TOK}"
for p in "$hdr" "$out"; do
  if [ -n "$p" ] && [ "$p" != /dev/null ]; then
    printf '%s\t%s\n' "$p" "$(ls -ld "$(dirname "$p")" 2>/dev/null | cut -c1-10)" >> "$FAKE_T/paths.log"
  fi
done
# Which step this is, by the file it writes, and the one URL that step must request. Each
# URL comes from the answer of the step before, so reading the wrong step file shows up.
case "$hdr$out" in
  *_bs_s2.txt*) step=2; want='https://bs.example/api/auth/keycloak-oidc/start?scope=openid%20profile%20email&env=production' ;;
  *_bs_s3.txt) step=3; want='https://kc.example/auth?state=SECRET-STATE' ;;
  *_bs_s4.txt*) step=4; want='https://kc.example/login?session_code=SECRET-SESSION&execution=E1' ;;
  *_bs_frame.txt) step=5; want='https://bs.example/api/auth/keycloak-oidc/handler/frame?code=SECRET-CODE' ;;
  *) step=1; want='https://bs.example' ;;
esac
echo "$step" >> "$FAKE_T/steps.log"
if [ "$url" != "$want" ]; then
  echo "step $step: got '$url', want '$want'" >> "$FAKE_T/bad-urls.log"; exit 3
fi
# A test replaces what a step returns with answer.<step>, and its exit code with exit.<step>.
if [ -f "$FAKE_T/answer.$step" ] || [ -f "$FAKE_T/exit.$step" ]; then
  if [ -f "$FAKE_T/answer.$step" ]; then cat "$FAKE_T/answer.$step" > "${hdr:-$out}"; fi
  exit "$(cat "$FAKE_T/exit.$step" 2>/dev/null || echo 0)"
fi
case "$step" in
  # curl exits 47 for a redirect it was told not to follow (-L --max-redirs 0).
  2) printf 'HTTP/2 302\r\nlocation: https://kc.example/auth?state=SECRET-STATE\r\n' > "$hdr"; exit 47 ;;
  3) echo '<form action="https://kc.example/login?session_code=SECRET-SESSION&amp;execution=E1">' > "$out" ;;
  4) printf 'HTTP/2 302\r\nlocation: https://bs.example/api/auth/keycloak-oidc/handler/frame?code=SECRET-CODE\r\n' > "$hdr"; exit 47 ;;
  5)
    echo "decodeURIComponent('%7B%22response%22%3A%7B%22backstageIdentity%22%3A%7B%22token%22%3A%22${tok}%22%7D%7D%7D')" > "$out"
    if [ -n "${FAKE_BARRIER:-}" ]; then
      : > "$FAKE_T/ready.$tok"
      i=0
      while [ "$(ls "$FAKE_T" | grep -c '^ready\.')" -lt "$FAKE_BARRIER" ] && [ $i -lt 200 ]; do
        sleep 0.05; i=$((i + 1))
      done
    fi ;;
esac
exit 0
'''

FAKE_MKTEMP = '''#!/usr/bin/env bash
if [ "$FAKE_MKTEMP" = redirect ]; then
  echo "$@" >> "$FAKE_T/mktemp.args"; exec "%s" -d "$FAKE_T/redir/${2##*/}"
fi
case " $* " in
  *" -d "*)
    case "$FAKE_MKTEMP" in
      fail) exit 1 ;;
      empty) exit 0 ;;
      file) : > "$FAKE_T/not-a-dir"; echo "$FAKE_T/not-a-dir"; exit 0 ;;
    esac ;;
esac
exec "%s" "$@"
''' % (REAL_MKTEMP, REAL_MKTEMP)

DIR_RE = r"backstage-auth\.[A-Za-z0-9]{6}"


def setup(tmp_path, tmpdir_name="tmp", mktemp_mode=None):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "curl").write_text(FAKE_CURL)
    os.chmod(b / "curl", 0o755)
    if mktemp_mode:
        (b / "mktemp").write_text(FAKE_MKTEMP)
        os.chmod(b / "mktemp", 0o755)
    td = tmp_path / tmpdir_name
    td.mkdir()
    env = dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", FAKE_T=str(tmp_path), TMPDIR=str(td),
               HOME=str(tmp_path), BACKSTAGE_URL="https://bs.example", USER1_PASSWORD="pw")
    if mktemp_mode:
        env["FAKE_MKTEMP"] = mktemp_mode
    return env, td


def logged(tmp_path):
    p = tmp_path / "paths.log"
    if not p.exists():
        return []
    return [tuple(line.split("\t")) for line in p.read_text().splitlines()]


def steps(tmp_path):
    """The login steps that sent a request, in order."""
    p = tmp_path / "steps.log"
    return p.read_text().split() if p.exists() else []


def run_exec(env, **extra):
    return subprocess.run(["bash", BSAUTH], env=dict(env, **extra), capture_output=True, text=True, timeout=60)


def run_sourced(shell, env, expr='printf "tok=[%s]\\n" "$BS_TOKEN"'):
    return subprocess.run([shell, "-c", f'. "$1"; {expr}', "_", BSAUTH], env=env,
                          capture_output=True, text=True, timeout=60)


SHELLS = ["bash"] + (["zsh"] if ZSH else [])


def test_get_token_writes_only_under_private_tmpdir(tmp_path):
    env, td = setup(tmp_path)
    dirs = []
    for n in (1, 2):
        before = len(logged(tmp_path))
        r = run_exec(env)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "TOK"
        entries = logged(tmp_path)[before:]
        names = sorted(os.path.basename(p) for p, _ in entries)
        assert names == ["_bs_frame.txt", "_bs_s2.txt", "_bs_s3.txt", "_bs_s4.txt"], entries
        for p, mode in entries:
            assert re.fullmatch(re.escape(str(td)) + "/" + DIR_RE + r"/_bs_\w+\.txt", p), p
            assert mode == "drwx------", (p, mode)
        call_dirs = {os.path.dirname(p) for p, _ in entries}
        assert len(call_dirs) == 1, call_dirs
        dirs.append(call_dirs.pop())
        assert os.listdir(td) == [], f"call {n} left {os.listdir(td)}"
    assert dirs[0] != dirs[1], "two calls shared one directory"
    assert steps(tmp_path) == ["1", "2", "3", "4", "5"] * 2
    assert not (tmp_path / "bad-urls.log").exists(), (tmp_path / "bad-urls.log").read_text()


def test_get_token_concurrent_calls_get_own_token(tmp_path):
    env, td = setup(tmp_path)
    toks = ["T1", "T2", "T3", "T4"]
    procs = [subprocess.Popen(["bash", BSAUTH], env=dict(env, FAKE_TOK=t, FAKE_BARRIER=str(len(toks))),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for t in toks]
    got = {}
    for t, p in zip(toks, procs):
        out, err = p.communicate(timeout=60)
        got[t] = (out.strip(), err.strip()[-300:])
    assert {t: v[0] for t, v in got.items()} == {t: t for t in toks}, got
    assert len({os.path.dirname(p) for p, _ in logged(tmp_path)}) == len(toks)
    assert os.listdir(td) == []


@pytest.mark.parametrize("mode", ["fail", "empty", "file"])
@pytest.mark.parametrize("shell", SHELLS)
def test_get_token_mktemp_d_failure_stops_before_curl_sourced(tmp_path, shell, mode):
    # Sourced: the source block calls the function in an `if` condition.
    env, td = setup(tmp_path, mktemp_mode=mode)
    r = run_sourced(shell, env)
    assert "backstage-auth: cannot create a temporary directory" in r.stderr, r.stderr
    assert "tok=[]" in r.stdout, r.stdout
    assert logged(tmp_path) == [], logged(tmp_path)
    assert os.listdir(td) == [], "cookie jar left behind"


@pytest.mark.parametrize("mode", ["fail", "empty", "file"])
def test_get_token_mktemp_d_failure_stops_before_curl_template_status(tmp_path, mode):
    # backstage_template_status calls the function with `|| true`: set -e is ignored there
    # in every shell, so only the explicit check keeps the files away from `/`.
    env, td = setup(tmp_path, mktemp_mode=mode)
    r = run_sourced("bash", env, "backstage_template_status")
    assert r.stdout.strip().splitlines()[-1] == "401", (r.stdout, r.stderr)
    assert logged(tmp_path) == [], logged(tmp_path)
    assert (tmp_path / "catalog.log").read_text().splitlines() == ["Authorization: Bearer "]
    assert os.listdir(td) == []


@pytest.mark.parametrize("name", ["with space", "a'b"])
@pytest.mark.parametrize("shell", SHELLS)
def test_get_token_tmpdir_with_space_or_quote(tmp_path, shell, name):
    env, td = setup(tmp_path, tmpdir_name=name)
    r = run_sourced(shell, env)
    assert "tok=[TOK]" in r.stdout, (r.stdout, r.stderr)
    assert len(logged(tmp_path)) == 4
    assert all(p.startswith(str(td) + "/") for p, _ in logged(tmp_path))
    assert os.listdir(td) == [], f"left {os.listdir(td)}"


@pytest.mark.parametrize("shell", SHELLS)
def test_tmpdir_unset_defaults_to_tmp(tmp_path, shell):
    # The fake mktemp records its arguments and creates the directory under tmp_path, so
    # nothing is written to the real /tmp.
    env, _ = setup(tmp_path, mktemp_mode="redirect")
    del env["TMPDIR"]
    (tmp_path / "redir").mkdir()
    r = run_sourced(shell, env)
    assert "tok=[TOK]" in r.stdout, (r.stdout, r.stderr)
    assert (tmp_path / "mktemp.args").read_text().splitlines() == ["-d /tmp/backstage-auth.XXXXXX"]
    assert os.listdir(tmp_path / "redir") == []


# Blocks inside the login, right after the first request, so a signal can be delivered
# while the private directory exists and holds the step files.
FAKE_CURL_BLOCKING = r'''#!/usr/bin/env bash
hdr=""
while [ $# -gt 0 ]; do
  case "$1" in -D) hdr="$2"; shift ;; esac
  shift
done
case "$hdr" in
  *_bs_s2.txt) : > "$FAKE_T/in-login"; sleep 60 ;;
esac
exit 0
'''

SIGNALS = [("INT", signal.SIGINT), ("TERM", signal.SIGTERM), ("HUP", signal.SIGHUP)]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name,sig", SIGNALS, ids=[s[0] for s in SIGNALS])
def test_signal_during_login_still_removes_the_private_tmpdir(tmp_path, shell, name, sig):
    """A Ctrl-C or a kill during the login must not leave the token behind.

    zsh does not run an EXIT trap when the shell is killed by a signal, so a signal
    during the login left $TMPDIR/backstage-auth.XXXXXX/ in place with _bs_frame.txt
    (the identity token) and the cookie jar inside. The files are only readable by
    the owner, so this is leftover state rather than exposure, but it is exactly what
    the private directory was introduced to avoid.

    Against the helper without the signal traps, these cases fail for INT-zsh and
    TERM-zsh only: HUP under zsh 5.9 already ran the trap, and bash 5.2 cleaned up on
    all three. All six are kept so the behaviour is uniform rather than resting on the
    cases that happened to work in one shell build.
    """
    env, td = setup(tmp_path)
    curl = tmp_path / "bin" / "curl"
    curl.write_text(FAKE_CURL_BLOCKING)
    os.chmod(curl, 0o755)
    p = subprocess.Popen([shell, "-c", '. "$1"', "_", BSAUTH], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    marker = tmp_path / "in-login"
    for _ in range(200):
        if marker.exists():
            break
        time.sleep(0.05)
    assert marker.exists(), "the login never reached its first request"
    assert any(re.fullmatch(DIR_RE, d.name) for d in td.iterdir()), \
        "the private directory does not exist yet, so this would pass for the wrong reason"
    # A Ctrl-C reaches the whole foreground process group, not only the top-level shell.
    pgid = os.getpgid(p.pid)
    os.killpg(pgid, sig)
    try:
        p.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(pgid, signal.SIGKILL)
        pytest.fail(f"{shell} did not exit on SIG{name}")
    # The top-level shell dies at once, but the directory belongs to the subshell that
    # `BS_TOKEN=$(backstage_get_token)` forked — a separate process that is still running
    # its trap. Wait for the whole group to go, or this reads a cleanup that has simply
    # not happened yet. A real leak never clears, so the bound only costs time on failure.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.killpg(pgid, signal.SIGKILL)
        pytest.fail(f"SIG{name} under {shell}: the login group never exited")
    leftovers = sorted(d.name for d in td.iterdir())
    assert leftovers == [], f"SIG{name} under {shell} left {leftovers} behind"
