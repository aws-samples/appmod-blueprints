"""Failure-evidence policy for the console automation (stdlib only, unit-testable).

Screenshots are the main evidence when the console flow breaks. They can also hold
secrets: once the SCIM token dialog is open (step 10) the bearer token may be shown in
cleartext. So:

* the always-on error screenshot is skipped once the token dialog has been shown,
  unless --debug was asked for explicitly (then the operator opted in, as for step10.png);
* every screenshot, the error page HTML and the SCIM token file are written owner-only
  (0600, through ``write_private``: O_NOFOLLOW, fchmod before the first byte).
"""

from __future__ import annotations

import os


def should_take_error_screenshot(debug: bool, token_exposed: bool) -> bool:
    """Take the error screenshot unless it could show the SCIM token without --debug."""
    return debug or not token_exposed


def write_private(path, data):
    """Write ``data`` (str or bytes) to ``path`` owner-only, never readable by others.

    The file is opened with O_NOFOLLOW (a symlink planted at ``path`` is refused, not
    followed) and set to 0600 with fchmod before any byte is written, so an existing
    world-readable file is never readable while it holds the new content. The content
    is truncated on open, so the old content is gone before the mode changes.
    """
    raw = data.encode() if isinstance(data, str) else data
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
