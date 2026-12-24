"""Hermetic `helm template` tests for the optional ops skills and the read-only aws-api tool of
the aiops-agent chart. Both are OFF by default.

Checks: defaults render neither; the flag renders the component with a role that holds only
List/Get/Describe actions and an explicit Deny on data/secrets/log content/invocations; the
gateway lets only `call_aws` through; the server runs read-only; bad inputs fail the render;
the prompt index only lists enabled skills; vendored skills keep their licence and are free of
tool names that do not exist here. No cluster, no AWS.

Run:  python -m pytest workshop/scripts/tests/test_aiops_ops_skills_chart.py -q
"""
import fnmatch
import json
import os
import re
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
AGENT = os.path.join(REPO, "workshop", "aiops-agent")
CHART = os.path.join(AGENT, "chart")
OPS = os.path.join(AGENT, "ops-skills")
BASE = ["--set-string", "accountId=111122223333", "--set", "clusterPrefix=peeks-x",
        "--set", "gitlabDomain=gitlab.example.com"]
ON = ["--set", "awsApiMcp.enabled=true", "--set-string", "images.awsApiMcp.tag=t1"]
OPS_IMG = ["--set-string", "images.skillsMcp.tag=ops1"]  # a skills-mcp build that carries the ops skills
SAFE_ACTION = re.compile(r"^[a-z0-9-]+:(Get|List|Describe)[A-Za-z0-9]*$")


def helm(*extra, check=True):
    if not shutil.which("helm"):
        pytest.skip("helm not available")
    return subprocess.run(["helm", "template", "t", CHART, *BASE, *extra],
                          check=check, capture_output=True, text=True)


def render(*extra):
    out = helm(*extra).stdout
    app = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Application"][0]
    return {c["name"]: c for c in app["spec"]["components"]}


def objs(comp, kind):
    return [o for o in comp["properties"]["objects"] if o["kind"] == kind]


def policy(comps):
    role = objs(comps["aws-api-mcp-access"], "Role")[0]
    return json.loads(role["spec"]["inlinePolicies"]["aws-api-read"])


def test_off_by_default_nothing_rendered():
    comps = render()
    assert "aws-api-mcp" not in comps and "aws-api-mcp-access" not in comps
    agent = comps["aiops-agent"]
    assert "aws-api-mcp" not in agent["dependsOn"]
    assert "aws-api-mcp" not in [s["name"] for s in agent["properties"]["mcpServers"]]
    msg = agent["properties"]["systemMessage"]
    assert "aws-api" not in msg and "Ops skills" not in msg and "bedrock-adoption-readiness" not in msg
    env = {e["name"]: e["value"] for e in comps["skills-mcp"]["properties"]["env"]}
    assert env == {"OPTIONAL_SKILLS": ""}
    assert not re.findall(r"REPLACE_(?:AWS_API|OPS|OPTIONAL)\w*", helm().stdout)


def test_enabled_without_image_tag_fails():
    r = helm("--set", "awsApiMcp.enabled=true", check=False)
    assert r.returncode != 0 and "images.awsApiMcp.tag" in r.stderr


def test_enabled_renders_component_wired_to_agent():
    comps = render(*ON)
    agent = comps["aiops-agent"]
    assert "aws-api-mcp" in agent["dependsOn"]
    assert "aws-api-mcp" in [s["name"] for s in agent["properties"]["mcpServers"]]
    assert comps["aws-api-mcp"]["dependsOn"] == ["aws-api-mcp-access"]
    assert comps["aws-api-mcp-access"]["dependsOn"] == ["incident-bridge-selectors"]
    ctr = objs(comps["aws-api-mcp"], "Deployment")[0]["spec"]["template"]["spec"]["containers"][0]
    assert ctr["image"].endswith("/aws-api-mcp:t1")
    assert comps["aws-api-mcp"]["properties"]["objects"][0]["kind"] == "Deployment"


def test_server_runs_read_only_and_closed():
    ctr = objs(render(*ON)["aws-api-mcp"], "Deployment")[0]["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in ctr["env"]}
    assert env["READ_OPERATIONS_ONLY"] == "true"
    assert env["AWS_API_MCP_TELEMETRY"] == "false"
    assert env["AWS_API_MCP_ALLOW_UNRESTRICTED_LOCAL_FILE_ACCESS"] == "no-access"
    assert ctr["securityContext"]["runAsNonRoot"] is True
    assert ctr["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_server_accepts_the_host_header_agentgateway_sends():
    # The server compares Host (port stripped) to this comma-separated list, exact match.
    # agentgateway keeps its own Service name as Host when it forwards the agent's request.
    ctr = objs(render(*ON)["aws-api-mcp"], "Deployment")[0]["spec"]["template"]["spec"]["containers"][0]
    hosts = {e["name"]: e["value"] for e in ctr["env"]}["AWS_API_MCP_ALLOWED_HOSTS"].split(",")
    assert "agentgateway-proxy.agentgateway-system.svc.cluster.local" in hosts
    assert "aws-api-mcp-stable.aiops-agent.svc.cluster.local" in hosts
    assert "*" not in hosts and all(h and h == h.strip() for h in hosts)


def test_gateway_exposes_only_call_aws_and_network_is_restricted():
    comp = render(*ON)["aws-api-mcp"]
    pol = [p for p in objs(comp, "AgentgatewayPolicy") if "backend" in p["spec"]][0]
    expr = pol["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"]
    assert expr == ['mcp.tool.name in ["call_aws"]']
    assert pol["spec"]["backend"]["mcp"]["authorization"]["action"] == "Require"
    np = objs(comp, "NetworkPolicy")[0]
    src = np["spec"]["ingress"][0]["from"][0]["namespaceSelector"]["matchLabels"]
    assert src == {"kubernetes.io/metadata.name": "agentgateway-system"}
    assert np["spec"]["policyTypes"] == ["Ingress"]


def test_role_allows_only_list_get_describe():
    p = policy(render(*ON))
    allow = [s for s in p["Statement"] if s["Effect"] == "Allow"]
    assert len(allow) == 1
    actions = allow[0]["Action"]
    assert actions and all(SAFE_ACTION.match(a) for a in actions), \
        [a for a in actions if not SAFE_ACTION.match(a)]
    assert allow[0]["Resource"] == "*"
    # the services the review covers are present
    for svc in ("bedrock", "bedrock-agentcore", "sagemaker", "cloudwatch", "servicequotas"):
        assert any(a.startswith(svc + ":") for a in actions), svc


def test_role_never_reads_data_or_secrets():
    p = policy(render(*ON))
    allow = set(p["Statement"][0]["Action"])
    deny = [s for s in p["Statement"] if s["Effect"] == "Deny"]
    assert len(deny) == 1
    denied = set(deny[0]["Action"])
    for a in ("secretsmanager:GetSecretValue", "ssm:GetParameter*", "s3:GetObject*", "kms:Decrypt",
              "bedrock:InvokeModel", "sagemaker:InvokeEndpoint", "logs:GetLogEvents",
              "logs:FilterLogEvents", "logs:StartQuery", "bedrock-agentcore:InvokeAgentRuntime",
              "bedrock-agentcore:ListMemoryRecords"):
        assert a in denied and a not in allow, a
    # nothing in the Allow list is matched by a Deny entry (wildcards included)
    assert not [a for a in allow for d in denied if fnmatch.fnmatchcase(a, d)]


# Correctness 1: only the agent's ServiceAccount may call the tool.
def test_aws_api_only_the_agent_may_call():
    comp = render(*ON)["aws-api-mcp"]
    pols = {p["metadata"]["name"]: p for p in objs(comp, "AgentgatewayPolicy")}
    pol = pols["aws-api-mcp-allowed-agents"]
    assert pol["spec"]["targetRefs"] == [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute",
                                          "name": "aws-api-mcp"}]
    auth = pol["spec"]["traffic"]["authorization"]
    # Require (ANDed with the gateway rule). An Allow would be ORed with it and restrict nothing.
    assert auth["action"] == "Require"
    assert auth["policy"]["matchExpressions"] == \
        ['jwt.sub in ["system:serviceaccount:aiops-agent:aiops-agent"]']
    route = objs(comp, "HTTPRoute")[0]
    assert route["metadata"]["name"] == "aws-api-mcp"


# Correctness 2: the model-facing text must not promise more than the role enforces.
SENSITIVE_DESCRIBE = ["sagemaker:DescribeTrainingJob", "sagemaker:DescribePipeline",
                      "sagemaker:DescribeInferenceRecommendationsJob", "sagemaker:DescribeProject"]


def test_secret_bearing_sagemaker_descriptions_are_not_allowed():
    allow = set(policy(render(*ON))["Statement"][0]["Action"])
    assert not (allow & set(SENSITIVE_DESCRIBE))
    # the two kept on purpose (VpcConfig check) are named in the message and the README
    assert {"sagemaker:DescribeModel", "sagemaker:DescribeInferenceComponent"} <= allow


def test_system_message_does_not_overclaim():
    msg = render(*ON)["aiops-agent"]["properties"]["systemMessage"]
    assert "the role also cannot read data, secrets or log content" not in msg
    assert "can still hold sensitive values" in msg and "container environment" in msg
    readme = open(os.path.join(CHART, "README.md"), encoding="utf-8").read()
    assert "`DescribeModel` and `DescribeInferenceComponent`" in readme


def test_extra_actions_cannot_reach_credential_returning_calls():
    deny = set(yaml.safe_load(open(os.path.join(CHART, "files", "aws-api", "deny-actions.yaml"))))
    for a in ("ecr:GetAuthorizationToken", "glue:GetConnection", "dynamodb:GetItem",
              "ec2:GetPasswordData", "ssm:GetParameterHistory", "s3:GetObjectAcl"):
        assert any(fnmatch.fnmatchcase(a, d) for d in deny), a


def test_extra_read_actions_are_added_and_validated():
    p = policy(render(*ON, "--set", "awsApiMcp.extraReadActions={bedrock-agentcore:GetAgentRuntime}"))
    assert "bedrock-agentcore:GetAgentRuntime" in p["Statement"][0]["Action"]
    for bad in ("s3:PutObject", "iam:*", "ec2:Describe*", "sts:AssumeRole"):
        r = helm(*ON, "--set", f"awsApiMcp.extraReadActions={{{bad}}}", check=False)
        assert r.returncode != 0 and "extraReadActions" in r.stderr, bad


def test_role_and_identity_use_ack_not_crossplane():
    comp = render(*ON)["aws-api-mcp-access"]
    kinds = {o["kind"]: o["apiVersion"] for o in comp["properties"]["objects"]}
    assert kinds == {"Role": "iam.services.k8s.aws/v1alpha1",
                     "PodIdentityAssociation": "eks.services.k8s.aws/v1alpha1"}
    role = objs(comp, "Role")[0]
    assert role["spec"]["name"] == "peeks-x-aws-api-mcp-role"
    assert json.loads(role["spec"]["assumeRolePolicyDocument"])["Statement"][0]["Principal"] == \
        {"Service": "pods.eks.amazonaws.com"}
    pia = objs(comp, "PodIdentityAssociation")[0]["spec"]
    assert pia["serviceAccount"] == "aws-api-mcp" and pia["clusterName"] == "peeks-x-hub"


def test_ops_skills_listed_in_env_and_prompt_only_when_enabled():
    comps = render(*OPS_IMG, "--set", "opsSkills.enabled={bedrock-adoption-readiness,aiml-access-diagnostics}")
    env = {e["name"]: e["value"] for e in comps["skills-mcp"]["properties"]["env"]}
    assert env["OPTIONAL_SKILLS"] == "bedrock-adoption-readiness,aiml-access-diagnostics"
    msg = comps["aiops-agent"]["properties"]["systemMessage"]
    assert "- **bedrock-adoption-readiness** — Amazon Bedrock production readiness" in msg
    assert "- **aiml-access-diagnostics** —" in msg
    assert "agentcore-ops-review" not in msg  # not enabled
    assert "The aws-api tool is NOT enabled here" in msg
    both = render(*OPS_IMG, "--set", "opsSkills.enabled={agentcore-ops-review}", *ON)["aiops-agent"]
    text = both["properties"]["systemMessage"]
    assert "never retry it in a loop" in text and "NOT enabled" not in text


def test_list_values_given_as_string_fail_with_a_clear_message():
    for key in ("opsSkills.enabled", "awsApiMcp.extraReadActions"):
        r = helm("--set-string", f"{key}=bedrock-operation-review", check=False)
        assert r.returncode != 0 and "must be a list" in r.stderr, key


def test_role_trust_is_scoped_and_pod_does_not_mount_a_token():
    comp = render(*ON)
    role = objs(comp["aws-api-mcp-access"], "Role")[0]
    cond = json.loads(role["spec"]["assumeRolePolicyDocument"])["Statement"][0]["Condition"]
    assert cond["StringEquals"] == {"aws:SourceAccount": "111122223333"}
    assert cond["ArnEquals"]["aws:SourceArn"].endswith(":cluster/peeks-x-hub")
    pod = objs(comp["aws-api-mcp"], "Deployment")[0]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False


def test_system_message_has_no_stale_tool_mapping():
    msg = render(*OPS_IMG, "--set", "opsSkills.enabled={agentcore-ops-review}")["aiops-agent"]["properties"]["systemMessage"]
    assert "use_aws" not in msg and "use_kubectl" not in msg and "read_skill_resource" not in msg
    assert "do not apply to you" in msg


def test_image_installs_with_pinned_transitive_dependencies():
    d = os.path.join(AGENT, "src", "aws-api-mcp")
    docker = open(os.path.join(d, "Dockerfile")).read()
    assert "-c /tmp/constraints.txt" in docker and "awslabs.aws-api-mcp-server==1.6.1" in docker
    assert re.search(r"^FROM \S+:3\.12-slim@sha256:[0-9a-f]{64}$", docker, re.M), "base image not pinned by digest"
    lines = [l for l in open(os.path.join(d, "constraints.txt")).read().splitlines()
             if l and not l.startswith("#")]
    assert len(lines) > 30 and all("==" in l for l in lines)


def test_sync_script_is_portable_and_marks_changed_files():
    sh = open(os.path.join(OPS, "sync.sh")).read()
    assert "sed -i" not in sh and "trap cleanup EXIT" in sh and "Modified from upstream" in sh
    marked = [os.path.join(r, f) for r, _d, fs in os.walk(os.path.join(OPS, "skills")) for f in fs
              if f.endswith(".md") and "Modified from upstream" in open(os.path.join(r, f), encoding="utf-8").read()]
    assert len(marked) == 5


def test_ops_skills_with_a_published_skills_mcp_tag_fail_the_render():
    # The published skills-mcp tags have no /payload/skills-optional: get_skill would reject them.
    digest = "v4@sha256:" + "c" * 64
    for extra in ([], ["--set-string", "images.skillsMcp.tag=v4"], ["--set-string", "images.skillsMcp.tag="],
                  ["--set-string", "images.skillsMcp.tag=v1.1"], ["--set-string", f"images.skillsMcp.tag={digest}"]):
        r = helm("--set", "opsSkills.enabled={agentcore-ops-review}", *extra, check=False)
        assert r.returncode != 0 and "carries the ops skills" in r.stderr, extra
    assert digest in r.stderr  # the message keeps the full value
    assert render(*OPS_IMG, "--set", "opsSkills.enabled={agentcore-ops-review}")
    assert render("--set-string", "images.skillsMcp.tag=ops1@sha256:" + "c" * 64,
                  "--set", "opsSkills.enabled={agentcore-ops-review}")  # own build pinned by digest
    assert render()  # off by default: the default tag is fine


def test_unknown_ops_skill_fails_the_render():
    r = helm("--set", "opsSkills.enabled={aws-eks-operations-review}", check=False)
    assert r.returncode != 0 and "not a vendored ops skill" in r.stderr


def test_system_message_stays_valid_yaml_with_everything_on():
    comps = render(*OPS_IMG, *ON, "--set", "opsSkills.enabled={bedrock-operation-review,bedrock-adoption-readiness,"
                   "agentcore-ops-review,agentcore-observability-setup,sagemaker-ai-ops-review,"
                   "aiml-access-diagnostics}")
    assert comps["aiops-agent"]["properties"]["systemMessage"].count("**") > 20


def test_vendored_skills_licence_and_tool_names():
    names = sorted(os.listdir(os.path.join(OPS, "skills")))
    assert names == ["agentcore-observability-setup", "agentcore-ops-review", "aiml-access-diagnostics",
                     "bedrock-adoption-readiness", "bedrock-operation-review", "sagemaker-ai-ops-review"]
    assert "Apache License" in open(os.path.join(OPS, "LICENSE")).read()
    notice = open(os.path.join(OPS, "NOTICE")).read().splitlines()
    assert notice[0] == "Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved."
    up = open(os.path.join(OPS, "UPSTREAM.md")).read()
    assert "9a76cd43dbe246c6544aa1f4e03d42b03b447303" in up and "Sample code" in up
    for root, _d, files in os.walk(os.path.join(OPS, "skills")):
        assert "scripts" not in _d
        for f in files:
            txt = open(os.path.join(root, f), encoding="utf-8").read()
            txt = "\n".join(l for l in txt.splitlines() if "Modified from upstream" not in l)
            assert not re.search(r"\buse_aws\b|read_skill_resource|use_kubectl", txt), os.path.join(root, f)


def test_deny_and_allow_files_are_disjoint_and_allow_is_read_only():
    allow = yaml.safe_load(open(os.path.join(CHART, "files", "aws-api", "read-actions.yaml")))
    flat = {f"{s}:{a}" for s, acts in allow.items() for a in acts}
    deny = set(yaml.safe_load(open(os.path.join(CHART, "files", "aws-api", "deny-actions.yaml"))))
    assert not (flat & deny)
    assert all(SAFE_ACTION.match(a) for a in flat)
