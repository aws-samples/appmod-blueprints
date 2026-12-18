# aws-api-mcp

The upstream [AWS API MCP server](https://github.com/awslabs/mcp/tree/main/src/aws-api-mcp-server)
(`awslabs.aws-api-mcp-server`, pinned in the `Dockerfile`) in read-only mode, served over
streamable HTTP. It is an **optional** part of the aiops-agent addon: off unless the chart value
`awsApiMcp.enabled` is `true`. See `../../chart/README.md` (section "AWS read access and Ops
skills") for what it is for, the IAM role, and the risks.

Checked locally at 1.6.1 with `READ_OPERATIONS_ONLY=true` and no credentials: `tools/list`
returns `call_aws` and `suggest_aws_commands`; write commands (for example `s3api put-object`,
`sagemaker delete-cluster`) come back as "Execution of this operation is denied by security
policy". The chart only lets `call_aws` through the gateway: `suggest_aws_commands` sends the
query text to an AWS-hosted endpoint outside the cluster and is not needed.

Build (local test only, publishing is a separate decision):

```bash
docker build -t aws-api-mcp:local workshop/aiops-agent/src/aws-api-mcp
```
