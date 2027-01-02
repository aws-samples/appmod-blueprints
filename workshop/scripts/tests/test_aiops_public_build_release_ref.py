"""Static test: the public aiops image build and the OAP example use release tags.

The public buildspec cloned a feature branch of a fork. That branch was deleted, so
the build stopped at `git clone` (#964). Offline: it checks the form of the tags, not
that they exist.

Run:  python -m pytest workshop/scripts/tests/test_aiops_public_build_release_ref.py -q
"""
import pathlib
import re
import shlex

import pytest

yaml = pytest.importorskip("yaml")

ROOT = pathlib.Path(__file__).resolve().parents[3]
BUILDSPEC = ROOT / "workshop" / "aiops-agent" / "buildspec-public-ecr.yaml"
RELEASE_TAG = re.compile(r"v\d+\.\d+\.\d+(-rc\d+)?")


def _spec():
    return yaml.safe_load(BUILDSPEC.read_text())


def test_clone_uses_the_upstream_repo_at_a_release_tag():
    variables = _spec()["env"]["variables"]
    assert variables["APPMOD_REPO"] == "https://github.com/aws-samples/appmod-blueprints.git"
    assert RELEASE_TAG.fullmatch(variables["APPMOD_REF"])


def test_clone_step_reads_both_variables():
    clones = [shlex.split(c) for c in _spec()["phases"]["pre_build"]["commands"]
              if c.startswith("git clone")]
    assert clones == [["git", "clone", "--depth", "1", "-b", "$APPMOD_REF", "$APPMOD_REPO", "/src"]]


def test_buildspec_does_not_mention_the_deleted_branch_or_the_fork():
    text = BUILDSPEC.read_text()
    assert "feat/peeks-agent-instance" not in text
    assert "allamand" not in text


def test_config_example_pins_oap_to_a_release_tag():
    text = (ROOT / "config.yaml").read_text()
    block = re.search(r"^# agenticRepo:\n(?:#   .*\n)+", text, re.M).group()
    example = yaml.safe_load(re.sub(r"^# ", "", block, flags=re.M))["agenticRepo"]
    assert example["url"] == "https://github.com/awslabs/open-agentic-platform"
    assert RELEASE_TAG.fullmatch(example["revision"])
