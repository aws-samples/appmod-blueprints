"""Round 10 (elamaran11's review of 6f88de770): saved files and API checks follow the
selected IdC instance.

1. The resume after a switched identity source took the AWS SAML metadata and the SCIM
   token saved at fixed /tmp paths without knowing whose they were. On a reused runner
   they can belong to an earlier installation, whose token still answers its own SCIM
   endpoint, so the users would be provisioned there. Both files now carry the region,
   instance and provider they were saved for (``cache_binding``); a resume takes them
   only for the same binding, and fetches them again otherwise.
2. The final federation check read the first instance the account lists. It now reads
   the identity store of the instance the run configured.

The orchestrator runs against the fake browser of test_idc_resume: step 9 (Generate
token) starts with an Escape key press, so ``"step 9"`` means a new token would be made.
"""

import asyncio
import json
import os

import pytest

pytest.importorskip("tenacity")

import test_idc_resume as resume  # noqa: E402  (installs the Playwright stub when needed)
from idc import orchestrator, scim  # noqa: E402
from idc.provisioning import PROVIDER_NAME  # noqa: E402

DATA = resume.DATA
BINDING = resume.BINDING
OTHER_INSTANCE = orchestrator.cache_binding("us-west-2", "1111111111111111")
OTHER_PROVIDER = {**BINDING, "provider": "another-idp"}
OTHER_REGION = orchestrator.cache_binding("eu-west-1", "0000000000000000")


def test_the_binding_is_the_region_the_bare_instance_and_the_provider():
    expected = {"region": "us-west-2", "instance_id": "0000000000000000",
                "provider": PROVIDER_NAME}
    for given in ("0000000000000000", "ssoins-0000000000000000",
                  "arn:aws:sso:::instance/ssoins-0000000000000000"):
        assert orchestrator.cache_binding("us-west-2", given) == expected


# --- 1. the SCIM token saved by an earlier run --------------------------------------


@pytest.mark.parametrize(
    "binding",
    [
        pytest.param(OTHER_INSTANCE, id="another-instance"),
        pytest.param(OTHER_PROVIDER, id="another-provider"),
        pytest.param(OTHER_REGION, id="another-region"),
        pytest.param(None, id="no-binding-earlier-version"),
        pytest.param("0000000000000000", id="binding-not-an-object"),
    ],
)
def test_a_token_saved_for_another_installation_is_never_used(monkeypatch, tmp_path, binding):
    saved = {**DATA, "verified": True}
    if binding is not None:
        saved["binding"] = binding
    result, calls = resume._run(monkeypatch, tmp_path, saved)
    # a new token is generated for this instance; the saved one is not even sent to its
    # SCIM endpoint (it would answer 200 there), and nothing is provisioned with it
    assert result == "step 9"
    assert calls == []


def test_the_same_instance_still_resumes_without_a_second_token(monkeypatch, tmp_path):
    # Round 7 path: a run that failed after its token was checked, on the same runner and
    # instance, finishes with that token. Step 9 (Generate token) never runs.
    result, calls = resume._run(monkeypatch, tmp_path, {**DATA, "binding": BINDING,
                                                        "verified": True})
    assert result == DATA
    assert calls == [("verify", DATA["endpoint"], "t"), ("client",), ("export", DATA)]


def test_step_10_saves_the_token_with_the_binding(tmp_path):
    out = tmp_path / "scim-data.json"
    data = orchestrator.persist_scim_data(
        "https://e", "t", path=str(out), verify=lambda e, t: None, binding=BINDING
    )
    assert data == {"endpoint": "https://e", "token": "t"}
    assert json.loads(out.read_text()) == {**data, "binding": BINDING, "verified": True}
    # what step 10 saves is what a resume of the same instance takes
    assert orchestrator.resume_scim_data(BINDING, str(out), verify=lambda e, t: None) == data
    assert orchestrator.resume_scim_data(OTHER_INSTANCE, str(out),
                                         verify=lambda e, t: None) is None


def test_step_10_passes_the_run_binding():
    src = open(orchestrator.__file__).read()
    assert "persist_scim_data(scim_endpoint, scim_token, binding=binding)" in src
    assert "binding = cache_binding(region, instance_id)" in src


def test_a_token_kept_unverified_keeps_its_binding_once_checked(tmp_path):
    out = tmp_path / "scim-data.json"

    def refuse(e, t):
        raise RuntimeError("HTTP 401")

    with pytest.raises(RuntimeError):
        orchestrator.persist_scim_data("https://e", "t", path=str(out), verify=refuse,
                                       binding=BINDING)
    assert json.loads(out.read_text())["binding"] == BINDING
    orchestrator.load_scim_data(str(out), verify=lambda e, t: None, binding=BINDING)
    saved = json.loads(out.read_text())
    assert saved["verified"] is True and saved["binding"] == BINDING


def test_scim_only_refuses_another_instance_token_before_any_request(tmp_path):
    out = tmp_path / "scim-data.json"
    out.write_text(json.dumps({**DATA, "binding": OTHER_INSTANCE, "verified": False}))

    def no_request(e, t):
        raise AssertionError("no SCIM request for another instance's token")

    with pytest.raises(RuntimeError, match="another IAM Identity Center instance"):
        orchestrator.load_scim_data(str(out), verify=no_request, binding=BINDING)
    # round 11: an unbound file (main's format) is refused too, before any request
    out.write_text(json.dumps(DATA))
    with pytest.raises(RuntimeError, match="no instance binding"):
        orchestrator.load_scim_data(str(out), verify=no_request, binding=BINDING)
    out.write_text(json.dumps({**DATA, "binding": BINDING}))
    assert orchestrator.load_scim_data(str(out), verify=no_request, binding=BINDING) == DATA


def test_scim_only_passes_the_run_binding(monkeypatch, tmp_path):
    out = tmp_path / "scim-data.json"
    out.write_text(json.dumps({**DATA, "binding": OTHER_INSTANCE}))
    monkeypatch.setattr(orchestrator, "SCIM_DATA_FILE", str(out))
    monkeypatch.setattr(orchestrator, "export_and_verify",
                        lambda *a: pytest.fail("exported with another instance's token"))
    with pytest.raises(RuntimeError, match="another IAM Identity Center instance"):
        asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", "0000000000000000", "pw", scim_only=True))


# --- 1. the AWS SAML metadata saved by an earlier run --------------------------------


def _download_recorder(fetched):
    async def download(page, path, *a, **kw):
        # the old binding is gone before the download starts
        fetched.append((path, orchestrator.read_metadata_binding(path)))
        open(path, "w").write("<EntityDescriptor/>")

    return download


@pytest.mark.parametrize(
    "side",
    [
        pytest.param(OTHER_INSTANCE, id="another-instance"),
        pytest.param(OTHER_PROVIDER, id="another-provider"),
        pytest.param(None, id="no-binding-earlier-version"),
        pytest.param("{not json", id="unreadable-binding"),
    ],
)
def test_metadata_saved_for_another_installation_is_downloaded_again(monkeypatch, tmp_path,
                                                                     side):
    fetched = []
    monkeypatch.setattr(orchestrator, "download_retry_metadata", _download_recorder(fetched))
    metadata = tmp_path / "aws-id.xml"
    metadata.write_text("<EntityDescriptor entityID='earlier'/>")
    if side is not None:
        open(orchestrator.metadata_binding_path(str(metadata)), "w").write(
            side if isinstance(side, str) else json.dumps(side))
    result, calls = resume._run(monkeypatch, tmp_path, {**DATA, "binding": BINDING,
                                                        "verified": True},
                                metadata_saved=False)
    assert fetched == [(str(metadata), None)]
    assert metadata.read_text() == "<EntityDescriptor/>"
    assert orchestrator.read_metadata_binding(str(metadata)) == BINDING
    assert result == DATA and ("client",) in calls


def test_metadata_bound_to_this_instance_is_not_downloaded_again(monkeypatch, tmp_path):
    fetched = []
    monkeypatch.setattr(orchestrator, "download_retry_metadata", _download_recorder(fetched))
    result, calls = resume._run(monkeypatch, tmp_path, {**DATA, "binding": BINDING,
                                                        "verified": True})
    assert fetched == [] and result == DATA


def test_a_failed_download_leaves_no_binding(monkeypatch, tmp_path):
    # The earlier installation's file stays on disk, but without its binding a later run
    # on that installation downloads it again rather than trust a file in doubt.
    async def fails(page, path, *a, **kw):
        raise RuntimeError("no metadata control")

    monkeypatch.setattr(orchestrator, "download_retry_metadata", fails)
    metadata = tmp_path / "aws-id.xml"
    metadata.write_text("<EntityDescriptor/>")
    orchestrator.bind_metadata(str(metadata), OTHER_INSTANCE)
    with pytest.raises(RuntimeError, match="no metadata control"):
        resume._run(monkeypatch, tmp_path, None, metadata_saved=False)
    assert orchestrator.read_metadata_binding(str(metadata)) is None


def test_the_wizard_download_binds_the_metadata_to_the_run():
    src = open(orchestrator.__file__).read()
    start = src.index('step = "wizard metadata download"')
    end = src.index("# --- Step 6")
    step5 = src[start:end]
    assert step5.index("unbind_metadata(AWS_METADATA_FILE)") < step5.index("download_metadata(")
    assert step5.index("download_metadata(") < step5.index(
        "bind_metadata(AWS_METADATA_FILE, binding)")


def test_cached_metadata_problem(tmp_path):
    path = str(tmp_path / "aws-id.xml")
    assert orchestrator.cached_metadata_problem(path, BINDING) == "missing or not SAML metadata"
    open(path, "w").write("<EntityDescriptor/>")
    assert "without an instance binding" in orchestrator.cached_metadata_problem(path, BINDING)
    orchestrator.bind_metadata(path, OTHER_INSTANCE)
    assert "another IdC instance" in orchestrator.cached_metadata_problem(path, BINDING)
    # an unreadable side file is a mismatch, never "no binding"
    open(orchestrator.metadata_binding_path(path), "w").write("{not json")
    assert "another IdC instance" in orchestrator.cached_metadata_problem(path, BINDING)
    orchestrator.bind_metadata(path, BINDING)
    assert orchestrator.cached_metadata_problem(path, BINDING) is None
    assert oct(os.stat(orchestrator.metadata_binding_path(path)).st_mode & 0o777) == "0o600"


def test_keycloak_client_only_refuses_another_instance_metadata(monkeypatch, tmp_path):
    metadata = tmp_path / "aws-id.xml"
    metadata.write_text("<EntityDescriptor/>")
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(metadata))
    created = []
    monkeypatch.setattr(orchestrator, "create_keycloak_saml_client",
                        lambda *a: created.append(a))

    def run():
        return asyncio.run(orchestrator.configure_identity_center(
            "us-west-2", "kc", "0000000000000000", "pw", keycloak_client_only=True))

    orchestrator.bind_metadata(str(metadata), OTHER_INSTANCE)
    with pytest.raises(RuntimeError, match="another IAM Identity Center instance"):
        run()
    assert created == []
    open(orchestrator.metadata_binding_path(str(metadata)), "w").write("{not json")
    with pytest.raises(RuntimeError, match="another IAM Identity Center instance"):
        run()
    assert created == []
    orchestrator.bind_metadata(str(metadata), BINDING)
    assert run() == {"keycloak_client": "ok"} and len(created) == 1
    os.remove(orchestrator.metadata_binding_path(str(metadata)))  # main's unbound file
    with pytest.raises(RuntimeError, match="no instance binding"):  # round 11
        run()
    assert len(created) == 1


# --- 2. the final federation check reads the selected instance -----------------------


class TwoInstances:
    """The account lists another instance first; the run configured the second one."""

    def list_instances(self):
        return {"Instances": [
            {"InstanceArn": "arn:aws:sso:::instance/ssoins-1111111111111111",
             "IdentityStoreId": "d-1111111111"},
            {"InstanceArn": "arn:aws:sso:::instance/ssoins-0000000000000000",
             "IdentityStoreId": "d-0000000000"},
        ]}


class Stores:
    """user1 is provisioned by SCIM only in d-0000000000."""

    def __init__(self):
        self.calls = []

    def list_users(self, IdentityStoreId, Filters):
        self.calls.append(IdentityStoreId)
        if IdentityStoreId != "d-0000000000":
            return {"Users": []}
        return {"Users": [{"UserName": Filters[0]["AttributeValue"], "ExternalIds": [
            {"Issuer": "https://scim.example.invalid/provisioningtenant/x", "Id": "1"}]}]}


@pytest.mark.parametrize("given", ["0000000000000000", "ssoins-0000000000000000",
                                   "arn:aws:sso:::instance/ssoins-0000000000000000"])
def test_federation_check_reads_the_instance_listed_second(given):
    ids = Stores()
    assert scim.verify_federation_active("us-west-2", given, "user1",
                                         sso=TwoInstances(), ids=ids)
    assert ids.calls == ["d-0000000000"]


def test_federation_check_fails_on_the_selected_instance_not_the_first():
    # Federated only in the first-listed store: the selected (second) one is not.
    class FirstOnly(Stores):
        def list_users(self, IdentityStoreId, Filters):
            self.calls.append(IdentityStoreId)
            return {"Users": [{"UserName": "user1", "ExternalIds": [
                {"Issuer": "provisioningtenant", "Id": "1"}]}]
                if IdentityStoreId == "d-1111111111" else []}

    ids = FirstOnly()
    with pytest.raises(RuntimeError, match="d-0000000000"):
        scim.verify_federation_active("us-west-2", "0000000000000000", "user1",
                                      sso=TwoInstances(), ids=ids)
    assert ids.calls == ["d-0000000000"]


def test_federation_check_fails_on_an_instance_not_listed():
    with pytest.raises(RuntimeError, match="not found"):
        scim.verify_federation_active("us-west-2", "2222222222222222", "user1",
                                      sso=TwoInstances(), ids=Stores())


def test_export_and_verify_checks_both_on_the_instance_listed_second(monkeypatch):
    # End to end through export_and_verify with the real checks: every call reads d-0...
    ids = Stores()
    monkeypatch.setattr(orchestrator, "export_to_aws_scim", lambda *a: ["user1"])
    monkeypatch.setattr(scim.boto3, "client",
                        lambda name, region_name=None: TwoInstances() if name == "sso-admin"
                        else ids)
    orchestrator.export_and_verify("us-west-2", "0000000000000000", "kc", "pw", DATA, "user1")
    assert ids.calls and set(ids.calls) == {"d-0000000000"}
