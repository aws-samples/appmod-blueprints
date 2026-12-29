# Platform Engineering on Amazon EKS

A comprehensive platform engineering solution that provides application modernization blueprints, GitOps patterns, and developer self-service capabilities on Amazon EKS.

This code is used in associated Workshop: https://catalog.workshops.aws/platform-engineering-on-eks/en-US

## Overview

This repository implements a complete platform engineering solution on Amazon EKS, enabling organizations to modernize applications and adopt cloud-native practices. It provides a production-ready platform with integrated developer portals, GitOps workflows, and progressive delivery capabilities.

This platform is extended with an agentic layer powered by the [Open Agentic Platform (OAP)](https://github.com/awslabs/open-agentic-platform), which adds AI agent management capabilities (such as the `aiops-agent`) on top of the EKS platform.

## Architecture

![Platform Engineering on EKS Architecture](docs/images/Peeks-Architecture.png)

## Clickable Interactive Demo

[![Platform Engineering Demo](docs/images/demo.gif)](https://app.storylane.io/share/219m06juq81g)

## Getting Started

The easiest way is to use CloudFormation to bootstrap the workshop architecture with an IDE to work from, pre-configured to interact with the platform.

There is more than one way to run this platform. Use this quick router to find your starting point:

```mermaid
flowchart LR
    S(["How do you want to run it?"]) --> W["Guided workshop"]
    S --> Q["Quick direct install"]
    S --> C["Custom direct install"]
    W --> WE["Join an AWS event"]
    W --> WS["Self-paced, in your account"]
    Q --> GQ["Quick install guide"]
    C --> GC["Custom install guide"]
    click WE "https://awsworkshop.io/eks/platform" "Workshop at an AWS event" _blank
    click WS "https://catalog.workshops.aws/platform-engineering-on-eks/en-US/00-start-workshop/02-self-paced" "Self-paced setup" _blank
    click GQ "docs/install/README.md#choose-your-path" "Quick install guide"
    click GC "docs/install/custom-install.md" "Custom install guide"
    classDef g fill:#e8f0fe,stroke:#4285f4,color:#111;
    class WE,WS,GQ,GC g;
```

**Go to:** [Join an AWS event](https://awsworkshop.io/eks/platform) ·
[Self-paced, in your account](https://catalog.workshops.aws/platform-engineering-on-eks/en-US/00-start-workshop/02-self-paced)
(or the CloudFormation steps [below](#for-us-west-2)) ·
[Quick install guide](docs/install/README.md#choose-your-path) ·
[Custom install guide](docs/install/custom-install.md)
*(GitHub does not render clicks inside Mermaid diagrams; use these links.)*

- **Guided workshop at an AWS event:** the event's facilitator gives you an access code and the AWS account is provided. Find upcoming public events on [AWS Events](https://aws.amazon.com/events/).
- **Guided workshop, self-paced:** follow the workshop's self-paced page, or the CloudFormation/CloudShell steps right below.
- **Install outside the workshop** (direct `kind-kro-ack`, into your own account): see the [install guide](docs/install/README.md).
- **Direct-install prerequisites, cost, deleting a spoke, documenting your deployment:** not path choices — see [Advanced operations](docs/install/README.md#advanced-operations).

Once you are logged into your AWS Console with the appropriate permissions, you can set up the environment to run the labs in your account. These instructions have been tested in the following AWS region and are not guaranteed to work in others without modification:

- `us-west-2`

The first step is to run the cluster deployment script with the provided CloudFormation template. The easiest way to do this is using AWS CloudShell in the account where you will be running the lab exercises. Open CloudShell with the link below or by following [this documentation](https://docs.aws.amazon.com/cloudshell/latest/userguide/getting-started.html#launch-region-shell):

[Click here to access CloudShell in US-WEST-2](https://console.aws.amazon.com/cloudshell/home?region=us-west-2#)

Once CloudShell has loaded, run the following commands:

### For us-west-2:
```bash
ASSET_URL=https://ws-assets-prod-iad-r-pdx-f3b3f9f1a7d6a3d0.s3.us-west-2.amazonaws.com/daa2a765-04db-4399-aaa7-fddc8d07e9e1/peeks-workshop-team-stack-self.json

curl $ASSET_URL --output peeks-workshop.json
grep '"WORKSHOP_GIT_BRANCH":' peeks-workshop.json # should print the latest release tag: https://github.com/aws-samples/appmod-blueprints/releases/latest

bucketName="peeks-workshop-$(uuidgen | tr -d - | tr '[:upper:]' '[:lower:]')"
aws s3api create-bucket \
    --bucket "$bucketName" \
    --region us-west-2 \
    --create-bucket-configuration LocationConstraint=us-west-2

aws cloudformation deploy --stack-name peeks-workshop \
    --template-file ./peeks-workshop.json \
    --parameter-overrides \
        ParticipantAssumedRoleArn=$(aws sts get-caller-identity --query Arn --output text) \
    --capabilities CAPABILITY_NAMED_IAM \
    --s3-bucket $bucketName \
    --disable-rollback
```

### For eu-central-1
```bash
ASSET_URL=https://ws-assets-prod-iad-r-fra-b129423e91500967.s3.eu-central-1.amazonaws.com/daa2a765-04db-4399-aaa7-fddc8d07e9e1/peeks-workshop-team-stack-self.json

curl $ASSET_URL --output peeks-workshop.json
grep '"WORKSHOP_GIT_BRANCH":' peeks-workshop.json # should print the latest release tag: https://github.com/aws-samples/appmod-blueprints/releases/latest

bucketName="peeks-workshop-$(uuidgen | tr -d - | tr '[:upper:]' '[:lower:]')"
aws s3api create-bucket \
    --bucket "$bucketName" \
    --region eu-central-1 \
    --create-bucket-configuration LocationConstraint=eu-central-1

aws cloudformation deploy --stack-name peeks-workshop \
    --template-file ./peeks-workshop.json \
    --parameter-overrides \
        ParticipantAssumedRoleArn=$(aws sts get-caller-identity --query Arn --output text) \
    --capabilities CAPABILITY_NAMED_IAM \
    --s3-bucket $bucketName \
    --disable-rollback
```

> If you want support for additional regions you can ask the workshop team for the correct asset URL for your region.

You will then see the following output as your CloudFormation template is being deployed:

```
Waiting for changeset to be created..
Waiting for stack create/update to complete
Successfully created/updated stack - peeks-workshop
```

The CloudFormation stack will take roughly 90 minutes to deploy, and once completed you can retrieve the URL and password for the Visual Code Server IDE with the following command:

```bash
# Get IDE URL
aws cloudformation describe-stacks --stack-name peeks-workshop \
    --query 'Stacks[0].Outputs[?OutputKey==`IdeUrl`].OutputValue' --output text

# Get IDE Password
aws cloudformation describe-stacks --stack-name peeks-workshop \
    --query 'Stacks[0].Outputs[?OutputKey==`IdePassword`].OutputValue' --output text
```

Which will provide an output similar to the following, which you can use to access the IDE in a web browser (we recommend opening a new tab):

Example:
```
https://<your-ide-domain>/ide/?folder=/home/ec2-user/environment
```

The IDE should already be configured with lots of tools and extensions, and you can start working on the exercises right away.

In addition, the code repositories that we will use in this workshop have been downloaded into the `~/environment/platform-on-eks-workshop/` folder, and the Python prerequisites have been installed.

You can check all the addons deployed using the command:

```bash
argocd-sync
```

The platform URLs and credentials are exported as environment variables in `~/.bashrc.d/platform.sh` on the IDE instance. Run `source ~/.bashrc.d/platform.sh` to reload them.

## GitOps Platform

The `gitops/` directory contains a complete GitOps-based addon management system using ArgoCD ApplicationSets, Helm charts, and Crossplane. See [gitops/README.md](gitops/README.md) for architecture, quick start, and operations guide.

For a visual walkthrough of the install chain, hub and spokes, and how addons reach each cluster, download and open [docs/architecture/index.html](docs/architecture/index.html) in a browser (source and regeneration steps in [docs/architecture/README.md](docs/architecture/README.md)).

## Regenerating config.local.yaml

When deployed via CloudFormation, `config.local.yaml` is generated automatically
during IDE bootstrap. If you need to (re)create it manually — for example on a
self-managed environment or to recover from a corrupted file — use the standalone
helper:

```bash
# Idempotent: skips if a valid config.local.yaml already exists
workshop/create-config.sh

# Force overwrite
FORCE=true workshop/create-config.sh

# Override the branch (e.g. when WORKSHOP_GIT_BRANCH points to a release tag)
REPO_REVISION=... workshop/create-config.sh
```

This is a standalone script (not a Taskfile task) because every task reads
`config.local.yaml` at parse time, so a task cannot create the file when it does
not yet exist. It auto-detects the AWS account, region, IAM Identity Center
instance/group, and admin role name, and writes an insecure-mode config
(`domain: ""`).

## APEX Skills

The `peeks` Kiro agent that ships in every participant IDE bundles a curated
subset of the [APEX skills](https://github.com/aws-samples/sample-apex-skills)
(Amazon-authored EKS agent skills) so they are available **by default** — no
manual install step.

### What's included

Vendored under `.kiro/skills/` alongside the PEEKS-authored skills
(`troubleshoot-kro`, `troubleshoot-platform`, `manage-addons`):

| APEX skill | Purpose |
| ---------- | ------- |
| `eks-recon` | Discover and inventory an existing EKS environment |
| `eks-platform-engineering` | Platform/IDP patterns on EKS |
| `eks-best-practices` | EKS best-practice guidance (Auto Mode, Karpenter, networking, cost…) |
| `eks-security` | EKS security review guidance |
| `eks-upgrade-check` | Pre-upgrade readiness checks |
| `eks-cost-intelligence` | Cost analysis and optimization |

The exact pinned version (tag + commit SHA) is recorded in
`.kiro/skills/APEX_VERSION`.

### How they reach the agent

The vendored corpus has **two** consumers, and only the first is built in this
repository:

1. **The in-cluster aiops agent** (the workshop's deployed agent).
   [`workshop/aiops-agent/skills-overlay/Dockerfile`](workshop/aiops-agent/skills-overlay/Dockerfile)
   layers `.kiro/skills` and `.kiro/steering` into `/payload` on top of the
   generic [`skills-mcp`](workshop/aiops-agent/src/skills-mcp) image, so the
   agent reaches them with `list_skills` / `get_skill` (and `list_steering` /
   `get_steering`) through the gateway. That build takes the **repo root** as
   its Docker context, which is why the `aiops-agent` buildspecs build from the
   root. A corpus change therefore reaches a running workshop only when the
   `skills-mcp` image is rebuilt and published — see
   `images.skillsMcp.tag` in `workshop/aiops-agent/chart/values.yaml`.
2. **A Kiro agent on the participant IDE.** `.kiro/agents/peeks.json` declares a
   knowledge-base resource over `file://.kiro/skills` with
   `include: ["**/SKILL.md"]`. Every vendored APEX skill has a top-level
   `SKILL.md`, so it is indexed automatically and no change to `peeks.json` is
   required. Delivering `.kiro/` onto the IDE itself is provisioned **outside
   this repository**, by the PEEKS CDK's `SetupIDE` step
   (`cdk/lib/team-stack.ts` in `platform-engineering-on-eks`); nothing in this
   repo copies `.kiro/` into `~/.kiro/`.

### Vendoring approach: pinned and deterministic

APEX skills are **vendored** — the skill files are checked into this repo under
`.kiro/skills/` at a **pinned tag**, rather than fetched from the network
when a workshop IDE boots. This is a deliberate choice for a workshop that is
provisioned and re-installed repeatedly.

How it works, end to end:

1. **Pin.** `scripts/sync-apex-skills.sh` declares the exact upstream release in
   one place: `APEX_REF="v1.3.0"` (a tag, never a floating branch like `main`).
2. **Vendor.** The script clones that tag, copies only the 6 EKS skills into
   `.kiro/skills/`, and writes the resolved tag **and commit SHA** to
   `.kiro/skills/APEX_VERSION`. The skill files then live in Git and are
   reviewed in a PR like any other change.
3. **Ship.** The bytes travel with the repo: baked into the `skills-mcp` image
   for the in-cluster agent, and delivered onto the participant IDE by the
   PEEKS CDK's `SetupIDE` step — no download, no network call, no per-IDE
   variation at boot.
4. **Index.** Both consumers pick the skills up without further wiring: the
   in-cluster agent through `list_skills` / `get_skill`, and a Kiro agent on the
   IDE through the existing `file://.kiro/skills` (`**/SKILL.md`) resource (see
   "How they reach the agent" above).

Because the bytes are frozen in Git, every IDE in every event gets **exactly**
the same skills — reproducible and auditable, with zero boot-time dependency on
GitHub availability or rate limits.

### How to update the vendored skills

Updating is a maintainer task done in a dev/CI checkout, reviewed via PR — never
edited by hand on an IDE:

1. Find the new stable APEX tag you want (e.g. on the
   [releases page](https://github.com/aws-samples/sample-apex-skills/releases)).
2. Edit `scripts/sync-apex-skills.sh` and bump the pin:
   ```bash
   APEX_REF="v1.4.0"   # was v1.3.0
   ```
   (If the set of skills to ship changes, also edit the `APEX_SKILLS` array in
   the same file.)
3. Re-run the script from the repo root:
   ```bash
   scripts/sync-apex-skills.sh
   ```
4. Review the diff and the updated `.kiro/skills/APEX_VERSION` (tag + SHA),
   then commit and open a PR.

The script is safe to re-run:

- **Idempotent** — re-running with the same `APEX_REF` produces byte-identical
  output (no spurious diff).
- **Non-destructive** — it removes and writes only the fixed names listed in
  `APEX_SKILLS`, so the PEEKS-authored skills (`troubleshoot-kro`,
  `troubleshoot-platform`, `manage-addons`) and the flat
  `add-ack-controller-multi-account.md` are never reached. The collision guard
  in the script is a *static* assertion over the two arrays — it cannot fire at
  runtime, and exists to stop a future edit introducing an overlap.
- **Fails cleanly** — if the pinned tag doesn't exist, the network is
  unavailable, or any copy fails, it exits with a clear error and leaves the
  vendored skills unchanged: every requested skill is verified present upstream,
  and all six are staged beside `.kiro/skills/`, *before* anything in place is
  replaced. The swap then uses renames only, never a recursive delete, so a
  skill directory is never left **partially** deleted — not even one that cannot
  be deleted at all (read-only child, immutable file), which a recursive delete
  would mangle part-way through. The swap is two renames; if the second one
  fails, the displaced original is moved back before the run exits non-zero.
  If even that move fails, the staging directory holding the original is kept
  and its path is printed, so no skill is lost. A failure part-way through the
  six swaps can still leave mixed pins; re-running the script converges.
- **One refresh at a time** — a lock directory (`.kiro/.apex-sync.lock`) is held
  for the whole run. A second refresh of the same checkout refuses. A lock left
  by a crashed run (SIGKILL, power loss) is never removed automatically: the
  refusal names the lock and its recorded PID, and you remove it by hand once
  no refresh is running. Each run stages into a fresh, uniquely named
  directory, and a leftover staging directory that holds the only copy of a
  displaced skill is kept and reported, never deleted.
- **Re-applies the PEEKS-local edits** — see "APEX sync edits" below.
- **Does not prune** — dropping a skill from `APEX_SKILLS` leaves its already
  vendored directory on disk. Delete it by hand in the same commit, otherwise
  `APEX_VERSION`'s `skills=` line stops listing a directory that is still there.
  A patch directory left behind under `scripts/apex-patches/` for that skill
  *is* caught: the next run aborts and names it.

### APEX sync edits

A vendored file belongs to upstream, so editing one directly is reverted by the
next refresh — the refresh re-stages upstream's text. That is not hypothetical:
the `awsTags` note added to `eks-platform-engineering` by #1349 was lost when the
pin moved to v1.3.0, because nothing recorded it as a local change.

Edits that must survive a refresh live as patches:

```
scripts/apex-patches/<skill>/NNNN-<slug>.patch
```

Each patch is applied with `git apply -p1` to the **staged** copy of its skill,
after the clone and before anything in place is replaced. A patch that no longer
applies — upstream reworded the region — aborts the run with the vendored tree
untouched and names the patch, so the conflict is reported at bump time instead
of the edit disappearing. A patch directory naming a skill that is not in
`APEX_SKILLS` aborts the run too, since it would otherwise never be applied and
never be noticed.

Keep the set small. A patch is for a fact that is true of **this** platform and
wrong upstream. Anything of general value belongs in a pull request to APEX
instead; each patch header names its upstream issue, and the patch is dropped
once a pinned tag carries the change.

To add or regenerate one, diff the upstream text against the text PEEKS needs,
with paths relative to the skill directory. Write the diff to a temp file and
append it, so an existing patch keeps the prose header above its `---` line
(`git apply` ignores that header, and it carries the upstream issue). `diff -u`
exits 1 when the files differ, which is the normal case here — don't run it
under `set -e`:

```bash
# a/ = the skill as it comes from the pinned tag, b/ = the text PEEKS needs
P=scripts/apex-patches/<skill>/0002-<slug>.patch
diff -u --label a/references/foo.md --label b/references/foo.md \
  a/references/foo.md b/references/foo.md > /tmp/sync-edit.diff
[ -s /tmp/sync-edit.diff ] || { echo "no difference — nothing to record"; exit 1; }
sed '/^--- /,$d' "$P" > /tmp/sync-edit.hdr   # keep the header of an existing patch
cat /tmp/sync-edit.hdr /tmp/sync-edit.diff > "$P"
```

For a new patch, write the header by hand instead: why the edit exists, and the
upstream issue it should be dropped for. Then re-run the sync and commit.
`test_committed_sync_edits_are_present_in_the_vendored_tree`
in [`workshop/scripts/tests/test_apex_skills_vendor_consistency.py`](workshop/scripts/tests/test_apex_skills_vendor_consistency.py)
then fails if a recorded edit is not visible in the vendored tree — the lines it
adds missing, or the lines it replaces still there.

Only the exact layout `scripts/apex-patches/<skill>/<name>.patch`, with
`<skill>` in `APEX_SKILLS`, is applied. Every other shape — a file at the top
level, a wrong suffix, a directory nested deeper, a dot-prefixed entry, or a
directory naming a skill that is not vendored — aborts the run rather than
being skipped, because a sync edit that is never applied is never noticed.

To refresh an **already-provisioned** IDE without a full re-provision, re-copy
the vendored skills into the running IDE's Kiro home:

```bash
cp -r .kiro/skills/eks-* ~/.kiro/skills/
```

### Alternative (documented, NOT enabled): clone-at-startup

Instead of vendoring, a run-once shell hook could fetch the skills on the first
interactive shell of each IDE — e.g. a `hack/.bashrc.d/` script guarded by a
marker file (`~/.apex-skills-installed`) that performs a pinned `git clone`
(or `npx apex-skills`) into `~/.kiro/skills/` once.

Trade-offs:

- **Pro:** skills stay closer to the latest upstream without a repo refresh.
- **Con:** adds a network dependency at boot, makes each IDE non-deterministic
  (a participant hits a silent failure if GitHub is throttled or blocked), and
  slows first-shell startup.

For a workshop that must be reproducible and re-installable in a loop, the
pinned vendoring above is the default. The clone-at-startup option is documented
here only as an alternative and is intentionally **not** wired in.

## Contributing

We welcome contributions to the Modern Engineering on AWS initiative. Please read our [CONTRIBUTING](CONTRIBUTING.md) guide for details on our code of conduct and the process for submitting pull requests.

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information on reporting security issues.

## License

This library is licensed under the MIT-0 License. See the LICENSE file for details.

## Contact

For any questions or feedback regarding Platform Engineering on Amazon EKS, please open an issue in this repository.

