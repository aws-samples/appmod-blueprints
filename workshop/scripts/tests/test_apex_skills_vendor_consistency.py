"""Consistency tests for the vendored APEX skills corpus (`.kiro/skills`).

`scripts/sync-apex-skills.sh` vendors a pinned subset of
aws-samples/sample-apex-skills into `.kiro/skills/` and records the pin in
`.kiro/skills/APEX_VERSION`. Three things then have to stay in lockstep, and
nothing used to check any of them:

- the path the script writes to, versus the path every doc tells a maintainer to
  look at (the retired hack-side Kiro directory was folded into the root
  `.kiro/` by c66358ef6, which left the script and the docs pointing at a
  directory that no longer exists);
- the pin in the script versus the pin recorded in APEX_VERSION, and the set of
  directories actually on disk;
- the skill descriptions baked by hand into the agent's system prompt
  ("Skills index" in chart/files/aiops-agent-app.yaml) versus the descriptions
  in the vendored SKILL.md files. The index is what makes the agent decide which
  skill to pull, so drift there is user-visible.

Run:  python -m pytest workshop/scripts/tests/test_apex_skills_vendor_consistency.py -q
"""
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SKILLS_DIR = os.path.join(REPO, ".kiro", "skills")
APEX_VERSION = os.path.join(SKILLS_DIR, "APEX_VERSION")
SYNC_SCRIPT = os.path.join(REPO, "scripts", "sync-apex-skills.sh")
PATCH_DIR = os.path.join(REPO, "scripts", "apex-patches")
CHART = os.path.join(REPO, "workshop", "aiops-agent", "chart")
VALUES = os.path.join(CHART, "values.yaml")
PUBLIC_ECR_BUILDSPEC = os.path.join(REPO, "workshop", "aiops-agent",
                                    "buildspec-public-ecr.yaml")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

# Kiro refuses a SKILL.md whose front-matter description exceeds this.
KIRO_DESCRIPTION_LIMIT = 1024

# The retired hack-side Kiro directory, folded into the root .kiro/ by c66358ef6.
# Assembled at runtime so this file does not match its own search below.
RETIRED_KIRO_DIR = "hack/" + ".kiro"


def apex_version():
    """Parse APEX_VERSION into a dict (it is `key=value` lines plus comments)."""
    out = {}
    with open(APEX_VERSION, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def skill_description(name):
    """The front-matter `description` of a skill, whitespace-normalised."""
    path = os.path.join(SKILLS_DIR, name, "SKILL.md")
    text = open(path, encoding="utf-8").read()
    fm = re.match(r"^---\n(.*?)\n---", text, re.S)
    assert fm, f"{name}/SKILL.md has no YAML front matter"
    raw = re.search(r"^description:\s*(.*(?:\n[ \t]+.*)*)", fm.group(1), re.M)
    assert raw, f"{name}/SKILL.md front matter has no description"
    return " ".join(raw.group(1).split()).strip("\"'")


def test_no_stale_hack_kiro_references():
    """No tracked file may point at the retired hack-side Kiro directory."""
    r = subprocess.run(["git", "grep", "-l", RETIRED_KIRO_DIR],
                       cwd=REPO, capture_output=True, text=True, timeout=60)
    # rc 1 = no match (what we want); rc 0 = matches found; rc >1 = git error.
    assert r.returncode in (0, 1), r.stderr
    offenders = [p for p in r.stdout.split() if p]
    assert not offenders, (
        f"these files reference {RETIRED_KIRO_DIR}, which was folded into the "
        f"root .kiro by c66358ef6 and no longer exists: {offenders}")
    assert not os.path.isdir(os.path.join(REPO, *RETIRED_KIRO_DIR.split("/"))), (
        f"{RETIRED_KIRO_DIR} exists again — this test and the docs need revisiting")


def test_sync_script_writes_to_the_real_skills_dir():
    """SKILLS_DIR must resolve to the directory the overlay actually reads."""
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    m = re.search(r'^SKILLS_DIR="([^"]+)"', script, re.M)
    assert m, "SKILLS_DIR assignment not found in sync-apex-skills.sh"
    assert m.group(1) == "$REPO_ROOT/.kiro/skills", (
        f"SKILLS_DIR is {m.group(1)!r}; the vendored skills and the "
        "skills-overlay Dockerfile both use $REPO_ROOT/.kiro/skills")


def test_swap_loop_uses_renames_not_recursive_delete():
    """The in-place swap must never recursively delete a skill directory.

    `rm -rf` walks the tree and can abort part-way on an undeletable child,
    leaving a mangled skill. Renames cannot be partial.
    """
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    swap = script[script.index("# Swap into place"):script.index("# Record pinned")]
    # Comments in this block discuss rm -rf on purpose; judge the code only.
    code = "\n".join(l for l in swap.splitlines()
                     if l.strip() and not l.lstrip().startswith("#"))
    assert "rm -rf" not in code, (
        "the swap loop recursively deletes a skill directory; use renames so a "
        "failure cannot leave it half-removed")
    assert code.count("mv ") >= 2, (
        "the swap loop should displace the original and rename the new one in")


def test_lock_and_staging_guards_are_in_place():
    """Text guard for the two recovery rules, over code lines only.

    - The script never removes an existing lock itself: two runs that both saw
      the same dead PID could otherwise each remove it, the second removal
      deleting the lock the first had just taken. The only `rm` of the lock is
      the release in the EXIT trap, gated on LOCK_HELD.
    - The staging dir is a fresh mktemp dir, not a PID-derived name, so a
      recycled PID cannot point a run at (and clear) a crashed run's leftover.
    - The sweep runs only once the lock is held, and skips other users' dirs.

    The behavioural tests below reproduce both data losses; this catches the
    guards being edited away in a way those fixtures might not exercise.
    """
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    code = "\n".join(l for l in script.splitlines()
                     if l.strip() and not l.lstrip().startswith("#"))
    assert code.count('rm -rf "$LOCK"') == 1, (
        "the lock is removed somewhere other than the EXIT trap's release")
    release = code[code.index('if [ "${LOCK_HELD:-0}" -eq 1 ]'):]
    assert release.index('rm -rf "$LOCK"') < release.index("fi"), (
        "the lock release is no longer gated on this run holding the lock")
    assert 'STAGE="$(mktemp -d ' in code, "the staging dir is not a fresh mktemp dir"
    assert ".apex-staging-$$" not in code, "the staging dir name is PID-derived again"
    lock_taken = code.index('if mkdir "$LOCK"')
    sweep = code.index('for stale in ')
    assert lock_taken < sweep < code.index('STAGE="$(mktemp'), (
        "the sweep must run after the lock is taken and before STAGE is made")
    assert '[ ! -O "$stale" ]' in code, (
        "the sweep does not skip directories owned by another user")


def test_apex_ref_matches_recorded_pin():
    """The script's pin and the recorded pin must not drift apart."""
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    m = re.search(r'^APEX_REF="([^"]+)"', script, re.M)
    assert m, "APEX_REF assignment not found in sync-apex-skills.sh"
    assert m.group(1) == apex_version()["tag"], (
        f'APEX_REF={m.group(1)!r} but APEX_VERSION records '
        f'tag={apex_version()["tag"]!r} — re-run scripts/sync-apex-skills.sh')


def test_vendored_skills_match_recorded_list():
    """Every skill APEX_VERSION claims is vendored must be on disk with a SKILL.md."""
    for name in apex_version()["skills"].split():
        skill_md = os.path.join(SKILLS_DIR, name, "SKILL.md")
        assert os.path.isfile(skill_md), (
            f"APEX_VERSION lists {name} but {skill_md} is missing — the vendored "
            "tree and the recorded pin disagree")


def test_skill_descriptions_under_kiro_limit():
    """A description over 1024 chars makes Kiro reject the skill."""
    too_long = {}
    for entry in sorted(os.listdir(SKILLS_DIR)):
        if os.path.isfile(os.path.join(SKILLS_DIR, entry, "SKILL.md")):
            n = len(skill_description(entry))
            if n > KIRO_DESCRIPTION_LIMIT:
                too_long[entry] = n
    assert not too_long, (
        f"descriptions over Kiro's {KIRO_DESCRIPTION_LIMIT}-char limit: {too_long}")


def test_skills_mcp_tag_lockstep():
    """The chart default and the publish buildspec must name the same image tag.

    `.kiro/skills` is baked into the skills-mcp image, so a corpus change only
    reaches a cluster once that tag is republished. If the two drift, the chart
    consumes a tag the pipeline never pushes.
    """
    values = yaml.safe_load(open(VALUES, encoding="utf-8"))
    chart_tag = values["images"]["skillsMcp"]["tag"]
    buildspec = yaml.safe_load(open(PUBLIC_ECR_BUILDSPEC, encoding="utf-8"))
    build_tag = buildspec["env"]["variables"]["SKILLS_MCP_TAG"]
    assert chart_tag == build_tag, (
        f"chart values.yaml images.skillsMcp.tag={chart_tag!r} but "
        f"buildspec-public-ecr.yaml SKILLS_MCP_TAG={build_tag!r}")


@needs_helm
def test_chart_skills_index_matches_skill_descriptions(tmp_path):
    """Each baked "Skills index" entry must still be a prefix of its description.

    The index is hand-maintained and truncated, so the assertion is "prefix of",
    not equality. Bumping the APEX pin rewrites descriptions upstream; without
    this test that drift is invisible (the only existing assertion pins the
    literal `# Skills index` heading, not its content).
    """
    f = tmp_path / "v.yaml"
    f.write_text(yaml.safe_dump({"accountId": "111111111111",
                                 "clusterPrefix": "peeks",
                                 "gitlabDomain": "gitlab.example.invalid",
                                 "fleetRepoUrl":
                                     "https://gitlab.example.invalid/u/fleet.git"}))
    r = subprocess.run([HELM, "template", "aiops-agent", CHART, "-f", str(f)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr

    system_message = None
    for doc in yaml.safe_load_all(r.stdout):
        for found in _walk_for_key(doc, "systemMessage"):
            system_message = found
    assert system_message, "no systemMessage in the rendered chart"
    assert "# Skills index" in system_message, "Skills index block missing"

    index = system_message[system_message.index("# Skills index"):]
    entries = dict(re.findall(r"^- \*\*([a-z0-9-]+)\*\* — (.*)$", index, re.M))
    assert entries, "Skills index has no entries"

    # A deleted or renamed entry is drift too: every vendored skill must appear.
    vendored = {e for e in os.listdir(SKILLS_DIR)
                if os.path.isfile(os.path.join(SKILLS_DIR, e, "SKILL.md"))}
    missing = sorted(vendored - set(entries))
    assert not missing, (
        "these vendored skills have no Skills index entry, so the agent is never "
        f"told they exist (add them to chart/files/aiops-agent-app.yaml): {missing}")

    stale = {}
    for name, baked in entries.items():
        if not os.path.isfile(os.path.join(SKILLS_DIR, name, "SKILL.md")):
            continue  # an index entry for a skill that is not vendored here
        full = skill_description(name)
        # The index is truncated mid-word, so compare the baked text as a prefix.
        baked_text = baked.rstrip().rstrip(",")
        if not full.startswith(baked_text):
            stale[name] = {"baked": baked_text[:120], "current": full[:120]}
    assert not stale, (
        "the baked Skills index no longer matches the vendored SKILL.md "
        f"descriptions (refresh chart/files/aiops-agent-app.yaml): {stale}")


def _walk_for_key(obj, key):
    """Yield every value stored under `key`, at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, str):
                yield v
            yield from _walk_for_key(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_for_key(v, key)


# ---------------------------------------------------------------------------
# Behavioural tests of the swap path, run offline against a throwaway checkout.
#
# The script is copied into tmp_path/scripts with a .kiro/skills tree holding an
# "old" copy of every APEX skill. A fake `git` on PATH serves the clone from a
# local fixture, so no network is touched, and an optional fake `mv` fails one
# chosen rename to simulate the replacement rename failing after the original
# was displaced.
# ---------------------------------------------------------------------------
def _apex_skill_names():
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    block = re.search(r"^APEX_SKILLS=\((.*?)^\)", script, re.M | re.S)
    assert block, "APEX_SKILLS array not found in sync-apex-skills.sh"
    return block.group(1).split()


def _make_checkout(tmp_path, fail_mv_into=None, fail_restore=False, patches=None):
    """Throwaway checkout of the script.

    `patches` writes sync edits as the script expects them:
    {"<skill-or-dir-name>": {"<file>.patch": "<unified diff>"}}.
    """
    names = _apex_skill_names()
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SYNC_SCRIPT, repo / "scripts" / "sync-apex-skills.sh")
    for pskill, files in (patches or {}).items():
        pdir = repo / "scripts" / "apex-patches" / pskill
        pdir.mkdir(parents=True)
        for fname, content in files.items():
            (pdir / fname).write_text(content)
    skills = repo / ".kiro" / "skills"
    for n in names:
        (skills / n).mkdir(parents=True)
        (skills / n / "SKILL.md").write_text(f"OLD {n}\n")

    upstream = tmp_path / "upstream" / "skills"
    for n in names:
        (upstream / n).mkdir(parents=True)
        (upstream / n / "SKILL.md").write_text(f"NEW {n}\n")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    git = bindir / "git"
    # clone: copy the fixture to the last argument; -C <d> rev-parse HEAD: a SHA.
    # Anything else — notably `apply` for the sync edits — is the real git: only
    # the network clone is stubbed, so patch behaviour is tested, not faked.
    real_git = shutil.which("git")
    git.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = clone ]; then dest="${!#}"; mkdir -p "$dest";'
        f' cp -R "{upstream}" "$dest/skills"; exit 0; fi\n'
        'if [ "$1" = -C ] && [ "$3" = rev-parse ]; then'
        " echo 0000000000000000000000000000000000000000; exit 0; fi\n"
        f'exec "{real_git}" "$@"\n')
    git.chmod(0o755)
    if fail_mv_into:
        real_mv = shutil.which("mv")
        mv = bindir / "mv"
        # Fail only the rename of the STAGED copy into the live path, i.e. after
        # the original has already been displaced. With fail_restore, the trap's
        # move of the displaced original back into the live path fails too.
        target = str(skills / fail_mv_into)
        guard = "" if fail_restore else ' && [[ "$1" != */.replaced-* ]]'
        mv.write_text(
            "#!/usr/bin/env bash\n"
            f'if [ "${{!#}}" = "{target}" ]{guard}; then'
            ' echo "mv: simulated failure" >&2; exit 1; fi\n'
            f'exec "{real_mv}" "$@"\n')
        mv.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return repo, skills, names, env


def _run(repo, env):
    return subprocess.run(["bash", str(repo / "scripts" / "sync-apex-skills.sh")],
                          env=env, capture_output=True, text=True, timeout=60)


def test_offline_refresh_swaps_every_skill_and_cleans_up(tmp_path):
    """Control case for the harness: a clean run replaces every skill."""
    repo, skills, names, env = _make_checkout(tmp_path)
    r = _run(repo, env)
    assert r.returncode == 0, r.stderr
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"NEW {n}\n"
        assert not (skills / n / n).exists(), f"{n} was nested inside itself"
    leftovers = [p.name for p in (repo / ".kiro").iterdir() if p.name != "skills"]
    assert not leftovers, f"staging or lock left behind: {leftovers}"


def test_failed_replacement_rename_restores_the_original(tmp_path):
    """If the rename of the new copy fails, the displaced original comes back.

    Before the fix the EXIT trap deleted the staging dir, which then held the
    only copy of the original, so the skill vanished from .kiro/skills.
    """
    victim = "eks-security"
    repo, skills, names, env = _make_checkout(tmp_path, fail_mv_into=victim)
    assert victim in names
    r = _run(repo, env)
    assert r.returncode != 0, "a failed rename must fail the run"
    assert (skills / victim / "SKILL.md").read_text() == f"OLD {victim}\n", (
        f"{victim} was lost after its replacement rename failed:\n{r.stderr}")
    assert not (skills / "APEX_VERSION").exists(), (
        "APEX_VERSION was written although the swap failed")
    assert not (repo / ".kiro" / ".apex-sync.lock").exists(), "lock not released"


def test_failed_restore_keeps_the_stage_and_fails_the_run(tmp_path):
    """If moving the displaced original back also fails, keep the staging dir.

    The staging dir then holds the only copy of the original, so deleting it
    would lose the skill. The run must exit non-zero and say where the copy is.
    """
    victim = "eks-security"
    repo, skills, names, env = _make_checkout(
        tmp_path, fail_mv_into=victim, fail_restore=True)
    assert victim in names
    r = _run(repo, env)
    assert r.returncode != 0, "a failed restore must fail the run"
    kept = [d for d in (repo / ".kiro").glob(".apex-staging-*")
            if (d / f".replaced-{victim}").is_dir()]
    assert len(kept) == 1, (
        f"the staging dir holding the only copy of {victim} was removed:\n{r.stderr}")
    assert (kept[0] / f".replaced-{victim}" / "SKILL.md").read_text() == f"OLD {victim}\n"
    assert "staging dir kept" in r.stderr
    assert not (skills / "APEX_VERSION").exists(), (
        "APEX_VERSION was written although the swap failed")
    assert not (repo / ".kiro" / ".apex-sync.lock").exists(), "lock not released"


def test_second_refresh_refuses_while_the_lock_is_held(tmp_path):
    """A concurrent refresh of the same checkout must refuse, not interleave.

    Two runs swapping the same names can make `mv stage/X skills/X` land INSIDE
    a directory the other run just put back.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    lock = repo / ".kiro" / ".apex-sync.lock"
    lock.mkdir()
    holder = subprocess.Popen(["sleep", "60"])
    try:
        (lock / "pid").write_text(f"{holder.pid}\n")
        r = _run(repo, env)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode != 0, "a second refresh ran while the lock was held"
    assert "another refresh" in r.stderr
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"OLD {n}\n"
    assert lock.is_dir(), "the refusing run removed a lock it did not own"


def test_stale_lock_is_left_to_manual_recovery(tmp_path):
    """A lock whose recorded PID is gone is reported, not removed.

    Removing it is a manual step (see the concurrent-recovery test below for
    why). The refusal must name the lock so the operator knows what to remove,
    and once it is removed the next run succeeds.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    lock = repo / ".kiro" / ".apex-sync.lock"
    lock.mkdir()
    dead = subprocess.Popen(["true"])
    dead.wait()
    (lock / "pid").write_text(f"{dead.pid}\n")
    r = _run(repo, env)
    assert r.returncode != 0, "a stale lock was removed automatically"
    assert str(lock) in r.stderr and "by hand" in r.stderr, r.stderr
    assert str(dead.pid) in r.stderr, "the refusal does not name the recorded PID"
    assert lock.is_dir()
    assert (skills / names[0] / "SKILL.md").read_text() == f"OLD {names[0]}\n"
    shutil.rmtree(lock)
    r = _run(repo, env)
    assert r.returncode == 0, r.stderr
    assert (skills / names[0] / "SKILL.md").read_text() == f"NEW {names[0]}\n"
    assert not lock.exists(), "lock not released"


def test_sweep_keeps_a_stale_stage_holding_the_only_copy(tmp_path):
    """A staging dir kept after a failed restore must survive the next sweep."""
    repo, skills, names, env = _make_checkout(tmp_path)
    victim = names[0]
    dead = subprocess.Popen(["true"])
    dead.wait()
    stale = repo / ".kiro" / f".apex-staging-{dead.pid}"
    (stale / f".replaced-{victim}").mkdir(parents=True)
    (stale / f".replaced-{victim}" / "SKILL.md").write_text("ONLY COPY\n")
    shutil.rmtree(skills / victim)
    r = _run(repo, env)
    assert (stale / f".replaced-{victim}" / "SKILL.md").read_text() == "ONLY COPY\n", (
        "the sweep deleted the only remaining copy of a displaced skill")
    assert r.returncode != 0, "the refresh went ahead while an orphan was waiting"


def test_two_consecutive_retries_keep_the_only_copy(tmp_path):
    """Retrying while an orphan waits must refuse every time, not install.

    Before the fix the first retry reported the orphan but still installed the
    replacement; that gave the skill a live path again, so the second retry no
    longer saw an orphan, exited 0 and swept the only copy of the original.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    victim = names[0]
    kiro = repo / ".kiro"
    stale = kiro / ".apex-staging-Crash1"
    (stale / f".replaced-{victim}").mkdir(parents=True)
    (stale / f".replaced-{victim}" / "SKILL.md").write_text("ONLY COPY\n")
    shutil.rmtree(skills / victim)
    for attempt in (1, 2):
        r = _run(repo, env)
        assert r.returncode != 0, f"retry {attempt} exited 0 with an orphan waiting"
        assert "refresh stopped" in r.stderr, r.stderr
        assert (stale / f".replaced-{victim}" / "SKILL.md").read_text() == "ONLY COPY\n", (
            f"retry {attempt} deleted the only copy of {victim}:\n{r.stderr}")
        assert not (skills / victim).exists(), (
            f"retry {attempt} installed {victim}'s replacement over a waiting orphan")
        for n in names[1:]:
            assert (skills / n / "SKILL.md").read_text() == f"OLD {n}\n"
        assert not (skills / "APEX_VERSION").exists()
        assert not (kiro / ".apex-sync.lock").exists(), "lock not released"
        assert not [d for d in kiro.glob(".apex-staging-*") if d != stale], (
            "a refused run left a new staging dir behind")
    # Manual recovery as the refusal asks, then the next run converges.
    (stale / f".replaced-{victim}").rename(skills / victim)
    r = _run(repo, env)
    assert r.returncode == 0, r.stderr
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"NEW {n}\n"
    assert not stale.exists(), "the emptied leftover was not swept"


def test_concurrent_stale_lock_recovery_keeps_the_new_holders_lock(tmp_path):
    """A refresh must never remove a lock that another refresh now holds.

    Race reproduced deterministically: run A finds a lock left by a dead PID.
    Between A's liveness check and A's removal, run B reclaims that lock and
    takes it. The fake `ps` below plays run B at the exact moment A asks whether
    the dead PID is alive. If A then removes the lock, it removes B's lock, and
    both runs swap the same skills at once.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    lock = repo / ".kiro" / ".apex-sync.lock"
    lock.mkdir()
    dead = subprocess.Popen(["true"])
    dead.wait()
    (lock / "pid").write_text(f"{dead.pid}\n")
    new_holder = subprocess.Popen(["sleep", "60"])
    real_ps = shutil.which("ps")
    ps = tmp_path / "bin" / "ps"
    ps.write_text(
        "#!/usr/bin/env bash\n"
        f'if [ "$1" = -p ] && [ "$2" = "{dead.pid}" ]; then'
        f' rm -rf "{lock}"; mkdir "{lock}";'
        f' echo {new_holder.pid} > "{lock}/pid"; exit 1; fi\n'
        f'exec "{real_ps}" "$@"\n')
    ps.chmod(0o755)
    try:
        r = _run(repo, env)
    finally:
        new_holder.kill()
        new_holder.wait()
    assert r.returncode != 0, (
        "the run went ahead while another refresh held the lock:\n" + r.stdout)
    assert lock.is_dir(), "the run removed a lock it did not hold"
    assert (lock / "pid").read_text().strip() in {str(dead.pid), str(new_holder.pid)}
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"OLD {n}\n"


def test_recycled_pid_leftover_stage_holding_the_only_copy_survives(tmp_path):
    """A crashed run's staging dir must survive even when its name is reused.

    The leftover sits at exactly the path a PID-named staging dir would give
    the new run (its PID recycled), and it holds the only copy of a displaced
    skill. The fake `git clone` creates it from inside the run, so the name
    matches the run's real PID.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    victim = names[0]
    shutil.rmtree(skills / victim)
    kiro = repo / ".kiro"
    git = tmp_path / "bin" / "git"
    body = git.read_text().split("\n", 1)[1]
    # Walk up to the outermost bash running the sync script: a command
    # substitution forks a subshell that carries the same command line.
    git.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = clone ]; then p=$PPID;'
        ' while q=$(ps -o ppid= -p "$p" | tr -d " ");'
        ' case "$(ps -o args= -p "$q")" in *sync-apex-skills.sh*) true;; *) false;; esac;'
        ' do p=$q; done;'
        f' d="{kiro}/.apex-staging-$p/.replaced-{victim}"; mkdir -p "$d";'
        ' echo "ONLY COPY" > "$d/SKILL.md"; echo "$p" > '
        f'"{tmp_path}/runpid"; fi\n' + body)
    r = _run(repo, env)
    runpid = (tmp_path / "runpid").read_text().strip()
    kept = kiro / f".apex-staging-{runpid}" / f".replaced-{victim}" / "SKILL.md"
    assert kept.is_file() and kept.read_text() == "ONLY COPY\n", (
        "the only copy of a displaced skill was deleted because its staging "
        f"dir's name was reused:\n{r.stderr}")
    assert "only copy" in r.stderr


def test_sweep_removes_a_stale_stage_with_no_orphan(tmp_path):
    """Control for the sweep: a crashed run's leftover whose originals all
    have a live copy again is removed, whatever its suffix."""
    repo, skills, names, env = _make_checkout(tmp_path)
    kiro = repo / ".kiro"
    stale = kiro / ".apex-staging-AbC123"
    (stale / f".replaced-{names[0]}").mkdir(parents=True)
    r = _run(repo, env)
    assert r.returncode == 0, r.stderr
    assert not stale.exists(), "the sweep left a removable leftover behind"
    leftovers = [p.name for p in kiro.iterdir() if p.name != "skills"]
    assert not leftovers, f"staging or lock left behind: {leftovers}"


# ---------------------------------------------------------------------------
# Sync edits: PEEKS-local changes to vendored (upstream-owned) files.
#
# A vendored file belongs to upstream, so a local edit to it is reverted by the
# next refresh unless it is recorded as a patch under scripts/apex-patches/.
# That is how the awsTags note from #1349 was lost when the pin moved to v1.3.0.
# ---------------------------------------------------------------------------
def _assert_layout_abort(r, repo, skills, names, named, reason):
    """A rejected sync-edit layout: refused before the clone, nothing touched.

    The layout checks are purely local, so they run with the other local
    preconditions — before the network clone, the lock and the staging. The
    absence of "Cloning" in stdout is what pins that ordering; the rest would
    also hold if the guard ran late.
    """
    assert r.returncode != 0, f"this layout must fail the run:\n{r.stdout}"
    assert named in r.stderr, f"the run must name {named}:\n{r.stderr}"
    # The guard has several arms and every message quotes the offending path, so
    # the path alone cannot tell them apart: another arm firing would keep these
    # tests green while the arm under test was gone. Pin the reason too.
    assert reason in r.stderr, (
        f"expected the {reason!r} arm to fire, got:\n{r.stderr}")
    assert "Cloning" not in r.stdout, (
        "the layout guard must refuse before the clone, not after it")
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"OLD {n}\n", (
            f"{n} was replaced although the run aborted:\n{r.stderr}")
    assert not (skills / "APEX_VERSION").exists(), (
        "APEX_VERSION was written although the run aborted")
    leftovers = [p.name for p in (repo / ".kiro").iterdir() if p.name != "skills"]
    assert not leftovers, f"staging or lock left behind: {leftovers}"


def test_committed_sync_edits_are_present_in_the_vendored_tree():
    """Every recorded sync edit must be visible in the vendored files.

    This is the invariant a pin bump breaks: the refresh re-stages upstream's
    text, and an edit that is not recorded as a patch silently disappears. If
    this fails after a bump, the patch did not re-apply.
    """
    if not os.path.isdir(PATCH_DIR):
        pytest.skip("no sync edits recorded")
    vendored = set(apex_version().get("skills", "").split())
    for pskill in sorted(os.listdir(PATCH_DIR)):
        pdir = os.path.join(PATCH_DIR, pskill)
        if not os.path.isdir(pdir):
            continue
        assert pskill in vendored, (
            f"scripts/apex-patches/{pskill} names a skill that is not vendored "
            f"(APEX_VERSION lists {sorted(vendored)}); the sync would abort")
        patches = [f for f in sorted(os.listdir(pdir)) if f.endswith(".patch")]
        assert patches, f"scripts/apex-patches/{pskill} holds no .patch file"
        for fname in patches:
            # `git apply -R --check` succeeds exactly when the patch is already
            # applied. That is the whole invariant, decided by the same program
            # the sync itself uses, so the two agree by construction — no
            # line-matching heuristic to be fooled by a line that recurs
            # elsewhere, by an edit that only appends a clause to an upstream
            # line, or by a deletion-only edit that adds nothing to look for.
            r = subprocess.run(
                ["git", "-C", os.path.join(SKILLS_DIR, pskill),
                 "apply", "-p1", "-R", "--check", os.path.join(pdir, fname)],
                capture_output=True, text=True, timeout=60)
            assert r.returncode == 0, (
                f"{pskill}/{fname} is recorded but is NOT applied to the "
                f"vendored tree: a refresh reverted it. Re-run "
                f"scripts/sync-apex-skills.sh.\n"
                f"git apply said: {r.stderr.strip()}")


def test_sync_edit_is_reapplied_to_the_staged_copy(tmp_path):
    """A recorded patch lands in the vendored tree on every refresh."""
    names = _apex_skill_names()
    victim = names[0]
    patch = (f"--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1,2 @@\n"
             f" NEW {victim}\n+PEEKS-local: required by the Backstage template\n")
    repo, skills, _, env = _make_checkout(
        tmp_path, patches={victim: {"0001-local.patch": patch}})
    r = _run(repo, env)
    assert r.returncode == 0, r.stderr
    assert (skills / victim / "SKILL.md").read_text() == (
        f"NEW {victim}\nPEEKS-local: required by the Backstage template\n"), (
        "the sync edit was not re-applied to the staged copy")
    for n in names[1:]:
        assert (skills / n / "SKILL.md").read_text() == f"NEW {n}\n", (
            f"{n} has no patch and must be pure upstream")
    assert "applied sync edit" in r.stdout


def test_sync_edit_that_no_longer_applies_aborts_with_the_tree_untouched(tmp_path):
    """Upstream rewording the patched region must be reported, not swallowed.

    The patch is applied to the STAGED copy, so the abort happens before
    anything in place is replaced: the old skills, and no APEX_VERSION.
    """
    names = _apex_skill_names()
    victim = names[0]
    stale = ("--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1,2 @@\n"
             " TEXT UPSTREAM NO LONGER HAS\n+PEEKS-local line\n")
    repo, skills, _, env = _make_checkout(
        tmp_path, patches={victim: {"0001-local.patch": stale}})
    r = _run(repo, env)
    assert r.returncode != 0, "a patch that no longer applies must fail the run"
    for n in names:
        assert (skills / n / "SKILL.md").read_text() == f"OLD {n}\n", (
            f"{n} was replaced although a sync edit failed:\n{r.stderr}")
    assert not (skills / "APEX_VERSION").exists(), (
        "APEX_VERSION was written although a sync edit failed")
    assert "no longer applies" in r.stderr
    assert not (repo / ".kiro" / ".apex-sync.lock").exists(), "lock not released"
    leftovers = [p.name for p in (repo / ".kiro").iterdir() if p.name != "skills"]
    assert not leftovers, f"staging left behind: {leftovers}"


def test_patch_dir_for_an_unvendored_skill_aborts(tmp_path):
    """A patch directory that names no vendored skill would never be applied.

    Silently skipping it loses the edit the same way; the run names it instead.
    """
    repo, skills, names, env = _make_checkout(
        tmp_path, patches={"eks-retired": {"0001-local.patch": "--- a/x\n+++ b/x\n"}})
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, "eks-retired",
                         "names a skill that is not in APEX_SKILLS")


def test_patch_file_outside_a_skill_dir_aborts(tmp_path):
    """A patch dropped at the top level of apex-patches/ is never applied.

    The apply loop only looks in <skill>/ subdirectories, so skipping a stray
    file loses the edit exactly as an unvendored directory would.
    """
    repo, skills, names, env = _make_checkout(tmp_path)
    stray = repo / "scripts" / "apex-patches"
    stray.mkdir(parents=True, exist_ok=True)
    (stray / "0099-misplaced.patch").write_text(
        f"--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1,2 @@\n NEW {names[0]}\n+X\n")
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, "0099-misplaced.patch",
                         "is not a directory")


def test_a_nonpatch_file_inside_a_skill_dir_aborts(tmp_path):
    """Right directory, wrong suffix: the apply loop globs *.patch only."""
    names = _apex_skill_names()
    repo, skills, names, env = _make_checkout(
        tmp_path, patches={names[0]: {"0001-local.diff": "--- a/x\n+++ b/x\n"}})
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, "0001-local.diff",
                         "does not end in .patch")


def test_a_patch_nested_below_a_skill_dir_aborts(tmp_path):
    """A patch one level deeper is never reached by the apply loop either."""
    names = _apex_skill_names()
    repo, skills, names, env = _make_checkout(tmp_path)
    nested = repo / "scripts" / "apex-patches" / names[0] / "subdir"
    nested.mkdir(parents=True)
    (nested / "0003-deep.patch").write_text("--- a/x\n+++ b/x\n")
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, "subdir",
                         "is not a regular file")


def test_a_hidden_entry_in_apex_patches_aborts(tmp_path):
    """A dot-prefixed entry must be seen: a shell glob would skip it."""
    repo, skills, names, env = _make_checkout(tmp_path)
    pdir = repo / "scripts" / "apex-patches"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / ".0001-hidden.patch").write_text("--- a/x\n+++ b/x\n")
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, ".0001-hidden.patch",
                         "is not a directory")


def test_a_hidden_patch_inside_a_skill_dir_aborts(tmp_path):
    """The dangerous one: right directory, right suffix, dot-prefixed name.

    The guard matches the name with `case`, a string match where a leading `*`
    does match a dot; the apply loop uses a pathname glob, where it does not.
    Without an explicit arm the guard passes a file the loop can never read —
    a worse failure than no check at all, because it reports the layout valid.
    """
    names = _apex_skill_names()
    repo, skills, names, env = _make_checkout(
        tmp_path, patches={names[0]: {".0002-hidden.patch": "--- a/x\n+++ b/x\n"}})
    r = _run(repo, env)
    _assert_layout_abort(r, repo, skills, names, ".0002-hidden.patch",
                         "is dot-prefixed")


