"""AWS credential loading/refresh and console sign-in URL generation.

Isolates everything to do with obtaining AWS credentials for console
federation: reading the SSM-backed credentials file, refreshing it via the
KeycloakIDCIntegration Lambda when expired, and exchanging them for a federated
console sign-in URL. The federation request's retry logic now uses the shared
``resilience.retry_http`` policy instead of a bespoke ``range()``/``sleep`` loop.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

import boto3
import requests
from botocore.exceptions import BotoCoreError, ClientError

from .constants import ASSUME_ROLE_CREDENTIALS_FILE
from .resilience import TransientHTTPError, retry_http

_FEDERATION_ENDPOINT = "https://signin.aws.amazon.com/federation"


def _write_credentials_file(content: str) -> None:
    """Write credentials to file with restrictive permissions (owner-only rw)."""
    fd = os.open(
        ASSUME_ROLE_CREDENTIALS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
    )
    with os.fdopen(fd, "w") as f:
        f.write(content)


def _all_functions(client):
    """Every function ListFunctions returns, following NextMarker to the last page.

    One page holds at most 50 functions, so in a busier account the integration
    function can sit on a later page. Reading stops once the caller has its match.
    """
    marker = None
    while True:
        page = client.list_functions(**({"Marker": marker} if marker else {}))
        yield from page.get("Functions") or []
        marker = page.get("NextMarker")
        if not marker:
            return


LAMBDA_MARK = "KeycloakIDCIntegration"


def _pages(call, token_key, result_key, **kwargs):
    """Every item of a paginated call, following ``token_key`` to the last page."""
    token = None
    while True:
        page = call(**kwargs, **({token_key: token} if token else {}))
        yield from page.get(result_key) or []
        token = page.get(token_key)
        if not token:
            return


def _workshop_stack(cfn, prefix):
    """The workshop stack: a root stack whose name starts with "<prefix>-workshop", or
    WORKSHOP_STACK_NAME. Returns (name, outputs) or None.

    Several root stacks and no WORKSHOP_STACK_NAME stop the run: a refresh must not invoke
    another workshop's Lambda. This is stricter than idc:configure, which takes the first
    match: it warns on several root stacks, and takes the first without a warning on two
    integration functions in one stack.
    """
    roots = [s for s in _pages(cfn.describe_stacks, "NextToken", "Stacks")
             if s.get("StackName", "").startswith(f"{prefix}-workshop") and not s.get("ParentId")]
    names = [s["StackName"] for s in roots]
    pinned = os.environ.get("WORKSHOP_STACK_NAME", "")
    if pinned:
        if pinned not in names:
            raise RuntimeError(
                f"WORKSHOP_STACK_NAME={pinned} is not a {prefix}-workshop root stack "
                f"(found: {', '.join(names) or 'none'})."
            )
        roots = [s for s in roots if s["StackName"] == pinned]
    elif len(roots) > 1:
        raise RuntimeError(
            f"Several {prefix}-workshop stacks ({', '.join(names)}): set WORKSHOP_STACK_NAME "
            "to the stack whose IDC credentials Lambda this refresh must invoke."
        )
    if not roots:
        return None
    return roots[0]["StackName"], roots[0].get("Outputs") or []


def _workshop_lambda(cfn, client, prefix):
    """The IDC credentials Lambda of the workshop stack: the physical ID of the stack's
    AWS::Lambda::Function whose logical ID contains KeycloakIDCIntegration, else the stack's
    KeycloakIDCCredentialsLambdaArn output (stacks before v0.3.0), else, without
    WORKSHOP_STACK_NAME, the one function of that name in the region. Several candidates at
    any step stop the run: stricter than idc:configure, which takes the first match (it
    warns on several root stacks and on several functions by name, and prints no warning on
    two integration functions in one stack).

    With WORKSHOP_STACK_NAME set there is never a fallback by name: the pinned stack has no
    such function, so a function found by name would be another stack's. A failed stack
    lookup stops the run. A failed resource listing tries the stack's output and stops only
    when there is none; a stack with neither the function nor the output stops too. In each
    case nothing is invoked.
    """
    pinned = os.environ.get("WORKSHOP_STACK_NAME", "")
    try:
        stack = _workshop_stack(cfn, prefix)
    except (BotoCoreError, ClientError) as e:
        if pinned:
            raise RuntimeError(
                f"WORKSHOP_STACK_NAME={pinned} could not be checked ({e}); nothing was "
                "invoked. Fix the credentials, or unset WORKSHOP_STACK_NAME to look the "
                "Lambda up by name."
            ) from e
        print(f"WARN: workshop stack lookup failed ({e}); falling back to the function name.",
              file=sys.stderr)
        stack = None
    name = None
    if stack:
        name, outputs = stack
        try:
            found = [r.get("PhysicalResourceId") for r in
                     _pages(cfn.list_stack_resources, "NextToken", "StackResourceSummaries",
                            StackName=name)
                     if r.get("ResourceType") == "AWS::Lambda::Function"
                     and LAMBDA_MARK in r.get("LogicalResourceId", "")]
        except (BotoCoreError, ClientError) as e:
            print(f"WARN: listing the resources of {name} failed ({e}); trying its "
                  "KeycloakIDCCredentialsLambdaArn output.", file=sys.stderr)
            found, list_error = [], e
        else:
            list_error = None
        if len(found) > 1:
            raise RuntimeError(
                f"Stack {name} has several {LAMBDA_MARK} functions ({', '.join(found)}); "
                "cannot tell which one refreshes the IDC credentials."
            )
        if found and found[0]:
            return found[0]
        legacy = [o.get("OutputValue") for o in outputs
                  if o.get("OutputKey") == "KeycloakIDCCredentialsLambdaArn"]
        if legacy and legacy[0]:
            return legacy[0]
        if pinned and list_error is not None:
            raise RuntimeError(
                f"WORKSHOP_STACK_NAME={pinned} could not be checked (listing its resources "
                f"failed: {list_error}) and it has no KeycloakIDCCredentialsLambdaArn output; "
                "nothing was invoked. Fix the credentials, or unset WORKSHOP_STACK_NAME to "
                "look the Lambda up by name."
            ) from list_error
        if pinned:
            raise RuntimeError(
                f"stack {pinned} has no {LAMBDA_MARK} function or output; nothing was "
                "invoked. Check WORKSHOP_STACK_NAME, or unset it to look the Lambda up by name."
            )
        print(f"WARN: stack {name} has no {LAMBDA_MARK} function or output; looking the IDC "
              "credentials Lambda up by name.", file=sys.stderr)
    elif not pinned:
        print(f"WARN: no {prefix}-workshop root stack found; looking the IDC credentials "
              "Lambda up by name. Set WORKSHOP_STACK_NAME to pin the stack.", file=sys.stderr)
    # Fallback: by name, but only when exactly one function in the region matches.
    matches = [f["FunctionName"] for f in _all_functions(client)
               if LAMBDA_MARK in f["FunctionName"]]
    if len(matches) > 1:
        where = (f"and stack {name} has no such function or output" if name
                 else "and no workshop stack to choose from")
        raise RuntimeError(
            f"Several {LAMBDA_MARK} functions in the region ({', '.join(matches)}) {where}: "
            "set WORKSHOP_STACK_NAME to the workshop stack."
        )
    return matches[0] if matches else None


def _parameter_metadata(ssm, name):
    """DescribeParameters for one name, following NextToken to the first non-empty page.

    A page can hold fewer items than asked, even none, with a NextToken, so the
    name filter alone does not guarantee the parameter is on the first page.
    """
    token = None
    while True:
        kwargs = {"ParameterFilters": [{"Key": "Name", "Values": [name]}]}
        if token:
            kwargs["NextToken"] = token
        page = ssm.describe_parameters(**kwargs)
        found = page.get("Parameters") or []
        if found:
            return found
        token = page.get("NextToken")
        if not token:
            return []


def _refresh_credentials_via_lambda() -> None:
    """Invoke the KeycloakIDCIntegration Lambda to refresh SSM credentials.

    IMDS fallback is intentionally NOT used here — using EC2 instance profile
    credentials for console federation triggers Epoxy's
    programmatic-credentials-for-console-access detector on personal accounts.
    """
    print("Refreshing IDC credentials via Lambda...", file=sys.stderr)
    client = boto3.client("lambda")
    ssm = boto3.client("ssm")

    # The workshop stack's own Lambda, not the first match by name in the region
    prefix = os.environ.get("RESOURCE_PREFIX", "peeks")
    func_name = _workshop_lambda(boto3.client("cloudformation"), client, prefix)

    if not func_name:
        raise RuntimeError(
            "KeycloakIDCIntegration Lambda function not found. "
            "Ensure the CDK stack is deployed with the credential-refresh Lambda. "
            "IMDS fallback is disabled to avoid Epoxy detection."
        )

    # Discover the RoleArn from the SSM parameter description
    param_name = f"/{prefix}/keycloak-idc-integration-credentials"
    param_meta = _parameter_metadata(ssm, param_name)
    role_arn = ""
    if param_meta:
        desc = param_meta[0].get("Description", "")
        m = re.search(r"(arn:aws:iam::\d+:role/\S+)", desc)
        if m:
            role_arn = m.group(1)
    if not role_arn:
        raise RuntimeError("Could not determine RoleArn from SSM parameter description")

    # Invoke with a CFN-like event
    payload = json.dumps(
        {
            "RequestType": "Update",
            "ResponseURL": "https://localhost/noop",
            "ResourceProperties": {
                "RoleArn": role_arn,
                "ParameterPrefix": param_name,
                "SessionDuration": "3600",
            },
            "StackId": "manual",
            "RequestId": "manual-refresh",
            "LogicalResourceId": "manual",
        }
    )
    resp = client.invoke(FunctionName=func_name, Payload=payload.encode())
    if resp.get("FunctionError"):
        err = json.loads(resp["Payload"].read())
        raise RuntimeError(f"Lambda invocation failed: {err}")

    # Re-read the refreshed credentials from SSM
    fresh = ssm.get_parameter(Name=param_name, WithDecryption=True)["Parameter"]["Value"]
    _write_credentials_file(fresh)
    print("Credentials refreshed via Lambda", file=sys.stderr)


def _load_credentials_file():
    if not os.path.exists(ASSUME_ROLE_CREDENTIALS_FILE):
        return None
    with open(ASSUME_ROLE_CREDENTIALS_FILE) as f:
        return json.load(f)


def _is_expired(creds) -> bool:
    exp = creds.get("Expiration", "")
    if not exp:
        return True
    try:
        exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        # Consider expired if less than 5 minutes remaining
        now = datetime.now(timezone.utc).replace(microsecond=0)
        return exp_dt < now + timedelta(minutes=5)
    except (ValueError, TypeError):
        return True


def load_aws_credentials() -> dict:
    """Load AWS credentials from file, refreshing via Lambda if expired."""
    creds = _load_credentials_file()
    if creds and not _is_expired(creds):
        print(f"Using cached credentials (expires {creds.get('Expiration')})", file=sys.stderr)
        return creds

    # Credentials missing or expired — refresh via Lambda
    if creds:
        print(f"Credentials expired ({creds.get('Expiration')}), refreshing...", file=sys.stderr)
    else:
        print("No credentials file found, fetching via Lambda...", file=sys.stderr)

    _refresh_credentials_via_lambda()
    creds = _load_credentials_file()
    if not creds:
        raise RuntimeError("Failed to load credentials after Lambda refresh")
    return creds


@retry_http(attempts=3, delay=5)
def _fetch_signin_token(params: dict) -> str:
    """POST to the federation endpoint and return the SigninToken.

    Raises :class:`TransientHTTPError` for the three retryable modes (request
    error, non-200 response, unparseable body); tenacity retries those. Any
    other exception propagates immediately as a hard failure.
    """
    try:
        resp = requests.get(_FEDERATION_ENDPOINT, params=params, timeout=30)
    except requests.RequestException as e:
        raise TransientHTTPError(f"Federation request failed: {e}") from e

    if resp.status_code != 200:
        raise TransientHTTPError(
            f"Federation HTTP {resp.status_code}: {resp.text[:300]}"
        )

    try:
        return resp.json()["SigninToken"]
    except (json.JSONDecodeError, KeyError) as e:
        raise TransientHTTPError(f"Bad federation response: {resp.text[:300]}") from e


def get_console_signin_url(destination: str) -> str:
    """Exchange loaded credentials for a federated AWS console sign-in URL."""
    creds = load_aws_credentials()
    session_data = json.dumps(
        {
            "sessionId": creds["AccessKeyId"],
            "sessionKey": creds["SecretAccessKey"],
            "sessionToken": creds.get("SessionToken", ""),
        }
    )

    params = {"Action": "getSigninToken", "Session": session_data}
    # SessionDuration only valid for IAM user creds (no SessionToken)
    if not creds.get("SessionToken"):
        params["SessionDuration"] = "3600"

    token = _fetch_signin_token(params)
    return (
        f"{_FEDERATION_ENDPOINT}"
        f"?Action=login&Destination={urllib.parse.quote(destination)}&SigninToken={token}"
    )
