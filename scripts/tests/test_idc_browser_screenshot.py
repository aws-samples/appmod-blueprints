"""Unit tests for ``idc.browser.screenshot``: owner-only files (new or pre-existing),
no write without debug, False on failure. A fake page stands in for Playwright, and a
stub ``playwright.async_api`` keeps ``idc.browser`` from bootstrapping Playwright."""

import asyncio
import os
import stat
import sys
import types

try:  # real Playwright if installed, else a stub (never pip-install from a unit test)
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw = types.ModuleType("playwright")
    _api = types.ModuleType("playwright.async_api")
    _api.async_playwright = None
    _pw.async_api = _api
    sys.modules["playwright"] = _pw
    sys.modules["playwright.async_api"] = _api

from idc.browser import screenshot  # noqa: E402
from idc.evidence import write_private  # noqa: E402


class FakePage:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    async def screenshot(self, path=None):
        # Playwright returns the image bytes when no path is given; idc.browser writes
        # them itself (write_private), so a path is never passed.
        self.calls += 1
        assert path is None
        if self.fail:
            raise RuntimeError("boom")
        return b"png"


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_new_file_is_owner_only(tmp_path):
    p = tmp_path / "new.png"
    assert asyncio.run(screenshot(FakePage(), str(p), True)) is True
    assert _mode(p) == 0o600


def test_preexisting_world_readable_file_becomes_owner_only(tmp_path):
    p = tmp_path / "old.png"
    p.write_bytes(b"stale")
    os.chmod(p, 0o644)
    assert asyncio.run(screenshot(FakePage(), str(p), True)) is True
    assert _mode(p) == 0o600
    assert p.read_bytes() == b"png"


def test_no_debug_writes_nothing(tmp_path):
    page = FakePage()
    p = tmp_path / "x.png"
    assert asyncio.run(screenshot(page, str(p), False)) is False
    assert page.calls == 0 and not p.exists()


def test_failure_returns_false(tmp_path):
    assert asyncio.run(screenshot(FakePage(fail=True), str(tmp_path / "x.png"), True)) is False


def test_failure_never_follows_a_planted_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"keep")
    link = tmp_path / "idc-error.png"
    os.symlink(target, link)
    assert asyncio.run(screenshot(FakePage(), str(link), True)) is False
    assert target.read_bytes() == b"keep"


def test_write_private_sets_0600_before_the_first_byte(tmp_path, monkeypatch):
    # Pre-review r4 Smaller 5: no window where an existing 0644 file holds the new content.
    p = tmp_path / "f.html"
    p.write_text("old")
    os.chmod(p, 0o644)
    seen = []
    real_write = os.write

    def spy(fd, data):
        seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy)
    old = os.umask(0o022)
    try:
        write_private(str(p), "new <token>")
    finally:
        os.umask(old)
    assert seen and set(seen) == {0o600}
    assert p.read_text() == "new <token>" and _mode(p) == 0o600


def test_write_private_writes_bytes_and_str(tmp_path):
    write_private(str(tmp_path / "a"), b"\x00\x01")
    write_private(str(tmp_path / "b"), "é")
    assert (tmp_path / "a").read_bytes() == b"\x00\x01"
    assert (tmp_path / "b").read_text() == "é"
