"""Hermetic tests: kro RGD role ARNs follow the deployment's resource prefix.

The ACK workload roles are named <prefix>-cluster-mgmt-<svc>. An RGD that writes the
literal `role/peeks-...` only works when the prefix is `peeks`; with any other prefix ACK
gets AccessDenied on sts:AssumeRole and never creates the resource (Module 1 DynamoDB
solution, deployed with prefix peeks2). The RGD must build the ARN from
`${schema.spec.resourcePrefix}`, and the Backstage template that instantiates the
DynamoDB RGD must pass that prefix from system-info.

Run:  python -m pytest workshop/scripts/tests/test_kro_role_arn_prefix.py -q
"""
import glob
import os
import re

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
RGD_GLOBS = [
    "workshop/solutions/**/*.yaml",
    "gitops/addons/charts/kro/resource-groups/manifests/**/*.yaml",
]
DDB_RGD = os.path.join(REPO, "workshop", "solutions", "module1", "rg-dynamodb-gen.yaml")
DDB_TPL = os.path.join(REPO, "platform", "backstage", "customtemplates", "ddb-table")


def _rgd_files():
    for pattern in RGD_GLOBS:
        for path in glob.glob(os.path.join(REPO, pattern), recursive=True):
            if "kind: ResourceGraphDefinition" in open(path).read():
                yield path


def test_no_rgd_hardcodes_peeks_role():
    offenders = []
    for path in _rgd_files():
        for n, line in enumerate(open(path), 1):
            if re.search(r":role/peeks-", line):
                offenders.append(f"{os.path.relpath(path, REPO)}:{n}: {line.strip()}")
    assert not offenders, "role ARN with a literal peeks- prefix:\n" + "\n".join(offenders)


def test_dynamodb_rgd_declares_and_uses_resource_prefix():
    rgd = yaml.safe_load(open(DDB_RGD))
    assert "resourcePrefix" in rgd["spec"]["schema"]["spec"]
    selector = next(r for r in rgd["spec"]["resources"] if r["id"] == "iamroleselector")
    assert selector["template"]["spec"]["arn"].endswith(
        ":role/${schema.spec.resourcePrefix}-cluster-mgmt-dynamodb"
    )


def test_ddb_template_passes_resource_prefix():
    template = open(os.path.join(DDB_TPL, "template.yaml")).read()
    assert "resource_prefix: ${{ steps['fetchSystem'].output.entity.spec.resource_prefix }}" in template
    skeleton = open(os.path.join(DDB_TPL, "skeleton", "manifests", "kro-dynamodb-table.yaml")).read()
    assert re.search(r"^  resourcePrefix: \$\{\{values\.resource_prefix\}\}$", skeleton, re.M)


def test_kubevela_amp_secret_key_follows_prefix():
    """The OAM amp-workspace-secrets ExternalSecret reads <prefix>/platform/amp."""
    paths = glob.glob(os.path.join(REPO, "platform", "oam", "definitions", "components", "*.cue"))
    paths += glob.glob(os.path.join(REPO, "gitops", "addons", "charts", "kubevela", "templates", "components", "*.yaml"))
    offenders = [os.path.relpath(p, REPO) for p in paths if '"peeks/platform/amp"' in open(p).read()]
    assert not offenders, f"literal peeks/platform/amp in: {offenders}"
    values = yaml.safe_load(open(os.path.join(REPO, "gitops", "addons", "charts", "kubevela", "values.yaml")))
    assert values["global"]["resourcePrefix"] == "peeks"
    registry = yaml.safe_load(open(os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")))
    assert "resource_prefix" in registry["kubevela"]["valuesObject"]["global"]["resourcePrefix"]
