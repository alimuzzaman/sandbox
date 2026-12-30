"""`sb host follow kick --name STACK [--wait]`: look for new commits now, and wait for the build.

One kick is one short job on the server: it runs the timer's own poll for this
follow and says what the poll found. The waiting stays with the caller, so no
job slot is held for it. A build that was already running is joined; it may be
of older commits, so another kick follows when it ends. Polls and builds keep
their locks: a kick never starts a second build of a stack.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import io
import json
import math
import shlex
import sys
import time

from sandbox.application import job_wait
from sandbox.hosting.follow import diagnostics

# Without --wait only the kick itself is waited for: its 120 s limit and a start.
KICK_SECONDS = 150
RETRY_SECONDS = 15
LOG_LINES = 15
STILL_RUNNING = job_wait.PENDING_EXIT_CODE
UNCHANGED = frozenset({"up_to_date", "unused_change"})
# Somebody else holds the poll or the stack: the same commits are tried again.
BUSY = frozenset({"poll_running", "poll_timeout", "attempt_state_unknown", "submission_unknown",
                  "target_lease_held", "target_lease_unreadable", "stack_apply_active",
                  "stack_apply_outcome_unknown", "stack_reaping"})
# A build and its apply may take almost this long; a stack held for longer is stuck.
STUCK_SECONDS = 3 * 3600
# The build stopped waiting for its stack apply, which went on.
APPLY_WENT_ON = "follow_apply_wait_deadline"
_NO_ANSWER = frozenset({"server_cli_acceptance_unknown", "server_cli_execution_unavailable"})


def add_arguments(parser) -> None:
    """Here, not in cli.py: this option never leaves the caller, so it is no part of the remote job protocol."""
    parser.add_argument("--max-wait", type=int, default=None, metavar="SECONDS",
        help="host follow kick: stop waiting after this long (default 480); the build goes on")


def claims(args) -> bool:
    return (getattr(args, "action", None) == "follow" and getattr(args, "image_action", None) == "kick"
            and not getattr(args, "_kick_inner", False))


class _Server:
    """Where the kick runs and its jobs are read: a joined remote, or with --here this host."""

    def __init__(self, args):
        self.remote = None if args.here else args.remote
        self.target = ["--here"] if args.here else ["--remote", args.remote or ""]
        self.args = copy.copy(args)
        # The job on the server gets this command and nothing of the waiting.
        self.args._server_cli_argv = ["host", "follow", "kick", *self.target, "--name", args.name, "--json"]
        self.args._kick_inner = self.args.wait = self.args.json = True

    @functools.cached_property
    def _jobs(self):
        from sandbox.hosting.host_wait import _observer
        return _observer(self.remote, include_tail=False)

    def kick(self, seconds: float) -> dict | None:
        """What the server's poll found; None when this is no joined remote."""
        deadline = time.monotonic() + seconds
        if self.args.here:
            from sandbox.hosting import server_cli_here
            from sandbox.jobs.scheduler import FAST_LANE_MAX_DEADLINE_SECONDS
            if self.args.timeout is None:
                self.args.timeout = FAST_LANE_MAX_DEADLINE_SECONDS
            self.args._here_submitted, self.args._here_job_id, self.args._here_request_id = False, None, None
            self.args._here_wait_seconds = deadline - time.monotonic()
            answer = server_cli_here.outcome(self.args)
        else:
            answer = self._kick_remote(deadline)
        # A repeated kick is a new request; only the first may carry the caller's id.
        self.args.request_id = self.args._server_cli_request_id = None
        return answer

    def _kick_remote(self, deadline: float) -> dict | None:
        from sandbox.hosting.host_wait import _last_json
        from sandbox.hosting.server_cli_dispatch import dispatch_host_if_selected
        self.args._server_cli_receipt, self.args._server_cli_submission_started = None, False
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed):
                if not dispatch_host_if_selected(self.args, deadline=deadline):
                    return None
        except SystemExit:
            refusal = _last_json(printed.getvalue()) or {
                "code": "follow_kick_failed",
                "request_id": getattr(self.args, "_server_cli_request_id", None),
                "acceptance": "unknown" if self.args._server_cli_submission_started else "not_accepted"}
            if refusal.get("code") in _NO_ANSWER and self._too_old(deadline):
                refusal = {"code": "follow_kick_unsupported",
                           "error": f"the Sandbox on {self.remote} is too old for this command. Its timer still "
                                    f"looks every 5 minutes; update it with `sb remote service migrate`"}
            return {**refusal, "ok": False}
        receipt = job_wait.with_wait_command(self.args._server_cli_receipt, self.remote)
        job_id = receipt["job_id"]
        accepted = {"ok": False, "acceptance": "accepted", "job_id": job_id,
                    "request_id": receipt.get("request_id") or self.args._server_cli_request_id,
                    "resume_cmd": receipt["resume_cmd"]}
        try:
            ended = self.wait(job_id, deadline - time.monotonic())
        except Exception:  # noqa: BLE001 -- no observation can undo a confirmed receipt
            return {**accepted, "code": "kick_observation_unavailable",
                    "error": "the kick job's status could not be read"}
        if ended.get("status") in job_wait.RESUMABLE:
            return {**accepted, "code": "kick_not_finished",
                    "error": "the server has not returned the kick's answer yet"}
        return self.result(job_id, deadline - time.monotonic()) or {
            **accepted, "code": "kick_answer_unreadable",
            "error": ended.get("error") or "the kick ran, but its answer could not be read"}

    def _too_old(self, deadline: float) -> bool:
        """Asked only after a failure: without --remote the command refuses, or is not known at all."""
        from sandbox.core import _remote
        from sandbox.hosting.server_login_url import _SB
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            remote = _remote.get_remote(self.remote, budget_seconds=min(15, remaining))
            reply = _remote.ssh_run(remote, _SB + "host follow kick --json", timeout=60, deadline=deadline)
            return reply.returncode == 2 and "invalid choice: 'kick'" in (reply.stderr or "")
        except Exception:  # noqa: BLE001 -- the first failure is the answer then
            return False

    def wait(self, job_id: str, seconds: float) -> dict:
        if seconds <= 0:
            return {"ok": False, "status": "pending"}
        deadline = time.monotonic() + seconds
        return self._jobs[0].observe(job_id, budget_seconds=math.ceil(seconds), deadline=deadline)

    def result(self, job_id: str, seconds: float) -> dict | None:
        from sandbox.hosting.host_wait import _command_result
        if seconds <= 0:
            return None
        deadline = time.monotonic() + seconds
        return _command_result(self._jobs[1], self.remote, job_id, deadline=deadline)

    def log(self, job_id: str, seconds: float) -> str:
        from sandbox.hosting.host_wait import _log_tail
        if seconds <= 0:
            return ""
        deadline = time.monotonic() + seconds
        return _log_tail(self._jobs[1], self.remote, job_id, size=diagnostics.TAIL_BYTES, deadline=deadline)

    def command(self, *words: str) -> str:
        return shlex.join(["sb", "host", *words, *self.target])

    def log_command(self, job_id: str) -> str:
        where = ["--remote", self.remote] if self.remote else ["--local"]
        return shlex.join(["sb", "job-output", job_id, *where, "--tail-bytes", str(diagnostics.TAIL_BYTES)])


def _found(answer: dict) -> tuple[str, str | None, str | None]:
    """(started | joined | unchanged | busy | unknown | failed, reason, error) of one kick."""
    if answer.get("ok") is not True:
        # A server job took the kick, or may have: without its answer nothing is known.
        kind = "unknown" if answer.get("acceptance") in ("unknown", "accepted") else "failed"
        return kind, answer.get("code"), answer.get("error")
    poll = answer.get("poll") or {}
    action, reason = poll.get("action"), poll.get("reason")
    if reason == "attempt_running" or (reason == "submitted" and poll.get("replayed")):
        return "joined", reason, None
    if action == "start" and reason == "submitted":
        return "started", reason, None
    if reason in UNCHANGED:
        return "unchanged", reason, None
    if reason == "poll_no_answer":
        return "unknown", reason, poll.get("error")
    # A poll that broke after it started a build: the next one finds that build.
    broke = action == "error" and (answer.get("attempt") or {}).get("status") in ("submitting", "running")
    if reason in BUSY or action == "settled" or broke:
        return "busy", reason, None
    return "failed", reason, poll.get("error")


def _kick(server: _Server, name: str, *, wait: bool, limit: int, clock=time.monotonic,
          sleep=time.sleep) -> tuple[dict, int] | None:
    started = clock()
    limit = limit if wait else KICK_SECONDS
    built = False

    def left() -> float:
        return limit - (clock() - started)

    def done(result: str, code: int, *, job_id: str | None = None, **fields) -> tuple[dict, int]:
        payload = {"ok": code == 0, "action": "follow-kick", "stack": name, "result": result,
                   "seconds": round(clock() - started, 1), **fields}
        if job_id:
            payload["log_cmd"] = server.log_command(job_id)
            if code == STILL_RUNNING:
                payload["job_id"] = job_id
        if code == STILL_RUNNING or result == "started":
            payload.setdefault("wait_cmd", server.command("follow", "kick", "--name", name, "--wait"))
        return {key: value for key, value in payload.items() if value is not None}, code

    def failed(attempt: dict, reason: str | None, **fields) -> tuple[dict, int]:
        apply_job = attempt.get("apply_job_id")
        job_id = apply_job or attempt.get("job_id")
        log = server.log(job_id, left()) if job_id else ""
        diagnostic = diagnostics.explain(reason, apply_job_id=apply_job, log=log)
        tail = [line for line in log.splitlines()
                if line.strip() and not line.startswith('{"action": "follow-apply"')][-LOG_LINES:]
        next_cmd = fields.pop("next_cmd", None)
        if not next_cmd and apply_job:
            next_cmd = server.command("follow", "status", "--name", name, "--json")
        return done("failed", 1, job_id=job_id, reason=reason, log_tail=tail if job_id else None,
                    failure_code=diagnostic["code"], phase=diagnostic["phase"], next_step=diagnostic["next_step"],
                    next_cmd=next_cmd, **fields)

    def end_of_apply(job_id: str, heads: dict | None) -> tuple[dict, int]:
        """The build gave up on its apply job; that job's own end is the answer."""
        ended = server.wait(job_id, left() if wait else min(1, left()))
        if ended.get("status") == "pending":
            return done("still_running", STILL_RUNNING, job_id=job_id, heads=heads, reason=APPLY_WENT_ON)
        if ended.get("status") in job_wait.RESUMABLE:
            return done("unknown", STILL_RUNNING, job_id=job_id, heads=heads, reason=APPLY_WENT_ON,
                        error="the state of the stack apply job could not be read",
                        next_cmd=server.command("follow", "status", "--name", name, "--json"))
        if ended.get("ok") is True:
            return done("applied", 0, job_id=job_id, heads=heads)
        return failed({"apply_job_id": job_id}, f"stack_apply_{ended.get('status')}", heads=heads)

    while True:
        answer = server.kick(left())
        if answer is None:
            return None
        kind, reason, error = _found(answer)
        poll, attempt = answer.get("poll") or {}, answer.get("attempt") or {}
        job_id = poll.get("job_id") or attempt.get("job_id")
        heads = (attempt.get("heads") if kind in ("started", "joined") else None) or poll.get("heads")
        if kind == "unknown":
            acceptance, request_id = answer.get("acceptance"), answer.get("request_id")
            kick_job = answer.get("job_id")
            if kick_job and acceptance == "accepted":
                resume_cmd = answer.get("resume_cmd") or job_wait.resume_command(kick_job, server.remote)
                result = "still_running" if reason in {"kick_not_finished", "host_here_job_unfinished"} else "unknown"
                return done(result, STILL_RUNNING, job_id=kick_job, reason=reason, error=error,
                            acceptance=acceptance, request_id=request_id, resume_cmd=resume_cmd, wait_cmd=resume_cmd)
            if acceptance == "unknown":
                return done("unknown", STILL_RUNNING, reason=reason, error=error, acceptance=acceptance,
                            request_id=request_id, wait_cmd=None,
                            lookup_cmd=job_wait.request_lookup_command(request_id, server.remote))
            return done("unknown", STILL_RUNNING, reason=reason, error=error)
        if kind == "unchanged":
            return done("applied" if built else "unchanged", 0, heads=heads, reason=None if built else reason)
        if kind == "failed":
            if attempt.get("reason") == APPLY_WENT_ON and attempt.get("apply_job_id"):
                return end_of_apply(attempt["apply_job_id"], heads)
            if reason in ("waiting_after_failure", "submission_refused") or poll.get("next_command"):
                # These commits were built before and failed: that build says why.
                next_cmd = poll.get("next_command")
                if not next_cmd and attempt.get("status") == "unknown":
                    next_cmd = server.command("follow", "status", "--name", name, "--json")
                if not next_cmd and not attempt.get("apply_job_id") and attempt.get("job_id"):
                    next_cmd = server.command("follow", "run-now", "--name", name)
                return failed(attempt, attempt.get("reason") or reason, heads=heads, next_cmd=next_cmd,
                              error=error or attempt.get("error"))
            next_cmd = server.command("stack", "ttl", "--name", name, "--ttl", "7d", "--confirm") \
                if reason == "stack_expired" else None
            return done("failed", 1, heads=heads, reason=reason, error=error, next_cmd=next_cmd)
        if kind in ("started", "joined") and job_id:
            if not wait:
                return done("started", 0, job_id=job_id, heads=heads, joined=kind == "joined")
            print(f"sb host follow kick: {'joined the running build' if kind == 'joined' else 'building'}, "
                  f"job {job_id}", file=sys.stderr, flush=True)
            ended = server.wait(job_id, left())
            if ended.get("status") in job_wait.RESUMABLE:
                return done("still_running", STILL_RUNNING, job_id=job_id, heads=heads)
            if kind == "joined":
                built = built or ended.get("ok") is True
                if left() <= 0:
                    return done("still_running", STILL_RUNNING, reason="newer_commits_not_checked", heads=heads)
                continue
            outcome = server.result(job_id, left())
            if outcome is None:
                return done("unknown", STILL_RUNNING, job_id=job_id, heads=heads, reason="build_answer_unreadable",
                            error=ended.get("error") or "the build ended, but its answer could not be read")
            status = outcome.get("status") or ("succeeded" if ended.get("ok") is True else "failed")
            if status == "succeeded":
                return done("applied", 0, job_id=job_id, heads=heads)
            reason = outcome.get("reason") or outcome.get("code") or ended.get("error")
            if reason == APPLY_WENT_ON and outcome.get("apply_job_id"):
                return end_of_apply(outcome["apply_job_id"], heads)
            if status != "busy":
                return failed({**outcome, "job_id": job_id}, reason, heads=heads,
                              next_cmd=outcome.get("next_command"))
        held = str(reason).startswith("target_lease_")
        see_holder = server.command("busy") if held else None
        if held and (poll.get("busy_seconds") or 0) > STUCK_SECONDS:
            return done("failed", 1, heads=heads, reason=reason, next_cmd=see_holder,
                        error=f"the stack has been held for {poll['busy_seconds'] // 3600} hours, longer than an "
                              "apply can take, and waiting will not free it; next_cmd shows it, and "
                              "docs/remote-hosting.md (host_apply_lease_held) says how to free it")
        if not wait or left() <= RETRY_SECONDS:
            return done("still_running", STILL_RUNNING, heads=heads, reason=reason, next_cmd=see_holder)
        sleep(RETRY_SECONDS)


def _text(payload: dict) -> str:
    words = {"started": "a build is running", "still_running": "not finished; the server goes on",
             "unchanged": "nothing new to build", "unknown": "no clear answer"}
    result = payload["result"]
    lines = [f"{payload['stack']}: {words.get(result, result)} ({payload['seconds']} s)"]
    lines += [f"  {repo} {str(commit)[:12]}" for repo, commit in (payload.get("heads") or {}).items()]
    lines += [f"{key}: {payload[key]}" for key in ("reason", "error") if payload.get(key)]
    if payload.get("job_id"):
        lines.append(f"job: {payload['job_id']}")
    lines += ["  " + line for line in payload.get("log_tail") or ()]
    if payload.get("next_step"):
        lines.append(payload["next_step"])
    lines += [f"{label}: {payload[key]}" for label, key in (
        ("wait for it", "wait_cmd"), ("find the request", "lookup_cmd"),
        ("log", "log_cmd"), ("next", "next_cmd")) if payload.get(key)]
    return "\n".join(lines)


def run(args) -> bool:
    """Kick, print one result and exit; False leaves the command to its ordinary path."""
    from sandbox.application.server_cli import server_cli_context_if_selected
    from sandbox.core import die
    from sandbox.hosting.follow import spec as follow_spec
    from sandbox.services.redaction import redact_structure
    try:
        if server_cli_context_if_selected() is not None:
            return False  # The job on the server: host_follow runs the poll.
    except Exception:  # noqa: BLE001 -- the ordinary path reports a lost job context
        return False
    if not args.here and not args.remote:
        return False
    try:
        follow_spec.validate_name(args.name)
    except follow_spec.FollowError as exc:
        die(f"{exc.code}: {exc.message}", 2)
    limit = args.max_wait if args.max_wait is not None else job_wait.SHELL_WAIT_SECONDS
    if not 1 <= limit <= job_wait.WAIT_MAX_SECONDS:
        die(f"--max-wait takes 1 to {job_wait.WAIT_MAX_SECONDS} seconds", 2)
    ended = _kick(_Server(args), args.name, wait=args.wait or args.max_wait is not None, limit=limit)
    if ended is None:
        return False
    payload, code = redact_structure(ended[0]), ended[1]
    print(json.dumps(payload, sort_keys=True) if args.json else _text(payload))
    if code:
        raise SystemExit(code)
    return True
