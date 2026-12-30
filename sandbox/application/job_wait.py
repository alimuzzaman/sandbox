"""Bounded, resumable observation of an accepted durable job.

One budget covers every status read. The observer never submits, cancels or
retries a job: it reads the owner's job-status projection only, so running
its ``resume_cmd`` again is always safe.

Three non-terminal outcomes stay distinct:

* ``pending``: the receipt is proven and the job is still running when the
  budget ends. ``resume_cmd`` continues the wait.
* ``observation_unavailable``: the receipt is proven but the last status reads
  failed. A failed read means "not known yet", so the wait goes on to its limit;
  only a settled failure (no such job, an unknown remote, a refused login)
  ends it earlier. ``resume_cmd`` is still safe; the submission is never replayed.
* ``acceptance_unknown``: admission itself was not proven. Nothing is claimed
  accepted; the caller looks the request up by its ``request_id``.

Exit codes: 0 when the job (and every followed child) succeeded, 75
(``EX_TEMPFAIL``) for ``pending`` and ``observation_unavailable`` (run
``resume_cmd``; never resubmit), 1 for a terminal failure or a refusal. The
summary carries the same value as ``wait_exit_code``.

With ``follow_children`` a ``server-cli`` parent that succeeded proves
acceptance only. The observer follows the retained ``child_jobs`` relation
(never job ids printed in output), checks each child's lineage against the
parent, and reports ``ok: true`` only when every child succeeded.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import sys
import time
import uuid
from typing import Any, Callable

from sandbox.jobs import artifacts, digest

# Long enough for most jobs and still under a 10-minute agent shell limit. A
# shorter default made agents poll in a loop.
WAIT_DEFAULT_SECONDS = 300
# How long a wait that saw a job fail looks again for the digest of its log.
DIGEST_SECONDS = 2.0
# The longest wait inside one ordinary agent shell call (`host ... --wait`).
SHELL_WAIT_SECONDS = 480
# An explicit wait may be this long, for a caller that runs it in the background.
WAIT_MAX_SECONDS = 7200
# A remote read starts the CLI on the server. Back off when it keeps seeing
# the same state, up to this interval, and reset when the job progresses.
MAX_READ_INTERVAL = 20.0
# EX_TEMPFAIL: the job was accepted and is not finished (or not observable
# yet). Resume with resume_cmd; a new submission would start a second job.
PENDING_EXIT_CODE = 75
RESUMABLE = frozenset({"pending", "observation_unavailable"})
TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "interrupted"})
# Consecutive settled read failures before the observer stops early.
MAX_READ_FAILURES = 4
TAIL_BYTES = 2000

ReadStatus = Callable[..., dict]
# Returns a retained-output page (or plain text) for the job's tail.
ReadTail = Callable[..., object]


class ObservationReadError(RuntimeError):
    """A status read failed; the job may still be fine.

    ``settled``: asking again cannot give another answer.
    """

    def __init__(self, message: str = "", *, settled: bool = False) -> None:
        super().__init__(message)
        self.settled = settled


def mark_settled(payload: dict, exc: BaseException) -> dict:
    """Say in a failed status read that asking again cannot change the answer."""
    if getattr(exc, "settled", False):
        payload["observation_settled"] = True
    return payload


def clamp_wait_seconds(value: object, *, default: int = WAIT_DEFAULT_SECONDS) -> int:
    """Return a whole-second budget in [1, WAIT_MAX_SECONDS]."""
    if value is None:
        return default
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(WAIT_MAX_SECONDS, seconds))


# Request ids made here and not submitted yet, each with the process that made it.
_own_request_ids: dict[str, int] = {}


def claim_own_request_id(value: str | None) -> bool:
    """Whether this is the first submission of an id made here. True once per id.

    A fork copies the ids, so only the process that made one may claim it.
    """
    return _own_request_ids.pop(value, None) == os.getpid()


def new_request_id() -> str:
    """One request id, bound before transport so a lost ACK can be looked up."""
    request_id = "req-" + uuid.uuid4().hex
    _own_request_ids[request_id] = os.getpid()
    return request_id


def resume_command(job_id: str, remote: str | None, seconds: int | None = None) -> str:
    """The one command that waits for an accepted job, by default for 300 s."""
    target = ["--remote", remote] if remote else ["--local"]
    budget = ["--max-seconds", str(seconds)] if seconds else []
    return shlex.join(["sb", "job-status", job_id, *target, "--wait", *budget, "--follow-children"])


def _time_limit(receipt: dict) -> int | None:
    deadline = receipt.get("deadline")
    seconds = deadline.get("seconds") if isinstance(deadline, dict) else None
    return seconds if type(seconds) is int and seconds > 0 else None


def with_wait_command(receipt: dict, remote: str | None, *, time_limit: int | None = None) -> dict:
    """A copy of an accepted receipt that names both ways to wait for the job.

    ``resume_cmd`` fits one shell call. ``background_wait_cmd`` lasts as long
    as the job may run, for a caller that can leave a command in the
    background. For the CLI the person runs, never for a receipt a server
    returns to its controller: only the controller knows the remote's name.
    """
    job_id = receipt.get("job_id") or receipt.get("parent_job_id")
    if (receipt.get("ok") is False or receipt.get("resume_cmd")
            or not isinstance(job_id, str) or not job_id):
        return receipt
    commands = {"resume_cmd": resume_command(job_id, remote)}
    limit = time_limit or _time_limit(receipt)
    if limit and limit > WAIT_DEFAULT_SECONDS:
        commands["background_wait_cmd"] = resume_command(
            job_id, remote, min(limit, WAIT_MAX_SECONDS))
    return {**receipt, **commands}


def print_wait_command(receipt: dict, remote: str | None) -> None:
    """Name the wait commands on stderr, so stdout keeps the bare job id."""
    commands = with_wait_command(receipt, remote)
    if commands.get("resume_cmd"):
        print(f"accepted, not finished. Wait for it with: {commands['resume_cmd']}", file=sys.stderr)
    if commands.get("background_wait_cmd"):
        print(f"or in the background, until it ends: {commands['background_wait_cmd']}",
              file=sys.stderr)


def request_lookup_command(request_id: str | None, remote: str | None) -> str | None:
    if not request_id:
        return None
    target = ["--remote", remote] if remote else ["--local"]
    return shlex.join(["sb", "job-list", *target, "--json"]) + \
        f"  # find request_id={request_id}"


def acceptance_unknown(*, request_id: str | None, remote: str | None,
                       error_code: str | None = None, error: str | None = None) -> dict:
    """The outcome when admission is unproven: never claim a receipt."""
    lookup = request_lookup_command(request_id, remote)
    return _summary(
        ok=False, status="acceptance_unknown", job_id=None, request_id=request_id,
        error_code=error_code or "acceptance_unknown",
        error=error or "the job submission was not acknowledged; it may or may not exist",
        next_step=("Look the request up by request_id before any new submission; "
                   "re-running the identical job-start with --request-id "
                   f"{request_id} replays the existing receipt instead of starting a second job."
                   if request_id else
                   "Inspect the job list before any new submission."),
        lookup_cmd=lookup,
    )


def wait_exit_code(summary: dict) -> int:
    """0 on success, PENDING_EXIT_CODE while resumable, 1 for anything else."""
    if summary.get("ok") is True:
        return 0
    return PENDING_EXIT_CODE if summary.get("status") in RESUMABLE else 1


def _summary(**fields: Any) -> dict:
    base = {
        "ok": False, "status": None, "job_id": None, "request_id": None,
        "child_job_id": None, "child_status": None, "phase": None,
        "urls": [], "panel_url": None, "login_cmd": None, "tail_output": None,
        "error_code": None, "error": None, "next_step": None, "resume_cmd": None,
    }
    base.update(fields)
    base["wait_exit_code"] = wait_exit_code(base)
    return base


def _read_failed(state: object) -> bool:
    if not isinstance(state, dict):
        return True
    if state.get("ok") is False:
        return True
    return state.get("lifecycle") in (None, "unknown")


class SettledStatus(Exception):
    """A status read that asking again cannot change."""

    settled = True


def stop_on_settled(state: dict, args) -> None:
    """End an output follow when the job's status can never be read."""
    if state.get("observation_settled") is not True:
        return
    try:
        raise SettledStatus(state.get("code"))
    except SettledStatus:
        # A caller finds ``settled`` in the exit's context, as after a failed output read.
        if args.json:
            print(json.dumps(state, sort_keys=True))
        else:
            print(f"error: {state.get('error')} ({state.get('code')}). The status of job "
                  f"{args.job_id} cannot be read, so the follow stopped.", file=sys.stderr)
        raise SystemExit(1)


def status_unread(state: object) -> bool:
    """Whether a remote status read failed in a way that another read may not."""
    return state is None or (isinstance(state, dict) and state.get("ok") is False
                             and state.get("observation_settled") is not True)


def _decoded_result(state: dict) -> dict:
    value = state.get("result")
    if value is None:
        value = state.get("result_json")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _delivery_fields(state: dict) -> dict:
    result = _decoded_result(state)
    urls = result.get("urls")
    if not isinstance(urls, list):
        urls = [result["url"]] if isinstance(result.get("url"), str) else []
    return {
        "urls": [item for item in urls if isinstance(item, str)],
        "panel_url": result.get("panel_url") if isinstance(result.get("panel_url"), str) else None,
        "login_cmd": result.get("login_cmd") if isinstance(result.get("login_cmd"), str) else None,
        "phase": result.get("phase") if isinstance(result.get("phase"), str) else None,
    }


class JobObserver:
    """Poll one job (and optionally its retained children) inside one budget."""

    def __init__(self, read_status: ReadStatus, *, remote: str | None = None,
                 read_tail: ReadTail | None = None, interval: float = 2.0,
                 bounded_reads: bool = False,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 max_read_failures: int = MAX_READ_FAILURES) -> None:
        self.read_status = read_status
        self.remote = remote
        self.read_tail = read_tail
        self.interval = interval
        self.bounded_reads = bounded_reads
        self.clock = clock
        self.sleep = sleep
        self.max_read_failures = max_read_failures
        # The parent's last good status read, kept for callers that also
        # report the raw retained snapshot.
        self.last_state: dict | None = None
        self._settled = False  # whether the last failed read was a settled one

    # -- reads -----------------------------------------------------------
    def _read(self, job_id: str, deadline: float) -> dict | None:
        remaining = deadline - self.clock()
        self._settled = False
        if remaining <= 0:
            return None
        try:
            options = {"budget_seconds": remaining} if self.bounded_reads else {}
            state = self.read_status(job_id, **options)
        except ObservationReadError as exc:
            self._settled = exc.settled
            return None
        return self._checked(state)

    def _checked(self, state: object) -> dict | None:
        if not _read_failed(state):
            return state
        self._settled = isinstance(state, dict) and state.get("observation_settled") is True
        return None

    def _tail(self, job_id: str, deadline: float) -> str | None:
        remaining = deadline - self.clock()
        if self.read_tail is None or remaining <= 0:
            return None
        try:
            options = {"budget_seconds": remaining} if self.bounded_reads else {}
            return page_text(self.read_tail(job_id, **options))
        except Exception:  # noqa: BLE001 - the tail is a courtesy, never the outcome
            return None

    def _until_terminal(self, job_id: str, deadline: float,
                        first: dict | None = None) -> tuple[str, dict | None]:
        """Return ("terminal"|"pending"|"unavailable", last good state)."""
        last_good = None
        failures = settled = 0
        progress = None
        interval = self.interval
        offered = first
        while offered is not None or self.clock() < deadline:
            if offered is not None:
                state = self._checked(offered)
                offered = None
            else:
                state = self._read(job_id, deadline)
            if state is None:
                failures += 1
                settled = settled + 1 if self._settled else 0
                if settled >= self.max_read_failures:
                    break
                delay = min(MAX_READ_INTERVAL, self.interval * 2 ** min(failures - 1, 10))
                interval = self.interval
                progress = None
            elif state.get("lifecycle") in TERMINAL:
                return "terminal", self._with_digest(job_id, state, deadline) if last_good else state
            else:
                last_good = state
                failures = settled = 0
                observed = (state.get("lifecycle"), state.get("health"), state.get("phase"))
                interval = (min(MAX_READ_INTERVAL, interval * 2)
                            if self.remote and observed == progress else self.interval)
                delay = interval
                progress = observed
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(delay, remaining))
        return ("unavailable" if failures else "pending"), last_good

    def _with_digest(self, job_id: str, state: dict, deadline: float) -> dict:
        """Look again, briefly: a job's end is published before the digest of its log."""
        until = min(deadline, self.clock() + DIGEST_SECONDS)
        while digest.pending(state) and self.clock() < until:
            self.sleep(min(.25, until - self.clock()))
            again = self._read(job_id, until)
            if again is not None and again.get("lifecycle") == state["lifecycle"]:
                state = again
        return state

    # -- outcome -----------------------------------------------------------
    def observe(self, job_id: str, *, budget_seconds: int, request_id: str | None = None,
                follow_children: bool = False, first: dict | None = None,
                deadline: float | None = None) -> dict:
        budget = clamp_wait_seconds(budget_seconds)
        until = self.clock() + budget
        deadline = until if deadline is None else min(until, deadline)
        resume = resume_command(job_id, self.remote)
        phase, state = self._until_terminal(job_id, deadline, first)
        self.last_state = state
        request_id = request_id or (state or {}).get("request_id")
        common = {"job_id": job_id, "request_id": request_id, "resume_cmd": resume}

        def out(**fields: Any) -> dict:
            return _summary(**{**common, **fields})

        if phase == "unavailable":
            return out(status="observation_unavailable", error_code="observation_unavailable",
                       next_step=("The job's status could not be read. "
                                  f"Run `{resume}`; never resubmit the job."))
        if phase == "pending":
            return out(status="pending", phase=(state or {}).get("lifecycle"),
                       error_code="wait_budget_expired",
                       next_step=f"The job is still running. Run `{resume}` to keep waiting.")
        lifecycle = state.get("lifecycle")
        delivery = _delivery_fields(state)
        if lifecycle != "succeeded":
            output_cmd = shlex.join(["sb", "job-output", job_id,
                                     *(["--remote", self.remote] if self.remote else ["--local"])])
            return out(**delivery, status=lifecycle, error_code=f"job_{lifecycle}",
                       error=_child_error(state), tail_output=self._tail(job_id, deadline),
                       **digest.field(state),
                       resume_cmd=None, next_step=self._with_files(f"Inspect `{output_cmd}`.", state))
        children = state.get("child_jobs") if follow_children else None
        if not children:
            return out(**delivery, ok=True, status="succeeded", resume_cmd=None, **digest.field(state))
        return self._follow_children(state, children, deadline, out, delivery)

    def _with_files(self, step: str, state: dict) -> str:
        return " ".join(filter(None, (step, artifacts.fetch_hint(state, self.remote))))

    def _follow_children(self, parent: dict, children: object, deadline: float,
                         out: Callable[..., dict], delivery: dict) -> dict:
        resume = resume_command(parent.get("job_id") or "", self.remote)
        malformed = dict(status="child_lineage_invalid", error_code="child_lineage_invalid",
                         resume_cmd=None, next_step="The parent's child_jobs relation is malformed.")
        if not isinstance(children, list):
            return out(**malformed)
        merged = dict(delivery)
        last_child = None
        for entry in children:
            child_id = entry.get("job_id") if isinstance(entry, dict) else None
            if not isinstance(child_id, str) or not child_id:
                return out(**malformed)
            phase, child = self._until_terminal(child_id, deadline)
            if child is not None:
                problem = child_lineage_problem(parent, entry, child)
                if problem is not None:
                    return out(status="child_lineage_invalid", child_job_id=child_id,
                               child_status=child.get("lifecycle"),
                               error_code="child_lineage_invalid", error=problem, resume_cmd=None,
                               next_step="The child job does not belong to this parent; "
                                         "do not trust its outcome.")
            if phase == "unavailable":
                return out(status="observation_unavailable", child_job_id=child_id,
                           error_code="observation_unavailable",
                           next_step=(f"The child job's status could not be read. "
                                      f"Run `{resume}`; never resubmit the job."))
            if phase == "pending":
                return out(status="pending", child_job_id=child_id,
                           child_status=(child or entry).get("lifecycle"), phase="child_running",
                           error_code="wait_budget_expired",
                           next_step=f"The child job is still running. Run `{resume}`.")
            merged.update({key: value for key, value in _delivery_fields(child).items() if value})
            if child.get("lifecycle") != "succeeded":
                return out(**merged, status="child_" + str(child.get("lifecycle")),
                           child_job_id=child_id, child_status=child.get("lifecycle"),
                           error_code=f"child_job_{child.get('lifecycle')}",
                           error=_child_error(child), tail_output=self._tail(child_id, deadline),
                           **digest.field(child),
                           resume_cmd=None,
                           next_step=self._with_files(
                               f"The parent was accepted but child job {child_id} did not succeed.", child))
            last_child = child_id
        return out(**merged, ok=True, status="succeeded", child_job_id=last_child,
                   child_status="succeeded", resume_cmd=None)


def _child_error(child: dict) -> str | None:
    reason = child.get("termination_reason")
    exit_code = child.get("exit_code")
    parts = [f"lifecycle={child.get('lifecycle')}"]
    if reason:
        parts.append(f"reason={reason}")
    if exit_code is not None:
        parts.append(f"exit={exit_code}")
    return " ".join([*parts, *_launch_cause(child)])


def _launch_cause(state: dict) -> list[str]:
    """Why a job's supervisor never started, from its stored result."""
    try:
        failure = json.loads(state.get("result_json") or "{}").get("launch_failure")
    except (AttributeError, TypeError, ValueError):
        return []
    if not isinstance(failure, dict):
        return []
    return [f"launch_{key}={failure[key]}" for key in ("stage", "error_class", "errno")
            if isinstance(failure.get(key), (str, int))]


def child_lineage_problem(parent: dict, entry: dict, child: dict) -> str | None:
    """Why ``child`` is not the retained child named by ``entry``, else None."""
    parent_id = parent.get("job_id")
    if child.get("job_id") not in (None, entry.get("job_id")):
        return "child job id does not match the retained relation"
    if child.get("parent_job_id") != parent_id:
        return "child parent_job_id does not name this parent"
    expected_request = entry.get("request_id")
    if expected_request is not None and child.get("request_id") != expected_request:
        return "child request_id does not match the retained relation"
    for field in ("target_kind", "remote_name"):
        if field in parent and field in child and parent[field] != child[field]:
            return f"child {field} does not match the parent"
    parent_commit, child_commit = parent.get("source_commit"), child.get("source_commit")
    if (parent_commit and child_commit and parent_commit != child_commit
            and not _is_follow_apply(parent, expected_request)):
        return "child source_commit does not match the parent"
    return None


_FOLLOW_ATTEMPT_REQUEST = re.compile(r"follow-[a-z0-9][a-z0-9-]*-[0-9a-f]{16}")


def _is_follow_apply(parent: dict, expected_request: object) -> bool:
    """Whether the retained child is the apply of this parent's follow attempt.

    An attempt applies the commit it prepared in the stack's own clone, so
    that child never has its parent's source commit. Its request id is a hash
    of the parent job id and the attempt's request id, so it is recomputed
    here and compared; it is not guessed from its shape.
    """
    parent_id, attempt = parent.get("job_id"), parent.get("request_id")
    if (not isinstance(parent_id, str) or not isinstance(attempt, str)
            or _FOLLOW_ATTEMPT_REQUEST.fullmatch(attempt) is None):
        return False
    from sandbox.application.server_cli import nested_request_id
    return expected_request == nested_request_id(parent_id, f"{attempt}-apply")


# -- CLI adapters ------------------------------------------------------------
# Key reads and payload writes live here, not in the protocol-fingerprinted
# command module, so the wait surface never changes a recorded control shape.

def page_text(page: object) -> str | None:
    """The text of one retained-output page (or a plain string)."""
    if isinstance(page, dict):
        page = page.get("data")
    return page if isinstance(page, str) and page else None


def is_acceptance_unknown(exc: BaseException) -> bool:
    detail = getattr(exc, "detail", None)
    return isinstance(detail, dict) and detail.get("acceptance") == "unknown"


def acceptance_unknown_from_error(exc: BaseException, *, request_id: str | None,
                                  remote: str | None) -> tuple[dict, str]:
    """The JSON payload and the human line for a lost acknowledgement."""
    payload = acceptance_unknown(request_id=request_id, remote=remote,
                                 error_code=getattr(exc, "code", None), error=str(exc)[:500])
    detail = getattr(exc, "detail", None) or {}
    for key in ("lookup", "lookup_cmd", "recorded_job_id"):
        if detail.get(key):
            payload[key] = detail[key]
    return payload, (f"{payload['status']}: {payload['error']}. {payload['next_step']}"
                     + lookup_hint({"detail": detail}))


def no_receipt_text(payload: dict) -> str:
    """What a failed remote submission or control call left behind, in one sentence."""
    if payload.get("acceptance") == "not_accepted":
        return "Nothing was submitted."
    if payload.get("retryable"):
        return "No remote job receipt was established; retrying the same command is safe."
    return "No remote job receipt was established; inspect remote state before retrying."


def lookup_hint(payload: dict) -> str:
    """The sentence naming the lookup command of a lost job answer, or nothing."""
    detail = payload.get("detail")
    if not isinstance(detail, dict):
        return ""
    recorded, command = detail.get("recorded_job_id"), detail.get("lookup_cmd")
    known = (f" The server has job {recorded} with this request id, but it may be from an earlier "
             "submission." if detail.get("lookup") == "unproven"
             else f" The server recorded job {recorded}, but not yet that it was queued or started."
             if detail.get("lookup") == "not_launched_yet"
             else f" The server recorded job {recorded}, but its command did not run.")
    return ((known if recorded else "")
            + (f" Look it up with: {command}" if command else ""))


def wait_for_receipt(accepted: dict, observer: JobObserver, *, budget_seconds: object,
                     request_id: str | None, announce: bool, deadline: float | None = None) -> dict:
    """Observe an accepted job inside the budget and merge the outcome into ``accepted``.

    Returns the last good status read (empty when none), which callers keep
    as the receipt's ``result`` for compatibility.
    """
    request_id = accepted.get("request_id") or request_id
    if announce:
        # The receipt is the one thing a caller must not lose: print it before
        # the wait so an interrupted wait can still be resumed.
        resume = resume_command(accepted["job_id"], observer.remote)
        print(f"accepted job_id={accepted['job_id']} request_id={request_id}\n"
              f"Wait for it with: {resume}",
              file=sys.stderr, flush=True)
    budget = clamp_wait_seconds(budget_seconds, default=WAIT_DEFAULT_SECONDS)
    bound = {} if deadline is None else {"deadline": deadline}
    summary = observer.observe(accepted["job_id"], budget_seconds=budget,
                               request_id=request_id, follow_children=True, **bound)
    accepted.update(summary)
    accepted["acceptance"] = "accepted"
    return observer.last_state or {}


_REMOVED_MARKS = ("[REDACTED]", "[REDACTION_FAILED]")


def _data_removed(page: dict) -> bool:
    text = page_text(page)
    if text is not None and page.get("encoding") == "base64":
        try:
            text = base64.b64decode(text).decode("utf-8", "replace")
        except ValueError:
            return False
    return text is not None and any(mark in text for mark in _REMOVED_MARKS)


DATA_REMOVED_WARNING = (
    "Sandbox removed text that looks like a secret from this output and marked each place "
    "[REDACTED] or [REDACTION_FAILED]. If the job printed base64 or another encoded file, "
    "that copy is damaged: do not decode it. To fetch a file whole, add a test plan to the "
    "project's sandbox.config.json: runtime.testPlans.fetch.steps = "
    '[{"id": "file", "argv": [COMMAND...], "artifacts": ["PATH"]}]. Run '
    "`sb test matrix --plan fetch`, then `sb job-artifacts CHILD_ID --json` and "
    "`sb job-artifact-get CHILD_ID ARTIFACT_ID --output-file FILE` "
    "(add --remote NAME to each for a remote job).")


def transport_read(args: object) -> bool:
    """Whether another machine's Sandbox asked for this page, by the options it always sends first.

    That reader marks the page itself and keeps the stored bytes, so it gets
    the page unchanged. Older controllers send the same options.
    """
    argv = tuple(getattr(args, "_server_cli_argv", None) or ())
    return argv[:1] == ("job-output",) and argv[2:7:2] in (
        ("--stream", "--max-bytes", "--encoding"), ("--stream", "--encoding", "--max-bytes"))


def marked_page(page: dict) -> dict:
    """The page a person's own CLI prints, saying when data was removed from it."""
    if not _data_removed(page):
        return page
    return {**page, "data_removed": True, "warning": DATA_REMOVED_WARNING}


def next_page_command(page: dict, args: object) -> str | None:
    """The command for the rest of a page that was cut at its size limit."""
    cursor = page.get("cursor")
    if not page.get("has_more") or not isinstance(cursor, str) or not cursor:
        return None
    remote = getattr(args, "remote", None)
    command = ["sb", "job-output", args.job_id, *(["--remote", remote] if remote else ["--local"]),
               "--stream", args.stream, "--cursor", cursor]
    for option, value, default in (("--max-bytes", getattr(args, "max_bytes", None), 65536),
                                   ("--encoding", args.encoding, "utf8"),
                                   ("--profile", getattr(args, "profile", None), "full")):
        if value not in (None, default):
            command += [option, str(value)]
    return shlex.join(command)


def print_page_notes(page: dict, args: object, *, last: bool) -> None:
    """Say on stderr what a plain page does not show: a cut, or removed data."""
    if _data_removed(page):
        print(f"warning: {DATA_REMOVED_WARNING}", file=sys.stderr)
    command = next_page_command(page, args) if last else None
    if command:
        print(f"output cut here; more is retained. Next page: {command}", file=sys.stderr)


def refusal_from_error(exc: BaseException, default_code: str) -> dict:
    """A typed refusal for an error whose text may start with its own code."""
    code, separator, detail = str(exc).partition(": ")
    if not separator or re.fullmatch(r"[a-z][a-z0-9_]{2,63}", code) is None:
        code, detail = default_code, str(exc)
    return {"ok": False, "status": "refused", "code": code, "error": detail[:500]}


def refusal_text(refusal: dict) -> str:
    return f"{refusal['code']}: {refusal['error']}"


def wait_succeeded(summary: dict) -> bool:
    return summary.get("ok") is True


def wait_failure_exit_code(summary: dict) -> int:
    """The non-zero exit for a wait that did not succeed (75 resumable, else 1)."""
    return wait_exit_code(summary) or 1


def wait_details_text(summary: dict) -> str:
    """Human lines after the receipt line; empty for a plain success."""
    lines = []
    if summary.get("child_job_id"):
        lines.append(f"child {summary['child_job_id']} {summary.get('child_status')}")
    if not wait_succeeded(summary):
        line = f"{summary.get('job_id')} status={summary.get('status')} code={summary.get('error_code')}"
        if summary.get("error"):
            line += f" error={summary['error']}"
        lines.append(line)
        if summary.get("next_step"):
            lines.append(summary["next_step"])
        if summary.get("tail_output") and not digest.field(summary):
            lines.append(summary["tail_output"].rstrip())
    lines.extend(digest.field(summary).values())
    lines.extend(url for url in summary.get("urls") or () if isinstance(url, str))
    return "\n".join(lines)


def status_wait_text(summary: dict) -> str:
    head = f"{summary.get('job_id')} status={summary.get('status')}"
    if summary.get("child_job_id"):
        head += f" child={summary['child_job_id']} ({summary.get('child_status')})"
    details = wait_details_text({**summary, "child_job_id": None})
    return head + ("\n" + details if details else "")
