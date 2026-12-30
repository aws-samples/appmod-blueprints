# EksClusterEvents: EKS cluster events from EventBridge, through kro and ACK

Amazon EKS publishes cluster events to the **default EventBridge bus** of the cluster's account
and Region, with `source: aws.eks`. Nothing has to be turned on in EKS; you only need a rule.
This RGD (`eksclusterevents.kro.run`, kind `EksClusterEvents`) creates that rule and its targets
with the managed ACK capability, so a platform engineer enables it through GitOps like any other
addon.

The events are useful as triggers (notify, start an automation, keep a journal of what EKS did to
the platform clusters). They are not an audit trail and not a replacement for polling the EKS API
when correctness matters: see [Limits](#limits).

## What one instance creates

`<base>` is `<resourcePrefix>-<instance name>`, for example `peeks-eks-events`.

| Resource | Name | When |
| --- | --- | --- |
| EventBridge rule (default bus) | `<base>` | always |
| SQS queue, SSE-SQS | `<base>` | always |
| SQS dead-letter queue, 14 days | `<base>-dlq` | always |
| CloudWatch Logs log group | `/aws/events/<base>` | `logs.enabled` |
| CloudWatch Logs resource policy (account level) | `<base>` | `logs.enabled` |
| SNS topic | `<base>-alerts` | `alerts.enabled` |
| EventBridge rule for alerts | `<base>-alerts` | `alerts.enabled` |
| IAM role for ACK | `<resourcePrefix>-cluster-mgmt-evb-<instance name>` | always |
| 2 IAMRoleSelectors | `<namespace>-<instance name>-evb-iam`, `-evb-aws` | always |

- **Main rule.** Matches `source: aws.eks`, the selected `detail-type`s and the cluster ARNs of
  the instance. Targets: the queue, and the log group when `logs.enabled`. Every target has the
  DLQ as dead-letter queue (EventBridge has none by default and drops what it cannot deliver).
- **Queue.** For a consumer such as the aiops-agent incident bridge or an Argo Events
  `EventSource` of type SQS. A message is the EventBridge event JSON. After
  `queue.maxReceiveCount` failed receives (default 5) a message goes to the DLQ.
- **Alerts.** A second rule, because all targets of a rule get the same events. It matches
  `EKS Cluster Creation Failed`, `EKS Cluster Update Failed` and the three `EKS Managed Update`
  events (EKS-initiated changes), for the same clusters, and publishes to the SNS topic. It
  follows the same `events.*` switches as the main rule: the two Failed types only when
  `events.lifecycle` is on, the three Managed Update types only when `events.managedUpdates` is
  on. No subscription is created: add one yourself (an email subscription needs a confirmation click).
- **Policies.** The queue, DLQ and topic policies allow only `events.amazonaws.com`, with
  `aws:SourceArn` equal to the instance's rule ARN (both rule ARNs for the DLQ) and
  `aws:SourceAccount` equal to the account. The log group policy follows the EventBridge user
  guide: principals `events.amazonaws.com` and `delivery.logs.amazonaws.com`,
  `logs:CreateLogStream` and `logs:PutLogEvents` on that one log group. The guide gives no
  `aws:SourceArn` condition for this target, so none is set.
- **IAM.** ACK runs the AWS calls under a role created by the RGD through the existing
  `<prefix>-cluster-mgmt-iam` role, as the incident bridge does. Its inline policy lists the
  exact ARNs above. The only `"Resource": "*"` is for `logs:PutResourcePolicy`,
  `logs:DeleteResourcePolicy` and `logs:DescribeResourcePolicies`, which have no resource-level
  permissions. Its trust policy is the one of the other `cluster-mgmt-*` roles. The selectors
  match only the CRs labelled `eksclusterevents.kro.run/instance: <instance name>`, so two
  instances never share a selector (appmod #813).
- **Order.** Every ACK CR names its selector and the role in `peeks/depends-on*` annotations, so
  kro creates the selectors and the role first and deletes them last.

The 12 `detail-type`s:

| Group (`events.*`) | `detail-type` |
| --- | --- |
| `lifecycle` | `EKS Cluster Creation Started`, `EKS Cluster Creation Succeeded`, `EKS Cluster Creation Failed`, `EKS Cluster Deletion Started`, `EKS Cluster Deletion Succeeded`, `EKS Cluster Update Started`, `EKS Cluster Update Succeeded`, `EKS Cluster Update Failed`, `EKS Cluster Update Cancelled` |
| `managedUpdates` | `EKS Managed Update Started`, `EKS Managed Update Succeeded`, `EKS Managed Update Failed` |

A forced Kubernetes version upgrade done by EKS is a Managed Update, not a lifecycle event:
keep both groups on to see every change.

## Selecting clusters

`clusters.namePrefixes` and `clusters.names` become the `resources` filter of the pattern:

```json
"resources": [
  {"prefix": "arn:aws:eks:<region>:<account>:cluster/peeks-spoke-"},
  "arn:aws:eks:<region>:<account>:cluster/peeks-hub"
]
```

Both empty means every cluster whose name starts with `<resourcePrefix>-` (the hub and the
spokes of a default install). EventBridge supports prefix matching on string values, and a field
that is an array in the event (`resources`) matches when one of its values matches one value of
the pattern array ([comparison operators](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-create-pattern-operators.html),
[arrays](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-event-patterns-arrays.html)).
A prefix is a string prefix: `peeks-spoke` also matches `peeks-spoke2-x`. Use `names` for an
exact cluster.

The rule only sees clusters in the account and Region of the hub. A spoke in another account or
Region needs its own rule there; this RGD does not cover that case.

## Enabling it (GitOps)

1. In the hub's `enabled-addons.yaml` (for the workshop overlay,
   `workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml`):

   ```yaml
   enabledAddons:
     eks_cluster_events: true
   ```

   This label turns on two registry apps on a kro-ack hub
   (`gitops/addons/registry/platform.yaml`): `kro-eks-cluster-events-rgd-hub` (this RGD, wave 8)
   and `eks-cluster-events` (the instance chart `gitops/addons/charts/eks-cluster-events`,
   wave 9). Account, Region and prefix come from the cluster secret. The same label also adds
   the `eventbridge.services.k8s.aws` and `cloudwatchlogs.services.k8s.aws` groups to the kro
   capability's ClusterRole on the hub (`eks-capabilities-rbac-hub`,
   `features.eksClusterEvents`). With the flag off, none of the three changes anything.

2. Optional settings, per environment or per cluster, in the fleet overlay:
   `overlays/environments/<env>/eks-cluster-events/values.yaml` or
   `overlays/clusters/<cluster>/eks-cluster-events/values.yaml`. One entry of `instances` is one
   rule and one queue. Example, one queue per environment and alerts for production:

   ```yaml
   instances:
     - name: eks-events-dev
       clusters: {namePrefixes: [peeks-spoke-dev]}
     - name: eks-events-prod
       clusters: {names: [peeks-spoke-prod]}
       alerts: {enabled: true}
       logs: {enabled: true, retentionDays: 14}
   ```

   The chart refuses an account id that is not 12 digits, a name that makes the IAM role or a
   rule name longer than 64 characters, an invalid cluster name, both event groups off, a log
   retention CloudWatch Logs does not accept, queue seconds that are not a whole number in the
   SQS range, an unknown key, a duplicate name, and a name whose derived names belong to another
   instance (`ev` and `ev-dlq` would share the queue `<prefix>-ev-dlq`, `ev` and `ev-alerts` the
   rule `<prefix>-ev-alerts`; the `-alerts` name is reserved even with alerts off).

3. Check: `kubectl -n eks-cluster-events get eksclusterevents` shows `ruleArn`, `queueUrl`,
   `dlqArn`, `eventPattern`, and `logGroupName` / `alertTopicArn` when enabled.

The same RGD can be used without the chart, by applying an `EksClusterEvents` object:

```yaml
apiVersion: kro.run/v1alpha1
kind: EksClusterEvents
metadata:
  name: eks-events
  namespace: eks-cluster-events
spec:
  accountId: "111122223333"
  region: us-west-2
  resourcePrefix: peeks
  clusters:
    namePrefixes: [peeks-]
  events: {lifecycle: true, managedUpdates: true}
  logs: {enabled: true, retentionDays: 7}
  alerts: {enabled: false}
```

## Removing it and teardown

Setting the flag back to `false` does not delete the AWS resources: the addon ApplicationSets
run with `prune: false` and `preserveResourcesOnDeletion`. It does remove the kro RBAC grant for
the `eventbridge` and `cloudwatchlogs` groups, so **delete the `EksClusterEvents` objects
first**, then turn the flag off. kro deletes the rules before the queues, and the selectors and
role last.

If the hub disappears first, the teardown sweep (`workshop/scripts/sweep-workshop-resources.py`)
removes what is left:

- `reapers/events.py` (§9a) removes the targets, then the rule, for every rule on the default bus
  named `<prefix>-*` that carries `platform.gitops.io/prefix=<prefix>` and no
  `aws:cloudformation:*` tag. It also deletes the account-level CloudWatch Logs resource policies
  named `<prefix>-*` whose document names a log group under `/aws/events/<prefix>-`.
- `reapers/logs.py` (§9) deletes the `/aws/events/<prefix>-*` log groups.
- The §16b final net deletes tagged SQS queues, SNS topics and rules, and the §17 gate reports
  any of them that remain. The IAM reaper (§7) already takes `<prefix>-*` roles.

Every AWS resource of this RGD carries `platform.gitops.io/prefix` and
`platform.gitops.io/component: eks-cluster-events`.

### Permissions the teardown role needs

The role that runs the sweep must be able to list and delete these resources. Read access
(`ReadOnlyAccess` covers it): `events:ListRules`, `events:ListTagsForResource`,
`events:ListTargetsByRule`, `sqs:ListQueues`, `sqs:ListQueueTags`, `sqs:GetQueueUrl`,
`sns:ListTopics`, `sns:ListTagsForResource`, `logs:DescribeResourcePolicies`. Deletes:

| Action | Resource |
| --- | --- |
| `events:RemoveTargets`, `events:DeleteRule` | `arn:aws:events:<region>:<account>:rule/<prefix>-*` |
| `sqs:DeleteQueue` | `arn:aws:sqs:<region>:<account>:<prefix>-*` |
| `sns:DeleteTopic` | `arn:aws:sns:<region>:<account>:<prefix>-*` |
| `logs:DeleteLogGroup` | `arn:aws:logs:<region>:<account>:log-group:/aws/events/<prefix>-*` |
| `logs:DeleteResourcePolicy` | `*` (no resource-level permission) |

**PEEKS:** the PEEKS CloudFormation teardown runs the sweep under its own teardown role, which
must carry these deletes, including `logs:DeleteLogGroup` on the `/aws/events/<prefix>*` log
groups. Until it does, keep `eks_cluster_events` off in PEEKS, or delete the `EksClusterEvents`
objects before the teardown: the sweep logs and counts an AccessDenied, does not fail on it, and
the §17 gate then reports the leftovers.

## Limits

These come from the EKS announcement and were seen in a real capture (10 events from one
cluster: create, logging update, deletion-protection on and off, version update, delete).

- **No event for a failed deletion.** If `EKS Cluster Deletion Succeeded` does not arrive, check
  the cluster status with the EKS API. A cluster deleted before EKS starts creating it sends
  neither a creation nor a deletion event.
- **No ordering guarantee.** Sort on `time`, which has one-second precision, so events in the
  same second cannot be ordered.
- **Duplicates are possible.** Deduplicate on `detail.eventId` (not the top-level `id`, which is
  the EventBridge event). Correlate the Started and the end of one update on `detail.updateId`
  (for a Managed Update, `detail.platformVersion.updateId` or `detail.versionUpdate.updateId`).
  A retried managed update gets a new update id with no link to the first one.
- **Instant updates send only `EKS Cluster Update Succeeded`** (upgrade policy, zonal shift,
  deletion protection): a consumer that waits for a Started event misses them.
- **No access entry events.** Creating, updating or deleting access entries and associating
  access policies are not covered. Use a rule on the CloudTrail events (`CreateAccessEntry`,
  `UpdateAccessEntry`, `DeleteAccessEntry`, `AssociateAccessPolicy`, `DisassociateAccessPolicy`),
  which needs an active trail.
- **No actor and no before/after values.** Who made a change is in CloudTrail; the details of an
  update come from `DescribeUpdate`.
- **A Managed Update Started event is not advance notice**: the update has begun.
- **Delivery.** EventBridge retries a target for up to 24 hours and 185 times, then uses the DLQ.
  No delivery guarantee from EKS to EventBridge is documented: keep a periodic reconciliation if
  you build an inventory from these events.
- **The log group policy is account level.** CloudWatch Logs allows 10 resource policies per
  account and Region. A policy with the same name is overwritten.
- **First create: a short window where journal deliveries go to the DLQ.** The main rule
  targets the log group by its ARN and does not wait for the log group and its resource policy
  (the rule cannot depend on an optional node). An event that arrives in that window may be
  retried, or parked in the DLQ when the target is refused; the SQS target is not affected.
  Read the DLQ once after enabling `logs`.

## How this was checked

No live hub was available. Checked offline, on the commit that adds this file:

- Every field of the templates against the CRDs of eventbridge-controller v1.11.0,
  sqs-controller v1.11.0, sns-controller v1.15.0, cloudwatchlogs-controller v1.12.0,
  iam-controller v1.14.0 and the ACK runtime v0.69.0 (`IAMRoleSelector`), by building the RGD
  with kro v0.9.4's graph builder fed with those CRD schemas. kro type-checks static fields and
  the type of each expression; the keys inside the `targets` list expression are dynamic, so
  they were checked by hand (`id`, `arn`, `deadLetterConfig.arn`).
- The `eventPattern`, `targets`, `includeWhen` and status expressions evaluated with kro's CEL
  environment for six instances (default prefix, prefixes plus names, exact name, Managed Update
  only, other Region), and each rendered pattern matched with AWS Event Ruler 2.3.0 against the
  10 captured events and 91 variants (other clusters and prefixes, another Region, Managed
  Update events, another `detail-type`, another source).
- The ACK API calls of each controller (from their sources) against the provisioning policy.
- The teardown sweep against AWS Emulator (`workshop/scripts/tests/emulator`), seeded with what
  an instance leaves (two tagged rules with targets, two queues, a topic, the log group and its
  resource policy) next to an untagged `<prefix>-unowned-rule` and a `peeks2` control set: all
  removed, controls intact. With the §9a reaper disabled the final net still removes the rules,
  queues and topic, and the run fails on the log resource policy.
- `workshop/scripts/tests/test_eks_cluster_events.py`: registry gates, RBAC, selectors, IAM
  coverage, resource policies, chart rendering and refusals, and the sweep reaper with fakes.

Not checked: a real hub (the managed ACK capability runs controller versions chosen by AWS),
`aws events test-event-pattern`, IAM policy simulation, delivery to each target, and kro's
deletion order on a live cluster.
