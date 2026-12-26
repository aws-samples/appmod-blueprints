"""The commands the IdC messages tell an operator to run must exist and do what they say.

Review 6502155609 on #1392: a manual flag (--scim-only, --keycloak-client-only) refuses a
file with no instance binding and said "run a full refresh". The workshop's full refresh is
`task idc:configure`, whose status: gate skips the task as soon as the git user is in the
identity store, which a failed run leaves behind: the hint led to a run that does nothing.
The messages now quote the retry install:remote:idc runs itself: --force, guarded by the
IDC_CONFIGURE_SKIP knob, and say to retire only a confirmed unused token for a new slot.

These tests check:
* every refusal and hint names that guarded command, the knob and the token advice;
* the command behaves as cited under go-task (skipped plain, runs forced, does nothing
  with the knob), on a copy of the Taskfile with a fake `aws` (no AWS, no network);
* no IdC message cites a bare `task idc:configure`;
* every `task <name>` an IdC task's message cites is a real task, and every script flag
  an IdC message cites exists in configure_identity_center.py.

Run:  python -m pytest scripts/tests/test_idc_cited_commands.py -q
"""
import os
import re
import shutil
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "scripts"))
TASKFILE = os.path.join(REPO, "workshop", "Taskfile.yaml")
CLI = os.path.join(REPO, "scripts", "configure_identity_center.py")
IDC_SOURCES = [os.path.join(REPO, "scripts", "idc", f)
               for f in sorted(os.listdir(os.path.join(REPO, "scripts", "idc")))
               if f.endswith(".py")] + [CLI]
TASK = shutil.which("task")

# Written out here, not imported: the test must fail on a tree that lacks the constant.
GUARDED = '[ "${IDC_CONFIGURE_SKIP:-false}" = "true" ] || task --force idc:configure'
BINDING = {"region": "us-west-2", "instance_id": "1111111111111111", "provider": "p"}


def _refusals():
    from idc.orchestrator import check_manual_binding

    out = []
    for saved in (None, {"region": "eu-west-1", "instance_id": "2", "provider": "p"},
                  {"unreadable": True}):
        with pytest.raises(RuntimeError) as e:
            check_manual_binding(saved, BINDING, "The SCIM token in /tmp/scim-data.json")
        out.append(str(e.value))
    return out


def _hints():
    """Every message that tells the operator to run the flow again."""
    from idc.orchestrator import saved_token_hint
    from idc.provisioning import ERROR, UNREAD_TOKEN_HINT, decide_provider_scim_action

    action, full = decide_provider_scim_action(
        "Automatic provisioning\nStatus\nEnabled\nAccess tokens (2)\n")
    assert action == ERROR, (action, full)
    return {"refusal-unbound": _refusals()[0], "refusal-other": _refusals()[1],
            "refusal-unreadable": _refusals()[2], "saved-token": saved_token_hint("/tmp/x"),
            "unread-token": UNREAD_TOKEN_HINT, "two-tokens": full}


@pytest.mark.parametrize("name", ["refusal-unbound", "refusal-other", "refusal-unreadable",
                                  "saved-token", "unread-token", "two-tokens"])
def test_hint_gives_the_guarded_retry_knob_and_token_advice(name):
    msg = _hints()[name]
    assert GUARDED in msg, msg
    assert "workshop directory" in msg, msg
    assert "IDC_CONFIGURE_SKIP=true" in msg, msg
    assert "confirmed" in msg, msg  # retire only a token confirmed unused / the unread one
    # The refusals still say what to avoid and what to fetch.
    if name.startswith("refusal"):
        assert "without --scim-only or --keycloak-client-only" in msg, msg
        assert "confirmed unused" in msg, msg
    if name == "refusal-unbound":
        assert "1111111111111111 in us-west-2" in msg, msg


def test_scim_only_resume_warns_about_the_knob_itself():
    """--scim-only runs the script directly, so the knob does not guard it: the hint says so
    next to --scim-only, not only in the guarded retry that follows."""
    from idc.orchestrator import saved_token_hint

    msg = saved_token_hint("/tmp/x")
    resume = msg[:msg.index(GUARDED)]
    assert "--scim-only" in resume and "IDC_CONFIGURE_SKIP=true" in resume, resume
    assert resume.index("IDC_CONFIGURE_SKIP=true") > resume.index("--scim-only"), resume


def test_cli_empty_domain_hint_gives_the_guarded_retry():
    env = dict(os.environ, KC_ADMIN_PASSWORD="not-a-real-password")
    res = subprocess.run([sys.executable, CLI, "--region", "us-west-2", "--instance-id", "1",
                          "--keycloak-dns", ""], env=env, capture_output=True, text=True,
                         timeout=120)
    assert res.returncode == 1, res.stderr
    assert GUARDED in res.stderr, res.stderr


def test_the_guard_is_the_one_install_remote_idc_uses():
    """Same knob, same default, same forced task as the build's own retry."""
    (block,) = [c for c in yaml.safe_load(open(TASKFILE))["tasks"]["install:remote:idc"]["cmds"]
                if isinstance(c, str) and "FORCE=" in c]
    assert '[ "{{.IDC_CONFIGURE_SKIP | default "false"}}" = "true" ] || FORCE="--force"' in block
    assert "task $FORCE idc:configure" in block
    # The cited form tests the same variable, with the same default, then forces that task.
    assert GUARDED.startswith('[ "${IDC_CONFIGURE_SKIP:-false}" = "true" ] || ')
    assert GUARDED.endswith("task --force idc:configure")


def _messages(path):
    """The lines of ``path`` that print a message (not comments)."""
    for i, line in enumerate(open(path), 1):
        s = line.strip()
        if s.startswith("#"):
            continue
        if path.endswith(".yaml") and not re.search(r"\b(printf|echo|msg:)", s):
            continue
        yield i, line


# A cite of the task as a reference, not as a command to run.
NOT_A_COMMAND = ("plain `task idc:configure`", "Plain task idc:configure",
                 "arguments task idc:configure gives it", "the caller (task idc:configure)",
                 "A retry of task install (or of idc:configure)")


def test_no_idc_message_cites_a_bare_idc_configure():
    bad = []
    for path in IDC_SOURCES + [TASKFILE]:
        for i, line in _messages(path):
            s = line.replace(GUARDED, "")
            for ref in NOT_A_COMMAND:
                s = s.replace(ref, "")
            if re.search(r"task\s+idc:configure", s):
                bad.append(f"{os.path.relpath(path, REPO)}:{i}: {line.strip()[:120]}")
    assert not bad, "\n".join(bad)


def test_taskfile_retry_messages_quote_the_guarded_command():
    text = open(TASKFILE).read()
    # The five places idc:configure tells the operator to run it again.
    assert text.count(f"'{GUARDED}'") == 5, text.count(f"'{GUARDED}'")


# The tasks whose messages send the operator to IdC commands.
IDC_TASKS = ("idc:configure", "install:remote:idc", "post-install")


def _cmd_text(cmds):
    for c in cmds or []:
        if isinstance(c, str):
            yield c
        elif isinstance(c, dict) and isinstance(c.get("cmd"), str):
            yield c["cmd"]


def test_every_task_an_idc_message_cites_exists():
    """Every `task <name>` printed by the IdC tasks names a task of workshop/Taskfile.yaml,
    the file those messages are printed from (no namespace: no Taskfile includes it)."""
    tasks = yaml.safe_load(open(TASKFILE))["tasks"]
    cite = re.compile(r"\btask\s+(?:--?[a-z]+\s+)*(?:\$[A-Z]+\s+)?([a-z][A-Za-z0-9_.:-]*)")
    bad, seen = [], 0
    for t in IDC_TASKS:
        for cmd in _cmd_text(tasks[t]["cmds"]):
            for line in cmd.splitlines():
                if line.strip().startswith("#") or not re.search(r"\b(printf|echo)\b", line):
                    continue
                for name in cite.findall(line):
                    name = name.rstrip(".:,")
                    seen += 1
                    if name not in tasks:
                        bad.append(f"{t}: task {name}")
    assert seen >= 6, seen  # the scan does find the cites
    assert not bad, "\n".join(bad)


def test_every_flag_an_idc_message_cites_exists():
    src = open(CLI).read()
    flags = set(re.findall(r'add_argument\(\s*"(--[a-z-]+)"', src))
    msgs = " ".join(_hints().values())
    cited = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", msgs)) - {"--force"}
    assert cited and cited <= flags, (cited - flags, flags)
    # The arguments saved_token_hint says task idc:configure passes are the ones it passes.
    (cmd,) = [c for c in yaml.safe_load(open(TASKFILE))["tasks"]["idc:configure"]["cmds"]
              if isinstance(c, str) and "configure_identity_center.py" in c]
    call = cmd[cmd.index("configure_identity_center.py"):]
    passed = set(re.findall(r"(--[a-z-]+)\s", call[:call.index("; then")]))
    assert passed == {"--region", "--workshop-region", "--instance-id", "--keycloak-dns",
                      "--verify-username"}, passed
    from idc.orchestrator import saved_token_hint
    assert all(f in saved_token_hint("/tmp/x") for f in passed)


# --- the command itself, under go-task -------------------------------------------------
FAKE_AWS = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sso-admin list-instances") echo "d-1111111111" ;;
  "identitystore list-users") echo "11111111-2222-3333-4444-555555555555" ;;
  "secretsmanager get-secret-value") echo '{"keycloak_admin_password":"x"}' ;;
  *) echo "unexpected aws call: $*" >&2; exit 1 ;;
esac
"""
# No domain: once idc:configure's cmds run, the first one exits 1 on the empty
# KEYCLOAK_DNS, before any network call. That line is the proof the task really ran.
CONFIG = """aws: {region: us-west-2, accountId: "111122223333"}
hub: {clusterName: acme-hub}
identityCenter: {instanceArn: "arn:aws:sso:::instance/ssoins-1111111111111111", region: us-west-2, adminGroupId: g-1}
gitUsername: user1
"""
RAN = "KEYCLOAK_DNS is empty"


@pytest.mark.skipif(not (TASK and shutil.which("yq") and shutil.which("jq")),
                    reason="needs go-task, yq and jq on PATH")
def test_guarded_retry_runs_where_plain_task_is_skipped(tmp_path):
    ws = tmp_path / "workshop"
    ws.mkdir()
    shutil.copy(TASKFILE, ws / "Taskfile.yaml")
    (tmp_path / "config.local.yaml").write_text(CONFIG)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "aws").write_text(FAKE_AWS)
    (bindir / "aws").chmod(0o755)
    log = tmp_path / "aws.log"
    base = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_AWS_LOG=str(log),
                XDG_CACHE_HOME=str(tmp_path / "cache"))  # go-task's cache too
    base.pop("IDC_CONFIGURE_SKIP", None)

    def sh(cmd, **env):
        log.write_text("")
        res = subprocess.run(["bash", "-c", cmd], cwd=ws, env=dict(base, **env),
                             capture_output=True, text=True, timeout=120)
        return res.returncode, res.stdout + res.stderr, log.read_text().splitlines()

    # The git user is in the identity store: plain task idc:configure does nothing.
    rc, out, calls = sh("task idc:configure")
    assert rc == 0 and RAN not in out, out
    assert any(c.startswith("identitystore list-users") for c in calls), calls
    # The cited command runs the task.
    rc, out, _ = sh(GUARDED)
    assert rc != 0 and RAN in out, out
    # With the knob it does nothing at all: no task, no AWS call.
    rc, out, calls = sh(GUARDED, IDC_CONFIGURE_SKIP="true")
    assert (rc, out, calls) == (0, "", []), (out, calls)
