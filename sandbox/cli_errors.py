"""Last-resort error boundary of the `sb` command (standard library only at import).

A command refuses with a typed error at its source. This boundary only makes
sure that whatever still escapes reaches the caller as one parseable object
(``--json``) or one ``error:`` line, never as a bare Python traceback, and that
the traceback itself stays available: in a private file named by the error, or
on stderr with ``SANDBOX_DEBUG=1``.

An exception names its own refusal with a ``error_code`` (or ``code``) string
attribute; see ``Refusal``. Everything else is an ``internal_error``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import traceback

DEBUG_ENVIRONMENT = "SANDBOX_DEBUG"
INTERNAL_ERROR = "internal_error"
MESSAGE_MAX_CHARS = 1500
_CODE = re.compile(r"[a-z][a-z0-9_]{2,63}")


class Refusal(RuntimeError):
    """A definite refusal: a stable code and a message with cause and next step."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.error_code = code
        self.retryable = retryable


def json_requested(argv) -> bool:
    """Whether ``--json`` was given to Sandbox itself, not to a child command."""
    for value in argv:
        if value == "--":
            return False
        if value == "--json":
            return True
    return False


def _redacted(text: str) -> str | None:
    """``text`` after the shared redaction, or None when it cannot be applied."""
    try:
        from sandbox.services.redaction import REDACTION_FAILED, redact_text
        value = redact_text(text)
    except Exception:  # noqa: BLE001 - an incomplete copy may lack the module
        return None
    return None if value == REDACTION_FAILED else value


def _one_line(text: str) -> str:
    # Redact before cutting: a cut credential no longer looks like one.
    safe = _redacted(text)
    if safe is None:
        return ""
    line = " ".join(safe.split())
    return line if len(line) <= MESSAGE_MAX_CHARS else line[:MESSAGE_MAX_CHARS - 3] + "..."


def _known_code(exc: BaseException) -> str | None:
    for name in ("error_code", "code"):
        value = getattr(exc, name, None)
        if isinstance(value, str) and _CODE.fullmatch(value):
            return value
    return None


def _missing_own_module(exc: BaseException) -> str | None:
    name = exc.name if isinstance(exc, ModuleNotFoundError) else None
    if isinstance(name, str) and (name == "sandbox_core" or name.partition(".")[0] == "sandbox"):
        return name
    return None


def _internal_message(exc: BaseException) -> str:
    # The command line of a child can name private paths: never echo it.
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"a command that Sandbox ran timed out after {int(exc.timeout or 0)} seconds"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"a command that Sandbox ran failed with exit status {exc.returncode}"
    return _one_line(str(exc)) or "no message"


def describe(exc: BaseException) -> dict:
    """The public ``error`` object for one escaped exception."""
    code = _known_code(exc)
    if code is not None:
        error = {"code": code, "message": _one_line(str(exc)) or code}
        if isinstance(getattr(exc, "retryable", None), bool):
            error["retryable"] = exc.retryable
        return error
    module = _missing_own_module(exc)
    if module is not None:
        return {"code": "incomplete_installation", "retryable": False,
                "message": f"this copy of Sandbox is incomplete: the module {module} is missing. "
                           "Install or update Sandbox again, or run `sb` from a complete checkout"}
    if isinstance(exc, EOFError):
        return {"code": "input_required", "retryable": False,
                "message": "the command needs an answer but stdin is closed. Run it in a terminal, "
                           "or pass --yes when the command accepts it"}
    return {"code": INTERNAL_ERROR, "type": type(exc).__name__, "message": _internal_message(exc)}


def _debug() -> bool:
    return os.environ.get(DEBUG_ENVIRONMENT, "").strip().lower() in {"1", "true", "yes", "on"}


def _keep_traceback(exc: BaseException, *, save: bool) -> str | None:
    """Print or save the redacted traceback; return the path of a saved one."""
    text = _redacted("".join(traceback.format_exception(exc)))
    if text is None:
        # Frames hold only source locations; the exception text is what is unsafe.
        text = "".join(traceback.format_tb(exc.__traceback__)) + type(exc).__name__ + "\n"
    if _debug():
        print(text, file=sys.stderr, end="")
        return None
    if not save:
        return None
    try:
        # mkstemp creates the file for its owner only (0600).
        handle, path = tempfile.mkstemp(prefix="sb-traceback-", suffix=".log")
        with os.fdopen(handle, "w", encoding="utf-8", errors="backslashreplace") as stream:
            stream.write(text)
        return path
    except OSError:
        print(text, file=sys.stderr, end="")
        return None


def report(exc: BaseException, argv) -> None:
    """Print one refusal for ``exc``."""
    error = describe(exc)
    internal = error["code"] == INTERNAL_ERROR
    path = _keep_traceback(exc, save=internal)
    if path is not None:
        error["traceback_file"] = path
    if json_requested(argv):
        print(json.dumps({"ok": False, "code": error["code"], "error": error}, sort_keys=True))
        return
    if internal:
        line = f"error: internal error ({error['type']}): {error['message']}"
        if path is not None:
            line += f" (traceback: {path})"
    else:
        line = f"error: {error['message']} ({error['code']})"
    print(line.encode("utf-8", "backslashreplace").decode("utf-8"), file=sys.stderr)


class ErrorBoundary:
    """Outermost ``with`` block of the command; see the module docstring.

    ``SystemExit`` and ``KeyboardInterrupt`` are not ``Exception`` and pass, as
    does ``BrokenPipeError``: a reader that went away gets no second message.
    """

    def __init__(self, argv=None) -> None:
        self.argv = argv

    def __enter__(self):
        return self

    def __exit__(self, _kind, exc, _traceback) -> bool:
        if not isinstance(exc, Exception) or isinstance(exc, BrokenPipeError):
            return False
        report(exc, sys.argv[1:] if self.argv is None else self.argv)
        raise SystemExit(1) from None
