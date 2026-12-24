"""Round 11 (elamaran11's review of f8cec3178).

1. The manual resume flags (--scim-only, --keycloak-client-only) took a file saved with
   no binding (main's format, or before round 10). On a reused runner such a file can be
   another installation's, so both flags now require a binding equal to the run's
   (region, instance, provider) and refuse an unbound file, pointing to a full refresh.
2. ``find_instance`` read only the first ListInstances page: an instance listed on a
   later page was called absent. Every ListInstances and filtered ListUsers read in
   ``idc.scim`` now follows NextToken.
"""

import asyncio
import json

import pytest

pytest.importorskip("tenacity")

import test_idc_resume as resume  # noqa: E402  (installs the Playwright stub when needed)
from idc import orchestrator, scim  # noqa: E402

DATA = resume.DATA
BINDING = resume.BINDING

WANTED = "0000000000000000"
OTHER = "1111111111111111"


def _no_request(e, t):
    raise AssertionError("no SCIM request for an unbound token")


# --- 1. manual flags refuse an unbound file -----------------------------------------


@pytest.mark.parametrize("verified", [True, False, None])
def test_scim_only_refuses_an_unbound_token_before_any_request(tmp_path, verified):
    out = tmp_path / "scim-data.json"
    saved = dict(DATA)
    if verified is not None:
        saved["verified"] = verified
    out.write_text(json.dumps(saved))
    with pytest.raises(RuntimeError, match="no instance binding") as e:
        orchestrator.load_scim_data(str(out), verify=_no_request, binding=BINDING)
    assert "full refresh" in str(e.value)
    assert "without --scim-only or --keycloak-client-only" in str(e.value)
    assert json.loads(out.read_text()) == saved  # the file is left as it was


def test_scim_only_through_the_orchestrator_refuses_an_unbound_token(monkeypatch, tmp_path):
    out = tmp_path / "scim-data.json"
    out.write_text(json.dumps({**DATA, "verified": True}))
    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(out))
    monkeypatch.setattr(orchestrator, "verify_scim_token", _no_request)
    monkeypatch.setattr(orchestrator, "export_and_verify",
                        lambda *a: pytest.fail("exported with an unbound token"))
    with pytest.raises(RuntimeError, match="full refresh"):
        asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", WANTED, "pw", scim_only=True))


def test_scim_only_still_takes_this_run_token(tmp_path):
    out = tmp_path / "scim-data.json"
    out.write_text(json.dumps({**DATA, "binding": BINDING, "verified": True}))
    assert orchestrator.load_scim_data(str(out), verify=_no_request, binding=BINDING) == DATA


def test_keycloak_client_only_refuses_unbound_metadata(monkeypatch, tmp_path):
    metadata = tmp_path / "aws-id.xml"
    metadata.write_text("<EntityDescriptor/>")  # no .binding.json next to it: main's format
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(metadata))
    created = []
    monkeypatch.setattr(orchestrator, "create_keycloak_saml_client",
                        lambda *a: created.append(a))
    with pytest.raises(RuntimeError, match="no instance binding") as e:
        asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", WANTED, "pw", keycloak_client_only=True))
    assert "full refresh" in str(e.value)
    assert created == []
    orchestrator.bind_metadata(str(metadata), BINDING)
    assert asyncio.run(orchestrator.configure_identity_center(
        "us-west-2", "kc", WANTED, "pw", keycloak_client_only=True)) == {"keycloak_client": "ok"}
    assert len(created) == 1


@pytest.mark.parametrize("saved", [
    pytest.param(None, id="unbound"),
    pytest.param({"unreadable": True}, id="unreadable"),
    pytest.param(WANTED, id="not-an-object"),
    pytest.param({**BINDING, "region": "eu-west-1"}, id="another-region"),
    pytest.param({**BINDING, "instance_id": OTHER}, id="another-instance"),
    pytest.param({**BINDING, "provider": "another-idp"}, id="another-provider"),
])
def test_check_manual_binding_takes_only_an_equal_binding(saved):
    with pytest.raises(RuntimeError, match="full refresh"):
        orchestrator.check_manual_binding(saved, BINDING, "The file")
    assert orchestrator.check_manual_binding(dict(BINDING), BINDING, "The file") is None


# --- 2. ListInstances and ListUsers follow NextToken --------------------------------


class PagedSso:
    """ListInstances answers one instance per page; the wanted one is on the last page."""

    def __init__(self, ids=(OTHER, WANTED)):
        self.ids = list(ids)
        self.tokens = []

    def list_instances(self, **kw):
        self.tokens.append(kw.get("NextToken"))
        i = int(kw.get("NextToken") or 0)
        page = {"Instances": [{
            "InstanceArn": f"arn:aws:sso:::instance/ssoins-{self.ids[i]}",
            "IdentityStoreId": f"d-{self.ids[i][:10]}",
        }]}
        if i + 1 < len(self.ids):
            page["NextToken"] = str(i + 1)
        return page


class PagedIds:
    """Filtered ListUsers answers an empty first page with a NextToken, then the user."""

    def __init__(self, present=("user1",)):
        self.present = set(present)
        self.calls = []

    def list_users(self, IdentityStoreId, Filters, **kw):
        name = Filters[0]["AttributeValue"]
        self.calls.append((IdentityStoreId, name, kw.get("NextToken")))
        if not kw.get("NextToken"):
            return {"Users": [], "NextToken": "p2"}
        users = [{"UserName": name, "ExternalIds": [
            {"Issuer": "https://scim.example.invalid/provisioningtenant/x", "Id": "1"}]}]
        return {"Users": users if name in self.present else []}


@pytest.mark.parametrize("given", [WANTED, f"ssoins-{WANTED}",
                                   f"arn:aws:sso:::instance/ssoins-{WANTED}"])
def test_find_instance_reads_the_second_page(given):
    sso = PagedSso()
    inst = scim.find_instance("us-west-2", given, sso=sso)
    assert inst["IdentityStoreId"] == "d-0000000000"
    assert sso.tokens == [None, "1"]


def test_find_instance_stops_at_the_page_holding_the_match():
    sso = PagedSso(ids=(WANTED, OTHER, "2222222222222222"))
    scim.find_instance("us-west-2", WANTED, sso=sso)
    assert sso.tokens == [None]


def test_find_instance_reads_every_page_before_calling_it_absent():
    sso = PagedSso(ids=(OTHER, "2222222222222222", "3333333333333333"))
    with pytest.raises(RuntimeError, match=r"not found .*\(3 instance\(s\) listed\)"):
        scim.find_instance("us-west-2", WANTED, sso=sso)
    assert sso.tokens == [None, "1", "2"]


def test_federation_check_reads_the_instance_and_user_on_later_pages():
    ids = PagedIds()
    assert scim.verify_federation_active("us-west-2", WANTED, "user1", sso=PagedSso(), ids=ids)
    assert ids.calls == [("d-0000000000", "user1", None), ("d-0000000000", "user1", "p2")]


def test_users_check_reads_later_pages():
    ids = PagedIds(present=("user1", "user2"))
    assert scim.verify_users_provisioned("us-west-2", WANTED, ["user1", "user2"],
                                         sso=PagedSso(), ids=ids, sleep=lambda s: None)
    # every user is found on its second page, on the first try
    assert len(ids.calls) == 4


def test_users_check_still_fails_on_a_user_absent_from_every_page():
    ids = PagedIds(present=("user1",))
    with pytest.raises(RuntimeError, match=r"\['user2'\]"):
        scim.verify_users_provisioned("us-west-2", WANTED, ["user1", "user2"],
                                      sso=PagedSso(), ids=ids, attempts=2, delays=(0,),
                                      sleep=lambda s: None)
