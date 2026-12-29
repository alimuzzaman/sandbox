"""`sb host follow add|status|pause|resume|remove|run-now|kick|key` (spec 089).

For a joined remote every owner command that changes something is dispatched as
a server CLI durable job (`sandbox/hosting/server_cli_dispatch.py`) and this
handler runs on the remote inside it, against that host's follow store. Without
that job context the command is refused before any write. `status` only reads,
so the host's installed owner reads the store directly (`status_here`). `tick --here` (the timer's poll) and
`apply` (one attempt, inside its own server CLI job) are internal.
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path

from sandbox.core import die
from sandbox.hosting.follow import diagnostics, git, units
from sandbox.hosting.follow import spec as follow_spec
from sandbox.hosting.follow.spec import FollowError
from sandbox.hosting.follow.store import FollowStore, empty_state, utc_now
from sandbox.services.redaction import redact_structure

FOLLOW_ACTIONS = ("add", "status", "pause", "resume", "remove", "run-now", "kick", "key", "tick", "apply")
STATUS_READ_SECONDS = 60
OWNER_ACTIONS = frozenset({"add", "status", "pause", "resume", "remove", "run-now", "kick", "key"})


def _store() -> FollowStore:
    return FollowStore()


def owner_context(args):
    """The retained server CLI job this command runs in, or a refusal."""
    from sandbox.hosting.follow.apply import owner_target
    return owner_target(getattr(args, "remote", None), code="follow_requires_joined_remote",
                        message="host follow runs on a joined (admitted Tailnet) remote: pass --remote "
                                "with a joined registration")


def _context(args):
    """``owner_context``, remembered on ``args`` so a later refusal can be audited."""
    context = owner_context(args)
    args._follow_context = context
    return context


def _actor(context) -> str:
    return f"job:{context.job_id}"


def _name(args) -> str:
    return follow_spec.validate_name(getattr(args, "name", None))


def _read(store: FollowStore, name: str) -> dict:
    record = store.read(name)
    if record is None:
        raise FollowError("follow_not_found", f"no follow named {name} on this remote")
    return record


def _public_attempt(attempt: dict | None) -> dict | None:
    if not attempt:
        return None
    return {key: value for key, value in attempt.items() if key != "argv"}


def _view(store: FollowStore, record: dict, audit_lines: list[str] | None = None) -> dict:
    state = record["state"]
    return {
        "name": record["name"], "remote": record["remote"], "template": record["template"],
        "ref": record["ref"], "owner": record["owner"], "environment": record.get("environment"),
        "lifetime": record.get("lifetime"), "ttl": record.get("ttl"), "generate": record.get("generate"),
        "prepare": record.get("prepare"), "prepare_timeout": record.get("prepare_timeout"),
        "repos": [{**repo, **git.key_status(store.keys, repo["github"])} for repo in record["repos"]],
        "paused": state.get("paused"), "pause_reason": state.get("pause_reason"),
        "retry": state.get("retry"), "applied": state.get("applied"),
        "failed_heads": state.get("failed_heads"), "attempt": _public_attempt(state.get("attempt")),
        "last_check": state.get("last_check"), "stack_seen": state.get("stack_seen"),
        "declared_at": record.get("declared_at"), "updated_at": record.get("updated_at"),
        "audit": store.audit_tail(record["name"], 5, audit_lines),
    }


def _key_rows(store: FollowStore, repos: list[dict]) -> tuple[list[dict], list]:
    """Create or reuse each repository's deploy key (the units lock must be held).

    Key creation, reuse, publication in a follow record, rollback and the
    removal of unused keys all run under ``store.units_lock()``, always taken
    after a follow's own lock, so a ``remove`` never deletes a key an ``add``
    is about to publish.
    """
    rows, created = [], []
    seen: dict[str, dict] = {}
    for repo in repos:
        github = repo["github"]
        if github not in seen:
            seen[github] = git.ensure_key(store.keys, github)
            if seen[github]["deploy_key"] == "created":
                created.append(git.key_path(store.keys, github))
        rows.append({**repo, **seen[github],
                     "add_at": f"https://github.com/{github}/settings/keys/new"})
    return rows, created


GITHUB_STEP = ("Add each public key in GitHub as a deploy key of its repository "
               "(Settings > Deploy keys > Add deploy key) and leave 'Allow write access' unchecked.")


def _add(args) -> dict:
    context = _context(args)
    declaration = follow_spec.build(args, origin=context.origin_remote_name,
                                    routing=dict(context.target_metadata))
    store = _store()
    units.check_host()
    store.ensure()
    name = declaration["name"]
    # Lock order (every command): the follow's own lock, then the units lock.
    # The units lock covers key creation or reuse, the record write, the timer
    # and any rollback, so a concurrent `remove` cannot delete a key between
    # this follow reusing it and its record naming it.
    with store.lock(name):
        previous = store.read(name)
        attempt = (previous or {}).get("state", {}).get("attempt") or {}
        if attempt.get("status") in ("submitting", "running"):
            raise FollowError("follow_attempt_running",
                              f"follow {name} has attempt {attempt.get('id')} running; replace it afterwards")
        record = {**declaration, "declared_at": (previous or {}).get("declared_at") or utc_now(),
                  "state": (previous or {}).get("state") or empty_state()}
        with store.units_lock():
            created: list = []
            try:
                rows, created = _key_rows(store, declaration["repos"])
                # A concurrent `remove` of the last other follow sees this
                # record before it decides to drop the timer.
                store.write(record)
                try:
                    timer = units.install(sb_path=context.owner.executable,
                                          sandbox_home=context.owner.sandbox_home)
                except Exception:
                    if previous is None:
                        store.delete(name)
                    else:
                        store.write(previous)
                    raise
            except Exception:
                for path in created:
                    path.unlink(missing_ok=True)
                    path.with_name(path.name + ".pub").unlink(missing_ok=True)
                raise
        store.audit("replace" if previous else "add", name, actor=_actor(context),
                    owner=declaration["owner"],
                    repos=[f"{r['name']}={r['github']}@{r['branch']}" for r in declaration["repos"]])
    return {"ok": True, "action": "follow-add", "name": name, "remote": declaration["remote"],
            "replaced": previous is not None, "repos": rows, "timer": timer, "next": GITHUB_STEP}


def _key(args) -> dict:
    context = _context(args)
    store = _store()
    name = _name(args)
    with store.lock(name):
        record = _read(store, name)
        with store.units_lock():
            rows, _created = _key_rows(store, record["repos"])
    store.audit("key", name, actor=_actor(context))
    return {"ok": True, "action": "follow-key", "name": name, "repos": rows, "next": GITHUB_STEP}


def _status(args) -> dict:
    return _status_payload(args, _store(), _actor(_context(args)))


def _status_payload(args, store: FollowStore, actor: str) -> dict:
    names = [_name(args)] if getattr(args, "name", None) else store.names()
    records = [_read(store, name) for name in names]
    # The log is several MB: read it once, not once per follow.
    lines = store.audit_lines() if records else []
    follows = [_view(store, record, lines) for record in records]
    failures = [follow for follow in follows if diagnostics.failed_attempt(follow.get("attempt"))]
    if failures:
        with diagnostics.job_reader(store.root.parent.parent) as read_job:
            for follow in failures:
                follow["failure"] = diagnostics.project(follow["name"], follow["attempt"], read_job)
                diagnostics.add_commands(follow, getattr(args, "remote", None))
    store.audit("status", getattr(args, "name", None) or "*", actor=actor)
    return {"ok": True, "action": "follow-status", "follows": follows,
            "timer": {"name": units.TIMER, "installed": units.installed(), "interval": units.INTERVAL}}


def status_here(args, owner) -> dict:
    """``follow status`` read directly by this host's installed owner, with no job.

    ``server_cli_here.run`` has proven ``owner``. The payload, its redaction, the
    refusal codes and the audit line are the ones the same command has inside a
    server CLI job, apart from the audit's actor.
    """
    actor = "host-here"
    # The owner's own store, whatever SANDBOX_HOME the caller has.
    store = FollowStore(Path(owner.sandbox_home) / "runtime" / "hosting" / "follow")
    try:
        # A job's stored output is redacted; so is this, value by value so it stays JSON.
        return redact_structure(_status_payload(args, store, actor))
    except Exception as exc:  # noqa: BLE001 -- every refusal is one JSON line, never a traceback
        payload = _refusal(exc)
        _audit(store, args, "status", payload["code"], actor)
        return payload


def _set_state(args, event: str, change) -> dict:
    context = _context(args)
    store = _store()
    name = _name(args)
    with store.lock(name):
        record = _read(store, name)
        change(record["state"], name)
        store.write(record)
        store.audit(event, name, actor=_actor(context))
    return {"ok": True, "action": f"follow-{event.replace('_', '-')}", **_view(store, record)}


def _pause(args) -> dict:
    return _set_state(args, "pause", lambda state, _n: state.update({"paused": True, "pause_reason": "owner"}))


def _resume(args) -> dict:
    return _set_state(args, "resume", lambda state, _n: state.update({"paused": False, "pause_reason": None}))


def _run_now(args) -> dict:
    def change(state, name):
        if state.get("paused"):
            raise FollowError("follow_paused", f"follow {name} is paused; resume it first")
        state["retry"] = True
    payload = _set_state(args, "run_now", change)
    owner = args._follow_context.owner
    store = _store()
    # A timer installed by an earlier release would run this poll on that release.
    with store.units_lock():
        payload["timer"] = units.refresh(sb_path=owner.executable, sandbox_home=owner.sandbox_home)
    payload["poll_started"] = units.start_now()
    return payload


def _kick(args) -> dict:
    """One poll of this follow now, by the timer's rules; the caller waits (``host_follow_kick``)."""
    context = _context(args)
    store = _store()
    name = _name(args)
    state = _read(store, name)["state"]
    if state.get("paused"):
        raise FollowError("follow_paused", f"follow {name} is paused ({state.get('pause_reason')}); resume it first")
    store.audit("kick", name, actor=_actor(context))
    row = units.poll_now(name, sb_path=context.owner.executable, sandbox_home=context.owner.sandbox_home)
    try:
        attempt = _read(store, name)["state"].get("attempt")
    except FollowError:
        attempt = None  # The poll's answer stands: it may have started a build.
    return {"ok": True, "action": "follow-kick", "name": name, "poll": row, "attempt": _public_attempt(attempt)}


def _remove(args) -> dict:
    context = _context(args)
    store = _store()
    name = _name(args)
    # Same lock order as `add`: the follow's lock, then the units lock, held
    # together from the record's removal to the unused-key deletion.
    with store.lock(name):
        record = store.read(name)
        if record is None:
            if not getattr(args, "missing_ok", None):
                raise FollowError("follow_not_found", f"no follow named {name} on this remote")
            # Clones a crash left behind are still this follow's to remove.
            work = store.remove_work(name)
            store.audit("remove", name, actor=_actor(context), work_dir=work, record="absent")
            return {"ok": True, "action": "follow-remove", "name": name, "follow": "absent",
                    "work_dir": work}
        attempt = record["state"].get("attempt") or {}
        if attempt.get("status") in ("submitting", "running") or store.apply_running(name):
            raise FollowError("follow_attempt_running",
                              f"follow {name} has attempt {attempt.get('id')} running; remove it afterwards")
        with store.units_lock():
            store.delete(name)
            # The stack renders its own worktrees (runtime/stacks/<slug>), so the
            # clones serve only this follow's polls and attempts.
            work = store.remove_work(name)
            store.audit("remove", name, actor=_actor(context), work_dir=work)
            timer = units.remove() if not store.names() else {"timer": units.TIMER, "removed": False}
            keys = _remove_unused_keys(store, [repo["github"] for repo in record["repos"]])
    return {"ok": True, "action": "follow-remove", "name": name, "timer": timer,
            "work_dir": work, "deploy_keys_removed": keys,
            "kept": ["deploy keys another follow uses", "the stack itself"]}


def _remove_unused_keys(store: FollowStore, githubs: list[str]) -> list[str]:
    """Delete the deploy keys of ``githubs`` no remaining follow uses (units lock held).

    An unreadable follow keeps every key. The key added in GitHub stays there.
    """
    used = set()
    try:
        for other in store.names():
            record = store.read(other)
            used.update(str(repo.get("github") or "").lower() for repo in (record or {}).get("repos") or ())
    except FollowError:
        return []
    removed = []
    for github in dict.fromkeys(githubs):
        if github.lower() in used:
            continue
        private = git.key_path(store.keys, github)
        public = private.with_name(private.name + ".pub")
        if private.is_symlink() or public.is_symlink():
            continue
        if private.exists() or public.exists():
            private.unlink(missing_ok=True)
            public.unlink(missing_ok=True)
            removed.append(github)
    return removed


def _tick(args) -> dict:
    if not getattr(args, "here", False):
        raise FollowError("follow_tick_requires_here", "host follow tick runs on the host itself (--here)")
    from sandbox.hosting.follow.tick import run_here
    only = getattr(args, "name", None)
    return run_here(follow_spec.validate_name(only) if only else None)


def _apply(args) -> dict:
    from sandbox.hosting.follow.apply import Attempt
    return Attempt().run(getattr(args, "remote", None) or "", _name(args), getattr(args, "attempt", None))


HANDLERS = {"add": _add, "status": _status, "pause": _pause, "resume": _resume, "remove": _remove,
            "run-now": _run_now, "kick": _kick, "key": _key, "tick": _tick, "apply": _apply}


def _render(payload: dict) -> str:
    action = payload.get("action")
    if action in ("follow-add", "follow-key"):
        lines = [f"follow {payload['name']}:"]
        for repo in payload["repos"]:
            lines.append(f"  {repo['name']}  {repo['github']}@{repo.get('branch')}  key {repo['deploy_key']}")
            lines.append(f"    {repo['public_key']}")
            lines.append(f"    add it at {repo['add_at']}")
        lines.append(payload["next"])
        return "\n".join(lines)
    if action == "follow-status":
        if not payload["follows"]:
            return "no follows on this remote"
        lines = []
        for follow in payload["follows"]:
            check = follow.get("last_check") or {}
            attempt = follow.get("attempt") or {}
            state = "paused" if follow["paused"] else (check.get("reason") or "not polled yet")
            lines.append(f"{follow['name']}: {state}")
            for repo in follow["repos"]:
                applied = (follow.get("applied") or {}).get(repo["name"])
                lines.append(f"  {repo['name']}  {repo['github']}@{repo['branch']}  applied "
                             f"{(applied or '-')[:12]}  key {repo['deploy_key']}")
            if attempt:
                lines.append(f"  last attempt {attempt.get('id')}: {attempt.get('status')}"
                             + (f" ({attempt['reason']})" if attempt.get("reason") else "")
                             + (f" job {attempt['job_id']}" if attempt.get("job_id") else ""))
            failure = follow.get("failure")
            if failure:
                lines.append(f"  {failure['phase']} failure ({failure['code']})")
                if failure.get("apply_job_id"):
                    lines.append(f"  apply job {failure['apply_job_id']}")
                if failure.get("error") and failure["error"] != check.get("error"):
                    lines.append(f"  {failure['error']}")
                if failure.get("log_excerpt"):
                    lines.extend(f"    {line}" for line in failure["log_excerpt"].splitlines())
                elif failure.get("job_id"):
                    lines.append("  retained job output unavailable")
                lines.append(f"  {failure['next_step']}")
                if failure.get("next_cmd"):
                    lines.append(f"  next: {failure['next_cmd']}")
                if failure.get("log_cmd") and failure["log_cmd"] != failure.get("next_cmd"):
                    lines.append(f"  log: {failure['log_cmd']}")
            if check.get("error") and check.get("error") != attempt.get("reason"):
                lines.append(f"  last check error: {check['error']}")
        return "\n".join(lines)
    return json.dumps(payload, sort_keys=True)


def _audit_refusal(args, action: str, code: str) -> None:
    """FR-012: a refused owner command leaves one audit line once its context is known."""
    context = getattr(args, "_follow_context", None)
    if context is None or action not in OWNER_ACTIONS:
        return
    _audit(_store(), args, action, code, _actor(context))


def _audit(store: FollowStore, args, action: str, code: str, actor: str) -> None:
    name = getattr(args, "name", None)
    try:
        store.audit("refused", name if isinstance(name, str) and name else "*", actor=actor,
                    command=action, code=code)
    except Exception:  # noqa: BLE001 -- never mask the refusal itself
        pass


def _redact(text: object) -> str:
    from sandbox.core import _remote
    return _remote.redact_text(str(text))[:300]


def _refusal(exc: Exception) -> dict:
    if isinstance(exc, FollowError):
        return {"ok": False, "code": exc.code, "error": exc.message}
    return {"ok": False, "code": "follow_internal_error", "error": f"{type(exc).__name__}: {_redact(exc)}"}


def cmd_host_follow(args) -> None:
    action = getattr(args, "image_action", None)
    if action not in HANDLERS:
        die("use `sb host follow add|status|pause|resume|remove|run-now|kick|key`")
    if getattr(args, "missing_ok", None) and action != "remove":
        die("--missing-ok is only accepted by `host follow remove`")
    try:
        payload = HANDLERS[action](args)
    except Exception as exc:  # noqa: BLE001 -- every refusal is one JSON line, never a traceback
        payload = _refusal(exc)
        _audit_refusal(args, action, payload["code"])
        if getattr(args, "json", False) or action in ("tick", "apply"):
            print(json.dumps(payload, sort_keys=True))
            raise SystemExit(1)
        die(f"{payload['code']}: {payload['error']}")
        return
    if getattr(args, "json", False) or action in ("tick", "apply"):
        print(json.dumps(payload, sort_keys=True))
    else:
        print(_render(payload))
    if payload.get("ok") is False:
        raise SystemExit(1)


# Internal verb, only with --here. A server that predates the direct read rejects
# it while parsing: it has run nothing, and the controller submits the job instead.
DIRECT_READ = "status-direct"


def read_remote_status(args, entry: dict) -> bool:
    """Print ``follow status`` of a joined remote from one read over its transport.

    False only when the installed ``sb`` does not know the read: the caller then
    submits the job it replaces. Everything else ends here, as an answer or as
    the failure it is. Nothing is shown unless the reply names the registered
    owner: the same machine identity and ownership marker the job path requires.
    """
    from sandbox.core import _remote
    from sandbox.hosting.server_login_url import _SB
    from sandbox.transports.remote_jobs import RemoteJobTransport, _last_json
    argv = ["host", "follow", DIRECT_READ, "--here", "--json"]
    if getattr(args, "name", None):
        argv += ["--name", _name(args)]
    transport = RemoteJobTransport(deploy=None, ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote)
    # Raises on a transport failure or a Tailscale refusal; the dispatcher reports both.
    result = transport._run(entry, _SB + shlex.join(argv), timeout=STATUS_READ_SECONDS)
    payload = _last_json(getattr(result, "stdout", "") or "")
    stderr = getattr(result, "stderr", "") or ""
    if payload is None:
        if result.returncode == 2 and f"invalid choice: '{DIRECT_READ}'" in stderr:
            return False
        payload = {"ok": False, "code": "follow_status_unavailable",
                   "error": f"{args.remote} gave no result (exit {result.returncode}): {_redact(stderr.strip()[-250:])}"}
    owner = (payload.pop("target_identity", None), payload.pop("ownership_marker", None))
    if (payload.get("ok") is True or any(owner)) and not (
            all(owner) and owner == _registered_owner(args.remote, entry)):
        payload = {"ok": False, "code": "follow_owner_mismatch",
                   "error": f"{args.remote} did not answer as its registered owner; nothing was shown. "
                            f"Check it with `sb remote service status {args.remote}`"}
    if payload.get("ok") is not True:
        payload["ok"] = False
        if not getattr(args, "json", False):
            job = f" (job {payload['job_id']})" if payload.get("job_id") else ""
            die(f"{payload.get('code')}: {payload.get('error')}{job}")
        print(json.dumps(payload, sort_keys=True))
        raise SystemExit(1)
    for follow in payload.get("follows", ()):
        diagnostics.add_commands(follow, args.remote)
    print(json.dumps(payload, sort_keys=True) if getattr(args, "json", False) else _render(payload))
    return True


def _registered_owner(remote_name: str, entry: dict) -> tuple:
    """(machine identity, ownership marker) this controller's registration is bound to."""
    identity = (entry.get("control_identity") or {}).get("target_identity")
    if not identity:
        # An older join pinned no identity: read the authenticated one, as the job path does.
        from sandbox.resources.context import authenticated_target_identity
        identity = authenticated_target_identity(remote_name)["target_identity"]
    return identity, (entry.get("mcp_service") or {}).get("ownership_marker")
