#!/usr/bin/env bash
# Re-vendor the Ops Agent AI skills from the pinned upstream commit.
#   usage: sync.sh [path-to-a-checkout-of-the-upstream-skills-repo]
# Without an argument it clones the upstream repo (network) into a temp dir that is removed on exit.
# Always checks out the pinned commit. Builds the result in a staging dir and swaps it in only when
# every skill was copied, so a skill missing upstream never leaves a partial tree.
# Applies the ONLY local edits (see UPSTREAM.md): keep SKILL.md + references/ only, rename two tool
# names that do not exist in the aiops-agent (and mark each changed file, Apache-2.0 section 4(b)).
# Then regenerates the prompt index. Needs python3 (no GNU-only sed).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PIN="9a76cd43dbe246c6544aa1f4e03d42b03b447303"
SKILLS="bedrock-operation-review bedrock-adoption-readiness agentcore-ops-review agentcore-observability-setup sagemaker-ai-ops-review aiml-access-diagnostics"
SRC="${1:-}"
CLONE=""
STAGE="$(mktemp -d)"
cleanup() { rm -rf "$STAGE" ${CLONE:+"$CLONE"}; }
trap cleanup EXIT
if [ -z "$SRC" ]; then
  CLONE="$(mktemp -d)"
  SRC="$CLONE"
  git clone --quiet https://github.com/aws/tools-for-devops-agent.git "$SRC"
fi
git -C "$SRC" checkout --quiet "$PIN"
mkdir -p "$STAGE/skills"
for s in $SKILLS; do
  [ -f "$SRC/skills/$s/SKILL.md" ] || { echo "sync.sh: skill $s not found upstream at $PIN" >&2; exit 1; }
  mkdir -p "$STAGE/skills/$s"
  cp "$SRC/skills/$s/SKILL.md" "$STAGE/skills/$s/"
  if [ -d "$SRC/skills/$s/references" ]; then cp -r "$SRC/skills/$s/references" "$STAGE/skills/$s/"; fi
done
# Tool-name adaptation (the only content edits), each changed file gets a notice line:
#   use_aws                                   -> call_aws      (aws-api MCP, read-only)
#   read_skill_resource(skill_id=.., path=..) -> get_skill_file(name=.., path=..)
python3 - "$STAGE/skills" <<'PY'
import os, re, sys
NOTICE = ("\n<!-- Modified from upstream (aws/tools-for-devops-agent): tool names renamed, "
          "use_aws to call_aws and read_skill_resource to get_skill_file. "
          "See workshop/aiops-agent/ops-skills/UPSTREAM.md. -->\n")
for root, _dirs, files in os.walk(sys.argv[1]):
    for f in files:
        if not f.endswith(".md"):
            continue
        p = os.path.join(root, f)
        with open(p, encoding="utf-8") as fh:
            old = fh.read()
        new = re.sub(r"\buse_aws\b", "call_aws", old)
        new = new.replace("read_skill_resource(skill_id=", "get_skill_file(name=")
        if new != old:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(new.rstrip("\n") + "\n" + NOTICE)
PY
cp "$SRC/LICENSE" "$SRC/NOTICE" "$STAGE/"
rm -rf "$HERE/skills"
mv "$STAGE/skills" "$HERE/skills"
cp "$STAGE/LICENSE" "$STAGE/NOTICE" "$HERE/"
python3 "$HERE/gen_index.py"
