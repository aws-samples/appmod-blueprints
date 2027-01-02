# Design: Record DORA deployments from Argo Rollouts via SQS

Status: Implemented in #1338 (open), branch `feat/dora-rollout-sqs`. This doc matches that branch at `31da2446`; where it differs from earlier review rounds, the change is noted.
Scope: `argo-rollouts` addon, `ack-pod-identity` and `crossplane-pod-identity` (argo-rollouts identity), a new hub-side `devlake-spoke-queue` addon and `DevlakeSpokeQueue` RGD, `devlake` chart (shared consumer), `cicd-pipeline` RGD (one ConfigMap added, the push-based DORA path removed), both cluster providers, `kind-kro-ack` and `kind-crossplane` (a new `<prefix>-cluster-mgmt-sqs` role), `scripts/create-cross-account-roles.sh`, both teardown sweeps, and an AMP alert in `observability-aws`.

## Problem

Before this change, a GitLab push submitted `<name>-dora-deployment-workflow` (`doradeploy` in
`gitops/addons/charts/kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml`), which:

- logged into the dev or prod spoke (`aws eks update-kubeconfig`) and polled the Rollout for up to 20 minutes, matching on image tag;
- for prod pushes, read `deployment/prod/*.yaml` through the GitLab API to find the deployed tag (`resolve-deployed-tag`);
- needed `eks:DescribeCluster`, an `AmazonEKSClusterAdminPolicy` access entry on the dev spoke (`accessentry`), and an `AmazonEKSAdminViewPolicy` access entry on prod (`prodaccessentry`);
- only recorded deployments that started with a push. Rollbacks, re-promotes and aborts that didn't come from a push were missed, and a rollout that waited more than 20 minutes was never recorded.

The measuring-platform-success blog (`containers-blog-maelstrom/measuring-platform-success-blog`) records deployments with Argo Rollouts notifications instead. That approach can't post to DevLake directly here: DevLake runs on the hub and the Rollouts run on the spokes, and making DevLake reachable from the spokes would be a new network exposure.

### Alternatives rejected

| Option | Why not |
|---|---|
| Rollouts `webhook` → DevLake | DevLake would need to be reachable across clusters (new exposure). |
| Argo CD notifications (EKS Capability) | The capability has no `webhook` service, and any URL must be public `https`. It supports `awssqs` and `eventbridge`, but its health is per Application, its logs are off by default, and the capability role is managed outside this repo. |
| SNS | Rollouts notifications have no SNS service (`Publish` needs SigV4). SNS pushes to a public endpoint, so it would still need an SQS queue to deliver privately. Revisit only for fan-out, and do the fan-out on the hub Sensor instead. |
| Per-app queues created by `cicd-pipeline` | Every pipeline would carry 2 queues, an IAM policy, role, SA, pod identity association and EventSource, and the spoke IAM would need a wildcard per cluster. Its only advantage, per-app isolation, is weak: a spoke's role could write every app's queue on its cluster anyway. |
| Spoke names listed in DevLake chart values | Cluster names are customer-supplied and can't be derived from `resourcePrefix`. A hand-maintained list also misses new spokes. Queues come from the fleet instead (section 3). |
| One shared EventSource and Sensor for all spokes | Both list their sources explicitly, so they'd need the spoke list again; one EventSource pod has one identity, so its role would need every queue. Per-spoke pairs cost two small pods per spoke. A hub-side controller that keeps one shared pair up to date is the alternative at fleet scale. |
| Queue in the hub (DevLake RDS) region | Considered in review. Spoke cluster secrets don't carry the hub's region, so it needed a new `hub_region` annotation on both providers. The queue now lives in the **spoke's** region, which needs nothing new. Revisit only if someone needs queues elsewhere (see open questions). |

## Design

```
spoke (labeled enable_devlake_spoke_queue=true, environment=dev|prod)     hub, devlake namespace
Rollout ─ Healthy / Degraded ─┐
argo-rollouts notifications ──┴─awssqs──▶ SQS <prefix>-dora-<spoke>   (the spoke's account and region)
  (default subscription: every Rollout)        │  long poll
                                               ▼
                                     EventSource dora-deployments-<spoke>      (per spoke, Pod Identity,
                                                                                consumer role in the hub's account)
                                               │  publishes
                                               ▼
                                     EventBus dora-deployment-events           (shared, devlake chart)
                                               │
                                               ▼
                                     Sensor dora-deployments-<spoke>           (per spoke, runs as
                                               │  submits, with this spoke's      dora-deployment-sensor;
                                               │  DevLake environment             retried, alerted in AMP)
                                               ▼
                                     WorkflowTemplate dora-record-deployment   (shared, devlake chart)
                                       read ConfigMap dora-app-<namespace>     (written by cicd-pipeline)
                                       → connection name, repo URL, image repository
                                       POST devlake-lake:8080/plugins/webhook/connections/by-name/<connection>/deployments
```

The per-spoke queue, identity, EventSource and Sensor are one `DevlakeSpokeQueue` instance, rendered on the hub by the `devlake-spoke-queue` addon (`destinationHub`) from the spoke's cluster secret.

Principles:

- The spoke sends a **plain rollout event that knows nothing about DevLake**. All DevLake details stay on the hub.
- **One queue per spoke, created from the fleet.** Each spoke's cluster secret produces that spoke's queue, EventSource and Sensor on the hub. No cluster names are hard-coded or derived from `resourcePrefix`; `resourcePrefix` only namespaces the queue name within the account. New spokes get a queue automatically.
- **The queue is in the spoke's region and account; everything else is on the hub.** The spoke sends within its region and account; the hub's EventSource polls the queue there. The consumer's IAM role and pod identity association are in the hub's account, and the queue policy allows that role by ARN, so a spoke in another account works the same way (section 6). Nothing DORA-specific is installed on a spoke except its Rollouts notification config.
- **The environment comes from the hub's view of the spoke, not from the sender.** It is the spoke cluster secret's `environment` label, mapped to a DevLake environment. Each spoke's argo-rollouts role can send only to its own queue (exact ARN), so a dev spoke can't produce PRODUCTION records.
- **The pipeline owns everything app-specific.** The consumer is generic: it knows nothing about GitLab, the `team-` namespace convention, or ECR naming. `cicd-pipeline` records, per app, the DevLake connection name, the real repo URL and the image repository in one ConfigMap in `devlake`. Events from namespaces without such a ConfigMap are skipped.
- DevLake stays private. The hub pulls from SQS, so nothing is exposed.

### How it's triggered

There is no schedule. The EventSource long-polls its queue (each receive waits up to 20 seconds). When the Rollouts controller sends a message (the `awssqs` notifier sends with `DelaySeconds: 10`), the EventSource receives it within about 10–30 seconds, publishes it on `dora-deployment-events`, and the spoke's Sensor creates a `dora-record-deployment` Workflow.

The EventSource deletes the message from SQS once the bus has it, and in Argo Events v1.9.10 the JetStream Sensor acks every event after its trigger runs, whether the trigger succeeded or not. So nothing is redelivered after that point, and a record can be lost in two places, reported differently:

| Where the record is lost | Retried by | Reported |
|---|---|---|
| The Sensor can't submit the Workflow | The trigger's `retryStrategy` (section 6) | **Alerted:** `DoraDeploymentNotRecorded` in AMP (section 9) |
| A submitted Workflow exhausts its retries | The template's `retryStrategy` (section 4) | **Not alerted yet:** the Workflows controller counts it in `dora_record_deployment_failed_total`, which AMP doesn't scrape (open questions) |

### DevLake API support (checked against the source)

- `v1.0.3-beta14` (`backend/plugins/webhook/impl/impl.go`) registers:
  - `connections/by-name/:connectionName/deployments`;
  - `connections/by-name/:connectionName/pull_requests`;
  - `connections/by-name/:connectionName/issues`;
  - the existing `connections/:connectionId/…` routes, so the `dorapullrequest` and `doraincident` workflows keep working unchanged.
- `v1.0.3-beta7` already has the same `by-name` routes, so this doesn't depend on the upgrade.
- beta14 also adds `projects/:projectName/deployments`. Don't use it: it finds or creates a separate connection named `<project>_deployments`. Deployments would land in a different connection from the PRs and incidents in `<app>_webhook`.
- **Auth:** beta14 adds an auth chain to the lake API (`RestAuthentication` for `/rest/*`, a push-key gate for `/push/*`, OIDC, then `RequireAuth`). `RequireAuth` is a no-op unless `AUTH_ENABLED=true`, and `AUTH_ENABLED` defaults to false (`helpers/oidchelper/config.go`). Calls to `devlake-lake:8080/plugins/...` without a key keep working, as the setup workflow already relies on.
  - If `AUTH_ENABLED` is ever turned on, the consumer must call `/rest/plugins/webhook/connections/by-name/...` with an API key whose allowed path covers `/plugins/webhook/.*`.
- **Which deployments count:** DevLake links incidents only to successful `PRODUCTION` deployments (`plugins/dora/tasks/incident_deploy_connector.go`), and lead time also only uses `PRODUCTION` deployments (`change_lead_time_calculator.go`). `DEVELOPMENT` records are stored but don't move the DORA dashboards.

### Event schema (spoke → SQS)

```json
{
  "result": "SUCCESS | FAILURE",
  "rollout": "<rollout name>",
  "uid": "<rollout.metadata.uid>",
  "namespace": "<rollout namespace>",
  "images": ["<image of each container in the pod template>", "..."],
  "revision": "<rollout.argoproj.io/revision annotation>",
  "podHash": "<rollout.status.currentPodHash>",
  "finishedAt": "<the time the notification is sent, UTC>"
}
```

- There's no `environment` field: the hub sets it from the spoke's cluster secret.
- `images` lists **every** container, so a sidecar listed first doesn't hide the app image. The consumer picks the one from the app's image repository.
- `finishedAt` is the time the notification is sent. **Differs from review:** an earlier revision used the `Healthy` / `Progressing` condition's `lastTransitionTime`, but the trigger fires in the reconcile that reaches the state, when those conditions still hold the previous revision's time (seen on a cluster: revision 2 went out stamped with revision 1's time). The send is within seconds of the state change.
- There is no deployment duration: a Rollout doesn't expose when its ReplicaSet was created, so the record's created, started and finished dates are all `finishedAt`. DevLake's DORA metrics read only the finished date.
- `uid` and `revision` together identify one rollout of one Rollout object. `uid` keeps record ids unique across two spokes with the same `environment` label and after a Rollout is deleted and re-created, which restarts its revisions at 1. `podHash` is for debugging only.
- `result` is `SUCCESS` or `FAILURE`, the only deployment results DevLake beta14 defines (`core/models/domainlayer/devops/cicd_pipeline.go`). There's no `ABORT`, so an aborted canary is a `FAILURE`.

### Why `oncePer` uses the revision, not the pod hash

notifications-engine never clears an `oncePer` entry when the condition goes false (`pkg/controller/state.go`). It keeps up to 100 entries (`notifiedHistoryMaxSize`), keyed by the `oncePer` value. Keying on `currentPodHash` would therefore drop rollbacks: rolling back to a revision that was Healthy before brings back a pod hash that already has an entry, so no SUCCESS is sent.

`rollout.argoproj.io/revision` on the Rollout increments on every rollout, including a rollback to an older ReplicaSet. Keying `oncePer` on it records every rollout once. Keying the DevLake record `id` on it, together with the Rollout `uid`, means a rollback gets its own record instead of overwriting an earlier one.

`oncePer` doesn't need the `uid`: the controller keeps its `notified` state in an annotation on the Rollout, so a re-created Rollout starts with fresh state.

## Changes

Commits on `feat/dora-rollout-sqs`, in order. Each is self-contained; the path only starts recording once all of them are in.

### 1. Crossplane IRSA trust (`crossplane-pod-identity`)

The argo-rollouts IAM role is created by the pod identity chart for the cluster's provider. It is IRSA (`skipPIA: true`), because the AMP analysis gate's SigV4 library (`prometheus/common/sigv4`) only reads web-identity tokens.

| Provider | Chart and overlays | Trust policy |
|---|---|---|
| kro-ack (default) | `ack-pod-identity`, enabled in `overlays/environments/{dev,prod}/ack-pod-identities/values.yaml` | IRSA when `skipPIA` and `aws.oidcIssuer` are set. Already worked. |
| Crossplane | `crossplane-pod-identity`, enabled in `overlays/environments/{dev,prod}/pod-identities/values.yaml` | Trusted only `pods.eks.amazonaws.com`, so the IRSA annotation could not assume it (the AMP gate included). **Fixed:** the same IRSA trust branch as the ACK chart. |

- `crossplane-pod-identity/templates/role.yaml`: when `skipPIA` is true and `aws.oidcIssuer` is set, trust the cluster's IAM OIDC provider (which the platform-cluster Composition already creates), scoped to the service account. Otherwise unchanged.
- `registry/core.yaml` (`pod_identities`): passes `oidcIssuer` from `eks_oidc_provider` (Crossplane's annotation), falling back to `eks_oidc_issuer` (kro-ack's).
- Both charts carry a `TODO(pod-identity)`: once `argoproj/argo-rollouts#5010` is released, move argo-rollouts to Pod Identity (`skipPIA: false`), drop the role-arn annotation, and keep the policy.

### 2. `<prefix>-cluster-mgmt-sqs` role (both providers)

The managed ACK capability can only act through `<prefix>-cluster-mgmt-*` roles (it has `AssumeWorkloadRoles` and `ManageIRSARoles` only), and there was none for SQS. `amp-incident` uses a dedicated `cluster-mgmt-incident-bridge` role for the same reason.

- `cluster-providers/kind-kro-ack/Taskfile.yaml` and `kind-crossplane/Taskfile.yaml`: `sqs` is a ninth `cluster-mgmt` service (create, bring-your-own, teardown delete), with the same trust as the others.
- No AWS managed policy (`AmazonSQSFullAccess` is account-wide). An inline `sqs-dora-queues` policy allows only `CreateQueue`, `DeleteQueue`, `Get/SetQueueAttributes`, `GetQueueUrl`, `Tag/UntagQueue` and `ListQueueTags` on `arn:aws:sqs:*:<account>:<prefix>-dora-*`.
- `common/scripts/mgmt-roles-verify.sh` (`privilegedSteps: external`) checks the role and its inline policy.
- `config.yaml`: `sqs` is listed for `hub.iam.clusterMgmtRoleArns` (bring your own).
- `scripts/create-cross-account-roles.sh` (the manual helper for spokes in another account): creates `<prefix>-cluster-mgmt-sqs` in the spoke's account with the same inline policy, scoped to that account's `<prefix>-dora-*` queues. It also gives `rds` the policy entries it lacked, which stopped the script under `set -u` before any later role. The script's other roles are broader than the same-account ones; tightening them is a separate PR.

### 3. Teardown sweeps

The `DevlakeSpokeQueue` graph orders deletion (section 6), so a queue normally goes with its instance. These are the fallbacks for a stranded Queue CR:

- **`task destroy`** (`scripts/sweep_lib.py`): `record-app-resources.py` also records a queue CR's namespace. `select_app_resources` keeps a recorded queue whose CR was in `devlake` and whose name starts with `<prefix>-dora-`, next to the exact `amp-incident` names. Records without a namespace never match. The documented residual case: another install in the same account whose prefix is exactly `<prefix>-dora`, and a spoke of ours named `dora-<their spoke>`.
- **Workshop teardown** (the extended sweep's tag-driven final net): an `("sqs", "*")` handler resolves the queue URL and deletes it. The sweep context has an SQS client, and the classifier treats `AWS.SimpleQueueService.NonExistentQueue` / `QueueDoesNotExist` as already gone.
- **Limit:** the final net discovers tagged resources in the sweep's region only. A spoke in another region has its queue there, so a stranded queue in that region is left for `task destroy`, which records each queue's region from its ARN.

### 4. Shared consumer (`devlake` chart)

| File | Resource |
|---|---|
| `values.yaml` (new) | The chart's own values (the upstream DevLake values stay in `configs/devlake/values.yaml`). |
| `templates/dora-deployment-events-eventbus.yaml` | EventBus `dora-deployment-events` (JetStream, 3 replicas, same spec as the team namespaces) and its PDB. Named, not `default`, so nothing else in the namespace uses it by accident. |
| `templates/dora-deployment-sensor-rbac.yaml` | ServiceAccount `dora-deployment-sensor`, which every per-spoke Sensor runs as. It may only `create` and `list` Workflows in `devlake` and `get` the `dora-record-deployment` WorkflowTemplate: the `argoWorkflow` trigger reads the template before submitting and lists Workflows after (both were PermissionDenied on a cluster without them). |
| `templates/dora-record-deployment-workflowtemplate.yaml` | WorkflowTemplate `dora-record-deployment`, its ServiceAccount, and a Role that can only `get` ConfigMaps and report step results. |
| `templates/dora-deployment-tracking-hub-configmap.yaml` | ConfigMap `dora-deployment-tracking-hub` with the hub's account (`hubAccountId`, from the hub's cluster secret), which every `DevlakeSpokeQueue` instance reads (section 6). The render fails if the account is empty. |

Values:

```yaml
doraDeploymentTracking:
  enabled: true        # install the EventBus, the Sensor identity and the WorkflowTemplate
  dryRun: false        # true: only log the record it would send (for troubleshooting)
  devlakeApiUrl: http://devlake-lake.devlake.svc.cluster.local:8080
  scriptImage: alpine/k8s:1.37.3   # bash, kubectl, jq, curl; kubectl matches the clusters' 1.37
```

There is **no dry-run phase**: `dryRun` defaults to `false`, and the push-based path is removed in the same PR (section 8), so deployments are never counted twice.

`dora-record-deployment` runs one inline script:

1. **Validate the message:** `namespace` (a DNS label), `result` (`SUCCESS`/`FAILURE`), `finishedAt` (RFC 3339), `revision` (positive integer), `uid` (UUID), rollout name. Anything else is skipped (exit 0, no retry). The body is untrusted: it's passed as an environment variable and only read through `jq`.
2. **Read `dora-app-<namespace>`.** Missing: not a pipeline app, skipped. Present but incomplete: fail.
3. **Pick the app image:** the image from the ConfigMap's `imageRepository` with a 40-hex commit tag, in any container. None (placeholder, gate or another app's image): skipped.
4. **Check the DevLake connection by name.** 404: skipped.
5. **Post the record:** id `<uid>-<revision>-<result>`, `environment` from the trigger, one deployment commit (`repoUrl` from the ConfigMap, `commitSha` from the image tag), created = started = finished = `finishedAt`. `refName` is left out: a rollout event doesn't say which branch it came from.

Kubernetes or DevLake being unavailable exits non-zero, and `retryStrategy` retries (6 attempts, exponential backoff, about 10 minutes). `argo_workflows_dora_record_deployment_failed_total{environment}` counts workflows that failed after every retry; a failure there is a lost record. It counts only Workflows that ran: a Sensor that can't submit one is covered by the trigger's retry and the alert in section 9. This metric isn't in AMP yet (follow-up, see open questions).

### 5. `dora-app-<namespace>` ConfigMap (`cicd-pipeline` RGD)

New resource `doraappconfig`:

```yaml
name: dora-app-${schema.spec.namespace}     # e.g. dora-app-team-rust
namespace: devlake
data:
  connectionName: ${schema.spec.application.name}_webhook    # the connection the DORA setup creates
  repoUrl: https://${gitlab.hostname}/${gitlab.username}/${application.name}.git   # the URL the pipeline clones
  imageRepository: ${ecrmainrepo.status.repositoryURI}
```

- Keyed by `spec.namespace` (`team-<app>` from the Backstage template), the namespace the app's Rollouts run in on the spokes.
- `repoUrl` equals today's push `git_http_url` for GitLab, so DevLake's deployment-commit ids keep their form.
- No `ownerReference` (an owner can't be in another namespace) and no Argo CD tracking-id; kro owns its lifecycle. The kro capability may manage ConfigMaps in any namespace (`eks-capabilities-kro`).

### 6. Per-spoke queue and consumer (`DevlakeSpokeQueue` RGD, `devlake-spoke-queue` addon)

**RGD** `kro/resource-groups/manifests/devlake-spoke-queue/devlake-spoke-queue-rgd.yaml`, one instance per spoke in `devlake`:

| Resource | Notes |
|---|---|
| `hubSettings` (`externalRef`, read only) | The devlake chart's `dora-deployment-tracking-hub` ConfigMap, in the same namespace on the hub: the hub's account. The instance is rendered from the spoke's cluster secret, which carries only the spoke's account. |
| `IAMRoleSelector`s for `sqs`, `iam`, `eks` | Route the instance's ACK resources to `<prefix>-cluster-mgmt-*`: `sqs` in the **spoke's** account (the queue), `iam` and `eks` in the **hub's** account (the consumer). Scoped by `resourceLabelSelector: kro.run/instance-name`, so spokes never claim each other's resources. |
| `Policy` + `Role` `<prefix>-dora-<spoke>-consumer` | In the hub's account. `ReceiveMessage`, `DeleteMessage`, `GetQueueUrl`, `GetQueueAttributes` on this queue only (the ARN is built, not read from the queue, so the graph has no cycle). Trusted for Pod Identity. |
| `Queue` `<prefix>-dora-<spoke>` | Standard queue in the spoke's region (`services.k8s.aws/region`) and account. 4-day retention, SSE, tagged `platform.gitops.io/prefix` and `platform.gitops.io/cluster`. Its policy denies non-TLS requests and allows only the consumer role, by ARN, to read it, which is what lets a hub in another account read the queue. The queue is created after the role. |
| `ServiceAccount` + `PodIdentityAssociation` `dora-deployments-<spoke>` | On the hub (`hubClusterName`), in the hub's account. Argo Events v1.9.10 uses aws-sdk-go v1.47.11, the first v1 release with Pod Identity support, and the SQS source uses the default credential chain. |
| `EventSource` `dora-deployments-<spoke>` | `sqs.rollout`: this queue, the spoke's region, `queueAccountId` the spoke's account (otherwise the queue is looked up in the hub's), `waitTimeSeconds: 20`, `jsonBody: true`, on `dora-deployment-events`. |
| `Sensor` `dora-deployments-<spoke>` | Runs as `dora-deployment-sensor`; submits `dora-record-deployment` with `body` and this spoke's `environment`. The trigger has `atLeastOnce: true` and a `retryStrategy` (6 steps from 5s, factor 2: about 2.5 minutes). In Argo Events v1.9.10 a trigger without `atLeastOnce` runs in the background, so its retry never sees an error. A retry after a submit that did succeed adds a second Workflow, which writes the same record id. The Sensor pods are annotated for AMP's `kubernetes-pods` scrape job. |

Every ACK resource has `peeks/depends-on` on its selector. kro creates the selector first (the managed ACK capability caches "no role selected" and never re-checks) and deletes it last, so no Queue, Role or PodIdentityAssociation is left stuck.

IAM role names are `<prefix>-dora-<spoke>-consumer`. With a 34-character spoke name (the `kro-clusters` limit), that fits IAM's 64 characters only with a prefix of 15 characters or fewer.

**Chart** `gitops/addons/charts/devlake-spoke-queue`: renders one instance named after the spoke. `environmentMap` maps the cluster secret's `environment` label (`dev` → `DEVELOPMENT`, `prod` → `PRODUCTION`); any other label renders nothing. Every value from the cluster secret is required, `resourcePrefix` included: an empty one fails the render. **DORA-enabled spokes require the install's prefix.** **Differs from an earlier revision:** a blank prefix used to default to `peeks`, which on a custom-prefix install would select another install's `peeks-cluster-mgmt-sqs` role and queue.

**Registry** (`registry/platform.yaml`):

- `devlake_spoke_queue`: `destinationHub: true`, namespace `devlake`, wave `8` (after `devlake`, wave 7). Selector: `enable_devlake_spoke_queue: 'true'`, `fleet_member: spoke`, `environment In [dev, prod]`. Values from the spoke secret: `aws_cluster_name`, `resource_prefix`, `aws_account_id`, `aws_region` (the queue's region) and `hub_cluster_name`.
- `kro-devlake-spoke-queue-rgd-hub`: ships the RGD on its own (wave 7, gated on `enable_kro_manifests_hub` and `enable_devlake`). Excluded from `kro-manifests` and `kro-manifests-hub`: an RGD over a kind that isn't served stays Ready=False and would stall the shared wave chain (the `amp-incident` precedent).
- **Gate:** the selector sees only the spoke's labels, so set `enable_devlake_spoke_queue` only on spokes whose hub runs DevLake.

**Enablement:** **off** in the generic `gitops/overlays/environments/{dev,prod}/enabled-addons.yaml`, because of the gate above: a hub without DevLake would otherwise get degraded apps and spokes sending to queues that never exist. **On** in the workshop overlay (`workshop/overlay/overlays/environments/{dev,prod}/enabled-addons.yaml`), whose hub runs DevLake. `control-plane` lists it as `false` (spokes only). **Differs from an earlier revision,** which turned it on in the generic overlays.

**Upgrading an existing install:** the push-based path is removed in the same change, so a GitOps-only bump stops recording deployments until the `cluster-mgmt-sqs` role exists and the addon is enabled. Before bumping the addons revision: re-run `hub:create-mgmt-roles` (or `create-cross-account-roles.sh --target-only` for cross-account spokes), check with `mgmt-roles-verify.sh`, and enable the addon. Steps in `gitops/addons/charts/devlake-spoke-queue/README.md` (#1338).

**Teardown:** hub addon apps are deleted in descending wave order, so the wave-8 per-spoke apps go before `devlake` and well before kro and ACK. Removing a spoke from the fleet prunes its app and, through kro, its queue and identity.

### 7. Spoke: Rollouts notifications and IAM

**Shared triggers and templates** (`configs/argo-rollouts/values.yaml`, a plain values file that the ApplicationSet doesn't template):

- `trigger.on-dora-success` (`phase == 'Healthy'`, `observedGeneration` equal to the Rollout's generation, and `currentPodHash == stableRS`) and `trigger.on-dora-failure` (the same `observedGeneration` guard, then `phase == 'Degraded' || abort == true`), both `oncePer` the revision annotation.
  - The guards: the trigger is also evaluated right after a spec change, when the revision is already the new one but the status still describes the previous one. Without them, a revision with a bad image was sent as SUCCESS at the moment of the update (seen on a cluster).
- `template.dora-event-success` / `-failure`: the message is `dict … | toJson`, so names are escaped, not spliced into JSON. `finishedAt` is the current UTC time (see the event schema).

**Per cluster** (`registry/gitops.yaml`, `argo-rollouts.valuesObject.notifications.notifiers`):

```yaml
service.awssqs: |
  region: {{.metadata.annotations.aws_region}}       # the spoke's own region
subscriptions: |
  {{- if and (eq (index .metadata.labels "enable_devlake_spoke_queue") "true") (has (index .metadata.labels "environment") (list "dev" "prod")) }}
  - recipients:
      - awssqs:{{.metadata.annotations.resource_prefix}}-dora-{{.metadata.annotations.aws_cluster_name}}
    triggers: [on-dora-success, on-dora-failure]
    selector: '!dora.platform/exclude'
  {{- end }}
```

- A **default subscription**: every Rollout reports, so apps need no annotation and `appmod-service` doesn't change. Rollouts KubeVela creates are covered too. A Rollout labeled `dora.platform/exclude` is skipped.
- Same gate and environment mapping as the hub-side addon, so a spoke never sends to a queue that doesn't exist.
- **Differs from review:** the subscription is a string under `notifiers`, not the chart's `notifications.subscriptions` list. The appset chart passes `valuesObject` through `toYaml`, and the ApplicationSet controller only templates string values, so a list can't be made conditional per cluster. The chart writes the `notifiers` map into the ConfigMap as-is, so the result is the same `subscriptions` key. Verified on argo-rollouts chart 2.40.9 and 2.43.12 (the same template); re-check on a chart bump, since a chart that iterated notifier keys would drop `subscriptions` without any error.

**IAM** (`ack-pod-identity` and `crossplane-pod-identity`, the `argo-rollouts` policy): a `DoraRolloutEvents` statement allows `sqs:SendMessage` and `sqs:GetQueueUrl` on exactly `arn:aws:sqs:<region>:<account>:<prefix>-dora-<cluster>`. Both charts gained `aws.resourcePrefix`, passed from `resource_prefix` in `registry/core.yaml`. It's required (`required` in the grant), so an empty prefix fails the pod-identity app's render instead of granting `-dora-<cluster>`, a legal queue name that would fail only at send time. The subscription can't fail (ApplicationSet templates have no `fail`), so the pod-identity app and the hub's `devlake-spoke-queue` app are the visible signal.

### 8. Remove the push-based path (`cicd-pipeline` RGD)

| Removed | Why it existed |
|---|---|
| `doradeploy` WorkflowTemplate | Polled the Rollout on the spoke and posted the record. |
| Sensor triggers `gitlab-dora-trigger`, `gitlab-dora-prod-trigger` and the `prod-deploy-webhook` dependency | Started it on pushes and prod promotions. |
| `accessentry` (dev cluster-admin) and `prodaccessentry` (prod view) | Only `doradeploy` logged into a spoke. |
| The `eks:DescribeCluster` statement in `iampolicy` | Only needed for that login. |
| `clusterrole` / `clusterrolebinding` (fleet-secret read) and the setup's `secretname` parameter | Labelled "DORA metrics"; nothing read the fleet secret. |

Kept: CI (`gitlab-webhook`, `gitlab-workflow-trigger`), `doraincident`, `dorapullrequest`, the DORA setup, and `dora-app-<namespace>`. `prodClusterName` is unused now but kept, so existing CICDPipeline instances still validate.

### 9. Lost-record alert (`observability-aws`)

`amp-alerting-rules.yaml` gains a `peeks-dora-deployment-tracking` group with `DoraDeploymentNotRecorded`: `argo_events_action_retries_failed_total` on a `dora-deployments-*` Sensor increased in the last 15 minutes, or is positive and was absent 15 minutes earlier, so a rollout event was lost after the trigger's retries. The second case catches the first loss: Argo Events creates the series at 1 when retries run out, and `increase()` alone needs an earlier sample. A `promtool` test covers the first loss, a later loss and the quiet cases. It covers Sensor submits only; a Workflow that exhausts its own retries isn't alerted (see the table under How it's triggered). `severity: info` on purpose: the AMP AlertManager routes only `warning|critical` to the AIOps agent, and a lost record is a data gap, not a workload it can fix through GitOps. It shows as a firing `ALERTS` series (Grafana, the AMP query API). Turned off with `amp.alerting.doraDeployment.enabled: false`.

## Behavior changes

- **Deployment frequency goes up.** Every rollout gets recorded, including rollbacks, re-promotes, and Kargo promotions, not only pushes. That's more accurate, but trends will step up after the change.
- **Only production moves the dashboards.** `DEVELOPMENT` records are kept, but DevLake's DORA calculations only use `PRODUCTION` deployments (see DevLake API support).
- **No deployment duration.** Created, started and finished are the same time (see the event schema). Lead time is measured to `finishedDate`, so the impact is small.
- **One commit per deployment.** Only the image commit is recorded, not every commit in the push. In beta14, lead time matches a PR to its first production deployment through `commits_diffs` and the PR's `mergeCommitSha`, not through the list of commits on the deployment.
- **No `refName`.** The push path sent `refs/heads/main`; a rollout event doesn't carry the branch.
- **No timeout.** A rollout paused for manual promotion is recorded whenever it resolves.
- **Same commit, several records.** Records are keyed by Rollout `uid` and revision, so redeploying a commit, or rolling back to it, adds a new record. A rollback's record carries the older commit it brings back, so it counts as another deployment in deployment frequency; DORA's definitions treat it as an unplanned deployment (deployment rework rate). It doesn't start a new lead time: DevLake measures lead time to a change's first production deployment, which that commit already has. A SUCCESS and a FAILURE at the same revision (an aborted canary that is then retried) are kept separate by the `result` suffix.
- **A second abort of the same revision isn't recorded.** `oncePer` sends one FAILURE per revision.
- **One consumer template for all apps.** If it's broken, no app records deployments. Events wait in SQS (4 days) only while an EventSource is down; once it has read a message, a broken Sensor or template loses the record after the retries. Watch each queue's `ApproximateAgeOfOldestMessage`, the `DoraDeploymentNotRecorded` alert (Sensor submits) and the failed `dora-record-deployment` Workflows in `devlake` (not alerted yet).
- **Delivery.** Standard queue: at-least-once and unordered, which is harmless because ids are deterministic and each record carries its timestamps. Nothing is redelivered after the EventSource hands a message to the bus: the trigger's retry covers a failed submit and the workflow's retry a failed record. The alert reports a submit that failed after its retries; a Workflow that failed after its retries is visible only as a failed Workflow until the controller's metrics are scraped.
- **Pipeline role privileges drop:** no cluster-admin on the dev spoke, no view on prod, no `eks:DescribeCluster`.

## Verification

**Tested (hermetic, in `workshop/scripts/tests/`):**

- `test_dora_record_deployment.py`: the rendered script (record fields, a sidecar listed first, dry run, 12 invalid or foreign events, a missing ConfigMap or connection, retryable failures), the template's retry, metric and parameters, the Role, the resource names, and that `cicd-pipeline` writes exactly the ConfigMap the script reads.
- `test_devlake_spoke_queue.py`: the RGD against the devlake chart (bus, identity, template and its parameters), Pod Identity with no static keys, selector ordering and scoping, the queue name and tags against `cluster-mgmt-sqs` and both sweeps, consumer permissions, chart rendering, the registry gate and ordering, and the dev/prod opt-in.
- `test_dora_rollout_notifications.py`: the gated subscription (and that it matches the hub-side selector), the recipient against the RGD's queue name, the spoke-region notifier, the triggers, the exact event JSON (and escaping), an end-to-end run of a rendered spoke event through the real script, and both charts' IAM grant.
- The existing install, privileged-offload, teardown-sweep, app-residue and DORA setup tests, updated for the ninth `cluster-mgmt` service and the new sweep cases.

**On a cluster** (instead of the planned spike): a full workshop install of the branch in a test account, **kind-kro-ack only**, same account, hub and spokes in us-west-2. The prod spoke had no nodes (the account's vCPU quota), so everything below ran on the dev spoke (`DEVELOPMENT` records); production records weren't exercised.

| Check | Result |
|---|---|
| 1. The `awssqs` notifier assumes its IRSA role (`ack-pod-identity`) | **Verified on kro-ack.** Crossplane (`crossplane-pod-identity`, the new `skipPIA` trust branch) **not run**. |
| 2. The `notified` annotation survives what reconciles the Rollout | **Verified** for a Rollout no controller manages (one send per revision over 7 revisions). The workshop's kro-managed `rust-microservice-*` Rollouts were recorded, but duplicates weren't checked. |
| 3. kro creates `dora-app-<namespace>` in `devlake` and deletes it | **Creation verified** (the Rust app's deployments were recorded). Deletion with the instance **not run**. |
| 4. ACK creates the queue and IAM resources through the per-instance selectors | **Creation verified** (both spokes' queues, consumers and pod identity associations). Deletion **not run**. |
| 5. An aborted or degraded rollout gives exactly one FAILURE | **Verified:** a bad image tag gave one FAILURE at the progress deadline; the Rust app's failing analysis gave FAILURE records. |
| 6. A rollback gives a new record | **Verified:** a rollback to an earlier image (revision 6) was recorded as a new SUCCESS. |
| 7. Lead time in webhook-only mode | **Not checked.** beta14 computes it through `commits_diffs` and PR `project_mapping`, so a webhook-only project may show no lead time whatever this design does. |
| Cross-account spokes | **Not run** (hermetic tests only). |

The run found three bugs, all fixed on the branch: the Sensor's missing RBAC (`get` on the template, `list` on Workflows), `finishedAt` taking the previous revision's condition time, and a bad-image revision sent as SUCCESS on a stale status (the trigger guards in section 7).

## Workshop content

Follow-ups, not in #1338. The workshop module is updated in the workshop repository (platform-engineering-on-eks MR !1128, merged together with #1338); the validation doc is still open. The changes:

- **`70_MeasuringPlatformSuccess/72_DeploymentFrequency`, practice and failure-demo steps:** the record appears as a `dora-record-deployment` workflow in `devlake`, after Argo CD syncs and the canary completes or aborts, not as a workflow started by the push.
- **Onboarding overview:** the Rollouts controller reports each rollout's outcome through the spoke's queue, and the hub records it.
- **Demos:** only `PRODUCTION` deployments move the DORA dashboards, so run the frequency and failure demos against the prod spoke.
- **Troubleshooting:** check the queue's depth or the `dora-deployments-<spoke>` EventSource logs, then the `dora-record-deployment` workflow in `devlake`.
- `scripts/validation/validate-workshop-from-content.md` (Phase 70) waits for the push workflow before `trigger-devlake`; update it to wait for the `dora-record-deployment` workflow.

## Open questions

- **Queues outside the spoke's region:** not supported. If someone needs it, add a `dora_queue_region` cluster-secret annotation (both providers) read by the notifier, the addon values and the IAM grant.
- **Cross-account `cluster-mgmt` roles are broad:** `create-cross-account-roles.sh` grants `IAMFullAccess` and `iam:*` (and other wildcards) on the spoke account's roles, more than the same-account install does. A separate PR aligns and tightens them.
- **Other `environment` labels** (for example `staging`): map them to DevLake's `STAGING`/`TESTING`, or leave them unrecorded? They're unrecorded until added to `environmentMap`, the registry selector and the spoke subscription condition.
- **`hub_cluster_name` from the prefix:** on kro-ack it is still `<prefix>-hub` (`rg-eks.yaml`), while cluster names are customer-supplied. `destinationHub` and the consumer's pod identity association depend on it. Tracked separately.
- **Workflow failure metric in AMP:** `dora_record_deployment_failed_total` is emitted by the Workflows controller, whose metrics are served over TLS with a self-signed certificate (`metricsConfig.secure` defaults to true in v3.6), so AMP's annotation-based job can't scrape it. Add a dedicated scrape job, then an alert next to `DoraDeploymentNotRecorded`.
- **Two pipelines in one namespace:** today each pipeline deploys to its own namespace. If that ever changes, key the ConfigMap on namespace and rollout name.
- **Fleet scale:** two small pods per spoke on the hub. A hub-side controller keeping one shared EventSource and Sensor up to date is the alternative if that becomes a problem.

## Related fixes (independent of this design)

These are independent of this design and land separately on branch `fix/dora-devlake-related`.

Done on that branch:

- **No-op merge-request filter:** `pull-request-webhook` also tests `body.object_attributes.target_branch` as bool `false`. In Argo Events v1.9.10 (`pkg/sensors/dependencies/filter.go`) a bool filter parses its own value and compares it with gjson's `Bool()` of the field. For a string like `"main"` that is `false`, so the filter always passes. It doesn't drop events, as an earlier revision of this doc said; it's dead config. Removed.
- **`dorapullrequest` keys:** `pullRequestKey` now uses the MR number (`object_attributes.iid`) instead of GitLab's global `id`, and `headRepoId` uses `.project.id`, the same as `repoId`. The record `id` is unchanged, so existing rows are updated, not duplicated. DevLake decodes webhook bodies with `WeaklyTypedInput`, and sets `baseRepoId` to `webhook:<connectionId>` itself.
- **DevLake `v1.0.3-beta7` → `v1.0.3-beta14`** (not beta15, which has a broken migration):
  - Chart dependency, `Chart.lock`, image tags, and `devlake_version` in `registry/observability.yaml`.
  - beta14 moved the Grafana dashboards to `grafana/dashboards/mysql/` and renamed the detail dashboards (for example `DORADetails-ChangeFailureRate.json` → `dora-details-change-failure-rate.json`). `grafana-dashboards/templates/dora-dashboards.yaml` is updated to match. They still reference the `mysql` datasource.
  - The upstream chart's values only changed image repositories (scarf mirror → Docker Hub) and added optional keys, so our overrides are unchanged.
  - beta14 keeps the `connections/:connectionId/…` routes the current workflows use, and its new auth chain stays off unless `AUTH_ENABLED=true`.
- **Docs:** `.kiro/skills/eks-platform-engineering/references/measuring-success.md` now says DevLake derives change failure rate and recovery time from incidents linked to deployments by time, not from rollout failures.

Not done (need a decision or a running cluster):

- **Incident filter** (`issue_type == "incident"` or a label): the workshop's change-failure-rate exercise (`scripts/validation/validate-workshop-from-content.md`, Phase 70.3a) creates a plain issue. Filtering would break that exercise unless the content creates an incident-type issue or adds a label. Change the content and the filter together.
- **Lake memory:** the 512Mi limit is likely too low, but set it from measured usage on a running hub, not by guessing.
- **Lake API exposure:** `devlake-lake:8080` accepts unauthenticated calls from anywhere in the hub cluster. A NetworkPolicy on the lake alone isn't enough: `devlake-ui:4000`, which team workflows must reach for webhooks, proxies `/api/*` to the lake. Options are `AUTH_ENABLED=true` with API keys (and the consumer on `/rest/...`), or restricting the config UI's proxy to `/api/rest/*` for callers outside `devlake`.
