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

The rule only sees clusters in the account and Region of its instance (`region`). For spokes in
other Regions of the same account, see [Spokes in other Regions](#spokes-in-other-regions). A
spoke in another account is not covered (see [Other accounts](#other-accounts-not-implemented)).

## Spokes in other Regions

EKS sends a cluster's events to the default bus of **the cluster's own Region**. A rule in the hub
Region does not see a spoke in `eu-west-1`. Two ways to follow such spokes, both off by default
and both set per entry of `instances` in the chart values:

| | Option 1: one instance per Region (`region`) | Option 2: forward to the hub (`forwardFrom`) |
| --- | --- | --- |
| What runs in the spoke Region | rule, queue, DLQ (and the optional journal and alerts) | one forward rule and its DLQ |
| Where events land | one queue per Region | one queue in the hub Region for every Region |
| Consumer | reads one queue per Region | reads one queue |
| IAM roles per Region | 1 (provisioning) | 2 (provisioning, delivery) |
| Extra cost | none (same-account delivery to SQS) | cross-Region delivery, see below |

### Option 1: one instance per Region

```yaml
instances:
  - name: eks-events                  # hub Region (aws.region from the cluster secret)
  - name: eks-events-euw1
    region: eu-west-1
    clusters: {namePrefixes: [peeks-spoke-]}
```

The second entry creates its rule, queue and DLQ in `eu-west-1`
(`services.k8s.aws/region: eu-west-1` on every ACK CR) and matches the `eu-west-1` cluster ARNs.
Every AWS name is per Region (rule, queue, topic, log group, log resource policy) except the IAM
role, which is global: it carries the instance name (`<prefix>-cluster-mgmt-evb-<name>`), and
the chart already refuses a duplicate name, so two Regions never share a role or a selector. The
provisioning policy of each instance lists the ARNs of its own Region only. The 10 CloudWatch
Logs resource policies are counted per Region, so a journal in `eu-west-1` does not use the hub
Region's.

### Option 2: forward mode

```yaml
instances:
  - name: eks-events
    forwardFrom: [eu-west-1, ap-southeast-2]
```

For each Region in `forwardFrom` the chart renders an `EksClusterEventsForwarder` named
`<name>-fwd-<region>` (RGD `eksclustereventsforwarder.kro.run`, in this folder, shipped by the
same gated app). In that Region it creates:

| Resource | Name |
| --- | --- |
| EventBridge rule (default bus) | `<prefix>-<name>-fwd-<region>` |
| SQS dead-letter queue | `<prefix>-<name>-fwd-<region>-dlq` |
| IAM delivery role (assumed by EventBridge) | `<prefix>-<name>-fwd-<region>` |
| IAM provisioning role for ACK | `<prefix>-cluster-mgmt-evbf-<name>-fwd-<region>` |
| 2 IAMRoleSelectors | `<namespace>-<name>-fwd-<region>-evbf-iam`, `-evbf-aws` |

- The forward rule uses the entry's `clusters` and `events` for the clusters of **its** Region.
  Its target is the hub Region's default bus,
  `arn:aws:events:<hub region>:<account>:event-bus/default`, with the delivery role and the local
  DLQ. A rule whose target is an event bus in another Region needs an IAM role that EventBridge
  assumes, with `events:PutEvents` on the target bus and `events.amazonaws.com` as trusted
  entity ([cross-Region routing](https://aws.amazon.com/blogs/compute/introducing-cross-region-event-routing-with-amazon-eventbridge/),
  [sending events between Regions](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-cross-region.html)).
  The delivery role allows only `events:PutEvents` on that bus ARN, and its trust policy only
  this forward rule (`aws:SourceArn`) in this account (`aws:SourceAccount`), as the
  [confused deputy guidance](https://docs.aws.amazon.com/eventbridge/latest/userguide/cross-service-confused-deputy-prevention.html)
  shows for a role used by a rule. Same account, so the hub bus needs no resource policy.
- The DLQ is in the spoke Region because an EventBridge DLQ must be in the Region of the rule
  ([DLQ considerations](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-rule-dlq.html#eb-dlq-considerations)).
  A failed cross-Region delivery lands there with `ERROR_CODE` such as
  `CROSS_REGION_INGESTION_FAILED`.
- The provisioning role may touch only the forward rule and its DLQ in that Region, and pass only
  the delivery role, only to `events.amazonaws.com` (`iam:PassedToService`).
- On the hub side, the entry's instance gets `forwardedRegions: [eu-west-1, ap-southeast-2]`:
  both of its rules (main and alerts) repeat the cluster filter for each of those Regions, so the
  one hub queue receives the events of every Region. Events arrive unchanged (same `id`,
  `region`, `resources`), so a consumer reads `region` to know where the cluster is.

The chart refuses a `forwardFrom` Region equal to the entry's own Region, a Region listed twice,
two entries that forward the same Region to the same hub Region with cluster filters that can
match the same cluster (each such event would reach the bus twice), a forwarder whose derived
names (`<prefix>-<name>-fwd-<region>` rule and delivery role, `...-dlq` queue, provisioning
role) belong to another instance or forwarder, a role name over 64 characters, and an event
pattern longer than `eventPatternMaxLength`.

- **Event pattern size.** The chart builds the main rule's pattern the way the RGD does and
  checks its exact length. The default limit is 2,048 characters, the default EventBridge
  quota "Event pattern size", which is adjustable
  ([EventBridge quotas](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-quota.html),
  quota code L-664C5505); the `PutRule` API caps it at 4,096. Each Region repeats the cluster
  filter: with the 12 detail-types, about 420 characters plus about 60 per cluster filter per Region
  (more for long names); 8 names in 4 Regions give 2,521. After raising the quota
  in the hub Region and the forwarded Regions, set `eventPatternMaxLength` (top level of the
  values) to the new quota.
- **Two entries forwarding one Region.** Allowed when their filters cannot overlap, for example
  `namePrefixes: [peeks-spoke-dev]` and `names: [peeks-spoke-prod]`: each event is forwarded by
  one forwarder only. The check is on the filter strings: two prefixes overlap when one starts
  with the other, a prefix and a name when the name starts with the prefix, two names when equal.
  An entry with both lists empty uses `<prefix>-`, which overlaps every filter of the same
  prefix.

`forwardedRegions` on a raw `EksClusterEvents` object forwards nothing by itself: it
only widens the patterns, so it needs a forwarder in each listed Region.

**Changing an entry later.**

- Removing a Region from `forwardFrom` leaves its forwarder running, because the addon apps run
  with Argo CD `prune: false` and an object that leaves the chart render stays in the cluster:
  delete the `<name>-fwd-<region>` `EksClusterEventsForwarder` object by hand
  (`kubectl -n eks-cluster-events delete eksclustereventsforwarder <name>-fwd-<region>`).
- Changing `region` of a live entry updates the same `EksClusterEvents` object in place (same
  name), and ACK does not move AWS resources between Regions, so the old Region's rule, queue
  and DLQ are left behind. Add a new entry (another name) with the new Region instead, then
  remove the old entry and delete its `EksClusterEvents` object and its `<name>-fwd-<region>`
  `EksClusterEventsForwarder` objects (they stay too, for the `prune: false` reason above).

**Why a second RGD and not a mode of `EksClusterEvents`.** A forwarder lives in another Region
than the hub instance and has other resources (no queue to consume, a delivery role, a bus
target). Doing it inside one graph would need a variable number of rules (kro `forEach`), which
no RGD of this repo uses yet and which the managed kro capability may not run at the version AWS
chose. One small instance per Region keeps the IAM scope, the selectors and the teardown per
Region.

### Limits, cost and caveats of both options

- **Cost of option 2.** The [EventBridge pricing](https://aws.amazon.com/eventbridge/pricing/)
  examples charge an event delivered to another event bus at $1.00 per million, and inter-Region
  traffic adds standard data transfer charges. EKS sends a handful of events per cluster change,
  so this stays in cents. Option 1 adds no delivery charge (an AWS service event delivered to a
  queue in the same account).
- **Ordering.** There was none to begin with (see [Limits](#limits)); forwarding adds latency to
  the events of the spoke Regions, so events of two Regions interleave in the hub queue. Sort on
  `time` per cluster.
- **Duplicates.** Still possible (deduplicate on `detail.eventId`). A Region covered by option 1
  AND forwarded by option 2 sends each event to both queues: that is two consumers, not a
  duplicate in one queue. The chart refuses two forwarders of the same Region to the same hub
  whose cluster filters overlap.
- **No loop.** A forward rule matches only the cluster ARNs of its own Region, so an event that
  arrived from another Region is never sent on, and EventBridge does not route an event to a
  third Region (`THIRD_REGION_HOP_DETECTED`).
- **Other rules on the hub bus.** Forwarded events are ordinary `aws.eks` events on the hub
  Region's default bus: any other rule there that matches `source: aws.eks` without a
  `resources` filter now also sees the forwarded Regions.
- **Destination Region.** The hub Region must be a supported cross-Region destination
  ([cross-account and Region](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-cross-account.html)).
- **First create.** Until the delivery role has propagated, a delivery can fail and go to the
  spoke DLQ: read it once after enabling a Region.

### Other accounts (not implemented)

The platform already reaches a spoke in another account through per-namespace IAMRoleSelectors
that point at that account's `<prefix>-cluster-mgmt-*` roles, created by
`scripts/create-cross-account-roles.sh` (trusting the hub's ACK capability). A cross-account
forwarder would plug in the same way:

1. The `EksClusterEventsForwarder` takes the spoke account as `accountId` and a new
   `hubAccountId` for the target bus ARN and the trust policies. Its `-evbf-iam` selector then
   points at the spoke account's `<prefix>-cluster-mgmt-iam` (created by
   `create-cross-account-roles.sh`), the same mechanism as the spoke selectors of
   `eks/rg-eks.yaml`, and ACK creates the provisioning and delivery roles in the spoke account.
   The provisioning role must trust the hub's ACK capability role, as the script's trust policy
   does.
2. The delivery role stays in the spoke account (a cross-account bus target needs one since
   March 2023, [cross-account events](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-cross-account.html)),
   with `events:PutEvents` on the hub bus.
3. The hub bus needs a resource policy that allows that role (or that rule, by
   `aws:SourceArn`) to put events. The default bus's policy is account-wide and is not an ACK
   resource here, so this step needs either a dedicated hub event bus (the ACK `EventBus` kind)
   or a separate, reviewed change.
4. The hub instance's patterns must then list the spoke account's cluster ARNs; add an `account`
   field to the pattern as the EventBridge guide recommends once the bus accepts other accounts.
5. The teardown runs in the hub account only: the spoke account's leftovers need the sweep there.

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
the `eventbridge` and `cloudwatchlogs` groups, so **delete the `EksClusterEvents` and
`EksClusterEventsForwarder` objects first**, then turn the flag off. A forwarder left behind
keeps its Rule CR stuck on the kro finalizer once the grant is gone, and its rule keeps sending
every matching event of its Region to the hub bus. kro deletes the rules before the queues, and
the selectors and roles last.

If the hub disappears first, the teardown sweep (`workshop/scripts/sweep-workshop-resources.py`)
removes what is left, in the hub Region and in every other enabled Region of the account
(options 1 and 2 put resources there):

- `reapers/events.py` (§9a) removes the targets, then the rule, for every rule on the default bus
  named `<prefix>-*` that carries `platform.gitops.io/prefix=<prefix>` and no
  `aws:cloudformation:*` tag. It also deletes the account-level CloudWatch Logs resource policies
  named `<prefix>-*` whose document names a log group under `/aws/events/<prefix>-`.
- `reapers/logs.py` (§9) deletes the `/aws/events/<prefix>-*` log groups.
- Other Regions: after the home Region, `reapers/events.py` runs the same rule, queue, topic and
  log resource policy steps in every Region that `ec2:DescribeRegions` lists for the account
  (enabled Regions only), and deletes the `/aws/events/<prefix>-*` log groups there that also
  carry `platform.gitops.io/prefix=<prefix>`. `SWEEP_EVENTS_REGIONS=home` keeps it to the home
  Region; a comma list (`eu-west-1,ap-southeast-2`) sweeps only those. The forwarder roles
  (`<prefix>-...-fwd-<region>`, `<prefix>-cluster-mgmt-evbf-...`) are global and go with the IAM
  reaper (§7). The §16b final net and the §17 gate look at the home Region only, so the
  `[<region>]` lines of §9a are the record for the other Regions.
- The §16b final net deletes tagged SQS queues, SNS topics and rules in the hub Region, and the
  §17 gate reports any of them that remain there. The IAM reaper (§7) already takes `<prefix>-*`
  roles.

Every AWS resource of this RGD carries `platform.gitops.io/prefix` and
`platform.gitops.io/component: eks-cluster-events`.

### Permissions the teardown role needs

The role that runs the sweep must be able to list and delete these resources. Read access
(`ReadOnlyAccess` covers it): `events:ListRules`, `events:ListTagsForResource`,
`events:ListTargetsByRule`, `sqs:ListQueues`, `sqs:ListQueueTags`, `sqs:GetQueueUrl`,
`sns:ListTopics`, `sns:ListTagsForResource`, `logs:DescribeResourcePolicies`, and for the other
Regions `ec2:DescribeRegions`, `logs:DescribeLogGroups` and `logs:ListTagsForResource`. Deletes,
in every Region used (`<region>` can be `*`):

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
and `EksClusterEventsForwarder` objects before the teardown: the sweep logs and counts an
AccessDenied and does not fail on it. The §17 gate reports leftovers in the hub Region only; for
other Regions, read the `[<region>]` lines of §9a.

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

The other-Region options were checked the same way, offline: both RGDs built with kro v0.9.4
against the same CRDs; the patterns rendered for the default case (identical to the version
without these options), option 1 in two Regions and option 2 with two forwarded Regions; the
rendered patterns matched against the 10 captured events (the forwarder and the hub with the
event's Region forwarded take 10/10, a forwarder or a hub without it 0/10, another account
0/10); the chart renders and refusals; the multi-Region sweep with fakes. Not checked: a real
cross-Region delivery, the delivery role's trust condition at run time, and the sweep on AWS
Emulator in several Regions.
