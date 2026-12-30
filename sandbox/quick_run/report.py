"""The short result of `sb run`, made from the state of the run and the logs on this machine."""
from __future__ import annotations

import re
from pathlib import Path

MAX_LINES = 40
LAST_LINES = 12
TAIL_BYTES = 1024 ** 2
_ANSI = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_UNREADABLE = "last lines of the log:"


def plain(data: bytes) -> bytes:
    return _ANSI.sub(b"", data).replace(b"\r\n", b"\n")


def log_digest(path: Path, failed: bool, cut: bool) -> str:
    """What `sb job-status` shows of a job's log: failed tests, counts, error lines."""
    from sandbox.jobs import digest
    try:
        size = path.stat().st_size
        with open(path, "rb") as stream:
            stream.seek(max(0, size - TAIL_BYTES))
            data = stream.read()
    except FileNotFoundError:
        return ""
    text = digest.make([(data, size)], failed=failed, whole=not cut, newest=data[-65536:])
    lines = [line for line in text.splitlines() if line != digest.CUT]
    if failed and (not lines or lines[0] == _UNREADABLE):  # No test report: more of the end says more.
        last = [line.rstrip()[:200] for line in data.decode("utf-8", "replace").splitlines() if line.strip()]
        lines = [_UNREADABLE, *("  " + line for line in last[-LAST_LINES:])] if last else []
    return "\n".join(lines)


def exit_code(state: dict) -> int:
    """The code of the run: 0 only when it finished and every step has a recorded 0."""
    code = state.get("exit_code")
    if type(code) is not int or not 0 <= code <= 255:
        return 125
    clean = state.get("result") == "finished" and state.get("steps") and all(
        step.get("status") == "done" and type(step.get("exit_code")) is int and step["exit_code"] == 0
        for step in state["steps"])
    return code if code or clean else 125


def _wants_git(path: Path) -> bool:
    with open(path, "rb") as stream:
        stream.seek(max(0, path.stat().st_size - TAIL_BYTES))
        return b"not a git repository" in stream.read().lower()


def steps(state: dict, folder: Path) -> list[dict]:
    """The steps with their local log and digest."""
    found = []
    for step in state["steps"]:
        row = {key: step[key] for key in ("name", "image", "status", "exit_code", "seconds", "note", "install")
               if key in step}
        log = folder / f"{step['name']}.log"
        if log.is_file():
            row["log"] = str(log)
            row["digest"] = log_digest(log, bool(step.get("exit_code")), bool(step.get("log_cut")))
            if step.get("exit_code") and _wants_git(log):
                row["note"] = "; ".join([*filter(None, [row.get("note")]), "it asked Git, and .git is not sent"])
        found.append(row)
    return found


def notes_of(state: dict) -> list[str]:
    return [*state.get("notes", ()), *(state.get("hints", ()) if exit_code(state) else ())]


def text(shown: dict) -> str:
    """The same answer as ``--json``, in at most ``MAX_LINES`` lines; the failed steps get the room.

    Takes the answer with its credentials hidden, and nothing else: it hides nothing itself.
    """
    code, result = shown["exit_code"], shown["result"]
    rows, notes, folder, files = shown["steps"], shown["notes"], shown["folder"], len(shown["files"])
    verdict = "passed" if code == 0 else {"stopped": "stopped", "lost": "lost", "refused": "nothing ran",
                                          "not_submitted": "nothing ran", "error": "broken off"}.get(result, "FAILED")
    out = [f"{verdict}: exit {code}, run {shown['id']}"]
    rows = [row for row in rows if not (row.get("install") and not row.get("exit_code"))]
    end = []
    if any("log" in row for row in rows):
        end.append(f"logs: {folder}/" + ("" if len(rows) != 1 else f"{rows[0]['name']}.log"))
    end += [f"files: {folder}/files/ ({files})"] if files else []
    room = MAX_LINES - len(out) - len(notes) - len(end) - len(rows)
    failed = [row for row in rows if row.get("exit_code")]
    for row in sorted(rows, key=lambda item: not item.get("exit_code")):
        if row["status"] != "done":
            out.append(f"{row['name']}: " + ("has no result" if row["status"] == "running" else "did not run"))
            continue
        out.append(f"{row['name']}: exit {row.get('exit_code', 'unknown')}, {row.get('seconds', '?')} s"
                   + (f" ({row['note']})" if row.get("note") else ""))
        lines = [line for line in row.get("digest", "").splitlines() if row.get("exit_code") or not line.endswith(":")]
        share = max(3, room // len(failed)) if row.get("exit_code") else min(3, max(0, room))
        if len(lines) > share:
            # A report starts with the names of the failed tests; a plain log ends with the reason.
            lines = lines[-share:] if lines[0] == _UNREADABLE or not row.get("exit_code") else [
                *lines[:share - 1], "(more in the log)"]
        if not row.get("exit_code"):
            room -= len(lines)
        out += ["  " + line for line in lines]
    return "\n".join([*out, *(f"note: {note}" for note in notes), *end])
