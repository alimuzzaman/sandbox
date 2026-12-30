"""``sb host`` option combinations refused from the parsed arguments alone.

``cmd_host`` and the joined dispatch read the same rules, so a command the
server would refuse is refused before its source is sent there.
"""
from __future__ import annotations

import re

# These actions run before the per-action rules and check their own options.
_OWN_RULES = frozenset({"exec", "busy", "tailnet-name", "share", "follow", "login-url"})
_IMAGE_WORK = ("storage-admission", "build-local", "push-local")
_STACK_WORK = ("up", "list", "down", "ttl", "sweep", "reap", "limits")
# These read a manifest, so ``--all`` names no single target for them.
_MANIFEST_ACTIONS = frozenset({
    "plan", "diagnose", "apply", "recover", "retire-delivery", "refresh-front-door",
    "logs", "sync", "login-url", "secrets", "image"})


def _given(args, *names) -> bool:
    return any(getattr(args, name, None) is not None for name in names)


def misplaced_option(args) -> str | None:
    """The refusal for an option that names another action, for any ``host`` action."""
    action = getattr(args, "action", None)
    if getattr(args, "inbox", False) and action != "share":
        return "--inbox is only accepted by `host share`"
    if getattr(args, "permanent", False) and action != "login-url":
        return "--permanent is only available with host login-url"
    if _given(args, "reallocate_loopback_port") and (
            action != "apply" or getattr(args, "plan", False)
            or not getattr(args, "original_request_id", None)
            or not _given(args, "expected_generation")):
        return "--reallocate-loopback-port requires host apply, --original-request-id and --expected-generation"
    return None


def missing_ok_option(args) -> str | None:
    """``host follow`` only: another action refuses the option with ``follow_only_option``."""
    if getattr(args, "missing_ok", None) and getattr(args, "image_action", None) != "remove":
        return "--missing-ok is only accepted by `host follow remove`"
    return None


def follow_only_option(args) -> str | None:
    if _given(args, "follow_repo", "stack_template", "prepare", "prepare_timeout", "attempt", "missing_ok"):
        return ("--repo, --stack-template, --prepare, --prepare-timeout, --attempt and --missing-ok "
                "are only accepted by `host follow`")
    return None


def action_option(args) -> str | None:
    """The refusal for an option of one hosting action given to another one."""
    if _given(args, "stack", "share_path", "share_id", "entry"):
        return "--stack, --path, --entry and a link id are only accepted by `host share`"
    if _given(args, "tailnet_hostname"):
        return "a hostname argument is only accepted by `host tailnet-name`"
    if _given(args, "exec_argv"):
        return "arguments after -- are only accepted by `host exec`"
    if _given(args, "initializer") and args.action != "diagnose":
        return "--initializer is only available with `host diagnose`"
    if _given(args, "local_images") and args.action != "apply":
        return "--local-images is only available with `host apply`"
    image_action = getattr(args, "image_action", None)
    for field, expected, label in (("revision", "build-local", "--revision"),
                                   ("receipt", "push-local", "--receipt"),
                                   ("artifact_timeout", "push-local", "--artifact-timeout"),
                                   ("upload_streams", "push-local", "--upload-streams")):
        if (_given(args, field) and image_action != expected
                and not (label == "--receipt" and image_action == "storage-admission")):
            return f"{label} is only available with `host image {expected}`"
    if _given(args, "local_images") and not re.fullmatch(r"sha256:[0-9a-f]{64}", args.local_images):
        return "--local-images must be an immutable sha256 receipt digest"
    return None


def misplaced_subaction(args) -> str | None:
    """The refusal for the second word of one action given to another one."""
    action, word = args.action, getattr(args, "image_action", None)
    if word in _IMAGE_WORK and action != "image":
        return f"{word} is only available with `host image`"
    if (action == "stack") != (word in _STACK_WORK):
        return f"use `sb host stack {'|'.join(_STACK_WORK)}`"
    return None


def missing_selectors(args) -> list[str]:
    """What ``recover`` and ``retire-delivery`` need, because they never infer a target."""
    if args.action not in {"recover", "retire-delivery"} or (
            args.action == "retire-delivery"
            and (getattr(args, "target", None) or getattr(args, "name", None))):
        return []
    return [option for option, value in (("--project-dir", getattr(args, "project_dir", None)),
                                         ("--environment", getattr(args, "environment", None)))
            if not isinstance(value, str) or not value.strip()]


def all_option(args) -> str | None:
    if getattr(args, "all", False) and args.action in _MANIFEST_ACTIONS:
        return "--all is only valid with `host validate`; no command was executed"
    return None


def stack_requirement(word: str, args) -> str | None:
    """What one ``host stack`` action asks for before it reads anything."""
    plan, confirm = (bool(getattr(args, name, False)) for name in ("plan", "confirm"))
    if word in {"up", "reap"} and plan == confirm:
        return f"stack {word} needs exactly one of --plan or --confirm"
    if word == "up" and not getattr(args, "template", None):
        return "stack up needs --template"
    if word == "down" and not confirm:
        return "stack down is destructive; pass --confirm to tear the stack down"
    if word == "ttl" and not confirm:
        return "stack ttl changes the stack's expiry; pass --confirm"
    if word == "limits" and not confirm and _given(args, "per_owner", "total", "min_free_gb"):
        return "changing stack limits needs --confirm"
    if word in {"down", "ttl"} and not getattr(args, "name", None):
        return f"stack {word} needs --name"
    return None


def retire_requirement(args) -> str | None:
    original = getattr(args, "original_request_id", None)
    if not isinstance(original, str) or not original.strip():
        return "host retire-delivery requires --original-request-id; no record was changed"
    if not getattr(args, "confirm", False):
        return "host retire-delivery is protected; review `./sb delivery inspect` then pass --confirm"
    return None


def refusal_before_dispatch(args) -> str | None:
    """The first plain refusal of ``cmd_host`` on the server, in its order.

    ``missing_selectors``, ``stack_requirement`` and ``host destroy --target``
    are separate, because those refusals have their own code or JSON form.
    """
    refusal = misplaced_option(args)
    if refusal is None and args.action == "follow":
        return missing_ok_option(args)
    if refusal is None and args.action not in _OWN_RULES:
        refusal = follow_only_option(args) or action_option(args) or misplaced_subaction(args)
        if refusal is None and not missing_selectors(args):
            refusal = all_option(args)
            # With --name or --target the server first says whether that target exists.
            if refusal is None and args.action == "retire-delivery" and not (
                    getattr(args, "target", None) or getattr(args, "name", None)):
                refusal = retire_requirement(args)
    return refusal


def without_job_limit(action: str, argv) -> list[str]:
    """The command for the server without ``--timeout``.

    The controller already made it the job's own limit, and ``cmd_host`` accepts
    the option only for local image work, so a copy left in the command is
    refused after its source was staged. ``follow`` and ``tailnet-name`` never
    refused it: their command stays as it is, because a request that is repeated
    with its id must be the same request.
    """
    values = list(argv)
    if action in {"follow", "tailnet-name"}:
        return values
    head = values.index("--") if "--" in values else len(values)
    kept, index = [], 0
    while index < head:
        option, equals, _ = values[index].partition("=")
        # The parser took the command, so a prefix of this length names only this option.
        if len(option) > 3 and "--timeout".startswith(option):
            index += 1 if equals else 2
            continue
        kept.append(values[index])
        index += 1
    return kept + values[head:]
