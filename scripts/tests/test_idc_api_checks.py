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


def _taskfile_instance_id(arn):
    """The id workshop/Taskfile.yaml passes (IDC_INSTANCE_ID), by running its own sh: line."""
    import os
    import subprocess

    taskfile = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "workshop", "Taskfile.yaml",
    )
    lines = open(taskfile).read().splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.strip() == "IDC_INSTANCE_ID:")
    cmd = lines[i + 1].strip()
    assert cmd.startswith("sh: ") and "{{.IDC_INSTANCE_ARN}}" in cmd, cmd
    cmd = cmd[len("sh: "):].replace("{{.IDC_INSTANCE_ARN}}", arn)
    return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                          check=True).stdout.strip()


def test_find_instance_accepts_the_bare_id_the_callers_pass():
    # Pre-review r4 Blocking 1: workshop/Taskfile.yaml and ssm-setup-ide-logs.sh strip
    # the ssoins- prefix; the ARN keeps it. Both forms must find the instance.
    arn_id = "ssoins-0123abcdef456789"
    sso = FakeSso(ids=("ssoins-1111111111111111", arn_id))
    bare = _taskfile_instance_id(f"arn:aws:sso:::instance/{arn_id}")
    assert bare == "0123abcdef456789"
    assert scim.find_instance("us-west-2", bare, sso=sso)["InstanceArn"].endswith(arn_id)
    assert scim.find_instance("us-west-2", arn_id, sso=sso)["InstanceArn"].endswith(arn_id)


def test_find_instance_accepts_the_instance_arn():
    # Pre-review r5 Correctness 1: the manual recovery passes --instance-id <instance-arn>.
    arn_id = "ssoins-0123abcdef456789"
    sso = FakeSso(ids=("ssoins-1111111111111111", arn_id))
    arn = f"arn:aws:sso:::instance/{arn_id}"
    assert scim.find_instance("us-west-2", arn, sso=sso)["InstanceArn"] == arn
    assert scim.find_instance("us-west-2", f" {arn} ", sso=sso)["InstanceArn"] == arn
    for form in ("0123abcdef456789", arn_id, arn):
        assert scim.bare_instance_id(form) == "0123abcdef456789"


def test_find_instance_never_matches_another_instance():
    sso = FakeSso(ids=("ssoins-0123abcdef456789",))
    for other in ("0123abcdef45678", "123abcdef456789", "ssoins-0123abcdef45678",
                  "0123abcdef4567896", "", "ssoins-"):
        for form in (other, f"arn:aws:sso:::instance/{other}",
                     f"arn:aws:sso:::instance/ssoins-{other.replace('ssoins-', '')}"):
            if form.endswith("ssoins-0123abcdef456789"):
                continue
            with pytest.raises(RuntimeError, match="not found"):
                scim.find_instance("us-west-2", form, sso=sso)
    # an ARN ending with the right id but for another instance path is still only the id
    with pytest.raises(RuntimeError, match="not found"):
        scim.find_instance("us-west-2", "arn:aws:sso:::instance/ssoins-0123abcdef456789/x", sso=sso)


def test_users_provisioned_accepts_the_bare_id():
    ids = FakeIds(["user1"])
    assert scim.verify_users_provisioned(
        "us-west-2", "0000000000000000", ["user1"], sso=FakeSso(), ids=ids
    )


def test_find_instance_fails_on_an_unknown_id():
    with pytest.raises(RuntimeError, match="ssoins-1111 not found in us-west-2"):
        scim.find_instance("us-west-2", "ssoins-1111", sso=FakeSso())
    # a prefix of the real id is not a match
    with pytest.raises(RuntimeError):
        scim.find_instance("us-west-2", "ssoins-00000", sso=FakeSso())


def test_users_provisioned_lists_every_missing_user():
    ids = FakeIds(["user1", "user2"])
    slept = []
    with pytest.raises(RuntimeError) as ei:
        scim.verify_users_provisioned(
            "us-west-2", "ssoins-0000000000000000", ["user1", "user2", "user3", "grafana"],
            sso=FakeSso(), ids=ids, sleep=slept.append,
        )
    assert "2 of 4" in str(ei.value) and "['user3', 'grafana']" in str(ei.value)
    # the present users are read once; only the missing ones are looked up again
    assert [c[1] for c in ids.calls] == ["user1", "user2"] + ["user3", "grafana"] * 4
    assert {c[0] for c in ids.calls} == {"d-0000000000"}
    assert slept == [2, 4, 8]  # bounded: 4 tries, 14 s of delays


class LateIds(FakeIds):
    """A user listed only from the second ListUsers on (eventual consistency)."""

    def __init__(self, late):
        super().__init__([])
        self.late = late

    def list_users(self, IdentityStoreId, Filters):
        out = super().list_users(IdentityStoreId, Filters)
        self.present |= set(self.late)
        return out


def test_users_provisioned_waits_for_a_user_listed_late():
    # Pre-review r5 Smaller 6: one ListUsers right after the SCIM POSTs could miss a user.
    ids, slept = LateIds(["user1"]), []
    assert scim.verify_users_provisioned(
        "us-west-2", "0000000000000000", ["user1"], sso=FakeSso(), ids=ids, sleep=slept.append
    )
    assert [c[1] for c in ids.calls] == ["user1", "user1"] and slept == [2]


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


NO_SLEEP = {"sleep": lambda s: None}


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
        scim.verify_scim_token("https://scim.example.invalid/x/scim/v2/", "tok", **NO_SLEEP)
    assert seen == {
        "url": "https://scim.example.invalid/x/scim/v2/ServiceProviderConfig",
        "auth": "Bearer tok",
    }


def test_scim_token_check_accepts_200(monkeypatch):
    monkeypatch.setattr(scim.requests, "get", lambda url, headers, timeout: Resp(200))
    assert scim.verify_scim_token("https://scim.example.invalid/x/scim/v2", "tok")


def _sequence(monkeypatch, answers):
    calls = []

    def get(url, headers, timeout):
        a = answers[min(len(calls), len(answers) - 1)]
        calls.append(a)
        if isinstance(a, Exception):
            raise a
        return Resp(a)

    monkeypatch.setattr(scim.requests, "get", get)
    return calls


@pytest.mark.parametrize(
    "first", [429, 500, 503, 401, scim.requests.Timeout("t"), scim.requests.ConnectionError("c")]
)
def test_scim_token_check_retries_a_transient_answer(monkeypatch, first):
    # Pre-review r4 Correctness 3: a 429, 5xx, timeout, or a 401 while a new token
    # propagates, must not discard the token at the first try.
    calls = _sequence(monkeypatch, [first, first, 200])
    sleeps = []
    assert scim.verify_scim_token("https://e/scim/v2", "t", sleep=sleeps.append)
    assert len(calls) == 3 and sleeps == [2, 4]


def test_scim_token_check_gives_up_on_a_401_that_stays(monkeypatch):
    calls = _sequence(monkeypatch, [401])
    with pytest.raises(RuntimeError, match="HTTP 401 after 6 tries.*not the access token"):
        scim.verify_scim_token("https://e/scim/v2", "t", **NO_SLEEP)
    assert len(calls) == 6


def test_scim_token_check_gives_up_on_a_5xx_that_stays(monkeypatch):
    calls = _sequence(monkeypatch, [503])
    with pytest.raises(RuntimeError, match="did not answer.*last: HTTP 503"):
        scim.verify_scim_token("https://e/scim/v2", "t", **NO_SLEEP)
    assert len(calls) == 6


def test_scim_token_check_total_wait_is_about_a_minute():
    assert 45 <= sum(scim.SCIM_CHECK_DELAYS[: scim.SCIM_CHECK_ATTEMPTS - 1]) <= 90


def test_scim_token_check_worst_case_wording_counts_the_timeouts():
    # Pre-review r5 Smaller 3: 59 s of delays plus a 15 s timeout per try is ~2.5 min.
    import inspect

    timeout = inspect.signature(scim.verify_scim_token).parameters["timeout"].default
    worst = scim.SCIM_CHECK_ATTEMPTS * timeout + sum(
        scim.SCIM_CHECK_DELAYS[: scim.SCIM_CHECK_ATTEMPTS - 1]
    )
    assert 140 <= worst <= 160
    src = open(scim.__file__).read()
    assert "about 60 s" not in src and "up to about\n# 2.5 min" in src
    assert src.count("up to about 2.5 min") == 2  # both give-up messages


def _mode(p):
    import os
    import stat

    return stat.S_IMODE(os.stat(p).st_mode)


def test_scim_data_is_kept_owner_only_even_when_the_check_fails(tmp_path):
    out = tmp_path / "scim-data.json"

    def refuse(endpoint, token):
        raise RuntimeError("SCIM endpoint refused the token read from the console (HTTP 401)")

    with pytest.raises(RuntimeError) as ei:
        orchestrator.persist_scim_data("https://e", "t", path=str(out), verify=refuse)
    assert "kept, unverified" in str(ei.value) and "--scim-only" in str(ei.value)
    assert "t" not in str(ei.value).split("; ")[0].split()  # the token is not in the error
    assert json.loads(out.read_text()) == {"endpoint": "https://e", "token": "t", "verified": False}
    assert _mode(out) == 0o600

    calls = []
    data = orchestrator.persist_scim_data(
        "https://e", "t", path=str(out), verify=lambda e, t: calls.append((e, t))
    )
    assert calls == [("https://e", "t")]
    assert data == {"endpoint": "https://e", "token": "t"}
    assert json.loads(out.read_text()) == {**data, "verified": True}


def test_scim_data_file_is_0600_under_umask_022_and_over_a_0644_file(tmp_path):
    import os

    old = os.umask(0o022)
    try:
        new = tmp_path / "new.json"
        orchestrator.persist_scim_data("https://e", "t", path=str(new), verify=lambda e, t: None)
        assert _mode(new) == 0o600
        existing = tmp_path / "old.json"
        existing.write_text("{}")
        os.chmod(existing, 0o644)
        orchestrator.persist_scim_data(
            "https://e", "t", path=str(existing), verify=lambda e, t: None
        )
        assert _mode(existing) == 0o600
    finally:
        os.umask(old)


def test_scim_data_never_follows_a_planted_symlink(tmp_path):
    import os

    target = tmp_path / "elsewhere"
    target.write_text("keep")
    link = tmp_path / "scim-data.json"
    os.symlink(target, link)
    with pytest.raises(OSError):
        orchestrator.persist_scim_data("https://e", "t", path=str(link), verify=lambda e, t: None)
    assert target.read_text() == "keep"


def test_scim_only_rechecks_a_token_saved_unverified(tmp_path):
    p = tmp_path / "scim-data.json"
    p.write_text(json.dumps({"endpoint": "e", "token": "t", "verified": False}))
    calls = []
    assert orchestrator.load_scim_data(str(p), verify=lambda e, t: calls.append((e, t))) == {
        "endpoint": "e", "token": "t",
    }
    assert calls == [("e", "t")]
    assert json.loads(p.read_text())["verified"] is True

    def refuse(e, t):
        raise RuntimeError("HTTP 401")

    p.write_text(json.dumps({"endpoint": "e", "token": "t", "verified": False}))
    with pytest.raises(RuntimeError, match="kept, unverified"):
        orchestrator.load_scim_data(str(p), verify=refuse)
    # a file saved before r5 (no "verified" key) or verified is not checked again
    p.write_text(json.dumps({"endpoint": "e", "token": "t"}))
    assert orchestrator.load_scim_data(str(p), verify=refuse) == {"endpoint": "e", "token": "t"}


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
        lambda r, i, expected_username: calls.append(("federation", r, i, expected_username)),
    )
    orchestrator.export_and_verify(
        "us-west-2", "ssoins-x", "kc", "pw", {"endpoint": "e", "token": "t"}, "user1"
    )
    assert calls == [
        ("users", "us-west-2", "ssoins-x", ["user1", "user2"]),
        ("federation", "us-west-2", "ssoins-x", "user1"),  # the selected instance
    ]


def test_scim_only_runs_the_api_checks(monkeypatch, tmp_path):
    data = tmp_path / "scim-data.json"
    # bound to this run's instance: --scim-only refuses an unbound file (round 11)
    data.write_text(json.dumps({"endpoint": "e", "token": "t", "binding":
                                orchestrator.cache_binding("us-west-2", "0123abcdef456789")}))
    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(data))
    calls = []
    monkeypatch.setattr(orchestrator, "export_and_verify", lambda *a: calls.append(a))
    for given in ("0123abcdef456789", "ssoins-0123abcdef456789",
                  "arn:aws:sso:::instance/ssoins-0123abcdef456789"):
        asyncio.run(
            orchestrator.configure_identity_center(
                "us-west-2", "kc", given, "pw", scim_only=True, verify_username="user1"
            )
        )
    # normalised once at the entry: the bare id, whatever form the operator gave
    assert calls == [
        ("us-west-2", "0123abcdef456789", "kc", "pw", {"endpoint": "e", "token": "t"}, "user1")
    ] * 3


def test_a_wrong_instance_stops_before_any_browser(monkeypatch):
    started = []

    def missing(region, instance_id):
        raise RuntimeError(f"IAM Identity Center instance {instance_id} not found")

    monkeypatch.setattr(orchestrator, "find_instance", missing)
    monkeypatch.setattr(orchestrator, "ensure_playwright_browsers", lambda: started.append(1))
    # the browser path gets the bare id too (the console settings URL is built from it)
    with pytest.raises(RuntimeError, match="instance 0123abcdef456789 not found"):
        asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", "arn:aws:sso:::instance/ssoins-0123abcdef456789", "pw"))
    assert started == []


def test_settings_url_is_built_after_the_id_is_normalised():
    fn = next(
        n for n in ast.walk(ast.parse(open(orchestrator.__file__).read()))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    first = ast.unparse(fn.body[0])
    assert first == "instance_id = bare_instance_id(instance_id)", first


def test_the_browser_path_uses_the_api_checks():
    fn = next(
        n for n in ast.walk(ast.parse(open(orchestrator.__file__).read()))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "configure_identity_center"
    )
    calls = [
        ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)
    ]
    assert calls.count("export_and_verify") == 1  # --scim-only
    assert calls.count("finish_federation") == 2  # a resumed retry and steps 11-13
    assert calls.count("persist_scim_data") == 1  # step 10
    assert calls.count("find_instance") == 1
    assert "export_to_aws_scim" not in calls and "verify_federation_active" not in calls
    assert "json.dump" not in calls and "json.load" not in calls  # via persist/load_scim_data
    assert calls.count("load_scim_data") == 1  # --scim-only
