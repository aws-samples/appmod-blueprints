"""The console-changed failure and its exit code (stdlib only, unit-testable)."""

from __future__ import annotations

# Exit code of configure_identity_center.py when an IAM Identity Center console page does
# not have the form idc.selectors expects. That is a console layout change, or a page that
# was slow, blank or an error page past the timeout: not proof of either. Any other
# failure keeps exit code 1.
EXIT_CONSOLE_CHANGED = 3


class ConsoleChangedError(RuntimeError):
    """A console step did not find the page form it expects.

    ``step`` names the step. The cause is either a console layout change (the fix is a
    new variant in ``idc.selectors``) or a page that was slow, blank or an error page:
    the failure screenshot tells them apart.
    """

    def __init__(self, step: str, detail: str):
        self.step = step
        self.detail = detail
        super().__init__(
            f"IAM Identity Center console page did not have the expected form at step "
            f"'{step}': {detail}. Either the console layout changed (then update "
            "scripts/idc/selectors.py) or the page was slow, blank or an error page: "
            "check the failure screenshot /tmp/idc-error.png before changing selectors."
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
