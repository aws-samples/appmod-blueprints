# skills-mcp

A tiny **FastMCP** server that turns a directory of *skills* (each a folder with a
`SKILL.md` step-by-step method) into MCP tools:

- `list_skills()` — list available skills + one-line descriptions
- `get_skill(name)` — return the full `SKILL.md` (+ an index of referenced files)

Skills live under `$PAYLOAD_DIR/skills` (`PAYLOAD_DIR` default `/payload`).

## Run **stateless** behind an L7 gateway

FastMCP must run **stateless** when fronted by an AgentGateway (each POST is
self-contained; no persistent SSE stream to cut). This image sets
`FASTMCP_STATELESS_HTTP=true` and `FASTMCP_JSON_RESPONSE=true` by default.

## Provide your own skills

```dockerfile
FROM <registry>/skills-mcp:latest
COPY my-skills/ /payload/skills/
```

…or mount a volume / ConfigMap at `/payload/skills`. The bundled
`example-skills/` are only a placeholder so the image runs standalone.

## Optional skills (served only when enabled)

Skills baked under `$OPTIONAL_SKILLS_DIR` (default `/payload/skills-optional`) are **not**
served unless their name is listed in `OPTIONAL_SKILLS` (comma-separated). Unknown names are
ignored. The aiops-agent chart sets it from `opsSkills.enabled` (empty by default).

## SKILL.md descriptions

`list_skills` reads `description` with a real YAML parser (PyYAML), so plain, quoted, folded
(`>`) and literal (`|`) multi-line values all come back as one line.

## Where the PEEKS skills actually live

**The skills this workshop serves are not in this directory.** `example-skills/`
is the placeholder described above — looking here you will not find the EKS
skills the workshop advertises.

The corpus the deployed agent receives is at the **repo root**, in
[`.kiro/skills`](../../../../.kiro/skills) and [`.kiro/steering`](../../../../.kiro/steering):

- six EKS skills vendored from [aws-samples/sample-apex-skills](https://github.com/aws-samples/sample-apex-skills)
  at a pinned tag — `eks-recon`, `eks-platform-engineering`, `eks-best-practices`,
  `eks-security`, `eks-upgrade-check`, `eks-cost-intelligence`. The pin (tag +
  commit SHA) is recorded in `.kiro/skills/APEX_VERSION`, written by
  `scripts/sync-apex-skills.sh`; refresh by bumping `APEX_REF` in that script and
  re-running it.
- PEEKS-owned skills — `manage-addons`, `troubleshoot-kro`, `troubleshoot-platform`.

They reach the agent through
[`../../skills-overlay/Dockerfile`](../../skills-overlay/Dockerfile), which builds
**on top of this image** and copies those directories into `/payload`. Read that
Dockerfile for the authoritative list of what it layers in — it is not reproduced
here, so the two cannot drift.

That overlay build must run with the **repo root** as its Docker context, which is
why the `aiops-agent` buildspecs build from the root rather than from this
directory. The agent then calls `list_skills` / `get_skill` (and
`list_steering` / `get_steering`) through the gateway and gets that corpus.

> **The corpus is baked, not mounted.** Editing `.kiro/skills` changes nothing on
> a running cluster by itself. The overlay image has to be rebuilt and published
> under the tag the chart consumes — `images.skillsMcp.tag` in
> [`../../chart/values.yaml`](../../chart/values.yaml), kept in lockstep with
> `SKILLS_MCP_TAG` in
> [`../../buildspec-public-ecr.yaml`](../../buildspec-public-ecr.yaml). Those tags
> are coarse (`v4`) and mutable by design, so a corpus refresh that does not bump
> them is published by overwriting the existing tag in place.
