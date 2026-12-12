"""ACK allowlist gate for the Network Flow Monitor addon (review #1333).

The addon's ACK Role attaches the AWS managed policy
CloudWatchNetworkFlowMonitorAgentPublishPolicy. Since #1316, every ACK IAM identity carries
an explicit Deny on iam:AttachRolePolicy for any AWS managed policy outside a named
allowlist. If this policy is missing from one of them, the Role CR never reaches
ResourceSynced, the Addon's roleRef never resolves and the addon is never created, while
Argo CD still reports the app Synced, so nothing surfaces the failure.

This gate reads the allowlists through test_ack_iam_attach_scope (its SINKS and
allowlist()), so it checks the same parsed documents as #1316's own tests instead of
re-parsing the files. It also checks that this chart is in that module's ACK_RGD_DIRS, so
its coverage test (test_allowlist_covers_every_ack_attached_aws_policy) scans the chart.

Run:  python -m pytest workshop/scripts/tests/test_network_flow_monitor_allowlist.py -q
"""
import os
import re

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART_VALUES = os.path.join(REPO, "gitops", "addons", "charts", "network-flow-monitor",
                            "values.yaml")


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


def test_the_addon_declares_exactly_one_aws_managed_policy():
    assert _chart_managed_policies() == ["CloudWatchNetworkFlowMonitorAgentPublishPolicy"], \
        "update this gate if the addon starts attaching another AWS managed policy"


def test_every_ack_allowlist_in_the_tree_covers_this_addons_policy():
    scope = pytest.importorskip("test_ack_iam_attach_scope")
    needed = set(_chart_managed_policies())
    bad = []
    for label, doc, _ in scope.SINKS:
        allowed = {arn.split("policy/", 1)[1] for arn in scope.allowlist(doc)}
        if needed - allowed:
            bad.append((label, sorted(needed - allowed)))
    assert not bad, (
        "the Network Flow Monitor addon attaches an AWS managed policy that the ACK IAM "
        "allowlist denies, so its Role CR will never reach ResourceSynced and the addon will "
        "never be created, while Argo CD still shows the app Synced. Add it to the allowlist "
        "of every ACK IAM identity in test_ack_iam_attach_scope.SINKS:\n"
        + "\n".join(f"  {label}: add {', '.join(missing)}" for label, missing in bad))


def test_the_chart_is_scanned_by_the_ack_coverage_test():
    scope = pytest.importorskip("test_ack_iam_attach_scope")
    assert "gitops/addons/charts/network-flow-monitor" in scope.ACK_RGD_DIRS, (
        "add gitops/addons/charts/network-flow-monitor to ACK_RGD_DIRS in "
        "workshop/scripts/tests/test_ack_iam_attach_scope.py, so its coverage test scans "
        "this chart's ACK Role")
    assert set(_chart_managed_policies()) <= scope.ack_attached_aws_managed(), \
        "the ACK coverage scan does not see this chart's managed policy"


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
