"""The console-changed failure and its exit code (stdlib only, unit-testable)."""

from __future__ import annotations

# Exit code of configure_identity_center.py when the IAM Identity Center console no
# longer looks like what idc.selectors expects. Any other failure keeps exit code 1.
EXIT_CONSOLE_CHANGED = 3


class ConsoleChangedError(RuntimeError):
    """A console step found none of its known layouts.

    ``step`` names the step; the fix is a new variant for it in ``idc.selectors``.
    """

    def __init__(self, step: str, detail: str):
        self.step = step
        self.detail = detail
        super().__init__(
            f"IAM Identity Center console changed at step '{step}': {detail}. "
            "Update scripts/idc/selectors.py with the new layout."
        )


def as_console_change(exc: BaseException, step: str, timeout_types: tuple = ()):
    """Turn a bare Playwright timeout into a ConsoleChangedError naming ``step``.

    Returns the exception to raise in place of ``exc``, or None to re-raise ``exc``
    unchanged. A timeout never surfaces without the step that was waiting.
    """
    if isinstance(exc, ConsoleChangedError):
        return None
    if timeout_types and isinstance(exc, timeout_types):
        first_line = (str(exc).splitlines() or [""])[0]
        return ConsoleChangedError(step, f"timed out waiting for the page ({first_line})")
    return None
