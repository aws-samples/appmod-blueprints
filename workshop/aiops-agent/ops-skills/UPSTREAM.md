# Vendored AI skills from AWS Ops Agent Tools

**Sample code.** These skills come from the
[aws/tools-for-devops-agent](https://github.com/aws/tools-for-devops-agent) repository
(Apache-2.0, `LICENSE` and `NOTICE` in this directory). Upstream describes the content as sample
code: test it outside production before relying on it. It is not an AWS-supported product of this
repository.

| | |
|---|---|
| Upstream commit (pinned) | `9a76cd43dbe246c6544aa1f4e03d42b03b447303` |
| Skills | `bedrock-operation-review`, `bedrock-adoption-readiness`, `agentcore-ops-review`, `agentcore-observability-setup`, `sagemaker-ai-ops-review`, `aiml-access-diagnostics` |
| Not vendored | everything else (about 108 skills), including `aws-eks-operations-review` (about 5 MB) and `aiml-gpu-training-cluster-investigation` |
| Re-vendor | `./sync.sh [checkout]` (needs `fastmcp` and `pyyaml` for the index step) |

## Changes made to the upstream files

1. Only `SKILL.md` and `references/` are kept. `evals/`, `README.md`, `CHANGELOG.md` and
   `.skilleval.yaml` are dropped.
2. Two tool names that do not exist in the aiops-agent are renamed by `sync.sh`, in every `.md`:
   `use_aws` becomes `call_aws` (the `aws-api` MCP), and
   `read_skill_resource(skill_id=..., path=...)` becomes `get_skill_file(name=..., path=...)`.
3. Each file changed by step 2 ends with a one-line "Modified from upstream" HTML comment
   (Apache-2.0 section 4(b)); `sync.sh` adds it.
4. Nothing else is edited. Statements about the "DevOps Agent role", its permission guardrail or
   `AIDevOpsAgentAccessPolicy` do not apply here. The agent's system message says so when these
   skills are enabled, and points at the role this chart creates (see the addon README).

## Read-only review

All six `SKILL.md` files were read in full at the pinned commit. Their `references/` were scanned for
write verbs, data-plane APIs and `scripts/` directories, not read line by line. None contains a
`scripts/` directory or an instruction that changes AWS state. Points that matter for the IAM role:

* `agentcore-ops-review` calls `bedrock-agentcore:ListMemoryRecords`, a data-plane API whose
  response can carry memory content. The role does not grant it: check AC-MEM-2 degrades to a
  visibility limit, as the skill itself describes.
* `agentcore-observability-setup` has `references/remediation-*.md` with SDK code
  (`put_delivery_source`, `create_log_group`, ...). That text is addressed to the customer, who
  applies it. The skill states it never mutates anything.
* `aiml-access-diagnostics` names `cloudtrail:LookupEvents` and `iam:SimulatePrincipalPolicy` as
  optional corroboration. Both are reads.
* `sagemaker-ai-ops-review` and `bedrock-adoption-readiness` read IAM policy documents, quotas,
  alarms and configuration only.
* A few `Get*` calls that the skills use return values that may be sensitive (runtime environment
  variables, agent instructions, prompt text). The role leaves them out by default. It keeps
  `sagemaker:DescribeModel` and `DescribeInferenceComponent`, which can also hold sensitive values. See the addon
  README, section "What the role does not allow".
