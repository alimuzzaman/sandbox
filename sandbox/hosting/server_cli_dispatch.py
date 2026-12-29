"""Select installed owner execution before controller hosting preflight.

Only a registered joined Tailscale target selects this path. The durable job
adapter owns admission, source staging, deadlines and the original receipt.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

STACK_REF_CONTRACT = 'job.server-cli-stack-ref.v1'
# Advertised outside the job ``capabilities`` list: older controllers refuse
# any contract they do not know there, which would break their job-start.
SOURCE_BRANCH_CONTRACT = 'job.server-cli-source-branch.v1'
NESTED_APPLY_CONTRACT = 'job.server-cli-project-dir-apply.v1'
SOURCE_BRANCH_OPTION = '--server-cli-source-branch'
_SOURCE_BRANCH_ACTIONS = frozenset({'apply', 'recover'})


class StackRefBindingError(RuntimeError):
    code = 'server_cli_stack_ref_unavailable'


def stack_ref_contract_available():
    """The real installed host parser and receiver must compose this option."""
    from sandbox.application.command_selection import selected_invocation, CommandSelectionUnavailable
    try:
        selected = selected_invocation(('host', 'stack', 'up', '--server-cli-stack-ref={}'))
        return selected is not None and selected.command == ('host', 'stack') and callable(resolve_stack_ref)
    except CommandSelectionUnavailable:
        return False


def resolve_stack_ref(args, checkout):
    """Use retained source provenance without inventing a branch in Git."""
    from sandbox.application.server_cli import server_cli_context_if_selected, validate_owner_current
    from sandbox.commands.host_stack import resolve_ref
    from sandbox.hosting.stack_template import StackRef
    packed = getattr(args, 'server_cli_stack_ref', None)
    context = server_cli_context_if_selected()
    if packed is None:
        return resolve_ref(checkout, getattr(args, 'ref', None))
    if context is None:
        raise StackRefBindingError('server_cli_stack_ref_requires_retained_job')
    if not isinstance(packed, str) or len(packed) > 4096:
        raise StackRefBindingError('server_cli_stack_ref_unavailable')
    try:
        value = json.loads(packed)
    except ValueError:
        raise StackRefBindingError('server_cli_stack_ref_invalid') from None
    if (not isinstance(value, dict) or set(value) != {'ref', 'commit', 'ref_branch'}
            or any(not isinstance(item, str) for item in value.values())
            or any(len(item) > 1024 or any(ord(char) < 32 for char in item) for item in value.values())
            or not value['ref'] or value['ref'] != (getattr(args, 'ref', None) or 'HEAD').strip()
            or value['commit'] != context.source_commit
            or Path(context.project_root).resolve() != Path(checkout).resolve()
            or '--server-cli-stack-ref=' + packed not in context.argv):
        raise StackRefBindingError('server_cli_stack_ref_mismatch')
    if validate_owner_current(context.owner) != context:
        raise StackRefBindingError('server_cli_stack_ref_owner_changed')
    actual = resolve_ref(checkout, 'HEAD')
    if actual.commit != context.source_commit:
        raise StackRefBindingError('server_cli_stack_ref_source_changed')
    try:
        ref = StackRef(**value)
    except ValueError:
        raise StackRefBindingError('server_cli_stack_ref_invalid') from None
    if validate_owner_current(context.owner) != context:
        raise StackRefBindingError('server_cli_stack_ref_owner_changed')
    return ref


class SourceBranchBindingError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def source_branch_contract_available():
    """The real installed host parser and receiver must compose this option."""
    from sandbox.application.command_selection import selected_invocation, CommandSelectionUnavailable
    try:
        selected = selected_invocation(('host', 'apply', SOURCE_BRANCH_OPTION + '={}'))
        return selected is not None and selected.command == ('host', 'apply') and callable(resolve_source_branch)
    except CommandSelectionUnavailable:
        return False


def _head_commit(checkout):
    from sandbox.core import _remote
    result = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(checkout),
        env=_remote.git_environment(), capture_output=True, text=True, check=False, timeout=15)
    commit = (result.stdout or '').strip().lower()
    if result.returncode != 0 or re.fullmatch('[0-9a-f]{40}', commit) is None:
        return None
    return commit


def _branch_name_valid(branch):
    from sandbox.core import _remote
    if (not isinstance(branch, str) or not branch or len(branch) > 255 or branch == 'HEAD'
            or branch.startswith('-') or any(ord(char) < 33 or ord(char) == 127 for char in branch)):
        return False
    result = subprocess.run(['git', 'check-ref-format', 'refs/heads/' + branch],
        env=_remote.git_environment(), capture_output=True, text=True, check=False, timeout=15)
    return result.returncode == 0


def resolve_source_branch(checkout):
    """The deploy-policy branch for a project-dir apply.

    Outside a retained server-CLI job this is the checkout's own branch, as
    before. Inside one, the staged checkout is detached, so the branch is the
    one the controller bound into the retained argv, valid only for the exact
    staged commit of this job.
    """
    from sandbox.core import _remote
    branch = bound_source_branch(checkout)
    # No retained job, or a controller without this contract: Git decides.
    return _remote.current_branch(checkout) if branch is None else branch


def bound_source_branch(checkout):
    """The validated controller-bound branch, or None when none was bound."""
    from sandbox.application.server_cli import server_cli_context_if_selected, validate_owner_current
    context = server_cli_context_if_selected()
    if context is None:
        return None
    argv = tuple(context.argv)
    head = argv.index('--') if '--' in argv else len(argv)
    bound = [value for value in argv[:head] if value.split('=', 1)[0] == SOURCE_BRANCH_OPTION]
    if not bound:
        return None
    if len(bound) != 1 or '=' not in bound[0]:
        raise SourceBranchBindingError('server_cli_source_branch_mismatch')
    packed = bound[0].split('=', 1)[1]
    if len(packed) > 4096:
        raise SourceBranchBindingError('server_cli_source_branch_invalid')
    try:
        value = json.loads(packed)
    except ValueError:
        raise SourceBranchBindingError('server_cli_source_branch_invalid') from None
    if (not isinstance(value, dict) or set(value) != {'branch', 'commit'}
            or not isinstance(value['commit'], str) or not _branch_name_valid(value['branch'])):
        raise SourceBranchBindingError('server_cli_source_branch_invalid')
    if (not isinstance(context.source_commit, str) or value['commit'] != context.source_commit
            or Path(context.project_root).resolve() != Path(checkout).resolve()):
        raise SourceBranchBindingError('server_cli_source_branch_mismatch')
    if validate_owner_current(context.owner) != context:
        raise SourceBranchBindingError('server_cli_source_branch_owner_changed')
    if _head_commit(checkout) != context.source_commit:
        raise SourceBranchBindingError('server_cli_source_branch_source_changed')
    return value['branch']


def dispatch_host_if_selected(args, *, deadline: float | None = None) -> bool:
    from sandbox.commands import host_follow_kick
    if host_follow_kick.claims(args) and host_follow_kick.run(args):
        return True
    from sandbox.hosting import host_wait
    waiting = host_wait.take(args)
    answer_wanted = host_wait.prints_answer(args)
    if waiting and not (host_wait.supported(args) or answer_wanted):
        from sandbox.core import die
        die(host_wait.UNSUPPORTED)
    if status_lists_everything(args):
        args.all = True
        print("no target named and no sandbox.hosting.yml here: listing everything recorded on "
              + args.remote, file=sys.stderr)
    names_listed = _is_server_held_list(args)
    if names_listed:
        # The job's receipt is not the list. Wait for the job and print its answer.
        args.wait = waiting = True
        if getattr(args, "_server_cli_argv", None) and not getattr(args, "json", False):
            args._server_cli_argv = [*args._server_cli_argv, "--json"]
    elif answer_wanted:
        args.wait = waiting = True
    if getattr(args, "action", None) == "login-url" and getattr(args, "here", False):
        # The installed owner's side of a joined remote's login-url. It runs
        # before configuration writers and answers with one JSON line.
        from sandbox.hosting.server_login_url import run_here
        run_here(args)
        return True
    if getattr(args, "action", None) == "share" and getattr(args, "here", False):
        # The installed owner's side of a joined remote's share create|list|revoke.
        from sandbox.hosting.server_share import run_here as share_here
        share_here(args)
        return True
    from sandbox.hosting import server_cli_here
    if server_cli_here.claims(args):
        # The installed owner on the host itself (Fix 5): the same server CLI
        # job a controller submits, admitted locally. Never falls through.
        server_cli_here.dispatch(args)
        return True
    from sandbox.application.server_cli_source_repair import dispatch_if_selected
    if dispatch_if_selected(args):
        return True
    generated_request_id = not getattr(args, "request_id", None)
    try:
        dispatched = _dispatch_host_if_selected(args, deadline=deadline)
    except Exception as error:
        report_dispatch_failure(args, error, fresh=generated_request_id, deadline=deadline)
    accepted = getattr(args, "_server_cli_receipt", None)
    if waiting and accepted is not None and not getattr(args, "_kick_inner", False):
        # Outside the handler above: a failed wait never means a failed submission.
        render = None
        if names_listed:
            from sandbox.commands.host_tailnet_name import _emit as render
        host_wait.finish(accepted, remote=args.remote, as_json=bool(getattr(args, "json", False)),
                         render=render, relay=answer_wanted)
    return dispatched


def report_dispatch_failure(args, error, *, fresh, deadline=None):
    """Print one refusal for a server CLI dispatch that raised, and exit 1.

    ``server_cli_acceptance_unknown`` is only for a job that may have reached
    the server. Every failure before that names its own cause and says
    ``submitted: false``. ``fresh``: Sandbox made the request id, so no earlier
    attempt can have used it. With the caller's own id such a failure keeps
    ``acceptance: unknown``, because this attempt cannot see an earlier one.
    """
    from sandbox.core._remote import RemoteBranchDiverged
    from sandbox.transports.remote_jobs import (
        RemoteJobAdmissionError, RemoteJobTransportError, RemoteJobWorkspaceBusy)
    code = getattr(error, "code", None)
    unsent = bool(getattr(error, "server_cli_not_submitted", False))
    _tailnet_ssh_failure(args, error, fresh=fresh)
    if deadline is not None:
        from sandbox.application.server_cli import ServerCLIDeadlineExpired
        if isinstance(error, ServerCLIDeadlineExpired):
            _not_sent(args, "server_cli_admission_deadline",
                      "the caller's wait limit expired before this submission could start.", fresh=fresh)
    if code == "server_cli_capability_unavailable" or (unsent and code == "server_cli_stdin_unavailable"):
        # Raised with this codebase's own text, always before the submission.
        _failure(args, "server_cli_execution_unavailable", unknown=False,
                 error="Not submitted: " + _cause_text(error))
    busy = _source_busy(error)
    if isinstance(error, RemoteBranchDiverged):
        # Git refused the source push.
        _not_sent(args, error.error_code, str(error), fresh=fresh)
    if busy is not None:
        # The source lock refused before this request's job submission.
        _not_sent(args, "server_cli_source_busy", None, fresh=fresh, busy=busy)
    if isinstance(error, RemoteJobWorkspaceBusy):
        # Refused while the source was copied, before the job submission.
        _not_sent(args, error.code, _workspace_busy_message(args, error), fresh=fresh,
                  holder=error.holder_job_id)
    if unsent:
        # Only an admission refusal's envelope describes this refusal; a
        # generic transport envelope would say "unknown".
        detail = error.to_payload() if isinstance(error, RemoteJobAdmissionError) else None
        own = detail.get("code") if isinstance(detail, dict) else code
        step, _hint, fallback = _not_submitted_step(error)
        _not_sent(args, own if _is_code(own) else fallback,
                  step + " (" + type(error).__name__ + ")." + _source_failure_hint(args, error, detail),
                  fresh=fresh, detail=detail)
    if (not getattr(error, "completion_unknown", False)
            and not getattr(args, "_server_cli_submission_started", False)):
        # A step on this machine, before the dispatcher was called.
        specific = _is_code(code) and code != RemoteJobTransportError.code
        _not_sent(args, code if specific else "server_cli_execution_unavailable", _cause_text(error) + ".",
                  fresh=fresh)
    if getattr(error, "request_id_conflict", False):
        _failure(args, "server_cli_request_id_conflict", unknown=True, error=_REQUEST_ID_CONFLICT)
    if isinstance(error, RemoteJobTransportError):
        # The job was sent. The transport's text is bounded and redacted.
        _failure(args, "server_cli_acceptance_unknown", unknown=True,
                 error=_cause_text(error) + ". " + _INSPECT_ORIGINAL)
    _failure(args, "server_cli_acceptance_unknown", unknown=True)


_INSPECT_ORIGINAL = "Inspect the original request/job; execution is not safe to replay."
_REQUEST_ID_CONFLICT = (
    "The server already has this request id for a different submission: the command, its source,"
    " --timeout or the server's Sandbox version differs. This one was not accepted. Repeat the original"
    " command unchanged to get its job, or use a new --request-id to run this one.")


def _is_code(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) is not None


@contextmanager
def _local_step(name):
    """Name the local step in an error whose own text cannot say it (``_cause_text``)."""
    try:
        yield
    except (OSError, subprocess.SubprocessError) as exc:
        exc.server_cli_local_step = name
        raise


def _cause_text(error) -> str:
    """The exception's own message, redacted, on one line and bounded.

    Never the arguments of a child command, nor the path of an ``OSError``: a
    private path or ref looks like any other word, so redaction keeps it.
    """
    from sandbox.cli_errors import safe_message
    text = (error.strerror if isinstance(error, OSError) and isinstance(error.strerror, str)
            else safe_message(error) if str(error) else "")
    step = getattr(error, "server_cli_local_step", None)
    return (f"{step}: " if step else "") + (text[:500].rstrip(" .") or type(error).__name__)


def _not_sent(args, code, message, *, fresh, **fields):
    """A failure before the job submission. ``message`` is None when ``busy`` has the text."""
    error = None if message is None else "Not submitted: " + message
    _failure(args, code, unknown=not fresh, error=error, sent=False, **fields)


def _tailnet_ssh_failure(args, error, *, fresh):
    """Report a joined remote's Tailscale SSH refusal; return if ``error`` is not one.

    A proven login refusal means this attempt ran nothing. A caller's own id
    may still belong to an earlier attempt whose receipt was lost, and its
    ledger cannot be read without SSH. Check mode never shows whether the
    command ran, unless the job was provably never sent.
    """
    from sandbox.transports.remote_jobs import TailnetSshCheckRequired, TailnetSshDenied
    if isinstance(error, TailnetSshDenied):
        _not_sent(args, TailnetSshDenied.code, str(error), fresh=fresh)
    if isinstance(error, TailnetSshCheckRequired):
        if getattr(error, "server_cli_not_submitted", False):
            _not_sent(args, TailnetSshCheckRequired.code, str(error), fresh=fresh)
        _failure(args, TailnetSshCheckRequired.code, unknown=True, error=str(error))


def _workspace_busy_message(args, error):
    if error.holder_job_id is None:
        return ("another command is using the server's copy of this source."
                " Nothing ran; retry.")
    return (f"job {error.holder_job_id} is using the server's copy of this source."
            " Nothing ran; retry when that job has finished"
            f" (sb job-status {error.holder_job_id} --remote {args.remote}).")


def _source_busy(error):
    """The remote source lock's refusal text when it caused ``error``, else None."""
    from sandbox.core.remote_materialization import RemoteMaterializationBusy
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, RemoteMaterializationBusy):
            return str(error)
        error = error.__cause__ or error.__context__
    return None


_SOURCE_HINT_NOT_GIT = (" The project directory is not a git checkout, so there is no source to"
                        " upload: run from a git checkout or pass --project-dir <git-repo>.")
_SOURCE_HINT_NO_COMMIT = (" The git checkout has no commit (no valid HEAD): commit at least once,"
                          " or pass --project-dir <git-repo> with a commit.")
_SOURCE_HINT_GIT_STATUS = (" Git could not list the checkout's changed files: check `git status`"
                           " in --project-dir, then retry.")
_SOURCE_HINT_GENERIC = (" Check that --project-dir names a git checkout with at least one commit"
                        " and retry; nothing was submitted.")
_SOURCE_HINT_WORKSPACE = " Check `sb remote service status <remote>`, then retry."
# The step that failed, set by the transport or ``dispatch_server_cli`` as
# ``server_cli_failed_step``: what to say, the next step when the error itself
# is not a known one, and the code when the error has none.
_NOT_SUBMITTED_STEPS = {
    "workspace": ("the server could not copy the source into the job's folder", _SOURCE_HINT_WORKSPACE,
                  "server_cli_source_unavailable"),
    "here_folder": ("the server could not create its folder for commands without a source",
                    " Check the free space and the owner of `runtime/hosting/here` in the server's"
                    " Sandbox home, then retry.", "server_cli_source_unavailable"),
    "request": ("the command cannot run as a server job", "", "server_cli_request_invalid"),
    "server": ("the server could not be checked before the job submission", _SOURCE_HINT_WORKSPACE,
               "server_cli_execution_unavailable"),
}
# Exact messages (or prefixes ending in a space) raised by the local deploy
# steps in sandbox/core/_remote.py and the transport. Only the fixed hint is
# shown; the matched text itself may carry paths or remote stderr.
_SOURCE_HINTS = (
    ("source_ref could not be resolved to a full commit",
     " The requested git ref did not resolve to a commit in the source checkout:"
     " check --ref, or fetch that ref and retry."),
    ("source_ref requires a clean working tree",
     " The source ref needs a clean working tree: commit or discard local changes and retry."),
    ("dirty deployment identity ",
     " The uncommitted changes cannot be uploaded (file count, size, symbolic link or path"
     " limits): commit them or remove the offending untracked files, then retry."),
    ("could not identify changed deployment source files", _SOURCE_HINT_GIT_STATUS),
    ("could not identify deleted deployment source files", _SOURCE_HINT_GIT_STATUS),
    ("the pinned source commit is not present in the local repository", _SOURCE_HINT_NO_COMMIT),
    ("could not resolve the committed source tree", _SOURCE_HINT_NO_COMMIT),
    ("deployment source did not resolve to a full lowercase commit", _SOURCE_HINT_NO_COMMIT),
    ("deploy branch is required for a working-tree source",
     " A working-tree upload needs a named branch: check out a branch and retry."),
    ("invalid deploySlug ",
     " `deploySlug` in sandbox.config.json must be lowercase letters, numbers, hyphens or"
     " underscores (at most 63)."),
    ("invalid Compose deployment name ",
     " The project's name (`slug`, or its folder name) must be lowercase letters, numbers, dots,"
     " hyphens or underscores (at most 63): rename it or set `deploySlug` in sandbox.config.json."),
    ("git push to remote failed: ",
     " The git push to the remote failed: check `sb remote readiness <remote>`, then retry."),
    ("remote source deployment timed out",
     " The source upload timed out before the job was submitted: retry the same command."),
    ("remote workspace preparation failed",
     _SOURCE_HINT_WORKSPACE),
    ("remote deployment ",
     " The remote did not return complete source metadata: check"
     " `sb remote service status <remote>`, then retry."),
)


def _source_checkout_state(root):
    """``not_git``, ``no_commit`` or ``ok`` for the source root; None when unknown."""
    if not isinstance(root, str) or not root:
        return None
    from sandbox.core import _remote
    run = dict(cwd=root, env=_remote.git_environment(), capture_output=True, text=True,
               check=False, timeout=5)
    try:
        if subprocess.run(["git", "rev-parse", "--show-toplevel"], **run).returncode != 0:
            return "not_git"
        head = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"], **run)
    except (OSError, subprocess.SubprocessError):
        return None
    return "ok" if head.returncode == 0 and (head.stdout or "").strip() else "no_commit"


def _not_submitted_step(error):
    return _NOT_SUBMITTED_STEPS.get(
        getattr(error, "server_cli_failed_step", None),
        ("source deployment failed before the job submission", _SOURCE_HINT_GENERIC,
         "server_cli_source_unavailable"))


def _source_failure_hint(args, error, detail):
    """One fixed, closed next step for a source deployment that failed before submission.

    A deploy error's text can carry a host path or remote output, so it is only
    compared against known messages from this codebase. The errors whose text
    says what is wrong without that (``_shows_cause``) are printed, redacted.
    """
    if isinstance(detail, dict):
        # A typed admission refusal carries its own redacted envelope.
        return ""
    # Past the upload the caller's checkout is not the cause.
    uploaded = getattr(error, "server_cli_failed_step", None) is not None
    state = None if uploaded else _source_checkout_state(getattr(args, "_server_cli_source_root", None))
    if state == "not_git":
        return _SOURCE_HINT_NOT_GIT
    if state == "no_commit":
        return _SOURCE_HINT_NO_COMMIT
    if getattr(error, "code", None) == "source_not_git_checkout":
        return _SOURCE_HINT_NOT_GIT
    message = str(error) if isinstance(error, (ValueError, RuntimeError)) else ""
    for known, hint in _SOURCE_HINTS:
        if message == known or (message.startswith(known)
                                and (known.endswith(" ") or message[len(known)] in " ;:")):
            return hint
    hint = _not_submitted_step(error)[1]
    return f" Cause: {_cause_text(error)}.{hint}" if _shows_cause(error) else hint


def _shows_cause(error) -> bool:
    from sandbox.transports.remote_jobs import RemoteJobTransportError
    return (getattr(error, "server_cli_failed_step", None) in {"request", "server"}
            # The transport bounds and redacts its text; a ConfigError names a
            # local setting (matched by name, like sandbox/core/_domains.py).
            or isinstance(error, RemoteJobTransportError) or type(error).__name__ == "ConfigError")


_OWN_REQUEST_ID = (" This attempt sent nothing. The request id was given, so an earlier attempt may already"
                   " be accepted: retry with the same --request-id, which never runs the command twice.")


def _failure(args, code, *, unknown, receipt=None, busy=None, error=None, detail=None, holder=None,
             sent=None):
    """``sent`` False: this attempt sent no job, whatever an earlier one with its id did."""
    request_id = getattr(args, "_server_cli_request_id", None) or getattr(args, "request_id", None)
    from sandbox.jobs.models import validate_request_id
    try:
        validate_request_id(request_id)
    except ValueError:
        request_id = None  # Never show a refused id: it may be a pasted secret.
    payload = {"ok": False, "code": code, "request_id": request_id,
        "acceptance": "unknown" if unknown else "not_accepted",
        "error": (_INSPECT_ORIGINAL if unknown else "Server execution is unavailable; no controller fallback was attempted.")}
    if error is not None:
        payload["error"] = error
    if isinstance(detail, dict):
        # A typed refusal's own redacted envelope (to_payload), e.g. capacity.
        payload["detail"] = detail
    if busy is not None:
        # Fixed text from sandbox/core/_remote.py: names an operation id and the
        # inspect command, nothing from the remote.
        payload["source_busy"] = True
        payload["error"] = "Not submitted: " + busy[:400]
    if not unknown or sent is False:
        payload["submitted"] = False
    if unknown and sent is False:
        payload["error"] += _OWN_REQUEST_ID
    if holder is not None:
        # Another request's job, so never under this request's ``job_id``.
        payload["holder_job_id"] = holder
    job_id = receipt.get("job_id") if isinstance(receipt, dict) else None
    if isinstance(job_id, str) and re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{32})", job_id):
        payload["job_id"] = job_id
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"{code}: {payload['error']} request_id={request_id or 'unavailable'}", file=sys.stderr)
    raise SystemExit(1)


def source_independent_read(args) -> bool:
    """Owner reads that never need a checkout, so they never stage one into a
    server CLI job: ``host stack list``, ``host status --all``, ``host stack
    limits`` with no limit flag and no ``--confirm`` (the store's ``policy`` op
    without ``set``), and ``host stack reap --plan`` without ``--confirm`` (the
    remote's ``reap --here --plan``, which returns before any manifest or write).

    Named status and diagnosis use an installed owner job. Follow status has
    its own owner read (``host_follow.read_remote_status``).
    """
    action = getattr(args, "action", None)
    sub = getattr(args, "image_action", None)
    if action == "status":
        return bool(getattr(args, "all", False))
    if action != "stack":
        return False
    if sub == "list":
        return True
    if getattr(args, "confirm", False):
        return False
    if sub == "limits":
        return all(getattr(args, flag, None) is None for flag in ("per_owner", "total", "min_free_gb"))
    return sub == "reap" and bool(getattr(args, "plan", False))


def controller_lifetime_write(args) -> bool:
    """Lifetime store writes that need neither a checkout nor the server owner:
    ``host stack ttl`` and ``host stack limits --confirm``.

    Both are one ``update``/``policy`` call to the remote's lifetime store,
    which matches the owner by label. Run on the controller they return their
    result in one call, take the owner from the local ``git config user.name``
    and work from any directory. Through a server CLI job they uploaded the
    current checkout, returned only a receipt and read the owner from the
    staged copy, which has no git identity (feedback 5194a10f, f84f3cd8).
    """
    if getattr(args, "action", None) != "stack":
        return False
    sub = getattr(args, "image_action", None)
    return sub == "ttl" or (sub == "limits" and bool(getattr(args, "confirm", False)))


def _is_server_held_list(args) -> bool:
    return (getattr(args, "action", None) == "tailnet-name" and bool(getattr(args, "server_held", False))
            and getattr(args, "image_action", None) == "list")


def _manifest_here() -> bool:
    from sandbox.core._hosting import HostingError, _project_root
    try:
        _project_root(".")
    except HostingError:
        return False
    return True


def status_lists_everything(args) -> bool:
    """``host status --remote R`` that names no target, in a folder with no
    ``sandbox.hosting.yml``: it can only ask about the server, so it is ``--all``.

    Decided once, where the user runs it. In the server's job the folder is a
    copy without ignored files: a missing manifest there is an error to report.
    """
    from sandbox.application.server_cli import KIND
    if os.environ.get("SANDBOX_DURABLE_EXECUTION_KIND") == KIND:
        return False
    return (getattr(args, "action", None) == "status" and bool(getattr(args, "remote", None))
            and not any(getattr(args, field, None) for field in (
                "all", "name", "target", "environment", "project_dir"))
            and not _manifest_here())


def _explicit_source(args) -> bool:
    return (any(getattr(args, field, None) is not None for field in ("project_dir", "template"))
            or bool(getattr(args, "checkout", None)))


def _declares_target_here(target: str) -> bool:
    """Only stage an implicit checkout when it actually declares this target."""
    from sandbox.core._hosting import HostingError, load_manifest
    from sandbox.hosting.target_resolution import TargetRefusal, parse_target
    try:
        project, environment = parse_target(target)
        _, manifest = load_manifest(".")
    except (HostingError, TargetRefusal, OSError, UnicodeError):
        return False
    environments = manifest.get("environments")
    return (str(manifest.get("project") or "").strip() == project
            and isinstance(environments, dict) and isinstance(environments.get(environment), dict))


def recorded_host_read(args) -> bool:
    """A status or diagnosis selected by its server record, independent of Git."""
    if getattr(args, "action", None) not in {"status", "diagnose"} or _explicit_source(args):
        return False
    return bool(getattr(args, "name", None)) or (
        bool(getattr(args, "target", None)) and not _declares_target_here(args.target))


def source_optional(args) -> bool:
    """Whether a server CLI job for this command can run without the caller's source.

    True for commands the server answers from its own records: the names it
    holds (``tailnet-name --server-held``), ``destroy``, ``stack down|sweep|
    reap|limits``, and ``plan|status|diagnose|refresh-front-door|retire-delivery`` for a
    recorded stack (``--name``) or a ``--target`` with no manifest here.
    Status and diagnosis also skip unrelated implicit manifests.

    False where the job reads the checkout: ``apply``, ``recover``, ``stack
    up``, and any command given ``--project-dir``, ``--template``,
    ``--checkout`` or only an ``--environment``.
    """
    if _explicit_source(args):
        return False
    action = getattr(args, "action", None)
    if action == "stack":
        return getattr(args, "image_action", None) != "up"
    if action in {"status", "diagnose"}:
        return recorded_host_read(args)
    if action in {"plan", "refresh-front-door", "retire-delivery"}:
        return bool(getattr(args, "name", None)) or (
            bool(getattr(args, "target", None)) and not _manifest_here())
    return action in {"tailnet-name", "destroy"}


CONTROL_SOURCE_DIR = "control-source"
_CONTROL_SOURCE_README = (
    "Placeholder source for Sandbox server CLI commands that read no checkout\n"
    "(host follow). Created by sb; safe to delete.\n")


def _control_source_path() -> Path:
    from sandbox.core._paths import RUNTIME_DIR
    return Path(RUNTIME_DIR) / "server-cli" / CONTROL_SOURCE_DIR


def control_source_checkout() -> Path:
    """A one-file Git checkout staged in place of the caller's directory.

    ``host follow`` owner commands act on the server's own follow store and
    read nothing from the staged source, yet uploading the current checkout
    cost each call 13-66 s and failed outside a Git checkout. The commit is
    fixed (same content, author and date), so every controller stages the
    same tiny tree. Created once under ``$SANDBOX_HOME/runtime/server-cli``.
    """
    import shutil
    import tempfile
    from sandbox.core import _remote
    target = _control_source_path()
    parent = target.parent
    if (target / ".git").is_dir() and _head_commit(target):
        return target
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix=".control-source-", dir=parent))
    try:
        (staging / "README").write_text(_CONTROL_SOURCE_README)
        # No inherited GIT_DIR, GIT_WORK_TREE or GIT_INDEX_FILE: they would
        # point these commands at the caller's own repository.
        env = _remote.git_environment(overrides={
            "GIT_AUTHOR_NAME": "Sandbox", "GIT_AUTHOR_EMAIL": "sandbox@localhost",
            "GIT_COMMITTER_NAME": "Sandbox", "GIT_COMMITTER_EMAIL": "sandbox@localhost",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        # `git init -b` needs Git 2.28; symbolic-ref names the branch on any version.
        for argv in (["git", "init", "-q"], ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
                     ["git", "add", "README"],
                     ["git", "commit", "-q", "--no-gpg-sign", "-m", "control source"]):
            subprocess.run(argv, cwd=staging, env=env, check=True, capture_output=True, timeout=30)
        if not ((staging / ".git").is_dir() and _head_commit(staging)):
            raise RuntimeError("control source checkout could not be created")
        if target.is_symlink() or (target.exists() and not (target / ".git").is_dir()):
            # Left by an older release that could commit elsewhere; it is ours.
            if target.is_symlink():
                target.unlink()
            else:
                shutil.rmtree(target)
        try:
            staging.rename(target)
        except OSError:
            # Another process created it first; use theirs.
            if not ((target / ".git").is_dir() and _head_commit(target)):
                raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return target


def _without_option(argv: list[str], option: str) -> list[str]:
    """``argv`` without ``option VALUE`` or ``option=VALUE``, up to any ``--``.

    Shortened spellings go too. Only for an ``argv`` the parser accepted with
    this option set: it refuses a prefix that could mean another option.
    """
    def names_it(word):
        return len(word) > 2 and option.startswith(word)

    kept, index = [], 0
    while index < len(argv):
        if argv[index] == "--":
            return kept + argv[index:]
        if names_it(argv[index]):
            index += 2
            continue
        if not ("=" in argv[index] and names_it(argv[index].split("=", 1)[0])):
            kept.append(argv[index])
        index += 1
    return kept


def _dispatch_host_if_selected(args, *, deadline: float | None = None) -> bool:
    original = getattr(args, "_server_cli_argv", None)
    remote_name = getattr(args, "remote", None)
    if not original or not remote_name:
        return False
    # Exec has a separate no-source contract and result adapter. Provider-aware
    # hosting commands run in the retained owner context before local preflight.
    action = getattr(args, "action", None)
    if action == "exec":
        from sandbox.hosting.server_cli_exec_client import dispatch_exec_if_selected
        return dispatch_exec_if_selected(args)
    stack_action = getattr(args, "image_action", None)
    if source_independent_read(args) or controller_lifetime_write(args):
        # A bounded read or one write of the remote's lifetime store, or the
        # reap plan, over the registered transport (host_stack._list/_ttl/
        # _limits/_reap); no source is staged and no job runs, so it works
        # from any directory.
        return False
    # Tailnet names retain controller-owned DNS records, ACME state and broker
    # authority; their fixed remote runner already uses the registered transport.
    # Only an explicit --server-held reaches the names a server published for
    # its own stacks (stack.mail_hostname), with the server's own authority.
    recorded_read = recorded_host_read(args)
    selected = (recorded_read or (action == "tailnet-name" and bool(getattr(args, "server_held", False))) or
                action in {"plan", "status", "recover", "retire-delivery",
                           "refresh-front-door", "destroy"} or
                (action == "apply" and getattr(args, "confirm", False)) or
                (action == "stack" and stack_action in {
                    "up", "list", "down", "ttl", "sweep", "reap", "limits"}) or
                # Spec 089: owner follow commands act on the remote's own store.
                (action == "follow" and stack_action in {
                    "add", "status", "pause", "resume", "remove", "run-now", "kick", "key"}))
    if not selected:
        return False
    args._server_cli_request_id = (getattr(args, "_server_cli_request_id", None)
        or getattr(args, "request_id", None) or "host-cli-" + secrets.token_hex(12))
    from sandbox.hosting.host_exec import split_passthrough
    _, tail = split_passthrough(list(original))
    if tail is not None:
        raise ValueError("server_cli_unexpected_stdin_or_command")
    try:
        from sandbox.application.server_cli import server_cli_context_if_selected
    except ModuleNotFoundError as exc:
        if exc.name != "sandbox.application.server_cli":
            raise
    else:
        # An invalid selected child raises. Never turn lost authority into a
        # controller fallback or submit another job from the same invocation.
        if server_cli_context_if_selected() is not None:
            return False
    from sandbox.core import _remote
    if deadline is None:
        entry = _remote.get_remote(remote_name)
    else:
        from sandbox.application.server_cli import admission_time_left
        entry = _remote.get_remote(remote_name, budget_seconds=admission_time_left(deadline, 15))
    if not isinstance(entry, dict) or not entry.get("joined") or entry.get("control_transport") != "tailscale":
        return False
    if getattr(args, "credential_scope", None) is not None or any(
            getattr(args, field, None) is not None for field in (
                "credential_project", "credential_source", "credential_source_revision",
                "credential_profile", "credential_profile_revision")):
        _failure(args, "server_cli_execution_unavailable", unknown=False,
                 error="Not submitted: joined hosting requires server-held credentials.")
    from sandbox.jobs.models import validate_request_id
    try:
        validate_request_id(args._server_cli_request_id)
    except ValueError:
        _failure(args, "server_cli_request_id_invalid", unknown=False,
                 error=f"Not submitted: --request-id must be 1 to 64 letters, digits, '.', '_', ':' or '-',"
                       f" starting with a letter or digit; this one has {len(args._server_cli_request_id)}"
                       f" characters. Retry with a valid id.")
    if action == "follow" and stack_action == "status":
        from sandbox.commands.host_follow import read_remote_status
        if read_remote_status(args, entry):
            return True
    if getattr(args, "timeout", None) is not None and args.timeout <= 0:
        # Zero must not turn into the default deadline below.
        _not_sent(args, "server_cli_request_invalid",
                  "--timeout must be a whole number of seconds, 1 or more.",
                  fresh=not getattr(args, "request_id", None))
    try:
        from sandbox.application.server_cli import dispatch_server_cli
    except ModuleNotFoundError as exc:
        if exc.name != "sandbox.application.server_cli":
            raise
        raise RuntimeError("server_cli_unavailable: installed server execution adapter is unavailable") from None
    project_dir = getattr(args, "project_dir", None)
    template = getattr(args, "template", None)
    kick = action == "follow" and stack_action == "kick"
    if kick:
        # Keep the original request's project identity without staging the
        # placeholder checkout into the server's own folder.
        root = _control_source_path()
    elif action == "follow":
        # Owner follow commands read no checkout: stage the fixed one-file
        # source instead, so they run from any directory and upload nothing.
        root = control_source_checkout()
    elif project_dir is None and template:
        from sandbox.commands.host_stack import template_checkout
        with _local_step("finding the template's checkout"):
            root, _ = template_checkout(Path(template).expanduser().resolve(strict=True))
    else:
        with _local_step("opening the project directory"):
            root = Path(project_dir or ".").expanduser().resolve(strict=True)
    # Recorded reads always use the server's source. Keep the existing staging
    # rules for other commands, including reads with explicit source selectors.
    without_source = kick or recorded_read or (
        action not in {"status", "diagnose", "follow"}
        and source_optional(args) and _head_commit(root) is None)
    # Only for a fixed failure hint (_source_failure_hint); never shown.
    args._server_cli_source_root = None if without_source else str(root)
    argv = list(original)
    source_ref = None
    if action == 'stack' and stack_action == 'up':
        if getattr(args, 'server_cli_stack_ref', None) is not None or any(
                value.split('=', 1)[0] == '--server-cli-stack-ref' for value in argv):
            raise ValueError('server_cli_stack_ref_reserved')
        from sandbox.commands.host_stack import resolve_ref
        with _local_step("resolving the stack ref"):
            ref = resolve_ref(root, getattr(args, 'ref', None))
        source_ref = ref.commit
        argv.append('--server-cli-stack-ref=' + json.dumps({
            'ref': ref.ref, 'commit': ref.commit, 'ref_branch': ref.ref_branch},
            sort_keys=True, separators=(',', ':')))
    if action == 'stack' and stack_action == 'down' and getattr(args, 'confirm', False):
        from sandbox.commands.host_stack import dispatched_down_owner
        from sandbox.core._hosting import HostingRefusal
        try:
            argv += dispatched_down_owner(args, entry, root)
        except HostingRefusal as exc:
            _failure(args, exc.code, unknown=False,
                     error="Not submitted: " + _remote.redact_text(str(exc))[:500])
    source_branch_bound = False
    if action in _SOURCE_BRANCH_ACTIONS:
        if getattr(args, 'server_cli_source_branch', None) is not None or any(
                value.split('=', 1)[0] == SOURCE_BRANCH_OPTION for value in argv):
            raise ValueError('server_cli_source_branch_reserved')
        # The staged server copy is detached; carry the branch this controller
        # would have checked. A detached or non-Git controller binds nothing,
        # so the server decides from Git exactly as it did before.
        from sandbox.core import _remote
        try:
            branch = _remote.current_branch(root, allow_detached=True)
        except RuntimeError:
            branch = None
        commit = _head_commit(root) if branch is not None else None
        if branch is not None and commit is not None and _branch_name_valid(branch):
            argv.append(SOURCE_BRANCH_OPTION + '=' + json.dumps(
                {'branch': branch, 'commit': commit}, sort_keys=True, separators=(',', ':')))
            source_branch_bound = True
    # Paths in the fixed command refer to its staged source, not the Mac.
    # No host path, runtime path or target identity is supplied as authority.
    # When project_dir is a subdirectory of a Git repository (such as
    # config/local-image-hosting with source_root: ../..), source upload stages
    # the Git repository root, so --project-dir must keep its relative subpath.
    stage_root = root
    if not without_source:
        try:
            top = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if top.returncode == 0 and top.stdout.strip():
                candidate = Path(top.stdout.strip()).resolve(strict=True)
                root.relative_to(candidate)
                stage_root = candidate
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    head = argv.index("--") if "--" in argv else len(argv)
    index = 0
    while index < head:
        token = argv[index]
        option, equals, value = token.partition("=")
        if option in {"--project-dir", "--template"}:
            if not equals:
                if index + 1 >= head:
                    raise ValueError("server_cli_path_invalid")
                value = argv[index + 1]
            path = Path(value).expanduser().resolve(strict=True)
            try:
                if option == "--project-dir":
                    if path != root:
                        raise ValueError
                    rel = path.relative_to(stage_root).as_posix()
                    relocated = "." if rel == "." else rel
                else:
                    relocated = path.relative_to(stage_root).as_posix()
            except ValueError:
                raise ValueError("server_cli_path_outside_source") from None
            if equals:
                argv[index] = option + "=" + relocated
            else:
                argv[index + 1] = relocated
                index += 1
        index += 1
    forwarded = argv
    if getattr(args, "timeout", None) is not None:
        # It is this job's deadline (below); the server's own command refuses it.
        argv = _without_option(argv, "--timeout")
    request_id = args._server_cli_request_id
    # From here a failure is unknown unless ``dispatch_server_cli`` marks it
    # ``server_cli_not_submitted`` (report_dispatch_failure).
    args._server_cli_submission_started = True
    timeout = getattr(args, "timeout", None)
    if not timeout:
        from sandbox.jobs.scheduler import FAST_LANE_CONTROL_COMMANDS, FAST_LANE_MAX_DEADLINE_SECONDS
        # A follow control command fits the server's reserved fast lane
        # (decision 0002), so it never waits behind follow builds.
        timeout = (FAST_LANE_MAX_DEADLINE_SECONDS
                   if ("host", action, stack_action) in FAST_LANE_CONTROL_COMMANDS else 900)
    def submit(command):
        return dispatch_server_cli(remote_name, command, project_dir=str(root),
            request_id=request_id, timeout_seconds=timeout,
            **({'source_ref': source_ref} if source_ref is not None else {}),
            **({'source_branch_bound': True} if source_branch_bound else {}),
            **({'nested_apply': True} if source_branch_bound and action == 'apply' else {}),
            **({'without_source': True} if without_source else {}),
            **({'deadline': deadline} if deadline is not None else {}))
    try:
        receipt = submit(argv)
    except Exception as exc:
        if forwarded == argv or not getattr(exc, "request_id_conflict", False):
            raise
        # Older controllers left --timeout in the command, and the command is part
        # of the request's digest. The server proved that it holds this id, so
        # sending the old form can return that job but never start a new one.
        receipt = submit(forwarded)
    # The adapter returns the retained original receipt, including unknown
    # acceptance. Never reinterpret it as execution or delivery success.
    if not isinstance(receipt, dict):
        _failure(args, "server_cli_acceptance_unknown", unknown=True)
    if receipt.get("ok") is False or receipt.get("status") == "acceptance_unknown":
        unknown = receipt.get("acceptance") != "not_accepted"
        _failure(args, "server_cli_acceptance_unknown" if unknown else "server_cli_execution_unavailable",
                 unknown=unknown, receipt=receipt)
    from sandbox.application.job_wait import with_wait_command
    waiting = bool(getattr(args, "wait", False))
    if not waiting:
        print(json.dumps(with_wait_command(receipt, remote_name), sort_keys=True))
    if action == 'stack' and stack_action == 'up' and source_ref is not None:
        from sandbox.commands.host_stack import dispatched_login_hint
        hint = dispatched_login_hint(args, source_ref)
        if hint:
            # stderr, so the receipt on stdout stays the one JSON document.
            print(hint, file=sys.stderr)
    if action == 'stack' and stack_action == 'sweep' and not getattr(args, "owner", None):
        from sandbox.commands.host_stack import sweep_owner_hint
        print(sweep_owner_hint(root), file=sys.stderr)
    if waiting:
        args._server_cli_receipt = receipt
    return True
