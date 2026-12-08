"""Renovate must see the ACK controller chart versions pinned in the Taskfiles.

The four ACK controllers are installed from oci://public.ecr.aws/aws-controllers-k8s/
<controller>-chart at versions held in Taskfile variables (ACK_IAM_VERSION,
ACK_EKS_VERSION, ACK_EC2_VERSION, ACK_SECRETSMANAGER_VERSION). Neither dependency bot
could see them before:

* Dependabot has no Helm or OCI-chart ecosystem and no regex manager, so a chart version
  in a task runner variable is not a manifest it parses at all.
* Renovate owns version pins in this repo, but its custom managers only covered
  applications/**.yaml, gitops/**.yaml, values.yaml and addons.yaml. No pattern reached
  a Taskfile, so the pins aged silently -- ACK_EKS_VERSION sat on 1.13.0 while the
  controller that adopts an existing PodIdentityAssociation instead of recreating it
  shipped in 1.16.0 (see #1342).

The chart name cannot be derived from the variable name in the Renovate config: a regex
manager only keeps the named groups Renovate documents, so an extra capture is not
available to depNameTemplate (renovatebot/renovate discussion #19381). Each controller
therefore gets its own customManager with a literal depNameTemplate, which costs four
entries and buys a config with no templating to reason about -- and makes this guard
necessary, because a fifth controller added to a Taskfile would otherwise be invisible
with nothing failing.

What this pins:

1. every ACK_*_VERSION in cluster-providers/**/Taskfile.y[a]ml is matched by exactly one
   custom manager, at that exact pin, and that manager names the matching chart;
2. the managers agree with how the Taskfile actually installs the chart (the OCI registry
   and the <controller>-chart naming);
3. the four charts are grouped on their own, so an install-path controller bump is not
   folded into the grouped addon-chart PR, and none of them can be auto-merged;
4. renovate.json stays valid JSON.

Run:  python -m pytest workshop/scripts/tests/test_renovate_ack_pins.py -q
"""
import fnmatch
import json
import os
import re

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RENOVATE = os.path.join(REPO, "renovate.json")
PROVIDERS = os.path.join(REPO, "cluster-providers")

# The pin as the Taskfile writes it: ACK_EKS_VERSION: "1.13.0"
PIN_RE = re.compile(r"^\s*ACK_([A-Z0-9]+)_VERSION:\s*['\"]([0-9][0-9.]*)['\"]", re.M)
CHART_PREFIX = "aws-controllers-k8s/"
REGISTRY = "https://public.ecr.aws"


def _config():
    with open(RENOVATE) as f:
        return json.load(f)


def _taskfiles():
    out = []
    for root, _dirs, files in os.walk(PROVIDERS):
        for name in files:
            if re.fullmatch(r"Taskfile\.ya?ml", name):
                out.append(os.path.join(root, name))
    return sorted(out)


def _pins():
    """(relpath, body, controller, version, span-of-the-version) for every pin."""
    found = []
    for path in _taskfiles():
        rel = os.path.relpath(path, REPO)
        with open(path) as f:
            body = f.read()
        for m in PIN_RE.finditer(body):
            found.append((rel, body, m.group(1).lower(), m.group(2), m.span(2)))
    return found


def _ack_managers(cfg):
    return [m for m in cfg.get("customManagers", [])
            if str(m.get("depNameTemplate", "")).startswith(CHART_PREFIX)]


def _covers(manager, relpath):
    """Renovate's managerFilePatterns: /regex/ or a glob, matched on the relative path."""
    for pattern in manager.get("managerFilePatterns", []):
        if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
            if re.search(pattern[1:-1], relpath):
                return True
        elif fnmatch.fnmatch(relpath, pattern):
            return True
    return False


def _py_regex(pattern):
    """Renovate's patterns are JavaScript: named groups are (?<name>...), Python's (?P<name>...).

    Only a group whose name starts with a letter or underscore is rewritten, so the
    lookbehind forms (?<= and (?<! are left alone. Everything else in these patterns is
    shared syntax between the two flavours.
    """
    return re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", pattern)


def _captures_this_pin(manager, body, version_span):
    """True when one of the manager's matchStrings captures currentValue at this pin.

    Comparing the capture span, not the captured text, is what makes this exact: two
    controllers can legitimately sit on the same version, and a text comparison would
    then credit one controller's manager with the other's pin.
    """
    for pattern in manager.get("matchStrings", []):
        for m in re.finditer(_py_regex(pattern), body):
            try:
                span = m.span("currentValue")
            except (IndexError, re.error):
                continue
            if span == version_span:
                return True
    return False


def _managers_matching_pin(cfg, relpath, body, version_span):
    return [m["depNameTemplate"] for m in _ack_managers(cfg)
            if _covers(m, relpath) and _captures_this_pin(m, body, version_span)]


def test_renovate_json_is_valid_json():
    cfg = _config()
    assert isinstance(cfg.get("customManagers"), list)
    assert isinstance(cfg.get("packageRules"), list)


def test_there_are_ack_pins_to_cover():
    # Guard the guard: if the pins move out of the Taskfiles, every assertion below
    # would pass over an empty list and stop meaning anything.
    pins = _pins()
    assert pins, "no ACK_*_VERSION pin found under cluster-providers/"


def test_every_ack_pin_is_seen_by_exactly_one_manager_naming_its_chart():
    cfg = _config()
    for rel, body, controller, version, span in _pins():
        hits = _managers_matching_pin(cfg, rel, body, span)
        assert len(hits) == 1, (
            f"{rel}: ACK_{controller.upper()}_VERSION={version} is seen by {hits}. "
            "Add a customManager in renovate.json with "
            f'"depNameTemplate": "{CHART_PREFIX}{controller}-chart", or Renovate will '
            "never propose a bump for this controller.")
        assert hits[0] == f"{CHART_PREFIX}{controller}-chart", (
            f"{rel}: ACK_{controller.upper()}_VERSION is attributed to {hits[0]}")


def test_managers_agree_with_how_the_taskfile_installs_the_chart():
    cfg = _config()
    managers = _ack_managers(cfg)
    assert managers, "no ACK custom manager in renovate.json"
    # The install command the pins feed, so a manager that points somewhere else is caught.
    installs = "\n".join(open(p).read() for p in _taskfiles())
    assert "public.ecr.aws/aws-controllers-k8s/" in installs, \
        "the Taskfiles no longer install the ACK charts from ECR Public; retarget the managers"
    for manager in managers:
        assert manager.get("datasourceTemplate") == "docker", manager["depNameTemplate"]
        assert manager.get("registryUrlTemplate") == REGISTRY, manager["depNameTemplate"]
        assert manager["depNameTemplate"].endswith("-chart"), manager["depNameTemplate"]


def test_ack_charts_are_grouped_apart_and_never_auto_merged():
    cfg = _config()
    charts = {m["depNameTemplate"] for m in _ack_managers(cfg)}
    assert charts, "no ACK custom manager in renovate.json"
    rules = cfg["packageRules"]
    owning = [r for r in rules if charts <= set(r.get("matchPackageNames", []))]
    assert owning, (
        f"no packageRule covers {sorted(charts)}; without one these bumps join the "
        "grouped Helm chart PR, where an install-path controller change cannot be "
        "reviewed or reverted on its own")
    last = owning[-1]
    assert last.get("groupName") and last["groupName"] != "helm-charts", last
    # Later rules win, so nothing after the owning rule may turn automerge back on.
    for rule in rules[rules.index(last):]:
        if rule.get("automerge") and charts & set(rule.get("matchPackageNames", [])):
            pytest.fail(f"automerge is enabled for an ACK controller chart by {rule}")
