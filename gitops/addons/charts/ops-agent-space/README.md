# ops-agent-space

ACK-managed IAM roles for an [AWS Ops Agent](https://aws.amazon.com/ops-agent/) Agent Space
(the service was named AWS DevOps Agent; docs, CloudFormation types and IAM policies still use
`DevOpsAgent` / `aidevops`), plus a CloudFormation template that creates the Agent Space itself.

**Disabled by default.** Nothing is rendered unless the cluster secret carries
`enable_ops_agent_space=true`.

## What it creates

| Where | What |
|---|---|
| This chart (ACK, hub, `provider=kro-ack`) | Agent Space role (trust `aidevops.amazonaws.com`, `aws:SourceAccount`, `aws:SourceArn` = `agentspace/*`, managed policy `AIDevOpsAgentAccessPolicy`) and operator app role (`AIDevOpsOperatorAppAccessPolicy`) |
| `cloudformation/ops-agent-space.yaml` | `AWS::DevOpsAgent::AgentSpace`, monitor `Association`, optional source `Association` for one secondary account, optional skill `Asset`. Creates the roles itself when you do not pass role ARNs |

There is no ACK controller for `AWS::DevOpsAgent::*` (checked 2026-12-03 against the
`aws-controllers-k8s` organization), so the Agent Space cannot be a Kubernetes resource today.
The roles can be, because the existing `iam` controller handles them.

## Prerequisites

- A hub on the `kro-ack` provider with the ACK `iam` capability and an `IAMRoleSelector` covering the
  namespace named after the cluster (the `multi-acct` chart already provides it).
- The role the selector points to must be allowed to create IAM roles and to attach the two AWS
  managed policies of the chart, `AIDevOpsAgentAccessPolicy` and `AIDevOpsOperatorAppAccessPolicy`.
  For least privilege, the shipped `cluster-mgmt-iam` policy lets ACK attach only an explicit list
  of AWS managed policies (`DenyAttachAwsManagedPolicyOutsideAllowlist` in
  `cluster-providers/common/iam/cluster-mgmt-iam-policy.json`); both policies are on that list. A
  bring-your-own `iam` role must allow these two attaches.
- A hub installed before these two policies were on the list keeps the older document until the
  cluster-mgmt roles are applied again: `task privileged:pre` on the privileged runner under
  `privilegedSteps: external`, or `task install` otherwise. Until then the attach is refused and
  the two `Role` resources do not sync.
- The hub account used by ACK is the one in `multi-acct` (`clusters.<hub>` may pin an account different from the `aws_account_id` annotation). The roles are created in the pinned account while the trust policy names the annotation account: keep them identical.
- Permission to create the CloudFormation stack in the account and Region of the Agent Space.

## Enable

1. Set `ops_agent_space: true` in `workshop/overlay/overlays/environments/control-plane/enabled-addons.yaml` (where the flag ships, `false`), or in the same file of your fleet overlay. The base `gitops/overlays/environments/control-plane/enabled-addons.yaml` does not list it.
2. Let Argo CD sync `ops-agent-space`. Read the role ARNs from the `Role` CRs (`status.ackResourceMetadata.arn`).
3. Create the stack, passing those ARNs (console or your usual CloudFormation workflow):
   parameters `AgentSpaceRoleArn` and `OperatorRoleArn`. Leave them empty to let the stack create its own roles
   (then you do not need the addon at all).

Values you may override per cluster in the fleet overlay file `ops-agent-space/values.yaml` (the folder name is the
addon name with `_` replaced by `-`): `agentSpace.region` (defaults to the hub Region), `agentSpaceRoleName`,
`operatorRoleName` (at most 64 characters each), `retainRoles`, `aws.partition` (default `aws`; the registry does not inject it. Other hub charts, such as `multi-acct`, also assume the `aws` partition, so a GovCloud or China hub needs more than this value). Role names default to `<cluster>-ops-agent-space` and
`<cluster>-ops-agent-operator`. Region, account and cluster name come from the cluster-secret annotations; nothing
environment-specific is hard coded.

The Role CRs use `adopt-or-create`: if a role with the same name already exists in the account, ACK adopts it and
overwrites its trust policy and managed policies with this spec. Choose names that no other tool owns.

## Regions

- Agent Space: 16 Regions (see [Supported Regions](https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-supported-regions.html)).
  The Agent Space can sit in a different Region than the hub, and monitors resources in all Regions of the associated
  accounts. Create the stack in the Region you want, and set `agentSpace.region` to that Region so the trust policy
  `aws:SourceArn` matches. Investigation data is stored in the Agent Space's Region.
- Networking specialist (preview): 10 Regions (us-east-1, us-east-2, us-west-2, ap-south-1, ap-southeast-1,
  ap-southeast-2, ap-northeast-1, eu-central-1, eu-west-1, eu-north-1).
- FinOps specialist (preview): `us-east-1` only, and a FinOps agent space must already exist in the same account and Region.

## Specialists (preview) are not in the template

The networking and FinOps specialists are added through the console or the `AssociateService` API
([Specialists](https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-specialists-index.html)).
The CloudFormation `ServiceConfiguration` documented for `AWS::DevOpsAgent::Association` has no networking or FinOps
member, so the template does not enable them: they stay off until you add them yourself. Adding the networking specialist
needs extra `networkmanager:*` permissions for your own identity (see the networking page).

## Cost

Billed at 0.0083 USD per second of agent work (investigations, on-demand chat, evaluations); services the agent calls
(for example CloudWatch Logs Insights) are billed separately. Example from the pricing page: ten 8-minute investigations
a month is about 40 USD. Cost follows agent time, so an alarm webhook that triggers investigations in a loop raises the bill:
filter triggers and monitor spend. Support-plan credits can offset usage. Source: [pricing](https://aws.amazon.com/ops-agent/pricing/)
(read 2026-12-03). Pricing of the preview specialists was not found.

## Disable

1. Delete the Agent Space stack first (it permanently deletes the Agent Space and its data).
2. Optional, only if you want the IAM roles removed: set `retainRoles: false` and let the Application sync. This drops the
   `deletion-policy: retain` annotation from the `Role` CRs.
3. Set `ops_agent_space: false`. The per-addon ApplicationSet has `preserveResourcesOnDeletion: true`, so the Argo CD
   Application goes away but the `Role` CRs, and therefore the IAM roles, stay.
4. Remove the roles. List the CRs with `kubectl get role.iam.services.k8s.aws -n <cluster-name>` (the names are
   the role names lower-cased, with `_` replaced by `-`).
   - Roles kept by `retain` (step 2 not done), without IAM CLI access: re-apply the CRs with `retainRoles: false`
     (ACK adopts the existing roles thanks to `adopt-or-create`), then run
     `kubectl delete role.iam.services.k8s.aws -n <cluster-name> <role-cr-names>`. ACK detaches the managed policies
     and deletes the roles. This path was verified on a local cluster with the ACK `iam` controller.
   - Roles deleted by hand in IAM after the CRs were removed with `retain`: detach the managed policy and delete the
     inline policy before `DeleteRole`, otherwise IAM refuses.
   - Delete the CRs before touching the IAM roles. ACK reconciles a CR that still exists and may recreate a role
     deleted by hand; that recreation was not tested.

## Secondary accounts

Not handled by this chart. To monitor other accounts, use the cross-account role template of the AWS guide
([Part 2](https://docs.aws.amazon.com/devopsagent/latest/userguide/getting-started-with-aws-devops-agent-getting-started-with-aws-devops-agent-using-aws-cloudformation.html))
in each secondary account, then pass `SecondaryAccountId` and `SecondaryAccountRoleArn` to the template in `cloudformation/`.
The template creates the source association for one secondary account.

## Sample code

This is sample code. Review and test it in a non-production account. The resource types and managed policies belong to a
service that is still evolving.

## Verification status

Checked against AWS docs (2026-12-03): trust policy shape, managed policy names, `AgentSpace`, `Association` (`Aws`, `SourceAws`),
`Asset` properties. `cfn-lint` 1.46 accepts the template except `AWS::DevOpsAgent::Asset`, which its bundled schema does not
know yet; the false-positive `E3006` is ignored in the template metadata.

Verified on 2026-12-06 in `us-east-1`: creating and deleting the stack without a secondary account (monitor association
`valid`, operator app enabled with IAM auth, skill `ACTIVE`), and an ACK `iam` v1.13.0 sync on a local cluster (roles,
trust policies and managed policies as documented, `retain`, adoption by re-applying, and deletion with `retainRoles: false`).

Not verified: the secondary-account association, passing existing role ARNs to the stack, `update-stack`, ACK recreating
a role deleted by hand, and the behavior on a managed ACK capability of a hub.

Note: the service adds an `INACTIVE` example skill (`sample-skip-scheduled-maintenance`) to every Agent Space by
itself. It is not a leftover of this template.

## Sources

- [Getting started with CloudFormation](https://docs.aws.amazon.com/devopsagent/latest/userguide/getting-started-with-aws-devops-agent-getting-started-with-aws-devops-agent-using-aws-cloudformation.html)
- [AWS::DevOpsAgent::AgentSpace](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-devopsagent-agentspace.html),
  [Association](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-devopsagent-association.html),
  [Asset](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-devopsagent-asset.html)
- [Networking](https://docs.aws.amazon.com/devopsagent/latest/userguide/specialists-networking.html),
  [FinOps](https://docs.aws.amazon.com/devopsagent/latest/userguide/specialists-finops.html)
