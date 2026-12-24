"""Exit status of ``configure_identity_center.py --keycloak-client-only``: a run that
creates (or finds) the Keycloak SAML client exits 0, so a recovery that chains it with
``&& ... --scim-only`` reaches the second command. Keycloak is stubbed; no browser runs."""

import sys
import types

import pytest

pytest.importorskip("tenacity")  # the entrypoint pip-installs it when absent: never from a test

try:  # real Playwright if installed, else a stub (never pip-install from a unit test)
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw = types.ModuleType("playwright")
    _api = types.ModuleType("playwright.async_api")
    _api.async_playwright = None
    _pw.async_api = _api
    sys.modules["playwright"] = _pw
    sys.modules["playwright.async_api"] = _api

import configure_identity_center as cli  # noqa: E402
from idc import orchestrator  # noqa: E402


def _run(monkeypatch, tmp_path, create):
    metadata = tmp_path / "aws-id.xml"
    metadata.write_text("<EntityDescriptor/>")
    # bound to this run's instance: --keycloak-client-only refuses an unbound file (round 11)
    orchestrator.bind_metadata(str(metadata), orchestrator.cache_binding("us-west-2", "ssoins-test"))
    monkeypatch.setattr(orchestrator, "AWS_METADATA_FILE", str(metadata))
    monkeypatch.setattr(orchestrator, "create_keycloak_saml_client", create)
    monkeypatch.setenv("KC_ADMIN_PASSWORD", "test-only")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "configure_identity_center.py",
            "--region", "us-west-2",
            "--instance-id", "ssoins-test",
            "--keycloak-dns", "keycloak.example.test",
            "--keycloak-client-only",
        ],
    )
    cli.main()


def test_keycloak_client_only_exits_0_on_success(monkeypatch, tmp_path, capsys):
    calls = []
    _run(monkeypatch, tmp_path, lambda dns, pw, xml: calls.append((dns, xml)))
    assert calls == [("keycloak.example.test", "<EntityDescriptor/>")]
    # main() returned without sys.exit(1) and printed a result.
    assert '"keycloak_client"' in capsys.readouterr().out


def test_keycloak_client_only_fails_when_keycloak_fails(monkeypatch, tmp_path):
    def boom(dns, pw, xml):
        raise RuntimeError("keycloak refused")

    with pytest.raises(RuntimeError, match="keycloak refused"):
        _run(monkeypatch, tmp_path, boom)
