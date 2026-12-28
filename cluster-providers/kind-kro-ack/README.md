# Kind + KRO + ACK Provider

Zero-Terraform bootstrap for the hub cluster using KRO ResourceGraphDefinitions and ACK controllers instead of Crossplane. Spins up an ephemeral Kind cluster, installs ACK (IAM, EKS, EC2) + KRO, provisions all AWS infrastructure (VPC, EKS, IAM), seeds ArgoCD on the hub, and then the Kind cluster can be deleted.

## Prerequisites

| Requirement | Notes |
|-------------|-------|
| kind | Local Kubernetes cluster |
| kubectl | Cluster access |
| helm 3.x | Chart installation |
| yq | YAML processing |
| aws CLI | Configured with credentials |
| `config.local.yaml` | See below |

### config.local.yaml

```yaml
hub:
  clusterName: hub
  kubernetesVersion: "1.37"
  vpcCidr: "10.0.0.0/16"
  adminRoleName: Admin  # IAM role for cluster admin access entry
aws:
  accountId: "123456789012"
  region: us-west-2
  profile: default
repo:
  url: https://github.com/aws-samples/appmod-blueprints
  revision: main
  basepath: gitops
domain: example.com
resourcePrefix: peeks
ingressName: hub-ingress
ingressSecurityGroups: ""
argocdCapability:
  enabled: "true"  # Set to "false" to use Helm-installed ArgoCD instead
identityCenter:
  instanceArn: arn:aws:sso:::instance/ssoins-XXXXXXXX  # Must exist
  region: us-east-1  # Region where IDC is deployed
  identityStoreId: d-XXXXXXXXXX  # Optional, auto-detected if omitted
  adminGroupId: <group-id>  # Required: hub:claim stops if empty. Set it, or run idc:setup first to create and write it
platformTags:  # Optional AWS tags on the hub and every spoke (EKS, VPC, NAT, EIP)
  auto-delete: "no"  # e.g. the retention tag of the account's cleanup sweeper, if any
  # Any other AWS tag works the same way (e.g. owner, cost-center): each key is
  # propagated to the hub, the spokes and their VPCs.
  # owner: "<your-team>"
```

`platformTags` is optional. Without it nothing is tagged and `task install` prints a warning, because an account cleanup sweeper may then reap the hub or the spokes. Set it before installing: `hub:claim` tags the hub and `hub:seed` passes the tags to every spoke (hub cluster-secret `platform_tags` annotation, then `awsTags` on each `EksclusterWithVpc`).

**IDC prerequisite**: An Identity Center instance must exist in your account/organization. The manual `idc:setup` task creates the groups and users and writes `adminGroupId` to `config.local.yaml`; no install task runs it. With `IDC_CONFIGURE_SKIP=true` (for example a second stack in an account whose Identity Center another stack already uses) it prints a notice, creates nothing and makes no Identity Center call. It then also leaves `identityCenter.identityStoreId` and `identityCenter.adminGroupId` unset, and `hub:claim` maps the Argo CD capability's ADMIN SSO group from `adminGroupId`, so set both keys in `config.local.yaml` yourself when you use the knob. `hub:claim` stops with an error before any `kubectl` call when `adminGroupId` is empty.

## Task Commands

| Command | Description |
|---------|-------------|
| `task install` | Full bootstrap: Kind → ACK+KRO → AWS infra → ArgoCD → self-managing hub |
| `task status` | Show state of Kind, Helm releases, KRO RGDs, instances |
| `task destroy-kind` | Delete Kind cluster only (hub persists) |
| `task destroy` | Full teardown: delete KRO instances, wait for ACK cleanup, delete Kind |
| `task credentials:refresh` | Force-refresh AWS credentials secret |

`task destroy-kind` (like `docker stop` on the kind nodes or `kind delete cluster`) only removes
the kind reconciler and issues no AWS delete. `task destroy` and `task hub:destroy-addons` delete
the hub's Applications while its controllers run, then the hub: they delete the spokes and
everything the hub manages. Read what a target executes before running it. Details:
[custom-install.md, Stopping the bootstrap reconciler vs running a destroy target](../../docs/install/custom-install.md#stopping-the-bootstrap-reconciler-vs-running-a-destroy-target).

## Bootstrap Flow

```
task install
  1. kind:create         Create Kind cluster
  2. credentials:setup   Create aws-credentials secret for ACK controllers
  3. argocd:install      Helm install ArgoCD
  4. ack:install         Helm install ACK controllers (IAM v1.3.16, EKS v1.6.0, EC2 v1.3.4)
  5. kro:install         Helm install KRO (v0.6.1)
  6. kro:apply-rgds      Apply ResourceGraphDefinitions (rg-vpc, rg-eks, rg-eks-vpc)
  7. hub:claim           Apply EksclusterWithVpc instance (creates VPC + EKS + IAM + pod identities)
  8. hub:seed            Wait for ACTIVE, create access entry, ArgoCD capability, seed secrets, ESO, root-appset
  9. hub:wait-for-sync   Wait for hub ArgoCD apps to converge
```

## KUBECONFIG constraints

- **Do not export `KUBECONFIG` before `task install`.** This Taskfile sets `env: KUBECONFIG: <repo>/private/kubeconfig`, but go-task gives a variable already set in your shell priority over a Taskfile `env:` entry ([go-task env precedence](https://taskfile.dev/docs/experiments/env-precedence)). The template value `{{.KUBECONFIG}}` keeps the Taskfile path, so `kind create cluster --kubeconfig {{.KUBECONFIG}}` writes the kind context to `private/kubeconfig`, while the plain `kubectl`/`helm` calls that follow read your exported file. That file has no kind context, so the install fails at the first `kubectl` step after `kind:create`. Run `unset KUBECONFIG` first, or export exactly `$PWD/private/kubeconfig` from the repo root.
- **The provider install does not touch `~/.kube/config`.** It writes only `private/kubeconfig` (kind) and `private/hub-kubeconfig` (hub, via `aws eks update-kubeconfig --kubeconfig ...`).
- **`task kubeconfig` (root Taskfile) does.** It runs `aws eks update-kubeconfig --alias <name>` for every EKS cluster named `<resourcePrefix>-*`, writing to your default kubeconfig (`$KUBECONFIG`, else `~/.kube/config`). Each call switches the current context. The task then runs `kubectl config use-context <resourcePrefix>-hub || true`: if your `hub.clusterName` is not `<resourcePrefix>-hub`, that step fails silently and you stay on whichever cluster was written last.
- **`aws eks update-kubeconfig` with a wrong `--name`** (for example a hub name that differs from your `hub.clusterName`) returns an error and changes nothing. If that error is hidden (`>/dev/null 2>&1 || true`), the previous context stays current and your next `kubectl` runs against another cluster. Check `kubectl config current-context` before trusting a `kubectl` result.

## Architecture: Crossplane vs KRO+ACK

| Aspect | kind-crossplane | kind-kro-ack |
|--------|----------------|--------------|
| Controllers | Crossplane + AWS providers | ACK IAM + EKS + EC2 + KRO |
| Resource model | XRD → Composition → Managed Resources | ResourceGraphDefinition → ACK CRs |
| Credentials | ProviderConfig + Secret | `aws.credentials.secretName` in Helm values |
| ArgoCD Capability | Job (EKS API) | Job (same — ACK Capability CRD used on hub only) |
| Dependency ordering | Composition pipeline functions | KRO `readyWhen` expressions |
| Spoke provisioning | Hub Crossplane | Hub ACK+KRO (via EKS Capabilities) |

## Key Differences

1. **No Crossplane dependency** — ACK controllers are first-party AWS, no Upbound provider DRC issues
2. **Simpler resource model** — KRO ResourceGraphDefinitions are plain YAML with CEL expressions
3. **Same RGDs for bootstrap and runtime** — the hub uses identical RGDs to provision spokes
4. **Pod Identity native** — ACK uses Pod Identity on the hub; on Kind bootstrap, credentials Secret is mounted

## Multi-hub fleet scoping (opt-in)

Several hubs can share one fleet repo by setting `fleetScopeByPrefix: true` in `config.local.yaml`. `hub:seed` then writes `fleet_scope_by_prefix: "true"` into the `<hub>/config` metadata, which ESO copies onto the hub cluster-secret, and the hub discovers only `clusters/<resourcePrefix>/*.json` and `fleet/members/<resourcePrefix>/*/values.yaml`. When the key is absent or `false`, nothing is written and the flat `clusters/*.json` / `fleet/members/*/values.yaml` layout is used, exactly as before. A value set by hand on `<hub>/config` is kept on re-seed; to turn it off, remove the key from `<hub>/config` too.

> [!WARNING]
> Turn it on, with a unique non-empty `resourcePrefix`, **before the first install** whenever
> another hub runs in the same AWS account or the fleet repo is a fork of, or shared with, another
> hub's fleet repo. Without it this hub provisions the other hubs' spoke entries: ACK adopts their
> EKS clusters (`adopt-or-create`, `deletion-policy: delete`), duplicates their VPC, NAT gateways
> and subnets, and any delete on this hub deletes their clusters. When those spokes do not exist
> yet, the likely case on a new account, this hub creates them under their names instead, and the
> other hub's install fails on names already taken. An empty `resourcePrefix` falls
> back to the flat layout, and spoke names must still be unique in the account and region.
> Prevention and recovery steps:
> [custom-install.md, section 3a](../../docs/install/custom-install.md#3a-shared-account-or-forked-fleet-repo-scope-the-fleet).

## IAM roles created by `task install`

`task install` never attaches an admin-like AWS managed policy (`AdministratorAccess`,
`PowerUserAccess`, `IAMFullAccess`). A consumer can therefore deny that on the installing role
(an `iam:AttachRolePolicy` Deny with an `iam:PolicyARN` condition) without breaking the install.

| Role | Policy |
|---|---|
| `<hub>-crossplane-provider` (Crossplane provider-aws-iam/eks) | customer-managed `<hub>-crossplane-provider-scoped`¹ = [`common/iam/crossplane-provider-policy.json`](../common/iam/crossplane-provider-policy.json) |
| `<prefix>-cluster-mgmt-iam` (ACK iam) | customer-managed `<prefix>-cluster-mgmt-iam-scoped` = [`common/iam/cluster-mgmt-iam-policy.json`](../common/iam/cluster-mgmt-iam-policy.json) |
| `<spoke>-Crossplane{IAM,EKS}ProviderRole` (`spokes:seed-provider-identity`) | customer-managed `<role>-scoped`¹ = `crossplane-provider-policy.json` |
| other `<prefix>-cluster-mgmt-<svc>` | unchanged service managed policies (`AmazonEC2FullAccess`, `AmazonS3FullAccess`, …) |

¹ The policy is named `<role>-scoped`, with `<prefix>-` in front when the role name does not
already start with it, so every scoped policy matches `policy/<prefix>-*`. After a document
change it may be named `<that name>-<sha8>` (see below).

Both scoped policies keep `iam:*` on roles, policies, instance profiles and OIDC providers: the
Crossplane and ACK IAM controllers create roles with arbitrary names for the addons and apps.
They no longer grant IAM users, groups, access keys or account settings. Outside IAM they grant
only `sts:GetCallerIdentity`, plus `eks:*` and `ec2:Describe*` for the Crossplane role. This is
least-privilege scoping, not a permissions boundary.

The Crossplane document also has two `Deny` statements, which narrow what provider-aws-iam can
hand out in-cluster:

- `DenyAttachAwsManagedPolicyOutsideAllowlist`: `iam:AttachRolePolicy`, `iam:AttachUserPolicy` and `iam:AttachGroupPolicy` of an AWS managed
  policy (`arn:*:iam::aws:policy/*`) is refused unless it is on an explicit list (`iam:PolicyARN`).
  The list is the service policies the charts attach through Crossplane (`crossplane-base`
  provider roles, the Karpenter node role, the Grafana workspace role, the `platform-cluster`
  composition). `AdministratorAccess`, `PowerUserAccess` and `IAMFullAccess` are not on it.
  `DetachRolePolicy` is not conditioned, so an upgrade can still remove them. A chart that
  attaches a new AWS managed policy through Crossplane must add it to the list
  (`workshop/scripts/tests/test_crossplane_provider_scope.py` fails until it does).
- `DenyChangeProviderScopedPolicies`: no `iam:CreatePolicyVersion`, `SetDefaultPolicyVersion`,
  `DeletePolicyVersion` or `DeletePolicy` on `policy/*-crossplane-provider-scoped` (hub and
  rg-eks spoke) or `policy/*ProviderRole-scoped` (`spokes:seed-provider-identity`), nor on
  the second names `managed-policy.sh` uses after a document change (`...-scoped-<sha8>`), so
  the provider cannot edit or delete these documents.

This removes `AdministratorAccess` from the `crossplane-base` provider roles and, where
provider-aws-iam runs with this document (the kind-kro-ack hub and kro-ack spokes), refuses
AWS managed admin policies through provider-aws-iam. It covers that path only; broader
least-privilege work for the controller roles (for example a permissions boundary) is
tracked separately.

`crossplane-base` attaches a per-provider service policy to each provider role it creates
(`providers.<name>.policyArns`, e.g. `AmazonEC2FullAccess` for ec2), not `AdministratorAccess`.
The attachment is named after the policy (`<name>-provider-<policy>`). Upgrade note: the addon
syncs with `prune: false`, so on a live cluster the old `<name>-provider-admin-attachment`
`RolePolicyAttachment` stays, and keeps `AdministratorAccess` attached, until it is deleted
(`kubectl delete rolepolicyattachments.iam.aws.upbound.io <name>-provider-admin-attachment`);
provider-aws-iam then detaches `AdministratorAccess`. Until then the `crossplane-base-<cluster>`
Argo CD app shows those attachments (5 per cluster with the registry values) as OutOfSync.
Delete an old attachment only after the new `<name>-provider-<policy>` attachments of that
role are `Synced=True` and `Ready=True` (`kubectl get rolepolicyattachments.iam.aws.upbound.io`
shows both columns); before that the role would have no permissions.

The allowlist is checked against this repository only. A chart or composition in another
repository that attaches an AWS managed policy through provider-aws-iam must add that ARN to
`common/iam/crossplane-provider-policy.json` (and the inline copy in `rg-eks.yaml`), or the
attach is refused at runtime.

kind-crossplane exception: its hub `<hub>-CrossplaneIAMProviderRole` /
`<hub>-CrossplaneEKSProviderRole` are created from kind by a direct render of `crossplane-base`
(`kind-crossplane/Taskfile.yaml` `crossplane:claims`), under the installer's `aws-credentials`,
and keep `AdministratorAccess`, as before this change. So on kind-crossplane the installer does
attach `AdministratorAccess`, and a consumer Deny on that breaks the install. The kind-crossplane
destroy deletes these attachments, including the older `<name>-provider-admin-attachment` names,
before the roles. A `crossplane:claims` re-run first sets `deletionPolicy: Orphan` on the older iam/eks
`<name>-provider-admin-attachment` objects and deletes them, so the renamed objects take over the
same attachment without detaching it. Do not apply the generic upgrade step above (delete the old
attachment once the new one is Ready) to these two: old and new reference the same
`AdministratorAccess` ARN, so a plain delete detaches the policy.

### Why customer-managed, and how re-runs converge

The documents are customer-managed policies, not inline ones: a consumer may allow
`iam:PutRolePolicy` only on a few named roles, but `iam:CreatePolicy`/`iam:AttachRolePolicy`
on `policy/<prefix>-*` and `role/<prefix>-*`. [`common/iam/managed-policy.sh`](../common/iam/managed-policy.sh)
does the work, and stops the task on any IAM error other than `NoSuchEntity`:

- no scoped policy yet: `CreatePolicy`, `AttachRolePolicy`;
- a scoped policy has the same default document: `AttachRolePolicy` only (a no-op when attached);
- none has it: `CreatePolicy` under a free name, `AttachRolePolicy`, and only then
  `DetachRolePolicy`, `DeletePolicyVersion` for each non-default version and `DeletePolicy`
  on the old one. The new document goes under a second name, `<base>-<sha8>` (the first 8 hex
  digits of the SHA-256 of the canonical document), or back under the base name when that one
  is free, so names alternate across changes. The new policy is attached before the old one
  is detached, so the role always holds a scoped policy. `CreatePolicyVersion` is not used,
  because a consumer may not grant it. A failed `CreatePolicy` or `AttachRolePolicy` leaves
  the old policy attached and untouched. If deleting the old one fails (for example
  `DeleteConflict` because it is attached to another role), it is attached again and the task
  fails; the next run finds it and retries.

The scoped policies of a role are the policies named `<base>` or `<base>-<8 hex digits>` that
exist or are attached to it (`ListAttachedRolePolicies`; when that read is denied a warning is
printed and only the two names are probed).

IAM calls it makes: `GetPolicy`, `GetPolicyVersion`, `ListPolicyVersions`,
`ListAttachedRolePolicies`, `CreatePolicy`, `AttachRolePolicy`, `DetachRolePolicy`,
`DeletePolicyVersion`, `DeletePolicy`.

`task destroy` (step 6b) skips the roles named in `hub.iam.*` (bring-your-own), and deletes the scoped policies (both names) of each other role it deletes, before the role:
detach, non-default versions, delete. Step 6c and the prefix-based sweeps also delete any
leftover `<prefix>-*` policy. kind-crossplane's destroy keeps the `cluster-mgmt-*` and
Crossplane provider roles, so their scoped policies stay attached to them.

The kro-ack spoke role `<spoke>-crossplane-provider` (`rg-eks.yaml`, spokes with
`enable_crossplane_aws`) gets the same document as an ACK `Policy` named
`<spoke>-crossplane-provider-scoped`, attached through `policies`, and ACK deletes it with the
spoke. That name has no added `<prefix>-`, so it matches `policy/<prefix>-*` only when the
spoke name starts with the resource prefix (the default fleet does). Upgrade note: that
change reaches running spokes on the next RGD sync, without
re-running `task install`. kro creates the `Policy` first (the Role references its ARN), and
the ACK iam controller attaches the new managed policy before it detaches the older
`AdministratorAccess`, so the role is never left without one (from reading the controller
code; not verified live).

Legacy attachments from older installs are detached (best-effort) only when the task runs, and
only for the two hub roles. `hub:create-mgmt-roles` runs on every `task install`, so
`IAMFullAccess` is detached from `<prefix>-cluster-mgmt-iam` on the next install.
`hub:crossplane-provider-role` runs on every `task install` (not gated on the pod identity
associations, skipped for a bring-your-own role): it creates `<hub>-crossplane-provider` if
absent, attaches the scoped policy and detaches `AdministratorAccess` (best effort). A live hub
is therefore scoped on its next `task install`, and a later change of the policy document
reaches it too. With `privilegedSteps: external`, `task install` only verifies these roles (it
fails when the scoped policy is missing and warns when a legacy policy is still attached); the
hub is scoped on the runner's next `task privileged:pre`. `hub:bootstrap-crossplane-identity` only creates the PIAs and stays skipped while
both exist. The kind-crossplane provider and
`spokes:seed-provider-identity` create the scoped policy but do not detach the legacy policy
(`AdministratorAccess`, or `IAMFullAccess` on the kind-crossplane `<prefix>-cluster-mgmt-iam`).

On kind-crossplane spokes the seeded scoped policy is additive, not the effective permission:
the hub addon `crossplane-pod-identity` (selected for `provider NotIn [kro-ack]`) adopts the same
`<spoke>-CrossplaneIAMProviderRole` / `<spoke>-CrossplaneEKSProviderRole` roles and still attaches
`AdministratorAccess` to them through a Crossplane `RolePolicyAttachment`. That attachment is made
in-cluster by provider-aws-iam, like `crossplane-base`, not by the installing principal, so it is
out of scope here; scoping it is follow-up work. The hub's provider-aws-iam runs as
`<hub>-CrossplaneIAMProviderRole` (AdministratorAccess, see the kind-crossplane exception above),
not with the scoped document, so the attach `Deny` does not refuse that attachment. The `Deny`
does apply on a spoke whose role also has the seeded scoped policy (an explicit Deny wins over
AdministratorAccess), for calls made by that spoke's own providers. `spokes:seed-provider-identity`
is not part of the install DAG.

To create these roles yourself (for example in CloudFormation), set their ARNs under `hub.iam`
(see `config.yaml`). A set ARN is used as is: no create, no trust update, no policy. Each
`clusterMgmtRoleArns.<svc>` must be named `<resourcePrefix>-cluster-mgmt-<svc>`, because the
IAMRoleSelectors derive that name from the prefix; the install fails otherwise.
`crossplaneProviderRoleArn` applies when the PIAs are created (fresh hub, or reinstall after
`task destroy`). Existing associations are not repointed: on an existing hub, setting it has
no effect until the PIAs are recreated, and the default `<hub>-crossplane-provider` keeps its
policies; `hub:crossplane-provider-role` prints a warning when that role still exists. Under `privilegedSteps: external`, the read-only
`hub:create-mgmt-roles:verify` only checks that a role set here exists: its policies are yours. Carry the `DenyAttachAwsManagedPolicyOutsideAllowlist` statement from
`cluster-providers/common/iam/cluster-mgmt-iam-policy.json` in a BYO `iam` role, or that role keeps
the unguarded AWS managed attach path. Under `privilegedSteps: external`, `hub:create-mgmt-roles:verify`
warns when the attached scoped policy lacks the statement; an existing hub gets it only when the
privileged runner re-applies the roles.

### Keycloak client-provisioner identity: Crossplane to ACK on an existing hub

On kro-ack the keycloak chart renders the client-provisioner IAM Role and
PodIdentityAssociation as ACK objects (`clientProvisioner.identityBackend=ack`); older hubs had
Crossplane ones. The ACK pair adopts the existing role and association, and the Crossplane pair is
no longer rendered but stays (prune is off) with `deletionPolicy: Delete`. `task install` runs
`hub:keycloak-identity-handover` after Keycloak is up: once both ACK objects report
`ACK.ResourceSynced=True`, it sets `deletionPolicy: Orphan` on the Crossplane pair, reads it back,
then deletes the pair, so the AWS role and association stay with ACK. With no Crossplane object
left (fresh hub, or done) it does nothing; if ACK is not synced yet it changes nothing and says so.
Run it alone with `task kind-kro-ack:hub:keycloak-identity-handover`.

## Credentials on Kind

ACK controllers on Kind cannot use Pod Identity (no IMDS). The Taskfile creates an `aws-credentials` Secret and configures each ACK controller Helm chart with:

```yaml
aws:
  credentials:
    secretName: aws-credentials
    secretKey: credentials
```

On the hub (after bootstrap), ACK runs as an EKS Capability with its own IAM role — no credentials Secret needed.

### Keeping the Kind cluster alive

If you keep the Kind cluster running (e.g. to manage hub infrastructure updates), AWS session tokens will expire (typically 12h). When this happens, ACK controllers stop reconciling and resources show `SYNCED: Unknown`.

Fix:
```bash
task credentials:refresh
kubectl rollout restart deploy -n ack-system
```

For long-lived Kind clusters, consider using an IAM user with static credentials or running on an EC2 instance with an instance profile (credentials auto-rotate via IMDS).
