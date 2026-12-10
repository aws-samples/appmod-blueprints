"""Merge-order gate for the Network Flow Monitor addon (review #1333).

The addon's ACK Role attaches the AWS managed policy
CloudWatchNetworkFlowMonitorAgentPublishPolicy. #1316 adds an explicit Deny on
iam:AttachRolePolicy for every AWS managed policy outside a named allowlist, carried by
four ACK IAM identities. The two changes are independent, and neither tree alone can hold
the fix: this branch has the chart and no allowlist, #1316 has the allowlist and no chart.

On the merged tree the policy must be allowlisted, or the Role CR never reaches
ResourceSynced, the Addon's roleRef never resolves and the addon is never created - while
Argo CD still reports the app Synced, so nothing surfaces the failure.

#1316's own coverage test does not catch it, because its ACK_RGD_DIRS does not scan this
chart. This test is the gate instead: it SKIPS while the allowlist is absent, and FAILS as
soon as it appears without this policy. Whichever of the two merges second therefore gets a
red test naming exactly what to add, rather than a silent addon that never installs.

Run:  python -m pytest workshop/scripts/tests/test_network_flow_monitor_allowlist.py -q
"""
import json
import os
import re

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART_VALUES = os.path.join(REPO, "gitops", "addons", "charts", "network-flow-monitor",
                            "values.yaml")
DENY_SID = "DenyAttachAwsManagedPolicyOutsideAllowlist"
# Every file #1316 carries the allowlist in. rg-eks holds it twice, one per CEL branch.
SINK_FILES = [
    os.path.join("cluster-providers", "common", "iam", "cluster-mgmt-iam-policy.json"),
    os.path.join("gitops", "addons", "charts", "kro", "resource-groups", "manifests", "eks",
                 "rg-eks.yaml"),
    os.path.join("gitops", "abstractions", "crossplane", "platform-cluster", "templates",
                 "composition.yaml"),
    os.path.join("cluster-providers", "kind-crossplane", "claims", "ack-capability-role.yaml"),
]
ARN_IN_ALLOWLIST = re.compile(r'arn:\\?\*:iam::aws:policy/([A-Za-z0-9_/+=,.@-]+)')


def _chart_managed_policies():
    """The AWS managed policy names this chart attaches through its ACK Role."""
    yaml = pytest.importorskip("yaml")
    with open(CHART_VALUES) as f:
        v = yaml.safe_load(f)
    names = []
    for arn in (v.get("podIdentity") or v).get("managedPolicyArns", []) if isinstance(v, dict) else []:
        names.append(arn.rsplit("policy/", 1)[-1])
    if not names:  # the key may sit under any identity block: scan the raw text instead
        with open(CHART_VALUES) as f:
            names = [m.rsplit("policy/", 1)[-1]
                     for m in re.findall(r'arn:[^:\s]*:iam::aws:policy/[A-Za-z0-9_/+=,.@-]+', f.read())]
    return sorted(set(names))


# mainline already carries one allowlist of this shape, on the <hub>-crossplane-provider-scoped
# role. That one governs CROSSPLANE, not the ACK iam.services.k8s.aws controller that creates
# this addon's Role, so it is none of this gate's business. It is told apart by its second Deny
# Sid, which the ACK identities do not carry.
NOT_ACK_SID = "DenyChangeProviderScopedPolicies"


def _allowlisted_names():
    """[(file, allowed policy names)] for every ACK IAM identity allowlist in the tree, or
    None while none is there (#1316 not merged)."""
    per_occurrence = []
    for rel in SINK_FILES:
        path = os.path.join(REPO, rel)
        if not os.path.isfile(path):
            continue
        with open(path) as f:
            text = f.read()
        if DENY_SID not in text:
            continue
        for line in text.split("\n"):
            if DENY_SID in line and NOT_ACK_SID not in line:
                per_occurrence.append((rel, {m for m in ARN_IN_ALLOWLIST.findall(line)}))
    return per_occurrence or None


def test_the_addon_declares_exactly_one_aws_managed_policy():
    assert _chart_managed_policies() == ["CloudWatchNetworkFlowMonitorAgentPublishPolicy"], \
        "update this gate if the addon starts attaching another AWS managed policy"


def test_every_ack_allowlist_in_the_tree_covers_this_addons_policy():
    occurrences = _allowlisted_names()
    if occurrences is None:
        pytest.skip("the ACK AttachRolePolicy allowlist (#1316) is not in this tree yet")
    needed = set(_chart_managed_policies())
    bad = [(rel, sorted(needed - allowed)) for rel, allowed in occurrences if needed - allowed]
    assert not bad, (
        "the Network Flow Monitor addon attaches an AWS managed policy that the ACK IAM "
        "allowlist denies, so its Role CR will never reach ResourceSynced and the addon will "
        "never be created, while Argo CD still shows the app Synced. Add it to every "
        "occurrence:\n"
        + "\n".join(f"  {rel}: add {', '.join(missing)}" for rel, missing in bad)
        + "\nand add gitops/addons/charts/network-flow-monitor to ACK_RGD_DIRS in "
          "workshop/scripts/tests/test_ack_iam_attach_scope.py, so its own coverage test "
          "scans this chart from now on.")


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
