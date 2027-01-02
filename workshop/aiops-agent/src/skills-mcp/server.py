#!/usr/bin/env python3
"""
skills-mcp — a FastMCP (StreamableHTTP) server that exposes the PEEKS/APEX
knowledge base (the appmod-blueprints `.kiro/skills` + `.kiro/steering` corpus)
to the OAP agent as callable MCP tools.

The corpus is BAKED INTO THE IMAGE at build time (COPY ./payload) so the server
has no runtime dependency on the repo. Refresh = rebuild the image via
generate.sh (which re-copies the current .kiro corpus).

Tools:
  - list_skills()                -> [{name, description}]
  - get_skill(name)              -> full SKILL.md (+ referenced files index)
  - get_skill_file(name, path)   -> a referenced file inside a skill (references/**, agents/**)
  - search_skills(query)         -> skills+steering whose text matches
  - list_steering()              -> [{name, title}]
  - get_steering(name)           -> full steering guide markdown

Transport: StreamableHTTP on :8000 (FastMCP default), matching the mcp-server
OAM component (port 8000, appProtocol agentgateway.dev/mcp).
"""
import os
import re

import yaml
from fastmcp import FastMCP

PAYLOAD = os.getenv("PAYLOAD_DIR", "/payload")
SKILLS_DIR = os.path.join(PAYLOAD, "skills")
STEERING_DIR = os.path.join(PAYLOAD, "steering")
# Optional skills: baked in the image under OPTIONAL_SKILLS_DIR but served ONLY when named in
# OPTIONAL_SKILLS (comma-separated, set from the chart value opsSkills.enabled). Empty = none.
OPTIONAL_SKILLS_DIR = os.getenv("OPTIONAL_SKILLS_DIR", os.path.join(PAYLOAD, "skills-optional"))

# stateless streamable-http: no persistent session/SSE GET stream (see run() below).
mcp = FastMCP("skills")


def _read(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _frontmatter(text: str) -> dict:
    """Parse the leading `---` YAML block of a SKILL.md. {} when absent or not valid YAML."""
    m = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _skill_description(text: str) -> str:
    desc = _frontmatter(text).get("description")
    if isinstance(desc, str) and desc.strip():
        # plain, quoted, folded (>) and literal (|) scalars all end up on one line
        return " ".join(desc.split())
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("---"):
            return s[:200]
    return ""


def _optional_enabled() -> set:
    return {n.strip() for n in os.getenv("OPTIONAL_SKILLS", "").split(",") if n.strip()}


def _skill_dirs() -> dict:
    """name -> directory of every served skill: the baked-in ones, plus the optional ones
    that are enabled and really present (an unknown name in OPTIONAL_SKILLS is ignored)."""
    out = {}
    if os.path.isdir(SKILLS_DIR):
        for name in os.listdir(SKILLS_DIR):
            out[name] = os.path.join(SKILLS_DIR, name)
    if os.path.isdir(OPTIONAL_SKILLS_DIR):
        for name in _optional_enabled():
            if name not in out and os.path.isfile(os.path.join(OPTIONAL_SKILLS_DIR, name, "SKILL.md")):
                out[name] = os.path.join(OPTIONAL_SKILLS_DIR, name)
    return {n: d for n, d in sorted(out.items()) if os.path.isfile(os.path.join(d, "SKILL.md"))}


@mcp.tool()
def list_skills() -> list[dict]:
    """List every available skill (name + one-line description). Call this first
    to discover which skill's method to load for a task (e.g. eks-recon)."""
    return [{"name": name, "description": _skill_description(_read(os.path.join(d, "SKILL.md")))}
            for name, d in _skill_dirs().items()]


@mcp.tool()
def get_skill(name: str) -> str:
    """Return the full SKILL.md (the step-by-step method) for a skill, plus an
    index of its referenced files. Load this before executing a skill's workflow."""
    base = _skill_dirs().get(name)
    if base is None:
        return f"ERROR: no such skill '{name}'. Call list_skills() for valid names."
    skill_md = os.path.join(base, "SKILL.md")
    body = _read(skill_md)
    refs = []
    for root, _dirs, files in os.walk(base):
        for f in files:
            if f == "SKILL.md":
                continue
            rel = os.path.relpath(os.path.join(root, f), base)
            refs.append(rel)
    if refs:
        body += "\n\n---\nReferenced files (fetch with get_skill_file):\n" + \
                "\n".join(f"- {r}" for r in sorted(refs))
    return body


@mcp.tool()
def get_skill_file(name: str, path: str) -> str:
    """Return a referenced file inside a skill (e.g. references/foo.md, agents/bar.md).
    `path` must be one of the entries listed at the end of get_skill(name)."""
    if name not in _skill_dirs():
        return f"ERROR: no such skill '{name}'. Call list_skills() for valid names."
    base = os.path.realpath(_skill_dirs()[name])
    target = os.path.realpath(os.path.join(base, path))
    # path-traversal guard
    if not target.startswith(base + os.sep):
        return "ERROR: path escapes the skill directory."
    if not os.path.isfile(target):
        return f"ERROR: no such file '{path}' in skill '{name}'."
    return _read(target)


@mcp.tool()
def search_skills(query: str) -> list[dict]:
    """Full-text search across all skills and steering guides. Returns matching
    docs with a short snippet, so you can decide what to load in full."""
    q = query.lower().strip()
    hits = []
    for name, d in _skill_dirs().items():
        t = _read(os.path.join(d, "SKILL.md"))
        if q in t.lower():
            idx = t.lower().find(q)
            hits.append({"kind": "skill", "name": name,
                         "snippet": " ".join(t[max(0, idx - 80):idx + 120].split())})
    if os.path.isdir(STEERING_DIR):
        for f in sorted(os.listdir(STEERING_DIR)):
            if f.endswith(".md"):
                t = _read(os.path.join(STEERING_DIR, f))
                if q in t.lower():
                    idx = t.lower().find(q)
                    hits.append({"kind": "steering", "name": f[:-3],
                                 "snippet": " ".join(t[max(0, idx - 80):idx + 120].split())})
    return hits


@mcp.tool()
def list_steering() -> list[dict]:
    """List the PEEKS platform steering guides (name + title)."""
    out = []
    if not os.path.isdir(STEERING_DIR):
        return out
    for f in sorted(os.listdir(STEERING_DIR)):
        if not f.endswith(".md"):
            continue
        t = _read(os.path.join(STEERING_DIR, f))
        title = f[:-3]
        for line in t.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        out.append({"name": f[:-3], "title": title})
    return out


@mcp.tool()
def get_steering(name: str) -> str:
    """Return the full text of a PEEKS steering guide (see list_steering for names)."""
    p = os.path.join(STEERING_DIR, name + ".md")
    if not os.path.isfile(p):
        return f"ERROR: no such steering guide '{name}'. Call list_steering() for valid names."
    return _read(p)


if __name__ == "__main__":
    # stateless_http + json_response passed to run(): each POST is self-contained,
    # no long-lived SSE GET stream for the L7 proxy (agentgateway) to close. In
    # stateful mode the Strands MCP client's standalone GET stream was cut
    # ("upstream stream ended unexpectedly") and the client discarded the tools.
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        stateless_http=True,
        json_response=True,
    )
