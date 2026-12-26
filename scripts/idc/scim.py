"""SCIM export of Keycloak users/groups into AWS IAM Identity Center, plus a
post-configuration assertion that federation is actually active.
"""

from __future__ import annotations

import sys
import time

import boto3
import requests

from .constants import KEYCLOAK_REALM
from .keycloak import keycloak_token


def export_to_aws_scim(keycloak_dns, keycloak_password, scim_endpoint, scim_token):
    """Export Keycloak users and groups to AWS IAM Identity Center via SCIM."""
    kc_base = f"https://{keycloak_dns}/keycloak"
    realm = KEYCLOAK_REALM
    token = keycloak_token(kc_base, keycloak_password)
    kc_headers = {"Authorization": f"Bearer {token}"}
    scim_headers = {"Authorization": f"Bearer {scim_token}", "Content-Type": "application/json"}

    existing_users = (
        requests.get(f"{scim_endpoint}/Users", headers=scim_headers).json().get("Resources", [])
    )
    aws_user_map = {u["userName"]: u["id"] for u in existing_users}

    kc_user_map = {}
    usernames = []
    for u in requests.get(
        f"{kc_base}/admin/realms/{realm}/users?max=1000", headers=kc_headers, verify=False
    ).json():
        username = u.get("username", "")
        usernames.append(username)
        if username in aws_user_map:
            print(f"User already exists: {username}", file=sys.stderr)
            kc_user_map[u["id"]] = aws_user_map[username]
            continue
        first = u.get("firstName") or ""
        last = u.get("lastName") or ""
        payload = {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
            "userName": username,
            "displayName": f"{first} {last}".strip() or username,
            "name": {"givenName": first, "familyName": last},
            "emails": [{"value": u.get("email", f"{username}@example.com"), "primary": True}],
            "active": u.get("enabled", True),
        }
        resp = requests.post(f"{scim_endpoint}/Users", headers=scim_headers, json=payload)
        if resp.status_code == 201:
            kc_user_map[u["id"]] = resp.json()["id"]
            print(f"Exported user: {username}", file=sys.stderr)
        else:
            print(
                f"Failed to export user {username}: {resp.status_code} {resp.text[:200]}",
                file=sys.stderr,
            )

    existing_groups = (
        requests.get(f"{scim_endpoint}/Groups", headers=scim_headers).json().get("Resources", [])
    )
    aws_group_map = {g["displayName"]: g["id"] for g in existing_groups}

    for g in requests.get(
        f"{kc_base}/admin/realms/{realm}/groups?max=1000", headers=kc_headers, verify=False
    ).json():
        name = g.get("name", "")
        members = [
            {"value": kc_user_map[m["id"]]}
            for m in requests.get(
                f"{kc_base}/admin/realms/{realm}/groups/{g['id']}/members",
                headers=kc_headers,
                verify=False,
            ).json()
            if m["id"] in kc_user_map
        ]
        if name in aws_group_map:
            if not members:
                continue
            patch = {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "add", "path": "members", "value": members}],
            }
            resp = requests.patch(
                f"{scim_endpoint}/Groups/{aws_group_map[name]}", headers=scim_headers, json=patch
            )
            if resp.status_code in (200, 204):
                print(f"Updated group members: {name}", file=sys.stderr)
            else:
                print(
                    f"Failed to update group {name}: {resp.status_code} {resp.text[:200]}",
                    file=sys.stderr,
                )
        else:
            payload = {
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                "displayName": name,
                "members": members,
            }
            resp = requests.post(f"{scim_endpoint}/Groups", headers=scim_headers, json=payload)
            if resp.status_code == 201:
                print(f"Exported group: {name}", file=sys.stderr)
            else:
                print(
                    f"Failed to export group {name}: {resp.status_code} {resp.text[:200]}",
                    file=sys.stderr,
                )
    return usernames


INSTANCE_ID_PREFIX = "ssoins-"


def bare_instance_id(instance_id):
    """``instance_id`` without its ARN path or ``ssoins-`` prefix, as the console URL uses it.

    ``workshop/Taskfile.yaml`` and ``hack/.bashrc.d/ssm-setup-ide-logs.sh`` pass the id
    stripped of the prefix (``sed 's/^ssoins-//'``); the ARN ends with ``ssoins-<id>``, and
    the manual recovery may pass the whole ARN. All three forms give the same bare id.
    """
    instance_id = (instance_id or "").strip().rsplit("/", 1)[-1]
    if instance_id.startswith(INSTANCE_ID_PREFIX):
        return instance_id[len(INSTANCE_ID_PREFIX):]
    return instance_id


def find_instance(region, instance_id, sso=None):
    """The sso-admin instance whose ARN ends with ``instance_id``; raise when absent.

    ``instance_id`` may be the bare id (what the callers pass), the ``ssoins-`` id or the
    instance ARN: all forms compare equal, and only the whole id matches, never a prefix
    of another one.
    Checked by API before the console is driven, so a wrong --instance-id stops the run
    before any page is opened (sso:ListInstances, already used by the federation check).
    """
    sso = sso or boto3.client("sso-admin", region_name=region)
    wanted = bare_instance_id(instance_id)
    listed = 0
    for inst in _pages(sso.list_instances, "Instances"):
        listed += 1
        if wanted and bare_instance_id(inst.get("InstanceArn")) == wanted:
            return inst
    raise RuntimeError(
        f"IAM Identity Center instance {instance_id} not found in {region} "
        f"({listed} instance(s) listed): check --instance-id and --region"
    )


def _pages(call, key, **kwargs):
    """Every item under ``key`` of a paginated list call, following NextToken to the end.

    The generator stops being read once the caller has what it needs, so no page is
    requested past the one holding the match.
    """
    token = None
    while True:
        page = call(**kwargs, **({"NextToken": token} if token else {}))
        yield from page.get(key) or []
        token = page.get("NextToken")
        if not token:
            return


def _users_named(ids, identity_store_id, username):
    """The identity store users named ``username``, read across every ListUsers page.

    A filtered ListUsers can still answer an empty page with a NextToken; stop at the
    first page that holds the user.
    """
    for user in _pages(ids.list_users, "Users", IdentityStoreId=identity_store_id,
                       Filters=[{"AttributePath": "UserName", "AttributeValue": username}]):
        return [user]
    return []


# A token used seconds after Generate token can answer 401 while it propagates; AWS
# documents 429 (ThrottlingException) and 5xx for ServiceProviderConfig. All of these,
# and a timeout or connection error, are retried before the token is called bad.
# 6 tries: 59 s of delays plus up to 15 s per try (the GET timeout), so up to about
# 2.5 min at worst when every try times out.
SCIM_CHECK_ATTEMPTS = 6
SCIM_CHECK_DELAYS = (2, 4, 8, 15, 30)  # seconds between attempts
_SCIM_RETRY_CODES = (401, 429)


def verify_scim_token(scim_endpoint, scim_token, timeout=15, attempts=SCIM_CHECK_ATTEMPTS,
                      delays=SCIM_CHECK_DELAYS, sleep=time.sleep):
    """Prove by API that the endpoint and token read from the console work.

    GET <endpoint>/ServiceProviderConfig with the bearer token must answer 200. A 401,
    429, 5xx, timeout or connection error is retried (``attempts`` tries); a 401 still
    there at the end means the string read from the dialog is not the token, a 403 means
    the same at once, any other answer is a wrong endpoint.
    """
    url = f"{scim_endpoint.rstrip('/')}/ServiceProviderConfig"
    last = None
    for i in range(attempts):
        if i:
            sleep(delays[min(i - 1, len(delays) - 1)])
        try:
            resp = requests.get(
                url, headers={"Authorization": f"Bearer {scim_token}"}, timeout=timeout
            )
        except requests.RequestException as e:
            last = f"{type(e).__name__}"
            continue
        code = resp.status_code
        if code == 200:
            return True
        if code in _SCIM_RETRY_CODES or code >= 500:
            last = f"HTTP {code}"
            continue
        if code == 403:
            raise RuntimeError(
                "SCIM endpoint refused the token read from the console (HTTP 403): "
                "the value read is not the access token"
            )
        raise RuntimeError(
            f"SCIM endpoint {scim_endpoint} answered HTTP {code} to "
            "ServiceProviderConfig: not a SCIM v2 endpoint"
        )
    if last == "HTTP 401":
        raise RuntimeError(
            f"SCIM endpoint refused the token read from the console (HTTP 401 after "
            f"{attempts} tries, up to about 2.5 min): the value read is not the access token"
        )
    raise RuntimeError(
        f"SCIM endpoint {scim_endpoint} did not answer ServiceProviderConfig after "
        f"{attempts} tries, up to about 2.5 min (last: {last})"
    )


# The identity store may list a user a few seconds after its SCIM POST (eventual
# consistency): users still missing are looked up again, 4 tries, 14 s of delays at most.
USERS_CHECK_ATTEMPTS = 4
USERS_CHECK_DELAYS = (2, 4, 8)  # seconds between attempts


def verify_users_provisioned(region, instance_id, usernames, sso=None, ids=None,
                             attempts=USERS_CHECK_ATTEMPTS, delays=USERS_CHECK_DELAYS,
                             sleep=time.sleep):
    """Prove by API that every Keycloak user exported by SCIM is in the identity store.

    The SCIM export only logs a failed user; this check fails the run instead, listing
    the missing users (identitystore:ListUsers, already used by the federation check).
    Users not listed yet are looked up again (``attempts`` tries) before the run fails.
    """
    inst = find_instance(region, instance_id, sso=sso)
    ids = ids or boto3.client("identitystore", region_name=region)
    missing = list(usernames)
    for i in range(attempts):
        if i:
            sleep(delays[min(i - 1, len(delays) - 1)])
        still = []
        for name in missing:
            if not _users_named(ids, inst["IdentityStoreId"], name):
                still.append(name)
        missing = still
        if not missing:
            break
    if missing:
        raise RuntimeError(
            f"SCIM export incomplete: {len(missing)} of {len(usernames)} Keycloak user(s) "
            f"missing from the identity store after {attempts} tries: {missing}"
        )
    print(f"✓ {len(usernames)} Keycloak user(s) present in the identity store.", file=sys.stderr)
    return True


def verify_federation_active(region: str, instance_id: str, expected_username: str = "user1",
                             sso=None, ids=None):
    """Assert the selected IDC instance is federated with an external IdP (SAML + SCIM).

    ``instance_id`` is the instance the run configured (any form ``find_instance``
    takes): its identity store is read, never the first instance the account lists.

    The browser automation can report success while the identity source silently
    reverted or SCIM never provisioned — the failure mode that let a broken
    ArgoCD SSO ship "green". This is a hard, AWS-side gate: it confirms the
    reference user was provisioned VIA SCIM (its ExternalIds carry a
    provisioning-tenant Issuer), which is only true when IDC's identity source is
    an external IdP with automatic provisioning enabled. A native IDC-directory
    user has no such ExternalIds. Raises on failure so the caller exits non-zero.
    """
    ids = ids or boto3.client("identitystore", region_name=region)
    identity_store_id = find_instance(region, instance_id, sso=sso)["IdentityStoreId"]

    users = _users_named(ids, identity_store_id, expected_username)
    if not users:
        raise RuntimeError(
            f"Federation verification FAILED: user '{expected_username}' not found in "
            f"identity store {identity_store_id}. SCIM provisioning did not run — IDC is "
            f"NOT federated with Keycloak."
        )

    external_ids = users[0].get("ExternalIds") or []
    provisioned = any("provisioningtenant" in (e.get("Issuer") or "") for e in external_ids)
    if not provisioned:
        raise RuntimeError(
            f"Federation verification FAILED: user '{expected_username}' exists but has no "
            f"SCIM provisioning-tenant ExternalId (ExternalIds={external_ids}). The identity "
            f"source is NOT an external IdP with automatic provisioning — IDC federation is "
            f"not effective."
        )

    print(
        f"✓ Federation verified: '{expected_username}' provisioned via SCIM "
        f"(external IdP active).",
        file=sys.stderr,
    )
    return True
