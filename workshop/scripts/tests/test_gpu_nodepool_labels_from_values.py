"""The gpu NodePool takes extra pool-template labels from `gpu.nodeLabels` in values.yaml.

On EKS Auto Mode a static pool declares its device-manager mode (device plugin or DRA) with
an `eks.amazonaws.com/device-manager-*` label on the pool template. The gpu pool rendered only
`node-type: gpu`, so a consumer had no way to set it without forking the template.

This test pins:

1. The default is empty and the default render has exactly the one shipped label, so an
   existing cluster sees no change (no Argo CD drift, no node replacement).
2. Labels set in values appear under `spec.template.metadata.labels` of the gpu pool, as
   strings, next to `node-type: gpu`, and nowhere else (the trainium pool is untouched).
3. `node-type` is owned by the template: setting it in `gpu.nodeLabels` fails the render
   instead of silently producing a duplicate key.
4. The chart hardcodes no device-manager label name or value; they come from values only.

Run:  python -m pytest workshop/scripts/tests/test_gpu_nodepool_labels_from_values.py -q
"""
import os
import re
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "platform-manifests-bootstrap")
TEMPLATE = os.path.join(CHART, "templates", "gpu-nodepool.yaml")
VALUES = os.path.join(CHART, "values.yaml")

# Fictional label used only by this test, so nothing here pins an EKS label name.
LABELS = {"example.com/device-mode": "dra", "example.com/flag": True}

helm = shutil.which("helm")
needs_helm = pytest.mark.skipif(not helm, reason="helm not installed")


def _helm(*args):
    return subprocess.run([helm, "template", "t", CHART, *args], capture_output=True, text=True)


def render(*args):
    out = _helm(*args)
    assert out.returncode == 0, out.stderr
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(out.stdout)
            if d and d.get("kind") == "NodePool"}


def write(tmp_path, values):
    f = tmp_path / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    return str(f)


# ------------------------------------------------------------------ (1) default is a no-op

def test_values_default_is_empty():
    assert yaml.safe_load(open(VALUES))["gpu"]["nodeLabels"] == {}


@needs_helm
def test_default_render_has_only_the_shipped_label():
    assert render()["gpu"]["spec"]["template"]["metadata"]["labels"] == {"node-type": "gpu"}


@needs_helm
def test_default_render_text_has_no_extra_label_line():
    """Byte-level guard: the labels block of the default render is exactly one line."""
    out = _helm()
    assert out.returncode == 0, out.stderr
    gpu = next(d for d in out.stdout.split("\n---\n") if "name: gpu\n" in d)
    assert "      labels:\n        node-type: gpu\n    spec:\n" in gpu


@needs_helm
def test_registry_style_values_keep_labels_empty(tmp_path):
    """The registry valuesObject sets only `gpu.enabled`; Helm deep-merges, so the empty
    default survives and nothing extra renders."""
    pools = render("-f", write(tmp_path, {"gpu": {"enabled": True}}))
    assert pools["gpu"]["spec"]["template"]["metadata"]["labels"] == {"node-type": "gpu"}


@needs_helm
def test_null_labels_render_like_the_default(tmp_path):
    pools = render("-f", write(tmp_path, {"gpu": {"nodeLabels": None}}))
    assert pools["gpu"]["spec"]["template"]["metadata"]["labels"] == {"node-type": "gpu"}


# ------------------------------------------------------------------ (2) consumer labels

@needs_helm
def test_consumer_labels_render_on_the_gpu_pool(tmp_path):
    pools = render("-f", write(tmp_path, {"gpu": {"nodeLabels": LABELS}}))
    labels = pools["gpu"]["spec"]["template"]["metadata"]["labels"]
    assert labels == {"node-type": "gpu", "example.com/device-mode": "dra",
                      "example.com/flag": "true"}
    assert all(isinstance(v, str) for v in labels.values()), "label values must be strings"


@needs_helm
def test_consumer_labels_do_not_reach_other_pools(tmp_path):
    pools = render("-f", write(tmp_path, {"gpu": {"nodeLabels": LABELS}}))
    for name, pool in pools.items():
        if name == "gpu":
            continue
        labels = pool["spec"]["template"].get("metadata", {}).get("labels", {})
        assert not set(labels) & set(LABELS), f"{name} picked up gpu.nodeLabels"


# ------------------------------------------------------------------ (3) node-type is owned

@needs_helm
def test_node_type_in_node_labels_fails_the_render(tmp_path):
    out = _helm("-f", write(tmp_path, {"gpu": {"nodeLabels": {"node-type": "other"}}}))
    assert out.returncode != 0
    assert "must not set node-type" in out.stderr


# ------------------------------------------------------------------ (4) nothing hardcoded

def test_template_hardcodes_no_device_manager_label():
    text = open(TEMPLATE).read()
    assert "device-manager" not in text, "the label name must come from values, not the template"
    assert ".Values.gpu.nodeLabels" in text


def test_values_ship_no_device_manager_label_value():
    """The documentation may name the label family, but no key may be set by default."""
    text = open(VALUES).read()
    live = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"device-manager", live), "a device-manager label is set by default"
