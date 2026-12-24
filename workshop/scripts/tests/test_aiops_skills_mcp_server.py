"""Hermetic tests for skills-mcp server.py: SKILL.md front matter is read with a real YAML
parser (plain, quoted, folded `>`, literal `|`, multi-line), and optional skills are served only
when named in OPTIONAL_SKILLS. Skips without fastmcp and pyyaml. No network.

Run:  python -m pytest workshop/scripts/tests/test_aiops_skills_mcp_server.py -q
"""
import asyncio
import importlib.util
import os

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SERVER = os.path.join(REPO, "workshop", "aiops-agent", "src", "skills-mcp", "server.py")
OPS = os.path.join(REPO, "workshop", "aiops-agent", "ops-skills", "skills")


def load(monkeypatch, payload, optional=""):
    """Import a fresh copy of server.py with PAYLOAD_DIR / OPTIONAL_SKILLS set (module name is
    unique: other test files also import a module called `server`)."""
    monkeypatch.setenv("PAYLOAD_DIR", str(payload))
    monkeypatch.setenv("OPTIONAL_SKILLS", optional)
    monkeypatch.delenv("OPTIONAL_SKILLS_DIR", raising=False)
    spec = importlib.util.spec_from_file_location("skills_mcp_server_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def skill(root, name, front, body="# Body\n"):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n{front}---\n\n{body}", encoding="utf-8")
    (d / "references").mkdir()
    (d / "references" / "r.md").write_text("ref", encoding="utf-8")


def call(mod, tool, args=None):
    from fastmcp import Client

    async def run():
        async with Client(mod.mcp) as c:
            r = await c.call_tool(tool, args or {})
            sc = r.structured_content
            return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else r.content[0].text

    return asyncio.run(run())


FORMS = {
    "plain": ("description: One line.\n", "One line."),
    "quoted": ('description: "Quoted: with colon"\n', "Quoted: with colon"),
    "folded": ("description: >\n  First part\n  second part.\n\n  Third.\nmetadata:\n  a: b\n",
               "First part second part. Third."),
    "literal": ("description: |\n  Line one\n  line two\n", "Line one line two"),
    "continued": ("description: Starts here\n  and continues\n  further.\nmetadata:\n  a: b\n",
                  "Starts here and continues further."),
}


@pytest.mark.parametrize("form", sorted(FORMS))
def test_description_forms(monkeypatch, tmp_path, form):
    mod = load(monkeypatch, tmp_path)
    front, want = FORMS[form]
    text = f"---\nname: x\n{front}---\n# T\n"
    assert mod._skill_description(text) == want


def test_description_without_front_matter_falls_back_to_first_line(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path)
    assert mod._skill_description("# Title\n\nFirst real line.\n") == "First real line."
    assert mod._skill_description("---\ndescription: [unclosed\n---\nBody line\n")  # invalid YAML: no crash


def test_old_regex_would_have_failed_on_folded(monkeypatch, tmp_path):
    # the behaviour this parser replaces: ^description:\s*(.+)$ returns the bare '>' marker
    import re
    text = "---\nname: x\ndescription: >\n  Real text\n---\n"
    assert re.search(r"^description:\s*(.+)$", text, flags=re.M).group(1) == ">"
    assert load(monkeypatch, tmp_path)._skill_description(text) == "Real text"


def test_vendored_ops_skills_all_have_a_real_description(monkeypatch, tmp_path):
    mod = load(monkeypatch, tmp_path)
    names = sorted(os.listdir(OPS))
    assert len(names) == 6
    for n in names:
        with open(os.path.join(OPS, n, "SKILL.md"), encoding="utf-8") as fh:
            d = mod._skill_description(fh.read())
        assert len(d) > 80 and d != ">" and "\n" not in d, n


def test_optional_skills_hidden_unless_enabled(monkeypatch, tmp_path):
    skill(tmp_path / "skills", "base", "description: base skill\n")
    skill(tmp_path / "skills-optional", "opt-a", "description: >\n  optional a\n")
    skill(tmp_path / "skills-optional", "opt-b", "description: optional b\n")
    mod = load(monkeypatch, tmp_path)
    assert [s["name"] for s in call(mod, "list_skills")] == ["base"]
    assert call(mod, "get_skill", {"name": "opt-a"}).startswith("ERROR")
    assert call(mod, "get_skill_file", {"name": "opt-a", "path": "references/r.md"}).startswith("ERROR")
    assert call(mod, "search_skills", {"query": "optional"}) == []

    mod = load(monkeypatch, tmp_path, optional="opt-a, nope")
    got = {s["name"]: s["description"] for s in call(mod, "list_skills")}
    assert got == {"base": "base skill", "opt-a": "optional a"}
    assert "opt-a" in call(mod, "get_skill", {"name": "opt-a"})
    assert call(mod, "get_skill_file", {"name": "opt-a", "path": "references/r.md"}) == "ref"
    assert [h["name"] for h in call(mod, "search_skills", {"query": "optional"})] == ["opt-a"]


def test_file_tool_still_refuses_path_traversal(monkeypatch, tmp_path):
    skill(tmp_path / "skills", "base", "description: d\n")
    (tmp_path / "secret.txt").write_text("s", encoding="utf-8")
    mod = load(monkeypatch, tmp_path)
    assert call(mod, "get_skill_file", {"name": "base", "path": "../../secret.txt"}).startswith("ERROR")
    assert call(mod, "get_skill", {"name": "../.."}).startswith("ERROR")


def test_index_file_matches_vendored_skills(monkeypatch, tmp_path):
    # chart/files/ops-skills/index.yaml is generated with this same parser (gen_index.py)
    import subprocess
    import sys
    gen = os.path.join(REPO, "workshop", "aiops-agent", "ops-skills", "gen_index.py")
    assert subprocess.run([sys.executable, gen, "--check"]).returncode == 0
