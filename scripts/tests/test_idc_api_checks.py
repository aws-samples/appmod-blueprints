"""State checks by API instead of page reading, where an API exists.

* before any page: the instance id is checked with sso-admin ListInstances;
* after the token dialog: the endpoint and token read from the page must answer SCIM
  ServiceProviderConfig (HTTP 200) before they are saved or used;
* after the SCIM export: every exported Keycloak user must be in the identity store
  (identitystore ListUsers), not only the one --verify-username names.

No AWS API configures or reads the identity source type (external IdP vs directory), so
the identity source switch itself stays checked on the page. Fakes stand in for boto3
and requests; a stub ``playwright.async_api`` is used when it is not installed.
"""

import ast
import asyncio
import json
import sys
import types

import pytest

pytest.importorskip("tenacity")

try:
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw = types.ModuleType("playwright")
    _api = types.ModuleType("playwright.async_api")
    _api.async_playwright = None
    _pw.async_api = _api
    sys.modules["playwright"] = _pw
    sys.modules["playwright.async_api"] = _api

from idc import orchestrator, scim  # noqa: E402

ARN = "arn:aws:sso:::instance/ssoins-0000000000000000"


class FakeSso:
    def __init__(self, ids=("ssoins-0000000000000000",)):
        self.ids = ids

    def list_instances(self):
        return {
            "Instances": [
                {"InstanceArn": f"arn:aws:sso:::instance/{i}", "IdentityStoreId": "d-0000000000"}
                for i in self.ids
            ]
        }


class FakeIds:
    def __init__(self, present):
        self.present = set(present)
        self.calls = []

    def list_users(self, IdentityStoreId, Filters):
        name = Filters[0]["AttributeValue"]
        self.calls.append((IdentityStoreId, name))
        return {"Users": [{"UserName": name}] if name in self.present else []}


def test_find_instance_matches_the_id_at_the_end_of_the_arn():
    inst = scim.find_instance("us-west-2", "ssoins-0000000000000000", sso=FakeSso())
    assert inst["InstanceArn"] == ARN


def test_find_instance_fails_on_an_unknown_id():
    with pytest.raises(RuntimeError, match="ssoins-1111 not found in us-west-2"):
        scim.find_instance("us-west-2", "ssoins-1111", sso=FakeSso())
    # a prefix of the real id is not a match
    with pytest.raises(RuntimeError):
        scim.find_instance("us-west-2", "ssoins-00000", sso=FakeSso())


def test_users_provisioned_lists_every_missing_user():
    ids = FakeIds(["user1", "user2"])
    with pytest.raises(RuntimeError) as ei:
        scim.verify_users_provisioned(
            "us-west-2", "ssoins-0000000000000000", ["user1", "user2", "user3", "grafana"],
            sso=FakeSso(), ids=ids,
        )
    assert "2 of 4" in str(ei.value) and "['user3', 'grafana']" in str(ei.value)
    assert [c[1] for c in ids.calls] == ["user1", "user2", "user3", "grafana"]
    assert {c[0] for c in ids.calls} == {"d-0000000000"}


def test_users_provisioned_passes_when_all_are_present():
    assert scim.verify_users_provisioned(
        "us-west-2", "ssoins-0000000000000000", ["user1"], sso=FakeSso(), ids=FakeIds(["user1"])
    )


class Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body if body is not None else {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


@pytest.mark.parametrize(
    "code,match",
    [(401, "not the access token"), (403, "not the access token"), (404, "not a SCIM v2 endpoint")],
)
def test_scim_token_check_rejects_what_the_endpoint_refuses(monkeypatch, code, match):
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, auth=headers["Authorization"])
        return Resp(code)

    monkeypatch.setattr(scim.requests, "get", get)
    with pytest.raises(RuntimeError, match=match):
        scim.verify_scim_token("https://scim.example.invalid/x/scim/v2/", "tok")
    assert seen == {
        "url": "https://scim.example.invalid/x/scim/v2/ServiceProviderConfig",
        "auth": "Bearer tok",
    }


def test_scim_token_check_accepts_200(monkeypatch):
    monkeypatch.setattr(scim.requests, "get", lambda url, headers, timeout: Resp(200))
    assert scim.verify_scim_token("https://scim.example.invalid/x/scim/v2", "tok")


def test_scim_data_is_saved_only_after_the_api_check(tmp_path):
    out = tmp_path / "scim-data.json"

    def refuse(endpoint, token):
        raise RuntimeError("SCIM endpoint refused the token read from the console (HTTP 401)")

    with pytest.raises(RuntimeError) as ei:
        orchestrator.persist_scim_data("https://e", "t", path=str(out), verify=refuse)
    assert "may have been generated but not read" in str(ei.value)  # the unread-token hint
    assert not out.exists()

    calls = []
    data = orchestrator.persist_scim_data(
        "https://e", "t", path=str(out), verify=lambda e, t: calls.append((e, t))
    )
    assert calls == [("https://e", "t")]
    assert json.loads(out.read_text()) == data == {"endpoint": "https://e", "token": "t"}


def test_export_returns_every_keycloak_username(monkeypatch):
    kc_users = [{"id": "k1", "username": "user1"}, {"id": "k2", "username": "user2"}]

    def get(url, headers=None, verify=None):
        if url.endswith("/Users"):
            return Resp(200, {"Resources": [{"userName": "user1", "id": "a1"}]})
        if url.endswith("/Groups"):
            return Resp(200, {"Resources": []})
        if "/users?" in url:
            return Resp(200, kc_users)
        return Resp(200, [])

    monkeypatch.setattr(scim, "keycloak_token", lambda base, pw: "kc")
    monkeypatch.setattr(scim.requests, "get", get)
    monkeypatch.setattr(scim.requests, "post", lambda url, headers, json: Resp(201, {"id": "a2"}))
    assert scim.export_to_aws_scim("kc.example.invalid", "pw", "https://s/scim/v2", "t") == [
        "user1",
        "user2",
    ]


def test_export_and_verify_checks_the_exported_users_then_federation(monkeypatch):
    calls = []
    monkeypatch.setattr(orchestrator, "export_to_aws_scim", lambda *a: ["user1", "user2"])
    monkeypatch.setattr(
        orchestrator, "verify_users_provisioned", lambda r, i, u: calls.append(("users", r, i, u))
    )
    monkeypatch.setattr(
        orchestrator, "verify_federation_active",
        lambda r, expected_username: calls.append(("federation", expected_username)),
    )
    orchestrator.export_and_verify(
        "us-west-2", "ssoins-x", "kc", "pw", {"endpoint": "e", "token": "t"}, "user1"
    )
    assert calls == [
        ("users", "us-west-2", "ssoins-x", ["user1", "user2"]),
        ("federation", "user1"),
    ]


def test_scim_only_runs_the_api_checks(monkeypatch, tmp_path):
    data = tmp_path / "scim-data.json"
    data.write_text(json.dumps({"endpoint": "e", "token": "t"}))
    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(data))
    calls = []
    monkeypatch.setattr(orchestrator, "export_and_verify", lambda *a: calls.append(a))
    asyncio.run(
        orchestrator.configure_identity_center(
            "us-west-2", "kc", "ssoins-x", "pw", scim_only=True, verify_username="user1"
        )
    )
    assert calls == [("us-west-2", "ssoins-x", "kc", "pw", {"endpoint": "e", "token": "t"}, "user1")]


def test_a_wrong_instance_stops_before_any_browser(monkeypatch):
    started = []

    def missing(region, instance_id):
        raise RuntimeError(f"IAM Identity Center instance {instance_id} not found")

    monkeypatch.setattr(orchestrator, "find_instance", missing)
    monkeypatch.setattr(orchestrator, "ensure_playwright_browsers", lambda: started.append(1))
    with pytest.raises(RuntimeError, match="ssoins-x not found"):
        asyncio.run(orchestrator.configure_identity_center("us-west-2", "kc", "ssoins-x", "pw"))
    assert started == []


def test_the_browser_path_uses_the_api_checks():
    fn = next(
        n for n in ast.walk(ast.parse(open(orchestrator.__file__).read()))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    calls = [
        ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)
    ]
    assert calls.count("export_and_verify") == 2  # --scim-only and step 12
    assert calls.count("persist_scim_data") == 1  # step 10
    assert calls.count("find_instance") == 1
    assert "export_to_aws_scim" not in calls and "verify_federation_active" not in calls
    assert "json.dump" not in calls  # the SCIM data is only written after the check
