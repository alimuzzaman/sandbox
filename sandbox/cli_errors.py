"""Last-resort error boundary of the `sb` command (standard library only at import).

A command refuses with a typed error at its source. This boundary only makes
sure that whatever still escapes reaches the caller as one parseable object
(``--json``) or one ``error:`` line, never as a bare Python traceback, and that
the traceback itself stays available: in a private file named by the error, or
on stderr with ``SANDBOX_DEBUG=1``. The arguments of a child command are left
out of both: a credential passed as a plain argument looks like any other word.

An exception names its own refusal with a ``error_code`` (or ``code``) string
attribute; see ``Refusal``. Everything else is an ``internal_error``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

DEBUG_ENVIRONMENT = "SANDBOX_DEBUG"
INTERNAL_ERROR = "internal_error"
MESSAGE_MAX_CHARS = 1500
TRACEBACKS_KEPT = 20
_CODE = re.compile(r"[a-z][a-z0-9_]{2,63}")
_EXECUTABLE = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_QUOTED = r"""(?:[A-Za-z_]\w*\()?[bru]?(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")\)?"""
# A printed list or tuple of two or more words, as in ``['mysql', '-p', 'x']``.
# A message can be cut anywhere, so the last word and the bracket may be open.
_ARGUMENT_LIST = re.compile(
    rf"""[\[(]\s*(?P<first>{_QUOTED})"""
    rf"""(?:(?:\s*,\s*(?:{_QUOTED}|[\w.+-]+(?!['"\w(])))+(?:\s*,\s*[^\n]*['"][^\n]*|\s*,?\s*[\])])?"""
    r"""|\s*,\s*\w*\(?['"][^\n]*)"""
)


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


def _executable(word: str) -> str:
    name = word.replace("\\", "/").rstrip("/").rpartition("/")[2]
    return name if _EXECUTABLE.fullmatch(name) else "command"


def _command_forms(command) -> tuple[str, list[str]]:
    """A summary of a child command, and the texts that would spell it out."""
    if isinstance(command, (list, tuple)):
        words = [os.fsdecode(word) if isinstance(word, (str, bytes, os.PathLike)) else str(word)
                 for word in command]
        texts = [str(command), str(list(words)), str(tuple(words)), shlex.join(words), " ".join(words)]
    else:
        text = os.fsdecode(command) if isinstance(command, (str, bytes, os.PathLike)) else str(command)
        words = text.split()
        texts = [str(command), repr(command), text]
    count = max(len(words) - 1, 0)
    summary = (f"<{_executable(words[0]) if words else 'command'} with {count} "
               f"argument{'' if count == 1 else 's'}>")
    # One bare word has no arguments, and replacing it would hit unrelated text.
    return summary, [f"'{text}'" for text in texts] + (texts if count else [])


def _child_commands(exc: BaseException) -> list[tuple[str, str]]:
    """(text, summary) of every child command in the whole chain, longest first."""
    found: dict[str, str] = {}
    pending, seen = [exc], set()
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        pending += [item.__cause__, item.__context__]
        if isinstance(item, BaseExceptionGroup):
            pending += item.exceptions
        if isinstance(item, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            summary, texts = _command_forms(item.cmd)
            found.update((text, summary) for text in texts)
    return sorted(found.items(), key=lambda pair: len(pair[0]), reverse=True)


def _without_commands(text: str, commands) -> str:
    for spelled, summary in commands:
        text = text.replace(spelled, summary)
    return text


def _without_argument_lists(text: str) -> str:
    def summary(match) -> str:
        word = re.search(r"""(['"])(.*)\1""", match["first"])
        return f"<{_executable(word[2] if word else '')}, arguments withheld>"
    return _ARGUMENT_LIST.sub(summary, text)


def _text_of(value: object) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - a broken __str__ must not hide the failure
        return "message unavailable"


def _render(exc: BaseException, commands, depth: int = 0) -> str:
    """The traceback of ``exc`` and its chain, without any child arguments.

    Written out here because ``traceback`` offers no way to replace the message
    of an exception, and the frames must stay as they are.
    """
    parts: list[str] = []
    seen: set[int] = set()
    item: BaseException | None = exc
    while item is not None and id(item) not in seen:
        seen.add(id(item))
        kind = type(item)
        name = (kind.__qualname__ if kind.__module__ in ("builtins", "__main__")
                else f"{kind.__module__}.{kind.__qualname__}")
        notes = getattr(item, "__notes__", None)
        lines = [_text_of(item), *(map(_text_of, notes) if isinstance(notes, (list, tuple)) else ())]
        message = _without_argument_lists(_without_commands("\n".join(lines), commands))
        text = ("Traceback (most recent call last):\n" + "".join(traceback.format_tb(item.__traceback__))
                + (f"{name}: {message}" if message else name) + "\n")
        if isinstance(item, BaseExceptionGroup) and depth < 10:
            for number, member in enumerate(item.exceptions, 1):
                text += (f"\nException {number} of {len(item.exceptions)} in this group:\n\n"
                         + _render(member, commands, depth + 1))
        parts.append(text)
        if item.__cause__ is not None:
            link, item = "The above exception was the direct cause of the following exception:", item.__cause__
        elif item.__context__ is not None and not item.__suppress_context__:
            link, item = "During handling of the above exception, another exception occurred:", item.__context__
        else:
            break
        if id(item) not in seen:
            parts.append(f"\n{link}\n\n")
    return "".join(reversed(parts))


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
    text = _without_commands(_text_of(exc), _child_commands(exc))
    return _one_line(_without_argument_lists(text)) or "no message"


def safe_message(exc: BaseException) -> str:
    """The message of ``exc`` on one redacted line, without any child arguments."""
    return _internal_message(exc)


def describe(exc: BaseException) -> dict:
    """The public ``error`` object for one escaped exception."""
    code = _known_code(exc)
    if code is not None:
        error = {"code": code, "message": _one_line(
            _without_commands(_text_of(exc), _child_commands(exc))) or code}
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


def _state_home() -> Path:
    """The state home, as ``sandbox.core._paths`` selects it.

    Importing that package here would run most of Sandbox inside its own error
    handler, and may be the very thing that failed. A test keeps both equal.
    """
    raw = os.environ.get("SANDBOX_HOME")
    if not raw:
        try:
            raw = (Path.home() / ".config" / "sandbox" / "home").read_text().strip()
        except OSError:
            raw = ""
        raw = raw if raw and Path(raw).is_absolute() else "~/sandbox"
    return Path(raw).expanduser().resolve()


def _traceback_directory() -> str | None:
    """The private traceback directory, or None for the temporary directory."""
    try:
        base = _state_home()
        if not base.is_dir():  # a failing command must not start a new home
            return None
        directory = base / "tracebacks"
        directory.mkdir(mode=0o700, exist_ok=True)
        return str(directory) if os.access(directory, os.W_OK | os.X_OK) else None
    except (OSError, RuntimeError, ValueError):  # no usable home
        return None


def _drop_old_tracebacks(directory: str) -> None:
    def modified(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0  # another command removed it
    try:
        saved = sorted(Path(directory).glob("sb-traceback-*.log"), key=modified, reverse=True)
        for path in saved[TRACEBACKS_KEPT:]:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _keep_traceback(exc: BaseException, *, save: bool) -> str | None:
    """Print or save the redacted traceback; return the path of a saved one."""
    text = _redacted(_render(exc, _child_commands(exc)))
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
        directory = _traceback_directory()
        handle, path = tempfile.mkstemp(prefix="sb-traceback-", suffix=".log", dir=directory)
        with os.fdopen(handle, "w", encoding="utf-8", errors="backslashreplace") as stream:
            stream.write(text)
        if directory is not None:
            _drop_old_tracebacks(directory)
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
