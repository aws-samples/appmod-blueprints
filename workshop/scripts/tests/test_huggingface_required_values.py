"""Hermetic tests: platform-manifests-post never guesses a stack's identity (#585).

With HuggingFace models declared, a missing resource prefix, account ID, region or cluster
name stops the render with an error that names the value. Before, the chart fell back to
literals and created role and bucket names for another account or region.

`helm template` renders the chart with a values file shaped like the valuesObject of the
platform.yaml registry entry. No cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_huggingface_required_values.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "platform-manifests-post")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
MODELS = [{"name": "tinyllama", "modelId": "TinyLlama/TinyLlama-1.1B-Chat-v1.0"}]
GLOBAL = {"resourcePrefix": "kfr", "accountId": "111122223333", "region": "eu-west-1",
          "clusterName": "kfr-hub"}
ABSENT = object()


def _helm(tmp_path, values):
    if not shutil.which("helm"):
        pytest.skip("helm not available")
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    return subprocess.run(["helm", "template", "pmp", CHART, "-f", str(path)],
                          capture_output=True, text=True)


def _spec(tmp_path, global_values):
    res = _helm(tmp_path, {"huggingfaceModels": MODELS, "global": global_values})
    assert res.returncode == 0, res.stderr
    return yaml.safe_load(res.stdout)["spec"]


def test_all_values_set_renders_them(tmp_path):
    spec = _spec(tmp_path, GLOBAL)
    assert {k: spec[k] for k in GLOBAL} == GLOBAL
    assert spec["s3Bucket"] == "kfr-ray-models-111122223333"
    assert spec["iamNamePrefix"] == "kfr-hub-"


@pytest.mark.parametrize("value", [ABSENT, "", None], ids=["absent", "empty", "null"])
@pytest.mark.parametrize("key", sorted(GLOBAL))
def test_missing_value_stops_the_render_and_is_named(tmp_path, key, value):
    values = {k: v for k, v in GLOBAL.items() if k != key}
    if value is not ABSENT:
        values[key] = value
    res = _helm(tmp_path, {"huggingfaceModels": MODELS, "global": values})
    assert res.returncode != 0, res.stdout
    assert f"global.{key} is required" in res.stderr


@pytest.mark.parametrize("extra", [{}, {"global": None}], ids=["absent", "null"])
def test_missing_global_block_stops_the_render(tmp_path, extra):
    res = _helm(tmp_path, {"huggingfaceModels": MODELS, **extra})
    assert res.returncode != 0, res.stdout
    assert "global.resourcePrefix is required" in res.stderr


def test_no_models_needs_no_values(tmp_path):
    res = _helm(tmp_path, {"huggingfaceModels": []})
    assert res.returncode == 0, res.stderr
    assert not [d for d in yaml.safe_load_all(res.stdout) if d]


def test_unquoted_account_id_is_not_rendered_in_scientific_notation(tmp_path):
    spec = _spec(tmp_path, {**GLOBAL, "accountId": 111122223333})
    assert spec["accountId"] == "111122223333"
    assert spec["s3Bucket"] == "kfr-ray-models-111122223333"


def test_registry_passes_every_required_value():
    entry = yaml.safe_load(open(REGISTRY))["platform-manifests-post"]
    assert set(entry["valuesObject"]["global"]) >= set(GLOBAL)
