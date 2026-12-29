"""``--wait`` for ``host stack up``, ``host stack down`` and ``host apply``;
Targeted ``host status``, named ``host plan``, server-recorded ``host diagnose`` and
``host tailnet-name list --server-held`` always wait.

On a joined remote these commands submit a server job and return its receipt.
With ``--wait`` the controller then watches that job, and the apply job it
starts, and prints one final result. The flag stays on the controller: the
server job never sees it, so nothing waits inside a job slot.

The wait is bounded (480 s) so it fits one agent shell call. A job still
running then exits 75 with ``resume_cmd``; it is never submitted again.
"""

from __future__ import annotations

import base64
import json
import time

from sandbox.application import job_wait

WAIT_FLAG = "--wait"
UNSUPPORTED = "--wait is only available with `host stack up`, `host stack down`, `host apply` and `host follow kick`"
# The server's own command refuses --timeout, in words about image commands.
_TIMEOUT_REFUSAL = "--timeout is only available with `host image"
_TIMEOUT_HINT = ("This command does not take --timeout on a joined remote. "
                 "Run it again without --timeout, and with a new --request-id if you gave one.")
_RESULT_BYTES = 65536
_ANSWER_PAGES = 32  # of 64 KB each
_LOG_PAGES = 256


def supported(args) -> bool:
    action = getattr(args, "action", None)
    sub = getattr(args, "image_action", None)
    # `host follow kick` does its own waiting (commands/host_follow_kick.py).
    return action == "apply" or (action == "stack" and sub in {"up", "down"}) or (
        action == "follow" and sub == "kick")


def take(args) -> bool:
    """Whether to wait; the flag is removed from what a server job would run."""
    if not getattr(args, "wait", False):
        return False
    argv = getattr(args, "_server_cli_argv", None)
    if argv:
        argv = list(argv)
        head = argv.index("--") if "--" in argv else len(argv)
        # argparse accepts a unique prefix, so --wai is this flag too.
        args._server_cli_argv = [
            value for index, value in enumerate(argv)
            if index >= head or not (len(value) > 2 and WAIT_FLAG.startswith(value))]
    return True


def prints_answer(args) -> bool:
    """Read commands that relay the server job's answer without ``--wait``."""
    action = getattr(args, "action", None)
    if action == "diagnose":
        from sandbox.hosting.server_cli_dispatch import recorded_host_read
        return recorded_host_read(args)
    return (action in {"status", "plan"} and bool(getattr(args, "name", None))
            or action == "status" and bool(getattr(args, "target", None)))


def _ends_with_blockers(text: str) -> bool:
    """A complete ``host plan`` text answer that exits 1: its blockers are its last lines."""
    lines = text.splitlines()
    return bool(lines) and lines[-1].startswith("  blocker: ")


def print_json(answer: dict, _as_json: bool) -> None:
    print(json.dumps(answer, sort_keys=True))


def _last_json(text: str | None) -> dict | None:
    for line in reversed((text or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None


def _command_result(owner, remote: str | None, job_id: str | None, *, deadline: float) -> dict | None:
    """The JSON result the command itself printed in its job, when it is readable."""
    remaining = deadline - time.monotonic()
    if not job_id or remaining <= 0:
        return None
    try:
        if remote:
            page = owner.read_output(remote, job_id, stream="stdout", tail_bytes=_RESULT_BYTES,
                                     budget_seconds=remaining)
        else:
            from sandbox.jobs.models import OutputQuery
            page = owner.read_output(job_id, OutputQuery(stream="stdout", tail_bytes=_RESULT_BYTES))
    except Exception:  # noqa: BLE001 - the job's own outcome is already known
        return None
    return _last_json(job_wait.page_text(page))


def _whole_answer(owner, remote: str, job_id: str, *, deadline: float) -> str | None:
    """All the job printed on stdout, or None: a part of an answer is never shown.

    ``host plan --json`` of one stack is 55 KB, close to one page.
    """
    position, data = {"offset": 0}, b""
    try:
        for _ in range(_ANSWER_PAGES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            page = owner.read_output(remote, job_id, stream="stdout", encoding="base64",
                                     budget_seconds=remaining, **position)
            data += base64.b64decode(page.get("data") or "", validate=True)
            if not page.get("has_more"):
                return data.decode("utf-8", errors="replace") or None
            position = {"cursor": page["cursor"]}
    except Exception:  # noqa: BLE001 - the job's own outcome is already known
        pass
    return None


def _log_tail(owner, remote: str | None, job_id: str, *, size: int, deadline: float) -> str:
    """Read through the final event and retain only the newest ``size`` bytes."""
    from sandbox.jobs.models import OutputQuery
    from sandbox.services.redaction import redact_text

    position = {"tail_bytes": size}
    window, seen = b"", set()
    try:
        for _ in range(_LOG_PAGES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            query = {"encoding": "base64", **position}
            if remote:
                page = owner.read_output(remote, job_id, budget_seconds=remaining, **query)
            else:
                page = owner.read_output(job_id, OutputQuery(**query))
            window = (window + base64.b64decode(page["data"], validate=True))[-size:]
            if page.get("has_more") is False:
                return redact_text(window.decode("utf-8", errors="replace"))
            cursor = page.get("cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                break
            seen.add(cursor)
            position = {"cursor": cursor}
    except Exception:  # noqa: BLE001 -- retained output is optional diagnostic evidence
        pass
    return ""


def _observer(remote: str | None, *, include_tail: bool = True):
    """(observer, output owner) for a remote's jobs, or this machine's own."""
    from sandbox.commands.jobs_runtime import _job_observer, _remote_status_reader
    if remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        owner = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
                                   remote_lookup=_remote.get_remote,
                                   remote_sb_path=_remote.remote_sb_path)
        observer = _job_observer(_remote_status_reader(owner, remote), owner, remote=remote, interval=2.0)
    else:
        from sandbox.application.context import durable_job_dependencies
        owner = durable_job_dependencies()["job_service"]
        observer = _job_observer(owner.get, owner, remote=None, interval=1.0)
    if not include_tail:
        observer.read_tail = None
    return observer, owner


def finish(receipt: dict, *, remote: str | None, as_json: bool, observe=None, render=None,
           relay: bool = False, timeout_given: bool = False) -> None:
    """Watch an accepted job to its end, print one result, exit non-zero unless it succeeded.

    With ``render`` the result is the command's own answer, printed by
    ``render(answer, as_json)`` in place of the job's outcome. ``relay`` prints
    what the command printed instead: its text as it is, its JSON with ``job_id``.
    """
    deadline = time.monotonic() + job_wait.SHELL_WAIT_SECONDS
    accepted = {key: value for key, value in receipt.items() if key != "resume_cmd"}
    observer, owner = (observe or _observer)(remote)
    # announce: the job id goes to stderr first, so an interrupted wait keeps it.
    job_wait.wait_for_receipt(accepted, observer, budget_seconds=job_wait.SHELL_WAIT_SECONDS,
                              request_id=accepted.get("request_id"), announce=True, deadline=deadline)
    finished = accepted.get("status") not in job_wait.RESUMABLE
    if relay and finished:
        text = _whole_answer(owner, remote, accepted["job_id"], deadline=deadline)
        if text and not as_json and job_wait.wait_succeeded(accepted):
            print(text, end="" if text.endswith("\n") else "\n")
            return
        if text and not as_json and accepted.get("status") == "failed" and _ends_with_blockers(text):
            # The job failed because the plan has blockers. The job's own outcome would
            # show only the cut end of the log.
            print(text, end="" if text.endswith("\n") else "\n")
            raise SystemExit(job_wait.wait_failure_exit_code(accepted))
        result = _last_json(text)
        if as_json or result is None:
            render = print_json
    else:
        result = _command_result(owner, remote, accepted.get("child_job_id") or accepted["job_id"],
                                 deadline=deadline) \
            if finished else None
    if render is not None and finished:
        if result is not None:
            render({**result, "job_id": accepted["job_id"]}, as_json)
            if result.get("ok") is True and job_wait.wait_succeeded(accepted):
                return
            raise SystemExit(1)
        if job_wait.wait_succeeded(accepted):
            accepted.update(ok=False, error_code="host_result_unavailable",
                            error="the job finished but its answer could not be read; see sb job-output")
    if result is not None:
        accepted["result"] = result
        if not job_wait.wait_succeeded(accepted):
            # The command's own refusal says more than "the job failed".
            for key in ("code", "error"):
                if isinstance(result.get(key), str):
                    accepted[key] = result[key]
            if relay and "code" in accepted:
                accepted["error_code"] = accepted["code"]
    if (timeout_given and accepted.get("status") == "failed"
            and _TIMEOUT_REFUSAL in str(accepted.get("tail_output") or "")):
        accepted["hint"] = _TIMEOUT_HINT
    if as_json:
        print(json.dumps(accepted, sort_keys=True))
    else:
        print(job_wait.status_wait_text(accepted))
        if "hint" in accepted:
            print(accepted["hint"])
    if not job_wait.wait_succeeded(accepted):
        raise SystemExit(job_wait.wait_failure_exit_code(accepted))
