# aws-api-mcp — the upstream awslabs AWS API MCP server, READ-ONLY, over streamable HTTP.
# Optional addon component (chart value awsApiMcp.enabled, false by default).
#
# Version pin: 1.6.1 is the latest release checked on 2026-12-03 and is above the patched
# version of every published advisory for this package (GHSA-29w2-fq35-v728 / CVE-2026-16584
# fixed in 1.3.47, GHSA-4wq9-grf3-qg2p fixed in 1.5.1, GHSA-4prq-p2x5-w9fh fixed in 1.6.0,
# GHSA-2cpp-j2fc-qhp7 fixed in 1.3.9). Re-check https://github.com/awslabs/mcp/security/advisories
# before every bump. Base pulled from the ECR-public Docker mirror (not Docker Hub), pinned by
# the digest of its multi-arch index (amd64 + arm64). Tag: python:3.12-slim, resolved 2026-12-21.
# To bump: docker buildx imagetools inspect public.ecr.aws/docker/library/python:3.12-slim
FROM public.ecr.aws/docker/library/python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
RUN groupadd -r app && useradd -r -u 1000 -m -g app app
# constraints.txt pins the transitive dependencies too (otherwise they float at build time).
COPY constraints.txt /tmp/constraints.txt
RUN pip install --no-cache-dir -c /tmp/constraints.txt awslabs.aws-api-mcp-server==1.6.1
USER app
EXPOSE 8000
# Security posture, repeated by the chart as container env (keep both in sync):
#   READ_OPERATIONS_ONLY=true   the server refuses any CLI operation not on its read list
#                               (a second layer: the IAM role is the real boundary)
#   AUTH_TYPE=no-auth           required for HTTP; access is restricted by the gateway tool
#                               allow-list, the agent-only caller policy and a NetworkPolicy,
#                               not by this server
#   file access no-access       call_aws cannot read or write local files
#   telemetry off               nothing is sent to the package authors
ENV READ_OPERATIONS_ONLY=true \
    AWS_API_MCP_TRANSPORT=streamable-http \
    AUTH_TYPE=no-auth \
    AWS_API_MCP_HOST=0.0.0.0 \
    AWS_API_MCP_PORT=8000 \
    AWS_API_MCP_TELEMETRY=false \
    AWS_API_MCP_ALLOW_UNRESTRICTED_LOCAL_FILE_ACCESS=no-access
CMD ["awslabs.aws-api-mcp-server"]
