"""``sb host share`` for a stack a joined server records (feedback f0176eae).

On a joined Tailnet remote, ``host stack up``, ``host apply`` and the server's
own follows run on the server, so the stack record, its rendered manifest and
the hosting state live there, and the controller's registry never holds them.
As ``host login-url`` does (``server_login_url``), the controller reads the
installed runtime's ``job-capabilities`` and makes one control call,
``sb host share create|list|revoke --here``. The installed owner resolves its
recorded stack, finds the gate and WordPress containers by their Compose labels
(as ``magic_login`` does), runs ``docker exec`` in them, audits the operation
and prints one JSON line. Only create holds the target's writer lock and needs
the host's apply record: list and revoke need neither, so an apply, migrate or
re-lay never blocks them. A gate that is not running holds no links or
sessions (they live on its tmpfs).

For ``create`` the token is made on the controller and only its SHA-256 crosses
the channel, so the server's reply holds the link id and hostname but never the
link. A ``create`` that timed out is not repeated: it may have stored the record.
``--agent-link`` tells the server the controller has no terminal to show the link
on, so a target without ``share.agent_mint: true`` refuses before anything is
stored. Both sides refuse inside a durable job, whose output is stored.

Only ``--name``, ``--target`` and ``--stack`` selectors use this path on a
joined remote; a stack with direct ``uses`` companions keeps the owner-panel
path.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import sandbox.core._hosting as hosting
from sandbox.hosting import server_login_url as slu
from sandbox.hosting.share import ShareRefusal

CONTRACT = "host.share-here.v1"
STACK_CONTRACT = "host.share-stack-here.v1"
MAIL_CONTRACT = "host.share-mail-here.v1"
CAPABILITY_KEY = "host_share_capabilities"
TIMEOUT_SECONDS = 120
JOB_ENV = slu.JOB_ENV
VERBS = ("create", "list", "revoke")


def _contract(verb, *, stack, inbox):
    if inbox:
        return MAIL_CONTRACT
    return STACK_CONTRACT if verb == "create" and stack else CONTRACT


# ------------------------------------------------------------------ controller

def joined_entry(remote_name: str | None, *, target: str | None, name: str | None,
                 stack: str | None = None) -> dict | None:
    """The joined Tailnet registration when the named target is the server's own, else None."""
    if not (target or name or stack) or not remote_name:
        return None
    import sandbox.core._remote as remote
    entry = remote.get_remote(remote_name)
    if isinstance(entry, dict) and entry.get("joined") is True and entry.get("control_transport") == "tailscale":
        return entry
    return None


def check_selectors(*, remote_name, target, name, project_dir, email=None, stack=None) -> None:
    """The refusals both sides share, before anything runs."""
    if os.environ.get(JOB_ENV):
        raise ShareRefusal("job_output_refused",
                           "a durable job stores its output, and a share link must not land there")
    if sum(bool(value) for value in (target, name, stack)) != 1:
        raise ShareRefusal("share_options_conflict",
                           "a target the server records takes exactly one of --name, --target or --stack")
    if project_dir:
        raise ShareRefusal("share_options_conflict",
                           "--project-dir cannot be combined with --name, --target or --stack on a joined remote: "
                           "the server's recorded stack is used, never a local checkout")
    if email is not None and not stack:
        raise ShareRefusal("share_options_conflict", "--email applies only to --stack")
    slug = name or stack
    if slug is not None and not slu._NAME_RE.fullmatch(slug):
        raise ShareRefusal("share_options_conflict", "invalid stack name")
    if not isinstance(remote_name, str) or not slu._REMOTE_RE.fullmatch(remote_name):
        raise ShareRefusal("share_options_conflict", "--remote must name the remote the target is recorded for")


def command(verb: str, remote_name: str, *, target=None, name=None, stack=None, environment=None, entry=None,
            link_id=None, path=None, ttl=None, uses=None, email=None, token_sha256=None, agent_link=False,
            inbox=False) -> str:
    """The fixed server command; selectors, options and at most the token's hash, never a link."""
    if stack and verb == "create":
        selector = ["--stack", stack]
    elif name or stack:
        selector = ["--name", name or stack]
    else:
        selector = ["--target", target]
    argv = ["host", "share", verb, *([link_id] if link_id else []), "--here", "--remote", remote_name, *selector]
    for flag, value in (("--environment", environment), ("--entry", entry), ("--path", path),
                        ("--ttl", ttl), ("--uses", uses), ("--email", email), ("--token-sha256", token_sha256)):
        if value is not None:
            argv += [flag, str(value)]
    if agent_link:
        argv.append("--agent-link")
    if inbox:
        argv.append("--inbox")
    return slu._SB + shlex.join([*argv, "--json"])


def call(remote_name: str, registration: dict, verb: str, *, ssh_run=None, **options) -> dict:
    """Run one ``--here`` verb on the registered owner and return its checked reply."""
    import sandbox.core._remote as remote
    ssh_run = ssh_run or remote.ssh_run
    service = registration.get("mcp_service") if isinstance(registration.get("mcp_service"), dict) else {}
    control = registration.get("control_identity") if isinstance(registration.get("control_identity"), dict) else {}
    identity, marker = control.get("target_identity"), service.get("ownership_marker")
    if not (isinstance(identity, str) and identity and isinstance(marker, str) and marker):
        raise ShareRefusal(slu.UNAVAILABLE, f"the registration for {remote_name} records no owner identity or "
                           "ownership marker to check the reply against; re-join or refresh it "
                           f"(sb remote service status {remote_name}); nothing was changed")
    contract = _contract(verb, stack=options.get("stack"), inbox=options.get("inbox"))
    purpose = {MAIL_CONTRACT: "manage read-only Mailpit inbox links",
               STACK_CONTRACT: "create whole-stack share links"}.get(contract, "manage share links")
    try:
        slu._require_capability(SimpleNamespace(remote=remote_name), registration, ssh_run, identity, marker,
                                key=CAPABILITY_KEY, contract=contract, purpose=purpose)
        result = slu._call(registration, ssh_run, command(verb, remote_name, **options), TIMEOUT_SECONDS,
                           what=f"{remote_name}'s share {verb}", retry_timeout=verb != "create")
    except hosting.HostingRefusal as exc:
        raise ShareRefusal(exc.code, exc.detail) from None
    payload = slu._reply(getattr(result, "stdout", ""))
    if payload is None:
        detail = remote.redact_text((getattr(result, "stderr", "") or "").strip())[-300:]
        raise ShareRefusal(slu.UNAVAILABLE, f"the server gave no result (exit {getattr(result, 'returncode', None)})"
                           + (f": {detail}" if detail else ""))
    if payload.get("ok") is not True:
        code = payload.get("code") if isinstance(payload.get("code"), str) else slu.UNAVAILABLE
        raise ShareRefusal(code, remote.redact_text(str(payload.get("error") or "refused"))[:500])
    if (payload.get("contract") != contract or payload.get("target_identity") != identity
            or payload.get("ownership_marker") != marker
            or payload.get("token_sha256") != options.get("token_sha256")):
        raise ShareRefusal(slu.UNAVAILABLE, "the reply did not come from this remote's registered owner "
                           "for this request; nothing was shown")
    return payload


# ---------------------------------------------------------------------- server

def _container_here(validated: dict, owner, service: str) -> str | None:
    """The one running container of ``service`` in this target's Compose project, or None."""
    from sandbox.hosting import magic_login
    try:
        ids = magic_login.running_containers(hosting.compose_project_name(validated), service,
                                             env=magic_login.owner_env(owner))
    except magic_login.SignInError as exc:
        raise ShareRefusal("share_failed", exc.detail) from None
    if len(ids) > 1:
        raise ShareRefusal("share_failed", f"the stack runs {len(ids)} {service} containers")
    return ids[0] if ids else None


def _docker_exec(container: str, argv: list[str], owner, *, input_data: str | None, what: str):
    from sandbox.hosting import magic_login
    try:
        return subprocess.run(
            ["docker", "exec", *(["-i"] if input_data is not None else []), container, *argv],
            capture_output=True, text=True, check=False, timeout=60, start_new_session=True,
            env=magic_login.owner_env(owner),
            **({"input": input_data} if input_data is not None else {"stdin": subprocess.DEVNULL}))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what} did not finish within 60 seconds") from None


def _site_here(validated: dict, owner, verb: str, name: str, *extra: str,
               input_data: str | None = None) -> dict:
    """One site verb in the running login service, by its container id.

    List and revoke run the gate's own runtime (its container command), so a
    migrate without a reapply never makes a live link read as absent. Mint and
    capabilities run this checkout's and refuse a gate started with another one.
    """
    from sandbox.commands.hosting import _remote_failure_message
    from sandbox.hosting import login_service as login, magic_login
    login.site_argv(verb, name, *extra)
    env = magic_login.owner_env(owner)
    try:
        gate, stopped = login.gate_state(magic_login.service_containers(
            hosting.compose_project_name(validated), login.SERVICE_NAME, env=env))
    except magic_login.SignInError as exc:
        raise ShareRefusal("share_failed", exc.detail) from None
    if gate is None:
        if not stopped:
            raise RuntimeError("no stopped or running share gate container was found for this stack; "
                               "start or reapply it")
        if verb == "list":
            return {"ok": True, "links": [], "sessions": []}
        if verb == "revoke":
            raise login.LoginServiceError("site_link_unknown", "the share gate is stopped, so it holds "
                                          "no live link or session")
        raise RuntimeError("the share gate is not running; start or reapply the stack")
    try:
        source = login.gate_runtime_source(magic_login.container_command(gate, env=env))
    except magic_login.SignInError as exc:
        raise ShareRefusal("share_failed", exc.detail) from None
    if verb not in ("list", "revoke"):
        if source != login._runtime_source():
            raise login.LoginServiceError("site_runtime_unknown", "the running share gate was started by "
                                          "another Sandbox version; reapply the stack before creating links")
        source = None
    argv = login.site_argv(verb, name, *extra, source=source)
    result = _docker_exec(gate, argv, owner, input_data=input_data, what="the login service")
    if result.returncode:
        raise RuntimeError(_remote_failure_message((result.stderr or "") + "\n" + (result.stdout or ""), 500))
    return login.parse_site_reply(result.stdout)


def _wordpress_here(validated: dict, owner, service: str) -> str:
    container = _container_here(validated, owner, service)
    if container is None:
        raise RuntimeError(f"the {service} container is not running; start or reapply the stack")
    return container


def _install_wordpress_here(validated: dict, owner, wordpress: dict, expires_at: int) -> None:
    """Write one stack link's WordPress verification key file into its container locally."""
    from sandbox.commands.hosting import _remote_failure_message
    from sandbox.hosting.share import stack_page
    script, plugin = stack_page.wordpress_key_install(wordpress, expires_at)
    container = _wordpress_here(validated, owner, wordpress["service"])
    result = _docker_exec(container, ["sh", "-c", script], owner, input_data=plugin,
                          what="installing the WordPress sign-in key")
    if result.returncode:
        raise RuntimeError(_remote_failure_message((result.stderr or "") + "\n" + (result.stdout or ""), 500))


def _remove_wordpress_keys_here(validated: dict, owner, link_id: str) -> int:
    """Delete one stack link's WordPress verification key file(s) locally."""
    autologin = validated.get("autologin")
    if not autologin or link_id.startswith("s-"):
        return 0
    from sandbox.hosting.share import stack_page
    if link_id != "all" and not stack_page._KID.fullmatch(link_id[2:]):
        return 0
    directory = stack_page.key_directory(autologin["container_path"])
    pattern = f"{stack_page.KEY_FILE_PREFIX}*-*.php" if link_id == "all" else f"{stack_page.KEY_FILE_PREFIX}*-{link_id[2:]}.php"
    script = (f"n=0; for f in {shlex.quote(directory)}/{pattern}; do [ -e \"$f\" ] || continue; "
              "rm -f \"$f\" || exit 1; [ ! -e \"$f\" ] || exit 1; n=$((n+1)); done; echo \"sandbox-keys=$n\"")
    try:
        container = _wordpress_here(validated, owner, autologin.get("service") or validated["compose"]["service"])
        result = _docker_exec(container, ["sh", "-c", script], owner, input_data=None,
                              what="removing the WordPress sign-in key")
    except (subprocess.SubprocessError, OSError, RuntimeError, ShareRefusal):
        raise ShareRefusal("share_failed", "the link is revoked, but its WordPress sign-in key could not be "
                                           "removed; retry the revoke") from None
    if result.returncode:
        raise ShareRefusal("share_failed", "the link is revoked, but its WordPress sign-in key could not be "
                                           "removed; retry the revoke")
    lines = [line.strip() for line in str(result.stdout or "").splitlines() if line.strip()]
    matched = re.fullmatch(r"sandbox-keys=([0-9]{1,4})", lines[-1]) if lines else None
    if matched is None:
        raise ShareRefusal("share_failed", "the link is revoked, but removing its WordPress sign-in key gave "
                                           "no readable answer; retry the revoke")
    return int(matched.group(1))


def _resolve_here(args):
    """The owner, the recorded stack's share target and its site_gate entry name."""
    from sandbox.application.server_cli import read_current_server_owner, ServerCLIUnavailable
    from sandbox.commands.host_share import ShareTarget, _declaration, _entry_name
    from sandbox.hosting import share, stack_registry, target_resolution
    check_selectors(remote_name=getattr(args, "remote", None), target=getattr(args, "target", None),
                    name=getattr(args, "name", None), project_dir=getattr(args, "project_dir", None),
                    email=getattr(args, "email", None), stack=getattr(args, "stack", None))
    try:
        owner = read_current_server_owner()
    except ServerCLIUnavailable:
        raise ShareRefusal(slu.UNAVAILABLE, "--here runs only on a remote's installed Sandbox owner") from None
    slu._require_this_host(args.remote, command="host share")
    registry = slu._require_stack(args.remote, args, command="host share")
    selector_name = getattr(args, "name", None) or getattr(args, "stack", None)
    resolved = target_resolution.resolve(
        args.remote, target=getattr(args, "target", None), name=selector_name,
        environment=getattr(args, "environment", None), registry=registry)
    if resolved.kind != "stack":
        raise ShareRefusal(slu.NOT_STACK, f"{resolved.label} is not a stack this server records")
    validated = hosting.validate_manifest(resolved.project_dir, resolved.environment)
    if (validated["project"], validated["environment"]) != (resolved.project, resolved.environment):
        raise ShareRefusal("host_target_invalid", "recorded stack manifest no longer matches the selected target")
    if getattr(args, "image_action", None) == "create" and not isinstance(
            (hosting.load_host_state().get("hosts") or {}).get(hosting.state_key(args.remote, validated)), dict):
        raise ShareRefusal("share_failed", "host is not deployed; apply the stack before sharing it")
    stack_record = ((registry.get("stacks") or {}).get(
        stack_registry.record_key(args.remote, resolved.slug)) if resolved.slug else None)
    found = ShareTarget(remote=args.remote, validated=validated, entry=None, label=resolved.label,
                        project_dir=resolved.project_dir, stack=stack_record)
    declaration = _declaration(found)
    entry = share.SHARE_ENTRY if getattr(args, "inbox", False) else getattr(args, "entry", None)
    return owner, found, declaration, _entry_name(declaration, entry)


def _locked(found, callback):
    from sandbox.commands.hosting import _with_host_writer_lock
    try:
        return _with_host_writer_lock(found.validated, found.remote, lambda _current, _save: callback())
    except TimeoutError:
        raise ShareRefusal("host_target_busy", "another host apply or recovery owns this target; "
                           "try again after it finishes") from None


def _create_stack_here(args, owner, found, declaration, entry_name) -> dict:
    from sandbox.hosting import login_service as login
    from sandbox.hosting import share
    from sandbox.hosting.share import stack_page
    if getattr(args, "share_path", None) is not None:
        raise ShareRefusal("share_options_conflict", "--path does not apply to a stack page")
    login.assert_applicable(declaration, now=time.time())
    agent_mint = bool((login.share_declaration(declaration) or {}).get("agent_mint"))
    if not agent_mint:
        raise ShareRefusal(
            "agent_mint_not_enabled",
            "whole-stack links require `share.agent_mint: true` in the manifest and an apply")
    stack_record = dict(found.stack or {})
    if stack_record.get("uses"):
        raise ShareRefusal(
            "share_options_conflict",
            "stacks with direct companion uses must be shared from the owner's Tailnet panel")
    slug = str(stack_record.get("slug") or args.stack)
    if not stack_record.get("hostnames"):
        stack_record["hostnames"] = [route["hostname"] for route in found.validated.get("routes") or []
                                     if route.get("mode") == "serve"]
    context = stack_page.TargetContext(
        found.remote, slug, found.validated, declaration, stack_record,
        commit=stack_record.get("commit"), state="serving")
    stack_page.coverage(context).require_complete()
    saved = (hosting.load_host_state().get("hosts", {}).get(
        hosting.state_key(found.remote, found.validated)) or {}).get(login.STATE_KEY)
    actions = []
    for name in (declaration.get("share") or {}).get("stack_sign_in", []):
        config = declaration["entries"][name]
        action = {"entry": name}
        if config["mode"] == "magic_link":
            action["email"] = login.resolve_email(
                config, requested=getattr(args, "email", None), replace_default=False,
                saved=saved, stdin=stack_page._NoPrompt(), stderr=sys.stderr).address
        actions.append(action)
    if getattr(args, "email", None) is not None and not any("email" in item for item in actions):
        raise ShareRefusal("share_options_conflict", "--email applies only to a magic_link sign-in entry")
    prepared = stack_page.build_v2(context, sign_in=actions)
    request = share.LinkRequest(entry=entry_name, kind="stack", scope=share.STACK_PAGE_PATH,
                                ttl_seconds=share.parse_ttl(args.ttl), uses=share.parse_uses(args.uses))

    def mint():
        record, clamped = share.hashed_link_record(
            request, args.token_sha256, now=time.time(),
            ends_at=login.enabled_until_epoch(found.validated["login_service"]))
        page = stack_page.with_key(prepared, record["id"])
        if page.get("wordpress"):
            _install_wordpress_here(found.validated, owner, page["wordpress"], record["expires_at"])
        gate_stack = stack_page.gate_record(page, entry_name, record["id"])
        reply = _site_here(found.validated, owner, "mint", entry_name,
                           input_data=json.dumps({"link": record, "stack": gate_stack}, sort_keys=True))
        if reply.get("id") != record["id"]:
            raise ShareRefusal("share_failed", "the gate did not confirm the link")
        return record, clamped

    record, clamped = _locked(found, mint)
    return {"entry": entry_name, "kind": "stack", "scope": request.scope, "uses": request.uses,
            "link_id": record["id"], "expires_at": record["expires_at"], "expires_clamped": clamped,
            "hostname": found.validated["login_service"]["entries"][entry_name]["hostname"],
            "agent_mint": agent_mint, "token_sha256": args.token_sha256}


def _create_here(args, owner, found, declaration, entry_name) -> dict:
    inbox = getattr(args, "inbox", False)
    if getattr(args, "stack", None) and not inbox:
        return _create_stack_here(args, owner, found, declaration, entry_name)
    from sandbox.hosting import login_service as login
    from sandbox.hosting import share
    login.assert_applicable(declaration, now=time.time())
    if inbox:
        if not login.mail_upstream(declaration):
            raise ShareRefusal("mail_share_unavailable", "this share gate does not serve Mailpit")
        request = share.mail_request(ttl=args.ttl, uses=args.uses)
    else:
        request = share.LinkRequest(entry=entry_name, kind="site", scope=share.validate_scope(args.share_path),
                                    ttl_seconds=share.parse_ttl(args.ttl), uses=share.parse_uses(args.uses))
    agent_mint = bool((login.share_declaration(declaration) or {}).get("agent_mint"))
    if getattr(args, "agent_link", False) and not agent_mint:
        raise ShareRefusal(
            "agent_mint_not_enabled",
            "this target does not allow agent-made links; set `share.agent_mint: true` in its "
            "manifest and apply, or have the owner run `sb host share create` in a terminal")

    def mint():
        record, clamped = share.hashed_link_record(
            request, args.token_sha256, now=time.time(),
            ends_at=login.enabled_until_epoch(found.validated["login_service"]))
        payload = {"link": record, "stack": None}
        if inbox:
            payload["config_digest"] = login.applied_config_digest(found.validated)
        reply = _site_here(found.validated, owner, "mint", entry_name,
                           input_data=json.dumps(payload, sort_keys=True))
        if reply.get("id") != record["id"]:
            raise ShareRefusal("share_failed", "the gate did not confirm the link")
        return record, clamped

    record, clamped = _locked(found, mint)
    return {"entry": entry_name, "kind": request.kind, "scope": request.scope, "uses": request.uses,
            "link_id": record["id"], "expires_at": record["expires_at"], "expires_clamped": clamped,
            "hostname": found.validated["login_service"]["entries"][entry_name]["hostname"],
            "agent_mint": agent_mint, "token_sha256": args.token_sha256}


def _list_here(args, owner, found, _declaration, entry_name) -> dict:
    extra = ("mail",) if getattr(args, "inbox", False) else ()
    reply = _site_here(found.validated, owner, "list", entry_name, *extra)
    if reply.get("ok") is not True or not isinstance(reply.get("links"), list) \
            or not isinstance(reply.get("sessions"), list):
        raise ShareRefusal("share_list_unavailable", "current gate grants could not be confirmed")
    return {"entry": entry_name, "links": reply["links"], "sessions": reply["sessions"]}


def _revoke_here(args, owner, found, _declaration, entry_name) -> dict:
    from sandbox.hosting import login_service as login
    from sandbox.hosting import share
    link_id = getattr(args, "share_id", None)
    if not isinstance(link_id, str) or not share.REVOKE_TARGET_RE.fullmatch(link_id):
        raise ShareRefusal("site_link_unknown", "pass a link id (l-...), a session id (s-...), or all")
    if getattr(args, "inbox", False):
        try:
            reply = _site_here(found.validated, owner, "revoke", entry_name, link_id, share.MAIL_ENTRY)
        except login.LoginServiceError as exc:
            if link_id != "all" or exc.code != "site_link_unknown":
                raise
            reply = {}
        return {"entry": entry_name, "revoked_links": reply.get("revoked_links", 0),
                "revoked_sessions": reply.get("revoked_sessions", 0), "revoked_keys": 0}

    def revoke():
        try:
            reply = _site_here(found.validated, owner, "revoke", entry_name, link_id)
        except login.LoginServiceError as exc:
            if exc.code != "site_link_unknown" or link_id.startswith("s-"):
                raise
            reply = None
        keys = 0 if (reply or {}).get("kind") == "mail" else _remove_wordpress_keys_here(found.validated, owner, link_id)
        if reply is None:
            if not keys:
                raise login.LoginServiceError("site_link_unknown", "no live share link or session has that id")
            reply = {"revoked_links": 0, "revoked_sessions": 0}
        return reply, keys

    # No writer lock: revoke is idempotent, and an apply must never hold a link open.
    reply, keys = revoke()
    return {"entry": entry_name, "revoked_links": reply.get("revoked_links", 0),
            "revoked_sessions": reply.get("revoked_sessions", 0), "revoked_keys": keys}


_HANDLERS = {"create": _create_here, "list": _list_here, "revoke": _revoke_here}


def run_here(args) -> None:
    """``sb host share create|list|revoke --here``: always one JSON line, for the controller to read."""
    from sandbox.commands.host_share import _refusal_from
    from sandbox.hosting import share
    from sandbox.hosting.login_service import LoginServiceError
    verb = getattr(args, "image_action", None)
    found, entry_name, payload = None, None, None
    inbox = getattr(args, "inbox", False)
    contract = _contract(verb, stack=getattr(args, "stack", None), inbox=inbox)
    try:
        if verb not in _HANDLERS:
            raise ShareRefusal("share_options_conflict", "usage: sb host share create|list|revoke ID|all --here")
        if inbox:
            share.check_inbox_options(entry=getattr(args, "entry", None), path=getattr(args, "share_path", None),
                                      email=getattr(args, "email", None))
        if verb == "create" and not getattr(args, "token_sha256", None):
            raise ShareRefusal("share_options_conflict", "--here create needs --token-sha256 with the controller's hash")
        if verb != "create" and (getattr(args, "token_sha256", None) or getattr(args, "agent_link", False)):
            raise ShareRefusal("share_options_conflict", "--token-sha256 and --agent-link apply only to create")
        owner, found, declaration, entry_name = _resolve_here(args)
        result = _HANDLERS[verb](args, owner, found, declaration, entry_name)
        payload = {"ok": True, "contract": contract, "target": found.label,
                   "name": getattr(args, "name", None) or getattr(args, "stack", None),
                   "target_identity": owner.target_identity, "ownership_marker": owner.ownership_marker,
                   **result}
    except Exception as exc:  # noqa: BLE001 - the contract is one JSON line, whatever failed
        known = isinstance(exc, (ShareRefusal, LoginServiceError, hosting.HostingError, RuntimeError,
                                 subprocess.SubprocessError, OSError, ValueError))
        refusal = _refusal_from(exc) if known else ShareRefusal("share_failed", f"unexpected {type(exc).__name__}")
        payload = {"ok": False, "code": refusal.code, "error": refusal.message}
    try:
        share.append_audit(share.audit_record(
            verb if verb in _HANDLERS else "unknown", remote=str(getattr(args, "remote", None)),
            target=found.label if found else str(getattr(args, "name", None) or getattr(args, "target", None)),
            entry=entry_name, outcome="ok" if payload["ok"] else "refused", code=payload.get("code"),
            controller="server-here", owner=share.owner_label(found.project_dir if found else None),
            link_id=payload.get("link_id") or (getattr(args, "share_id", None) if payload["ok"] else None)))
    except OSError:
        print("sb host share: warning: server audit record not written", file=sys.stderr)
    print(json.dumps(payload, sort_keys=True))
    if not payload["ok"]:
        raise SystemExit(1)
