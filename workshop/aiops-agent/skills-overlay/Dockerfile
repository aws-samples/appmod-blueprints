# PEEKS skills overlay — bakes the PEEKS skills into the generic OAP skills-mcp image.
# This is how the PEEKS skills reach the agent: NOT in the agent image, but in the
# skills-mcp image the agent calls via the gateway (get_skill / list_skills).
#
# Build context MUST be the appmod-blueprints repo ROOT (to access .kiro/skills):
#   docker build \
#     -f workshop/aiops-agent/skills-overlay/Dockerfile \
#     --build-arg SKILLS_MCP_IMAGE=<registry>/skills-mcp:<tag> \
#     -t <registry>/<your-ecr-namespace>/skills-mcp:<tag> .
# Required, no default: pass --build-arg SKILLS_MCP_IMAGE=<registry>/skills-mcp:<tag>
ARG SKILLS_MCP_IMAGE
FROM ${SKILLS_MCP_IMAGE}
# Replace the base image's placeholder skills with the PEEKS skills.
COPY .kiro/skills /payload/skills
# Bake the PEEKS steering corpus so skills.list_steering()/get_steering() have a
# backing (the base image ships none → those tools returned empty before). Served
# read-only by the skills-mcp server from $PAYLOAD_DIR/steering.
COPY .kiro/steering /payload/steering
# Optional AI/ML review skills (Apache-2.0, sample code, pinned upstream commit; see
# workshop/aiops-agent/ops-skills/UPSTREAM.md). Baked OUTSIDE /payload/skills: the server
# serves them only when OPTIONAL_SKILLS names them (chart value opsSkills.enabled, empty by
# default). Needs a skills-mcp base built from src/skills-mcp at or after this change.
COPY workshop/aiops-agent/ops-skills/skills /payload/skills-optional
COPY workshop/aiops-agent/ops-skills/LICENSE workshop/aiops-agent/ops-skills/NOTICE workshop/aiops-agent/ops-skills/UPSTREAM.md /licenses/ops-skills/
