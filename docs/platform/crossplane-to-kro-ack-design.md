# Design: Migrate Crossplane to kro + ACK on the `kind-kro-ack` provider

Status: **PROPOSAL FOR REVIEW**. Design only, no code in this PR. Implementation lands as
separate, flag-gated PRs, one per batch (see [Batches](#batches)).

Scope: the `kind-kro-ack` cluster provider only. Crossplane and KubeVela stay as they are on
`kind-crossplane`, `byoc` and `terraform`.

Repositories: this repo (appmod-blueprints) and
[awslabs/open-agentic-platform](https://github.com/awslabs/open-agentic-platform) (OAP),
which `kind-kro-ack` installs on top of the platform.

Conventions used below:

- File paths are relative to the root of each repo. `oap/...` means the OAP repo. Line
  numbers are against `main` at `9c1454d4` (appmod) and `9483a5b` (OAP), and may drift.
- **Verified** means read in the code at those SHAs, or in upstream docs. **Hypothesis** means
  it still has to be confirmed, usually by a read-only check on a live hub (see
  [Live checks](#live-checks-batch-l0)). Facts about upstream ACK and kro controllers (CRD
  lists, enums, feature gates, resync period) were read in the upstream repos and docs, not
  re-checked against the version served by the managed capability; L0 does that. Nothing in
  this document has been tested on a live cluster yet.

Related: #813 (an `S3Bucket` RGD created `IAMRoleSelector`s with a duplicate scope, which put
ACK in a silent reconcile loop), #1233 (day-2 re-push of a spoke config: it explains why a spec
change of the `rg-eks` config node would overwrite keys of the pivoted hub config, and why
`omit()` is not available on managed kro),
`docs/platform/ack-pod-identity-design.md` (the `ack-pod-identity` model reused here).

## Contents

- [Context and motivation](#context-and-motivation)
- [Goals and non-goals](#goals-and-non-goals)
- [Scope](#scope)
- [Current state](#current-state)
- [Decisions](#decisions)
- [Target architecture](#target-architecture)
- [Backend flag: kro/ACK or Crossplane](#backend-flag-kroack-or-crossplane)
- [Batches](#batches)
- [KubeVela: a separate, last batch](#kubevela-a-separate-last-batch)
- [Test strategy and integration phases](#test-strategy-and-integration-phases)
- [kro and ACK limits, and workarounds](#kro-and-ack-limits-and-workarounds)
- [Risks](#risks)
- [Open questions](#open-questions)
- [Alternatives rejected](#alternatives-rejected)

## Context and motivation

On `kind-kro-ack`, the clusters themselves are already built with kro and ACK: the `rg-eks`
RGD creates the hub and the spokes, and every cluster gets EKS managed capabilities for ACK,
kro and Argo CD. Several addons have already moved to ACK: `ack-pod-identity`, the Keycloak
client-provisioner identity, the AIOps agent and the Rust application (`AppmodService` RGD).

Crossplane still runs on the hub and on the spokes, because the base overlays enable it for
every provider. It provisions the remaining AWS resources (observability, Karpenter, OAP
identities, AgentCore, the KubeVela components that emit `*.upbound.io` resources). This has
costs that ACK as a managed capability does not have:

- **In-cluster footprint.** Crossplane core and each `provider-aws-*` run as pods, with their
  own memory, RBAC, webhooks and credential bootstrap. ACK controllers run in the EKS-managed
  control plane; no controller pod runs in the cluster.
- **API budget.** With every managed resource activated, a fresh hub would create about 830
  Crossplane CRDs; `defaultActivations` already avoids 188 of them, so the hub still serves
  about 640 (comment in `gitops/addons/registry/platform.yaml:19-29`). ACK CRDs
  still count in the cluster API, so the gain comes from removing Crossplane CRDs and pods,
  not from ACK CRDs being free.
- **Operational load.** Provider pods have been OOMKilled during installs (the OAP AgentCore
  provider in particular), and install, settle and destroy in
  `cluster-providers/kind-kro-ack/Taskfile.yaml` carry Crossplane-specific steps.
- **Two provisioning models on one provider.** Contributors writing a new RGD or addon on
  `kind-kro-ack` have to choose between two IaC engines that do the same job.

## Goals and non-goals

Goals:

1. On new `kind-kro-ack` installations, provision AWS resources with ACK (driven by kro RGDs
   or Helm templates) instead of Crossplane, wherever an ACK controller exists.
2. Reach zero Crossplane on `kind-kro-ack` spokes, then on the hub when the remaining
   resources have a non-Crossplane home (see [L10](#l10-crossplane-off-on-the-hub-conditional)).
   For workshop installs this is L9. For OAP installs, which also enable AgentCore on spokes,
   it also needs L7 (see [L9](#l9-crossplane-off-on-spokes)).
3. Keep `kind-crossplane`, `byoc` and `terraform` byte-identical in rendered output for every
   shared chart touched.
4. Make every switch opt-in behind a flag that defaults to Crossplane until the batch is
   validated.
5. Keep install, destroy and teardown sweeps residue-free.

Non-goals:

- Removing Crossplane or KubeVela from other providers.
- Adopting resources of existing installations (see D6). Each switch is validated on a fresh
  installation.
- In-place switching of a live cluster from one backend to the other.
- Migrating resources that have no ACK controller (Managed Grafana, AMP Scraper) to ACK.
- Changing the public OAM API of OAP in this effort; that is the separate KubeVela batch.

## Scope

| Provider | Crossplane | KubeVela | This design |
|---|---|---|---|
| `kind-kro-ack` (default for the workshop) | migrated | migrated in the last batch | in scope |
| `kind-crossplane` | kept | kept | non-regression only |
| `byoc` | kept | kept | non-regression only |
| `terraform` | kept | kept | non-regression only |

Shared files (`crossplane-base`, the `kubevela` chart and its CUE definitions, overlays,
registries, `observability-aws`, `karpenter`) must keep rendering identically when the
`provider` label is absent or the flag is unset. This is a non-regression criterion of every
batch.

## Current state

### How addons are enabled on `kind-kro-ack` (verified)

- Enablement comes from `enabled-addons.yaml` overlays. The fleet repo (`$values`) is appmod
  for appmod/workshop installs or OAP for OAP installs, never both. It is followed by the
  deployment overlay (`$overlay`, the fleet-config repo seeded from `workshop/overlay`), whose
  files are read after the fleet repo's (environment files, then per-cluster overrides).
- `platform-charts/fleet-secret/templates/external-secret.yaml:76-83` turns each key set to
  `true` into a cluster-secret label `enable_<addon>: 'true'`. A key set to `false` emits no
  label.
- Spokes read `gitops/bootstrap/fleet-secrets.yaml:104-114`; the hub reads
  `gitops/bootstrap/hub-fleet-secret.yaml:46-54` (`control-plane` overlay and
  `clusters/<hub>` overrides).
- The `enable_crossplane` and `enable_kubevela` selectors in the registries do not look at the
  `provider` label, so they serve every provider.
- The `provider` selector exists: `crossplane-pod-identity` uses `provider NotIn [kro-ack]`
  (`gitops/addons/registry/core.yaml:96-98`) and `ack-pod-identity` uses `provider In [kro-ack]`
  (`core.yaml:205-207`). The `kind-kro-ack` hub also carries `provider: kro-ack`
  (`cluster-providers/kind-kro-ack/Taskfile.yaml:1621`), and spokes inherit it, so a
  `provider` selector alone cannot target spokes without the hub.
- Precedent for a backend chosen per cluster: Keycloak computes
  `identityBackend` from the `provider` label in its `valuesObject`
  (`gitops/addons/registry/security.yaml:59`), and the chart branches on it
  (`gitops/addons/charts/keycloak/templates/client-provisioner-identity.yaml`).

### Crossplane usage, appmod

| Area | Files | Resources | Status on `kind-kro-ack` |
|---|---|---|---|
| Engine | `gitops/addons/registry/platform.yaml` (`crossplane`) | Crossplane v2 | hub and spokes |
| Providers | `gitops/addons/charts/crossplane-base/templates/providers.yaml`, versions in `registry/platform.yaml` | family, iam, ec2, eks, rds, dynamodb, amp, grafana, kubernetes. `s3` and `secretsmanager` are not installed by GitOps (empty version) | hub and spokes |
| EnvironmentConfig | `gitops/addons/charts/crossplane-env-config/` | EnvironmentConfig | hub and spokes |
| Provider role bootstrap | `gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml` (gated on `provider == "kro-ack" && enable_crossplane_aws == "true"`), defaults in `rg-eks-vpc.yaml` | IAM roles for the providers, created by ACK | cut last |
| Karpenter | `gitops/addons/charts/karpenter/templates/{controller-identity,node-identity,eks-addons}.yaml` | Role, Policy, attachment, PodIdentityAssociation, AccessEntry, 2 Addons | only when OAP enables Karpenter |
| Observability | `gitops/addons/charts/observability-aws/templates/{amp-workspace,amp-alerting-rules,amp-recording-rules,amg-iam-role,amg-saml,prometheus-scraper,spoke-scrapers}.yaml`, and `amg-workspace.yaml` (a `GrafanaWorkspaceWithVpc` instance of the AMG RGD) | AMP Workspace, rule groups, AMG role, SAML config, Scrapers (hub and one per spoke), AMG instance | Crossplane |
| AMG RGD | `gitops/addons/charts/kro/resource-groups/manifests/grafana/amg-workspace-rgd.yaml` | security group, VPC endpoints, Grafana Workspace | Crossplane composed by kro |
| AmpIncident RGD | `gitops/addons/charts/kro/resource-groups/manifests/amp-incident/ampincident-rgd.yaml` | read-only `externalRef` to the Crossplane AMP Workspace; SNS, SQS and AlertManagerDefinition are already ACK | mixed |
| KubeVela components and traits | `gitops/addons/charts/kubevela/templates/components/{rds-cluster,rds-cluster-mysql,s3-bucket,ddbtable-component,service-account}.yaml`, `traits/{aws-service-identity,component-policy}.yaml` | RDS, S3, DynamoDB, IAM Role/Policy, PodIdentityAssociation | Crossplane (S3 paths are not reconciled on `kind-kro-ack`, no S3 provider) |
| Backstage | `platform/backstage/templates/rds-cluster/`, `eks-cluster-template/` | RDS (upbound) | Crossplane |
| Abstractions | `gitops/abstractions/crossplane/{aws-resources,platform-cluster,pod-identity}`, ApplicationSet `gitops/bootstrap/abstractions.yaml` | XRDs, Compositions | rendered on the hub (generator with `fleet_member: control-plane` only) and on spokes with `enable_abstractions` |
| Operations | `cluster-providers/kind-kro-ack/Taskfile.yaml`, `workshop/Taskfile.yaml`, `scripts/sweep_lib.py`, `podidentity-pod-restart`, `eks-capabilities-rbac` | install, settle, destroy, sweeps, RBAC | adapted last |

Already ACK or kro on `kind-kro-ack`: `ack-pod-identity`, the Keycloak client-provisioner
identity, the AIOps agent (`workshop/aiops-agent/`), the Rust application (`AppmodService`),
the `dynamodb-ack` and `s3-bucket-ack` KubeVela components.

### KubeVela usage, appmod

| Element | Files | Used by | kro equivalent |
|---|---|---|---|
| Addon | `gitops/addons/registry/platform.yaml` (`kubevela`, `podidentity-pod-restart` gated on `enable_kubevela`) | hub and spokes | none |
| `appmod-service`, `service-rollout` | `platform/oam/definitions/components/*.cue`, rendered by the `kubevela` chart | Java (`applications/java/deployment/templates/kubevela/`), .NET | `AppmodService` RGD, used by Rust; a Java kro instance exists in `applications/java/deployment/templates/kro/application.yaml` |
| Infra components | `kubevela/templates/components/*.yaml` | Rust examples, Backstage | existing RGDs for S3, RDS, DynamoDB |
| Traits | `kubevela/templates/traits/*.yaml` | Java, Rust, AIOps | IAM, Pod Identity and ingress blocks of `AppmodService` |
| CI/CD | `kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml` (rewrites `app.oam.dev/publishVersion`) | application pipelines | `AppmodService` reproduces the mechanism |
| Operations | `scripts/drain-oam-apps.py`, recovery scripts | destroy | kept while any provider uses KubeVela |

### Crossplane and KubeVela usage, OAP

| Element | Files (OAP repo) | Notes |
|---|---|---|
| AgentCore provider | `gitops/addons/charts/crossplane-agentcore/` (Provider, 3 XRDs and Compositions: Memory, Browser, CodeInterpreter), registry `gitops/addons/registry/agentcore.yaml` (selected by `enable_agent_core`) | candidate for the ACK `bedrockagentcorecontrol` controller (D5). The XRD kinds are only used by the chart's own claims (`20-claims.yaml`) |
| Identities | `crossplane-agentcore/templates/03-pod-identity.yaml`, `bifrost/templates/pod-identity.yaml`, `langfuse/templates/pod-identity.yaml`, `otel-collector/templates/pod-identity.yaml` | Role + PodIdentityAssociation (upbound) |
| Platform resources (plain Helm) | `oam-agent-components/templates/cw-observability-role.yaml` | Role + PodIdentityAssociation |
| OAM definitions (CUE rendered by Helm) | `oam-agent-components/templates/{agent,mcp-server,sandbox,agentcore-memory,agentcore-browser,agentcore-code-interpreter,eks-read-access}.yaml`, trait `decentralized-observability-identity.yaml` | `agentcore-memory` emits upbound `bedrockagentcore` `Memory` and one `MemoryStrategy` per entry (`agentcore-memory.yaml:103`, `:133`); `agentcore-browser` and `agentcore-code-interpreter` emit upbound `Browser` and `CodeInterpreter` (`:70`, `:75`). These components, not the XRDs, are the AgentCore path used by the examples. All three also emit an upbound IAM Policy. `eks-read-access` emits upbound IAM; the trait emits an upbound PodIdentityAssociation |
| OAM usage | 34 files outside the charts and docs that reference `core.oam.dev` (examples, scripts, live test fixtures, workshop agent application) | public API of OAP |
| CI | `.github/workflows/isolation-matrix.yml` (offline `vela dry-run` on `platform/oam/**`, `oam-agent-components/**`, `agent-sandbox/**`) | does not cover the other charts listed here |

OAP carries no `IAMRoleSelector` today.

## Decisions

These decisions were taken before writing this design and frame it.

| # | Question | Decision | Effect |
|---|---|---|---|
| D1 | Target on `kind-kro-ack` | (a) Reduced hub first: AMP, Grafana and AgentCore stay on Crossplane. (b) Then zero Crossplane on `kind-kro-ack`, if the hub inventory allows it. | L9 removes Crossplane from workshop spokes; on OAP installs AgentCore is also enabled on spokes, so their Crossplane removal waits for L7; L10 has a full case and a reduced case. |
| D2 | Resources with no ACK controller | (a) Keep Crossplane AMP and Grafana providers short term. (b) Move only the hub Grafana Workspace, its SAML configuration and the hub AMP Scraper into the workshop CloudFormation stack. Spoke Scrapers stay on Crossplane or move to an in-cluster collector. | L8, optional L4b. |
| D3 | Java on kro | Java migrates to the `AppmodService` RGD, together with the Java workshop module content. | L6. |
| D4 | OAP OAM API | Both APIs (OAM and an Agent RGD) coexist for one release, with the OAP maintainers' agreement. | L11. |
| D5 | AgentCore | Move to kro + ACK if the managed ACK capability serves `bedrockagentcorecontrol`; otherwise keep the Crossplane AgentCore provider. | L7 is conditional on L0. |
| D6 | Existing clusters | New installations only, no adoption. Every switch is tested on a fresh environment. | No adoption of Karpenter Addons or AgentCore resources. |

## Target architecture

End state on a fresh `kind-kro-ack` installation, all flags on:

```text
CloudFormation (workshop stack)          EKS managed capabilities (per cluster)
  hub Grafana Workspace + SAML    (L8)     ACK  -> iam, eks, ec2, prometheusservice,
  hub AMP Scraper                 (L8)             rds, dynamodb, s3, sns, sqs,
                                                   bedrockagentcorecontrol (Hypothesis)
Hub                                        kro  -> rg-eks, AppmodService, AMG RGD,
  Argo CD addons                                   AmpIncident, Agent RGDs (L11)
   - identities: ACK Role/Policy/PIA (destinationHub model)
   - observability-aws: ACK AMP Workspace and rules
   - ack-agentcore RGD (L7)
  Crossplane: absent (L10 case a) or limited to an exception list (L10 case b)
Spokes
  workloads: AppmodService (kro) -> ACK
  OAP agentcore-* components -> ACK bedrockagentcorecontrol (L7, OAP installs)
  Crossplane: absent (L9 for workshop installs; L9 + L7 for OAP installs)
  KubeVela: kept until L11
```

Placement of ACK resources (verified):

- **Each cluster has its own ACK capability.** `rg-eks.yaml` creates an ACK capability and a kro
  capability for every cluster, with no `includeWhen`. The trust policy of the per-service
  management roles admits the capability roles. Resources created in a spoke namespace are
  reconciled by the spoke's ACK, like `AppmodService` today.
- **Hub model (`destinationHub`).** The resources are rendered on the hub, in the namespace
  named after the target cluster, and reuse the `IAMRoleSelector`s owned by `multi-acct` (hub)
  and `kro-clusters` (spokes). The PodIdentityAssociation targets the workload namespace via
  `spec.namespace`. This is how `ack-pod-identity` works (`core.yaml:166-173`), and OAP uses the
  same `platform-charts/appset-chart`, so it is available there too. **This is the default for
  chart identities** (L2, L3): no new selector.
- **Local model.** Resources in the application namespace with a selector in that namespace,
  always with a `resourceLabelSelector` (model: the `AppmodService` RGD,
  `gitops/addons/charts/kro/resource-groups/manifests/appmod-service.yaml`). Reserved for
  resources emitted per instance or per OAM component or trait (L5, L7).
- **One selector per (namespace, API group).** Two selectors with the same scope put the ACK
  controller in a silent loop (#813). The rule applies to **every** rendered
  `IAMRoleSelector`, whoever owns it. Today they come from `multi-acct`,
  `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml`, the `AppmodService`,
  `cicd-pipeline` and `rg-s3-bucket` RGDs, the `devlake` and `platform-manifests` charts, and
  the AIOps agent chart. The render script of L1 counts every (namespace, group) pair in the
  rendered output, without a fixed owner list, and fails on a duplicate.

Resources with no ACK controller (verified against upstream ACK: there is no Managed Grafana
controller, and `prometheusservice-controller` v1.10.0 serves `workspaces`,
`rulegroupsnamespaces`, `alertmanagerdefinitions` and `loggingconfigurations`, but no Scraper):

| Resource | File | Possible home |
|---|---|---|
| hub Scraper | `observability-aws/templates/prometheus-scraper.yaml` | workshop CloudFormation stack (L8), if the creation order allows it |
| spoke Scrapers | `observability-aws/templates/spoke-scrapers.yaml` | no ACK path; in-cluster collector (L4b) or Crossplane kept |
| Grafana Workspace | `amg-workspace-rgd.yaml`, `observability-aws` | CloudFormation stack (L8) |
| Grafana SAML | `observability-aws/templates/amg-saml.yaml` | CloudFormation stack (L8) |

## Backend flag: kro/ACK or Crossplane

### Requirements

The flag must:

1. default to Crossplane until the batch is validated, including on `kind-kro-ack`;
2. never switch a `kind-crossplane`, `byoc` or `terraform` cluster, even if a shared overlay
   sets it by mistake;
3. target the hub only, spokes only, or a named cluster;
4. use existing mechanisms, with no new field in the `rg-eks` RGD.

Requirement 4 rules out the addons JSON written by `rg-eks`. On a pivoted hub, the same ACK
Secrets Manager node of `rg-eks` manages the hub config secret, which also holds keys seeded
outside kro. Any spec change of that node makes ACK overwrite them, and skipping the hub would
need kro `omit()`, which managed kro rejects without a feature gate the capability does not
expose. PR #1233 records this analysis (section "Options considered").

### Mechanism

**Source.** A key in an `enabled-addons.yaml` or `addon-overrides.yaml` overlay, for example
`oap_ack_identities: true`. `fleet-secret` turns it into the label
`enable_oap_ack_identities: 'true'`. An absent or `false` key emits no label, so the default is
Crossplane.

| Target | File in the fleet-config overlay |
|---|---|
| hub | `overlays/environments/control-plane/enabled-addons.yaml` |
| a named hub | `overlays/clusters/<hub>/addon-overrides.yaml` |
| spokes of an environment | `overlays/environments/{dev,prod}/enabled-addons.yaml` |
| a named spoke | `overlays/clusters/<spoke>/addon-overrides.yaml` |

**Effective backend.** Computed in the registry entry `valuesObject`, like Keycloak, as
"provider is `kro-ack` AND flag is set":

```yaml
# oap/gitops/addons/registry/gateway.yaml, bifrost entry (illustrative)
podIdentity:
  backend: '{{ if and (eq (index .metadata.labels "provider" | default "") "kro-ack") (eq (index .metadata.labels "enable_oap_ack_identities" | default "") "true") }}ack{{ else }}crossplane{{ end }}'
```

The chart validates the value and branches, as the Keycloak chart does:

```yaml
{{- $backend := .Values.podIdentity.backend | default "crossplane" -}}
{{- if not (has $backend (list "crossplane" "ack")) }}{{ fail (printf "podIdentity.backend must be crossplane or ack, got %q" $backend) }}{{ end }}
{{- if eq $backend "ack" }}
# iam.services.k8s.aws Role + eks.services.k8s.aws PodIdentityAssociation
{{- else }}
# iam.aws.upbound.io Role + eks.aws.upbound.io PodIdentityAssociation (unchanged)
{{- end }}
```

Why a computed value rather than an ApplicationSet selector: the condition is an AND, which a
`valuesObject` expresses directly. The inverse ("not kro-ack OR no flag"), needed to keep the
Crossplane entry, cannot be written as `matchExpressions`, which are ANDed. A selector such as
`enable_x NotIn ['true']` on the Crossplane entry would remove Crossplane from a
`kind-crossplane` cluster that received the flag by mistake, with nothing installed instead.

One exception uses a selector: a **new** ACK-only entry (the `ack-agentcore` chart of L7). Its
selector is a pure AND (`enable_agent_core`, `provider In [kro-ack]`,
`enable_oap_ack_agentcore`), so it cannot remove anything from another provider. The existing
`crossplane-agentcore` entry keeps its selector, receives the same computed backend, and its
chart renders nothing when the backend is `ack` (an empty Application stays Healthy;
`allowEmpty: true` is the OAP default). The `oam-agent-components` entry receives the same
computed backend, so its `agentcore-*` ComponentDefinitions emit ACK resources on that cluster
(L7). Both must switch together: removing the Crossplane provider while the components still
emit upbound `bedrockagentcore` resources would leave those resources without a controller.

The existing `provider` selectors of `crossplane-pod-identity` and `ack-pod-identity` are not
touched. They already select the identity mechanism of the appmod platform addons.

### Flags (proposal)

| Overlay key | Repo | Batch | Covers |
|---|---|---|---|
| `oap_ack_identities` | OAP | L2 | identities of bifrost, langfuse, otel-collector, `cw-observability-role`, `eks-read-access`, `decentralized-observability-identity`, the AgentCore provider identity |
| `oap_ack_agentcore` | OAP | L7 | AgentCore Memory, Browser, CodeInterpreter via ACK, both in the `ack-agentcore` RGD and in the `agentcore-*` OAM components (with their workload Policies); Crossplane AgentCore provider not rendered on that cluster |
| `oap_kro_agents` | OAP | L11 | additive install of the Agent/McpServer RGDs |
| `karpenter_ack` | appmod | L3 | Karpenter IAM, Pod Identity, AccessEntry, Addons |
| `observability_ack` | appmod | L4 | AMP Workspace and rules, AMG role, AMG security group and endpoints, AmpIncident `externalRef` |
| `observability_spoke_collector` | appmod | L4b (optional) | spoke metrics via an in-cluster collector, managed spoke Scrapers not rendered |

The appmod flags follow the same mechanism. Without them, merging a provider branch into
`main` would switch every new `kind-kro-ack` installation before validation.

### Switching on and rolling back

- **Test switch.** Fresh environment, flag set in fleet-config before the install.
- **Default switch.** Once the integration phase is green, a PR sets the key in
  `workshop/overlay/overlays/environments/*/enabled-addons.yaml`. The generic OAP default stays
  Crossplane until the OAP maintainers agree. Later, the backend can be derived from the
  `provider` label alone (like Keycloak) and the flag removed.
- **In-place switch on a live cluster: not supported.** OAP Applications default to
  `prune: true` (`oap/gitops/addons/registry/_defaults.yaml`), unlike appmod (`prune: false`).
  Argo CD would delete the Crossplane Role, hence the IAM role, while ACK recreates the same
  name: a window without credentials and a race between two controllers on one IAM name.
- **Rollback, flag never set.** Restore the previous addons revision. The "flag absent" render
  is identical to `main`, so nothing should change.
- **Rollback, flag set.** There is no in-place rollback; removing the flag triggers the same
  prune in the other direction. Remove the key from fleet-config and reinstall a fresh
  environment.

## Batches

Order: L0, then {L1, L1b}, then {L2, L3, L4, L5, L6} in parallel, then {L4b, L7, L8, L9} in
parallel, then L10, then L11.

| Batch | Content | Repo(s) | Depends on | Size | Risk |
|---|---|---|---|---|---|
| L0 | Read-only live checks | none | a live `kind-kro-ack` hub | S | none |
| L1 | Flag plumbing (computed backends, always `crossplane`), matrix render script, OAP CI paths | OAP, appmod | L0 | S | low |
| L1b | Management roles and selectors for the new ACK service groups, least-privilege review | appmod | L0 | S-M | medium |
| L2 | OAP identities behind `oap_ack_identities` | OAP | L1 | M | medium |
| L3 | Karpenter behind `karpenter_ack` | appmod | L1 | M | medium |
| L4 | AMP and AMG roles behind `observability_ack` | appmod | L1, L1b | S-M | low |
| L4b | Optional: spoke Scrapers replaced by an in-cluster collector | appmod | L4 | M | medium |
| L5 | appmod OAM components and traits, ACK branch | appmod | L1 | M | medium |
| L6 | Java to `AppmodService`, Java workshop module, Java kro prewarm | appmod, workshop content | L1 | M | medium |
| L7 | AgentCore on ACK behind `oap_ack_agentcore` | OAP | L0 (go for D5), L1b, L2 | L | high |
| L8 | hub Grafana Workspace, SAML and hub Scraper in the workshop CloudFormation stack | workshop stack, appmod | L4 | M | medium |
| L9 | Crossplane off on `kind-kro-ack` spokes (workshop installs) | appmod | L2, L3, L5, L6 (and L7 for OAP installs) | M | medium |
| L10 | Crossplane off on the hub (case a) or reduced hub (case b), Taskfile and sweeps | appmod, OAP | L4, L8, L9, and L7 or the D5 fallback | L | medium-high |
| L11 | KubeVela on `kind-kro-ack` (separate, last) | OAP, appmod | L6, L10, D4 agreement | L | high |

A shared file has one owning batch at a time. Later batches touch it after the owner merges,
by rebasing on `main`.

| Shared artifact | Owner | Then |
|---|---|---|
| `oap/gitops/addons/registry/{gateway,observability,agentcore}.yaml` | L1 (computed values for all batches) | L7 (new `ack-agentcore` entry), L10, L11 |
| `gitops/addons/registry/{core,platform,observability}.yaml` | L1 (computed values) | L10 (`provider NotIn` selectors), L11 (`podidentity-pod-restart`, `kubevela`) |
| `gitops/bootstrap/abstractions.yaml` | L9 (spoke generator, if a change is needed; `abstractions: false` should suffice) | L10 (hub generator, case a) |
| `cluster-providers/kind-kro-ack/Taskfile.yaml`, management-role block | L1b | L10 (settle, destroy, sweeps), L11 |
| `cluster-providers/common/scripts/mgmt-roles-verify.sh` | L1b | L10 |
| `cluster-providers/kind-kro-ack/Taskfile.yaml`, rest of the file | L10 | L11 |
| `gitops/addons/charts/multi-acct/templates/iam-role-selectors.yaml` | L1b (selectors of the new groups in the hub namespace, if the Taskfile path is chosen) | L10 |
| `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml` | L1b (if a new group must also be served in a spoke namespace) | L10 |
| `gitops/addons/charts/kubevela/templates/**` (CUE shared with `kind-crossplane`) | L5 | L11 |
| `oap/gitops/addons/charts/oam-agent-components/templates/**` | L2 (identities: `cw-observability-role`, `eks-read-access`, `decentralized-observability-identity`) | L7 (`agentcore-memory`, `agentcore-browser`, `agentcore-code-interpreter`), L11 |
| `oap/gitops/addons/charts/crossplane-agentcore/**` | L2 (`03-pod-identity.yaml` only) | L7 |
| `oap/.github/workflows/isolation-matrix.yml` | L1 (extended paths) | L7, L11 |
| `gitops/addons/charts/observability-aws/**` | L4 | L4b (`spoke-scrapers`), L8 (hub objects) |
| `gitops/addons/charts/kro/resource-groups/manifests/amp-incident/ampincident-rgd.yaml` | L4 (`externalRef` of the Workspace) | L10 |
| `workshop/overlay/overlays/**` (fleet-config seed) | L9 | L10, L11 |
| `workshop/Taskfile.yaml` | L6 (new Java kro prewarm) | L11 |

### Criteria common to every batch

- **Non-regression.** `helm template` output is identical for `kind-crossplane`, `byoc` and
  `terraform` (no `provider` label, or flag absent). The L1 render script proves it on each PR.
- **Tests.** Tests that pin Crossplane or KubeVela are updated in the same PR
  (`workshop/scripts/tests/`, `platform/validation/pod-identity/test_chart_drift.py`, OAP
  `isolation-matrix.yml`). appmod has no test CI besides Renovate, so the suite runs locally
  or as a pre-push gate.
- **Least privilege.** No AccessDenied in CloudTrail on the capability role or the
  management roles during install and destroy. New ACK service groups get their own
  narrowly scoped management role, reviewed by the maintainers. No new broad IAM delegation
  is introduced to make a batch work.
- **Naming.** Every IAM role created by ACK in this effort starts with `<prefix>-`. Roles of the
  `ack-pod-identity` model carry `services.k8s.aws/deletion-policy: retain`
  (`ack-pod-identity/templates/role.yaml`), so only the prefix-based destroy sweep removes them.
- **kro deletion.** **Hypothesis:** managed kro is a 0.9.4 build. The repo only records it in
  a comment (`0.9.4-eks-1`, `kind-kro-ack/Taskfile.yaml:5178`) and in PR #1233 (`0.9.4-eks-2`);
  L0 reads the served version. kro 0.9.4 has no `kro.run/deletion-policy`. The only protection
  is the ACK deletion-policy annotation set **in the RGD template** (model: `eks/rg-eks.yaml`).
  `IAMRoleSelector`s and Namespaces stay **outside** the instance that owns the resources they
  cover, with `Prune=false,Delete=false` (model:
  `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml`).
- **Readiness.** Argo CD marks an app Synced when the CRs are applied, not when
  `ACK.ResourceSynced=True` (`core.yaml:183-188`). A pod can start without credentials until
  `podidentity-pod-restart` restarts it. Each batch keeps a gate: CRD-wait hook, `readyWhen` on
  the ARN or status, early wave, and the restart CronJob.
- **Served schema.** RGDs are written against the CRD version served by the capability (read in
  L0), not against upstream `main`.

### L0. Read-only live checks

Run the checks listed in [Live checks](#live-checks-batch-l0) on a live hub and one spoke.
Output: a results table that settles whether the AgentCore CRDs are served (go or D5
fallback), the effective `enable_*` labels, whether S3 upbound objects exist, the managed kro
version, and whether an ACK `prometheusservice` resource needs a dedicated management role.

### L1. Flag plumbing, no render change

- Add a computed `...backend` value to every affected registry entry, always `crossplane`
  while no flag is set.
- Add a matrix render script: `helm template` of each chart for
  (no provider, `kro-ack`) x (flag absent, flag present), diffed against `main`. It also fails on
  duplicate (namespace, group) `IAMRoleSelector` pairs without `resourceLabelSelector`.
- Extend the OAP `isolation-matrix.yml` paths (or add a job) to cover bifrost, langfuse,
  otel-collector, crossplane-agentcore and the registries.
- Done when: the four "flag absent" cells render identically to `main`.

### L1b. Management roles for new ACK service groups

- If L0 shows it is needed, a `<prefix>-cluster-mgmt-prometheusservice` role; if L0 gives the
  D5 go, a `<prefix>-cluster-mgmt-bedrockagentcore` role. Both scoped to least privilege.
- The matching `IAMRoleSelector`s in the namespace that will hold the CRs, with no duplicate
  scope: in `gitops/addons/charts/multi-acct/templates/iam-role-selectors.yaml` for the hub
  namespace, and in `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml` if a
  group must also be served in a spoke namespace. Selectors for the per-application namespaces
  used by the `agentcore-*` OAM components are local and emitted in L7.
- `mgmt-roles-verify.sh` extended to the new services.
- Two ways to create the roles exist in the code: the Taskfile loop that creates the existing
  management roles, or an ACK-created role as the AIOps agent chart does. The proposal is the
  Taskfile path, which keeps the role list in one place and does not widen ACK-driven IAM
  creation. The choice is made in maintainer review.
- Multi-account: for each target account of a spoke that holds these CRs, the role must exist
  in that account and trust the hub capability role.
- Done when: roles exist after install and are gone after destroy, verify script green, no
  AccessDenied.

### L2. OAP identities, flag `oap_ack_identities`

- ACK branch (`iam.services.k8s.aws` Role/Policy, `eks.services.k8s.aws`
  PodIdentityAssociation) in `bifrost`, `langfuse`, `otel-collector` and
  `cw-observability-role.yaml` (plain Helm), and in `eks-read-access.yaml` and
  `decentralized-observability-identity.yaml` (CUE rendered by Helm, branch chosen by a Helm
  value injected into the CUE), and in `crossplane-agentcore/templates/03-pod-identity.yaml`
  while the provider exists.
- Placement: `destinationHub` for chart identities. Local selector with `resourceLabelSelector`
  for resources emitted by OAM definitions in an application namespace.
- Out of scope: `gateway-identity` (mounts a projected service account token, no IAM).
- Done when, on a fresh environment with the flag: OAP apps Healthy, no pod without credentials
  after the wave, Bifrost answers `GET /v1/models`, OTel traces reach Langfuse, no upbound OAP
  identity left (`kubectl get managed`), CI green.

### L3. Karpenter, flag `karpenter_ack`

- Two backends in `karpenter/templates/{controller-identity,node-identity,eks-addons}.yaml`, on
  the Keycloak model, resources placed on the hub (`destinationHub`). No adoption of the
  `vpc-cni` and `kube-proxy` Addons (D6).
- Karpenter is only enabled by OAP installs, so this batch is tested with an OAP install on
  `kind-kro-ack`.
- Done when: Kata nodes Ready, ACK Addons active, no upbound Karpenter resource, roles prefixed.

### L4. AMP and AMG roles, flag `observability_ack`

- `observability-aws` AMP Workspace, alerting and recording rules and AMG role in ACK
  (`prometheusservice`, `iam`). Today the upbound `Workspace` is cluster-scoped, and the
  Application deploys to `crossplane-system` (`gitops/addons/registry/observability.yaml:5`).
  ACK CRs are namespaced, so the ACK branch places them in a namespace covered by a selector (the
  hub namespace), not in the Application namespace `crossplane-system`.
- AMG RGD: security group and VPC endpoints in ACK `ec2`; its Grafana Workspace stays Crossplane.
- AmpIncident RGD: the `externalRef` to the AMP Workspace follows the Workspace backend.
- Out of scope: Scrapers, Grafana Workspace and SAML.
- Done when: dashboards and alerts present, Crossplane Scrapers write to the ACK Workspace,
  AmpIncident Ready, `prometheusservice` CRs `ACK.ResourceSynced=True`.

### L4b. Spoke Scrapers without Crossplane (optional)

- Hypothesis (design to be agreed before the PR): a collector in each spoke (the OTel collector
  already enabled on workshop spokes, or a Prometheus agent) remote-writes to AMP with an ACK
  PodIdentityAssociation; `spoke-scrapers.yaml` is not rendered in that mode.
- Needed only to reach L10 case a. Cost and load differ from the managed Scraper and are not
  estimated yet.

### L5. appmod OAM components and traits, ACK branch

- ACK branch, chosen by a Helm value read in the CUE, for `rds-cluster`, `s3-bucket`,
  `ddbtable-component`, `service-account` and the `aws-service-identity` and `component-policy`
  traits. KubeVela stays installed. `dynamodb-ack` and `s3-bucket-ack` are the models.
- Resources are emitted in the application namespace and reconciled by the spoke ACK; traits
  create their selector with a `resourceLabelSelector` and never duplicate an `AppmodService`
  scope.
- Done when: Rust OAM examples and Backstage templates on `kind-kro-ack` create no upbound
  resource, `vela def vet` passes, `kind-crossplane` render unchanged.

### L6. Java to `AppmodService`

- Make the existing Java kro instance the default on `kind-kro-ack`, drop
  `app.oam.dev/publishVersion` from the Java pipeline (`AppmodService` reproduces it), and write
  a Java kro prewarm modelled on the Rust one (`workshop/Taskfile.yaml`, `prewarm-pathA-rust-kro`).
  Today the Taskfile states that Java keeps KubeVela, so this is new code.
- Rewrite the Java workshop module in the same cycle (D3).
- Done when: Java modules replayed end to end (gates, `/java-app` ingress, Kargo promotion),
  prewarm idempotent.

### L7. AgentCore on ACK, flag `oap_ack_agentcore`

Entry condition: L0 finds the `*.bedrockagentcorecontrol.services.k8s.aws` CRDs and no
`disabledServices` entry that disables them, and L1b delivered the management role. Otherwise
the D5 fallback applies: the Crossplane AgentCore provider stays on every `kind-kro-ack`
cluster where `enable_agent_core` is set (the hub, and on OAP installs the spokes too), and L10
stays in case b.

L7 covers two AgentCore paths in OAP, which switch together on the same computed backend:

1. **The `agentcore-*` OAM components** (`oam-agent-components/templates/agentcore-memory.yaml`,
   `agentcore-browser.yaml`, `agentcore-code-interpreter.yaml`). They emit upbound
   `bedrockagentcore` resources directly, and the OAP examples and scripts use them. Each gets an
   ACK branch, chosen by a Helm value injected into the CUE (same technique as L2 for
   `decentralized-observability-identity`):
   - `agentcore-memory` emits one ACK `Memory` whose `spec.memoryStrategies[]` holds the
     strategies inline, instead of one upbound `MemoryStrategy` per entry. Component health is
     read from `status.id` and `status.strategies` instead of the per-strategy objects.
   - `agentcore-browser` and `agentcore-code-interpreter` emit ACK `Browser` and
     `CodeInterpreter`.
   - The workload IAM Policy of each component moves to `iam.services.k8s.aws` Policy, keeping
     the naming contract of `scripts/check-iam-names.sh`.
   - The CRs live in the application namespace, so each component also needs a local
     `IAMRoleSelector` for `bedrockagentcorecontrol` (and `iam`) with a `resourceLabelSelector`
     per instance, following the one-selector-per-scope rule.
2. **The `crossplane-agentcore` XRDs** (`AgentCoreMemory`, `AgentCoreBrowser`,
   `AgentCoreCodeInterpreter`), whose kinds are only used by the chart's own claims. They are
   replaced by an `ack-agentcore` RGD chart under a distinct API group, so both can coexist.

Mapping to ACK CRDs (from the upstream controller CRDs; to be checked against the served
version, see [Limits](#kro-and-ack-limits-and-workarounds)):

| OAP (XRD and OAM component) | ACK CRD | Differences to handle |
|---|---|---|
| `AgentCoreMemory` XRD; `agentcore-memory` component, which also emits one `MemoryStrategy` per entry | `Memory` | no `spec.region`, use the `services.k8s.aws/region` annotation; strategies inline in `spec.memoryStrategies[]` (no separate CR), IDs in `status.strategies`; `name` and `eventExpiryDuration` required; `name` immutable |
| `AgentCoreBrowser` XRD; `agentcore-browser` component | `Browser` | `networkConfiguration` required; most of the spec is immutable; the XRD accepts `SANDBOX`, which `BrowserNetworkMode` (`PUBLIC`, `VPC`) does not, so the ACK branch exposes `PUBLIC` and optionally `VPC` |
| `AgentCoreCodeInterpreter` XRD; `agentcore-code-interpreter` component | `CodeInterpreter` | same as Browser without recording or signing; `PUBLIC` and `SANDBOX` both valid |

Other points:

- Readiness: `readyWhen` on `status.status == "ACTIVE"` for Memory and `"READY"` for Browser
  and CodeInterpreter (from the controller enums; confirm live).
- No connection secret in ACK: expose `status.id` and the ARN in the RGD status, or use a
  `FieldExport` if a Secret is required. No consumer of the current connection secrets was found
  in OAP.
- Immutable objects: name Browser and CodeInterpreter from a hash of their config when a clean
  recreation is wanted.
- Not migrated: other CRDs of the controller (AgentRuntime, Gateway, WorkloadIdentity), unused
  by OAP.
- Done when, on a fresh environment with the flag:
  - AgentCore examples work, including the memory, browser and code-interpreter examples that
    use the `agentcore-*` components;
  - no `bedrockagentcore.aws.upbound.io` resource is emitted, neither by `crossplane-agentcore`
    nor by an OAM component (`kubectl get managed -A`);
  - CI green with ACK cases (`isolation-matrix` and the L1 render job);
  - no AccessDenied on create and delete;
  - `crossplane-agentcore` renders nothing on that cluster, and both charts are unchanged on
    `kind-crossplane`.

### L8. Grafana, SAML and hub Scraper in the workshop CloudFormation stack

- `AWS::Grafana::Workspace` with `SamlConfiguration`, and `AWS::APS::Scraper` for the hub, in
  the workshop stack. `observability-aws` stops creating them when the stack provides them
  (annotation read from the cluster secret, like `aws_grafana_url`): `amg-saml.yaml`,
  `prometheus-scraper.yaml`, and the Grafana Workspace of the AMG RGD instance rendered by
  `amg-workspace.yaml`.
- Hypothesis to settle first: the hub Scraper depends on the hub cluster and the AMP Workspace,
  which the install creates after the stack starts. If CloudFormation cannot order this, the hub
  Scraper stays Crossplane and L10 stays in case b.

### L9. Crossplane off on spokes

- In `workshop/overlay/overlays/environments/{dev,prod}/enabled-addons.yaml`: `crossplane:
  false`, `crossplane_aws: false`, `abstractions: false`, and the L2/L3/L5 flags `true`.
  `kubevela` and `oam_components` stay `true` until L11. This file is the last environment
  file read for spokes (`gitops/bootstrap/fleet-secrets.yaml:113`); only the per-cluster
  `overlays/clusters/<spoke>/addon-overrides.yaml` comes after it (`:114`). The hub reads
  `control-plane` and is not affected.
- `abstractions: false` removes `enable_abstractions`, so the spoke generator of
  `gitops/bootstrap/abstractions.yaml` stops selecting spokes.
- Scope: **workshop installs**. In the workshop overlay, `agent_core` is only enabled for the
  hub (`workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml`). OAP installs
  enable `agent_core` on spokes too (`oap/gitops/overlays/environments/{dev,prod}/enabled-addons.yaml`),
  which deploys the Crossplane AgentCore provider there (`crossplane-agentcore` is selected by
  `enable_agent_core`). For OAP installs, Crossplane removal on spokes therefore depends on L7
  as well; under the D5 fallback, the AgentCore provider on spokes is an accepted exception.
- Caveat: this level applies to every workshop deployment, not to one provider. That is
  acceptable while the workshop ships `kind-kro-ack` only, and must be documented otherwise.
- Done when: install and destroy without `crossplane-system` or `*.upbound.io` CRDs on workshop
  spokes, spoke apps Healthy, no residue.

### L10. Crossplane off on the hub (conditional)

Entry: on the L9 integration environment, list `kubectl get managed -A` on the hub and compare
with the exception list (spoke Scrapers, hub Scraper and Grafana if L8 slips, AgentCore if D5
falls back, objects of the `abstractions/crossplane/*` hub generator).

- **Case a, nothing left outside abstractions** (L8, L4b and L7 green):
  - `provider NotIn [kro-ack]` on `crossplane`, `crossplane-base`, `crossplane-env-config`
    (appmod) and `crossplane-agentcore` (OAP). This covers hub and spokes, since both carry
    `provider: kro-ack`.
  - Add `provider NotIn [kro-ack]` to the hub generator of `abstractions.yaml`. With
    `applicationsSync: create-update`, existing Applications are not deleted.
  - Set the provider role bootstrap defaults in `rg-eks-vpc.yaml` to `"false"`.
  - Taskfile: settle, destroy and sweeps without Crossplane.
- **Case b, Crossplane resources remain on the hub:** keep the Crossplane core on the hub with
  only the needed providers (AMP, Grafana, AgentCore in fallback). Still condition the hub
  abstractions generator if nothing consumes it, set the spoke bootstrap defaults, and adapt the
  Taskfile and sweeps for spokes. Record the remaining exceptions.
- Done when: install and destroy with no Crossplane (case a) or only the exception list (case
  b), and `kind-crossplane`, `byoc` and `terraform` still green.

## KubeVela: a separate, last batch

KubeVela is decoupled from the Crossplane removal. Spokes can drop Crossplane (L9) as soon as
the OAM components and traits that emit upbound resources have an ACK branch (L2, L5, and L7
for the `agentcore-*` components on OAP installs). KubeVela
keeps running, without Crossplane behind it, until L11.

Prerequisites:

1. L6 merged and validated: Java no longer uses KubeVela.
2. L10 validated (case a or b).
3. Written agreement of the OAP maintainers on the coexistence period (D4).
4. Agent, McpServer and Sandbox RGDs published in OAP, with CI equivalent to `isolation-matrix`.
5. `podidentity-pod-restart` detached from `enable_kubevela`
   (`gitops/addons/registry/platform.yaml`), for example with `environment Exists` as in
   `core.yaml`. Done first, because ACK PodIdentityAssociations of kro workloads keep the
   readiness race.

| Step | Content | Repo |
|---|---|---|
| L11a | `podidentity-pod-restart` on `environment Exists` | appmod |
| L11b | Agent, McpServer, Sandbox RGDs, flag `oap_kro_agents` (additive), kro CI | OAP |
| L11c | Migrate the 34 OAM usage files to RGD instances, keeping OAM versions for one release | OAP |
| L11d | Backstage templates and Rust/.NET examples on RGDs; appmod KubeVela components kept for `kind-crossplane` | appmod |
| L11e | `kubevela: false`, `oam_components: false` in `workshop/overlay` dev and prod | appmod |
| L11f | `provider NotIn [kro-ack]` on `kubevela`; `scripts/drain-oam-apps.py` kept for other providers | appmod |

Done when: no `*.oam.dev` CRD on a fresh `kind-kro-ack` hub and spoke, agent examples and
workshop modules work on RGDs, `kind-crossplane` keeps OAM and passes `isolation-matrix`.

The public reference for the replacement is the EKS capabilities guide for agents, which
composes an Agent object with kro (service account, IAM role, Pod Identity, NetworkPolicy,
workload) and creates the IAM with ACK.

## Test strategy and integration phases

### Unit and render level (every PR)

- Matrix render script from L1 (provider x flag), diffed against `main`.
- Existing pytest suites in `workshop/scripts/tests/` and `scripts/tests/`, updated in the same
  PR when they pin Crossplane or KubeVela.
- OAP `isolation-matrix` with extended paths; `vela def vet` for CUE changes.
- A fresh read-only pre-review on the final SHA before each PR.

### Integration phases on a deployed workshop environment

All phases run on `kind-kro-ack` environments deployed from the workshop stack in a dedicated
test account, installed with explicit appmod and OAP git coordinates (an integration branch
that carries a copy of the batch PRs; PRs themselves target `main`).

Two kinds of checks:

- **E (existing):** an installed environment picks up the new revision with flags absent.
  Expected: empty `argocd app diff` on every app, nothing recreated.
- **N (new):** a fresh environment with the flags set before install (D6).

| Phase | After | Environment | Main checks |
|---|---|---|---|
| I0 | L0 | E, read-only (plus a disposable environment for the selector test) | live checks table |
| I1 | L1, L1b | E | same app count, all Synced/Healthy, empty diffs, render script green |
| I2 | L2-L6 | N1: workshop install (`oap_ack_identities`, `observability_ack`, L5 branch, Java kro). N2: OAP install on `kind-kro-ack` (`oap_ack_identities`, `karpenter_ack`) | no upbound resource for migrated areas; ACK CRs `ResourceSynced=True`; no duplicate selector; no "no EC2 IMDS role found" after the last wave; Bifrost and Langfuse traces; Kata nodes (N2); Java modules and prewarm (N1) |
| I3 | L4b, L7, L8 | N3: I2 flags + `oap_ack_agentcore` (+ collector if L4b), stack with Grafana and hub Scraper | AgentCore CRs Synced with expected status, both from the RGD and from the `agentcore-*` components; no `bedrockagentcore.aws.upbound.io` resource emitted by any OAM component; memory, browser and code-interpreter examples work; Browser `SANDBOX` refused at schema; no AgentCore provider pod; Grafana SSO; hub metrics in AMP |
| I4 | L9 | N4: I3 + no Crossplane on workshop spokes; plus a fresh OAP install on `kind-kro-ack` (as N2) with `oap_ack_agentcore` set on hub and spokes | no `crossplane-system` or upbound CRD on spokes; no `provider-aws-bedrockagentcore` on spokes of the OAP install (unless the D5 fallback applies); spoke apps Healthy; hub `managed` inventory recorded as L10 entry |
| I5 | L10 | N5 + a `kind-crossplane` install for non-regression | case a or b criteria; in case a, `argocd app list` shows no `abstractions` Application on the hub; destroy skips Crossplane steps cleanly; `kind-crossplane` identical to its reference |
| I6 | L11 | N6 + OAP install on `kind-kro-ack` | no `*.oam.dev` CRD; RGD agents Ready; `kind-crossplane` keeps OAM |

Fresh environments are required for every flag switch (I2-I6), every modified destroy (I5),
the modified CloudFormation stack (I3), and the L1b roles (created at install).

Cleanup and residue checks after each N environment:

1. Confirm the local clone matches the tested revision, because destroy runs the local Taskfile.
2. Run the platform teardown, then delete the stack.
3. Check the prefix-based IAM role sweep, including any new management roles.
4. Count VPCs and Elastic IPs and look for spoke VPCs created by ACK outside CloudFormation.
5. List AMP and Grafana workspaces, Scrapers, ECR repositories, log groups and S3 buckets with
   the prefix, and AgentCore resources.
6. Scan CloudTrail for AccessDenied per role over the install and destroy window.

Generic no-go: AccessDenied on the capability or management roles; a pod without credentials
past one restart cycle; an app Degraded or OutOfSync 30 minutes after the last wave; an ACK CR
with no status after 15 minutes (namespace without selector); any residue after destroy.

Quota note: one workshop environment uses about 4 Elastic IPs and 3 VPCs per region. With the
default quota of 5, run one environment per region and account, or raise the quotas.

### Live checks (batch L0)

Read-only, on a `kind-kro-ack` hub after pivot and on one spoke. Placeholders are generic.

| # | Question | Command (sketch) |
|---|---|---|
| 1 | AgentCore CRDs served | `kubectl api-resources --api-group=bedrockagentcorecontrol.services.k8s.aws` |
| 2 | Capability status, version, disabled services | `aws eks describe-capability --cluster-name <hub> --capability-name <ack> --query 'capability.{status:status,version:version,ack:configuration.ack}'` |
| 3 | AgentCore available in the region | `aws bedrock-agentcore-control list-memories --region <region> --max-results 1` |
| 4 | ACK groups served (hub and spoke) | `kubectl get crd -o name \| grep services.k8s.aws` |
| 5 | Managed kro version | `aws eks describe-capability ... --capability-name <kro> --query 'capability.version'` |
| 6 | Effective `enable_*` and `provider` labels | `kubectl -n argocd get secret -l argocd.argoproj.io/secret-type=cluster -o json \| jq ...` |
| 7 | Crossplane providers installed | `kubectl get providers.pkg.crossplane.io` |
| 8 | S3 upbound objects | `kubectl get managed -A \| grep s3.aws.upbound.io` |
| 9 | Managed resources per group (baseline) | `kubectl get managed -A --no-headers \| ...` |
| 10 | Selectors per (namespace, group) | `kubectl get iamroleselectors -o json \| jq ...` |
| 11 | AmpIncident CRs reconciled | `kubectl -n aiops-agent get topics.sns...,queues.sqs...,alertmanagerdefinitions.prometheusservice...` |
| 12 | Disposable environment only: a `prometheusservice` CR in a namespace without a selector for that group | create a test `RuleGroupsNamespace`, wait, read `.status.conditions`, delete it |

Check 12 tells whether L1b must create a `prometheusservice` management role: an empty status
means the CR is never reconciled.

## kro and ACK limits, and workarounds

| Topic | Finding | Workaround |
|---|---|---|
| Capability coverage | The managed capability serves controllers that are GA upstream; preview controllers are not served. | List served CRDs in L0. |
| Managed Grafana | No ACK controller. | D2: Crossplane short term, then the workshop CloudFormation stack for the hub (L8). |
| AMP Scraper | Not in `prometheusservice-controller` v1.10.0. | Hub Scraper in CloudFormation (L8); spoke Scrapers via a collector (L4b) or Crossplane. |
| AgentCore | Upstream `bedrockagentcorecontrol` controller is GA (15 CRDs including memories, browsers, codeinterpreters). **Hypothesis:** the managed capability serves it; the EKS docs do not name it. | L0 check; D5 fallback keeps the Crossplane provider. |
| Inline model | ACK has no separate CRDs for policy attachments, security group rules, memory strategies and similar; they are fields of the parent resource. | Model lists in the RGD schema; a list change is an update of the parent, and an immutable parent is recreated. |
| Immutability | Browser and CodeInterpreter specs are mostly immutable. | Name from a config hash for clean recreation. |
| Connection secrets | ACK has none; `FieldExport` exists. | RGD status fields or `FieldExport`; RDS admin password managed by RDS in Secrets Manager, read with ExternalSecret. |
| Selector routing | With the capability, per-namespace and multi-account routing goes through `IAMRoleSelector`. Two selectors with the same (namespace, group) loop silently (#813). | One owner per scope; render script check; `resourceLabelSelector` for local selectors. |
| CRDs owned by the capability | Enabling a service reconciles its CRDs to the embedded version. | Write RGDs against the served version. |
| Adoption | `adopt-or-create` keys differ per resource (Policy needs `adoption-fields`). | Not used (D6). |
| kro deletion order | Dependents are deleted before dependencies, wave by wave; a stuck finalizer blocks the instance. | Keep selectors and Namespaces outside instances. |
| kro deletion policy | `kro.run/deletion-policy` arrives in kro v0.10.0 behind an alpha feature gate. **Hypothesis:** managed kro is a 0.9.4 build (`0.9.4-eks-1` in a Taskfile comment, `0.9.4-eks-2` in PR #1233); L0 confirms. | ACK `services.k8s.aws/deletion-policy` in the RGD template. |
| Readiness | Argo CD reports Synced before ACK reports `ResourceSynced`. | Gates: CRD-wait hook, `readyWhen` on ARN or status, restart CronJob. |
| Drift | ACK resync defaults to 10 hours. **Hypothesis:** the capability does not expose this setting. | Argo CD `selfHeal` on the CRs; CloudTrail for IAM. |
| Composition logic | No equivalent of Crossplane Functions or KubeVela workflows. | Argo Rollouts, Kargo, Jobs. |
| Schema changes | kro schema changes should stay additive. **Hypothesis:** upstream kro "fail closed on schema changes" refuses incompatible changes (title read only). | Additive schemas or a new versioned RGD. |

## Risks

| Risk | Batch | Mitigation |
|---|---|---|
| A shared chart change alters `kind-crossplane`, `byoc` or `terraform` | all | computed backend requires `provider == kro-ack`; matrix render diff on every PR; `kind-crossplane` install in I5 |
| Pods start without credentials (Argo CD Synced before ACK Synced) | L2, L3, L5, L7 | readiness gates; restart CronJob kept until L11a |
| Duplicate `IAMRoleSelector` scope causes a silent loop | L2, L5, L7, L11 | `destinationHub` by default; render script check |
| ACK CR in a namespace without a selector is never reconciled | L4, L7 | L0 check 12; L1b roles and selectors |
| In-place flag switch deletes IAM roles (OAP `prune: true`) | all OAP batches | not supported; fresh install only; documented rollback |
| New ACK service groups need new IAM delegation | L1b, L7 | dedicated least-privilege roles, maintainer review |
| AgentCore not served by the capability | L7, L10 | D5 fallback; L10 case b |
| The Crossplane AgentCore provider is removed while `agentcore-*` OAM components still emit upbound resources | L7 | both charts read the same computed backend; L7 and I3 check that no OAM component emits `bedrockagentcore.aws.upbound.io` |
| OAP installs keep the AgentCore provider on spokes | L9, L10 | L9 scoped to workshop installs; spokes of OAP installs wait for L7; I4 checks the OAP install |
| AgentCore Memory strategy updates, immutable Browser/CodeInterpreter | L7 | live tests in I3; hash-based names |
| CloudFormation cannot order the hub Scraper | L8, L10 | hub Scraper stays Crossplane; L10 case b |
| Destroy and sweeps miss new resources | L4, L7, L8, L10 | `<prefix>-` naming; residue checklist per phase |
| Workshop content drifts from the platform (Java) | L6 | content and platform changes merged together |
| OAM API change for OAP users | L11 | additive RGDs, one-release coexistence, maintainer agreement |
| Number of fresh installs needed | all | up to ten fresh installs (including the OAP install of I4) plus one disposable environment; I3 and I4 can merge if I3 is green first time |

## Open questions

1. Is `bedrockagentcorecontrol` served by the managed ACK capability, with no service disabled?
   (L0; decides L7.)
2. Does an ACK resource in a namespace without a matching selector stay unreconciled, or fall
   back to the capability role? (L0 check 12; decides L1b for `prometheusservice`.)
3. Which managed kro version is served today? (L0.)
4. Can CloudFormation create the hub AMP Scraper in the right order relative to the hub and the
   AMP Workspace? (L8.)
5. Should spoke metrics move to an in-cluster collector (L4b), given cost and dashboard parity?
6. Can an OAM trait emit a scoped `IAMRoleSelector` safely (cluster-scoped object, name
   collisions between applications of one namespace)? (L2, L5.)
7. Management roles for new ACK service groups: Taskfile path or ACK-created path? (L1b,
   maintainer review.)
8. Flag names and the `backend` value name are a proposal; maintainers may prefer others.
9. Is the workshop ever deployed with a provider other than `kind-kro-ack`? If yes, the L9
   overlay change must be documented as a deployment setting.
10. Timing and owner of the D4 agreement with the OAP maintainers.

## Alternatives rejected

| Alternative | Why rejected |
|---|---|
| Remove Crossplane from every provider | Out of scope: `kind-crossplane`, `byoc` and `terraform` rely on it, and some resources have no ACK controller. |
| Set `crossplane: false` in the base overlays (`gitops/overlays/**`) | These overlays serve every provider; this would break `kind-crossplane`. |
| Use only a `provider NotIn [kro-ack]` selector for the spoke step | The `kind-kro-ack` hub also carries `provider: kro-ack`, and a label selector cannot express an OR; it removes Crossplane from hub and spokes at once. Kept for the hub step (L10). |
| A selector `enable_x NotIn ['true']` on Crossplane entries as the flag | Would remove Crossplane from a non-kro-ack cluster that receives the flag by mistake, with nothing in its place. |
| A new field in the `rg-eks` addons JSON to carry the flag | The pivoted hub shares that ACK resource and its config secret holds keys kro does not know; a template change would overwrite them (#1233). |
| Adopt resources of existing installations | Adoption keys differ per resource, Policy needs `adoption-fields`, and OAP's `prune: true` makes in-place switching unsafe (D6). |
| Keep Java on KubeVela to show both approaches | Keeps KubeVela required on `kind-kro-ack` and blocks L11 (D3). |
| Move Grafana Workspace and Scrapers to ACK | No ACK controller for Managed Grafana and no Scraper in `prometheusservice` today. |
| Put spoke Scrapers in the CloudFormation stack | Spokes are created after the stack (including spokes requested from Backstage); a static stack cannot hold them. |
| Remove `provider-aws-secretsmanager` as a separate work item | No GitOps path installs it on any provider; only the `terraform` provider installs it directly. Optional cleanup of dead values only. |
| One big-bang PR per repo | Too large to review and test; per-batch flags let each batch be validated and rolled back on its own. |
| Migrate KubeVela together with Crossplane | KubeVela removal changes the public OAM API of OAP and needs maintainer agreement; decoupling lets Crossplane leave spokes earlier. |
