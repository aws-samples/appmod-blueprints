# CI/CD Pipeline Kro Resource Graph Definition

This directory contains a Kro ResourceGraphDefinition (RGD) that creates a complete CI/CD pipeline infrastructure from a single custom resource.

## Overview

The `CICDPipeline` custom resource declares **39 resources**, providing a complete CI/CD pipeline with:
- ECR repositories for container images
- IAM roles and policies for secure access
- Kubernetes RBAC and service accounts
- Argo Workflows for CI/CD operations
- Argo Events for GitLab webhook integration
- Docker registry secrets with automatic refresh

## Quick Start

### 1. Check the definition on the hub

```bash
kubectl get resourcegraphdefinition cicdpipeline.kro.run
```

### 2. Create a pipeline for an application

In Backstage, open **Create → Deploy CI/CD Pipeline (GitOps)** and enter the name of
an existing application source repository, for example `java`. Backstage publishes
the pipeline manifests to `java-cicd`. Argo CD syncs the `CICDPipeline` into
`team-java`, and kro creates its resources there, including the Argo Events
`EventBus`. See the [Backstage template](../../../../../../../platform/backstage/templates/cicd-pipeline/template-cicd-pipeline.yaml).

Application repositories created before kro managed the EventBus also hold
`manifests/bus.yaml`. kro adopts that EventBus without replacing it. Delete the file
once the command below prints `CICDPipeline`; Argo CD then leaves the EventBus in
place. Deleting it earlier stops the webhooks: the EventBus stays in Terminating
without pods, and restoring the file does not help. If the file was edited, delete it
once kro has adopted the EventBus, or Argo CD and kro keep overwriting each other's
values.

```bash
kubectl get eventbus default -n team-java -o jsonpath='{.metadata.ownerReferences[*].kind}'
```

To recover an EventBus stuck in Terminating, delete the EventSource and the Sensor
that hold it. kro then creates all three again, which takes a few minutes.

```bash
kubectl delete eventsource/java-cicd-gitlab-eventsource sensor/java-cicd-gitlab-sensor -n team-java
```

### 3. Verify Resources

```bash
# Check the CICDPipeline status
kubectl get cicdpipeline java-cicd-pipeline -n team-java

# Inspect the initial build and event resources
kubectl get workflows,eventbus,eventsource,sensor -n team-java
```

## Resources Created

In the names below, `{name}` is `spec.name` (for example, `java-cicd`),
`{application}` is `spec.application.name` (`java`), and `{resourcePrefix}`
is the hub's `spec.aws.resourcePrefix` on the pipeline instance.

### AWS Resources (via ACK Controllers)

#### ECR Repositories (2)
- **Main Repository**: `{name}-main-repo` - Stores application container images
- **Cache Repository**: `{name}-cache-repo` - Stores build cache layers

```bash
kubectl get repository -n {namespace}
```

#### IAM Resources (2)
- **ECR Policy**: `{resourcePrefix}-{application}-ecr-policy` - Permissions for ECR access
- **IAM Role**: `{resourcePrefix}-{application}-role` - Role with EKS pod identity trust policy

```bash
kubectl get policy.iam.services.k8s.aws,role.iam.services.k8s.aws -n {namespace}
```

#### EKS Pod Identity (1)
- **Pod Identity Association**: `{name}-pod-association` - Links service account to IAM role

```bash
kubectl get podidentityassociation -n {namespace}
```

#### ACK role selectors and spoke access (5)

Three `IAMRoleSelector` resources select credentials for the IAM, ECR and EKS
controllers. Two EKS `AccessEntry` resources grant the pipeline role access to
the dev and prod clusters.

### Kubernetes Native Resources

#### Core Resources (6)
- **ServiceAccount**: `{name}-sa` - Service account with IAM role binding
- **RBAC Role**: `{name}-role` - Kubernetes permissions for CI/CD operations
- **RoleBinding**: `{name}-rolebinding` - Binds role to service account
- **ConfigMap**: `{name}-config` - Configuration data for workflows
- **ConfigMap**: `{name}-cache-dockerfile` - Dockerfile for cache warmup
- **Secret**: `{name}-docker-config` - Docker registry credentials

```bash
kubectl get all,secrets,configmaps,roles,rolebindings,serviceaccounts -n {namespace}
```

#### Cluster RBAC (2)

The `{name}-argocd-access` ClusterRole and ClusterRoleBinding let the pipeline
service account read the dev cluster's fleet Secret.

#### External Secrets (3)

The `gitlab-credentials` ExternalSecret supplies GitLab credentials. A Password
generator and an ExternalSecret named `{name}-webhook-token` supply the webhook
shared secret.

#### Workload Resources (4)
- **CronJob**: `{name}-ecr-refresh` - Refreshes ECR credentials every 6 hours
- **Job**: `{name}-initial-ecr-setup` - Initial ECR credential setup
- **Service**: `{name}-webhook-service` - Exposes webhook endpoint
- **PodDisruptionBudget**: `eventbus-pdb` - Limits voluntary EventBus pod disruptions

### Argo Workflows & Events (13)

#### WorkflowTemplates (7)
- **Provisioning Workflow**: `{name}-provisioning-workflow` - Sets up infrastructure
- **Cache Warmup Workflow**: `{name}-cache-warmup-workflow` - Warms build cache
- **CI/CD Workflow**: `{name}-cicd-workflow` - Main build and deployment pipeline
- `{name}-dora-deployment-workflow` records deployment events.
- `{name}-dora-incident-workflow` records incident events.
- `{name}-dora-pull-request-workflow` records merge request events.
- `dora-setup-template` configures the DORA integration for the application.

```bash
kubectl get workflowtemplate -n {namespace}
```

#### Workflow Execution (3)
- **Setup Workflow**: `{name}-setup-workflow` - Executes initial provisioning
- `{name}-initial-build-workflow` runs the first application build.
- `{name}-dora-setup-workflow` runs the DORA setup template.

```bash
kubectl get workflow -n {namespace}
```

#### Argo Events (3)
- **EventBus**: `default` - JetStream bus between the EventSource and the Sensor, one per namespace
- **EventSource**: `{name}-gitlab-eventsource` - Listens for GitLab webhooks
- **Sensor**: `{name}-gitlab-sensor` - Triggers workflows on events

```bash
kubectl get eventbus,eventsource,sensor -n {namespace}
```

### Networking (1)
- **Ingress**: `{name}-webhook-ingress` - External access to webhook endpoint

```bash
kubectl get ingress -n {namespace}
```

## CICDPipeline Schema

The RGD declares the required inputs and defaults in `spec.schema.spec`. The
Backstage template fills in the hub hostname, AWS account, cluster names and
application paths when it scaffolds the pipeline. See the [RGD](cicd-pipeline.yaml)
and the [instance manifest template](../../../../../../../platform/backstage/templates/cicd-pipeline/skeleton/manifests/kro-cicd-pipeline.yaml).

## Status Information

The CICDPipeline provides status information about created resources:

```bash
kubectl get cicdpipeline java-cicd-pipeline -n team-java -o yaml
```

**Status Fields:**
- `ecrMainRepositoryURI`: URI of the main ECR repository
- `ecrCacheRepositoryURI`: URI of the cache ECR repository
- `iamRoleARN`: ARN of the created IAM role
- `serviceAccountName`: Name of the created service account
- `state`: Overall state (ACTIVE/ERROR)

## Validating changes

From the repository root, run the pipeline regression tests with Python, pytest,
PyYAML, Git and jq installed. The YAML-based tests skip when PyYAML is missing.
The skip summary gives the reason.

```bash
python3 -m pytest -q -rs workshop/scripts/tests/test_cicd_*.py
```

With kubectl pointed at a hub where kro is installed, you can also check whether
the Kubernetes API accepts the RGD with a server-side dry run.

```bash
kubectl apply --dry-run=server -f gitops/addons/charts/kro/resource-groups/manifests/cicd-pipeline/cicd-pipeline.yaml
```

## Monitoring Resources

### Check Overall Status
```bash
# View CICDPipeline status
kubectl get cicdpipeline -A

# Check specific instance
kubectl describe cicdpipeline java-cicd-pipeline -n team-java
```

### Monitor AWS Resources
```bash
# ECR repositories
kubectl get repository -A

# IAM resources
kubectl get policy.iam.services.k8s.aws,role.iam.services.k8s.aws -A

# Pod Identity associations
kubectl get podidentityassociation -A
```

### Monitor Kubernetes Resources
```bash
# All resources in pipeline namespace
kubectl get all -n team-java

# Secrets and configs
kubectl get secrets,configmaps -n team-java

# RBAC resources
kubectl get roles,rolebindings,serviceaccounts -n team-java
```

### Monitor Workflows
```bash
# Workflow templates
kubectl get workflowtemplate -n team-java

# Running workflows
kubectl get workflow -n team-java

# Workflow logs
kubectl logs -n team-java -l workflows.argoproj.io/workflow=java-cicd-initial-build-workflow
```

### Monitor Events
```bash
# Argo Events resources
kubectl get eventsource,sensor -n team-java

# Event logs
kubectl logs -n team-java -l eventsource-name=java-cicd-gitlab-eventsource
```

## Troubleshooting

### Common Issues

#### 1. CICDPipeline in ERROR State
```bash
# Check status and conditions
kubectl describe cicdpipeline java-cicd-pipeline -n team-java

# Inspect readiness and dependency errors reported on the graph definition
kubectl describe resourcegraphdefinition cicdpipeline.kro.run
```

#### 2. AWS Resources Not Created
```bash
# Read the ACK conditions and events on the Java pipeline's ECR and IAM resources
kubectl describe repository.ecr.services.k8s.aws java-cicd-main-repo -n team-java
prefix=$(kubectl get cicdpipeline java-cicd-pipeline -n team-java -o jsonpath='{.spec.aws.resourcePrefix}')
kubectl describe policy.iam.services.k8s.aws "${prefix}-java-ecr-policy" -n team-java
kubectl describe role.iam.services.k8s.aws "${prefix}-java-role" -n team-java
```

#### 3. Workflow Failures
```bash
# Check workflow status
kubectl get workflow -n team-java

# View workflow logs
kubectl logs -n team-java -l workflows.argoproj.io/workflow=java-cicd-initial-build-workflow

# Check service account permissions
kubectl describe serviceaccount java-cicd-sa -n team-java
```

#### 4. ECR Authentication Issues
```bash
# Check docker config secret
kubectl get secret java-cicd-docker-config -n team-java

# Verify ECR credential refresh job
kubectl get cronjob java-cicd-ecr-refresh -n team-java
kubectl get jobs -n team-java
```

### Cleanup

To retire the Java pipeline, remove `manifests/kro-cicd-pipeline.yaml` from the
`java-cicd` GitOps repository, along with `manifests/bus.yaml` if the repository
still has one, and sync the change. Argo CD prunes the instance
and kro deletes its resources, including both ECR repositories and their images.
Running pods keep running. Workloads managed by `java-dev-cd` and `java-prod-cd`
will fail future pulls of an image deleted from the main repository. If those
workloads must keep running, copy the images and update their deployment
references before retiring the pipeline. Check the instance after the sync.

```bash
kubectl get cicdpipeline -n team-java
```

## Architecture

The CICDPipeline RGD creates a complete CI/CD infrastructure that follows these patterns:

1. **Infrastructure First**: AWS resources (ECR, IAM) are created first
2. **Kubernetes Integration**: Service accounts and RBAC are configured with AWS IAM
3. **Workflow Orchestration**: Argo Workflows handle CI/CD operations
4. **Event-Driven**: GitLab webhooks trigger automated builds
5. **Security**: Least-privilege access with Pod Identity and RBAC
6. **Automation**: Credential refresh and cache management

This design provides a production-ready CI/CD pipeline that scales with your applications while maintaining security and operational best practices.