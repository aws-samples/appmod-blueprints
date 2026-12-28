"""Hermetic tests: gitlab:credential-helper and gitlab:clone-repos keep the GitLab
credential out of clone remotes, shell source and generic helpers (PR #1385 review).

The cmds blocks are read from workshop/Taskfile.yaml, their go-task templates are filled
in here, and they run under bash with the real git, a throwaway HOME / global config,
and fake curl/sleep on PATH. No network.

Run:  python -m pytest workshop/scripts/tests/test_gitlab_clone_credential_helper.py -q
"""
import os
import re
import shutil
import stat
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
TASKFILE = os.path.join(REPO, "workshop", "Taskfile.yaml")
SECRET = "S3cr3t@pw:do-not-leak"
DOMAIN = "gitlab.test"
USER = "user1"
REPOS = "fleet-config java rust golang dotnet next-js"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _task(name):
    with open(TASKFILE) as f:
        return yaml.safe_load(f)["tasks"][name]


def _block(name):
    blocks = [c for c in _task(name)["cmds"] if isinstance(c, str) and "\n" in c]
    assert len(blocks) == 1, name
    return blocks[0]


def _render(text):
    text = re.sub(r"\{\{\.C_[A-Z]+\}\}", "", text)
    text = (text.replace("{{.GIT_DOMAIN}}", DOMAIN)
                .replace("{{.GIT_USERNAME}}", USER)
                .replace("{{.REPOS}}", REPOS))
    assert "{{" not in text, re.findall(r"\{\{[^}]*\}\}", text)
    return text


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for tool in ("curl", "sleep"):
        p = bin_ / tool
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    generic = tmp_path / "generic-store"
    sysconf = tmp_path / "system-gitconfig"
    # An inherited generic helper, as /etc/gitconfig or a base image may carry.
    sysconf.write_text("[credential]\n\thelper = store --file=%s\n" % generic)
    e = {
        "PATH": "%s:%s" % (bin_, os.environ["PATH"]),
        "HOME": str(home),
        "GIT_CONFIG_SYSTEM": str(sysconf),
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PASSWORD": SECRET,
    }
    return {"env": e, "home": home, "generic": generic, "tmp": tmp_path}


def _run(script, e):
    return subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True)


def _cred_file(home):
    return home / ".config" / "git" / "peeks-gitlab-credentials"


# --- point 1: the clone guard never expands the password into shell source ---------

def test_clone_repos_source_never_templates_the_password():
    task = _task("gitlab:clone-repos")
    assert task["env"]["GIT_PASSWORD"] == "{{.GIT_PASSWORD}}"
    for c in task["cmds"]:
        text = c if isinstance(c, str) else ""
        assert "{{.GIT_PASSWORD}}" not in text
    assert '[ -z "$GIT_PASSWORD" ]' in _block("gitlab:clone-repos")


def test_clone_repos_guard_skips_without_credential(env):
    e = dict(env["env"], GIT_PASSWORD="")
    r = _run(_render(_block("gitlab:clone-repos")), e)
    assert r.returncode == 0
    assert "skipping clone-repos" in r.stdout
    assert not (env["home"] / "environment").exists()


# --- point 2: no `approve` unless the host-scoped helper config succeeded ----------

def test_helper_seeds_only_its_own_store(env):
    r = _run(_render(_block("gitlab:credential-helper")), env["env"])
    assert r.returncode == 0, r.stderr
    assert SECRET.split("@")[0] in _cred_file(env["home"]).read_text()
    assert not env["generic"].exists()


def test_helper_config_failure_skips_approve(env):
    # Global config is unwritable: every `git config --global` write fails.
    ro = env["tmp"] / "ro"
    ro.mkdir()
    e = dict(env["env"], GIT_CONFIG_GLOBAL=str(ro / "gitconfig"))
    ro.chmod(0o500)
    try:
        r = _run(_render(_block("gitlab:credential-helper")), e)
    finally:
        ro.chmod(0o700)
    if os.geteuid() == 0:
        pytest.skip("root can write a 0500 directory")
    assert r.returncode == 0
    assert "could not configure the git credential helper" in r.stdout
    # Without the gate, approve hands the credential to the inherited generic helper.
    assert not env["generic"].exists()
    assert not _cred_file(env["home"]).exists()


# --- point 3: the migration rewrites only the workshop remote ----------------------

def _clone_with_origin(home, repo, url):
    dest = home / "environment" / repo if repo == "fleet-config" else \
        home / "environment" / "applications" / repo
    dest.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(dest)], check=True)
    subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", url], check=True)
    return dest


def _origin(dest):
    return subprocess.run(["git", "-C", str(dest), "config", "--get", "remote.origin.url"],
                          capture_output=True, text=True).stdout.strip()


def test_migration_rewrites_only_the_workshop_remote(env):
    home = env["home"]
    ws = "https://%s/%s/%%s.git" % (DOMAIN, USER)
    origins = {
        # Pre-fix workshop clone, password containing @ and :
        "fleet-config": "https://%s:%s@%s/%s/fleet-config.git" % (USER, SECRET, DOMAIN, USER),
        "java": "https://%s:pw@%s/%s/java.git" % (USER, DOMAIN, USER),
        # Participant fork on the same host, another path
        "rust": "https://me:tok@%s/me/rust.git" % DOMAIN,
        # Custom origin on another host
        "golang": "https://me:tok@github.com/me/golang.git",
        # Already credential-free
        "dotnet": ws % "dotnet",
        # Other repo name under the workshop user
        "next-js": "https://%s:pw@%s/%s/my-next-js.git" % (USER, DOMAIN, USER),
    }
    dests = {r: _clone_with_origin(home, r, u) for r, u in origins.items()}
    assert _run(_render(_block("gitlab:credential-helper")), env["env"]).returncode == 0
    r = _run(_render(_block("gitlab:clone-repos")), env["env"])
    assert r.returncode == 0, r.stderr
    assert _origin(dests["fleet-config"]) == ws % "fleet-config"
    assert _origin(dests["java"]) == ws % "java"
    for repo in ("rust", "golang", "next-js", "dotnet"):
        assert _origin(dests[repo]) == origins[repo], repo
    assert SECRET not in r.stdout + r.stderr


# --- review r2: no origin rewrite while the helper cannot authenticate -------------

def test_migration_skipped_when_helper_not_ready(env):
    home = env["home"]
    old = "https://%s:pw@%s/%s/java.git" % (USER, DOMAIN, USER)
    dest = _clone_with_origin(home, "java", old)
    # The helper task never ran (or its seed failed): no store answers for this host.
    r = _run(_render(_block("gitlab:clone-repos")), env["env"])
    assert r.returncode == 0, r.stderr
    assert _origin(dest) == old
    assert "credential helper is not ready" in r.stdout
    assert "Retry: task workshop:gitlab:credential-helper" in r.stdout
    assert "remote not rewritten" in r.stdout
    assert SECRET not in r.stdout + r.stderr


# --- review r3: readiness means this workshop's username AND credential ------------

def _seed_generic(env, user, password):
    # An older credential still answering for the host through the inherited generic
    # helper, as when gitlab:credential-helper failed before resetting this host's list.
    from urllib.parse import quote
    env["generic"].write_text("https://%s:%s@%s\n" % (quote(user, safe=""), quote(password, safe=""), DOMAIN))


@pytest.mark.parametrize("user,password", [
    ("olduser", SECRET),           # another username, same credential
    (USER, "stale-password"),      # the workshop username, an outdated credential
    ("olduser", "stale-password"),
])
def test_migration_skipped_when_helper_answers_another_credential(env, user, password):
    home = env["home"]
    old = "https://%s:pw@%s/%s/java.git" % (USER, DOMAIN, USER)
    dest = _clone_with_origin(home, "java", old)
    _seed_generic(env, user, password)
    r = _run(_render(_block("gitlab:clone-repos")), env["env"])
    assert r.returncode == 0, r.stderr
    assert _origin(dest) == old
    assert "credential helper is not ready" in r.stdout
    assert "remote not rewritten" in r.stdout
    out = r.stdout + r.stderr
    assert SECRET not in out and "stale-password" not in out and "olduser" not in out


def test_migration_runs_when_generic_helper_answers_the_workshop_credential(env):
    # Control for the test above: the same path with the expected answer rewrites.
    home = env["home"]
    old = "https://%s:pw@%s/%s/java.git" % (USER, DOMAIN, USER)
    dest = _clone_with_origin(home, "java", old)
    _seed_generic(env, USER, SECRET)
    r = _run(_render(_block("gitlab:clone-repos")), env["env"])
    assert r.returncode == 0, r.stderr
    assert _origin(dest) == "https://%s/%s/java.git" % (DOMAIN, USER)
    assert "credential helper is not ready" not in r.stdout
    assert SECRET not in r.stdout + r.stderr
