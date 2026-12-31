"""overlay.useFleetRepo on the hub is a fallback for the <hub>/config overlay (#1159).

The hub ApplicationSet passes the fleet repo to platform-charts/fleet-secret, and the chart guards
the overlay_repo_* entry so that External Secrets drops it when the metadata has its own
overlay_repo_url. An explicit overlay.repoURL is not guarded.

Helm-template and static checks only: the guard itself is evaluated by External Secrets, not here.

Run:  python -m pytest workshop/scripts/tests/test_hub_overlay_use_fleet_repo.py -q
"""
import os
import shutil
import subprocess

import pytest

yaml = pytest.importorskip("yaml")

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CHART = os.path.join(REPO, "platform-charts", "fleet-secret")
APPSET = os.path.join(REPO, "gitops", "bootstrap", "hub-fleet-secret.yaml")
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm not on PATH")

FLEET = "https://git.example.com/fleet.git"
EXPLICIT = "https://git.example.com/overlay.git"
HUB = ("hub.fleetRepoURL=" + FLEET, "hub.fleetRepoRevision=v1")
GUARD = '{{ $m := fromYaml .metadata }}{{ if not (get $m "overlay_repo_url") }}'
# Metadata wins: the keys it leaves out are blanked, so no earlier fallback value stays behind.
ELSE = ["{{ else }}",
        '{{ if not (get $m "overlay_repo_revision") }}overlay_repo_revision: ""{{ end }}',
        '{{ if not (get $m "overlay_repo_basepath") }}overlay_repo_basepath: ""{{ end }}',
        "{{ end }}"]


def _render(*sets):
    cmd = [HELM, "template", "fleet-secret-hub", CHART,
           "--set", "mode=externalSecret,clusterName=hub,externalSecret.creationPolicy=Merge"]
    for s in sets:
        cmd += ["--set", s]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return yaml.safe_load(r.stdout)


def _annotations(es):
    return [e["literal"] for e in es["spec"]["target"]["template"]["templateFrom"]
            if e["target"] == "Annotations"]


def _values(literal):
    return yaml.safe_load("\n".join(l for l in literal.splitlines() if not l.startswith("{{")))


def test_appset_passes_exactly_the_two_fleet_repo_keys():
    with open(APPSET) as f:
        appset = yaml.safe_load(f)
    helm = next(s["helm"] for s in appset["spec"]["template"]["spec"]["sources"] if "helm" in s)
    assert helm["valuesObject"]["hub"] == {
        "fleetRepoURL": "{{ .metadata.annotations.fleetRepoURL }}",
        "fleetRepoRevision": "{{ .metadata.annotations.fleetRepoRevision }}",
    }


@needs_helm
def test_flag_off_the_two_keys_change_nothing():
    assert _render(*HUB) == _render()
    assert _annotations(_render(*HUB)) == ["{{ .metadata }}"]


@needs_helm
def test_flag_on_all_three_keys_are_inside_the_guard():
    ann = _annotations(_render(*HUB, "overlay.useFleetRepo=true", "overlay.basepath=gitops/"))
    assert ann[0] == "{{ .metadata }}"  # the order stays: the last entry wins
    assert len(ann) == 2
    lines = ann[1].splitlines()
    assert lines[0] == GUARD and lines[-4:] == ELSE
    assert _values(ann[1]) == {"overlay_repo_url": FLEET, "overlay_repo_revision": "v1",
                               "overlay_repo_basepath": "gitops/"}


@needs_helm
@pytest.mark.parametrize("flag", ["true", "false"])
def test_explicit_url_is_not_guarded(flag):
    ann = _annotations(_render(*HUB, f"overlay.useFleetRepo={flag}", "overlay.repoURL=" + EXPLICIT,
                               "overlay.revision=v2"))
    assert "{{" not in ann[-1]
    assert _values(ann[-1]) == {"overlay_repo_url": EXPLICIT, "overlay_repo_revision": "v2",
                                "overlay_repo_basepath": ""}
