"""Two region leftovers stay fixed (#1270).

1. The AppmodService field ingress.host is not used by any resource, so its default must not name
   a region. The field itself stays: kro refuses instances that set an undeclared field, and
   removing a field is a breaking schema change.
2. platform-cluster-kro works out its region once. With the check written on both region and
   managementRegion, the second copy could go back to a guessed region without a failing render,
   because the first copy stops first.

Static reads only: no helm, no cluster, no AWS, no network.

Run:  python -m pytest workshop/scripts/tests/test_region_default_leftovers.py -q
"""
import os
import re

import pytest

yaml = pytest.importorskip("yaml")

GITOPS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "gitops"))
RGD = os.path.join(GITOPS, "addons", "charts", "kro", "resource-groups", "manifests",
                   "appmod-service.yaml")
CLAIM = os.path.join(GITOPS, "abstractions", "resource-groups-kro", "platform-cluster-kro",
                     "templates", "claim.yaml")
AWS_REGION = re.compile(r"\b(?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:[a-z]+-)+\d\b")


def read(path):
    with open(path) as f:
        return f.read()


def rgd_spec():
    return yaml.safe_load(read(RGD))["spec"]


def test_ingress_host_is_declared_with_an_empty_default():
    assert rgd_spec()["schema"]["spec"]["ingress"]["host"] == 'string | default=""'


def test_appmodservice_schema_names_no_region():
    assert AWS_REGION.findall(yaml.safe_dump(rgd_spec()["schema"])) == []


def test_no_resource_reads_ingress_host():
    # If one starts to, an empty default is no longer harmless: give host a real meaning then.
    assert not re.search(r"ingress\.\??host\b", yaml.safe_dump(rgd_spec()["resources"], width=10**6))


def test_claim_checks_its_region_once():
    text = read(CLAIM)
    assert text.count("no AWS region. Set region or global.region.") == 1
    assert text.count(".Values.region") == 1


@pytest.mark.parametrize("field", ["region", "managementRegion"])
def test_claim_region_fields_use_the_checked_value(field):
    assert re.findall(rf"^  {field}: (.*)$", read(CLAIM), re.M) == ["{{ $region }}"]
