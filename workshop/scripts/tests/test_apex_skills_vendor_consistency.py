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


def test_staging_sweep_skips_live_and_foreign_invocations():
    """The start-of-run sweep must not delete another invocation's staging dir.

    A staging dir whose PID is alive belongs to an invocation sitting between
    its two renames; removing it destroys both the displaced original and its
    staged replacement, so that run's skill goes missing outright.

    Scope, stated plainly: this is a TEXT guard over the sweep's code lines, not
    a behavioural test. It catches the guard being deleted or weakened back to
    an unconditional delete, and it pins the two primitives that make the guard
    correct. It does NOT prove the sweep behaves correctly at runtime — that was
    verified by hand with a live foreign-owned staging dir and a dead-PID one.
    A behavioural test would have to clone the pinned tag, so it is deliberately
    not attempted here.
    """
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    # Start at the STAGE assignment so the slice also covers the unconditional
    # `rm -rf "$STAGE"` and the loop's own -e / $STAGE guards, all load-bearing.
    sweep = script[script.index('STAGE="$(dirname'):
                   script.index('mkdir -p "$STAGE"')]
    # The comments explain these primitives; assert on the CODE only, otherwise
    # the test passes on its own prose while the guard is gone.
    code = "\n".join(l for l in sweep.splitlines()
                     if l.strip() and not l.lstrip().startswith("#"))
    assert "ps -p" in code, (
        "the staging sweep has no ownership-independent liveness check, so it "
        "can delete a running invocation's staging directory. kill -0 is NOT a "
        "substitute: it returns EPERM for a live process owned by another user, "
        "which is indistinguishable from 'no such process'")
    assert "-O " in code, (
        "the staging sweep does not check directory ownership, so it can delete "
        "another user's staging directory")
    assert 'rm -rf "$STAGE"' in code, (
        "the script no longer clears its own staging path before mkdir; a "
        "recycled-PID leftover would then make cp -R nest inside it")
    assert '[ "$stale" = "$STAGE" ]' in code, (
        "the sweep no longer skips our own staging path explicitly")


def test_ps_is_a_checked_precondition():
    """An unusable `ps` must abort, not silently weaken the sweep.

    `! ps -p <pid>` succeeds when ps itself is broken, which would make the
    sweep delete a live invocation's staging directory — failing open on the
    one check that prevents skill loss.
    """
    script = open(SYNC_SCRIPT, encoding="utf-8").read()
    pre = script[script.index("# Preconditions"):script.index("# Collision guard")]
    code = "\n".join(l for l in pre.splitlines()
                     if l.strip() and not l.lstrip().startswith("#"))
    assert "command -v ps" in code, "ps is not checked as a precondition"
    assert "ps -p $$" in code, (
        "the presence of ps is checked but not that `ps -p` actually works")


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
