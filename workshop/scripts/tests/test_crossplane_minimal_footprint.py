"""Crossplane minimal footprint: what the crossplane-base chart renders on a hub and on a spoke,
and the requests it asks for.

Two things are pinned here.

1. Which providers and functions run where. On clusters labelled provider=kro-ack the registry
   (addons/registry/platform.yaml, crossplane-base) sets minimalFootprint, and its flags
   `enabled: false` (everywhere) and `spokeEnabled: false` (spokes only) turn off the providers
   that own no managed resource on the measured hub and spokes. Everywhere else
   (minimalFootprint absent or false) the flags are ignored: hub and spoke render every provider
   and function the registry lists, as before the flags existed, so the Crossplane compositions
   of this repo find the functions and providers they reference. Flags must be reversible.
2. What those pods request, on every install. Memory requests sit above the measured p95
   (providers 304-367Mi) and below the provider GOMEMLIMIT; the core crossplane pod asks for
   more on the hub than on a spoke. CPU requests are the chosen values, stated in values.yaml.

The render tests need `helm` and skip without it; they render the chart with the registry's own
valuesObject (aws values replaced by placeholders), with clusterRole hub or spoke and
minimalFootprint true or unset.

Run:  python -m pytest workshop/scripts/tests/test_crossplane_minimal_footprint.py -q
"""
import copy
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "gitops", "addons", "charts", "crossplane-base")
REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "platform.yaml")
SECURITY_REGISTRY = os.path.join(REPO, "gitops", "addons", "registry", "security.yaml")
COMPOSITION_CHARTS = [os.path.join(REPO, "gitops", "abstractions", "crossplane", d)
                      for d in ("aws-resources", "platform-cluster", "pod-identity")]
CORE_VALUES = os.path.join(REPO, "gitops", "addons", "configs", "crossplane", "values.yaml")

HUB_OFF = {"providers": {"dynamodb", "kubernetes"}, "functions": {"celFilter"}}
SPOKE_OFF = {"providers": {"rds", "kubernetes", "amp", "ec2", "grafana"},
             "functions": {"celFilter"}}
PROVIDER_PKG = {"family": "upbound-provider-family-aws", "iam": "provider-aws-iam", "ec2": "provider-aws-ec2",
                "eks": "provider-aws-eks", "rds": "provider-aws-rds", "dynamodb": "provider-aws-dynamodb",
                "amp": "provider-aws-amp", "grafana": "provider-aws-grafana", "kubernetes": "provider-kubernetes"}
FUNCTION_PKG = {"patchAndTransform": "function-patch-and-transform",
                "environmentConfigs": "function-environment-configs", "celFilter": "function-cel-filter"}

needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def mi(q):
    q = str(q)
    assert q[-2:] in ("Mi", "Gi"), f"unexpected memory unit {q}"
    return int(q[:-2]) * (1024 if q.endswith("Gi") else 1)


# The spokeEnabled of amp, ec2 and grafana: the cluster's enable_observability_aws label.
OBS_FLAG = '{{ eq (index .metadata.labels "enable_observability_aws" | default "") "true" }}'
OBS_KEYS = {"amp", "ec2", "grafana"}


def registry_values(minimal=False, observability=False):
    """The registry's valuesObject; minimal=True is what a provider=kro-ack cluster gets,
    observability=True what a cluster labelled enable_observability_aws=true gets."""
    v = copy.deepcopy(load(REGISTRY)["crossplane-base"]["valuesObject"])
    v["aws"] = {"region": "us-west-2", "clusterName": "c", "accountId": "111111111111"}
    # go templates of the cluster secret; the tests set the role and the footprint themselves
    v.pop("clusterRole")
    v.pop("minimalFootprint")
    if minimal:
        v["minimalFootprint"] = "true"  # a templated value arrives as a string
    for sec in ("providers", "functions"):
        for p in v[sec].values():
            for flag in ("enabled", "spokeEnabled"):
                if isinstance(p.get(flag), str):
                    assert p[flag] == OBS_FLAG, f"unexpected templated flag {p[flag]}"
                    p[flag] = "true" if observability else "false"  # what the template fills in
    return v


def render(tmp_path, values, role=None, name="v"):
    values = copy.deepcopy(values)
    if role:
        values["clusterRole"] = role
    f = tmp_path / f"{name}.yaml"
    f.write_text(yaml.safe_dump(values))
    out = subprocess.run(["helm", "template", "cb", CHART, "-f", str(f)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def names(docs, kind):
    return {d["metadata"]["name"] for d in docs if d["kind"] == kind}


def drc_container(docs, name):
    d = next(d for d in docs if d["kind"] == "DeploymentRuntimeConfig" and d["metadata"]["name"] == name)
    return d["spec"]["deploymentTemplate"]["spec"]["template"]["spec"]["containers"][0]


def strip_flags(values):
    values = copy.deepcopy(values)
    for sec in ("providers", "functions"):
        for v in values[sec].values():
            v.pop("enabled", None)
            v.pop("spokeEnabled", None)
    return values


def pkg_names(keys, table):
    return {table[k] for k in keys}


# ---- the flags in the registry -------------------------------------------------------------

def test_registry_flags_are_the_measured_set():
    v = load(REGISTRY)["crossplane-base"]["valuesObject"]
    for sec, key in (("providers", "providers"), ("functions", "functions")):
        everywhere = {k for k, p in v[sec].items() if p.get("enabled") is False}
        # OBS_FLAG is "false" on a spoke without observability-aws, the measured case
        spokes = {k for k, p in v[sec].items() if p.get("spokeEnabled", p.get("enabled")) in (False, OBS_FLAG)}
        assert everywhere == HUB_OFF[key], f"{sec} off on the hub: {everywhere}"
        assert spokes == SPOKE_OFF[key], f"{sec} off on the spokes: {spokes}"
    assert "fleet_member" in v["clusterRole"] and "control-plane" in v["clusterRole"]
    obs = {k for k, p in v["providers"].items() if p.get("spokeEnabled") == OBS_FLAG}
    assert obs == OBS_KEYS, f"providers following enable_observability_aws on spokes: {obs}"


@needs_helm
@pytest.mark.parametrize("label,filled", [("true", "true"), ("false", "false"), (None, "false")])
def test_observability_flag_fills_from_the_spoke_label(tmp_path, label, filled):
    labels = {"fleet_member": "workload", "provider": "kro-ack"}
    if label is not None:
        labels["enable_observability_aws"] = label
    assert fill_go_template(tmp_path, OBS_FLAG, labels) == filled


@needs_helm
def test_kro_ack_hub_renders_only_what_the_hub_uses(tmp_path):
    docs = render(tmp_path, registry_values(minimal=True), "hub")
    on_p = set(PROVIDER_PKG) - HUB_OFF["providers"]
    on_f = set(FUNCTION_PKG) - HUB_OFF["functions"]
    assert names(docs, "Provider") == pkg_names(on_p, PROVIDER_PKG)
    assert names(docs, "Function") == pkg_names(on_f, FUNCTION_PKG)
    assert names(docs, "PodIdentityAssociation") == {"ec2-provider-pod-identity", "rds-provider-pod-identity",
                                                      "amp-provider-pod-identity",
                                                      "grafana-provider-pod-identity"}
    assert "function-drc" in names(docs, "DeploymentRuntimeConfig")


@needs_helm
def test_kro_ack_spoke_renders_only_iam_eks_dynamodb_and_family(tmp_path):
    docs = render(tmp_path, registry_values(minimal=True), "spoke")
    assert names(docs, "Provider") == {"upbound-provider-family-aws", "provider-aws-iam", "provider-aws-eks",
                                       "provider-aws-dynamodb"}
    # the two functions of xpodidentities (aws-service-identity trait) stay on
    assert names(docs, "Function") == {"function-patch-and-transform", "function-environment-configs"}
    # No runtime config, service account, identity or role is left behind for a disabled provider
    assert names(docs, "DeploymentRuntimeConfig") == {"iam-drc", "eks-drc", "dynamodb-drc", "function-drc"}
    assert names(docs, "PodIdentityAssociation") == {"dynamodb-provider-pod-identity"}
    assert names(docs, "ServiceAccount") >= {"provider-aws-iam", "provider-aws-eks", "provider-aws-dynamodb"}
    assert not {"provider-aws-ec2", "provider-aws-amp", "provider-aws-grafana", "provider-aws-rds",
                "provider-kubernetes"} & names(docs, "ServiceAccount")


@needs_helm
def test_removing_the_flags_brings_every_provider_back_on_hub_and_spoke(tmp_path):
    base = strip_flags(registry_values(minimal=True))
    for role in ("hub", "spoke"):
        docs = render(tmp_path, base, role, name=role)
        assert names(docs, "Provider") == set(PROVIDER_PKG.values()), role
        assert names(docs, "Function") == set(FUNCTION_PKG.values()), role
        assert {"rds-provider-pod-identity", "dynamodb-provider-pod-identity"} <= names(docs, "PodIdentityAssociation")


@needs_helm
def test_flag_true_renders_the_same_as_no_flag(tmp_path):
    base = strip_flags(registry_values(minimal=True))
    on = copy.deepcopy(base)
    for sec in ("providers", "functions"):
        for v in on[sec].values():
            v["enabled"] = True
            v["spokeEnabled"] = True
    for role in ("hub", "spoke"):
        assert render(tmp_path, base, role, "a") == render(tmp_path, on, role, "b")


@needs_helm
def test_spoke_flag_only_applies_on_a_spoke_and_a_string_false_is_off(tmp_path):
    v = strip_flags(registry_values(minimal=True))
    v["providers"]["rds"]["spokeEnabled"] = "false"  # a templated value arrives as a string
    assert "provider-aws-rds" in names(render(tmp_path, v, "hub", "h"), "Provider")
    assert "provider-aws-rds" not in names(render(tmp_path, v, "spoke", "s"), "Provider")
    v["providers"]["rds"].pop("spokeEnabled")
    v["providers"]["rds"]["enabled"] = "false"
    assert "provider-aws-rds" not in names(render(tmp_path, v, "hub", "h2"), "Provider")


@needs_helm
def test_no_role_means_hub(tmp_path):
    """A render with no clusterRole must behave as a hub."""
    v = registry_values(minimal=True)
    assert render(tmp_path, v, None, "n") == render(tmp_path, v, "hub", "h")


# ---- the kro-ack gate ----------------------------------------------------------------------

# What the registry rendered on every cluster before the flags existed (commit cb95ebc38):
# every provider and function it lists.
FULL_PROVIDERS = set(PROVIDER_PKG.values())
FULL_FUNCTIONS = set(FUNCTION_PKG.values())
# Managed-resource API group -> crossplane-base provider key.
GROUP_PROVIDER = {"iam.aws.upbound.io": "iam", "ec2.aws.upbound.io": "ec2", "eks.aws.upbound.io": "eks",
                  "rds.aws.upbound.io": "rds", "dynamodb.aws.upbound.io": "dynamodb",
                  "s3.aws.upbound.io": "s3", "amp.aws.upbound.io": "amp",
                  "grafana.aws.upbound.io": "grafana", "kubernetes.crossplane.io": "kubernetes"}
# Groups served by Crossplane core or by a function, not by a provider.
CORE_GROUPS = {"protection.crossplane.io", "apiextensions.crossplane.io"}


def regex_template(expr):
    m = re.fullmatch(r"\{\{ ?if (.+?) ?\}\}(\w+)\{\{ ?else ?\}\}(\w+)\{\{ ?end ?\}\}", expr.strip())
    assert m, f"not an if/else template: {expr}"
    return m.groups()


def test_minimal_footprint_is_set_from_the_kro_ack_provider_label():
    v = load(REGISTRY)["crossplane-base"]["valuesObject"]
    cond, then, other = regex_template(v["minimalFootprint"])
    assert (then, other) == ("true", "false")
    # the same test as identityBackend, which already routes kro-ack hubs to ACK
    sec = load(SECURITY_REGISTRY)
    backend = next(e["valuesObject"]["clientProvisioner"]["identityBackend"] for e in sec.values()
                   if isinstance(e, dict) and "identityBackend" in str(e.get("valuesObject", {})))
    ref_cond, ref_then, _ = regex_template(backend)
    assert ref_then == "ack"
    assert cond == ref_cond == 'eq (index .metadata.labels "provider" | default "") "kro-ack"'


def test_chart_default_is_not_minimal():
    assert load(os.path.join(CHART, "values.yaml"))["minimalFootprint"] is False


@needs_helm
@pytest.mark.parametrize("footprint", [None, "false", False])
def test_without_minimal_footprint_hub_and_spoke_render_everything(tmp_path, footprint):
    """kind-crossplane, terraform and bring-your-own clusters: the flags are ignored."""
    v = registry_values()
    if footprint is not None:
        v["minimalFootprint"] = footprint
    for role in ("hub", "spoke"):
        docs = render(tmp_path, v, role, name=role)
        assert names(docs, "Provider") == FULL_PROVIDERS, role
        assert names(docs, "Function") == FULL_FUNCTIONS, role
        # the flags change nothing at all: same render as with no flag in the registry
        assert docs == render(tmp_path, strip_flags(v), role, name=f"{role}-noflags"), role


def composition_dependencies():
    """(composition, functions, provider keys) for every Composition the crossplane charts render."""
    out = []
    for chart in COMPOSITION_CHARTS:
        res = subprocess.run(["helm", "template", "x", chart], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        for d in yaml.safe_load_all(res.stdout):
            if not d or d.get("kind") != "Composition":
                continue
            steps = d["spec"].get("pipeline", [])
            fns = {s["functionRef"]["name"] for s in steps}
            groups = set(re.findall(r"apiVersion: ([a-z0-9.-]+)/", yaml.safe_dump(steps)))
            groups -= CORE_GROUPS
            groups = {g for g in groups if not g.endswith(".fn.crossplane.io")}
            unknown = groups - set(GROUP_PROVIDER)
            assert not unknown, f"{d['metadata']['name']}: no provider mapped for {unknown}"
            name = d["metadata"]["name"].split(".")[0]  # xpodidentities.aws.platform.gitops.io
            out.append((name, fns, {GROUP_PROVIDER[g] for g in groups}))
    return out


@needs_helm
def test_crossplane_compositions_find_their_functions_and_providers(tmp_path):
    deps = composition_dependencies()
    assert {"xpodidentities", "xplatformclusters"} <= {n for n, _, _ in deps}
    listed = set(load(REGISTRY)["crossplane-base"]["valuesObject"]["providers"])
    for role in ("hub", "spoke"):
        docs = render(tmp_path, registry_values(), role, name=role)
        fns, provs = names(docs, "Function"), names(docs, "Provider")
        for name, need_fns, need_provs in deps:
            assert need_fns <= fns, f"{role}: {name} calls {need_fns - fns}, not rendered"
            # s3 is not listed in the registry at all (no version, same as before the flags):
            # only the providers the registry lists are checked
            for key in need_provs & listed:
                assert PROVIDER_PKG[key] in provs, f"{role}: {name} needs {PROVIDER_PKG[key]}, not rendered"


KUBEVELA_CHART = os.path.join(REPO, "gitops", "addons", "charts", "kubevela")
needs_vela = pytest.mark.skipif(shutil.which("vela") is None, reason="vela not installed")

# A Deployment component, so the trait (appliesToWorkloads deployments.apps) renders offline
# without the chart's autodetect ComponentDefinitions.
PROBE_COMPONENT = """
apiVersion: core.oam.dev/v1beta1
kind: ComponentDefinition
metadata: {name: probe-deploy}
spec:
  workload:
    definition: {apiVersion: apps/v1, kind: Deployment}
  schematic:
    cue:
      template: |
        output: {
          apiVersion: "apps/v1"
          kind: "Deployment"
          metadata: name: context.name
          spec: {
            selector: matchLabels: app: context.name
            template: {
              metadata: labels: app: context.name
              spec: containers: [{name: context.name, image: "nginx"}]
            }
          }
        }
        parameter: {}
"""
PROBE_APP = """
apiVersion: core.oam.dev/v1beta1
kind: Application
metadata: {name: probe, namespace: team-x}
spec:
  components:
    - name: web
      type: probe-deploy
      traits:
        - type: aws-service-identity
"""


def trait_claims(tmp_path):
    """(apiVersion, kind) of the claims the aws-service-identity trait emits, from vela dry-run."""
    chart = tmp_path / "kubevela"
    shutil.copytree(KUBEVELA_CHART, chart)
    meta = load(chart / "Chart.yaml")
    meta.pop("dependencies", None)  # only the definitions are needed, not the vela-core subchart
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta))
    res = subprocess.run(["helm", "template", "kv", str(chart), "--set", "global.clusterName=c",
                          "--set", "global.awsRegion=us-west-2"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    defs = tmp_path / "defs"
    defs.mkdir()
    trait = next(d for d in yaml.safe_load_all(res.stdout)
                 if d and d["kind"] == "TraitDefinition" and d["metadata"]["name"] == "aws-service-identity")
    (defs / "trait.yaml").write_text(yaml.safe_dump(trait))  # vela reads one definition per file
    (defs / "probe.yaml").write_text(PROBE_COMPONENT)
    app = tmp_path / "app.yaml"
    app.write_text(PROBE_APP)
    res = subprocess.run(["vela", "dry-run", "--offline", "-d", str(defs), "-f", str(app)],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    out = res.stdout[res.stdout.index("---"):] if "---" in res.stdout else res.stdout
    docs = [d for d in yaml.safe_load_all(out) if isinstance(d, dict) and "kind" in d]
    return {(d["apiVersion"], d["kind"]) for d in docs if d["kind"] not in
            ("Deployment", "Role", "RoleBinding", "Policy", "RolePolicyAttachment")}


def claim_compositions():
    """claim (apiVersion, kind) -> functions of the Composition serving it, from the XRDs."""
    xrds, comps = {}, {}
    for chart in COMPOSITION_CHARTS:
        res = subprocess.run(["helm", "template", "x", chart], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        for d in yaml.safe_load_all(res.stdout):
            if not d:
                continue
            if d["kind"] == "CompositeResourceDefinition" and d["spec"].get("claimNames"):
                for v in d["spec"]["versions"]:
                    xrds[(f'{d["spec"]["group"]}/{v["name"]}', d["spec"]["claimNames"]["kind"])] = \
                        (f'{d["spec"]["group"]}/{v["name"]}', d["spec"]["names"]["kind"])
            elif d["kind"] == "Composition":
                ref = d["spec"]["compositeTypeRef"]
                comps[(ref["apiVersion"], ref["kind"])] = {s["functionRef"]["name"]
                                                           for s in d["spec"].get("pipeline", [])}
    return {claim: comps[xr] for claim, xr in xrds.items() if xr in comps}


@needs_helm
@needs_vela
@pytest.mark.parametrize("minimal", [False, True])
@pytest.mark.parametrize("role", ["hub", "spoke"])
def test_aws_service_identity_claim_finds_its_functions_on_every_provider(tmp_path, minimal, role):
    """The trait's PodIdentity claim is served only by the Crossplane composition xpodidentities,
    on kro-ack too (kro's podidentity.kro.run is another group): the functions it calls must be
    rendered on hubs and spokes whatever the provider."""
    claims = trait_claims(tmp_path)
    assert ("platform.gitops.io/v1alpha1", "PodIdentity") in claims, claims
    served = claim_compositions()
    fns = names(render(tmp_path, registry_values(minimal=minimal), role), "Function")
    for claim in claims:
        assert claim in served, f"no Crossplane composition serves {claim}"
        assert served[claim], claim
        assert served[claim] <= fns, f"{role} minimal={minimal}: {claim} needs {served[claim] - fns}"


KUBEVELA_DEFS = os.path.join(KUBEVELA_CHART, "templates")
WORKSHOP_KUBEVELA_APPS = os.path.join(REPO, "applications", "*", "deployment", "templates", "kubevela", "*.yaml")


def kubevela_definitions():
    """definition name -> raw text, for every ComponentDefinition and TraitDefinition."""
    out = {}
    for f in glob.glob(os.path.join(KUBEVELA_DEFS, "*", "*.yaml")):
        text = open(f).read()
        out[yaml.safe_load(text)["metadata"]["name"]] = text
    return out


@needs_helm
@pytest.mark.parametrize("minimal", [False, True])
def test_workshop_kubevela_apps_find_their_providers_on_a_spoke(tmp_path, minimal):
    """The workshop apps' KubeVela manifests run on spokes: every Crossplane provider their
    components and traits emit managed resources for must render there, kro-ack included."""
    defs = kubevela_definitions()
    provs = names(render(tmp_path, registry_values(minimal=minimal), "spoke"), "Provider")
    apps = glob.glob(WORKSHOP_KUBEVELA_APPS)
    assert any("rust" in a for a in apps)
    for app in apps:
        types = set()
        for d in yaml.safe_load_all(open(app)):
            for c in (d or {}).get("spec", {}).get("components", []):
                types.add(c["type"])
                types |= {t["type"] for t in c.get("traits", [])}
        for t in types:
            assert t in defs, f"{app}: no definition for {t}"
            for g in set(re.findall(r'"([a-z0-9.-]+\.aws\.upbound\.io)/v', defs[t])):
                assert PROVIDER_PKG[GROUP_PROVIDER[g]] in provs, \
                    f"minimal={minimal}: {os.path.relpath(app, REPO)} {t} needs {GROUP_PROVIDER[g]} on spokes"


BACKSTAGE_TEMPLATES = os.path.join(REPO, "platform", "backstage", "templates")
KRO_RGDS = os.path.join(REPO, "gitops", "addons", "charts", "kro", "resource-groups", "manifests")
UPBOUND_GROUP = re.compile(r"([a-z0-9-]+\.aws\.upbound\.io)/v")
VELA_TYPE = re.compile(r"^\s*(?:- )?type:\s*([a-z0-9-]+)\s*$", re.M)


def files_under(path):
    return [f for f in glob.glob(os.path.join(path, "**", "*"), recursive=True) if os.path.isfile(f)]


def hub_consumers():
    """consumer -> provider keys, for what a hub serves: every Backstage template the default
    catalog offers (its manifests and the KubeVela types they use are synced to the hub), and
    every kro RGD under resource-groups/manifests. kro-manifests-hub and kro-clusters-rgds-hub ship
    most of them; ray-service and amp-incident only reach the hub when their gates are on, and are
    checked as if they were."""
    defs = kubevela_definitions()
    catalog = load(os.path.join(BACKSTAGE_TEMPLATES, "catalog-info.yaml"))
    out = {}
    for target in catalog["spec"]["targets"]:
        tdir = os.path.dirname(os.path.normpath(os.path.join(BACKSTAGE_TEMPLATES, target)))
        if tdir == BACKSTAGE_TEMPLATES:
            continue  # platform-entities.yaml: entities, no manifests
        groups = set()
        for f in files_under(tdir):
            text = open(f).read()
            groups |= set(UPBOUND_GROUP.findall(text))
            if "core.oam.dev" in text:
                for t in set(VELA_TYPE.findall(text)) & set(defs):
                    groups |= set(re.findall(r'"([a-z0-9.-]+\.aws\.upbound\.io)/v', defs[t]))
        out[f"backstage {os.path.relpath(tdir, BACKSTAGE_TEMPLATES)}"] = groups
    for f in files_under(KRO_RGDS):
        out[f"rgd {os.path.relpath(f, KRO_RGDS)}"] = set(UPBOUND_GROUP.findall(open(f).read()))
    for name, groups in out.items():
        unknown = groups - set(GROUP_PROVIDER)
        assert not unknown, f"{name}: no provider mapped for {unknown}"
        out[name] = {GROUP_PROVIDER[g] for g in groups}
    return out


@needs_helm
@pytest.mark.parametrize("minimal", [False, True])
def test_hub_backstage_templates_and_rgds_find_their_providers(tmp_path, minimal):
    """What the default Backstage catalog offers lands on the hub (db-cluster-rds: rds
    SubnetGroup, Cluster, ClusterInstance), and so do the kro RGDs: every Crossplane provider
    they emit managed resources for must render on the hub, kro-ack included."""
    consumers = hub_consumers()
    assert "rds" in consumers["backstage rds-cluster"]
    provs = names(render(tmp_path, registry_values(minimal=minimal), "hub"), "Provider")
    # s3 is not listed in the registry at all (no version, same as before the flags): only the
    # providers the registry lists are checked
    listed = set(load(REGISTRY)["crossplane-base"]["valuesObject"]["providers"])
    for name, keys in consumers.items():
        for key in keys & listed:
            assert PROVIDER_PKG[key] in provs, f"minimal={minimal}: {name} needs {PROVIDER_PKG[key]} on the hub"


def fill_go_template(tmp_path, expr, labels, name="tpl"):
    """Fill an ApplicationSet goTemplate string for a cluster secret with these labels, through
    Helm's `tpl` (Helm's sprig set is the one ArgoCD's goTemplate uses)."""
    chart = tmp_path / f"{name}chart"
    (chart / "templates").mkdir(parents=True, exist_ok=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: tpl\nversion: 0.1.0\n")
    (chart / "templates" / "out.yaml").write_text(
        'out: {{ tpl .Values.tmpl (dict "metadata" (dict "labels" .Values.labels)) | quote }}\n')
    vals = tmp_path / f"{name}.json"
    vals.write_text(json.dumps({"tmpl": expr, "labels": labels}))
    out = subprocess.run(["helm", "template", "t", str(chart), "-f", str(vals)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return yaml.safe_load(out.stdout)["out"]


# Labels of a spoke cluster secret, by provider. kro spokes get provider=kro-ack from the
# EksclusterWithVpc RGD; kind-crossplane spokes and older or bring-your-own ones carry no
# provider label, or another value.
SPOKE_LABELS = {"kro-ack": {"fleet_member": "workload", "provider": "kro-ack"},
                "kro-ack-observability": {"fleet_member": "workload", "provider": "kro-ack",
                                          "enable_observability_aws": "true"},
                "crossplane": {"fleet_member": "workload", "provider": "crossplane"},
                "unlabeled": {"fleet_member": "workload"}}
GRAFANA_RGD = "grafana/amg-workspace-rgd.yaml"
OBSERVABILITY_CHART = os.path.join(REPO, "gitops", "addons", "charts", "observability-aws")


def spoke_values(spoke, footprint=None):
    """crossplane-base values for a spoke with SPOKE_LABELS[spoke]: minimalFootprint follows the
    provider=kro-ack label unless footprint overrides it (an overrides.yaml valuesObject)."""
    labels = SPOKE_LABELS[spoke]
    v = registry_values(minimal=labels.get("provider") == "kro-ack",
                        observability=labels.get("enable_observability_aws") == "true")
    if footprint is not None:
        v["minimalFootprint"] = footprint
    return v


def spoke_rgds(tmp_path, labels, name="tpl"):
    """RGD file -> provider keys, for every RGD the kro-manifests app ships to a spoke with these
    labels (the resource-groups/manifests tree minus its `exclude` globs, the go template filled
    for that spoke; dev, prod and every spoke built by the EksclusterWithVpc RGD set
    enable_kro_manifests)."""
    entry = load(REGISTRY)["kro-manifests"]
    excl = fill_go_template(tmp_path, entry["directory"]["exclude"], labels, name=name)
    assert excl.startswith("{") and excl.endswith("}") and "{{" not in excl, excl
    excl = excl.strip("{}").split(",")
    out = {}
    for f in files_under(KRO_RGDS):
        rel = os.path.relpath(f, KRO_RGDS)
        if any(fnmatch.fnmatch(rel, g) for g in excl):
            continue
        groups = set(UPBOUND_GROUP.findall(open(f).read()))
        unknown = groups - set(GROUP_PROVIDER)
        assert not unknown, f"rgd {rel}: no provider mapped for {unknown}"
        out[rel] = {GROUP_PROVIDER[g] for g in groups}
    return out


@needs_helm
@pytest.mark.parametrize("spoke,footprint", [(s, None) for s in SPOKE_LABELS]
                         + [("kro-ack", "false"), ("kro-ack-observability", "false")])
def test_spoke_rgds_find_their_providers(tmp_path, spoke, footprint):
    """An RGD whose graph references a kind that is not installed stays Ready=False and holds the
    app's sync waves (see the amp-incident exclusion in the registry): every Crossplane provider
    an RGD shipped to a spoke references must render on that spoke. minimalFootprint follows the
    same provider=kro-ack label as the exclude, or an override sets it to "false"."""
    rgds = spoke_rgds(tmp_path, SPOKE_LABELS[spoke])
    assert "eks/rg-eks-vpc.yaml" in rgds, sorted(rgds)  # the scan is not empty
    provs = names(render(tmp_path, spoke_values(spoke, footprint), "spoke"), "Provider")
    listed = set(load(REGISTRY)["crossplane-base"]["valuesObject"]["providers"])
    for rel, keys in rgds.items():
        for key in keys & listed:
            assert PROVIDER_PKG[key] in provs, f"{spoke}: rgd {rel} needs {PROVIDER_PKG[key]} on spokes"


@needs_helm
def test_spoke_rgd_exclusion_follows_the_provider_label(tmp_path):
    """observability-aws can emit GrafanaWorkspaceWithVpc on any spoke: the grafana RGD leaves only
    the kro-ack spokes without observability-aws, where its ec2 and grafana providers do not run.
    A kro-ack spoke with observability-aws, kind-crossplane and unlabeled spokes keep it, and
    every spoke gets the same RGDs apart from it."""
    shipped = {k: set(spoke_rgds(tmp_path, v, name=k)) for k, v in SPOKE_LABELS.items()}
    assert GRAFANA_RGD not in shipped["kro-ack"], sorted(shipped["kro-ack"])
    for keep in ("kro-ack-observability", "crossplane", "unlabeled"):
        assert GRAFANA_RGD in shipped[keep], (keep, sorted(shipped[keep]))
        assert shipped[keep] == shipped["unlabeled"], keep
    grafana = {r for r in shipped["unlabeled"] if r.startswith("grafana/")}
    assert shipped["kro-ack"] == shipped["unlabeled"] - grafana
    # the same label tests as minimalFootprint and the observability flag, which turn the ec2 and
    # grafana providers off
    v = load(REGISTRY)["crossplane-base"]["valuesObject"]
    cond = regex_template(v["minimalFootprint"])[0]
    obs = OBS_FLAG.strip("{} ").replace("eq ", "ne ", 1)
    assert load(REGISTRY)["kro-manifests"]["directory"]["exclude"].startswith(
        "{{ if and (" + cond + ") (" + obs + ") }}")


def observability_groups():
    """Provider keys of the *.aws.upbound.io groups the observability-aws chart emits, and whether
    it emits the kro kind GrafanaWorkspaceWithVpc."""
    text = "".join(open(f).read() for f in files_under(os.path.join(OBSERVABILITY_CHART, "templates")))
    groups = set(UPBOUND_GROUP.findall(text))
    return {GROUP_PROVIDER[g] for g in groups}, "kind: GrafanaWorkspaceWithVpc" in text


@needs_helm
@pytest.mark.parametrize("spoke,footprint", [("kro-ack-observability", None),
                                             ("kro-ack-observability", "false"),
                                             ("crossplane", None), ("unlabeled", None)])
def test_observability_on_a_spoke_finds_its_providers_and_rgd(tmp_path, spoke, footprint):
    """Where observability-aws runs on a spoke (enable_observability_aws=true), its managed
    resources find their providers and its GrafanaWorkspaceWithVpc finds the grafana RGD, also on
    a kro-ack spoke and with minimalFootprint overridden to "false" (nine providers)."""
    keys, emits_grafana = observability_groups()
    assert {"amp", "grafana", "iam"} <= keys and emits_grafana  # the scan found them
    labels = dict(SPOKE_LABELS[spoke], enable_observability_aws="true")
    provs = names(render(tmp_path, spoke_values(spoke, footprint), "spoke"), "Provider")
    for key in keys:
        assert PROVIDER_PKG[key] in provs, f"{spoke}: observability-aws needs {PROVIDER_PKG[key]}"
    if footprint == "false":
        assert provs == FULL_PROVIDERS, sorted(provs)
    rgds = spoke_rgds(tmp_path, labels, name=spoke)
    assert GRAFANA_RGD in rgds, sorted(rgds)
    rgd = load(os.path.join(KRO_RGDS, GRAFANA_RGD))
    assert rgd["spec"]["schema"]["kind"] == "GrafanaWorkspaceWithVpc"


# ---- requests ------------------------------------------------------------------------------

P95_PROVIDER_MI = {"amp": 304, "bedrockagentcore": 344, "dynamodb": 344, "ec2": 325, "eks": 311,
                   "grafana": 367, "iam": 354, "rds": 344, "family": 345}


@needs_helm
def test_provider_requests_cover_the_measured_p95_and_stay_under_gomemlimit(tmp_path):
    docs = render(tmp_path, registry_values(), "hub")
    for key in ("iam", "ec2", "eks", "amp", "grafana", "rds", "dynamodb"):
        c = drc_container(docs, f"{key}-drc")
        req = mi(c["resources"]["requests"]["memory"])
        lim = mi(c["resources"]["limits"]["memory"])
        gml = next(int(e["value"][:-3]) for e in c["env"] if e["name"] == "GOMEMLIMIT")
        assert req >= P95_PROVIDER_MI[key], f"{key}: request {req}Mi is below its measured p95"
        assert req < gml <= lim, f"{key}: need request {req} < GOMEMLIMIT {gml} <= limit {lim}"
        assert gml == lim * 9 // 10, f"{key}: GOMEMLIMIT is not 90% of the limit"
        assert c["resources"]["requests"]["cpu"] == "100m", key
    assert max(P95_PROVIDER_MI.values()) <= 384
    assert mi(drc_container(docs, "ec2-drc")["resources"]["limits"]["memory"]) == 640


@needs_helm
def test_template_defaults_equal_values_defaults(tmp_path):
    """provider-config.yaml repeats the defaults of providerResources; they must not drift."""
    v = registry_values()
    docs_values = render(tmp_path, v, "hub", "a")
    v["providerResources"] = None  # drop the values.yaml block: the template's own defaults apply
    docs_template = render(tmp_path, v, "hub", "b")
    for key in ("iam", "eks", "amp"):
        a, b = drc_container(docs_values, f"{key}-drc"), drc_container(docs_template, f"{key}-drc")
        assert a["resources"] == b["resources"], key
        assert a["env"] == b["env"], key


@needs_helm
def test_function_requests_are_unchanged(tmp_path):
    c = drc_container(render(tmp_path, registry_values(), "hub"), "function-drc")
    assert c["resources"]["requests"] == {"cpu": "10m", "memory": "32Mi"}
    assert "limits" not in c["resources"]


def test_core_requests_follow_the_measured_leader():
    v = load(CORE_VALUES)
    crossplane, rbac = v["resourcesCrossplane"], v["resourcesRBACManager"]
    # The values file is the spoke spec: spoke leader recommendation 550Mi
    assert mi(crossplane["requests"]["memory"]) == 640
    assert mi(crossplane["requests"]["memory"]) <= mi(crossplane["limits"]["memory"]) == 1024
    assert crossplane["requests"]["cpu"] == "100m"
    # rbac-manager p95 31Mi; its limits are not lowered (install-time use is unmeasured)
    assert mi(rbac["requests"]["memory"]) == 64
    assert rbac["requests"]["cpu"] == "50m"
    assert mi(rbac["limits"]["memory"]) == 512 and rbac["limits"]["cpu"] == "100m"


def test_core_hub_override_covers_the_hub_leader():
    """The registry raises the core pod on the hub only (fleet_member control-plane), and its
    spoke branch repeats the values file, so a spoke gets the values-file spec."""
    reg = load(REGISTRY)["crossplane"]["valuesObject"]["resourcesCrossplane"]
    core = load(CORE_VALUES)["resourcesCrossplane"]
    hub, spoke = {}, {}
    for kind in ("requests", "limits"):
        assert set(reg[kind]) == {"memory"}, f"only memory is overridden, not {set(reg[kind])}"
        cond, h, s_ = regex_template(reg[kind]["memory"])
        assert cond == 'eq (index .metadata.labels "fleet_member") "control-plane"'
        hub[kind], spoke[kind] = mi(h), mi(s_)
        assert spoke[kind] == mi(core[kind]["memory"]), kind
    # hub leader: 656Mi at rest, 712Mi at install; recommendation 1100Mi / 1800Mi
    assert hub["requests"] == 1100 and hub["requests"] >= 712
    assert hub["requests"] < hub["limits"] == 1800
