# Renovate Setup for Helm Chart Version Management

This repository is configured with Renovate to automatically monitor and update Helm chart versions in ArgoCD Application files and values.yaml files.

## Configuration

The Renovate configuration is defined in `renovate.json` and includes:

- **Base Branch**: `main` (`baseBranchPatterns` in `renovate.json`, and `RENOVATE_BASE_BRANCHES` in the workflow)
- **Schedule**: Runs every Monday at 6:00 AM UTC
- **Monitoring**: Tracks Helm charts in ArgoCD Application files and values.yaml files, and the ACK controller chart versions pinned in the cluster-provider Taskfiles
- **Grouping**: Groups all Helm chart updates into a single PR per run. The ACK controller charts are grouped separately, as `ack-controllers`

## Supported Chart Sources

- Bitnami charts (registry-1.docker.io/bitnamicharts)
- Standard Helm repositories (https://*.github.io/*)
- OCI registries (ghcr.io, public.ecr.aws)
- AWS EKS charts
- ArgoCD charts
- Prometheus community charts
- Grafana charts
- Cert-manager charts
- External Secrets charts
- Crossplane charts
- Backstage charts

## Setup Requirements

1. **GitHub Token**: Create a GitHub personal access token with repo permissions
2. **Repository Secret**: Add the token as `RENOVATE_TOKEN` in repository secrets
3. **Branch**: `main`, the base branch the config and the workflow both name

A failing scheduled run that reports `platform-unknown-error` from `initRepo` is Renovate
failing to authenticate to the repository, before any manager runs: no PR is opened and
nothing in `renovate.json` is at fault. Re-issue `RENOVATE_TOKEN`.

## File Patterns Monitored

- `applications/**/*.yaml` - ArgoCD Application files
- `gitops/**/*.yaml` - GitOps configuration files  
- `**/values.yaml` - Helm values files
- `addons.yaml` - addon registry (`chartName` + `chartRepository` + `defaultVersion`)
- `cluster-providers/*/Taskfile.yaml` - the `ACK_*_VERSION` controller chart pins

## ACK Controller Charts

The ACK controllers are installed from `oci://public.ecr.aws/aws-controllers-k8s/<controller>-chart`
at versions held in Taskfile variables (`ACK_IAM_VERSION`, `ACK_EKS_VERSION`,
`ACK_EC2_VERSION`, `ACK_SECRETSMANAGER_VERSION`), not in a chart manifest. Dependabot
cannot see those at all: it has no Helm or OCI-chart ecosystem and no regex manager, and
`.github/dependabot.yml` keeps its version updates at `open-pull-requests-limit: 0`
(Dependabot *security* updates still open PRs for the npm and Cargo manifests, which is a
separate mechanism). So each pin gets its own Renovate custom manager.

A controller version changes reconcile behaviour on the install path, so these bumps are
deliberately **not** auto-merged and **not** folded into the grouped chart PR.

`workshop/scripts/tests/test_renovate_ack_pins.py` fails if a pin in a Taskfile has no
manager, or if a manager names the wrong chart — add the controller to `renovate.json`
rather than to the test. Without that guard a newly pinned controller would simply never
be proposed for an update, with nothing reporting it.

## Auto-merge

Patch updates for stable charts (redis, postgresql, mysql, etc.) are configured for auto-merge to reduce manual overhead.

## Manual Trigger

The workflow can be manually triggered from the GitHub Actions tab with optional debug logging.