# Design: ACK or Crossplane backend per cluster provider

Status: **PROPOSAL**, for review. No code change in this document.

Related issues:

- [awslabs/open-agentic-platform#67](https://github.com/awslabs/open-agentic-platform/issues/67):
  migrate the OAP Crossplane flows to the kro/ACK managed capability.
- [#1393](https://github.com/aws-samples/appmod-blueprints/issues/1393): do not install
  Crossplane on kro-ack clusters once no addon needs it.

A companion design on the OAP side covers the OAP charts (identities in bifrost, langfuse,
otel-collector, agent-gateway, the AgentCore claims and the guardrails). Link to be added
once it is published. This document covers the appmod side: the backend rule, the provider
label, the KubeVela traits and components, the Backstage templates, RDS, and #1393.

Legend: **measured** = read in the code on `main`, in an ACK CRD, or on a test cluster;
**inferred** = deduction; **to verify** = must be checked before the code is written.

## 1. Summary

1. **Crossplane is the default backend only on the `kind-crossplane` provider.** That
   provider keeps every Crossplane feature it has today, unchanged.
2. **On every other provider (`kind-kro-ack`, `terraform`, `byoc`) the backend is ACK
   wherever ACK covers the resource.** Crossplane stays only for the real ACK gaps
   (section 3), and only when the feature that needs it is enabled.
3. The choice is one value, `awsBackend: ack|crossplane` (OAP) and `identityBackend`
   (appmod, already present), computed from the `provider` label of the cluster secret
   (section 4). A missing label means `crossplane`, so every existing install renders
   exactly as on `main`.
4. Today only `kind-kro-ack` writes a `provider` label. A small first PR (appmod-0) makes
   every provider write its own name. `terraform` and `byoc` switch to ACK only once their
   ACK prerequisites exist (section 5).
5. On a kro-ack spoke, the expected gain is the whole `crossplane-system` stack: about
   600m CPU and 2.5 GiB memory of declared requests, about 2.7 GiB recommended (one test
   install, idle). The hub keeps Crossplane in this batch (section 12).

## 2. Rule

- `awsBackend=crossplane` when the cluster secret has `provider=kind-crossplane`, **or no
  `provider` label at all**. The second case is the safety net: every non-kro-ack install
  is in it today and must keep rendering as on `main` until its provider writes a label.
- `awsBackend=ack` on `provider=kro-ack`, `provider=terraform` and `provider=byoc`.
- On the ACK path, Crossplane is used only for the real gaps of section 3.
- **No feature is removed from `kind-crossplane`.** Kept as is on that provider: AgentCore
  Browser, CodeInterpreter and Memory claims, Bedrock Guardrails through
  `provider-aws-bedrock`, the `*.aws.upbound.io` identities of the OAP charts, the
  `XPodIdentity` composition and its functions, the KubeVela traits `aws-service-identity`
  and `component-policy`, the Crossplane KubeVela components (`dynamodb-table`,
  `rds-cluster`, `rds-cluster-mysql`, `s3-bucket`, `service-account`), and the Crossplane
  Backstage templates.
- ACK code is added **next to** the Crossplane code, behind the condition. Nothing on the
  Crossplane path is moved or renamed. Both branches are maintained; neither is temporary.

## 3. Real ACK gaps

Checked against the ACK resources exposed by the EKS managed capability (66 API groups on
a test cluster) and against the latest upstream controller releases (measured).

| Gap | Evidence | Handling off `kind-crossplane` |
|---|---|---|
| Bedrock `Guardrail`, `GuardrailVersion` | `bedrock.services.k8s.aws` has only `InferenceProfile` (capability and `bedrock-controller` v1.8.0) | OAP side: an idempotent Job that calls the Bedrock API (companion design). If that is not accepted, `provider-aws-bedrock` stays installed for this use only |
| AgentCore `OAuth2CredentialProvider`, `TokenVaultCMK` | absent from the 15 `bedrockagentcorecontrol` kinds (capability and `bedrockagentcorecontrol-controller` v1.22.0) | not rendered by OAP today, so nothing to install; documented as Crossplane-only |
| Amazon Managed Grafana workspace | no ACK `grafana` API group | `gitops/addons/charts/kro/resource-groups/manifests/grafana/amg-workspace-rgd.yaml` and the AMG part of `observability-aws` stay Crossplane where enabled; the RGD is excluded from kro-ack spokes (appmod-2b) |

Not gaps (ACK covers them, measured): RDS (section 7), DynamoDB (`dynamodb-ack` component),
S3 (`s3-bucket-ack` component, `s3-bucket-ack-kro` and `s3-bucket-ack-kubevela` templates),
AMP rule groups (`prometheusservice.services.k8s.aws`), AgentCore memory strategies (the
`spec.memoryStrategies[]` field of `Memory`), IAM roles and policies, Pod Identity
associations.

## 4. The `awsBackend` expression

```yaml
# crossplane only on kind-crossplane, or when no provider label is set (an install whose
# provider does not write one yet); ack on every other provider.
awsBackend: '{{$p := index .metadata.labels "provider" | default ""}}{{if or (eq $p "") (eq $p "kind-crossplane")}}crossplane{{else}}ack{{end}}'
```

- `index` instead of field access, because ApplicationSets that render under
  `missingkey=error` fail on a missing label.
- appmod already has the same switch with a narrower test:
  `identityBackend` in `gitops/addons/registry/security.yaml:59` returns `ack` only for
  `kro-ack`. It takes the new expression in the PR that makes it reachable for `terraform`
  and `byoc` (after their prerequisites), not before.
- The KubeVela entry of `gitops/addons/registry/platform.yaml` passes the same value to the
  traits and components (section 8).
- OAP computes `awsBackend` in its own registry from the same cluster-secret label; appmod
  does not need to push a value to OAP.
- **To verify:** render the expression offline (Go template + sprig, as the ApplicationSet
  controller does) for the five label values before the PR.

## 5. Provider prerequisites

### 5.1 How each provider labels its cluster today (measured on `main`)

The `provider` label comes from the `addons` field of the `<cluster>/config` secret, turned
into labels by the fleet-secret ExternalSecret.

| Provider | `provider` label today | Where |
|---|---|---|
| kind-kro-ack | `kro-ack` | `cluster-providers/kind-kro-ack/Taskfile.yaml:1752`; relayed to kro spokes by `gitops/bootstrap/clusters-kro.yaml:106` |
| kind-crossplane | none (`addons ''`) | `cluster-providers/kind-crossplane/Taskfile.yaml:1792` |
| terraform | none (`addons = ""`) | `cluster-providers/terraform/secrets-manager.tf:36` |
| byoc | none (`addons ''`) | `cluster-providers/byoc/Taskfile.yaml:71` |
| Crossplane-composed spokes | none | cluster secret rendered by `gitops/bootstrap/fleet-secrets.yaml` from the member file labels |

So `kind-crossplane` is not distinguishable from `terraform` or `byoc` today.

### 5.2 appmod-0: write the provider label

Each provider writes `provider: <name>` in `addons` (hub seed and `<cluster>/config`):
`kind-crossplane`, `terraform`, `byoc`. No current selector changes: every existing
`provider` selector compares to `kro-ack` (`gitops/addons/registry/core.yaml:120` NotIn,
`:229` In, `gitops/addons/registry/platform.yaml:902` In, the CEL condition at
`gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml:1765`).

### 5.3 What `terraform` and `byoc` need before `awsBackend=ack`

| Provider | ACK available today | Prerequisite |
|---|---|---|
| kind-kro-ack | yes, managed ACK capability on hub and spokes | none |
| kind-crossplane | managed capabilities exist on the hub, but the backend stays Crossplane by decision | label only (5.2) |
| terraform | **no**: only the `ARGOCD` capability is created (`cluster-providers/terraform/argocd-capability.tf:6`); `cluster-providers/terraform/helm.tf` installs Crossplane and its providers | create the `ACK` capability (and `KRO` if the AgentCore RGDs are used) with its role, the `cluster-mgmt-*` roles and the IAMRoleSelectors, as `kind-kro-ack` does |
| byoc | **unknown**: the cluster and Argo CD are supplied by the user (`cluster-providers/byoc/README.md`) | document that the cluster needs the ACK (and KRO) capability or the needed ACK controllers with their roles and selectors; `task install` checks the required CRDs and refuses `awsBackend=ack` when they are missing |

The self-managed ACK controllers already in the registry
(`gitops/addons/registry/platform.yaml`, opt-in `enable_ack_<svc>` for `iam`, `eks`, `ec2`,
`ecr`, `s3`, `dynamodb`, `efs`) do not cover `bedrockagentcorecontrol`,
`prometheusservice` or `rds`. Without a managed capability, `terraform` and `byoc` would
not have AgentCore on ACK.

`pod_identities` and `ack_pod_identities` in `gitops/addons/registry/core.yaml` stay keyed
on `kro-ack`. Aligning them with the new rule for `terraform` and `byoc` is a separate
change, made together with those prerequisites.

### 5.4 Crossplane-composed spokes

Spokes created by the `PlatformCluster` composition have no `provider` label and
`capabilities.ack.enabled: false` by default
(`gitops/abstractions/crossplane/platform-cluster/templates/xrd.yaml`). They stay on
`crossplane` through the safety net. Moving them to ACK needs both: relay the hub's
`provider` label in `gitops/bootstrap/fleet-secrets.yaml`, and enable `capabilities.ack` on
the claim. Out of scope here.

## 6. What is still Crossplane on a kro-ack cluster (appmod side)

| Object | Path | Fate on the ACK path |
|---|---|---|
| Crossplane provider identities | `gitops/addons/charts/crossplane-base/templates/iam.yaml` | removed with Crossplane (#1393) |
| `aws-service-identity` trait: `XPodIdentity` claim, `RolePolicyAttachment` | `gitops/addons/charts/kubevela/templates/traits/aws-service-identity.yaml`, composition `gitops/abstractions/crossplane/pod-identity/templates/composition.yaml` | ACK `Role` (with `policyRefs`) and `PodIdentityAssociation` emitted by the trait (section 8) |
| `component-policy` trait: `iam.aws.upbound.io` `Policy` | `gitops/addons/charts/kubevela/templates/traits/component-policy.yaml` | ACK `Policy` |
| `service-account` component (DEPRECATED) | `gitops/addons/charts/kubevela/templates/components/service-account.yaml` | refused on the ACK path |
| `dynamodb-table`, `s3-bucket` components | `gitops/addons/charts/kubevela/templates/components/ddbtable-component.yaml`, `gitops/addons/charts/kubevela/templates/components/s3-bucket.yaml` | refused or hidden in favour of `dynamodb-ack`, `s3-bucket-ack` |
| `rds-cluster`, `rds-cluster-mysql` components | `gitops/addons/charts/kubevela/templates/components/rds-cluster.yaml`, `gitops/addons/charts/kubevela/templates/components/rds-cluster-mysql.yaml` | render an instance of the ACK RDS RGD (section 7) |
| Backstage `rds-cluster`, `s3-bucket` (OAM) templates | `platform/backstage/templates/rds-cluster/skeleton/manifests/rds-crossplane.yaml`, `platform/backstage/templates/s3-bucket/skeleton/manifests/oam-s3-bucket.yaml` | section 9 |
| Grafana workspace RGD shipped to spokes by `kro-manifests` | `gitops/addons/charts/kro/resource-groups/manifests/grafana/amg-workspace-rgd.yaml`; `kro-manifests` at `gitops/addons/registry/platform.yaml:220` excludes `amp-incident/**` but not `grafana/**` | real gap; excluded from kro-ack spokes after a live check (appmod-2b) |
| Crossplane provider bootstrap Pod Identity ("TEMPORARY BRIDGE") | `rg-eks.yaml:1749`, condition at `:1765` | removed only **after** Crossplane is gone from the cluster (#1393) |

Already ACK on kro-ack (measured): platform identities (`ack_pod_identities` in
`gitops/addons/registry/core.yaml`), kro spokes (`kro-clusters`), and the client
provisioner `identityBackend`.

## 7. RDS: wire the existing ACK RGD

RDS is not a coverage gap. appmod already ships an ACK path:

- RGD `rds-aurora-mysql-ack.kro.run`
  (`gitops/addons/charts/kro/resource-groups/manifests/rds/rds-aurora-mysql-ack-rgd.yaml`):
  kind `RelationalDatabase` that creates `rds.services.k8s.aws` `DBSubnetGroup`,
  `DBCluster`, `DBInstance` and an `ec2.services.k8s.aws` `SecurityGroup`.
- devlake uses it (`gitops/addons/charts/devlake/templates/rds-ack.yaml`), with its own
  IAMRoleSelectors (`gitops/addons/charts/devlake/templates/iam-role-selectors.yaml`).
  The hub cluster namespace has an `rds` selector in
  `gitops/addons/charts/multi-acct/templates/iam-role-selectors.yaml`.

Missing wiring, for the KubeVela components and the Backstage template to use it:

1. A CUE output `kro.run/v1alpha1` `RelationalDatabase` on `identityBackend=ack` in
   `rds-cluster` and `rds-cluster-mysql`, with the RGD fields (`databaseName`, `region`,
   `vpcId`, `privateSubnetIds`, `resourcePrefix`, …).
2. IAMRoleSelectors for `rds.services.k8s.aws` and `ec2.services.k8s.aws` in application
   namespaces. Today only the devlake namespace and the cluster namespace have one.
3. An `engine` parameter in the RGD, or a second RGD: the RGD fixes `engine: aurora-mysql`
   (`rds-aurora-mysql-ack-rgd.yaml:105`), while `rds-cluster` uses aurora-postgresql.
4. A Backstage skeleton that renders a `RelationalDatabase` instance (section 9).

To verify: the RGD has been exercised only through devlake, not in an application
namespace.

## 8. KubeVela traits

On `identityBackend=ack`, `aws-service-identity` emits, in the application namespace:

```yaml
apiVersion: iam.services.k8s.aws/v1alpha1
kind: Role
metadata:
  name: <roleName>             # same role name as today
  annotations:
    services.k8s.aws/adoption-policy: adopt-or-create
spec:
  name: <roleName>
  assumeRolePolicyDocument: '<pods.eks.amazonaws.com trust>'
  policyRefs:                  # replaces each RolePolicyAttachment
    - from: {name: <accessFor policy object name>}
---
apiVersion: eks.services.k8s.aws/v1alpha1
kind: PodIdentityAssociation
metadata:
  name: <component name>
  annotations:
    services.k8s.aws/adoption-policy: adopt-or-create
    services.k8s.aws/adoption-fields: '{"clusterName":"<cluster>","namespace":"<ns>","serviceAccount":"<sa>"}'
spec:
  clusterName: <cluster>
  namespace: <ns>
  serviceAccount: <sa>
  roleRef: {from: {name: <roleName>}}
```

- ACK has no attachment kind: the role carries its policies in `policyRefs`. The trait
  already knows all of them at render time (`accessFor`).
- `roleRef` needs the role in the same namespace (no cross-namespace references).
- The `wait-for-pod-identity` init container reads the `XPodIdentity` claim today; on ACK
  it reads the `ACK.ResourceSynced` condition of the association, and the reader Role gets
  the matching RBAC. This is the only behaviour change a workload can see (inferred).
- `component-policy` emits an `iam.services.k8s.aws` `Policy` instead of the upbound one.
- These CRs live in application namespaces, which no IAMRoleSelector covers today. appmod-2
  adds label-based selectors (hub through `multi-acct`, spokes through
  `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml` and on the spoke
  itself). A namespace must never be covered twice for the same API group (#813), so the
  label must exclude the `<cluster>` namespaces.

## 9. Backstage templates

| Template | `kind-crossplane` | ACK path |
|---|---|---|
| `s3-bucket` (OAM, Crossplane `Bucket`) | unchanged | hidden or redirected to `s3-bucket-ack-kro` / `s3-bucket-ack-kubevela` |
| `rds-cluster` (`rds.aws.upbound.io`) | unchanged | new skeleton that renders a `kro.run` `RelationalDatabase` (section 7) |
| `platform/backstage/customtemplates/ddb-table` | unchanged | already renders a `kro.run` resource; its `type: dynamodb-table` is the Backstage catalog type, not the OAM component |

Participant-launched templates fail silently when Crossplane is missing on the target, so
hiding them off `kind-crossplane` matters as much as adding the ACK twins.

## 10. #1393: stop installing Crossplane on kro-ack spokes

- `crossplane` and `crossplane-base` select only on `enable_crossplane In [true]`
  (`gitops/addons/registry/platform.yaml:4`, `:46`), with no `provider` term.
- For kro spokes the label is stamped by the EksCluster RGD (`rg-eks.yaml:164-165` schema,
  `:576-577` cluster secret). The switch therefore lives in the RGD or in the
  `kro-clusters` values, not in the environment overlays.
- Order on a kro-ack spoke: no `*.upbound.io` CR left (`kubectl get managed -A` empty),
  then stop stamping `enable_crossplane`, then remove the bridge Pod Identity
  (`rg-eks.yaml:1749`). Removing the bridge first would leave the still-installed
  providers without credentials.
- Crossplane is removed from a cluster only when no enabled feature on it needs a real gap
  (Guardrails without the Job, Grafana workspace).
- `kind-crossplane`, and any cluster without a `provider` label, keep
  `enable_crossplane: "true"` and all their providers. A render test pins this.
- Gate: the workshop path must pass on a kro-ack spoke without `crossplane-system`
  (section 11.3, step 6).

## 11. Non-regression contract and tests

### 11.1 Contract

1. With `provider=kind-crossplane` **and** with no `provider` label, the helm and CUE
   render of every touched chart and definition is byte-identical to `main`.
2. With `provider=kro-ack`, `terraform` and `byoc`, the render is the ACK render. Only the
   objects of the real gaps may stay upbound, and a test lists exactly which.
3. Every PR carries render tests of both backends for each chart it touches, with the five
   label values: `kind-crossplane`, absent, `kro-ack`, `terraform`, `byoc`.
4. Mutations that break one path must fail at least one test: inverted condition, upbound
   object removed, ACK object removed, AWS name changed, `terraform` or `byoc` sent back to
   Crossplane, `kind-crossplane` sent to ACK. The PR body lists the mutations tried.
5. The PR body states the tested scope per provider: `kind-kro-ack` and `kind-crossplane`
   live; `terraform` and `byoc` by render only until their prerequisites exist.

### 11.2 Tests per PR (appmod)

| PR | Tests |
|---|---|
| appmod-0 | every ApplicationSet that reads `provider` renders as on `main` for the five values; mutation: writing `kro-ack` on `kind-crossplane` fails |
| appmod-1 (traits) | CUE render of both backends; `crossplane` render identical to `main` (claim + `RolePolicyAttachment`); mutation: dropping `policyRefs` fails the test that compares with `accessFor`; dropping the claim on `crossplane` fails |
| appmod-1b (components, templates, RDS) | definitions and Backstage catalog rendered with the five values; `kind-crossplane` identical to `main`; mutation: RDS ACK output without a namespace selector fails; hiding a template on `kind-crossplane` too fails |
| appmod-2 (selectors, AgentCore management role) | no (namespace, API group) pair covered twice (#813); no new selector rendered on `kind-crossplane` |
| appmod-2b (Grafana RGD exclusion) | kro-ack spoke without `grafana/**`, hub and `kind-crossplane` unchanged; mutation: exclusion applied to the hub fails |
| appmod-3 (#1393) | registry and RGD rendered with and without `provider=kro-ack`; test that pins `enable_crossplane: "true"` on `kind-crossplane` and on a cluster without label; mutation: removing it on `kind-crossplane` fails |

### 11.3 Live test plan

Each batch is validated before merge on a **kind-kro-ack** test install and on a
**kind-crossplane** install, from the same build. `terraform` and `byoc`: render only until
their prerequisites exist, then one install of each.

0. kind-crossplane: rendered charts equal `main`; every touched Argo CD application
   `Synced/Healthy`; an OAM application with `agentcore-browser` and `agentcore-memory`
   starts and calls the service; with guardrails on, `Guardrail` and `GuardrailVersion`
   ready through `provider-aws-bedrock`; `enable_crossplane` present and
   `crossplane-system` complete.
1. kind-kro-ack: fresh install on the build carrying the batch, guardrails off then on.
2. Before the switch: inventory of `kubectl get managed -A`, AgentCore ids, role ARNs and
   Pod Identity associations on the hub and spokes.
3. After the switch: `ACK.Adopted` and `ACK.ResourceSynced` true, no `Create*` call in
   CloudTrail for the known names, same AgentCore ids, the OAM workload above works.
4. Guardrails on: the guardrail exists, agent-gateway reads its version, a blocked prompt
   returns the blocked message.
5. Rollback of one chart: revert, upbound resources `Synced/Ready`, no recreation.
6. Workshop path on a kro-ack spoke without Crossplane: the Rust module deployed by kro
   `AppmodService` (DynamoDB, IAM, Pod Identity through ACK), and the Java module KubeVela
   tab with `service-rollout` and `path-based-ingress` only. The one Crossplane-backed app
   template (Rust KubeVela with `aws-service-identity` and `dynamodb-table`) is not
   deployed by the workshop and must be refused cleanly on the ACK path.
7. appmod-2b: read the `amg-workspace` RGD and the `kro-manifests` application on a kro-ack
   spoke before the exclusion; after it, both healthy.
8. appmod-3: `crossplane-system` empty on a kro-ack spoke, bridge removed without error;
   `kubectl top` sampled for 25 minutes. Cross-check on step 0 that `enable_crossplane` is
   still there.
9. Teardown, then residue check: roles, Pod Identity associations, AgentCore resources.

## 12. Expected gains

| Scope | Today | After | Source |
|---|---|---|---|
| kro-ack spoke, `crossplane-system` declared requests | about 600m / 2.5 GiB | 0 | measured, one test install, idle |
| kro-ack spoke, recommended memory | about 2.7 GiB | 0 | measured, one test install, idle |
| kro-ack spoke, previous template (before the minimal Crossplane footprint) | about 16 pods, about 2.7 GiB recommended | 0 | measured, #1393 |
| kro-ack hub, OAP `bedrockagentcore` provider | about 100m / 320 MiB declared, about 750 MiB recommended | 0 | measured, one test install, idle |
| kro-ack hub, rest of `crossplane-system` | unchanged in this batch | unchanged | see below |
| `kind-crossplane` | unchanged | unchanged | rule |

Removing Crossplane from the kro-ack hub is a larger job, out of this batch. Besides the
objects above, the hub still uses Crossplane for `observability-aws`
(`gitops/addons/registry/observability.yaml`: AMP workspace, rules, scrapers, AMG role and
SAML), `karpenter` (controller and node identities, EKS addons), the `amp-incident` RGD and
devlake (partly: devlake also has the ACK RDS path).

## 13. PR split

Order:

| # | Repo | Content | Depends on |
|---|---|---|---|
| appmod-0 | appmod | every provider writes `provider: <name>` | none |
| OAP-1..3 | OAP | identities, OAM CUE and AgentCore on ACK behind `awsBackend` (companion design) | appmod-0 for the five-value tests |
| appmod-1 | appmod | `aws-service-identity` and `component-policy` on `identityBackend`; init container on the ACK condition; `service-account` refused on ACK | appmod-0 |
| appmod-1b | appmod | Crossplane KubeVela components and Backstage templates refused, hidden or redirected off `kind-crossplane`; RDS wiring (section 7) | appmod-1, appmod-2 for the selectors |
| appmod-2 | appmod | label-based IAMRoleSelectors (hub, spokes); `cluster-mgmt-bedrockagentcorecontrol` role created by kro/ACK | appmod-1 |
| appmod-2b | appmod | `grafana/**` excluded from `kro-manifests` on kro-ack spokes | live check |
| appmod-3 | appmod | #1393: no `enable_crossplane` on kro-ack spokes, then the bridge removal | all the above, workshop gate |
| later | appmod | `terraform` and `byoc` ACK prerequisites; `identityBackend` takes the section 4 expression | appmod-0 |

## 14. Risks

- **Label typo or new provider**: with the section 4 expression, any non-empty value other
  than `kind-crossplane` selects ACK. A provider that writes a wrong name, or a new
  provider without ACK, would switch to ACK. Mitigation: appmod-0 tests, and the open point
  below on an allowlist.
- **Silent non-reconciliation**: ACK CRs in a namespace without an IAMRoleSelector are
  created and never reconciled, with no error. Every new namespace kind needs its selector
  and a test.
- **Selector overlap** (#813): a label selector and a name selector on the same group for
  the same namespace loop forever.
- **Two controllers on one AWS resource** during the switch: the upbound objects go to
  `Observe` with `deletionPolicy: Orphan` before ACK adopts, and back the other way on
  rollback.
- **Duplicate AgentCore resources**: AgentCore resources are identified by id, not name;
  adoption without the id would create a second resource with the same name (to verify).
- **Backstage templates** break silently on a cluster without Crossplane; hiding them is
  part of the same PR as the ACK twins.
- **Removing the bridge too early** leaves the Crossplane providers without credentials.

## 15. Open points

1. Expression: keep `else ack`, or use an allowlist (`kro-ack`, `terraform`, `byoc`) and
   fall back to `crossplane` for anything else? The allowlist is safer for unknown values
   but needs an update for every new ACK-capable provider.
2. Offline render of the expression (Go template + sprig) for the five values.
3. Behaviour of the RDS RGD in an application namespace (only exercised through devlake).
4. Live state of the `amg-workspace` RGD and the `kro-manifests` application on a kro-ack
   spoke.
5. ACK capability or controllers on a `byoc` cluster, and the identity of the self-managed
   ACK controllers in the registry.
6. How to relay the `provider` label to Crossplane-composed spokes.
7. Trust of the `cluster-mgmt-*` roles towards the spoke capability role, for CRs
   reconciled on the spoke.
8. Exact IAM actions for the `cluster-mgmt-bedrockagentcorecontrol` role, from the Service
   Authorization Reference.
