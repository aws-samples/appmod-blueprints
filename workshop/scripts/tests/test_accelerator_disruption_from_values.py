"""The accelerator NodePools take their `spec.disruption` from chart values.

Follow-up to #1336: the gpu and trainium budget shape was inlined in the templates, so a
consumer that wanted its own maintenance window had to fork them. It now lives in
`gpu.disruption` / `trainium.disruption` in values.yaml, rendered verbatim, with the shipped
shape as the default.

This test pins four things:

1. The templates render the key and inline no shape of their own (no re-inlining).
2. The default render is the shipped shape, and its budget invariants hold -- the ones the
   #1336 diagnosis turned on: the always-on cap is NOT "0" and carries NO `reasons`, and the
   only scheduled budget is the `Drifted` hold.
3. A consumer override is honoured, per pool independently.
4. The two accelerator templates, the disruption block of values.yaml and the two-tier pattern
   block documented under `customNodepools.pools` carry no workshop artifact: no `-peeks` pool
   name and no issue number. This chart is part of the generic solution (review rule on #1336).
   Each guard is scoped to one block, because the `customNodepools` header itself legitimately
   names the workshop as that key's example consumer.

Run:  python -m pytest workshop/scripts/tests/test_accelerator_disruption_from_values.py -q
"""
import os
import re
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "platform-manifests-bootstrap")
TEMPLATES = {
    "gpu": os.path.join(CHART, "templates", "gpu-nodepool.yaml"),
    "trainium": os.path.join(CHART, "templates", "trainium-nodepool.yaml"),
}
VALUES = os.path.join(CHART, "values.yaml")

SHIPPED = {
    "consolidationPolicy": "WhenEmpty",
    "consolidateAfter": "5m",
    "budgets": [
        {"nodes": "1"},
        {"nodes": "0", "reasons": ["Drifted"], "schedule": "0 3 * * *", "duration": "23h"},
    ],
}

helm = shutil.which("helm")
needs_helm = pytest.mark.skipif(not helm, reason="helm not installed")


def render(*args):
    out = subprocess.run([helm, "template", "t", CHART, *args], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(out.stdout)
            if d and d.get("kind") == "NodePool"}


# ------------------------------------------------------------------ (1) rendered, not inlined

@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_template_renders_disruption_from_values(pool):
    text = open(TEMPLATES[pool]).read()
    assert f"toYaml .Values.{pool}.disruption" in text, (
        f"{pool}-nodepool.yaml must render spec.disruption from .Values.{pool}.disruption")


@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_template_inlines_no_budget_shape(pool):
    """Re-inlining a shape here would silently win over the consumer's override."""
    text = open(TEMPLATES[pool]).read()
    body = "\n".join(l for l in text.splitlines() if not l.strip().startswith("#"))
    for token in ("budgets:", "consolidationPolicy:", "consolidateAfter:", "reasons:"):
        assert token not in body, f"{pool}-nodepool.yaml inlines {token} -- it belongs in values.yaml"


# ------------------------------------------------------------------ (2) the shipped default

@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_values_default_is_the_shipped_shape(pool):
    vals = yaml.safe_load(open(VALUES))
    assert vals[pool]["disruption"] == SHIPPED, f"{pool}.disruption drifted from the shipped shape"


@needs_helm
@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_default_render_is_the_shipped_shape(pool):
    assert render()[pool]["spec"]["disruption"] == SHIPPED


@needs_helm
@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_always_on_cap_is_not_zero_and_has_no_reasons(pool):
    """The #1336 bug: an UNscheduled `nodes: "0"` is active at every hour, so it wins over any
    scheduled window and leaves consolidation inert. And an unscheduled cap narrowed with
    `reasons` would leave the other reasons covered by no active budget, i.e. unbounded."""
    budgets = render()[pool]["spec"]["disruption"]["budgets"]
    unscheduled = [b for b in budgets if "schedule" not in b]
    assert len(unscheduled) == 1, f"expected exactly one always-on budget, got {unscheduled}"
    assert unscheduled[0]["nodes"] != "0", 'the always-on cap must not be "0"'
    assert "reasons" not in unscheduled[0], "the always-on cap must apply to every reason"


@needs_helm
@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_only_scheduled_budget_is_the_drift_hold(pool):
    scheduled = [b for b in render()[pool]["spec"]["disruption"]["budgets"] if "schedule" in b]
    assert len(scheduled) == 1, scheduled
    assert scheduled[0]["reasons"] == ["Drifted"] and scheduled[0]["nodes"] == "0"


# ------------------------------------------------------------------ (3) the consumer override

@needs_helm
def test_consumer_override_wins_per_pool(tmp_path):
    own = {"gpu": {"enabled": True, "disruption": {
        "consolidationPolicy": "WhenEmptyOrUnderutilized", "consolidateAfter": "1m",
        "budgets": [{"nodes": "2"},
                    {"nodes": "0", "reasons": ["Drifted"], "schedule": "0 4 * * 6",
                     "duration": "166h"}]}}}
    f = tmp_path / "own.yaml"
    f.write_text(yaml.safe_dump(own))
    pools = render("-f", str(f))
    assert pools["gpu"]["spec"]["disruption"] == own["gpu"]["disruption"], "override not honoured"
    assert pools["trainium"]["spec"]["disruption"] == SHIPPED, "trainium should keep its default"


@needs_helm
def test_registry_style_values_keep_the_default_disruption(tmp_path):
    """The registry valuesObject sets only `gpu.enabled`. Helm deep-merges maps, so the chart's
    gpu.disruption must survive -- a replace would render an empty disruption."""
    f = tmp_path / "registry.yaml"
    f.write_text("gpu:\n  enabled: true\n")
    assert render("-f", str(f))["gpu"]["spec"]["disruption"] == SHIPPED


# ------------------------------------------------------------------ (4) generic solution

ISSUE_REF = re.compile(r"#\d{3,}")


@pytest.mark.parametrize("pool", sorted(TEMPLATES))
def test_accelerator_template_has_no_workshop_artifact(pool):
    text = open(TEMPLATES[pool]).read()
    assert "-peeks" not in text, f"{pool}-nodepool.yaml names a workshop pool"
    assert not ISSUE_REF.search(text), f"{pool}-nodepool.yaml cites an issue number"


def test_values_disruption_block_has_no_workshop_artifact():
    """Scoped to the accelerator disruption documentation. The customNodepools comment above it
    legitimately names the workshop as the example consumer of that key."""
    text = open(VALUES).read()
    start = text.index("# gpu.disruption / trainium.disruption")
    block = text[start:]
    assert "-peeks" not in block, "the disruption documentation names a workshop pool"
    assert not ISSUE_REF.search(block), "the disruption documentation cites an issue number"


def test_two_tier_pattern_block_has_no_workshop_artifact():
    """Scoped the same way, to the two-tier pattern documentation inside the customNodepools
    comment. That key's own header, above the marker, legitimately names the workshop as the
    example consumer, so the guard starts at the pattern marker and stops at the key itself --
    which is also why the disruption guard above does not already cover this block."""
    text = open(VALUES).read()
    start = text.index("# PATTERN: TWO TIERS FOR ACCELERATED SERVING")
    block = text[start:text.index("\ncustomNodepools:", start)]
    assert "-peeks" not in block, "the two-tier documentation names a workshop pool"
    assert not ISSUE_REF.search(block), "the two-tier documentation cites an issue number"
