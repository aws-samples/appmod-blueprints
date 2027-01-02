---
inclusion: auto
---

# ACK and Crossplane: who serves what, and the IAM model

Which controller actually reconciles a managed AWS resource, and how it gets its
IAM identity. Every statement below carries the file it was read from, because
summaries of this model have repeatedly been wrong. Read it before adding a
managed AWS resource to a chart or an RGD, and re-read the cited file rather than
trusting a summary.

## Key facts

### 1. On the EKS hub and spokes, ACK is the managed capability

`gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml` declares
`kind: Capability` / `name: ack` / `type: ACK`, with
`roleARN: ${ackCapabilityRole.status.ackResourceMetadata.arn}`. Those controllers
run in the EKS-managed control plane.

The load-bearing evidence is the combination: **every `ack_*` flag is `false`** in
`gitops/overlays/environments/control-plane/enabled-addons.yaml` (`ack_iam`,
`ack_eks`, `ack_ec2`, `ack_ecr`, `ack_s3`, `ack_dynamodb`, `ack_efs`) **while the
spokes are nonetheless provisioned by ACK**, and the ACK kinds in `rg-eks.yaml`
are all from `eks.`, `iam.` and `secretsmanager.services.k8s.aws`. With no
open-source controller enabled, only the capability can be reconciling them.

- **Do not enable `ack_<service>` to obtain a CRD.** The capability already serves
  the GA services. Enabling the chart stacks a second, self-managed controller on
  top of it, and this repo creates no Pod Identity association for those service
  accounts, so it would hold no AWS identity.
- `ack_s3: false` is the normal state, not a misconfiguration.
- **On the EKS clusters there is no ACK controller pod to restart.** This is true
  of the hub and the spokes only. The `kind-kro-ack` provider does helm-install
  `ack-{iam,eks,ec2,secretsmanager}-controller` into `ack-system` on its
  **bootstrap kind cluster** (`cluster-providers/kind-kro-ack/Taskfile.yaml`
  around line 765), and its own README tells you to
  `kubectl rollout restart deploy -n ack-system` there. Check which cluster you
  are on before concluding there is nothing to bounce.

### 2. Crossplane does not enable every provider

`gitops/addons/registry/platform.yaml` (`crossplane-base`) enables **family, iam,
ec2, eks, rds, dynamodb, amp, grafana, kubernetes**. It does not enable s3.
`gitops/addons/charts/crossplane-base/values.yaml` says "All providers disabled by
default". `platform.yaml` never sets `providers.s3.version`, so the chart default
`""` applies and the guard in `crossplane-base/templates/providers.yaml`
(`if .Values.providers.s3.version`) renders nothing.

A `s3.aws.upbound.io` Bucket therefore has no CRD, and that is not a soft
failure. Argo CD dry-runs every manifest before applying any wave, so a missing
CRD fails **the whole sync**, earlier waves included — not merely the wave the
resource sits in. The exception is a resource annotated
`argocd.argoproj.io/sync-options: SkipDryRunOnMissingResource=true`. Check the
enabled provider list before reaching for a Crossplane kind, and prefer ACK for a
service the capability already serves.

The repo still contains `s3.aws.upbound.io` consumers
(`gitops/abstractions/crossplane/aws-resources/templates/compositions.yaml` and
`gitops/addons/charts/kubevela/templates/components/s3-bucket.yaml`). Finding them
does not mean s3 is supported: with the provider list above they have no CRD to
render against.

### 3. The capability role is scoped, not empty — fix gaps with an IAMRoleSelector

The role is named `<cluster-name>-ack-capability-role` (`rg-eks.yaml`, the
`ackCapabilityRole` node), from `${schema.spec.name}` — the **cluster** name, not
the resource prefix.
And it is **not** empty. On a control-plane fleet member it carries three inline
policies:

- `AssumeWorkloadRoles` — `sts:AssumeRole` and `sts:TagSession` on
  `<resourcePrefix>-cluster-mgmt-*`. This is the indirection the model rests on.
- `ManageIRSARoles` — real IAM write access (`iam:CreateRole`, `iam:PutRolePolicy`,
  `iam:AttachRolePolicy`, `iam:UpdateAssumeRolePolicy` and more) scoped to
  `role/<cluster-name>-*`, plus a `DenyAttachAwsManagedPolicyOutsideAllowlist`
  statement. Note the allowlist is broad and includes `AmazonS3FullAccess`.
- `SelfManageHub` — `eks:DescribeCluster`, `eks:UpdateClusterConfig` and related
  actions on its own cluster ARN, plus Describe/Update/Delete on its own Pod
  Identity associations (`podidentityassociation/<cluster-name>/*`). Spokes do not
  get this policy; it is gated on `fleetMember == "control-plane"`.

So the common reading "the capability role can do nothing" is false. What remains
true, and is the rule to follow, is that it carries **no per-service data-plane
permissions**: an `IAMRoleSelector` maps a namespace to the `cluster-mgmt-*` role
ACK assumes for resources in it, and **those** roles carry the service
permissions.

A selector matches a namespace **and an API group**, not a namespace alone — see
`gitops/addons/charts/devlake/templates/iam-role-selectors.yaml` for the hub
pattern and `gitops/abstractions/kro/kro-clusters/templates/iam-role-selectors.yaml`
for spokes. Where no selector covers a namespace, ACK falls back to the capability
role and the create is denied; this repo documents that case as a
`403 ec2:CreateVpc` on the spoke VPC (`kro-clusters/README.md` around line 102).

**Fix a missing permission with a selector for the namespace, not by granting the
capability role.** Granting it there defeats the AssumeRole indirection and
widens a role every cluster shares. Note also that the role is itself a kro/ACK
managed IAM Role, so an imperative `aws iam put-role-policy` is reconciled away;
the change belongs in the RGD.

How a denied create looks in Argo CD on the hub comes from the managed Argo CD
capability's **built-in** health check for ACK (see section 7), not from this
repo's `gitops/addons/configs/argo-cd/values.yaml`. ACK classifies an AWS
`AccessDenied` as recoverable, and whether the built-in turns `ACK.Recoverable`
Degraded or keeps it Progressing has not been verified here. Confirm with
`kubectl -n <ns> describe <kind>` and read the `ACK.Recoverable` condition
message rather than the Application's color.

This model is specific to the kro/ACK provider. `kind-crossplane` builds its own
`<cluster>-ACKCapabilityRole` as a Crossplane resource
(`cluster-providers/kind-crossplane/claims/ack-capability-role.yaml`) and does
attach service permissions to it directly. Confirm which provider is in play
before applying this section.

### 4. ACK S3 specifics

Read from the s3-chart 1.3.1 CRD. That is the version of the registry entry which
is disabled here, so treat it as indicative: the capability runs an AWS-managed
controller version, and `kubectl explain bucket.spec` on the hub is the
authoritative check.

`s3.services.k8s.aws/v1alpha1`, kind `Bucket`, `spec` requires only `name`.

- **Region comes from the `services.k8s.aws/region` annotation**, which ACK
  resources in this repo set (`rg-eks.yaml` carries it on nearly every node; the
  Argo CD Capability node, which needs no region, does not). There is no
  `region` field in the spec. `createBucketConfiguration.locationConstraint` only
  has to agree with that annotation, and **must be omitted for us-east-1**, which
  S3 rejects as `InvalidLocationConstraint`. Setting locationConstraint and
  expecting it to place the bucket on its own puts it in the wrong region.
- **No `forceDestroy`.** The Crossplane provider has one; ACK does not. Emptying a
  bucket before deletion is a deliberate operator step; `DeleteBucket` fails while
  any object remains and the Application wedges in Deleting.
- **`publicAccessBlock` is inline on the Bucket**, where Crossplane needed a
  separate `BucketPublicAccessBlock` resource.
- **The flag names differ in case** from Crossplane's: ACK spells them
  `blockPublicACLs` and `ignorePublicACLs`.
- Retention is the per-resource `services.k8s.aws/deletion-policy` annotation
  (`retain` | `delete`). The chart's own default is `delete`; the capability's
  default is not visible from this repo.

**Before writing a new Bucket, look at
`gitops/addons/charts/kro/resource-groups/manifests/rg-s3-bucket.yaml`.** That
RGD (`s3bucket.kro.run`, kind `S3Bucket`) is the established pattern: it creates
its own `IAMRoleSelector` for `group: s3.services.k8s.aws` pointing at
`<resourcePrefix>-cluster-mgmt-s3`, then the `Bucket` with the region annotation.
Reuse it rather than hand-rolling a Bucket plus selector, **but only for a bucket
you know is new**. Its schema (`rg-s3-bucket.yaml` lines 11-18) takes only
`name`, `region`, `accountId`, `resourcePrefix` and `awsTags`: it exposes neither
a retention setting (the `deletion-policy: retain` annotation is commented out,
lines 51-55) nor `publicAccessBlock`. So it cannot apply the guards of section 5
to an existing bucket; for that case, write a Bucket, with its own
IAMRoleSelector (section 3), that sets them.

### 5. Adopting an existing bucket may strip it

Scoped to S3, and read from the upstream s3-controller `main` branch, not from
the controller version the capability runs. Once a bucket is adopted, the ACK
runtime calls ReadOne and moves to update. The S3 controller's
`pkg/resource/bucket/hook.go` then resets, for every setting the chart leaves
nil, the bucket's live config to the empty default (`customPreCompare`) and
applies that. Among the calls it makes are `DeleteBucketLifecycle`,
`DeleteBucketPolicy`, `DeleteBucketTagging`, `DeleteBucketCors`,
`DeleteBucketEncryption`, `DeletePublicAccessBlock`,
`DeleteBucketOwnershipControls`, `DeleteBucketReplication` and
`DeleteBucketWebsite`. Notification, analytics, metrics, inventory,
intelligent-tiering, logging, request-payment, accelerate and versioning config
are reset to their defaults the same way. The list is not exhaustive: until the
managed version is checked, treat any Bucket spec field you leave unset as "may
be emptied on the live bucket".

Adoption is opt-in. The ACK runtime takes over an existing bucket only when the
Bucket carries a `services.k8s.aws/adoption-policy` annotation and the
controller runs with the `ResourceAdoption` feature gate on (on by default
upstream; not visible for the managed capability). Without the annotation (or
with the gate off), the
runtime's ownership check (the CR holds no ACK finalizer) sets `ACK.Terminal`
with the message "Resource already exists" (reason: not managed by ACK) and
skips the update: the bucket is neither adopted nor overwritten. Upstream ACK
offers two policies, and they behave differently for a runbook that means to
reuse a bucket:

- `adopt` requires the bucket name in `services.k8s.aws/adoption-fields`
  (for example `{"name": "<bucket>"}`; without it the CR goes `ACK.Terminal`).
  If the bucket does not exist yet, the controller does not create it: the CR
  stays Recoverable (`AdoptedResourceNotFound`) and waits. Once found, the
  controller writes the observed bucket into the CR spec instead of applying
  the declared one.
- `adopt-or-create` creates the bucket when it is absent. When it exists, the
  controller marks it managed and then reconciles the declared spec against
  it, which is the reset described above.

`rg-s3-bucket.yaml` hard-codes `adopt-or-create` on its Bucket (line 64), so
for that legacy RGD adoption happens only that way: a re-install through it
that derives the same name takes over the previous environment's bucket and its
data. Treat the field reset as a **risk** until the managed controller version
is checked: if that version behaves like upstream `main`, an existing bucket
adopted this way loses its policy, lifecycle, tags, CORS, encryption, public
access block, ownership controls, replication and website config, among
others. Do not count on those fields being preserved. Set the fields you care
about, and force `deletion-policy: retain` when a name is supplied explicitly.

**Set `publicAccessBlock` explicitly on any adopted bucket, with the flags you
want `true`.** A `publicAccessBlock` with all four flags `false` protects
nothing: the controller writes an all-false block, which leaves the bucket as
open as having no block.

The same opt-in applies beyond S3: `rg-eks.yaml` records a Capability that went
Terminal with the same "Resource already exists" until
`services.k8s.aws/adoption-policy: adopt-or-create` was set. Never assume an ACK
resource takes over an existing AWS resource by name alone.

### 6. `kubectl scale` on an addon does not hold, and prune will not clean up after you

`gitops/addons/registry/_defaults.yaml` sets `selfHeal: true`, and Deployments
render `replicas` from values, so Argo CD sees `replicas: 0` as drift and restores
it within seconds. Any runbook step that says "scale the Deployment to 0 first" is
wrong here. The one exception is kyverno, which pins `selfHeal: false` in its own
entry (`gitops/addons/registry/security.yaml`). external-secrets
(`gitops/addons/registry/core.yaml`) and kubevela
(`gitops/addons/registry/platform.yaml`) set `selfHeal: true` explicitly, and the
comment in `_defaults.yaml` names only kyverno.

That file also sets `syncPolicyAppSet.preserveResourcesOnDeletion: true`, so
removing the Application or its enable label does **not** delete the
Deployments. It also sets **`prune: false`**, so a normal sync will not delete
them either, and `.kiro/steering/cluster-lifecycle.md` states the rule plainly:
never flip `prune: true` on the cluster appsets to make a delete work. Use a
one-off `argocd app sync <app> --prune`, which prunes for that operation only
without changing the policy.

### 7. Sync waves order the apply, not readiness — but health checks do exist

A negative `argocd.argoproj.io/sync-wave` only guarantees the manifest is applied
earlier, not that the resource is Ready.

It does not follow that an unready managed resource goes unnoticed. On the hub,
health comes from the **managed Argo CD capability**, which ships built-in health
checks for ACK and kro resources that apply with no configuration
([Configure Argo CD settings](https://docs.aws.amazon.com/eks/latest/userguide/argocd-configure-settings.html),
"Built-in health checks for ACK and kro"). A resource that never provisions holds
its wave instead of letting the Application go green.

Observed on a PEEKS hub (Argo CD capability `3.5.4-eks-6`, kro capability
`0.10.0-eks-2`, no `argocd-cm` in the `argocd` namespace): an RGD that fails
validation (`GraphAccepted=False`, `InvalidResourceGraph`) and a kro instance in
`ERROR` (a child rejected by the API server) each turned their Application
**Degraded**; the valid RGD and instance were Healthy. A failing ACK child was not
tested.

Rules that follow:

- **Do not declare custom health checks for `kro.run` or `*.services.k8s.aws` for
  the hub.** The capability reads `resource.customizations.health.<group>_<kind>`
  from an `argocd-cm` ConfigMap in the `argocd` namespace, and a custom check for
  a type **overrides** the built-in for that type.
- **`gitops/addons/configs/argo-cd/values.yaml` does not reach the hub.** It is
  the values file of the self-managed `argo-cd` chart
  (`gitops/addons/registry/core.yaml`), and the hub runs with `argocd: false`;
  nothing in this repo creates `argocd-cm` on the hub. Its
  `resource.customizations` block (ACK, OAM, `awsblueprints.io`,
  `*.aws.upbound.io`, `*.aws.crossplane.io`) applies only where that chart is
  installed. It cannot be copied to the hub as is because it keys its checks
  with wildcards such as `*.services.k8s.aws/*` inside the nested
  `resource.customizations` key. Upstream Argo CD supports wildcards only in
  that nested key, since `*` is not valid in a ConfigMap key
  ([Resource Health](https://argo-cd.readthedocs.io/en/stable/operator-manual/health/)),
  and the capability does not list `resource.customizations` among its
  supported settings, only `resource.customizations.health.<group>_<kind>`. The
  ACK check sets `health.lua.useOpenLibs: true` but does not need it: it calls
  only `ipairs`, from the base library that Argo CD loads even with
  `useOpenLibs` off (`util/lua/lua.go`).
- **Other CRDs need a check only if Argo CD has no built-in for them.** A custom
  resource with no built-in or custom check is excluded from the Application's
  health, so it does not hold a wave. Upstream Argo CD (v3.1.0 and later) ships
  built-ins for `*.upbound.io` and `*.crossplane.io`, so Crossplane resources are
  most likely already assessed on the hub (not tested); KubeVela/OAM
  (`core.oam.dev`) has none. If a check is needed, add it to an `argocd-cm` in
  the `argocd` namespace on the hub (labelled `app.kubernetes.io/part-of:
  argocd`), one key per type in the `resource.customizations.health.<group>_<kind>`
  form, without `health.lua.useOpenLibs` (always disabled in the capability).
- By default Argo CD 3.x does not persist per-resource health in
  `Application.status.resources` (`controller.resource.health.persist`); read
  the Application's health, and confirm a managed resource with
  `kubectl -n <ns> describe <kind>`.

## Consumer-side copy

The platform-engineering-on-eks repo carries the same rules in
`.kiro/steering/ack-and-crossplane.md`, because its agents consume this platform
without editing it. Keep the two in step when the model changes here.
