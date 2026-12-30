"""``sb host`` option combinations refused from the parsed arguments alone.

``cmd_host`` and the joined dispatch read the same rules, so a command the
server would refuse is refused before its source is sent there.
"""
from __future__ import annotations

# These actions run before the per-action rules and check their own options.
_OWN_RULES = frozenset({"exec", "busy", "tailnet-name", "share", "follow", "login-url"})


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
    return None


def refusal_before_dispatch(args) -> str | None:
    """What ``cmd_host`` would refuse on the server, in the same order."""
    refusal = misplaced_option(args)
    if refusal is None and getattr(args, "action", None) not in _OWN_RULES:
        refusal = follow_only_option(args) or action_option(args)
    return refusal


def without_job_limit(argv) -> list[str]:
    """The command for the server without ``--timeout``.

    The controller already made it the job's own limit, and ``cmd_host`` accepts
    the option only for local image work, so a copy left in the command is
    refused after its source was staged.
    """
    values = list(argv)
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
