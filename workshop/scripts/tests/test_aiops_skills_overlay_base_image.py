"""Static test: the skills overlay has no default base image, and both buildspecs pass one.

The old default (`public.ecr.aws/oap/skills-mcp:latest`) does not exist, so a build
without `--build-arg SKILLS_MCP_IMAGE` failed with a registry "not found" error (#1394).
With no default, the build stops at `FROM` before contacting a registry.

Run:  python -m pytest workshop/scripts/tests/test_aiops_skills_overlay_base_image.py -q
"""
import pathlib
import shlex

import pytest

yaml = pytest.importorskip("yaml")

AGENT = pathlib.Path(__file__).resolve().parents[3] / "workshop" / "aiops-agent"
DOCKERFILE = "workshop/aiops-agent/skills-overlay/Dockerfile"


def test_base_image_argument_has_no_default():
    lines = (AGENT / "skills-overlay" / "Dockerfile").read_text().splitlines()
    code = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    assert code[:2] == ["ARG SKILLS_MCP_IMAGE", "FROM ${SKILLS_MCP_IMAGE}"]


@pytest.mark.parametrize("name", ["buildspec.yaml", "buildspec-public-ecr.yaml"])
def test_buildspec_passes_the_base_image_it_builds(name):
    spec = yaml.safe_load((AGENT / name).read_text())
    builds = [shlex.split(c) for c in spec["phases"]["build"]["commands"]
              if c.startswith("docker build")]
    overlay = [i for i, c in enumerate(builds) if any(a.endswith(DOCKERFILE) for a in c)]
    assert len(overlay) == 1
    args = builds[overlay[0]]
    key, _, image = args[args.index("--build-arg") + 1].partition("=")
    assert key == "SKILLS_MCP_IMAGE"
    earlier_tags = [c[c.index("-t") + 1] for c in builds[:overlay[0]]]
    assert image in earlier_tags
