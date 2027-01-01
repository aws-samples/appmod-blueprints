"""Optional DRA DeviceClasses in platform-manifests-bootstrap (#1344).

They render only when `dra.enabled` is set AND the cluster supports them, and
`extendedResourceName` only with its own switch, on the GPU class, from Kubernetes 1.36.
Offline: `helm template` only.

Run:  python -m pytest workshop/scripts/tests/test_dra_deviceclasses.py -q
"""
import os
import re
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "platform-manifests-bootstrap")
TEMPLATE = os.path.join(CHART, "templates", "deviceclasses.yaml")

GPU = {"name": "gpu.nvidia.com",
       "selector": "device.driver == 'gpu.nvidia.com' && "
                   "device.attributes['gpu.nvidia.com'].type == 'gpu'"}
# Double quotes and a line break, as in the EKS user guide.
EFA = {"name": "efa.networking.k8s.aws",
       "selector": 'device.driver == "dra.net" &&\n'
                   'device.attributes["dra.net"].pciDevice == \'Elastic Fabric Adapter (EFA)\'\n'}

helm = shutil.which("helm")
pytestmark = pytest.mark.skipif(not helm, reason="helm not installed")


def template(tmp_path, version, dra=None):
    values = tmp_path / "values.yaml"
    values.write_text(yaml.safe_dump({} if dra is None else {"dra": dra}))
    return subprocess.run([helm, "template", "t", CHART, "-f", str(values),
                           "--kube-version", version], capture_output=True, text=True)


def render(tmp_path, version, dra=None):
    out = template(tmp_path, version, dra)
    assert out.returncode == 0, out.stderr
    docs = [d for d in yaml.safe_load_all(out.stdout) if d]
    assert any(d["kind"] == "NodePool" for d in docs), "the rest of the chart must still render"
    return [d for d in docs if d["apiVersion"].split("/")[0] == "resource.k8s.io"]


def enabled(*classes, extended=False):
    return {"enabled": True, "deviceClasses": list(classes),
            "extendedResourceName": {"enabled": extended}}


def test_default_renders_none(tmp_path):
    assert render(tmp_path, "1.37.0") == []


def test_classes_without_the_switch_render_none(tmp_path):
    assert render(tmp_path, "1.37.0", {**enabled(GPU, extended=True), "enabled": False}) == []


@pytest.mark.parametrize("version", ["1.33.0", "v1.33.9-eks-abc123"])
def test_unsupported_version_renders_none(tmp_path, version):
    assert render(tmp_path, version, enabled(GPU, EFA, extended=True)) == []


@pytest.mark.parametrize("version", ["1.34", "1.34.0", "v1.34.1-eks-abc123", "v1.36.1-eks-abc123",
                                     "1.37.0"])
def test_supported_version_renders_every_class(tmp_path, version):
    assert render(tmp_path, version, enabled(GPU, EFA)) == [
        {"apiVersion": "resource.k8s.io/v1", "kind": "DeviceClass",
         "metadata": {"name": c["name"]},
         "spec": {"selectors": [{"cel": {"expression": c["selector"]}}]}}
        for c in (GPU, EFA)]


def test_empty_list_renders_none(tmp_path):
    assert render(tmp_path, "1.37.0", enabled(extended=True)) == []


@pytest.mark.parametrize("version, expected", [
    ("1.34.0", None), ("v1.35.9-eks-abc123", None),
    ("1.36.0", "nvidia.com/gpu"), ("v1.36.1-eks-abc123", "nvidia.com/gpu"),
    ("1.37.0", "nvidia.com/gpu")])
def test_extended_resource_name_is_on_the_gpu_class_only(tmp_path, version, expected):
    gpu, efa = render(tmp_path, version, enabled(GPU, EFA, extended=True))
    assert gpu["spec"].get("extendedResourceName") == expected
    assert "extendedResourceName" not in efa["spec"]


@pytest.mark.parametrize("bad, message", [
    ({"name": "gpu.nvidia.com"}, "class gpu.nvidia.com needs a selector"),
    ({"name": "gpu.nvidia.com", "selector": ""}, "class gpu.nvidia.com needs a selector"),
    ({"selector": "true"}, "every class needs a name")])
def test_incomplete_class_is_refused(tmp_path, bad, message):
    out = template(tmp_path, "1.37.0", enabled(EFA, bad))
    assert out.returncode != 0 and message in out.stderr


def test_api_guard_is_present():
    """`helm template` cannot remove a built-in API, so this guard is checked in the source."""
    assert '.Capabilities.APIVersions.Has "resource.k8s.io/v1"' in open(TEMPLATE).read()


def test_template_names_no_region_or_cluster():
    assert not re.search(r"\b[a-z]{2}-[a-z]+-\d\b|peeks", open(TEMPLATE).read())
