"""The gpu NodePool takes its instance families and sizes from chart values.

The families were listed in the template, so an install that needed other GPU types, for
example to get around a capacity shortage, had to fork it.

This test pins:

1. The default render is the one that shipped before the keys existed: the same eight
   families in the same order, and no size requirement. Running clusters see no change.
2. An override replaces the family list, sizes render only when set, and the trainium pool
   is not affected.
3. A value that would render a rejected or unlaunchable pool fails the render and names the
   key: an empty list or null for the families, and for both keys a plain string or a list
   with an entry that is not a non-empty string or contains a space. For a space the
   error also shows the entry, since "g5 " is hard to spot.
4. The template lists no instance family of its own.

Run:  python -m pytest workshop/scripts/tests/test_gpu_nodepool_instance_types_from_values.py -q
"""
import os
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "platform-manifests-bootstrap")
TEMPLATE = os.path.join(CHART, "templates", "gpu-nodepool.yaml")
VALUES = os.path.join(CHART, "values.yaml")

FAMILY = "eks.amazonaws.com/instance-family"
SIZE = "eks.amazonaws.com/instance-size"
SHIPPED = ["g4dn", "g4ad", "g5", "g6", "g6e", "p3", "p4d", "p5"]
SHIPPED_TEXT = (
    '        - key: "eks.amazonaws.com/instance-family"\n'
    "          operator: In\n"
    "          values:\n"
    + "".join(f"          - {f}\n" for f in SHIPPED)
    + "      taints:\n"
)

helm = shutil.which("helm")
needs_helm = pytest.mark.skipif(not helm, reason="helm not installed")


def run_helm(tmp_path, gpu=None):
    args = []
    if gpu is not None:
        f = tmp_path / "values.yaml"
        f.write_text(yaml.safe_dump({"gpu": gpu}))
        args = ["-f", str(f)]
    return subprocess.run([helm, "template", "t", CHART, *args], capture_output=True, text=True)


def render(tmp_path, gpu=None):
    out = run_helm(tmp_path, gpu)
    assert out.returncode == 0, out.stderr
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(out.stdout)
            if d and d.get("kind") == "NodePool"}


def requirements(pool):
    reqs = pool["spec"]["template"]["spec"]["requirements"]
    keys = [r["key"] for r in reqs]
    assert len(keys) == len(set(keys)), f"duplicate requirement: {keys}"
    return {r["key"]: r for r in reqs}


# ------------------------------------------------------------------ (1) default unchanged

def test_values_hold_the_shipped_defaults():
    gpu = yaml.safe_load(open(VALUES))["gpu"]
    assert gpu["instanceFamilies"] == SHIPPED
    assert gpu["instanceSizes"] == []


@needs_helm
@pytest.mark.parametrize("gpu", [
    None,
    {"enabled": True},          # what the registry valuesObject sets
    {"instanceSizes": []},
    {"instanceSizes": None},
], ids=["no-values", "registry", "empty-sizes", "null-sizes"])
def test_default_render_is_unchanged(tmp_path, gpu):
    """Compared as text, so that Argo CD sees no difference either."""
    out = run_helm(tmp_path, gpu)
    assert out.returncode == 0, out.stderr
    pool = next(d for d in out.stdout.split("\n---\n") if "\n  name: gpu\n" in d)
    assert SHIPPED_TEXT in pool
    assert SIZE not in pool


# ------------------------------------------------------------------ (2) overrides

@needs_helm
def test_family_override_replaces_the_list(tmp_path):
    reqs = requirements(render(tmp_path, {"instanceFamilies": ["g6", "g6e"]})["gpu"])
    assert reqs[FAMILY] == {"key": FAMILY, "operator": "In", "values": ["g6", "g6e"]}
    assert SIZE not in reqs


@needs_helm
def test_sizes_render_when_set_and_keep_the_default_families(tmp_path):
    reqs = requirements(render(tmp_path, {"instanceSizes": ["xlarge", "12xlarge"]})["gpu"])
    assert reqs[SIZE] == {"key": SIZE, "operator": "In", "values": ["xlarge", "12xlarge"]}
    assert reqs[FAMILY]["values"] == SHIPPED


@needs_helm
def test_override_changes_nothing_else(tmp_path):
    base = render(tmp_path)
    pools = render(tmp_path, {"instanceFamilies": ["g6"], "instanceSizes": ["12xlarge"]})
    assert pools["trainium"] == base["trainium"]
    for p in (base["gpu"], pools["gpu"]):
        spec = p["spec"]["template"]["spec"]
        spec["requirements"] = [r for r in spec["requirements"] if r["key"] not in (FAMILY, SIZE)]
    assert pools["gpu"] == base["gpu"]


@needs_helm
def test_duplicates_are_passed_through(tmp_path):
    reqs = requirements(render(tmp_path, {"instanceFamilies": ["g6", "g6"],
                                          "instanceSizes": ["xlarge", "xlarge"]})["gpu"])
    assert reqs[FAMILY]["values"] == ["g6", "g6"]
    assert reqs[SIZE]["values"] == ["xlarge", "xlarge"]


# ------------------------------------------------------------------ (3) bad values stop

BAD_ENTRIES = {"empty-entry": ["g6", ""], "blank-entry": ["g6", " "], "null-entry": ["g6", None],
               "number-entry": ["g6", 6], "plain-string": "g6", "map": {"g6": True}}


@needs_helm
@pytest.mark.parametrize("key,value", [
    pytest.param("instanceFamilies", [], id="families-empty-list"),
    pytest.param("instanceFamilies", None, id="families-null"),
    pytest.param("instanceFamilies", "", id="families-empty-string"),
    *[pytest.param(k, v, id=f"{k}-{name}") for k in ("instanceFamilies", "instanceSizes")
      for name, v in BAD_ENTRIES.items()],
])
def test_bad_value_fails_and_names_the_key(tmp_path, key, value):
    out = run_helm(tmp_path, {key: value})
    assert out.returncode != 0, "a bad value must not render"
    assert f"gpu.{key} must" in out.stderr, out.stderr


SPACED = {"trailing": "g5 ", "leading": " g5", "inner": "g5 g6", "tab": "g5\t", "newline": "g5\n",
          "no-break-space": "g5\u00a0", "blank": " "}


def assert_space_is_refused(tmp_path, key, good, bad):
    """The bad entry comes last, so that a good first entry does not hide it."""
    out = run_helm(tmp_path, {key: [good, bad]})
    assert out.returncode != 0, f"{bad!r} must not render"
    shown = bad.replace("\t", "\\t").replace("\n", "\\n").replace("\u00a0", "\\u00a0")
    assert f'gpu.{key} must not contain spaces, got "{shown}"' in out.stderr, out.stderr


@needs_helm
@pytest.mark.parametrize("bad", SPACED.values(), ids=SPACED.keys())
def test_family_with_a_space_fails_and_shows_the_value(tmp_path, bad):
    assert_space_is_refused(tmp_path, "instanceFamilies", "g6", bad)


@needs_helm
@pytest.mark.parametrize("bad", SPACED.values(), ids=SPACED.keys())
def test_size_with_a_space_fails_and_shows_the_value(tmp_path, bad):
    assert_space_is_refused(tmp_path, "instanceSizes", "xlarge", bad.replace("g", "x"))


@needs_helm
def test_disabled_pool_does_not_check_the_lists(tmp_path):
    assert "gpu" not in render(tmp_path, {"enabled": False, "instanceFamilies": []})


# ------------------------------------------------------------------ (4) nothing inlined

def test_template_lists_no_family():
    lines = [l.strip() for l in open(TEMPLATE)]
    assert not [f for f in SHIPPED if f"- {f}" in lines], "families belong in values.yaml"
