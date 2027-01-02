"""S3BucketApp takes the AWS partition of its role ARN as an input (#1401).

The RGD wrote `arn:aws:iam::...`, which is not a valid role ARN in aws-cn or aws-us-gov. The
default stays `aws`, so an instance that does not set the field keeps the ARN it has.

Static parse of the RGD (kro/CEL cannot be rendered here).

Run:  python -m pytest workshop/scripts/tests/test_s3bucketapp_partition.py -q
"""
import os
import re

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests",
                   "rg-s3-bucket-app.yaml")


def _spec():
    with open(RGD) as f:
        return yaml.safe_load(f)["spec"]


def test_partition_field_defaults_to_aws():
    # Exact match: once the field exists without the pattern, kro refuses to add it.
    assert _spec()["schema"]["spec"]["partition"] == (
        'string | default="aws" pattern="^aws(-[a-z]+)*$"'
    )


@pytest.mark.parametrize("value, accepted", [
    ("aws", True), ("aws-cn", True), ("aws-us-gov", True), ("aws-iso", True), ("aws-iso-b", True),
    ("", False), ("AWS", False), ("aws-CN", False), ("aws-", False), ("awscn", False),
    ("aws:iam", False), ("aws/x", False),
])
def test_partition_pattern(value, accepted):
    # The value goes straight into the role ARN, so ":" or "/" could name another role.
    field = _spec()["schema"]["spec"]["partition"]
    pattern = re.search(r'pattern="(.*)"$', field)
    assert pattern, f"no pattern in: {field}"
    # search, not fullmatch: the API server does not anchor a pattern by itself.
    assert bool(re.search(pattern.group(1), value)) is accepted


def test_role_arn_uses_the_partition():
    selector = next(r for r in _spec()["resources"] if r["id"] == "iamroleselector")
    assert selector["template"]["spec"]["arn"] == (
        "arn:${schema.spec.partition}:iam::${schema.spec.accountId}"
        ":role/${schema.spec.resourcePrefix}-cluster-mgmt-s3"
    )


def test_no_resource_hardcodes_a_partition():
    # ARNs with a literal partition, and DNS names that differ between partitions.
    text = yaml.safe_dump(_spec()["resources"], width=100000)
    assert re.findall(r"arn:aws[a-z-]*:|amazonaws\.com", text) == []
