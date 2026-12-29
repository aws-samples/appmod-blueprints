# Architecture overview

[`index.html`](index.html) is a single-file, offline page that explains how this repository builds and runs its platform. Download it and open it in a browser; GitHub does not render HTML in place.

It covers:

- **Runtime map**: `task install`, the temporary kind cluster (ACK + kro), the hub EKS cluster with Argo CD, kro and ACK as EKS managed capabilities, the spoke clusters, and the platform addons.
- **Install chain**: the steps from `task install` to a hub that manages itself through GitOps.
- **GitOps fan-out**: addon registry and environment overlays, the `fleet-secret` chart, `enable_*` cluster-secret labels, and one ApplicationSet per addon.
- **Agent platform**: where the [Open Agentic Platform](https://github.com/awslabs/open-agentic-platform) plugs in.

The page follows the default `kind-kro-ack` cluster provider and is simplified: identity, ingress and observability wiring are not drawn.

## Files

| File | Purpose |
| --- | --- |
| `architecture.archify.md` | Source of the page (Archify explainer format). Edit this file. |
| `runtime-map.architecture.json`, `install-chain.sequence.json`, `gitops-fanout.workflow.json` | Diagram specs referenced by the source. They set `feedback_links: false` so the embedded viewers carry no tool feedback menu. |
| `index.html` | Generated page. Do not edit by hand. |

## Regenerate

The page is generated with [Archify](https://github.com/tt-a1i/archify) 3.3.5 and Node.js 18 or later. Other Archify versions also work, but the output then differs from the committed file, because the page records the tool version.

Get Archify 3.3.5. The tool lives in the `archify/` folder of its repository and needs no `npm install`:

```bash
git clone --depth 1 --branch v3.3.5 https://github.com/tt-a1i/archify /tmp/archify
```

After you change the source, run from this directory:

```bash
node /tmp/archify/archify/bin/archify.mjs finalize explainer architecture.archify.md index.html --quality showcase --json
```

`finalize` validates the source, writes `index.html` and checks it. It also writes `index.delivery.json` and `index.finalize*.json` receipts next to it; they contain local paths and are ignored by `.gitignore`.

Update the source when any of these change: `Taskfile.yaml`, `cluster-providers/kind-kro-ack/`, the kro graphs in `gitops/addons/charts/kro/resource-groups/`, `gitops/bootstrap/`, `gitops/addons/registry/`, `gitops/overlays/` or `platform-charts/fleet-secret/`.

## Third-party content

`index.html` is a generated, self-contained file. Besides this repository's content, it embeds:

- the [Archify](https://github.com/tt-a1i/archify) viewer runtime, licensed under the Apache License 2.0;
- the [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono) font, licensed under the SIL Open Font License 1.1.

Their full license and notice texts are embedded in the page (`archify-software-notices`). The page footer links to Archify as attribution.
