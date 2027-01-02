# aiops-agent (addon chart)

GitOps-managed form of the PEEKS read-only platform-engineering agent — the whole OAP
Strands agent stack as **one** KubeVela `Application`:

- `aiops-agent` (agent) — the agent brain (Bedrock via bifrost, 2-mode)
- `skills-mcp` — PEEKS `.kiro/skills` served to the agent
- `eks-read-mcp` — read-only EKS MCP (supergateway → awslabs eks-mcp-server)
- `argocd-status-mcp` — read-only "Argo CD Applications not Synced+Healthy" tool; rendered only when `images.argocdStatusMcp.tag` is set (see below)
- `chat-ui` — Keycloak-gated A2A chat front-end
- `aiops-agent-memory` — AgentCore session memory (Crossplane `bedrockagentcore` provider)
- incident bridge (SNS/SQS + AMP `AlertManagerDefinition` + `incident-bridge`) — autonomous-remediation demo

It renders `files/aiops-agent-app.yaml` via `.Files.Get | replace` so the embedded
AlertManager Go-templates (`{{ .CommonLabels.alertname }}` …) are preserved verbatim and
never evaluated by Helm — only the `REPLACE_*` tokens are substituted.

## Images

Defaults to the workshop-generic **public** registry (anonymous pull), pinned by tag —
participants never build their own:

| value | default |
|---|---|
| `imageRegistry` | `public.ecr.aws/seb-demo` |
| `imageTag` | `v1` |

Published repos: `chat-ui`, `eks-mcp`, `skills-mcp`, `incident-bridge`, `strands-agent`,
`gitlab-mcp`. The `agent` component pins `imageRegistry/strands-agent:imageTag`
(carries the configurable-`max_tokens` fix — OAP [#34](https://github.com/awslabs/open-agentic-platform/issues/34)/[#35](https://github.com/awslabs/open-agentic-platform/pull/35)),
so `MAX_TOKENS` takes effect on a fresh deploy. Override `imageRegistry`/`imageTag` in the
fleet-config overlay to use your own registry.

### Per-component overrides + incident-bridge pin (deploy consigne)

`imageRegistry`/`imageTag` are the **global** default for all 6 components. You can also pin a
**single** component to a different registry/tag without moving the others, via
`.Values.images.<component>.{registry,tag}` (empty ⇒ inherit the global). Components:
`skillsMcp, agent, eksMcp, gitlabMcp, chatUi, incidentBridge`. Through the appset each is driven
by a cluster-secret annotation `aiops_agent_img_<component>_{registry,tag}`.

> **⚠ incident-bridge MUST run v1.1, not v1.** The contextId-sanitize fix (`poller.py`, avoids
> the AgentCore `sessionId` `ValidationException` that makes **every** autonomous incident fail)
> is **baked into the image** — the branch source alone is not enough at runtime. The public
> `seb-demo/incident-bridge:v1` tag predates the fix; **`v1.1` carries it**. On this integration
> branch the appset therefore **defaults `incidentBridge.tag` to `v1.1`** (the other 5 stay on the
> global `:v1`), so a fresh deploy is correct with no manual step. If you publish your own
> incident-bridge image, override it with the `aiops_agent_img_incidentbridge_tag` annotation (or
> `images.incidentBridge` in the overlay). Alternatively pin the **whole** set with global
> `imageTag: v1.1` (all 6 are published at `v1.1` on `seb-demo`).

> This chart is the **single GitOps source of truth** for the agent Application. The
> former imperative standalone bundle (`deploy/aiops-agent-app.yaml` + `BUNDLE.md`,
> single `kubectl apply`) has been **removed** to avoid a divergent second copy of the
> manifest — the canonical manifest now lives only at `chart/files/aiops-agent-app.yaml`.

## Enable / disable (default OFF)

Gated by the `enable_aiops_agent` cluster-secret label (registry `platform.yaml` selector
`enable_aiops_agent In ['true']`). That label is **not** written by hand — it is emitted by
the `platform-charts/fleet-secret` chart from the `enabledAddons` map and projected onto the
ArgoCD cluster secret by the on-cluster ExternalSecret (`creationPolicy: Merge`), exactly like
`backstage`/`keycloak`/`devlake`. So aiops-agent is toggled the same way as every other
platform addon: via `enabled-addons.yaml`, not via the RGD or a manual `kubectl label`.

Default is **OFF** — the base solution sets no `aiops_agent` flag (so no label), and the
workshop overlay ships `aiops_agent: false`. The registry entry itself is upstream in
`gitops/addons/registry/platform.yaml`; an overlay never copies it. To enable on the hub for a
deployment, flip it to `true` in the **fleet-config overlay** (no platform-repo edit):

```yaml
# <fleet-config>/overlays/environments/control-plane/enabled-addons.yaml
enabledAddons:
  aiops_agent: true
```

The fleet-secret ESO re-projects `enable_aiops_agent: 'true'` onto the hub cluster secret, the
addons ApplicationSet generates the `aiops-agent` Application, and ArgoCD syncs it. To remove:
set it back to `false` (or drop the key) — the label disappears and the Application is pruned.

> **Non-workshop fleet-config:** flipping `aiops_agent: true` alone deploys the agent and its
> `agent-access` AccessEntries (mapping `aiops-agent-role` into the `aiops-agent-cluster-read`
> group), but the group itself still needs the `aiops-agent-rbac` registry entry (see
> [Cluster read access](#cluster-read-access-rbac) below) — AmazonEKSViewPolicy alone 403s on
> nodes and on every CRD. The workshop's own fleet-config
> (`workshop/overlay/overlays/environments/control-plane/overrides.yaml`) already carries that
> entry, so the workshop path works with `aiops_agent: true` alone. A consumer running the
> solution directly (not through the workshop fleet-config) must copy that same
> `aiops-agent-rbac` block — unchanged — into its own `overlays/environments/<env>/overrides.yaml`.

## Cluster read access (RBAC)

Cluster reads go through `eks-read-mcp` only. It has its **own** ServiceAccount
(`eks-read-mcp`) and Pod Identity role (`<hub>-eks-read-mcp-<hash>-role`, from the
`aws-service-identity` trait and the platform's per-cluster naming rule, recomputed in
`templates/_helpers.tpl`), which carries only the `eks-read-access` policy. The
agent's role (`<hub>-aiops-agent-<hash>-role`) keeps only the AgentCore memory policy and
has no EKS access entry. The read identity is read-only on every fleet cluster through two layers:

- the AccessEntries associate `AmazonEKSViewPolicy` (namespaced built-ins) and map the
  role into the Kubernetes group `aiops-agent-cluster-read`. The hub entry is the
  `agent-access` component; the spoke entries come from the `aiops-agent-spoke-access`
  ApplicationSet (`templates/spoke-access.yaml`), one per spoke cluster secret on this hub
  with its real `aws_cluster_name` and region (`aws_region`, else the hub's), rendered
  from `../access-chart`. Nothing to configure; a hub without spokes gets none. These
  AccessEntry objects (namespace `aiops-agent` on the hub) are also how the agent learns
  the spoke names: eks-mcp-server has no tool that lists EKS clusters, so the prompt tells
  it to list them with `list_k8s_resources` and read `spec.clusterName`. Every entry
  reaches ACK only after the `incident-bridge-eks` IAMRoleSelector exists, because the
  managed ACK capability caches "no role selected" at a CR's first reconcile: the hub
  entry through `dependsOn: incident-bridge-selectors`, each spoke entry through a PreSync
  Job in `../access-chart` that waits for that selector. Both wait for the selector only,
  not for the whole Application to be Healthy, so a Degraded agent component does not
  hold back read access;
- the `aiops-agent-rbac` addon (`../rbac-chart`, registry entry in the workshop overlay
  `overrides.yaml`) installs a read-only `ClusterRole`/`ClusterRoleBinding` for that group
  on the hub **and** every spoke: nodes, namespaces, events, CRDs, `argoproj.io`
  Applications/ApplicationSets/AppProjects/Rollouts, ACK `*.services.k8s.aws`, `kro.run`,
  Karpenter/Auto Mode node objects. get/list/watch only — no Secrets, no ConfigMaps, no
  write verbs.

The IAM policy `eks-read-access` adds `eks:ListInsights`/`eks:DescribeInsight` on top of
the discovery calls.

`eks-read-mcp` hardening, in the manifest:

- the server is started with an explicit `--no-allow-write` (container `command`, which
  repeats the image ENTRYPOINT);
- the image is pinned by digest (`images.eksMcp.tag: v1@sha256:…`). If you override
  `imageRegistry` (or `images.eksMcp.registry`), also set `images.eksMcp.tag`: the default
  digest only exists in the default registry;
- the `eks-read-mcp-tool-access` AgentgatewayPolicy (`backend.mcp.authorization`,
  `Require`) is a tool allow-list: `tools/list` and `tools/call` see only the read tools
  plus `manage_k8s_resource` (its `read` operation; the others stay refused by the server
  flag and by `AmazonEKSViewPolicy`). Add a tool there if a new server version adds one.

> Upgrade note: an install that ran the per-cluster role names with the former inline
> spoke entries (`<role>-spoke-dev`/`-prod` in `agent-access`) and then moves to these
> ApplicationSet entries (`<role>-<cluster>`) has two CRs for the same (cluster,
> principal), which is one AWS entry for ACK. When KubeVela deletes the old CR, ACK
> deletes that AWS entry and the new CR only recreates it at its next drift resync. Ship
> both changes together; an install caught in between gets its spoke access back by
> deleting the new AccessEntry CRs (ArgoCD recreates them at once). With eks-read-mcp as
> the principal (above) the old and new entries name different roles, so an install that
> moves straight to this version is not affected.

> Known limitations:
>
> - one identity serves both the autonomous RCA path and the interactive chat, so this
>   cluster-wide read also applies to the chat until the two-agent RBAC split;
> - eks-read-mcp runs in the hub's region, so a spoke in another region gets its entry
>   (with its own `services.k8s.aws/region`) and shows up in discovery, but isn't readable
>   through eks-read yet: the server only calls `DescribeCluster` in its own region. The
>   prompt tells the agent so.

The PreSync Job that waits for the `incident-bridge-eks` selector before each spoke
AccessEntry uses a digest-pinned kubectl image from Amazon ECR Public by default (see
`access-chart/values.yaml`). On a hub that cannot pull from it, set `crdWait.image` (same name as the ack-pod-identity crd-wait hook) in the overlay
values; it is passed to the access chart. Unset, the render is unchanged.

## Per-cluster overrides (fleet-config overlay)

The appset auto-adds `overlays/clusters/<cluster>/aiops-agent/values.yaml` (last wins). Example:

```yaml
imageRegistry: "<your-account>.dkr.ecr.<region>.amazonaws.com/<your-ecr-namespace>"
imageTag: "prod-2026-09"
gitlabDomain: "gitlab.mycorp.internal"   # gitlab-mcp GITLAB_API_URL host
```

## Forge variants (GitLab / no forge)

`files/aiops-agent-app.yaml` is a **forge-neutral core**: each `REPLACE_FORGE_<SLOT>` token in
it is filled from `files/forge/<forge>/<slot>.txt` before the other `REPLACE_*` tokens. The
forge is **derived** by default (`templates/_helpers.tpl` `aiops-agent.forge`), from two values
the registry entry already injects, unless the optional `forge` chart value overrides it:

| `gitlabDomain` (`gitlab_domain_name`) | host of `fleetRepoUrl` | forge |
|---|---|---|
| set | equal to `gitlabDomain` (case-insensitive, port ignored), or no `fleetRepoUrl` | `gitlab` |
| set | another host (e.g. `github.com`) | `none` |
| empty | any | `none` |

`forge` (chart value, default `""`): `""` or `auto` keeps the derivation above, byte for byte;
`gitlab` or `none` forces that variant (e.g. `none` when `gitlab_domain_name` is set but the
fleet repo is on GitHub/GHES; `gitlab` still needs `gitlabDomain` for the API host). Any other
value fails the render. It is a chart value only (overlay values of the addon): no new
`<hub>/config` key and no registry change.

- **`gitlab`** (the workshop): `files/forge/gitlab/` holds the original text byte for byte, so
  the render is unchanged: `gitlab-mcp` + its `gitlab-mcp-token` ExternalSecret, the
  incident-bridge open-MR dup-check env (`GITLAB_*`), and the prompt rules for opening MRs.
- **`none`** (e.g. an appmod install whose fleet repo is on GitHub, or no fleet repo): no
  `gitlab-mcp`, no token ExternalSecret. The agent's `mcpServers` are
  `skills-mcp` + `eks-read-mcp` only. That list is what decides readiness (the OAP agent's
  `/ready` requires every configured server; `MCP_REQUIRED_SERVERS` is not read), so the agent
  becomes Ready without a forge. Its prompt says it has no write tool and must give each fix
  as a file path plus a minimal unified diff for a human to apply.
- **Both variants** render the incident path from the core (IAMRoleSelectors incl. the eks
  one the AccessEntries need, ACK IAM/SNS/SQS, `AmpIncident`, `incident-bridge`). It does not
  need GitLab: the bridge's open-MR dup-check and ceiling are fail-open when `GITLAB_*` is
  unset (slot `BRIDGE_ENV`), and the agent answers an incident with a text change (file path
  plus keys and values) in the none variant. Keeping it in both variants is also what makes a variant switch safe: a GitLab ->
  none switch only GCs the `gitlab-mcp` objects (no finalizer-bearing ACK/kro CR). Removing the
  incident path in the same GC pass as its IAMRoleSelectors left the ACK CRs stuck in deletion,
  with their AWS resources still present.

A GitLab install without the bot token (`aiops_agent_git_token`) still renders the GitLab
variant; making that case fail-soft is a separate change.

## argocd-status-mcp (Argo CD Application health, on with the pinned image)

`eks-read-mcp` (upstream eks-mcp-server, kept unforked) lists Applications without status
and cannot filter on status, so a complete "which apps are not Synced and Healthy?" answer
means reading every Application (about 33 KB each: 183 Applications were 6.1 MB on a live hub). `argocd-status-mcp`
(`src/argocd-status-mcp`, FastMCP) has ONE tool, `argocd_unhealthy_applications(cluster?,
addon?)`: it lists every Application in `argocd` page by page and returns `total`,
`unhealthy`, counts per `<sync>/<health>` and one compact row per not-green app (name,
destination cluster and namespace, sync, health, `operationState.phase`, first condition
message ≤ 200 chars), at most 50 rows (`MAX_ROWS`; counts and `truncated` stay exact). A
missing status counts as `Unknown`. On 183 Applications with one unhealthy, the answer is
about 350 characters; with every app broken it stays near 4.5k tokens.

- Identity: its own ServiceAccount and in-cluster token; no IAM, Pod Identity or AccessEntry.
- RBAC: a Role in `argocd` with `get`/`list` on `applications.argoproj.io` only (no secrets,
  no write, nothing cluster-wide), bound to that ServiceAccount.
- Gateway: route `/mcp/argocd-status-mcp`, stateless backend, `Require` allow-list with the
  one tool.
- **On/off**: `images.argocdStatusMcp.tag`, pinned to `v1` by default (on). Empty = the component is not rendered,
  it is not in the agent's `mcpServers` (the OAP `/ready` set) or `dependsOn`, and the prompt
  keeps the per-Application sweep rule; the render is byte-identical to the chart without
  this feature. It does NOT inherit `imageTag`, so an install never waits on an unpublished
  image. With a tag set (image built by `buildspec*.yaml`), it is on: the agent then waits
  for it like any other MCP server, and its prompt prefers this tool for Application
  health/sync questions: a note placed right before the per-Application sweep rule tells it
  to call the tool first, in one call, and to keep the per-Application read as the fallback.

## gitlab-mcp (agent write path)

The `gitlab-mcp` component (supergateway wrapping upstream `@zereight/gitlab-mcp`,
stateful, exposed via AgentGateway at `/mcp/gitlab-mcp`) gives the agent its
branch/MR write path. The GitLab PAT is **never baked into the image** — an
ExternalSecret pulls it from Secrets Manager (`<clusterPrefix>-hub/secrets:git_token`,
the same canonical PAT the ArgoCD repo-creds use) via the `aws-secrets-manager`
ClusterSecretStore and injects it as `GITLAB_PERSONAL_ACCESS_TOKEN`. Set `gitlabDomain`
(from the `gitlab_domain_name` cluster-secret annotation) so `GITLAB_API_URL` resolves.

## AMP incident path (native — reads the Workspace CR, no id literal)

The AMP AlertManagerDefinition + SNS/SQS incident sub-graph is provisioned by the
**`AmpIncident` kro RGD** (`files/amp-incident-rgd.yaml`), which reads the AMP workspace
id **live from the Crossplane `Workspace` CR** via `externalRef` +
`${ampworkspace.status.atProvider.id}` — so there is **no `ampWorkspaceId` value and no
cluster-secret stamp**. Requirements (both shipped in the chart):

- the `AmpIncident` instance's `workspaceName` must match your AMP `Workspace` CR name
  (default `<clusterPrefix>-amp`);
- the bundled `kro-amp-workspace-reader` ClusterRole/Binding grants the kro
  capability controller (`<clusterPrefix>-hub-kro-capability-role/KRO`) read on
  `amp.aws.upbound.io/workspaces` — **without it `externalRef` is forbidden (RBAC)** and
  the instance stays `ERROR: cannot get resource workspaces`.

Validated live: `externalRef` + CEL resolve the real `ws-…` id, and the
RGD compiles to `Active`/`GraphAccepted`.

## Values

| key | source annotation | notes |
|---|---|---|
| `imageRegistry` | `aiops_agent_image_registry` | default `public.ecr.aws/seb-demo` |
| `imageTag` | `aiops_agent_image_tag` | default `v1` |
| `images.<component>.{registry,tag}` | `aiops_agent_img_<component>_{registry,tag}` | per-component override; empty ⇒ inherit global. `incidentBridge.tag` defaults to `v1.1` (see Images). Exception: `argocdStatusMcp.tag` empty ⇒ that component is off (no inheritance) |
| `accountId` | `aws_account_id` | required |
| `clusterPrefix` | `resource_prefix` | required |
| `cloudfrontDomain` | `ingress_domain_name` | chat-ui ingress host |
| `gitlabDomain` | `gitlab_domain_name` | gitlab-mcp `GITLAB_API_URL` host (PAT via ESO); with `fleetRepoUrl` it selects the forge variant (see Forge variants) |
| `fleetRepoUrl` | `overlay_repo_url`, else `fleetRepoURL` if ≠ `addonsRepoURL` | **derived** by the registry entry (same resolution as `gitops/bootstrap/addons.yaml` `$overlay`); the chart strips scheme+host and `.git` to get the MR project. Empty ⇒ bridge dup-check off (fail-open) |
| `forge` | — | optional override of the derived forge: `""`/`auto` (default), `gitlab`, `none` |
| `gitlabMrProject` | — | **deprecated** explicit MR-project override; wins over `fleetRepoUrl` when set |

## AWS read access and Ops skills (optional, both OFF by default)

Two independent options let the agent run AI/ML operational reviews of an AWS account. Neither
changes a default install: the render is identical except for an empty `OPTIONAL_SKILLS` env on
`skills-mcp`.

| Value | Default | What it does |
|---|---|---|
| `opsSkills.enabled` | `[]` | Serves the named skills from the skills-mcp image and lists them in the agent's system message. Names: `bedrock-operation-review`, `bedrock-adoption-readiness`, `agentcore-ops-review`, `agentcore-observability-setup`, `sagemaker-ai-ops-review`, `aiml-access-diagnostics`. |
| `awsApiMcp.enabled` | `false` | Adds the `aws-api-mcp` component (one tool, `call_aws`) and its IAM role. Needs `images.awsApiMcp.tag` (no default: nothing is published). |
| `awsApiMcp.extraReadActions` | `[]` | Extra `service:List*/Get*/Describe*` actions for the role. Anything else fails the render. |

Enable the tool and the skills together: the skills read AWS state through the tool. Without the
tool the agent uses them as a method and asks the user to run the CLI commands.

```yaml
# overlays/clusters/<cluster>/aiops-agent/values.yaml
awsApiMcp:
  enabled: true
images:
  awsApiMcp: { tag: "<your tag>" }      # built from src/aws-api-mcp
  skillsMcp: { tag: "<your tag>" }      # built with workshop/aiops-agent/buildspec.yaml, carries the ops skills
opsSkills:
  enabled: [bedrock-operation-review, agentcore-ops-review, sagemaker-ai-ops-review]
```

### Where the skills come from

Six skills of [aws/tools-for-devops-agent](https://github.com/aws/tools-for-devops-agent), vendored
at a pinned commit under `ops-skills/` with its Apache-2.0 `LICENSE` and `NOTICE`. **They are
sample code**: test them outside production. `ops-skills/UPSTREAM.md` lists the exact edits (two
tool names renamed) and what was checked. `ops-skills/sync.sh` re-vendors them; the large
`aws-eks-operations-review` (about 5 MB) is not included. The skills are baked in the image at
`/payload/skills-optional`, so **the skills-mcp image must be rebuilt** from this repo with
`workshop/aiops-agent/buildspec.yaml` (base from `src/skills-mcp` + `skills-overlay/Dockerfile`)
before `opsSkills.enabled` has any effect. The render fails when `opsSkills.enabled` is set while
`images.skillsMcp.tag` is a published tag (v1, v1.1, v2, v3 or v4, also pinned as `tag@sha256:...`),
because those images do not carry the skills. `list_skills` reads descriptions with a
YAML parser, so folded (`>`) and multi-line descriptions are no longer cut to `>` or to their first line.

### The `aws-api-mcp` tool and its role

* The awslabs [AWS API MCP server](https://github.com/awslabs/mcp/tree/main/src/aws-api-mcp-server),
  pinned in `src/aws-api-mcp/Dockerfile` (1.6.1), with `READ_OPERATIONS_ONLY=true`, telemetry off, no
  local file access. Only `call_aws` is let through the gateway, and only the agent's
  ServiceAccount may call it (a `Require` policy on `jwt.sub` on the HTTPRoute: the gateway's own
  rule accepts any authenticated caller). The image installs with `src/aws-api-mcp/constraints.txt`,
  which pins the transitive dependencies.
* **Version and advisories.** The package has four published advisories (CVE-2026-16584 fixed in
  1.3.47, CVE-2026-125271 fixed in 1.5.1, CVE-2026-115413 fixed in 1.6.0, CVE-2026-4270 fixed in
  1.3.9, read on the repository's security advisories on 2026-12-03). 1.6.1 is above all of them.
  CVE-2026-16584 is the one where the read-only policy check was skipped when its data failed to
  load at startup. Re-check the advisories before changing the pin.
* **IAM** (ACK `iam` Role + `eks` PodIdentityAssociation through the existing IAMRoleSelectors, no
  Crossplane): `files/aws-api/read-actions.yaml` lists the allowed actions (List/Get/Describe on
  Bedrock, AgentCore, SageMaker, CloudWatch, Service Quotas and the few services the skills read:
  IAM policies, Organizations policies, VPC endpoints, CloudTrail selectors, Health, Cost
  Explorer). The role carries an explicit Deny (`files/aws-api/deny-actions.yaml`) on model and
  endpoint invocation, secrets and parameters, S3 objects, KMS decrypt, CloudWatch Logs content
  and the Get* calls that return credentials or data (registry login credentials, Redshift
  credentials, Glue connections, DynamoDB items, Kinesis records, EC2 password data and console
  output, CodeCommit files, STS session credentials). Tests fail if an action outside
  List/Get/Describe appears. `extraReadActions` checks only the verb shape, not the content of what
  an action returns.
* The trust policy is limited to the install's account and hub cluster (`aws:SourceAccount`,
  `aws:SourceArn`).
* **`eks get-token`**: the upstream server treats it as read-only, so `call_aws` can mint a
  short-lived EKS bearer credential for this role. That is harmless while the role has no EKS
  access entry. Never add an access entry for this role.
* The role is created in the hub account and region of the install. For other accounts, deploy a
  second instance or extend the role yourself: this chart does not assume a role in other accounts.

### What the role does not allow

Left out on purpose because the response can carry data: `bedrock-agentcore:GetAgentRuntime`
(environment variables), `bedrock:GetAgent`, `GetAgentVersion`, `GetPrompt` (instructions and
prompt text), `bedrock-agentcore:ListMemoryRecords` (memory content), CloudWatch Logs content,
Lambda/ECS configuration, the SageMaker descriptions that return container environment,
hyperparameters or pipeline definitions (`DescribeTrainingJob`, `DescribePipeline`,
`DescribeInferenceRecommendationsJob`, `DescribeProject`; the SageMaker review then reports the
affected check as a visibility limit), and the read-like `iam:SimulatePrincipalPolicy` and
`cloudtrail:LookupEvents`. The skills then report a visibility limit for the affected check
(runtime status details, agent configuration, memory record counts, "logs arriving",
host-side configuration). Add `GetAgentRuntime` and similar through `awsApiMcp.extraReadActions`
only after deciding that the output may reach the model.

### Risks

* **Read access is not harmless.** Allowed calls still return IAM and Organizations policy
  documents, bucket and key policies, SageMaker `DescribeModel` and `DescribeInferenceComponent`
  results (the container `Environment` map can hold secrets; the VpcConfig check needs them),
  alarm and quota data, and account structure. All of it goes to the model and can show in chat.
  The agent is told to summarise and not paste it. Where model environments may hold secrets,
  leave `sagemaker-ai-ops-review` out of `opsSkills.enabled`.
* **The server is `no-auth` on a ClusterIP**: the callers are limited by the `Require` policy on the
  agent's ServiceAccount subject (a caller with any other valid identity is refused), the tool by
  the gateway allow-list, and the network path by the NetworkPolicy (ingress from
  `agentgateway-system` only; the gateway runs there, so it does not narrow the callers by itself).
  A CNI that does not enforce NetworkPolicy removes that layer. The `jwt.sub` policy needs the
  agent to present its own ServiceAccount identity (OAP default `propagateCallerToken: "false"`);
  if it does not, `call_aws` is refused (fail closed). Check it on a live hub before relying on it.
* `READ_OPERATIONS_ONLY` is a filter inside the server (and one of its advisories was a bypass).
  The role is the real boundary.
* The skills come from another product and were written for its tools and guardrails. The system
  message says the DevOps Agent statements do not apply; treat results as advisory and review them
  before acting.
* `suggest_aws_commands` is not exposed because it sends the query text to an AWS-hosted
  endpoint outside the cluster.

### Upgrade note

The default render adds an empty `OPTIONAL_SKILLS` env to `skills-mcp`, so an existing install
rolls that pod once. Nothing else changes while both options stay off. The two options are
independent: `opsSkills` (skills-mcp parser and optional skills) and `awsApiMcp` (the tool and its
role) can be reviewed and enabled separately.

### Not verified here

The image was built locally only (not published).

Seen on a test cluster:

- ACK created the `<prefix>-aws-api-mcp-role` role (Synced).
- The `aws:SourceArn` trust condition matched what the Pod Identity service sends.
- The agent presented its own ServiceAccount identity to the gateway and passed the `jwt.sub` policy.
- agentgateway sends its own Service name (`agentgateway-proxy.agentgateway-system.svc.cluster.local`)
  as `Host`, so `AWS_API_MCP_ALLOWED_HOSTS` lists it next to the Service names (a render test checks
  it). With that host fixed, the OAP `/ready` check worked with one more MCP server in `mcpServers`.

Open points: whether the `jwt.sub` policy refuses another valid identity; whether the CNI enforces
the NetworkPolicy; and agent access to the spoke clusters (untested).
