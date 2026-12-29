# devlake-spoke-queue

DORA deployment tracking for one spoke, rendered on the hub (`destinationHub`) by the
`devlake_spoke_queue` registry entry from the spoke's cluster secret. Each instance is a
`DevlakeSpokeQueue` (kro RGD): the spoke's SQS rollout-event queue, the hub-side consumer
identity, and the EventSource and Sensor that submit `dora-record-deployment`. The spoke's
Argo Rollouts controller sends each rollout's outcome to the queue. Design:
`docs/dora-rollout-sqs-design.md`.

## Enabling

The registry selector sees only the spoke's labels, so it can't tell whether the hub runs
DevLake. The addon is therefore **off** in the generic overlays
(`gitops/overlays/environments/{dev,prod}/enabled-addons.yaml`). Turn it on with
`devlake_spoke_queue: true` in the fleet overlay of spokes whose hub runs `devlake`, as the
workshop does in `workshop/overlay/overlays/environments/{dev,prod}/enabled-addons.yaml`.

Requirements:

- The hub runs the `devlake` addon (it ships the shared EventBus, Sensor identity,
  WorkflowTemplate and the `dora-deployment-tracking-hub` ConfigMap).
- The `<prefix>-cluster-mgmt-sqs` role exists in the account of each spoke's queue (below).
- The spoke's cluster secret has `resource_prefix`, `aws_cluster_name`, `aws_account_id`,
  `aws_region` and `hub_cluster_name`. An empty value fails the render.
- Only spokes labeled `environment: dev` or `prod` get a queue (`DEVELOPMENT`,
  `PRODUCTION`). DevLake's DORA dashboards count `PRODUCTION` only.

## Upgrading an existing install

This change also removes the push-based DORA path from `cicd-pipeline` (the
`*-dora-deployment-workflow`). Upgrading through GitOps alone (bumping the addons revision)
turns that path off before the new one can create its queues, so deployments stop being
recorded until the steps below are done. Do them **before** bumping the addons revision:

1. **Create the `cluster-mgmt-sqs` role** (ACK creates the queues through it):
   - Same-account spokes: re-run the provider's role task, which creates any missing
     `cluster-mgmt` role and is safe to re-run:
     `task kind-kro-ack:hub:create-mgmt-roles` (or `kind-crossplane:hub:create-mgmt-roles`).
     With `privilegedSteps: external`, run `task privileged:pre` on the privileged runner;
     the task then only verifies.
   - Spokes in another account: re-run `scripts/create-cross-account-roles.sh --target-only`
     in each spoke account (see the script's header).
2. **Check it:** `RESOURCE_PREFIX=<prefix> sh cluster-providers/common/scripts/mgmt-roles-verify.sh`
   reports a missing `cluster-mgmt-sqs` role or its `sqs-dora-queues` policy, in the account
   whose credentials it runs with (repeat per spoke account).
3. **Turn the addon on** for the spokes whose hub runs DevLake (Enabling, above). Without it,
   a hub that keeps `devlake` records no deployments after the upgrade.
4. Bump the addons revision.

If deployments still aren't recorded: the spoke's `devlake-spoke-queue-<spoke>` app on the
hub, the queue's depth, the `dora-deployments-<spoke>` EventSource and Sensor logs in
`devlake`, and `dora-record-deployment` workflows in `devlake`. A Sensor that can't submit
fires the `DoraDeploymentNotRecorded` alert in AMP.
