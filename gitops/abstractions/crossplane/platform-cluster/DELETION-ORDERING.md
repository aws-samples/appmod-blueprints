# PlatformCluster Deletion Ordering

## Known Issue: EIP Stuck on Deletion (NAT Gateway Dependency)

When a PlatformCluster composite is deleted, Crossplane fires delete on all composed resources **in parallel**. This causes a race condition between the NAT Gateway and its associated EIP:

1. Crossplane deletes NATGateway and EIP simultaneously
2. EIP deletion calls `DisassociateAddress` → fails because NAT Gateway still holds the association
3. AWS returns `AuthFailure` (misleading — actually means "operation not valid while NAT Gateway exists")
4. NAT Gateway MR may disappear from the cluster (upjet async delete removes finalizer after initiating delete) while the AWS resource is still being deleted
5. EIP retries indefinitely until the NAT Gateway is fully gone in AWS

### Root Cause

Crossplane compositions do not support delete ordering. Unlike Terraform's dependency graph, all composed resources are deleted concurrently via Kubernetes garbage collection (`foregroundDeletion`). The upjet-based providers use async deletion — they remove the managed resource finalizer after **initiating** the cloud delete, not after **confirming** the resource is gone.

### Impact

- EIP gets stuck in `CannotDeleteExternalResource` state for 2-5 minutes (until NAT Gateway finishes deleting in AWS)
- If the provider loses credentials during this window (e.g., PodIdentityAssociation deleted), the EIP becomes permanently stuck
- In worst case, the NATGateway MR is removed from the cluster while the AWS NAT Gateway persists → orphaned cloud resource

### Fix: Usage Resource for Deletion Ordering

Add a `Usage` resource to the composition that declares "NATGateway uses EIP", blocking EIP deletion until the NAT Gateway is gone:

```yaml
- name: natgw-uses-eip
  base:
    apiVersion: protection.crossplane.io/v1beta1
    kind: ClusterUsage
    spec:
      replayDeletion: true
      of:
        apiVersion: ec2.aws.upbound.io/v1beta1
        kind: EIP
        resourceSelector:
          matchControllerRef: true
      by:
        apiVersion: ec2.aws.upbound.io/v1beta1
        kind: NATGateway
        resourceSelector:
          matchControllerRef: true
```

With `replayDeletion: true`, once the NATGateway is deleted, the Usage is removed and Crossplane replays the EIP deletion — avoiding the garbage collector backoff delay.

The bases use `ClusterUsage`, not `Usage`. On Crossplane v2 `Usage` is namespaced, while `XPlatformCluster` and every managed resource it composes are cluster-scoped, so a `Usage` base fails every compose with `an empty namespace may not be set when a resource name is provided`.

### One-time recovery for an XR that already failed with `Usage`

An `XPlatformCluster` composed while the bases were still `Usage` keeps those entries in `spec.resourceRefs` (Crossplane records the refs before it applies them), so it keeps failing after the composition switches to `ClusterUsage`. Neither path below replaces the XR on its own:

- **Hub (kind-crossplane bootstrap cluster).** A retry of `task install` reuses the existing `<hub>-bootstrap` kind cluster (`kind:create` skips when it exists) and `crossplane:claims` reapplies the same `PlatformCluster` claim, so the stuck XR is kept, and the install waits on a hub cluster that is never created.
- **Spoke.** The `PlatformCluster` claim lives on the Crossplane hub and Argo CD only reapplies it, so the XR is kept as well.

Do not delete the kind cluster or the claim to get a fresh XR: composed resources that were already created in AWS (VPC, subnets, gateways) would be orphaned.

Recover once, with the same commands in both cases and only the kubeconfig and the claim name changing. Run them after the `ClusterUsage` composition is applied, otherwise the old composition adds the `Usage` refs back.

1. Point `kubectl` at the cluster that holds the claim, from the directory you run `task install` from:
   - hub: the kind bootstrap cluster, `export KUBECONFIG=$PWD/private/kubeconfig`, and `CLAIM` is `hub.clusterName` from `config.yaml`;
   - spoke: the Crossplane hub, `export KUBECONFIG=$PWD/private/hub-kubeconfig`, and `CLAIM` is the spoke's `clusterName`.
2. Hub only: apply the fixed composition to the kind cluster (a spoke's hub gets it through Argo CD):

   ```bash
   helm template hub-cluster gitops/abstractions/crossplane/platform-cluster \
     --show-only templates/composition.yaml | kubectl apply -f -
   ```

3. Drop the stale `Usage` entries from the XR behind the claim:

   ```bash
   CLAIM=<cluster-name>
   XR=$(kubectl -n crossplane-system get platformcluster "$CLAIM" -o jsonpath='{.spec.resourceRef.name}')
   kubectl get xplatformcluster "$XR" -o json \
     | jq '{spec:{resourceRefs:(.spec.resourceRefs|map(select(.kind!="Usage")))}}' > "${TMPDIR:-/tmp}/refs.json"
   kubectl patch xplatformcluster "$XR" --type merge --patch-file "${TMPDIR:-/tmp}/refs.json"
   rm -f "${TMPDIR:-/tmp}/refs.json"
   ```

4. Check that the XR composes: `kubectl get xplatformcluster "$XR"` shows `SYNCED True`, and `kubectl get clusterusages.protection.crossplane.io -l crossplane.io/composite="$XR"` lists the six usages of the table below. Then, for the hub, re-run `task install`.

Fresh installs need none of this.

### Implemented Usage Resources

All added to `templates/composition.yaml`:

| Name | Protected (of) | Used By (by) | Reason |
|---|---|---|---|
| `natgw-uses-eip` | EIP | NATGateway | Cannot disassociate EIP while NAT GW exists |
| `route-uses-igw` | InternetGateway | Route | Cannot detach IGW while routes reference it |
| `route-uses-natgw` | NATGateway | Route | Cannot delete NAT GW while private route references it |
| `rta-uses-rt` | RouteTable | RouteTableAssociation | Cannot delete RT with active associations |
| `cluster-uses-subnets` | Subnet | EKS Cluster | Cluster ENIs hold subnet references |
| `cluster-uses-vpc` | VPC | EKS Cluster | Cannot delete VPC with attached cluster |

### Deletion Order (enforced by Usages)

```
RouteTableAssociations → RouteTables
Routes → InternetGateway
Routes → NATGateway → EIP
EKS Cluster → Subnets → VPC
EKS Cluster → VPC
```

### Workaround (Without Usage)

If Usage resources are not available (requires Crossplane 1.14+), the EIP will eventually self-heal once the NAT Gateway finishes deleting in AWS (~2-5 minutes). Ensure the Crossplane EC2 provider retains its credentials (PodIdentityAssociation) throughout the entire deletion process.

## References

- [Crossplane Deletion Pitfalls](https://www.cecg.io/blog/crossplane-deletion-management) — Comprehensive guide on deletion policies and Usage resources
- [Composition Dependency and Ordered Creation (Issue #2072)](https://github.com/crossplane/crossplane/issues/2072) — Original issue requesting dependency ordering
- [Dependencies handling on composite deletion (Issue #2212)](https://github.com/crossplane/crossplane/issues/2212) — Multi-provider deletion ordering
- [Introduce Usage type for ordered deletion (Issue #3393)](https://github.com/crossplane/crossplane/issues/3393) — Usage resource design
- [Crossplane Usage Docs](https://docs.crossplane.io/latest/managed-resources/usages/) — Official Usage API reference
