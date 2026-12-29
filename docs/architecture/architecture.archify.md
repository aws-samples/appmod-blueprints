# How does appmod-blueprints build and run its platform? {#appmod-architecture}

One command, `task install`, builds a **hub EKS cluster**. The hub then reconciles this repository's `gitops/` tree with Argo CD and can then create **spoke clusters** through kro and ACK, once they are declared in Git.

- A temporary kind cluster runs ACK and kro, which create the hub EKS cluster, its VPC and its IAM roles.
- Argo CD, kro and ACK then run on the hub as EKS managed capabilities, so the kind cluster can be removed.
- A fleet secret turns each cluster's enabled-addon list into `enable_*` labels, and ApplicationSets deploy only the matching addons.
- The agent platform comes from a separate repository that plugs into the same registry and labels.

@answer scope="appmod-blueprints main · default provider kind-kro-ack · hub and spokes on Amazon EKS"
@meta locale=en
@meta feedback_links=false
@source taskfile title="Taskfile.yaml (install entry point)" url=https://github.com/aws-samples/appmod-blueprints/blob/main/Taskfile.yaml
@source kroack title="cluster-providers/kind-kro-ack" url=https://github.com/aws-samples/appmod-blueprints/tree/main/cluster-providers/kind-kro-ack
@source rgeks title="rg-eks.yaml (EksCluster ResourceGraphDefinition)" url=https://github.com/aws-samples/appmod-blueprints/blob/main/gitops/addons/charts/kro/resource-groups/manifests/eks/rg-eks.yaml
@source bootstrap title="gitops/bootstrap" url=https://github.com/aws-samples/appmod-blueprints/tree/main/gitops/bootstrap
@source registry title="gitops/addons/registry" url=https://github.com/aws-samples/appmod-blueprints/tree/main/gitops/addons/registry
@source fleetsecret title="platform-charts/fleet-secret" url=https://github.com/aws-samples/appmod-blueprints/tree/main/platform-charts/fleet-secret
@source oap title="Open Agentic Platform" url=https://github.com/awslabs/open-agentic-platform

## What runs where? {#runtime-map}

@diagram architecture id=runtime-map-d source=runtime-map.architecture.json title="Hub and spokes at runtime"

@steps id=runtime-steps
| s-run-operator | Operator: task install | `task install` reads `clusterProvider` from `config.local.yaml` (default `kind-kro-ack`) and runs that provider's install. | runtime-map-d | operator |
| s-run-kind | kind bootstrap (temporary) | A local cluster runs the ACK controllers (IAM, EKS, EC2, Secrets Manager) and kro, with the VPC and EKS ResourceGraphDefinitions that create the hub. | runtime-map-d | kind |
| s-run-hub | Hub EKS: Argo CD, kro, ACK, ESO | The EksCluster graph adds Argo CD, kro and ACK as EKS managed capabilities; this provider always enables the Argo CD capability. External Secrets Operator is installed with Helm. | runtime-map-d | hub |
| s-run-spokedev | Spoke EKS: dev | No spoke exists after `task install`. To declare one, add two files under `gitops/fleet/spoke-values/tenants/<tenant>/kro-clusters/`: a trigger `clusters/<name>.json` containing `{"clusterName": "<name>"}`, and a `<name>:` entry under `clusters:` in `values.yaml`. The `clusters-kro` ApplicationSet makes one Application per trigger file, and the `kro-clusters` chart creates the spoke from that entry with the same kro graphs. A `values.yaml` entry without its trigger file creates nothing. A `gitops/fleet/members/<name>/values.yaml` entry then registers the spoke for addons; see `docs/install/quick-existing-fleet.md`. | runtime-map-d | spokedev |
| s-run-apps | Platform addons | Keycloak, Backstage, Kargo, Argo Workflows, Grafana and others, chosen per environment and cluster. | runtime-map-d | apps |

## How does the install chain run? {#install-chain}

@diagram sequence id=install-chain-d source=install-chain.sequence.json title="From task install to a self-managing hub"

@steps id=install-steps
| s-ins-kind | kind | The provider installs ACK and kro on kind and applies `rg-vpc`, `rg-eks` and `rg-eks-vpc`, then a hub claim (`EksCluster` or `EksclusterWithVpc`). | install-chain-d | kind |
| s-ins-hub | Hub EKS | Once the cluster is ACTIVE, `hub:seed` installs External Secrets Operator, writes a seed Argo CD cluster secret labelled `fleet_member: control-plane` and applies `root-appset.yaml`. | install-chain-d | hub |
| s-ins-git | Git repo | The `bootstrap` ApplicationSet syncs `gitops/bootstrap` to the hub, which takes over its own addons and any declared spokes. | install-chain-d | git |
| s-ins-handover | kind | The hub keeps running without kind, and `task destroy-kind` deletes it. Its own VPC, EKS and IAM resources are then no longer reconciled; see `hub:pivot`. | install-chain-d | kind |

## How does GitOps decide what lands on each cluster? {#gitops-fanout}

@diagram workflow id=gitops-fanout-d source=gitops-fanout.workflow.json title="Registry and overlays to running addons"

@steps id=gitops-steps
| s-git-registry | Addon registry | `gitops/addons/registry/*.yaml` lists addons by domain: core, gitops, observability, platform, security, ml. `_defaults.yaml` holds shared settings. | gitops-fanout-d | registry |
| s-git-overlay | Environment overlay | `gitops/overlays/environments/{control-plane,dev,prod}/enabled-addons.yaml` switches each addon on or off. Values apply in order: tenant, then environment `enabled-addons.yaml`, then a per-cluster `addon-overrides.yaml`; the last one wins. | gitops-fanout-d | overlay |
| s-git-fleet | fleet-secret chart | `platform-charts/fleet-secret` renders each member's Argo CD cluster secret with an `enable_<addon>` label per enabled addon. | gitops-fanout-d | fleet |
| s-git-appset | ApplicationSets | `bootstrap/addons.yaml` renders the appset chart over the registry: one ApplicationSet per addon, each selecting clusters by its label. | gitops-fanout-d | appset |

@callout level=note title="Where revisions come from"
Repository URLs and revisions reach each cluster as cluster-secret annotations (`addonsRepoURL`, `fleetRepoURL` and their revision and basepath). Change them in the cluster config, not on the live secret.

## Where does the agent platform fit? {#agent-layer}

The agent platform lives in the [Open Agentic Platform](https://github.com/awslabs/open-agentic-platform) repository, not here. It installs with its own task and reuses this repository's registry, fleet secret and labels.

- The optional `agenticRepo` block in `config.yaml` adds `addons_repo_url` and `addons_repo_revision` annotations to the hub cluster secret.
- Under `task install` this only stamps the annotations; it does not install the agent platform.
- The fleet-secret chart copies those annotations to spokes, so agent addons can fan out to them.

## What did this page read? {#scope}

| Path | What it shows |
| --- | --- |
| `Taskfile.yaml`, `config.yaml` | Provider selection and the install entry point |
| `cluster-providers/kind-kro-ack/` | kind bootstrap, ACK and kro install, hub claim and seed |
| `gitops/addons/charts/kro/resource-groups/manifests/eks/` | VPC and EKS graphs, managed capabilities |
| `gitops/bootstrap/` | root-appset, addons, fleet secrets, kro clusters |
| `gitops/addons/registry/`, `gitops/overlays/` | Addon catalog and per-environment switches |
| `platform-charts/fleet-secret/` | Cluster secret labels and annotations |

@callout level=warning title="Simplified"
This page follows the default `kind-kro-ack` provider. The `kind-crossplane`, `terraform` and `byoc` providers reach the same GitOps handover by other routes. Identity bootstrap (`hub:create-mgmt-roles`, Keycloak), ingress and observability wiring are not drawn.
