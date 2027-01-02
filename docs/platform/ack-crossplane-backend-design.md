# Design: ACK or Crossplane backend per cluster provider

Status: **PROPOSAL**, for review. No code change in this document.

Related issues:

- [awslabs/open-agentic-platform#67](https://github.com/awslabs/open-agentic-platform/issues/67):
  migrate the OAP Crossplane flows to the kro/ACK managed capability.
- [#1393](https://github.com/aws-samples/appmod-blueprints/issues/1393): do not install
  Crossplane on kro-ack clusters once no addon needs it.

Related design: [#1348](https://github.com/aws-samples/appmod-blueprints/pull/1348)
(`docs/platform/crossplane-to-kro-ack-design.md`, open) designs the migration of the
`kind-kro-ack` provider from Crossplane to kro/ACK: per-batch flags, batches, fresh-install
switching and rollback, and the workshop overlays. This document does not replace it. It
sets the **per-provider rule**: which providers may take the ACK backend at all, and the
provider and capability labels it is computed from. On `kind-kro-ack`, the effective backend of a batch is
"this rule says ACK **and** the #1348 batch flag is set" (section 4); the migration detail
stays in that PR. Every backend switch below belongs to a #1348 batch and stays behind its
flag (section 13); appmod-0 is outside #1348 (section 5.2). The appmod components and
traits that emit AWS objects get an ACK version under #1348 L5, as a second definition set
with the same names and one shared parameter contract; a cluster installs one set
(section 8, as settled in the review of this design).

A companion design on the OAP side covers the OAP charts (identities in bifrost, langfuse,
otel-collector, agent-gateway, the AgentCore claims and the guardrails), with the same rule:
capability label **and** #1348 batch flag, fresh-install switching only.
Companion OAP design PR:
[awslabs/open-agentic-platform#227](https://github.com/awslabs/open-agentic-platform/pull/227).
This document covers the appmod side: the
backend rule, the provider label, the KubeVela traits and components, the Backstage
templates, RDS, and #1393.

Legend: **measured** = read in the code on `main`, in an ACK CRD, or on a test cluster;
**inferred** = deduction; **to verify** = must be checked before the code is written.

## 1. Summary

1. **Crossplane is the default backend only on the `kind-crossplane` provider.** That
   provider keeps every Crossplane feature it has today, unchanged.
2. **On a provider that has the ACK controllers (`kind-kro-ack` today) the backend is ACK
   wherever ACK covers the resource**, batch by batch as each #1348 flag is set. Crossplane
   stays only for the real ACK gaps (section 3), and only when the feature that needs it
   is enabled.
3. `terraform` and `byoc` follow the same rule once their ACK prerequisites exist. Until
   then they render Crossplane: without an ACK controller, ACK covers nothing on them.
4. The choice is one value per batch, `awsBackend: ack|crossplane`, computed in the
   registry entry from the capability label `capability_ack: "true"` of the cluster
   secret, which only a provider that has the ACK controllers writes (`kind-kro-ack`
   today, section 5.2), **and** the #1348 flag of the batch (section 4). No capability
   label, or an unset flag, means `crossplane`; a `provider` label outside the known values
   stops the render of the cluster's backend values with an explicit error (section 4.2).
   The backend values therefore render as on `main` on every existing install and on every
   new `kind-kro-ack` install until its batch flag is set; appmod-0 changes one label value
   on some kro spokes and adds the capability label, which no consumer on `main` reads
   (section 5.2). Keycloak's existing `identityBackend` (provider test only, no flag)
   is not reused for the traits and components.
5. Today only `kind-kro-ack` writes a `provider` label. A small first PR (appmod-0) makes
   every provider write its own name, and makes `kind-kro-ack` also write the capability
   label. The PR that adds the ACK prerequisites of `terraform` (then `byoc`) makes that
   provider write the capability label, in the same PR, with no change to any backend
   expression (section 5).
6. On a kro-ack spoke, the expected gain is the whole `crossplane-system` stack: about
   600m CPU and 2.5 GiB memory of declared requests, about 2.7 GiB recommended (one test
   install, idle). The hub keeps Crossplane in this batch (section 12).

## 2. Rule

- `awsBackend=ack` only when the cluster carries `capability_ack: "true"`, which only
  providers that have the ACK controllers write (today `kind-kro-ack`, on its hub and on
  its kro spokes, section 5.2), **and** the #1348 flag of the batch is set on the
  cluster. The flag defaults to unset, so a new `kind-kro-ack` install stays on
  Crossplane until the batch is validated (#1348 goal 4).
- `awsBackend=crossplane` for: `kind-crossplane`, an absent or empty label (every
  non-kro-ack install today, and Crossplane-composed spokes), `terraform` and `byoc` until
  their ACK prerequisites land, and `kro-ack` with the batch flag unset.
- **Any other value is an error**, not a fallback (section 4.2): the providers write a
  fixed set of values, so an unknown value or a typo means a broken install. Falling back
  to Crossplane would stop being safe once #1393 removes Crossplane from kro-ack spokes:
  the resources would be created and never reconciled, with no error.
- `terraform` and `byoc` move to ACK when the PR that creates their ACK prerequisites
  (section 5.3) also makes `terraform` (or `byoc`) write the capability label. The rule is "Crossplane
  only where ACK does not cover"; without an ACK controller on the cluster, ACK covers
  nothing.
- The label values are not the provider names: `kind-kro-ack` writes `kro-ack`, and this
  value is **not** renamed (a label `kind-kro-ack` would select `crossplane`). The new
  values written by appmod-0 are `kind-crossplane`, `terraform` and `byoc`.
- On the ACK path, Crossplane is used only for the real gaps of section 3.
- **No feature is removed from `kind-crossplane`.** Kept as is on that provider: AgentCore
  Browser, CodeInterpreter and Memory claims, Bedrock Guardrails through
  `provider-aws-bedrock`, the `*.aws.upbound.io` identities of the OAP charts, the
  `XPodIdentity` composition and its functions, the KubeVela traits `aws-service-identity`
  and `component-iam-policy`, the Crossplane KubeVela components (`dynamodb-table`,
  `rds-cluster`, `rds-cluster-mysql`, `s3-bucket`, `service-account`), and the Crossplane
  Backstage templates.
- ACK definitions are added **next to** the Crossplane ones, as a second definition set
  with the same names (section 8). A cluster installs one set, chosen by the backend value;
  no definition branches on the backend inside its template. The Crossplane set renders
  byte-identical to `main`; only its sources are split into a shared contract and a
  Crossplane part. Both sets are maintained; neither is temporary.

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

Browser `SANDBOX`: not an AgentCore Browser mode; the Crossplane XRD no longer offers it
(companion design, section 4.2).

## 4. The `awsBackend` expression

```yaml
# invalid-provider-<value> for a label value outside the known list (the chart then
# fails and names the value, 4.2);
# ack only when the cluster carries capability_ack: "true" (written only by providers that
# have the ACK controllers) AND the #1348 flag of the batch is set; crossplane otherwise
# (no capability label, flag unset). A provider writes the capability label in the same PR
# that adds its ACK prerequisites; no expression changes then.
# Example: KubeVela entry, #1348 batch L5 (flag key proposed below).
awsBackend: '{{$p := index .metadata.labels "provider" | default ""}}{{$c := index .metadata.labels "capability_ack" | default ""}}{{$f := index .metadata.labels "enable_oam_ack" | default ""}}{{if not (has $p (list "" "kro-ack" "kind-crossplane" "terraform" "byoc"))}}invalid-provider-{{$p}}{{else if and (eq $c "true") (eq $f "true")}}ack{{else}}crossplane{{end}}'
```

This is the "Effective backend" form of #1348
(`and (eq provider "kro-ack") (eq enable_<flag> "true")`), with the provider test replaced
by the capability label, so that `terraform` and `byoc` join by writing the label, with no
edit to any expression (section 15, point 11). The `provider` label keeps only the
known-value check of section 4.2. The flag comes from a key
in a fleet-config `enabled-addons.yaml` or `addon-overrides.yaml` overlay, turned into the
`enable_<key>` label by the fleet-secret chart, as #1348 describes. One flag per batch:

| Batch (#1348) | Flag key | appmod values that read it |
|---|---|---|
| L3 | `karpenter_ack` (#1348) | `karpenter` registry entry |
| L4 | `observability_ack` (#1348) | `observability-aws` registry entry; `kro-manifests` entry for the Grafana RGD exclusion (appmod-2b) |
| L5 | `oam_ack` (proposed here: #1348 lists L5 flags in L9 but names no key) | `kubevela` registry entry (traits, components, RDS wiring) on the cluster that carries the flag; also the single switch of the OAM IAM contract in both repos (section 4.1) |

Keycloak's `identityBackend` (`gitops/addons/registry/security.yaml:59`) is the provider
test alone and already renders `ack` on every `kro-ack` cluster on `main`. It is **not** reused
for the traits and components: doing so would switch every new `kind-kro-ack` install as
soon as appmod-1 merges, before validation.

- `index` instead of field access, so the expression is safe under both
  `missingkey=zero` (the registry ApplicationSets, for example
  `gitops/addons/registry/core.yaml:16`) and `missingkey=error`
  (`gitops/bootstrap/abstractions.yaml:13`). Under `missingkey=zero` a missing key read
  by field access renders `<no value>`, which is not empty.
- appmod's `identityBackend` (`gitops/addons/registry/security.yaml:59`) tests
  `provider` = `kro-ack` and keeps that test (section 4.3).
- Only the exact value `"true"` of `capability_ack` counts; any other value, like an
  absent label, selects `crossplane`.
- `has` is case-sensitive and exact: `Kind-Crossplane`, `kind-kro-ack` or a typo render
  `invalid-provider-<value>`, which the chart refuses (section 4.2).
- The KubeVela entry of `gitops/addons/registry/platform.yaml` computes this value with the
  L5 flag and passes it to the traits and components (sections 7 and 8).
- OAP computes two values in its own registry from the same cluster-secret labels, each with
  its own #1348 flag: `global.awsBackend` (L2, `oap_ack_identities`) and
  `global.agentcoreBackend` (L7, `oap_ack_agentcore`); appmod does not need to push a value
  to OAP. Neither of these two values moves an object of the OAM IAM contract: those
  objects follow a third value computed from the L5 flag (section 4.1).

Offline render (measured): Go `text/template` with sprig v3.3.0, as the ApplicationSet
controller renders, under `missingkey=error` and `missingkey=zero` (same result for both).
The last column is `identityBackend` as it is on `main`; appmod-1 adds the known-value check
to it (section 4.3), after which its unknown rows also read `invalid-provider-<value>`.
Each row carries the capability label as the providers write it after appmod-0, plus two
rows without it: a `kro-ack` hub seeded before appmod-0, and a `byoc` install that writes it.
The rows with an unknown `provider` render the same with and without the capability label.

| `provider` label | `capability_ack` | `awsBackend`, flag absent | `awsBackend`, flag `"true"` | `awsBackend`, flag `"false"` | `identityBackend` (`main`, no flag) |
|---|---|---|---|---|---|
| absent | absent | crossplane | crossplane | crossplane | crossplane |
| present, empty | absent | crossplane | crossplane | crossplane | crossplane |
| `kind-crossplane` | absent | crossplane | crossplane | crossplane | crossplane |
| `kro-ack` | `"true"` | crossplane | **ack** | crossplane | ack |
| `kro-ack` (seeded before appmod-0) | absent | crossplane | crossplane | crossplane | ack |
| `terraform` | absent | crossplane | crossplane | crossplane | crossplane |
| `byoc` | absent | crossplane | crossplane | crossplane | crossplane |
| `byoc` (after its CRD check, section 5.3) | `"true"` | crossplane | **ack** | crossplane | crossplane |
| typo (`kind-crosplane`) | absent or `"true"` | `invalid-provider-kind-crosplane` | `invalid-provider-kind-crosplane` | `invalid-provider-kind-crosplane` | crossplane |
| `kind-kro-ack` | absent or `"true"` | `invalid-provider-kind-kro-ack` | `invalid-provider-kind-kro-ack` | `invalid-provider-kind-kro-ack` | crossplane |
| wrong case (`Kro-Ack`) | absent or `"true"` | `invalid-provider-Kro-Ack` | `invalid-provider-Kro-Ack` | `invalid-provider-Kro-Ack` | crossplane |

A flag set by mistake on a cluster without the capability label changes nothing (#1348
flag requirement 2). When a prerequisite PR makes `terraform` write the capability label,
only its row with the flag `"true"` changes, to `ack`. A `kro-ack` hub seeded before
appmod-0 stays on `crossplane` for every batch; batches switch on fresh installs only
(section 14), and a fresh install carries the label.

### 4.1 One switch for the OAM IAM contract

The `aws-service-identity` trait attaches, for each name in `accessFor`, the `Policy`
object that a sibling component publishes, found by an object name that both sides build
with the same rule (`gitops/addons/charts/kubevela/templates/traits/aws-service-identity.yaml:39`,
`gitops/addons/charts/kubevela/templates/traits/component-policy.yaml:39`). The Policies
come from three producers (measured on `main`):

- appmod's `component-iam-policy` trait;
- OAP components: the AgentCore components and `eks-read-access`;
- the workshop `aiops-agent` chart, which does not use the OAP `eks-read-access`
  definition: its own `k8s-objects` component named `eks-read-access` emits an
  `iam.aws.upbound.io/v1beta1` `Policy` inline
  (`workshop/aiops-agent/chart/files/aiops-agent-app.yaml:253-268`, object and AWS name
  computed in `workshop/aiops-agent/chart/templates/application.yaml:35`), and the
  `eks-read-mcp` component attaches it with `accessFor: [eks-read-access]` (`:278-284`).
  The same Application also attaches the OAP
  `agentcore-memory` component `aiops-agent-memory` (`:60`, `:239`).

On ACK the role lists them in `policyRefs`; on Crossplane
one `RolePolicyAttachment` per Policy. A reference resolves only objects of its own
engine. If the attachment side and the Policy side were on different backends, the
reference would never resolve: nothing fails at deploy time and the workload gets
AccessDenied at runtime.

If each repo moved its own objects with its own batch flag (L2 and L7 in OAP, L5 in
appmod), a cluster with mixed flags would split a Policy from its attachment. The rule is
therefore:

- **The OAM IAM contract** is: the role, attachments and Pod Identity association of the
  `aws-service-identity` trait and of the `service-account` component, the Policy of the
  `component-iam-policy` trait, and every Policy that an OAM component of either repo publishes
  for `accessFor`, including the inline Policy of the workshop `aiops-agent` chart.
- **The workshop `aiops-agent` producer switches with L5, in appmod-1.** The `aiops-agent`
  registry entry (`gitops/addons/registry/platform.yaml:354`) computes `oamIamBackend` with
  the same expression and the same L5 label as the KubeVela entry and passes it to the
  chart. On `crossplane` the chart renders the `eks-read-access` component as today, byte
  for byte. On `ack` it renders an `iam.services.k8s.aws/v1alpha1` `Policy` with the same
  object name, `spec.name` set to the same AWS name, `spec.policyDocument` set to the same
  document and `spec.path` set to the reserved policy path of section 8.1, requirement 6,
  plus a local `IAMRoleSelector` for the `iam` `Policy` kind with a `resourceLabelSelector`
  that matches only that Policy and names the role that the `eks-read-mcp` trait's
  selector names in that namespace (to verify; the `aiops-agent` namespace is on the
  platform list of section 8.1). An unknown value fails the chart
  render (section 4.2). The canonical-list test of section 4.3 covers this entry too.
- **The existing `aiops-agent` selectors are narrowed on `ack`.** The `aiops-agent`
  namespace already has two selectors that take a whole API group, with no
  `resourceLabelSelector` (measured on `main`, component `incident-bridge-selectors`):
  `incident-bridge-iam` (`iam`, `kind: ""`,
  `workshop/aiops-agent/chart/files/aiops-agent-app.yaml:650-661`) and
  `incident-bridge-eks` (`eks`, `kind: ""`, `:688-699`). On `ack`, the new `iam` `Policy`
  selector above and the `iam` and `eks` selectors of the `aws-service-identity` trait on
  `eks-read-mcp` (section 8) match objects that these two also match. Two selectors that
  match one object stop its reconcile with an error, so on `ack` the chart:
  - adds a `resourceLabelSelector` to both existing selectors, on one label (proposed
    `aiops-agent.appmod.aws/ack-route: incident-bridge`);
  - sets that label on every object the two selectors serve today: the two `iam` `Role`
    objects of `incident-bridge-aws` (`:710-716`, `:734-740`), the `eks`
    `PodIdentityAssociation` `REPLACE_CLUSTER_PREFIX-incident-bridge` (`:746-751`), the
    hub `AccessEntry` of `agent-access` (`:596-600`), and the spoke `AccessEntry` objects
    of `workshop/aiops-agent/access-chart/templates/access-entry.yaml`, which the same
    `incident-bridge-eks` selector routes (their ApplicationSet,
    `workshop/aiops-agent/chart/templates/spoke-access.yaml`, is rendered by the same
    `aiops-agent` chart; appmod-1 adds `oamIamBackend` to its `valuesObject`, which has
    no such key on `main`, and the access chart sets the label only on `ack`);
  - sets no such label on the objects of the trait and of the `eks-read-access` Policy,
    whose selectors match their own labels only.
  The selectors and the labelled hub objects are rendered in the same sync, and the
  selector component is still applied first; the spoke `AccessEntry` objects keep their
  PreSync wait on `incident-bridge-eks`
  (`workshop/aiops-agent/access-chart/templates/selector-wait-hook.yaml`). So no object
  reaches its first reconcile before its selector matches it (the managed capability does not re-evaluate a selector added
  later, `aiops-agent-app.yaml:636-638`). On `crossplane` both selectors and all objects
  render as on `main`, byte for byte: the trait emits no ACK object there, so there is no
  overlap. Test (appmod-1, section 11.2): render the Application with `oamIamBackend`
  `ack` and the access chart, collect every ACK object in `aiops-agent`, and evaluate
  every `IAMRoleSelector` against it (namespace, group and kind, labels); each object is
  matched by exactly one selector. Mutations: removing the `resourceLabelSelector` from
  either existing selector fails (two matches), and removing the label from any one
  served object fails (zero matches).
  The same Application reads the memory id with `valueFrom: output.status.atProvider.id`
  (`:64`), the upbound field; the ACK `agentcore-memory` definition of OAP-3 exposes the same
  path, so this Application stays unchanged on both backends (companion design, section
  4.2).
- Every object of the contract follows **one value**, `oamIamBackend`, computed with the
  section 4 expression from the **L5 flag** (`oam_ack`). appmod computes it in the
  KubeVela registry entry; OAP computes the same value from the same cluster-secret label
  for its component Policies (companion design).
- The L2 flag never changes the backend of an object of the contract. The L7 value
  chooses the `agentcore-*` definition set, and each of those definitions holds both its
  AgentCore resource (L7) and its workload Policy (L5); with one definition set per
  backend (section 8) it can follow only one value. The companion design's rules (its
  section 3.6) keep the two values equal wherever that matters: L7 set requires L5 set
  (rule 1), and on a cluster with `enable_agent_core`, L5 set requires L7 set (rule 2).
  The other pairs are render errors, so the `agentcore-*` Policies still end up on
  `oamIamBackend`. On a cluster without `enable_agent_core` and with `oamIamBackend: ack`,
  the `agentcore-*` definitions are not installed (rule 3).
- L9 needs L5 (#1348), so after L9 every object of the contract is on ACK.
- The object name rule stays one rule for both engines, checked by OAP's
  `scripts/check-iam-names.sh` and by an appmod render test.

Mixed-flag matrix (`provider=kro-ack`; the same cases in both repos, the producers
tested in each PR are staged below). On an install whose fleet-config enables
`agent_core` (label `enable_agent_core: "true"`), the matrix is the companion design's six
rows: four valid rows and two render-error rows.

| L2 `oap_ack_identities` | L5 `oam_ack` | L7 `oap_ack_agentcore` | Policies of the contract | Attachment side | AgentCore resources |
|---|---|---|---|---|---|
| unset | unset | unset | crossplane | crossplane | crossplane |
| true | unset | unset | crossplane | crossplane | crossplane |
| unset | true | true | ack | ack | ack |
| true | true | true | ack | ack | ack |
| any | unset | true | render error (companion design, section 3.6, rule 1) | | |
| any | true | unset | render error (companion design, section 3.6, rule 2) | | |

On a cluster without `enable_agent_core`, no AgentCore resource is rendered and rule 2
does not apply, so the eight rows below stay. Rule 1 still applies wherever an OAP chart
that reads the L7 value is installed: there the two rows with L7 set and L5 unset fail
the render with the rule 1 message instead.

| L2 `oap_ack_identities` | L5 `oam_ack` | L7 `oap_ack_agentcore` | OAP chart identities | Policies of the contract | Attachment side |
|---|---|---|---|---|---|
| unset | unset | unset | crossplane | crossplane | crossplane |
| true | unset | unset | ack | crossplane | crossplane |
| unset | true | unset | crossplane | ack | ack |
| unset | unset | true | crossplane (render error where an OAP chart reads L7, rule 1) | crossplane | crossplane |
| true | true | unset | ack | ack | ack |
| true | unset | true | ack (render error where an OAP chart reads L7, rule 1) | crossplane | crossplane |
| unset | true | true | crossplane | ack | ack |
| true | true | true | ack | ack | ack |

On the rows with L5 set, an Application that uses an `agentcore-*` component, such as the
workshop `aiops-agent`, is refused (rule 3): KubeVela finds no definition at apply time. The
render test asserts that the `agentcore-*` definitions are absent on those rows; the
refusal itself is checked live (section 11.3, step 2(b)).

For every valid row, the test asserts that each `accessFor` name resolves to a Policy
object of the attachment side's engine with the same object name; for every error row, it
asserts that the render fails with the message that names the flag to set. Mutations: an
`eks-read-access` or workshop Policy that follows its producer's flag instead of
`oamIamBackend` fails the rows where L2 and L5 differ; a `component-iam-policy` Policy that
follows the component's own backend fails; an attachment that follows L2 fails; the
workshop `aiops-agent` Policy kept upbound on `ack` fails the AgentCore rows with L5 set; an error
row that renders fails.

**Staged by producer.** No single PR ships every producer: the attachment side and the
`component-iam-policy` and workshop producers are in appmod-1, `eks-read-access` in OAP-2,
the AgentCore Policies in OAP-3, and OAP-3 starts only after OAP-2 (companion design,
section 11). A PR therefore asserts the rows of the matrix that applies (six rows with
`enable_agent_core`, eight without) only for the producers that exist at the commits it
tests, and records the others as not yet covered instead of expecting them to pass:

| Stage | Where | Commits tested | Producers asserted on the matrix rows |
|---|---|---|---|
| 1 | appmod-1 | the PR head, OAP pinned at OAP-1 or later and before OAP-2 (OAP-1 adds the `global.oamIamBackend` the cross-repo key test reads) | `component-iam-policy` (the Rust KubeVela application), and the shipped workshop `aiops-agent` Application rendered from `workshop/aiops-agent/chart` for its `eks-read-access` producer; its `aiops-agent-memory` attachment is recorded as not covered |
| 2 | OAP-2 | the PR head, appmod pinned at a commit with appmod-1 | stage 1, plus the OAP `eks-read-access` component |
| 3 | OAP-3 | the PR head, appmod pinned as in stage 2 | stage 2, plus the three `agentcore-*` Policies |
| 4 | gate, in both repos | a pinned pair: an appmod commit and an OAP commit that hold all of the above | every producer, on the shipped Applications: the workshop `aiops-agent` Application (both of its attachments) and the OAP examples, with an appmod component, an OAP AgentCore component and `eks-read-access` under one `aws-service-identity` trait |

**L5 is not enabled before stage 4 passes.** Until a pinned pair passes every row of both
matrices in stage 4, the L5 flag is set only on test installs: no overlay, seed or documentation
shipped in either repo sets it, and the release notes of appmod-1 say so. A row that splits
a Policy from its attachment then cannot reach a supported install. The pinned pair (an
appmod and an OAP commit) is recorded in the OAP-3 PR body, which is the last producer PR,
and in the body of the appmod PR that moves L5 to stage 2 (section 4.4); appmod-1 merges
before the pair exists and records only its stage 1 pin. A later change to any producer
reruns stage 4 on the new pair.

The live plan (section 11.3, step 2, flag pairs) runs two cases on the stage 4 pair: L5
and L7 together on an AgentCore install, and L5 alone on an install without `agent_core`.
The two render-error rows are checked by render only. That pair exists only after
appmod-1, OAP-2 and OAP-3 have merged, so these cases are not a merge gate of appmod-1:
they gate the move of L5 to stage 2 (section 4.4, L5 row). appmod-1 merges on its stage 1 render matrix and
on the rest of the live plan run on its own build, with step 2 run on an install without
`agent_core` and a workload that uses only appmod producers (section 11.3, step 2). The
`agentcore-*` workload check of step 2 is part of the gate of OAP-3, the first PR where
the ACK `agentcore-*` set exists.

In appmod, `awsBackend` and `oamIamBackend` of the KubeVela entry are the same expression
on the same flag; they are named apart so that OAP can compute `oamIamBackend` without
taking appmod's component backend.

### 4.2 Unknown `provider` value: explicit error

- Known values: `kro-ack`, `kind-crossplane`, `terraform`, `byoc`, plus absent and empty.
  Absent and empty stay accepted: they are what existing installs and Crossplane-composed
  spokes carry, and what kro spokes of a hub installed before appmod-0 carry.
- Any other value renders `invalid-provider-<value>`, the form the companion OAP design
  uses, so the bad value reaches the error message. Every chart that receives a backend
  value checks it and fails with a message that names the value and the known values,
  for example
  `{{ if not (has .Values.awsBackend (list "ack" "crossplane")) }}{{ fail (printf "unknown cluster provider: %s" .Values.awsBackend) }}{{ end }}`.
  The Argo CD application of that cluster then shows the error, and the install's addon
  wait stops on it.
- The check is in the chart rather than a `fail` in the ApplicationSet template, because
  a template error there would stop the generation of that addon for every cluster, not
  only the one with the bad label (inferred; to verify on the ApplicationSet controller).
- Upstream of the render, the value is written by the providers (fixed strings) and, for
  kro spokes, by the `kro-clusters` values (`spec.provider`); the `kro-clusters` chart
  validates `provider` against the same list, so a typo there fails at the claim.
- Tests: each chart that reads a backend value fails to render with `invalid-provider-<value>`,
  and a mutation that maps an unknown value to `crossplane` fails.

### 4.3 One rule for every backend value

There are several backend values: appmod's per-batch `awsBackend` (L3, L4, L5) and
`oamIamBackend`, and OAP's `global.awsBackend`, `global.agentcoreBackend` and
`global.oamIamBackend`. They all follow one rule (Keycloak's `identityBackend` is the one
exception, below):

- `invalid-provider-<value>` when the label is not a known value (section 4.2), the same
  sentinel in both repos;
- `ack` when the cluster carries `capability_ack: "true"` **and** the batch is enabled, where
  "enabled" is the batch flag while the flag exists, and always once the flag is removed
  (section 4.4);
- `crossplane` otherwise.

Keycloak's `identityBackend` has no batch flag. appmod-1 adds the known-value check to it
(same list and sentinel), which changes nothing for known values. It keeps its
`kro-ack` test instead of the capability label: it is live on `main`, and a `kro-ack` hub
seeded before appmod-0 has no capability label, so switching its input would move that
hub's Keycloak identities back to Crossplane. The PR that makes `terraform` write the
capability label also adds `terraform` to that test. Every other copy of the expression
uses the same known-value list and the same capability label key; a render test in each
repo parses every backend expression of its registry and fails when either differs from
the canonical one. The test exempts `identityBackend` by name from the capability-label
check and still checks its known-value list and sentinel.

### 4.4 Batch flag lifecycle: when ACK becomes the default, when the flag goes

Each batch flag goes through three stages. The criteria are the same for every batch;
the table below lists what each batch adds.

1. **Opt-in** (when the batch merges): the flag is unset by default, `ack` only where it
   is set. `false` is the same as unset.
2. **Default on for new `kind-kro-ack` installs**. The `kind-kro-ack` install writes the
   flag `"true"` only when it creates the cluster, so existing installs keep their state
   (no in-place switch, #1348); the expression does not change. An explicit opt-out
   becomes possible: `"false"` on the hub, the key removed on a kro spoke (bullets below). A file shipped in the repo (a shared or workshop overlay) is not used
   for this, because existing installs read it on their next sync. Where the install
   writes it:
   - **Keys**: the overlay key is the batch key (`oam_ack` for L5), which the fleet-secret
     chart turns into the label `enable_oam_ack`; `addons` keys become labels as they are,
     so in `addons` the key is the label itself, `enable_oam_ack`. The same holds for every
     batch (`<key>` in an overlay, `enable_<key>` in `addons`).
   - **Hub**: in the `addons` field of `<hub>/config`, as `enable_oam_ack`, next to
     `provider` (the `addons` value of `secrets-manager:seed` in
     `cluster-providers/kind-kro-ack/Taskfile.yaml`), so an install without a workshop
     fleet-config gets it too. The seed writes the flag only on the first seed, when the
     task's existing `SEEDED_BEFORE` check is false. On a re-seed it keeps every key already in `addons` (a flag absent stays absent, a
     `"false"` stays `"false"`) and adds only keys that are missing, other than the
     batch flags.
   - **kro spokes**: in the spoke's `overlays/clusters/<spoke>/addon-overrides.yaml` of
     the install's own fleet-config, as the overlay key `oam_ack: true`, written when the
     install adds the spoke and never rewritten. The default-path spoke secret carries a
     fixed `addons` set written by the RGD (`rg-eks.yaml:771`), so the spoke flag cannot go
     there. On a spoke the opt-out is removing that key, which leaves the label absent: an
     overlay `false` writes no label, and `"false"` cannot be written in the spoke
     `addons`. Stage 3 counts an absent flag as still on Crossplane.
   - **Precedence**: both sources become labels of the cluster secret. The fleet-secret
     ExternalSecret writes the `addons` keys first, then one `enable_<key>: 'true'` label
     for each overlay key set to `true`; an overlay key set to `false` writes nothing
     (`platform-charts/fleet-secret/templates/external-secret.yaml:87-96`). So an overlay
     `true` wins over `addons`, and a hub opt-out can only be the `addons` value `"false"`
     with no overlay `true` (the override order is inferred from the template order; to
     verify on the External Secrets version in use). The install writes one source per
     cluster, never both.
   - **Test**: replay `secrets-manager:seed` on an existing, already-seeded `<hub>/config`
     with the flag absent and with `"false"`; the stored `addons` value is unchanged and
     every other `addons` key is kept. The first-seed fixture is the bootstrap secret the
     hub's EKS cluster RGD writes before any seed (its keys, no `ingress_domain_name`,
     which is what `SEEDED_BEFORE` tests in `secrets-manager:seed`),
     not an empty secret; on it the flag is written `"true"`. Mutations: writing the flag
     on every seed fails, and keying the first seed on "the secret exists" fails.
   - **OAP batches**: when OAP's L2 or L7 reaches stage 2, the PR that moves it there also
     changes `secrets-manager:seed` (and the spoke writer) to write
     `enable_oap_ack_identities` or `enable_oap_ack_agentcore` the same way; that PR is in
     appmod, since the seed is an appmod task, and is referenced in the companion design,
     section 8.2 and its per-batch table.
   Criteria to enter this stage:
   - the batch's render matrix and mutations (section 11) are merged and green;
   - the live plan (section 11.3) passed on a fresh `kind-kro-ack` install with the flag
     and on a `kind-crossplane` install, from the same build;
   - a scheduled e2e run is green on `kind-kro-ack` with the flag and on
     `kind-crossplane`, from the same build, with the same checks on both and only the
     install step different (section 15, point 12). No such workflow exists on `main`
     today (`.github/workflows/` holds `renovate.yml` and `sweep-on-emulator.yml`), so
     until it is added and has an AWS account to run in, no batch reaches this stage;
     stage 1 work (opt-in flags, merges on the live plan run by hand) is not blocked;
   - rollback (step 5) and teardown with zero residue (step 9) passed;
   - the least-privilege checks of section 8.1 pass for the batch;
   - one more full install and workshop run by someone other than the author, with no
     open issue against the batch;
   - every batch it depends on is already at this stage.
3. **Flag removed**: the expression tests the capability label only (the flag term goes),
   and the opt-out goes. The Crossplane definition set stays, for `kind-crossplane`.
   Removing the flag renders `ack` on every `kind-kro-ack` install that carries the
   capability label, including those created before stage 2 and those that set `"false"`, so it is an in-place switch for them unless the
   criteria below hold. Criteria:
   - no supported `kind-kro-ack` install is still on Crossplane for the batch (flag absent
     or `"false"`), or an in-place handover exists for the batch's objects (section 14,
     "In-place switch of a live cluster"); without one of the two, the flag stays;
   - from this release on, an explicit `"false"` on a `kro-ack` cluster fails the render
     with a message that names the flag, instead of being ignored; a render test pins it;
   - stage 2 shipped in a tagged release, and one more release followed with no use of
     the batch's rollback;
   - the release notes of the removal release say that a `kind-kro-ack` install still on
     Crossplane for the batch must be reinstalled before it upgrades to that release, and
     that the upgrade otherwise stops on the render error above;
   - no open issue against the batch;
   - every registry selector term that reads the flag is removed in the same change, so
     the entry that renders the ACK objects stays selected on a fresh install without
     the label (the OAP `ack-agentcore` entry for L7, companion design, section 4.2); a
     fresh-install render test without the label pins it. For L7 that test has the L5
     label set (or L5 already at stage 3), since rule 1 refuses `agentcoreBackend: ack`
     without `oamIamBackend: ack`.

| Batch | Stage 2 adds | Flag removal adds |
|---|---|---|
| L3 `karpenter_ack` | Karpenter scales a node pool up and down on ACK identities | none |
| L4 `observability_ack` | AMP rules evaluate and the AMG role works; the Crossplane-only parts (section 3) stay where enabled | none |
| L5 `oam_ack` | stage 4 of the section 4.1 matrices passed on the pinned appmod/OAP pair of the release; the two flag-pair cases of section 11.3, step 2 (L5 and L7 together on an AgentCore install, L5 alone on an install without `agent_core`) pass live, and the two render-error rows of section 4.1 fail the render; the Rust KubeVela application works on ACK (step 6); stage 2 ships in the same release in appmod and OAP. On installs whose fleet-config enables `agent_core`, L5 reaches stage 2 only with L7 (the seed writes `enable_oam_ack` there together with `enable_oap_ack_agentcore`, and L7 reaches stage 2 only with L5; the input the seed and the spoke writer read to know that the fleet-config enables `agent_core` is named in the PR that moves L5 to stage 2). The shipped overlays enable `agent_core`, so on OAP and workshop installs L5 effectively waits for L7 | stage 3 ships in the same release in appmod and OAP: if one repo drops the flag and the other still reads it, attachments and Policies split again (section 4.1); the cross-repo key test (section 11.2) fails when one repo reads the L5 flag and the other does not; L5 stage 3 requires L7 at stage 2 or later, and L7 stage 3 requires L5 at stage 3 in the same release or earlier (rule 1) |
| L9 (workshop overlay) | L2, L3, L5 and L6 at stage 2 (and L7 for OAP installs); `crossplane-system` empty on a kro-ack spoke (step 8) | the flags it needs are removed |
| Keycloak `identityBackend` | already at stage 3 on `main` | none |

OAP's L2 and L7 follow the same stages (companion design); the seed change for their flags is the "OAP batches" item of stage 2.

## 5. Provider prerequisites

### 5.1 How each provider labels its cluster today (measured on `main`)

The `provider` label comes from the `addons` field of the `<cluster>/config` secret, turned
into labels by the fleet-secret ExternalSecret.

| Provider | `provider` label today | Where |
|---|---|---|
| kind-kro-ack | `kro-ack` | `cluster-providers/kind-kro-ack/Taskfile.yaml`, `addons` value of `secrets-manager:seed`; relayed by `gitops/bootstrap/clusters-kro.yaml:106` as the default value for kro spokes that do not set `provider` themselves |
| kind-crossplane | none (`addons ''`) | `cluster-providers/kind-crossplane/Taskfile.yaml:1810` |
| terraform | none (`addons = ""`) | `cluster-providers/terraform/secrets-manager.tf:36` |
| byoc | none (`addons ''`) | `cluster-providers/byoc/Taskfile.yaml:71` |
| Crossplane-composed spokes | none | cluster secret rendered by `gitops/bootstrap/fleet-secrets.yaml` from the member file labels |

So `kind-crossplane` is not distinguishable from `terraform` or `byoc` today.

### 5.2 appmod-0: write the provider label

Each provider writes `provider: <name>` in `addons` (hub seed and `<cluster>/config`):
`kind-crossplane`, `terraform`, `byoc`.

`kind-kro-ack` also writes the capability label `capability_ack: "true"` in the same
`addons`, next to `provider: kro-ack` (the `addons` value of `secrets-manager:seed` in
`cluster-providers/kind-kro-ack/Taskfile.yaml`).
Its kro spokes get it through the relay of consumer 6 below: the spoke RGD writes
`capability_ack: "true"` next to `provider` (`rg-eks.yaml:771` in the `addons` JSON, `:549`
on the fallback `argocdSecret`) when the relayed `provider` is `kro-ack`, so only the
writers test a provider name. No other provider writes it in appmod-0. No consumer on
`main` reads `capability_ack`, so appmod-0 changes no render beyond the label itself.

Consumers of the `provider` label on `main` (measured). All of them compare to `kro-ack`,
so the new values give the same result as an absent label. Consumer 5 reads the label
without `| default ""`; a missing label there renders `<no value>` (or nil), whose
comparison with `"kro-ack"` is false, so it stays correct for the new values:

| # | Consumer | Where | Effect of the new values |
|---|---|---|---|
| 1 | `platformTags` value | `gitops/addons/registry/core.yaml:39` | same (`{}`) |
| 2 | `pod_identities` NotIn and `ack_pod_identities` In selectors | `gitops/addons/registry/core.yaml:119-121`, `:228-230` | same selection |
| 3 | `ops_agent_space` In selector | `gitops/addons/registry/platform.yaml:904` | same selection |
| 4 | Keycloak `identityBackend` | `gitops/addons/registry/security.yaml:59` | same (`crossplane`) |
| 5 | Argo CD capability role name for spokes | `gitops/bootstrap/clusters-kro.yaml:95-96` | same name |
| 6 | Relay of the hub value to kro spokes, then the bridge CEL condition | `gitops/bootstrap/clusters-kro.yaml:106` (`global.provider`) → `gitops/abstractions/kro/kro-clusters/templates/clusters.yaml:90` (`EksclusterWithVpc` `spec.provider`, default `""`) → `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks-vpc.yaml:249` (`provider: ${schema.spec.provider}`) → `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml:771` (`addons` JSON of the default fleet path) or `:549` (label of the fallback `argocdSecret`) → the bridge condition at `rg-eks.yaml:1765`, `:1800`, `:1843` and `:1879` (one per bridge resource) | **changed on purpose**: kro spokes of a `kind-crossplane`, `terraform` or `byoc` hub carry the hub value instead of `""`, so their backend follows the hub |

Consumer 6 is a render change of `kro-clusters` and of the spoke cluster secrets on those
hubs. The new value then reaches consumers 1 to 5 on the spoke, where it gives the same
result as `""`.

### 5.3 What `terraform` and `byoc` need before `awsBackend=ack`

Each item below is a prerequisite of the PR that makes the provider write the capability
label of section 5.2. Until that PR, the provider renders Crossplane.

| Provider | ACK available today | Prerequisite |
|---|---|---|
| kind-kro-ack | yes, managed ACK capability on hub and spokes | none |
| kind-crossplane | managed capabilities exist on the hub, but the backend stays Crossplane by decision | label only (5.2) |
| terraform | **no**: only the `ARGOCD` capability is created (`cluster-providers/terraform/argocd-capability.tf:6`); `cluster-providers/terraform/helm.tf` installs Crossplane and its providers | create the `ACK` capability (and `KRO` if the AgentCore RGDs are used) with its role, the `cluster-mgmt-*` roles and the IAMRoleSelectors, as `kind-kro-ack` does |
| byoc | **unknown**: the cluster and Argo CD are supplied by the user (`cluster-providers/byoc/README.md`) | document that the cluster needs the ACK (and KRO) capability or the needed ACK controllers with their roles and selectors. The install writes `capability_ack: "true"` only after checking the required CRDs. Decided in the byoc PR whether an install without them stays on Crossplane or stops; recommendation: refuse the install (`task install` stops with a clear error) when the required CRDs are missing (open point 2) |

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
`crossplane` (absent label). Moving them to ACK needs both: relay the hub's
`provider` label in `gitops/bootstrap/fleet-secrets.yaml`, and enable `capabilities.ack` on
the claim. Out of scope here.

## 6. What is still Crossplane on a kro-ack cluster (appmod side)

| Object | Path | Fate on the ACK path |
|---|---|---|
| Crossplane provider identities | `gitops/addons/charts/crossplane-base/templates/iam.yaml` | removed with Crossplane (#1393) |
| `aws-service-identity` trait: `XPodIdentity` claim, `RolePolicyAttachment` | `gitops/addons/charts/kubevela/templates/traits/aws-service-identity.yaml`, composition `gitops/abstractions/crossplane/pod-identity/templates/composition.yaml` | ACK `Role` (with `policyRefs`) and `PodIdentityAssociation` emitted by the trait (section 8) |
| `component-policy` trait (definition name `component-iam-policy`): `iam.aws.upbound.io` `Policy` | `gitops/addons/charts/kubevela/templates/traits/component-policy.yaml` | ACK `Policy` |
| `service-account` component (DEPRECATED) | `gitops/addons/charts/kubevela/templates/components/service-account.yaml` | ACK definition of the same name (#1348 L5, section 8): ACK `Role` (with `policyRefs`) and `PodIdentityAssociation`, as the trait |
| `dynamodb-table`, `s3-bucket` components (upbound `Table`, `Bucket`) | `gitops/addons/charts/kubevela/templates/components/ddbtable-component.yaml`, `gitops/addons/charts/kubevela/templates/components/s3-bucket.yaml` | ACK definitions of the same names (#1348 L5, section 8): `dynamodb.services.k8s.aws` `Table` and `s3.services.k8s.aws` `Bucket`, modelled on `dynamodb-ack` and `s3-bucket-ack`; component name and parameters unchanged (shared contract) |
| `rds-cluster` (`rds.aws.upbound.io` managed resources) and `rds-cluster-mysql` (claim `awsblueprints.io/v1alpha1` `RelationalDatabase`, served by a Crossplane composition) components | `gitops/addons/charts/kubevela/templates/components/rds-cluster.yaml`, `gitops/addons/charts/kubevela/templates/components/rds-cluster-mysql.yaml` (claim at `:15`) | both shapes render an instance of the ACK RDS RGD (section 7). #1348 L5 names `rds-cluster`; `rds-cluster-mysql` is in the #1348 inventory but not in its L5 list, and is added here because its claim needs a Crossplane composition |
| `karpenter` addon (opt-in `enable_karpenter`, `gitops/addons/registry/core.yaml:720`; not restricted to the hub) | `iam.aws.upbound.io` roles and `eks.aws.upbound.io` identities and addons in `gitops/addons/charts/karpenter/templates/controller-identity.yaml`, `gitops/addons/charts/karpenter/templates/node-identity.yaml`, `gitops/addons/charts/karpenter/templates/eks-addons.yaml` | not a gap (ACK `iam` and `eks` cover it) but no ACK support yet; #1348 batch L3. Until then it keeps Crossplane on any cluster where it is enabled |
| `observability-aws` addon (opt-in `enable_observability_aws`, `gitops/addons/registry/observability.yaml`) | AMP workspace and rules, scrapers, AMG role and SAML (upbound kinds in `gitops/addons/charts/observability-aws/templates/`) | AMP parts and the AMG role are not gaps; no ACK support yet (#1348 batch L4). Scrapers, AMG SAML and the Grafana workspace stay Crossplane. Keeps Crossplane on any cluster where it is enabled |
| `eks-capabilities-rbac` RBAC rules for upbound API groups | `gitops/addons/charts/eks-capabilities-rbac/templates/rbac.yaml:82-91` | RBAC rules only, no upbound object; harmless without the CRDs; trimmed when the last upbound kind it serves is gone |
| `podidentity-pod-restart` lookup of upbound `PodIdentityAssociation` | `gitops/addons/charts/podidentity-pod-restart/templates/cronjob.yaml:20` | RBAC rule and a runtime lookup that skips missing CRDs; no upbound object; keep |
| Backstage `rds-cluster`, `s3-bucket` (OAM) templates | `platform/backstage/templates/rds-cluster/skeleton/manifests/rds-crossplane.yaml`, `platform/backstage/templates/s3-bucket/skeleton/manifests/oam-s3-bucket.yaml` | section 9 |
| Backstage `eks-cluster-template`: spoke entry with `enable_crossplane: "true"` and `enable_crossplane_aws: "true"` hard-coded in its `addons` map | `platform/backstage/templates/eks-cluster-template/template.yaml:230-231` (merged into the tenant `kro-clusters` values at `:194`); the form parameters `enableCrossplane` and `enableCrossplaneAws` (`:129-138`) are not wired to those lines | appmod-3 (sections 9 and 10) |
| Grafana workspace RGD shipped to spokes by `kro-manifests` | `gitops/addons/charts/kro/resource-groups/manifests/grafana/amg-workspace-rgd.yaml`; `kro-manifests` at `gitops/addons/registry/platform.yaml:220` excludes `amp-incident/**` but not `grafana/**` | real gap; excluded from kro-ack spokes after a live check (appmod-2b) |
| Crossplane provider bootstrap Pod Identity ("TEMPORARY BRIDGE") | `rg-eks.yaml:1749`, condition at `:1765` and the three bridge resources after it (`:1800`, `:1843`, `:1879`) | removed only **after** Crossplane is gone from the cluster (#1393) |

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

Missing wiring, for the KubeVela components to use it:

1. A CUE output `kro.run/v1alpha1` `RelationalDatabase` when the KubeVela `awsBackend`
   (capability label and L5 flag, section 4) is `ack`, in
   `rds-cluster` and `rds-cluster-mysql`, with the RGD fields (`databaseName`, `region`,
   `vpcId`, `privateSubnetIds`, `resourcePrefix`, …). This covers both shapes on `main`:
   upbound managed resources in `rds-cluster`, and a claim `awsblueprints.io/v1alpha1`
   on a Crossplane composition in `rds-cluster-mysql`.
2. IAMRoleSelectors for `rds.services.k8s.aws` and `ec2.services.k8s.aws` in application
   namespaces. Today only the devlake namespace and the cluster namespace have one. As in
   #1348 L5, the component emits its own local selector with a `resourceLabelSelector`
   that matches only the resources it emits, so it never duplicates the scope of another
   selector in the namespace, such as an `AppmodService` one (#813).
3. An `engine` parameter in the RGD, or a second RGD: the RGD fixes `engine: aurora-mysql`
   (`rds-aurora-mysql-ack-rgd.yaml:105`), while `rds-cluster` uses aurora-postgresql.
4. The Backstage `rds-cluster` skeleton goes through the `rds-cluster` component
   (section 9); item 1 covers its ACK output.

To verify: the RGD has been exercised only through devlake, not in an application
namespace.

## 8. KubeVela traits

**Definition shape: one set per backend, one shared contract.** No definition branches on
the backend inside its template. Each backend has its own set of definitions, with the same
names, and a cluster installs one set (the shape the companion OAP design uses, its
section 4.5). For each definition that emits AWS objects (`aws-service-identity`,
`component-iam-policy`, `service-account`, `s3-bucket`, `dynamodb-table`, `rds-cluster`,
`rds-cluster-mysql`):

- `platform/oam/definitions/contract/<name>.cue` (path proposed): the developer
  `parameter` block, written as `close({...})`, and the AWS and IAM names derived from it
  (role, policy and resource names). Both sets import it, so both produce the same names
  and the same developer interface.
- `platform/oam/definitions/crossplane/<name>.cue`: today's outputs, health policy and
  custom status, moved out of `platform/oam/definitions/{components,traits}/<name>.cue`
  unchanged.
- `platform/oam/definitions/ack/<name>.cue`: the ACK outputs, health policy and custom
  status only (the objects below and in section 7).
- `platform/oam/generate.sh` joins the contract with each backend file, runs `cue vet` on
  each joined file (this catches an implementation that adds its own developer parameter,
  which `vela def render` alone does not), then `vela def render` into
  `gitops/addons/charts/kubevela/templates/crossplane/` and `.../templates/ack/`. Each
  generated file starts with one Helm guard on the KubeVela entry's backend value
  (`oamIamBackend` for the two traits and `service-account`, `awsBackend` for the
  components; both are the same expression on the L5 flag, section 4.1), so exactly one
  definition per name renders on any cluster.
- Definitions with no AWS object (`service-rollout`, `ingress`, `path-based-ingress`,
  `external-database-secret`) and those that are ACK only today (`dynamodb-ack`,
  `s3-bucket-ack`, `appmod-service`) keep one definition and are not split.
- A spike on one definition comes first, before the rest of the split.
- Render checks (appmod-1 and appmod-1b, section 11.2): one definition per name on every
  backend value; the two sets accept the same parameters (parity test); the Crossplane set
  renders byte-identical to `main`; a mutation that adds a parameter in one backend file
  fails `cue vet`.

When `oamIamBackend` is `ack` (capability label **and** the #1348 L5 flag, sections 4 and 4.1;
not Keycloak's `identityBackend`), the ACK `aws-service-identity` definition emits, in the
application namespace:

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
- The ACK `component-iam-policy` definition emits an `iam.services.k8s.aws` `Policy`
  where the Crossplane one emits the upbound one; both sets are chosen by the same
  `oamIamBackend` value, so a Policy and its attachment are always on one backend
  (section 4.1).
- These CRs live in application namespaces, which no IAMRoleSelector covers today. As in
  #1348 L5, each trait (and each component of section 6) emits its own local
  `IAMRoleSelector` for the API groups it uses (`iam`, `eks`), with a
  `resourceLabelSelector` that matches only the resources it emits. The selector never
  duplicates an `AppmodService` scope or another selector of the namespace (#813). appmod-2
  does **not** add namespace-label selectors for these resources; the
  `multi-acct` and `kro-clusters` selectors keep covering only the `<cluster>` namespaces.
- Open point (#1348 open question 6, section 15): whether a trait can emit a scoped
  `IAMRoleSelector` safely, since the selector is cluster-scoped and two applications of one
  namespace could collide on its name.

### 8.1 Least privilege for IAM in application namespaces

On the ACK path the traits and components put IAM resources and their selectors in
application namespaces. The shared `<prefix>-cluster-mgmt-iam` role is scoped for platform
use, so application namespaces must not reach it. Requirements, each a gate of appmod-1
and appmod-1b.

**Scope.** In this section an application namespace is **every namespace except the
platform namespaces**, which are listed by name in the platform configuration that the
admission rules read as their parameter: `argocd`, `kube-system`, the `<cluster>`
namespaces of `multi-acct` and `kro-clusters` (one per fleet cluster, named from the
fleet configuration; `ack_pod_identities` and `ops_agent_space` also put their objects
there), the platform addon namespaces that hold ACK objects today (`devlake`,
`ray-system`), and `aiops-agent`. No label marks an application namespace, so a namespace
that is not on the list, `default` included, is checked: the `s3-bucket` template lets the
developer pick any existing namespace
(`platform/backstage/templates/s3-bucket/template.yaml:36-39`). A namespace joins the list
only in a platform PR, with the tests of requirement 7. An `IAMRoleSelector` whose
`namespaceSelector` is not a list of names, or names a namespace outside the list, counts
as targeting an application namespace. The kubevela chart renders the admission rules of
requirements 3 (Argo CD `Application` objects), 4 and 5 where `oamIamBackend` is `ack`, so the render stays identical to
`main` on every cluster without the L5 flag (section 11.1). In appmod-1 the `AppmodService`
and `cicd-pipeline` instance namespaces (such as `team-java` and `team-nextjs`) are
application namespaces, and their selectors still name `<prefix>-cluster-mgmt-iam` until
appmod-1b moves them (requirement 5), so on an L5 test install between the two PRs rule 5
refuses those instances. L5 reaches stage 2 only after appmod-1b (section 11.3, step 6).

Each requirement holds on every delivery path into an application namespace: an Argo CD
sync of a repo (including the repos the Backstage templates create) and a direct API
request. On a sync, the request reaches the API server under a platform identity, so the
controls below that decide what is admitted do not depend on who sends the request; RBAC
is a second layer.

1. **Who creates selectors.** No role bound to an application namespace tenant grants
   `create`, `update`, `patch` or `delete` on `iamroleselectors`.
2. **Who creates ACK IAM resources in application namespaces.** Tenant roles in
   application namespaces grant no write verb on `iam.services.k8s.aws` kinds nor on
   `eks.services.k8s.aws` `PodIdentityAssociation`.
3. **Argo CD projects created by the Backstage templates** allow only the kinds the
   template renders, in the namespace it targets: for an OAM template, the `core.oam.dev`
   `Application` kind (plus any kind its skeleton renders itself), and no cluster-scoped
   kind. In addition:
   - **One project per template instance.** Each repo a template creates gets its own
     `AppProject`, whose `sourceRepos` lists only the repositories that template instance
     creates or takes as parameters (for `cicd-pipeline`: the `<app>-cicd` repo and the
     application repo its skeleton Applications sync,
     `skeleton/manifests/argo-app-dev.yaml:25-28`). It never lists `'*'`. No Application
     of a template-created repo uses a shared project: neither a bootstrap project (`platform`,
     `spoke-workloads`, `gitops/bootstrap/appprojects.yaml`) nor `default`
     (`cluster-providers/kind-crossplane/manifests/argocd/appproject.yaml`), all with
     `sourceRepos: '*'`. Today the `cicd-pipeline` skeleton's dev and prod Applications name
     `spoke-workloads` (`skeleton/manifests/argo-app-dev.yaml:20`, `argo-app-prod.yaml`);
     appmod-1 moves them to the template's own project and adds their spoke
     destinations to it. The `cicd-pipeline` project keeps the `argoproj.io`
     `Application` kind in `argocd`, because its repo renders those Applications.
   - **No platform namespace as a destination.** A template-created project's
     destinations, and so the Applications of its repo, exclude every namespace of the
     platform list of the scope paragraph, as deny entries (`!<namespace>`) ahead of the
     allowed one (Argo CD deny destinations; to verify on the version in use). The one
     exception is `argocd` for the `Application` kind in the `cicd-pipeline` project,
     under the rule below. The templates' namespace parameter refuses those values too
     (the `s3-bucket` field at `platform/backstage/templates/s3-bucket/template.yaml:36-39`
     is free text today; a `not` `enum` of the list in its schema), so a request never
     reaches the project.
   - **What a template repo's Applications in `argocd` may say.** An admission rule
     (`ValidatingAdmissionPolicy`) on `argoproj.io` `Application` objects in `argocd`
     that the Argo CD application controller creates or updates, that is, objects synced
     from a repo, accepts such an object only when both hold. First, it names the project
     that its tracking parent's template created: `<parent>-project`, where `<parent>` is
     the Application name in the object's `argocd.argoproj.io/tracking-id` annotation.
     The repo uses annotation tracking (`gitops/addons/configs/argo-cd/values.yaml:182`,
     `application.resourceTrackingMethod: "annotation"`), which must hold on the hub Argo
     CD; Argo CD writes that annotation on every object it applies (to verify that it
     overwrites a value set in the repo). The `s3-bucket` and `rds-cluster` templates
     already name their project `<Application>-project`; the `cicd-pipeline` template
     names its Application `<app>-cicd` and its project `<app>-project`, so appmod-1
     renames the project to `<app>-cicd-project`. The one exception is a parent named in
     the rule's parameter: the platform Applications that render `Application` objects
     (the `gitops/bootstrap` Applications and the registry addons that do), listed by
     name or name prefix in the kubevela chart values, owned by the platform team and
     changed only in a platform PR; a render test fails when an Application that the
     bootstrap or the registry renders itself renders an `Application` and is not on the
     list. Every other project, `default` and the bootstrap projects included, is
     refused. Second, it sets no `spec.syncPolicy.managedNamespaceMetadata`. No Application synced from a repo in
     this repo sets that field today (measured, `git grep managedNamespaceMetadata`).
     The Backstage template steps, which create the parent Applications under the
     Backstage identity, are outside this rule. An admission rule, and not the project's
     `sourceNamespaces`, is the control here: `sourceNamespaces` only limits
     Applications outside the control-plane namespace, and an Application in `argocd`
     may name any project (Argo CD "Applications in any namespace"; to verify on the
     version in use). Argo CD's own `sourceRepos` check then keeps the Application to the
     repos of its template project.
4. **Which definitions an Application may use.** An admission rule
   (`ValidatingAdmissionPolicy`) on `core.oam.dev` `Application` objects in application
   namespaces accepts an Application only when every component, trait, policy and
   workflow step type it names is on the allowed list. The rule applies whoever submits
   the Application. The allowed list is:
   - the platform definitions shipped by the `kubevela` chart
     (`gitops/addons/charts/kubevela/templates/components`,
     `gitops/addons/charts/kubevela/templates/traits` and, after the split of section 8,
     `templates/crossplane` and `templates/ack`) and by the companion OAP charts;
   - a named set of built-in definitions of the `vela-core` chart (the dependency in
     `gitops/addons/charts/kubevela/Chart.yaml`) that render only namespaced objects and
     no IAM object. It holds at least the built-ins the repo's own Applications use: the
     `storage` trait (`applications/dotnet/deployment/dev/application.yaml`,
     `applications/rust/platform-meta/examples/service-example-1.yaml`), the `read-only`
     policy (same Rust example) and the `garbage-collect` policy
     (`workshop/aiops-agent/chart/files/aiops-agent-app.yaml`). The workflow steps
     KubeVela generates when an Application names no workflow are not in the submitted
     object and need no entry. A built-in joins the set
     in the PR that first uses it, with the check of requirement 7.

   Built-in definitions that render arbitrary objects or patch rendered objects
   (`k8s-objects`, `ref-objects`, `json-patch`, `json-merge-patch`) are not on the list.
   An Application shipped by the platform that needs one of them is deployed in a
   platform namespace, outside the scope of this rule, as the workshop AIOps agent
   Application is (`workshop/aiops-agent/chart/files/aiops-agent-app.yaml`, namespace
   `aiops-agent`, on the platform list of the scope paragraph above).
5. **What IAM objects in an application namespace may say.** An admission rule accepts,
   whoever creates them:
   - an `IAMRoleSelector` targeting an application namespace only when its `spec.arn` is
     the platform role for the API groups it lists. A group with no mapped role is
     rejected. The mapping, from platform configuration, never names the hub `iam`
     cluster-management role:
     - `iam`, and the `eks` kinds the section 8 traits use (`PodIdentityAssociation`):
       the apps role of requirement 6. This entry does not cover `eks` `AccessEntry`. In
       a pipeline namespace, an `iam` `Role` selector may instead name the pipeline role
       of the refinement below; the apps role still cannot write under the pipeline
       prefix. The `cicd-pipeline` `PodIdentityAssociation`
       (`cicd-pipeline.yaml:370-400`) passes the pipeline principal `Role`, whose name is
       under the pipeline prefix, which the apps role cannot pass; it is routed to the
       `eks` pipeline role of the next entry, not to the apps role. So in a pipeline
       namespace admission accepts either the apps role or
       `<prefix>-cluster-mgmt-eks-pipeline` for `PodIdentityAssociation`: it cannot tell
       which association a selector is for. The `resourceLabelSelector` decides which
       objects each selector routes, and the `iam:PassRole` scope of each role
       (requirement 6 and the next entry) limits which role it can pass (section 15,
       point 9);
     - `eks` `AccessEntry`, and in a pipeline namespace the `cicd-pipeline`
       `PodIdentityAssociation`, matched by kind as a refinement inside the `eks` group:
       a separate, dedicated platform role, `<prefix>-cluster-mgmt-eks-pipeline` (name
       proposed). It is the role that passes the `cicd-pipeline` principal `Role` to EKS.
       Admission accepts a selector naming it only when its `resourceTypeSelector` lists
       only the `eks` kinds `AccessEntry` and `PodIdentityAssociation` (one or both, each
       by exact kind), and only in a pipeline
       namespace: a namespace that holds a `cicd-pipeline` instance, marked by the
       namespace label `platform.gitops.io/cicd-pipeline: "true"` (name proposed), which
       only the platform sets: the `cicd-pipeline` Backstage template writes it through
       `syncPolicy.managedNamespaceMetadata` of the Argo CD `Application` it creates in
       `argocd` (`platform/backstage/templates/cicd-pipeline/template-cicd-pipeline.yaml`,
       which already creates `team-<appname>` with `CreateNamespace=true`; to verify on
       the Argo CD version in use), not in the developer's repo. The developer's repo
       cannot write it by any of the routes requirement 3 closes: its project allows no
       cluster-scoped kind, so it cannot sync a `Namespace` (today the project of that
       template allows every cluster-scoped kind); its Applications in `argocd` can
       name only their own template project, which allows no `Namespace`, and cannot set
       `managedNamespaceMetadata`; and no tenant role has `patch` on `namespaces`
       (requirement 7, RBAC and Argo CD Application tests). The role's policy limits
       `eks:principalArn` to the pipeline prefix (a role name or path prefix separate from, and outside, the prefix
       reserved for application roles), and `eks:policyArn` and `eks:accessScope` to the
       access policies and scopes `cicd-pipeline` attaches. For the association it has
       the Pod Identity association actions of requirement 6, scoped by resource in the
       same way, and `iam:PassRole` only on roles under the pipeline prefix, with the same
       `iam:PassedToService` condition as the apps role; it has no `iam:PassRole` on the
       prefix reserved for application roles;
     - `iam` `Role` in a pipeline namespace, matched by kind as a refinement inside the
       `iam` group: a dedicated platform role, `<prefix>-cluster-mgmt-iam-pipeline` (name
       proposed). Admission accepts a selector naming it only when its
       `resourceTypeSelector` is exactly `iam` `Role`, and only in a pipeline namespace.
       Its policy allows role writes only under the pipeline prefix, only with the
       platform permissions boundary (the role actions of requirement 6), and
       `AttachRolePolicy` only for the reserved policy ARNs of requirement 6
       (`iam:PolicyARN`), with no AWS managed entry: `cicd-pipeline` attaches only its
       own `Policy` (`cicd-pipeline.yaml:350-351`). The apps role's policy denies the
       pipeline prefix. Whether the managed ACK capability resolves overlapping selectors of one
       namespace per kind (these two and the `iam` or `eks` selectors naming the apps role) is
       section 15, point 9;
     - `bedrockagentcorecontrol`: the AgentCore management role of appmod-2 (#1348 L1b),
       as the OAP companion cites it, bounded;
     - `rds`, `ec2`, `s3` and `dynamodb`: a dedicated, bounded application role per
       group; appmod-1b adds these groups and their roles to the mapping in the same PR
       that ships the components that emit them;
   - an `iam.services.k8s.aws` `Role` only when `spec.permissionsBoundary` is the platform
     boundary and its name and path are under the prefix reserved for application roles,
     or, in a pipeline namespace, under the pipeline prefix;
   - an `iam.services.k8s.aws` `Policy` only when `spec.path` is the reserved policy path
     of requirement 6. IAM enforces the same scope on the policy writes (requirement 6);
     the admission rule rejects a wrong path before ACK calls IAM.

   Selectors and roles for the `<cluster>` namespaces (`multi-acct`, `kro-clusters`) and
   for the other platform namespaces of the list are unchanged. In appmod-1b, the `AppmodService` and `cicd-pipeline` kro
   RGDs (`gitops/addons/charts/kro/resource-groups/manifests/appmod-service.yaml`,
   `gitops/addons/charts/kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml`)
   bring both kinds of object they emit in their instance namespaces under this
   requirement: their selectors name the roles of the mapping (appmod-1b adds their
   groups, such as `ecr`, and the two pipeline roles), and their ACK `Role` objects set
   `spec.permissionsBoundary` to the platform boundary and take a name and path under
   the reserved prefix, except the `cicd-pipeline` principal `Role`, which takes the
   pipeline prefix. The `cicd-pipeline` RGD splits its single `iam` selector (today
   `kind: ""`) by kind: an `iam` `Role` selector naming
   `<prefix>-cluster-mgmt-iam-pipeline` for its principal `Role`, and an `iam` `Policy`
   selector naming the apps role for its `Policy`, which takes the reserved policy path
   of requirement 6. Its `eks` selector (today `kind: ""`, `cicd-pipeline.yaml:88-106`)
   lists the kinds `AccessEntry` and `PodIdentityAssociation` exactly and names
   `<prefix>-cluster-mgmt-eks-pipeline`, which passes the principal `Role`. The `Policy`
   is adopted by ARN (`services.k8s.aws/adoption-fields`, `cicd-pipeline.yaml:263-264`),
   and an IAM policy ARN contains its path: today the ARN is
   `arn:aws:iam::<account>:policy/<prefix>-<application>-ecr-policy`, at path `/`, which
   the apps role's reads (scoped to the reserved policy ARNs) do not cover. The same
   appmod-1b change that sets `spec.path` to the reserved path rewrites that ARN to
   `arn:<partition>:iam::<account>:policy<reserved path><prefix>-<application>-ecr-policy`,
   both built from the one reserved-path value, so the two cannot drift; the role keeps
   reading the Policy ARN from its status (`cicd-pipeline.yaml:350-351`), which carries
   the path. IAM policy names are unique in an account whatever the path (inferred; to
   verify), so on an install that already holds the Policy at `/` the new render cannot
   create it at the reserved path: like the rest of L5 this is a fresh-install change
   (section 14, "In-place switch of a live cluster"). Test (appmod-1b, section 11.2):
   render the `cicd-pipeline` instance and assert that the adoption ARN equals
   `arn:<partition>:iam::<account>:policy` followed by `spec.path` and `spec.name`;
   mutations: changing the path without the ARN fails, and keeping the ARN at `/`
   fails. The namespaces that hold those kro instances are application namespaces from
   appmod-1 on (scope paragraph above); appmod-1b adds the pipeline label to the
   `cicd-pipeline` template.
6. **Application roles are bounded.** Each local selector of the traits and components
   names the role of requirement 5 for the groups and kinds it lists, never
   `<prefix>-cluster-mgmt-iam`. For `iam` and the traits' `eks` kinds that is a
   dedicated apps role,
   `<prefix>-cluster-mgmt-iam-apps` (name proposed). Its statements are grouped below. Role
   writes and policy writes are separate groups, because the `iam:PermissionsBoundary` condition key exists only on role actions (measured in
   the Service Authorization Reference, IAM actions table: `CreatePolicy` supports only
   `aws:RequestTag/${TagKey}`, `aws:ResourceTag/${TagKey}` and `aws:TagKeys`, and
   `CreatePolicyVersion`, `DeletePolicy`, `DeletePolicyVersion` and
   `SetDefaultPolicyVersion` only `aws:ResourceTag/${TagKey}`; a statement that requires
   `iam:PermissionsBoundary` on them never matches, so it denies every policy write). The
   last group covers the Pod Identity associations the traits emit:
   - **Role writes** (`CreateRole`, `PutRolePermissionsBoundary`, `AttachRolePolicy`,
     `DetachRolePolicy`, `PutRolePolicy`, `DeleteRolePolicy`, `UpdateAssumeRolePolicy`,
     `UpdateRole`, `DeleteRole`, which all support `iam:PermissionsBoundary`), only on
     roles under the name or path prefix reserved for application roles, and only when
     `iam:PermissionsBoundary` is the platform boundary. `TagRole` and `UntagRole` do not
     support the key; they are scoped by resource to the same role prefix only.
     `DeleteRolePermissionsBoundary` is not allowed, so the boundary cannot be removed,
     and `PutRolePermissionsBoundary` with another boundary does not match.
     `AttachRolePolicy` is also limited by `iam:PolicyARN` to the reserved policy ARNs
     below **and**, for the apps role only, to an explicit list of the AWS managed policies
     that the RGDs and OAM definitions whose `Role` is created in an application namespace
     attach, so a bounded role cannot receive any other policy. That scope is
     `gitops/addons/charts/kro/resource-groups/manifests/` except `manifests/eks/` (the
     cluster RGDs, whose roles are the hub and spoke capability and node roles, not
     application roles), `gitops/addons/charts/kubevela/templates/` and
     `platform/oam/definitions/`. On `main` the list has one entry, measured with
     `git grep 'arn:aws:iam::aws:policy' -- gitops/addons/charts/kro/resource-groups/manifests ':(exclude)gitops/addons/charts/kro/resource-groups/manifests/eks' gitops/addons/charts/kubevela/templates platform/oam/definitions`:
     `AmazonDynamoDBFullAccess`, attached by the `AppmodService` ACK `Role`
     (`gitops/addons/charts/kro/resource-groups/manifests/appmod-service.yaml:216-217`),
     which §11.3 step 6 expects to keep working. The list stores policy names, and the
     apps role's policy writes each as `arn:<partition>:iam::aws:policy/<name>` with the
     install's partition from platform configuration; it is never
     `arn:<partition>:iam::aws:policy/*`. The `DenyAttachAwsManagedPolicyOutsideAllowlist`
     statements in `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml`
     are different lists: the one in the capability role's `ManageIRSARoles` inline policy
     (27 names, written `arn:*:`) and the one in the Crossplane provider's scoped policy
     cover what the cluster RGDs and platform addons attach. The apps role list is a
     subset of the capability role's list and is maintained apart from it. A definition or RGD
     in the scope above that starts attaching another AWS managed policy adds it to the
     apps role list in the same PR (render test in requirement 7).
   - **Reads** that ACK issues around these writes (`GetRole`, `ListAttachedRolePolicies`,
     `ListRolePolicies`, `GetRolePolicy`, `ListRoleTags`; `GetPolicy`, `GetPolicyVersion`,
     `ListPolicyVersions`, `ListPolicyTags`) take no condition key that narrows them
     usefully; they are scoped by resource to the reserved role prefix and the reserved
     policy ARNs.
   - **Policy writes** (`CreatePolicy`, `CreatePolicyVersion`, `DeletePolicy`,
     `DeletePolicyVersion`, `SetDefaultPolicyVersion`, `TagPolicy`, `UntagPolicy`), with
     no boundary condition, scoped by resource to the reserved policy ARNs:
     `arn:<partition>:iam::<account>:policy<reserved path>*` (the same form as the
     adoption ARN of requirement 5; a policy path starts and ends with `/`), where the
     reserved path is a
     policy path kept for application policies (proposed `/<prefix>-oam-apps/`). Every
     ACK `Policy` that a trait or component emits (`component-iam-policy`, the OAP
     components, the workshop `aiops-agent` chart) sets `spec.path` to it; its name
     stays the name of the shared rule (section 4.1). `spec.path` exists in the upstream
     `iam-controller` v1.14.0 `Policy` spec (measured on the CRD; to verify on the
     managed capability). The Crossplane path keeps its names and paths.
   - **Pod Identity associations** (the `eks` `PodIdentityAssociation` of the
     `aws-service-identity` trait and of the `service-account` component, routed to the
     apps role by requirement 5): `eks:CreatePodIdentityAssociation`,
     `eks:DescribePodIdentityAssociation`, `eks:UpdatePodIdentityAssociation`,
     `eks:DeletePodIdentityAssociation`, `eks:ListPodIdentityAssociations`,
     `eks:TagResource`, `eks:UntagResource` and `eks:ListTagsForResource`, the calls the
     controller makes for this kind (measured in the upstream `eks-controller` v1.29.2,
     `pkg/resource/pod_identity_association` and `pkg/tags`; to verify on the managed
     capability), scoped by resource to the install's clusters and their Pod Identity
     association ARNs. EKS also requires `iam:PassRole` from the principal that creates
     the association (EKS User Guide, "Assign an IAM role to a Kubernetes service
     account", prerequisites); an update that changes the role passes it again
     (inferred). The apps role gets `iam:PassRole` only on roles under the prefix
     reserved for application roles, with `iam:PassedToService` equal to
     `pods.eks.amazonaws.com` (the service value to verify in the IAM and EKS
     references before the code is written). It has no `iam:PassRole` on the pipeline
     prefix nor on any other role; the `cicd-pipeline` association goes through
     `<prefix>-cluster-mgmt-eks-pipeline` (requirement 5). The implementation PR adds a
     render test that the role of each rendered `PodIdentityAssociation` is the `Role`
     rendered by the same Application.
   A policy under the reserved path can hold any statement. Of the roles that
   application namespaces can reach (the apps role and the two pipeline roles of
   requirement 5), none can attach it to a role without the platform boundary, so through them its
   effective permissions are bounded by the boundary. Platform roles that application
   namespaces cannot reach (the hub `<prefix>-cluster-mgmt-iam` role, the capability
   role) are not bound by this rule. Every ACK `Role` that a trait or component emits sets
   `spec.permissionsBoundary` to that boundary (the field exists in the upstream
   `iam-controller` v1.9.0 and v1.14.0 `Role` specs; to verify on the managed
   capability). The boundary policy and its content are the scope of #1330, which also
   covers the roles created on the Crossplane path.
7. **Checks**, added to the least-privilege criterion besides "no AccessDenied":
   - render test: every ACK `Role` rendered by an OAM definition carries
     `permissionsBoundary`, every ACK `Policy` rendered by an OAM definition or by the
     workshop `aiops-agent` chart carries the reserved `spec.path`, and every selector
     rendered for an application namespace names the role of requirement 5 for the
     groups and kinds it lists; mutations removing any of the three fail;
   - policy-document test of the apps role and of `<prefix>-cluster-mgmt-iam-pipeline`:
     no statement on a policy action (`CreatePolicy`, `CreatePolicyVersion`,
     `DeletePolicy`, `DeletePolicyVersion`, `SetDefaultPolicyVersion`, `TagPolicy`,
     `UntagPolicy`) carries an `iam:PermissionsBoundary` condition, every statement on
     them has the reserved policy ARNs as its only resource, built from the same
     reserved-path value as the `cicd-pipeline` adoption ARN (requirement 5), and every
     allow on a role
     action that supports the key carries it; the `iam:PolicyARN` values of the
     `AttachRolePolicy` statement are the reserved policy ARNs plus the named AWS managed
     list for the apps role, and the reserved policy ARNs alone for
     `<prefix>-cluster-mgmt-iam-pipeline`, with
     no `arn:<partition>:iam::aws:policy/*` wildcard; mutation: adding the boundary
     condition to `CreatePolicy` fails, and so does widening its resource to `policy/*`,
     replacing the list with the wildcard, or adding `AmazonDynamoDBFullAccess` (or any
     AWS managed ARN) to `<prefix>-cluster-mgmt-iam-pipeline`;
   - policy-document test of the apps role and of `<prefix>-cluster-mgmt-eks-pipeline`
     for Pod Identity associations: both carry the association actions of requirement 6;
     the apps role's `iam:PassRole` statement has the reserved application role prefix
     as its only resource and the `iam:PassedToService` condition, and the `eks`
     pipeline role's has the pipeline prefix as its only resource and the same
     condition; mutations: widening either resource to `role/*`, adding the pipeline
     prefix to the apps role's statement, dropping the condition, or dropping
     `iam:PassRole` from either role fails;
   - attach render test: render the `AppmodService` RGD instance with DynamoDB enabled
     (the Rust workshop module's values) and every OAM definition that emits an ACK `Role`,
     collect every ARN in their `spec.policies`, and evaluate each one against the
     `AttachRolePolicy` statement of the apps role (and of the pipeline role for
     `cicd-pipeline`) with an IAM policy evaluator offline (for example the
     `iam:PolicyARN` `ArnLike` match reimplemented in the test, cross-checked once by
     `iam simulate-custom-policy`): `arn:aws:iam::aws:policy/AmazonDynamoDBFullAccess`
     from `appmod-service.yaml:216-217` is allowed on the apps role, and every ARN of the
     `cicd-pipeline` `Role` is a reserved policy ARN; a second test collects every
     `arn:aws:iam::aws:policy/` ARN in the scope of requirement 6 (the kro manifests except
     `manifests/eks/`, the kubevela templates, `platform/oam/definitions/`) and fails unless
     the apps role list equals that set; mutations: dropping `AmazonDynamoDBFullAccess`
     from the list fails the first test, adding an AWS managed ARN to an RGD in the scope
     without listing it fails the second, and adding one under `manifests/eks/` (for
     example in `rg-eks.yaml`) does not fail it;
   - RBAC render test: the subjects with write verbs on `iamroleselectors`, on ACK `iam`
     kinds and on `eks.services.k8s.aws` `AccessEntry` and `PodIdentityAssociation` in
     application namespaces
     (including those that hold a `cicd-pipeline` instance), and on the labels of
     those namespaces (`patch` on `namespaces`), are exactly the platform identities;
   - project render test: the Argo CD project rendered by each Backstage template lists
     only the kinds that template renders, lists in `sourceRepos` exactly the repos of
     that template instance and no `'*'` (for `cicd-pipeline`, the application repo of
     the skeleton Applications is included), and
     denies every namespace of the platform list (except `argocd` for the `Application`
     kind in the `cicd-pipeline` project); the `cicd-pipeline` skeleton's Applications
     name that project; an `s3-bucket` render with `namespace: aiops-agent` is refused by
     the template's parameter check, and the project rendered with it gives no allowed
     destination; mutations: a kind outside that set, a deny entry removed, or a
     skeleton Application naming `spoke-workloads` fails, and so does a `cicd-pipeline`
     project without the application repo in `sourceRepos`;
   - Argo CD Application admission test (server-side dry run in `argocd`, under the Argo
     CD application controller identity, with a tracking parent that is a template
     Application): an `Application` naming project `platform`, `spoke-workloads` or
     `default`, or another template's project, is refused, and so is one carrying
     `spec.syncPolicy.managedNamespaceMetadata`; the same Application naming
     `<parent>-project`, without that field, is accepted; a child of a platform
     Application from the parameter list naming `platform` is accepted; mutations: the
     rule removed fails, and turning it into a deny list of named projects fails the
     `default` case;
   - Application admission test: an `Application` that names a type outside the allowed
     list is rejected (server-side dry run), both as a direct request and under the
     Argo CD identity, and one with allowed types is accepted; mutation: the rule removed,
     or an excluded built-in from requirement 4 added to the list, fails;
   - shipped-Application test: every `core.oam.dev` `Application` shipped in the repo
     (`applications/**`, the Backstage skeletons, the workshop charts) and in OAP is
     accepted by the rule in the namespace it targets (server-side dry run), or that
     namespace is on the platform list, including the
     OAP AgentCore examples rendered on `ack` (for example
     `platform/oam/examples/example-agent-with-browser.yaml`) together with the selectors
     they emit; mutation: dropping one used type from the list fails;
   - IAM admission test, server-side dry run, both as a direct request and under the
     Argo CD identity, in a namespace that carries no label, `default` included, and in
     a namespace created by a Backstage template; the same objects in a namespace of the
     platform list are not checked; mutations: either rule removed fails, and scoping
     either rule by a namespace label fails the `default` case.
     - Accepted: one compliant selector case per API group (`iam`, `eks`,
       `bedrockagentcorecontrol`, and, from appmod-1b, `rds`, `ec2`, `s3`, `dynamodb`
       and the groups of the kro RGDs); in a pipeline namespace, the `eks` selector
       listing exactly `AccessEntry` and `PodIdentityAssociation` and naming
       `<prefix>-cluster-mgmt-eks-pipeline`, the `iam` `Role` selector
       naming `<prefix>-cluster-mgmt-iam-pipeline`, the `iam` `Policy` selector naming
       the apps role, and an ACK `Role` under the pipeline prefix with the boundary; an
       ACK `Role` under the reserved prefix with the boundary.
     - Rejected: a selector naming a role other than the one requirement 5 maps for the
       groups and kinds it lists (for `PodIdentityAssociation` in a pipeline namespace,
       both roles above are accepted), including the `eks` `AccessEntry` selector naming the
       apps role; a selector listing a group with no mapped role; either pipeline role named
       outside a pipeline namespace; a selector naming a pipeline role whose
       `resourceTypeSelector` is a whole group (`kind: ""`) instead of exact kinds (`eks`
       `AccessEntry` and `PodIdentityAssociation`, or `iam` `Role`); an ACK `Role` without the platform boundary; an ACK
       `Role` outside the reserved prefix, or under the pipeline prefix outside a
       pipeline namespace.
   - live check (section 11.3, step 2): IAM policy simulations show that the apps role
     is denied role creation without the boundary, outside the prefix and under the
     pipeline prefix, and boundary removal; that it is allowed `CreatePolicy` and
     `CreatePolicyVersion` on a reserved policy ARN and denied them outside it, and
     allowed `AttachRolePolicy` of `AmazonDynamoDBFullAccess` (the listed AWS managed
     policy) to a bounded role under the reserved prefix and denied it for an unlisted AWS
     managed policy (for example `AdministratorAccess`) and for a customer policy outside
     the reserved ARNs; that `<prefix>-cluster-mgmt-iam-pipeline` is denied
     `AttachRolePolicy` of `AmazonDynamoDBFullAccess` and of any other AWS managed policy,
     and allowed it for a reserved policy ARN; and, live, that an ACK `Policy` of a trait reaches
     `ACK.ResourceSynced` and that changing its document creates a new policy version;
     that `<prefix>-cluster-mgmt-iam-pipeline` is denied role creation without the
     boundary or outside the pipeline prefix; and that
     `<prefix>-cluster-mgmt-eks-pipeline` is denied an access entry for a principal
     outside the pipeline prefix; that the apps role is allowed `iam:PassRole` of a role
     under the reserved prefix to `pods.eks.amazonaws.com` and denied it for a role under
     the pipeline prefix, and that `<prefix>-cluster-mgmt-eks-pipeline` is denied it
     outside the pipeline prefix; and, live, that a trait's `PodIdentityAssociation` and
     a `cicd-pipeline` one reach `ACK.ResourceSynced`; the workshop workloads still run
     with no AccessDenied.

This answers point 7 of the review on #1348 and the IAM part of #1348 open question 6;
section 15, point 9 keeps the open part (selector name collisions).

## 9. Backstage templates

| Template | `kind-crossplane` | ACK path |
|---|---|---|
| `s3-bucket` (OAM Application with the `s3-bucket` component) | unchanged | unchanged skeleton; the ACK `s3-bucket` definition (#1348 L5, section 8) creates an ACK `Bucket`. appmod-1b makes the catalog entry backend-neutral: the template name `s3-bucket-template-crossplane` (`platform/backstage/templates/s3-bucket/template.yaml:4`) becomes `s3-bucket-oam-template`, and the title (`:5`) and description (`:6`, "Create S3 bucket using OAM and CrossPlane") say that the backend follows the target cluster. No file on `main` references the old name (measured); a bookmarked link to the old template page stops resolving, and on an upgraded install the old `s3-bucket-template-crossplane` entity can stay listed as an orphan next to the new one, since the repo sets no `catalog.orphanStrategy` (inferred); the appmod-1b PR notes both. `s3-bucket-ack-kro` / `s3-bucket-ack-kubevela` stay as they are |
| `rds-cluster` (`rds.aws.upbound.io` objects in `platform/backstage/templates/rds-cluster/skeleton/manifests/rds-crossplane.yaml`) | OAM skeleton; the Crossplane `rds-cluster` definition renders the same `rds.aws.upbound.io` objects as the skeleton does today. Today they differ (measured): the skeleton names `<name>-rds-subnetgroup`, `<name>-rds-cluster`, `<name>-rds-clusterinstance` and writes `<name>-rds-cluster-password` and `<name>-rds-cluster-secret` in the template's `namespace`; the component (`gitops/addons/charts/kubevela/templates/components/rds-cluster.yaml`) names `<name>-subnetgroup`, `<name>-cluster`, `<name>-clusterinstance` and writes `<name>-cluster-password` and `<name>-cluster-connection` in `vela-system`. appmod-1b therefore adds optional parameters to the `rds-cluster` component: `secretNamespace` (default `vela-system`), a name prefix inserted before `subnetgroup`, `cluster`, `clusterinstance` and `cluster-password`, and in the two refs (`dbSubnetGroupNameRef`, `clusterIdentifierRef`) (default empty) and `connectionSecretName` (default `<name>-cluster-connection`). With the defaults the component's `crossplane` render is identical to `main`; the new skeleton passes `rds-`, the template's `namespace` and `<name>-rds-cluster-secret`, which reproduce today's object names, secret names and secret namespace | appmod-1b replaces the skeleton with an OAM Application that uses the `rds-cluster` component, as `s3-bucket` does, passing the template's `name`, `region` and `subnetIds` (the component's parameters `region` and `subnetIds`); the ACK `rds-cluster` definition (#1348 L5) renders the `RelationalDatabase` instance (section 7). The ACK definition ignores the three new parameters (`secretNamespace`, the name prefix, `connectionSecretName`): the RGD names its objects and its `ExternalSecret` from its own fields |
| `eks-cluster-template` (merges a spoke entry into `fleet/spoke-values/tenants/<tenant>/kro-clusters/values.yaml`) | unchanged | appmod-3 writes `enable_crossplane_aws: "false"` for kro-ack spokes (section 10) |
| `platform/backstage/customtemplates/ddb-table` | unchanged | already renders a `kro.run` resource; its `type: dynamodb-table` is the Backstage catalog type, not the OAM component |

Templates that go through an OAM component follow the component's backend on the target
cluster, so the catalog needs no backend flag. Templates that emit `*.upbound.io` objects
themselves go through the OAM component instead: `rds-cluster` is the only one today.
The OAM skeleton is the L5 step; #1348 L11d later moves the template to an RGD.
The Argo CD apps of both templates target the hub (`destination.name` is the System entity's
`hub_cluster_name`, `platform/backstage/templates/rds-cluster/template.yaml:78,104` and
`platform/backstage/templates/s3-bucket/template.yaml:91,120`), so the ACK set applies
only on a hub that carries the L5 flag (`control-plane` or `overlays/clusters/<hub>`, the
places where #1348 sets flags). A workshop hub after L9 has no L5 flag (section 10), so these templates
keep Crossplane there: `rds-cluster` works because the hub keeps the Crossplane `rds`
provider (section 12); `s3-bucket` stays unreconciled, as today, because no Crossplane S3
provider is installed (#1348 inventory), until the hub carries the L5 flag.

## 10. #1393: stop installing Crossplane on kro-ack spokes

- `crossplane` and `crossplane-base` select only on `enable_crossplane In [true]`
  (selectors at `gitops/addons/registry/platform.yaml:14` and `:53`), with no `provider`
  term.
- Where the label comes from on kro spokes (measured on `main`):
  - **Default path** (`createArgocdClusterSecret: "false"`, the default at
    `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml:73` and
    `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks-vpc.yaml:56`): the RGD
    writes only identity labels (`clusterConfigK8sSecretFleet`, `rg-eks.yaml:753`; comment
    at `:751`). `enable_*` labels come from the fleet-secret chart, which merges
    `enabledAddons` from the overlays (`gitops/bootstrap/fleet-secrets.yaml:119-121` for the
    base tree, `:127-129` for the fleet-config overlay, merged last). The shared
    `gitops/overlays/environments/dev/enabled-addons.yaml:27` and
    `gitops/overlays/environments/prod/enabled-addons.yaml:22` set `crossplane: true`.
  - **Fallback path** (`createArgocdClusterSecret: "true"`): the `argocdSecret` resource
    (`rg-eks.yaml:530`, `includeWhen` at `:536`) stamps `enable_crossplane` from the RGD
    schema (`:164-165`, labels at `:576-577`; default `"true"` at `rg-eks-vpc.yaml:150-151`).
- The switch is #1348 batch **L9**: `crossplane: false`, `crossplane_aws: false`,
  `abstractions: false` and the L2/L3/L5 flags `true` (L2 is `oap_ack_identities`, read by
  OAP) in the workshop overlay
  `workshop/overlay/overlays/environments/{dev,prod}/enabled-addons.yaml`, which the
  fleet-config side merges last for spokes. The shared `gitops/overlays/environments/*`
  files are not changed, so `kind-crossplane` spokes that read them keep
  `crossplane: true`. As #1348 notes, the workshop overlay applies to every workshop
  install; that is acceptable while the workshop ships `kind-kro-ack` only. If the workshop
  ever ships another provider, the switch moves to a provider-keyed override (for example
  `overlays/clusters/<spoke>/addon-overrides.yaml` written by the `kind-kro-ack` install).
  On the fallback path, the same values go in the `addons` map of the spoke entry of the
  `kro-clusters` values (`fleet/spoke-values/tenants/<tenant>/kro-clusters/values.yaml`,
  for example `gitops/fleet/spoke-values/tenants/workshop/kro-clusters/values.yaml`),
  which `gitops/abstractions/kro/kro-clusters/templates/clusters.yaml:220-222` passes
  unchanged to the claim: both `enable_crossplane: "false"` and
  `enable_crossplane_aws: "false"` (steps below), because the fallback `argocdSecret`
  otherwise inherits the RGD default `enable_crossplane: "true"` (`rg-eks-vpc.yaml:150`)
  and keeps Crossplane installed. The `kro-clusters` chart has no key of its own for them.
- As #1348 L9 states, the hub reads `control-plane` and is not affected: appmod-3 does not
  change `workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml`.
- Order on a kro-ack spoke, in two steps. Step 1 (L9): no `*.upbound.io` CR left
  (`kubectl get managed -A` empty), then `crossplane: false` and `crossplane_aws: false` in
  the overlay (default path) **and** `enable_crossplane: "false"` in the spoke claim
  (fallback path), so that Crossplane is uninstalled on both paths. Step 2 (bridge): remove
  the bridge Pod Identity (`rg-eks.yaml:1749`) by setting `enable_crossplane_aws: "false"`
  in the spoke claim, which is what the bridge condition reads (`rg-eks-vpc.yaml:151`,
  relayed at `:328`). Spokes get the claim's `addons` from the spoke entry of the
  `kro-clusters` values above (`clusters.yaml:220-222`). The shipped file is
  `clusters: {}`; two writers add spoke entries, and appmod-3 changes both, writing
  `enable_crossplane: "false"` in step 1 and `enable_crossplane_aws: "false"` in step 2:
  - `workshop/Taskfile.yaml` `spokes:enable-kro` (task at `:4096`, `yq` write at
    `:4187-4204`) writes the workshop spokes without `addons`, so the RGD defaults
    `"true"` apply today to both flags. appmod-3 adds both keys to that entry.
  - The Backstage `eks-cluster-template` writes the spoke it creates with
    `enable_crossplane: "true"` and `enable_crossplane_aws: "true"` hard-coded
    (`platform/backstage/templates/eks-cluster-template/template.yaml:230-231`). appmod-3
    writes both as `"false"` there for kro-ack spokes, or wires the existing form
    parameters `enableCrossplane` and `enableCrossplaneAws` (`:129-138`, default `true`) to
    those lines with defaults that follow the L9 switch; the choice is made in the
    appmod-3 PR. Either way both keys change, not only `enable_crossplane_aws`.

  The `enable_crossplane: "true"` and `enable_crossplane_aws: "true"` lines of
  `cluster-providers/kind-kro-ack/Taskfile.yaml:1256-1257` are in the hub claim
  (`hub:claim`), not in a spoke claim. Removing the bridge first would leave the
  still-installed providers without credentials. #1348 lists the bridge as "cut last"; this
  document keeps that order.
- Removal gate: Crossplane is removed from a cluster only when **no enabled addon on that
  cluster renders a `*.upbound.io` object**. This is wider than the real gaps of section 3:
  `karpenter` and `observability-aws` are covered by ACK in principle but have no ACK
  support yet (#1348 batches L3 and L4), and they are opt-in on any cluster. RBAC rules
  that only name upbound API groups (`eks-capabilities-rbac`, `podidentity-pod-restart`)
  are not objects of those kinds and do not block the removal.
- `kind-crossplane`, and any cluster without the capability label, keep
  `enable_crossplane: "true"` and all their providers. A render test pins this.
- Gate: the workshop path must pass on a kro-ack spoke without `crossplane-system`
  (section 11.3, step 6).

## 11. Non-regression contract and tests

### 11.1 Contract

1. For every known label value without the capability label (`kind-crossplane`, absent, empty,
   `terraform` and `byoc` before their prerequisite PR), with or without the batch flag,
   the helm and CUE render of every touched chart and definition is byte-identical to
   `main`, except the intended relay change of appmod-0 (section 5.2, consumer 6).
2. With `provider=kro-ack`, `capability_ack: "true"` **and the #1348 batch flag set** (and with `terraform` or
   `byoc` once their prerequisite PR makes them write the capability label), the render is the
   ACK render. Only the objects of the real gaps may stay upbound, and a test lists exactly
   which. With `provider=kro-ack` and the flag unset, the render is identical to `main`.
3. Every PR carries render tests of both backends for each chart it touches, with six
   label values (`kind-crossplane`, absent, present and empty, `kro-ack`, `terraform`,
   `byoc`), each with the batch flag absent and set (the #1348 L1 matrix, extended to the
   six values), and `kro-ack` with and without the capability label. The empty value is what kro spokes of an unlabelled hub carry today
   (`gitops/abstractions/kro/kro-clusters/templates/clusters.yaml:90`).
4. Mutations that break one path must fail at least one test: inverted condition, upbound
   object removed, ACK object removed, AWS name changed, an unknown label value rendered
   as `crossplane` instead of failing (section 4.2), `terraform` or `byoc` sent to ACK
   before their prerequisites, `kind-crossplane` sent to ACK, `kro-ack` sent to ACK with
   the flag unset, a backend expression that tests the `provider` name instead of the
   capability label. The PR body lists the
   mutations tried.
5. The PR body states the tested scope per provider: `kind-kro-ack` and `kind-crossplane`
   live; `terraform` and `byoc` by render only until their prerequisites exist.

### 11.2 Tests per PR (appmod)

| PR | Tests |
|---|---|
| appmod-0 | each of the six consumers of section 5.2 gives the same result for the six values; the `kro-clusters` render of a spoke without `provider` carries the hub value; mutations: writing `kro-ack` on `kind-crossplane` fails, dropping the relay at `gitops/bootstrap/clusters-kro.yaml:106` fails |
| appmod-1 (traits, `service-account`) | CUE render of both definition sets, with the definition-shape checks of section 8 (one definition per name, parameter parity, `cue vet` mutation); `crossplane` render identical to `main` (claim + `RolePolicyAttachment`), including `kro-ack` with the L5 flag unset; the ACK render emits a local `IAMRoleSelector` with a `resourceLabelSelector` that matches only the trait's resources; mutation: computing the value from `identityBackend` (no flag) fails; mutation: dropping `policyRefs` fails the test that compares with `accessFor`; dropping the claim on `crossplane` fails; a selector without `resourceLabelSelector` fails; the mixed-flag matrices of section 4.1 at stage 1 (the six rows with `enable_agent_core`, including the two render-error rows, and the eight rows without, Policy and attachment on one engine, for the `component-iam-policy` producer and the shipped workshop `aiops-agent` Application; OAP producers recorded as not covered) with its five mutations; the workshop `aiops-agent` chart rendered with `oamIamBackend` `crossplane` (identical to `main`) and `ack` (an ACK `Policy` with the same object name, AWS name and document, its local selector, and no `iam.aws.upbound.io` object), and its unknown-provider failure; the `aiops-agent` one-selector-per-object test of section 4.1 (the narrowed `incident-bridge-iam` and `incident-bridge-eks` selectors, the trait and `eks-read-access` selectors, the labelled incident-bridge objects and spoke `AccessEntry` objects) with its two mutations; cross-repo key test: the `oamIamBackend` expression of the appmod KubeVela entry and `global.oamIamBackend` of the OAP registry, at a pinned OAP commit, read the same labels (`enable_oam_ack` and `capability_ack`) with the same known-value list; mutations: a different L5 key in one repo fails, and one repo reading the flag while the other reads the capability label only fails; the section 8.1 checks |
| appmod-1b (components, templates, RDS) | definitions rendered with the six values, with the definition-shape checks of section 8; `kind-crossplane` identical to `main`; the `crossplane` render of the `rds-cluster` component with its new parameters unset is identical to `main`; the `crossplane` render of the new Backstage `rds-cluster` skeleton through the component gives the same `rds.aws.upbound.io` objects (names, `forProvider`, secret names and namespaces) as today's `rds-crossplane.yaml`, and a mutation that drops the parameters fails it; the Backstage `rds-cluster` skeleton renders only an OAM Application of type `rds-cluster` (no `apiVersion` outside `core.oam.dev`); ACK definitions of `s3-bucket`, `dynamodb-table` and `rds-cluster` (#1348 L5) renders no `*.upbound.io` object; the Rust KubeVela application (`applications/rust/deployment/templates/kubevela/application.yaml`) renders no `*.upbound.io` object on ACK; mutation: RDS ACK output without its local selector fails; a Backstage skeleton that emits a `*.upbound.io` object itself fails; the `AppmodService` and `cicd-pipeline` RGD instances render selectors that name the roles of section 8.1 requirement 5 and ACK `Role` objects with the platform boundary and the reserved prefix (the pipeline prefix for the `cicd-pipeline` principal `Role`, through `<prefix>-cluster-mgmt-iam-pipeline`; the `cicd-pipeline` `iam` selector split by kind, `Role` to that role and `Policy` to the apps role), and both pass the requirement 5 admission rule in an application namespace (server-side dry run); mutation: an RGD `Role` without the boundary fails; the attach render test of section 8.1, requirement 7, on the `AppmodService` instance of the Rust workshop module; the `cicd-pipeline` adoption-ARN test of section 8.1, requirement 5 (ARN equals path plus name, with its two mutations), and its `eks` selector rendered with exactly the `AccessEntry` and `PodIdentityAssociation` kinds naming `<prefix>-cluster-mgmt-eks-pipeline` |
| appmod-2 (AgentCore management role, the AgentCore part of #1348 L1b) | role and its selectors in the hub namespace (and spoke namespace if needed), no (namespace, API group) pair covered twice (#813); no new selector rendered on `kind-crossplane`; no namespace-label selector for application namespaces |
| appmod-2b (Grafana RGD exclusion) | kro-ack spoke without `grafana/**`, hub and `kind-crossplane` unchanged; mutation: exclusion applied to the hub fails |
| appmod-3 (#1393, #1348 L9) | fleet-secret render of a spoke with the shared `gitops/overlays/environments/*` alone (keeps `enable_crossplane`) and with the workshop overlay on top (no `enable_crossplane`); `kro-clusters` claim with and without `enable_crossplane_aws: "false"` (bridge resources present or absent); test that pins `enable_crossplane: "true"` on `kind-crossplane` and on a cluster without label; test that renders every addon enabled for a kro-ack spoke and asserts zero objects with a `*.upbound.io` `apiVersion`; the spoke entries written by `spokes:enable-kro` and by the Backstage `eks-cluster-template` (rendered with the L9 switch) carry `enable_crossplane: "false"` after step 1 and also `enable_crossplane_aws: "false"` after step 2; the fallback `argocdSecret` rendered from each entry carries `enable_crossplane: "false"` (no inherited `"true"`), and the `kro-clusters` claim rendered after step 2 has no bridge resource; the workshop `control-plane` overlay is unchanged; mutations: removing `enable_crossplane` on `kind-crossplane` fails, enabling `karpenter` on the spoke without its ACK support fails the zero-upbound test, keeping either hard-coded `"true"` (`enable_crossplane` or `enable_crossplane_aws`) in `eks-cluster-template` fails, dropping `enable_crossplane: "false"` from `spokes:enable-kro` fails the fallback-path test |

### 11.3 Live test plan

Each batch is validated before merge on a **kind-kro-ack** test install and on a
**kind-crossplane** install, from the same build. The one exception is the flag-pair
cases of step 2, which run on the stage 4 pair of section 4.1 and gate L5 stage 2 instead
of a merge. `terraform` and `byoc`: render only until
their prerequisites exist, then one install of each.

0. kind-crossplane: rendered charts equal `main`; every touched Argo CD application
   `Synced/Healthy`; an OAM application with `agentcore-browser` and `agentcore-memory`
   starts and calls the service; with guardrails on, `Guardrail` and `GuardrailVersion`
   ready through `provider-aws-bedrock`; `enable_crossplane` present and
   `crossplane-system` complete.
1. kind-kro-ack: fresh install on the build carrying the batch, guardrails off then on
   (switching follows #1348: fresh install, no in-place switch).
2. With the batch flag of #1348 set before the install: every ACK CR of the batch has
   `ACK.ResourceSynced` true, no upbound object of the batch exists, the OAM workload of
   the batch starts and calls the service; for L5, the IAM policy simulation of section 8.1
   gives the expected denials. For appmod-1 the install has no `agent_core` (a non-default
   overlay), so rules 2 and 3 of section 4.1 do not refuse it, and the workload uses only
   appmod producers: an OAM Application whose component carries the
   `component-iam-policy` and `aws-service-identity` traits (`accessFor` naming that
   Policy), with no `agentcore-*` component, and whose pod calls the AWS API that the
   Policy allows with no AccessDenied. The
   step 0 workload with `agentcore-browser` and `agentcore-memory` runs in step 2 from
   OAP-3 on, on an install with `agent_core` and L5 and L7 set (rules 1 and 2).
   - Flag pairs (section 4.1), on two more fresh installs. (a) L5 and L7 together on an
     AgentCore install (`enable_agent_core`): an OAM Application with `agentcore-memory`,
     `eks-read-access` and an `aws-service-identity` trait whose `accessFor` names both
     starts, and its pod calls both services with no AccessDenied; with `aiops_agent`
     enabled, the shipped workshop `aiops-agent` Application, unchanged, becomes Healthy:
     `eks-read-mcp` lists the fleet clusters and the agent reads and writes its memory,
     with no AccessDenied. (b) L5 alone on an install without `agent_core` (a
     non-default overlay, since the shipped overlays enable it): the same Application
     without `agentcore-memory` starts and calls the EKS API with no AccessDenied, and an
     Application with `agentcore-memory` is refused. The two
     render-error rows of section 4.1 are checked by render only. Both cases run on the
     stage 4 pair of section 4.1, which exists only after appmod-1, OAP-2 and OAP-3
     merge: they gate L5 stage 2 (section 4.4), not the merge of appmod-1.
3. Same build with the flag unset: render and objects as on `main`.
4. Guardrails on: the guardrail exists, agent-gateway reads its version, a blocked prompt
   returns the blocked message.
5. Rollback as defined in #1348: previous revision restored, fresh install, no residue.
6. Workshop path on a kro-ack spoke without Crossplane: the Rust module deployed by kro
   `AppmodService` (DynamoDB, IAM, Pod Identity through ACK), and the Java module KubeVela
   tab with `service-rollout` and `path-based-ingress` only. The Rust KubeVela application
   (`applications/rust/deployment/templates/kubevela/application.yaml`, with
   `aws-service-identity`, `dynamodb-table` and `component-iam-policy`), which is
   Crossplane-backed on `main` and not deployed by the workshop, works on the ACK path
   (#1348 L5): ACK `Table`, `Role`, `Policy` and `PodIdentityAssociation` reach
   `ACK.ResourceSynced`, the pod gets its credentials, and no `*.upbound.io` object is
   created. With the L5 flag set, this step runs from appmod-1b on: the Rust KubeVela
   application needs the appmod-1b `dynamodb-table` definition, and before appmod-1b
   rule 5 of section 8.1 refuses the `AppmodService` selectors (scope paragraph of
   section 8.1).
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
devlake (partly: devlake also has the ACK RDS path). `karpenter` and `observability-aws`
are opt-in on spokes too, so the removal gate of section 10 applies to them there.

## 13. PR split

Order: the table order is the merge order, except where "Depends on" says otherwise.

| # | Repo | #1348 batch and flag | Content | Depends on |
|---|---|---|---|---|
| appmod-0 | appmod | none (outside #1348; extends the L1 matrix to the six label values) | every provider writes `provider: <name>`; `kind-kro-ack` and its kro spokes also write `capability_ack: "true"` (section 5.2) | none |
| OAP-1 | OAP | L1 plumbing and L2 `oap_ack_identities` | the three registry values `global.awsBackend` (L2), `global.agentcoreBackend` (L7) and `global.oamIamBackend` (L5) = capability label **and** the batch flag, and the ACK identities of the OAP charts on `awsBackend`; fresh-install switching only (companion design, section 11) | none: its registry test renders synthetic labels, so it needs no appmod PR |
| appmod-1 | appmod | L5 `oam_ack` (key proposed, section 4) | ACK definition set of the `aws-service-identity` and `component-iam-policy` traits and of the `service-account` component (#1348 L5, section 8), with the shared contract and the generator change; the spike of section 8 comes first, on `oamIamBackend` (capability label and L5 flag, section 4.1); the workshop `aiops-agent` chart's `eks-read-access` producer on the same value, computed in its registry entry (section 4.1); init container on the ACK condition; local selectors with `resourceLabelSelector` naming the role of requirement 5 for their API groups, roles with `permissionsBoundary`, tenant RBAC, Backstage project kinds and the Application and IAM admission rules (section 8.1); unknown-provider guard in the charts (section 4.2); known-value check added to `identityBackend` (section 4.3) | appmod-0, OAP-1 (stage 1 of section 4.1 pins OAP at OAP-1 or later, for the cross-repo key test), #1348 L1, #1330 (boundary policy) |
| appmod-1b | appmod | L5 `oam_ack` | ACK definitions of `s3-bucket`, `dynamodb-table` (`ddbtable-component`), `rds-cluster` (#1348 L5) and `rds-cluster-mysql`, in the set of section 8, each with its local selector; the `rds`, `ec2`, `s3` and `dynamodb` roles and their requirement 5 mapping, and the move of the `AppmodService` and `cicd-pipeline` selectors to those roles (with the `<prefix>-cluster-mgmt-eks-pipeline` role for the pipeline access entries and the `<prefix>-cluster-mgmt-iam-pipeline` role for the pipeline principal `Role` under the pipeline prefix) and of their ACK `Role` objects to the platform boundary and reserved prefix (the `AppmodService` `Role` keeps its `AmazonDynamoDBFullAccess` attachment, on the named AWS managed list of section 8.1, requirement 6), and the pipeline-namespace label written by the `cicd-pipeline` template (section 8.1, requirement 5); RDS wiring (section 7); Backstage `rds-cluster` skeleton through the OAM `rds-cluster` component; `s3-bucket` template renamed `s3-bucket-oam-template`, with a backend-neutral title and description (section 9); the Argo CD projects of the `s3-bucket` and `rds-cluster` templates list only the kinds they render (section 8.1, requirement 3) | appmod-1 |
| appmod-2 | appmod | the AgentCore part of #1348 L1b; the rest of L1b (the conditional `prometheusservice` role, `mgmt-roles-verify.sh`, the multi-account trust) stays in #1348 | `<prefix>-cluster-mgmt-bedrockagentcore` role (name proposed in #1348 L1b; Taskfile path proposed there, choice in review) and its selectors in the hub namespace (`multi-acct`) and, if needed, the spoke namespace (`kro-clusters`). No namespace-label selectors for application namespaces: traits and components emit local selectors (appmod-1, appmod-1b) | #1348 L0 (D5 go) |
| OAP-2, OAP-3 | OAP | L2 `oap_ack_identities` (OAP-2), L7 `oap_ack_agentcore` (OAP-3); their contract Policies follow L5 (section 4.1) | OAP-2: the `eks-read-access` producer and the observability identity trait; OAP-3: AgentCore on ACK (companion design, section 11); OAP-3 starts after OAP-2 | OAP-1; appmod-1 and appmod-1b (the apps role of section 8.1, and stage 2 of section 4.1 pins appmod at a commit with appmod-1); #1330. OAP-3 also: appmod-2 (the AgentCore management role, #1348 L1b, which requirement 5 of section 8.1 maps to the `bedrockagentcorecontrol` selectors) and the #1348 L0 D5 go |
| appmod-2b | appmod | L4 `observability_ack` (no #1348 batch names this exclusion; proposed under L4) | `grafana/**` excluded from `kro-manifests` on kro-ack spokes with the flag | live check |
| (in #1348) | appmod | L3 `karpenter_ack`, L4 `observability_ack` | ACK support in the `karpenter` and `observability-aws` charts (section 6), designed in #1348 | #1348 L1 |
| appmod-3 | appmod | L9 (workshop overlay, section 10), then the bridge removal | #1393: `crossplane: false` on kro-ack spokes of workshop installs and `enable_crossplane: "false"` in both writers of the spoke entry (`spokes:enable-kro` and the Backstage `eks-cluster-template`), then `enable_crossplane_aws: "false"` in both writers to remove the bridge (section 10); the hub's `control-plane` overlay is not changed, as #1348 L9. Adds to #1348 L9 the zero-upbound render test and the explicit bridge step (section 11.2) | L2, L3, L5, L6 (and L7 for OAP installs), as #1348 L9; workshop gate |
| later | appmod | none | `terraform`, then `byoc`, ACK prerequisites (section 5.3); the same PR makes the provider write the capability label (no computed `awsBackend` changes, in OAP or appmod) and adds the value to the provider test of `identityBackend` (section 4.3) | appmod-0 |

## 14. Risks

- **Label typo or new provider**: a value outside the known list fails the render of the
  cluster's backend values with an explicit error (section 4.2), so a new provider must
  add its value to the known list in the PR that introduces it. A provider that has ACK
  but does not write the capability label keeps Crossplane until it does. Each
  prerequisite PR writes the label and adds a render test for it.
- **Silent non-reconciliation**: ACK CRs in a namespace without an IAMRoleSelector are
  created and never reconciled, with no error. Every new namespace kind needs its selector
  and a test.
- **Selector overlap** (#813): two selectors with the same (namespace, API group) scope
  loop forever. The local selectors of the traits and components carry a
  `resourceLabelSelector`, and a render test fails on a duplicate scope. A selector that
  already takes a whole group in a namespace where a trait adds one (the `aiops-agent`
  `incident-bridge-iam` and `incident-bridge-eks` selectors) is narrowed by label on
  `ack`, and a test asserts exactly one match per object (section 4.1).
- **In-place switch of a live cluster**: not supported (#1348, "Switching on and rolling
  back"): OAP applications prune, so a switch would delete the Crossplane-managed IAM role
  while ACK recreates it. Switching is done on a fresh install, and rollback restores the
  previous revision and reinstalls. The companion OAP design uses the same model. An
  in-place handover (`Observe` and `deletionPolicy: Orphan` on the upbound objects before
  ACK adopts, plus the AgentCore ids for adoption, since AgentCore resources are identified
  by id, not name) is a possible future option, not designed here.
- **Switching before validation**: reusing the flag-less `identityBackend` for a batch
  would switch every new `kind-kro-ack` install when the PR merges. Every computed
  `awsBackend` reads its #1348 batch flag, and a render test with `kro-ack` and the flag
  unset pins the `main` render.
- **Backstage templates** that emit `*.upbound.io` objects themselves break silently on a
  cluster without Crossplane. Templates that emit upbound objects themselves go through the
  OAM component instead (`rds-cluster`, appmod-1b), so they follow the target cluster's
  backend; a render test fails on a skeleton that emits a `*.upbound.io` object.
- **Removing the bridge too early** leaves the Crossplane providers without credentials.
- **Policy and attachment on different backends**: the reference never resolves and the
  workload gets AccessDenied at runtime. All objects of the OAM IAM contract follow one
  value, from the L5 flag, in both repos; the mixed-flag matrix of section 4.1 pins it.

## 15. Open points

1. Settled: `awsBackend` uses the capability label `capability_ack` (written by `kind-kro-ack`
   and its kro spokes, section 5.2) **and** the #1348 batch flag
   (section 4); an unknown label value is an error (section 4.2); every backend value
   follows one rule (section 4.3); each flag goes through the stages of section 4.4. A
   provider writes the capability label in the PR that adds its ACK prerequisites. The L5 flag key
   (`oam_ack`) is a proposal, like the other #1348 flag names.
2. `byoc`: once the byoc install writes the capability label after its CRD check
   (section 5.3), a byoc install with the ACK CRDs takes ACK. Decided in the byoc
   PR; recommendation: refuse the install when the required CRDs are missing. The
   companion OAP design states the same.
3. Behaviour of the RDS RGD in an application namespace (only exercised through devlake).
4. Live state of the `amg-workspace` RGD and the `kro-manifests` application on a kro-ack
   spoke.
5. ACK capability or controllers on a `byoc` cluster, and the identity of the self-managed
   ACK controllers in the registry.
6. How to relay the `provider` label to Crossplane-composed spokes.
7. Trust of the `cluster-mgmt-*` roles towards the spoke capability role, for CRs
   reconciled on the spoke.
8. Exact IAM actions for the `<prefix>-cluster-mgmt-bedrockagentcore` role (name proposed
   in #1348 L1b), from the Service Authorization Reference.
9. Whether a trait or component can emit a scoped `IAMRoleSelector` safely: the object is
   cluster-scoped, and two applications of one namespace could collide on its name or
   overlap on `resourceTypeSelector` (in a pipeline namespace of section 8.1,
   requirement 5: an `eks` selector naming the apps role and the `eks` pipeline
   selector, which both list `PodIdentityAssociation`, or an `iam` selector naming the
   apps role and the `iam` `Role` selector; their `resourceLabelSelector` keeps them
   apart, and the one-match-per-object test of section 4.1 applies to them).
   Follows
   #1348 open question 6; sections 7 and 8 assume the answer is yes.
10. Whether the workshop hub should carry `oam_ack`, so that the `s3-bucket`
    template is reconciled there (section 9).
11. Settled for ACK: the backend expressions test the capability label
    `capability_ack: "true"` from appmod-0 on (sections 4 and 5.2), so adding a provider,
    or a `byoc` cluster with ACK, means writing one label instead of editing every
    expression in both repos. The list of provider names stays for the known-value check
    of section 4.2 and for `identityBackend` (section 4.3). The rest of the provider
    contract of #1348 (what else each provider supplies) stays open there.
12. Merge gate of each batch: replacing the manual live plan of section 11.3 with a
    continuous e2e run that installs each supported provider and then runs the same
    checks on all of them, as proposed on #1348. Settled in part: a green scheduled e2e
    run on `kind-kro-ack` and `kind-crossplane` is an entry criterion of stage 2
    (section 4.4), so a manual run never makes ACK the default. Until the run exists,
    the merge gate of each PR is section 11.3, run by hand from one scripted check list
    common to both providers. The account, ownership and quota questions are in #1348;
    they block only the move to stage 2.
