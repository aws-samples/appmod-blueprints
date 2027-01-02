# Platform Documentation

The platform is bootstrapped through the root `Taskfile.yaml`, which delegates to a pluggable
**cluster provider** (`kind-crossplane`, `kind-kro-ack`, `terraform`, or `byoc`) selected via
`clusterProvider` in `config.local.yaml`. After the hub cluster is created and `root-appset.yaml`
is applied, ArgoCD takes over and the platform is fully self-managing via GitOps.

> The previous CNOE-style install flow (`platform/infra/terraform/setup-environments.sh`) has been
> removed. Use `task install` / `task status` / `task destroy` instead.

## Getting started

- [Root README](../../README.md) — quick start, workshop bootstrap, and platform URLs/credentials
- [Cluster Providers](../../cluster-providers/README.md) — the provider model, the provider contract, and how to add a provider
- [GitOps Platform](../../gitops/README.md) — ArgoCD ApplicationSets, addon registry, overlays, and fleet management

## Architecture and operations

- [GitOps Bridge Architecture](gitops-bridge-architecture.md) — how cluster metadata and addon enablement flow into cluster secrets
- [Spoke Cluster Lifecycle](cluster-lifecycle.md) — creating, enabling, and safely deleting spoke clusters
- [Hub Networking](HUB_NETWORKING.md)
- [Restrict the platform ALB by source IP](alb-ip-allowlist.md) — optional `inboundCidrs` allowlist on the shared `platform` ALB (all hub UIs); it must include the NAT egress IPs of the hub and of OAP spokes, or SSO breaks ([pitfall 1](alb-ip-allowlist.md#1-include-the-nat-egress-ips-of-the-hub-and-of-oap-spokes))
- [ACK Pod Identity Design](ack-pod-identity-design.md)
- [ACK or Crossplane backend per cluster provider](ack-crossplane-backend-design.md) — design proposal: which provider gets ACK or Crossplane (ACK where the provider has the ACK controllers, `kind-kro-ack` today; Crossplane elsewhere and for the real ACK gaps)
- [Multi-Cluster Auth](MULTI_CLUSTER_AUTH.md) — and the [Consumer Guide](MULTI_CLUSTER_AUTH_CONSUMER_GUIDE.md)
- [EKS Capabilities: ArgoCD Setup](../EKS-Capabilities-ArgoCD-Setup.md) and [KRO/ACK Setup](../EKS-Capabilities-KRO-ACK-Setup.md)

## Troubleshooting

- [Troubleshooting guide](../Troubleshoot.md)
