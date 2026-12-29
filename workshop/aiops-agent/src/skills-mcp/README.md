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
