"""The image pre-puller must work for images that have no shell (#1091).

Each image runs as an init container, and init containers run one after another. The chart
ran ``sh -c`` inside every image, so one distroless image failed forever and blocked every
image after it. The chart now copies a static busybox into a shared volume, and each image
runs that copy.

Offline: ``helm template`` only. No cluster, no registry.

Run:  python -m pytest workshop/scripts/tests/test_image_prepuller_without_shell.py -q
"""
import json
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "image-prepuller")
# Every values file that the chart is deployed with.
VALUES = {
    "chart": [],
    "generic": ["gitops/addons/configs/image-prepuller/values.yaml"],
    "workshop": ["gitops/addons/configs/image-prepuller/values.yaml",
                 "workshop/overlay/configs/image-prepuller/values.yaml"],
    "workshop-dev": ["gitops/addons/configs/image-prepuller/values.yaml",
                     "workshop/overlay/configs/image-prepuller/values.yaml",
                     "workshop/overlay/overlays/environments/dev/image-prepuller/values.yaml"],
}
SHELLS = {"sh", "bash", "ash", "busybox"}


def render(files=(), *extra):
    if not shutil.which("helm"):
        pytest.skip("helm not available")
    cmd = ["helm", "template", "t", CHART, "--set", "global.clusterName=hub"]
    for f in files:
        cmd += ["-f", os.path.join(REPO, f)]
    out = subprocess.run([*cmd, *extra], check=True, capture_output=True, text=True).stdout
    return yaml.safe_load(out)["spec"]["template"]["spec"]


def chart_values():
    with open(os.path.join(CHART, "values.yaml")) as f:
        return yaml.safe_load(f)


def pulls(pod):
    return [c for c in pod["initContainers"] if c["name"].startswith("prepull-")]


def mount(container):
    mounts = container.get("volumeMounts", [])
    assert len(mounts) == 1, f"{container['name']} must mount the busybox volume"
    return mounts[0]


@pytest.mark.parametrize("files", VALUES.values(), ids=VALUES.keys())
def test_no_image_needs_its_own_shell(files):
    pod = render(files)
    assert pulls(pod), "the values list no image"
    for c in pulls(pod):
        program = c["command"][0]
        assert program not in SHELLS and program.startswith(mount(c)["mountPath"] + "/"), (
            f"{c['image']} runs {program!r}, which the image itself must contain")


@pytest.mark.parametrize("files", VALUES.values(), ids=VALUES.keys())
def test_busybox_is_copied_before_the_first_image(files):
    pod = render(files)
    first = pod["initContainers"][0]
    assert first["image"] == chart_values()["busyboxImage"]
    target = first["command"][-1]
    assert target.startswith(mount(first)["mountPath"] + "/") and not mount(first).get("readOnly")
    assert pod["volumes"] == [{"name": mount(first)["name"], "emptyDir": {}}]
    for c in pulls(pod):
        assert c["command"][0] == target
        assert mount(c) == {**mount(first), "readOnly": True}


def test_every_listed_image_is_still_pulled_in_order():
    images = ["example.com/distroless:1", "example.com/with-shell@sha256:" + "0" * 64]
    pod = render((), "--set-json", "images=" + json.dumps(images))
    assert [c["image"] for c in pulls(pod)] == images


def test_busybox_is_the_static_build_pinned_by_digest():
    # The musl build is static. The default build needs libc, which a distroless image may
    # lack, and then fails like the missing shell did.
    assert re.fullmatch(r"public\.ecr\.aws/docker/library/busybox:[\w.]+-musl@sha256:[0-9a-f]{64}",
                        chart_values().get("busyboxImage", ""))
