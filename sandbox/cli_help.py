"""Concise per-action ``--help`` for Sandbox's flat mega-parsers.

``host``, ``remote``, ``resources`` and the other large commands keep one
flat argparse grammar (``action`` plus optional sub-action positionals and
every flag on one parser), because ``command_selection`` deny-lists and
cross-revision remote parsing depend on it. Their full ``--help`` is a wall
of 20-120 flags. This module renders a short leaf help instead when the
argv names an action this module knows: usage, a one-line summary, only the
flags that leaf accepts, one example and a pointer to ``--help-all``.

The tables below list option strings only. Each flag's metavar and help text
come from the real parser at render time, so leaf help cannot drift from
the grammar; ``tests/test_cli_leaf_help.py`` checks that every listed flag
exists on its parser. An action without an entry falls through to the full
argparse help, unchanged.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import re
import shutil
import textwrap

HELP_ALL = "--help-all"
_HELP_FLAGS = frozenset({"-h", "--help"})
_LINE_WIDTH = 100
# Most lines one flag's help may take in leaf help before it is cut.
_FLAG_LINES = 2
# Leaf help wraps flags only while it stays within this many lines.
_LEAF_LINES = 30


@dataclass(frozen=True)
class Leaf:
    summary: str
    flags: tuple[str, ...]
    example: str
    args: str = ""
    # One line naming the top-level keys of the --json document.
    json: str = ""


_COMMON_HOST_TARGET = ("--remote", "--project-dir", "--environment", "--json")

LEAVES: dict[str, dict[tuple[str, ...], Leaf]] = {
    "host": {
        ("stack", "up"): Leaf(
            "Deploy a per-slug stack from a committed stack template on a remote.",
            ("--remote", "--template", "--name", "--ref", "--port", "--plan", "--lifetime",
             "--ttl", "--owner", "--copy", "--environment", "--generate", "--request-id",
             "--confirm", "--wait", "--here", "--json"),
            "sb host stack up --remote my-remote --template sandbox.hosting.yml --name pr-123 --confirm --wait",
        ),
        ("stack", "down"): Leaf(
            "Stop and remove one recorded stack on a remote.",
            ("--remote", "--name", "--owner", "--force-owner", "--confirm", "--wait", "--here", "--json"),
            "sb host stack down --remote my-remote --name pr-123 --confirm --wait",
        ),
        ("stack", "list"): Leaf(
            "List the stacks recorded on a remote; runs from any directory.",
            ("--remote", "--name", "--query", "--owner", "--here", "--json"),
            "sb host stack list --remote my-remote --name pr-123 --json",
            json="{ok, remote, stacks[], targets[], unclassified[], invalid[], policy, remote_error?, "
                 "filters?}; each row adds urls, panel_url, compose_project, commands",
        ),
        ("stack", "ttl"): Leaf(
            "Change a recorded stack's lifetime or time limit.",
            ("--remote", "--name", "--lifetime", "--ttl", "--owner", "--force-owner",
             "--confirm", "--here", "--json"),
            "sb host stack ttl --remote my-remote --name pr-123 --ttl 7d --confirm",
        ),
        ("stack", "sweep"): Leaf(
            "Take down temporary stacks whose branch was merged.",
            ("--remote", "--checkout", "--confirm", "--here", "--json"),
            "sb host stack sweep --remote my-remote --checkout . --confirm",
        ),
        ("stack", "reap"): Leaf(
            "Remove temporary stacks past their time limit.",
            ("--remote", "--plan", "--confirm", "--here", "--json"),
            "sb host stack reap --remote my-remote --plan",
        ),
        ("stack", "limits"): Leaf(
            "Show or set a remote's stack admission limits.",
            ("--remote", "--per-owner", "--total", "--min-free-gb", "--confirm", "--here",
             "--json"),
            "sb host stack limits --remote my-remote --json",
        ),
        ("follow", "kick"): Leaf(
            "Look for new commits now instead of at the next 5-minute poll, build them, and wait.",
            ("--remote", "--name", "--wait", "--max-wait", "--here", "--json"),
            "sb host follow kick --remote my-remote --name dev --wait",
            json="{ok, stack, result, heads, seconds, reason?, error?, log_tail?, log_cmd?, wait_cmd?, next_cmd?}; "
                 "result: applied, unchanged, failed (exit 1), still_running (exit 75: run wait_cmd)",
        ),
        ("exec",): Leaf(
            "Run one command in a deployed hosted service (argv after --).",
            ("--remote", "--name", "--target", "--service", "--project-dir", "--environment",
             "--timeout", "--no-stdin", "--stdin-wait", "--json"),
            "sb host exec -n --remote my-remote --name pr-123 --service wordpress -- wp plugin list",
            args="-- ARGV...",
        ),
        ("destroy",): Leaf(
            "Destroy a hosted target: routes, services and its record.",
            ("--remote", "--target", "--project-dir", "--environment", "--clear-fenced",
             "--confirm", "--json"),
            "sb host destroy --remote my-remote --target my-site-production --confirm",
        ),
        ("apply",): Leaf(
            "Apply a manifest environment to its remote.",
            ("--remote", "--project-dir", "--environment", "--local-images", "--lock-wait",
             "--purge-edge-cache", "--allow-zone-ssl-change", "--allow-record-overwrite",
             "--request-id", "--confirm", "--wait", "--here", "--json"),
            "sb host apply --project-dir . --environment production --remote my-remote --confirm --wait",
        ),
        ("plan",): Leaf(
            "Show what host apply would change, without changing anything.",
            ("--remote", "--name", "--project-dir", "--environment", "--json"),
            "sb host plan --project-dir . --environment production --remote my-remote",
        ),
        ("validate",): Leaf(
            "Validate sandbox.hosting.yml for one or every environment.",
            ("--project-dir", "--environment", "--all", "--json"),
            "sb host validate --project-dir . --all",
        ),
        ("status",): Leaf(
            "Show a hosted target's recorded and observed status.",
            ("--remote", "--name", "--target", "--project-dir", "--environment", "--all",
             "--query", "--json"),
            "sb host status --remote my-remote --name pr-123 --json",
        ),
        ("diagnose",): Leaf(
            "Read-only diagnosis of a hosted target.",
            ("--remote", "--name", "--target", "--project-dir", "--environment",
             "--initializer", "--json"),
            "sb host diagnose --remote my-remote --name pr-123 --json",
        ),
        ("logs",): Leaf(
            "Read recent hosted-service logs.",
            ("--remote", "--name", "--target", "--project-dir", "--environment", "--service",
             "--lines", "--apply-log", "--json"),
            "sb host logs --remote my-remote --name pr-123 --lines 200",
        ),
        ("login-url",): Leaf(
            "Issue a one-time (or opt-in --permanent) login URL for a hosted site.",
            ("--remote", "--project-dir", "--environment", "--service", "--email",
             "--save-email", "--ttl-seconds", "--permanent", "--uses", "--list",
             "--revoke", "--here", "--json"),
            "sb host login-url --project-dir . --environment production --remote my-remote",
        ),
        ("heal",): Leaf(
            "Restart hosted services that exhausted their restart retries.",
            ("--remote", "--target", "--project", "--environment", "--confirm", "--json"),
            "sb host heal --remote my-remote --target my-site-production --confirm",
        ),
        ("secrets",): Leaf(
            "Set or generate declared hosting secrets.",
            ("--project-dir", "--environment", "--set", "--generate", "--json"),
            "sb host secrets --project-dir . --environment production --generate",
        ),
        ("share", "create"): Leaf(
            "Create a share link for a private hosted site.",
            ("--remote", "--stack", "--path", "--entry", "--ttl", "--uses", "--here",
             "--json"),
            "sb host share create --remote my-remote --stack pr-123",
        ),
        ("share", "list"): Leaf(
            "List live share links.",
            ("--remote", "--stack", "--entry", "--here", "--json"),
            "sb host share list --remote my-remote --stack pr-123",
        ),
        ("share", "revoke"): Leaf(
            "Revoke one share link, or all of them.",
            ("--remote", "--stack", "--entry", "--here", "--json"),
            "sb host share revoke l-0123456789ab --remote my-remote --stack pr-123",
            args="ID|all",
        ),
        ("classify",): Leaf(
            "Record a hosted target's lifetime class.",
            ("--remote", "--target", "--lifetime", "--ttl", "--unclassify", "--force-owner",
             "--confirm", "--json"),
            "sb host classify --remote my-remote --target my-site-production --lifetime hosted",
        ),
    },
    "remote": {
        ("list",): Leaf(
            "List registered remotes.",
            ("--project-dir", "--json"),
            "sb remote list --json",
            json="{ok, error, remotes[{name, provider, provisioned, reachable, reachability, "
                 "ssh_configured, storage_floor_gb}]}",
        ),
        ("ssh",): Leaf(
            "Run one exact operator command on a remote over SSH.",
            ("--command", "--reason", "--confirm", "--json"),
            "sb remote ssh my-remote --command 'df -h' --reason 'check disk' --confirm",
            args="NAME",
        ),
        ("readiness",): Leaf(
            "Show a remote's read-only readiness rows.",
            ("--project-dir", "--json"),
            "sb remote readiness my-remote --json",
            args="NAME",
        ),
        ("service", "status"): Leaf(
            "Show the remote control-plane service and runtime revision.",
            ("--json",),
            "sb remote service status my-remote --json",
            args="NAME",
        ),
        ("service", "migrate"): Leaf(
            "Install this checkout's runtime on a remote.",
            ("--plan", "--confirm", "--break-pin", "--ignore-job", "--upload-timeout", "--json"),
            "sb remote service migrate my-remote --confirm --json",
            args="NAME",
        ),
        ("set-storage-floor",): Leaf(
            "Set the free space remote test and job work must leave.",
            ("--storage-floor-gb", "--json"),
            "sb remote set-storage-floor my-remote --gb 30",
            args="NAME",
        ),
        ("set-panel",): Leaf(
            "Record where the server's web panel answers, so `host stack list` can give panel_url.",
            ("--json",),
            "sb remote set-panel my-remote http://my-server.my-tailnet.ts.net:8780",
            args="NAME URL",
        ),
        ("edge",): Leaf(
            "Inspect or remove Sandbox nginx routes on a remote.",
            ("--remove-route", "--confirm", "--json"),
            "sb remote edge my-remote --json",
            args="NAME",
        ),
    },
    "resources": {
        ("status",): Leaf(
            "Show storage capacity and attribution for this host or a remote.",
            ("--remote", "--fast", "--refresh", "--deep", "--detach", "--request-id",
             "--json"),
            "sb resources status --remote my-remote --fast --json",
        ),
        ("plan",): Leaf(
            "Plan a tiered cleanup without deleting anything.",
            ("--remote", "--tier", "--scope", "--budget", "--node-store-family", "--json"),
            "sb resources plan --remote my-remote --tier safe --json",
        ),
        ("cleanup",): Leaf(
            "Apply a tiered cleanup (dry-run first).",
            ("--remote", "--tier", "--scope", "--plan-id", "--node-store-family",
             "--dry-run", "--confirm", "--json"),
            "sb resources cleanup --remote my-remote --tier safe --dry-run",
        ),
        ("routine",): Leaf(
            "Show, enable or disable the remote cleanup timer.",
            ("--remote", "--status", "--enable", "--disable", "--confirm", "--cadence",
             "--timeout", "--exclude", "--routine-preview", "--routine-apply-preview",
             "--select-file", "--json"),
            "sb resources routine --remote my-remote --status --json",
        ),
        ("pin",): Leaf(
            "Keep one item out of every cleanup pass.",
            ("--local", "--json"),
            "sb resources pin build_cache",
            args="NAME",
        ),
    },
    "workspace": {
        ("list",): Leaf(
            "List workspaces locally or on a remote.",
            ("--project-dir", "--local", "--remote", "--limit", "--active-only",
             "--measure-sizes", "--json"),
            "sb workspace list --remote my-remote --json",
            json="{ok, code, workspaces[{workspace_id, workspace_label, state, lifecycle, ...}], "
                 "counts, generation, index, on_disk}",
        ),
        ("status",): Leaf(
            "Show one workspace's status.",
            ("--project-dir", "--local", "--remote", "--workspace", "--json"),
            "sb workspace status --remote my-remote --workspace default --json",
        ),
        ("release",): Leaf(
            "Mark a checkout released so the next reap reclaims it.",
            ("--project-dir", "--local", "--remote", "--json"),
            "sb workspace release my-app-workspace-8fd1 --remote my-remote",
            args="NAME",
        ),
        ("ttl",): Leaf(
            "Set a workspace's retention.",
            ("--project-dir", "--local", "--remote", "--ttl", "--json"),
            "sb workspace ttl my-workspace --ttl 14d --remote my-remote",
            args="NAME",
        ),
        ("reap",): Leaf(
            "Reclaim released and expired workspaces.",
            ("--local", "--remote", "--dry-run", "--tier", "--exclude", "--budget", "--json"),
            "sb workspace reap --remote my-remote --dry-run --json",
        ),
    },
    "instance": {
        ("list",): Leaf(
            "List sandbox instances.",
            ("--project-dir", "--json"),
            "sb instance list --json",
            json="{ok, instances[{name, project, label, running, url, admin_url, domain, server, "
                 "wordpress_port, mailpit_port}]}",
        ),
        ("delete",): Leaf(
            "Permanently delete one instance.",
            ("--yes", "--dry-run", "--local", "--remote", "--creation-context-json",
             "--expected-incarnation", "--json"),
            "sb instance delete my-instance --dry-run --json",
            args="NAME",
        ),
        ("suspend",): Leaf(
            "Stop one instance, keeping its data.",
            ("--local",),
            "sb instance suspend my-instance",
            args="NAME",
        ),
        ("resume",): Leaf(
            "Start a suspended instance.",
            ("--local",),
            "sb instance resume my-instance",
            args="NAME",
        ),
    },
    "hermes": {
        ("status",): Leaf(
            "Show Hermes Agent status on a remote.",
            ("--remote", "--json"),
            "sb hermes status --remote my-remote --json",
        ),
        ("doctor",): Leaf(
            "Diagnose a Hermes Agent install.",
            ("--remote", "--json"),
            "sb hermes doctor --remote my-remote",
        ),
    },
    "feedback": {
        ("submit",): Leaf(
            "File one feedback record.",
            ("--summary", "--details", "--category", "--severity", "--source",
             "--project-dir", "--remote", "--reference", "--json"),
            "sb feedback submit --summary 'host stack down hangs' --category bug",
        ),
        ("list",): Leaf(
            "List feedback records.",
            ("--status", "--category", "--severity", "--project", "--since", "--until",
             "--limit", "--cursor", "--json"),
            "sb feedback list --limit 20 --json",
        ),
        ("show",): Leaf(
            "Show one feedback record.",
            ("--feedback-id", "--json"),
            "sb feedback show 1a2b3c4d",
            args="ID",
        ),
        ("counts",): Leaf(
            "Count feedback records by status and category.",
            ("--project", "--since", "--until", "--json"),
            "sb feedback counts --json",
        ),
        ("digest",): Leaf(
            "Cluster feedback records by error code/theme and command.",
            ("--since", "--remote", "--category", "--severity", "--status",
             "--limit", "--json"),
            "sb feedback digest --since 14d --json",
        ),
    },
    # job-start takes no action word, so its one leaf has an empty path.
    "job-start": {
        (): Leaf(
            "Start a detached durable job; a --remote job uploads --project-dir, a git checkout. "
            "A container COMMAND starts with docker run --label "
            "sandbox.job.cleanup=$SANDBOX_DURABLE_JOB_ID is removed when the job ends.",
            ("--remote", "--local", "--project-dir", "--workspace", "--cwd-relative", "--timeout",
             "--stall-seconds", "--profile", "--output-profile", "--request-id", "--wait",
             "--wait-timeout", "--json"),
            "sb job-start --remote my-remote --timeout 1800 --json -- npm test",
            args="-- COMMAND [ARG ...]",
            json="{ok, job_id, request_id, deadline, resume_cmd, background_wait_cmd?}; "
                 "run resume_cmd to wait for the job (exit 75: still running, run it again)",
        ),
    },
    "run": {
        (): Leaf(
            "Run commands in throwaway containers on a remote with the current files, and wait for a short result.",
            ("--remote", "--php", "--node", "--image", "--step", "--install", "--with", "--get", "--timeout",
             "--max-wait", "--wait", "--log", "--stop", "--list", "--json"),
            "sb run --remote my-remote --php 8.3 --install -- vendor/bin/phpunit",
            args="-- COMMAND [ARG ...]",
            json="{ok, id, result, exit_code, steps[], notes[], folder, files[], wait_cmd?}; "
                 "exit 75: acceptance pending or still running, run wait_cmd",
        ),
    },
    "ci": {
        ("run",): Leaf(
            "Run a GitHub Actions workflow locally, or as durable jobs with --remote.",
            ("--remote", "--local", "--project-dir", "--workspace", "--job", "--matrix-filter",
             "--runtime", "--as-runner", "--timeout", "--concurrency", "--list-secrets",
             "--dry-run", "--json"),
            "sb ci run .github/workflows/ci.yml --remote my-remote --timeout 1200 --json",
            args="WORKFLOW",
            json="with --remote: {ok, parent_job_id, children[], resume_cmd, background_wait_cmd}; "
                 "run resume_cmd to wait for every child",
        ),
    },
    "delivery": {
        ("inspect",): Leaf(
            "Inspect a delivery record.",
            ("--project-dir", "--remote", "--name", "--target", "--environment", "--json"),
            "sb delivery inspect --project-dir . --environment production --json",
        ),
    },
    "recovery": {
        ("list",): Leaf(
            "List recovery artifacts.",
            ("--project-dir", "--remote", "--profile", "--json"),
            "sb recovery list --project-dir . --json",
        ),
        ("status",): Leaf(
            "Show a recovery request's status.",
            ("--project-dir", "--remote", "--request-id", "--json"),
            "sb recovery status --project-dir . --request-id req-1 --json",
        ),
        ("profiles",): Leaf(
            "List declared recovery profiles.",
            ("--project-dir", "--json"),
            "sb recovery profiles --project-dir . --json",
        ),
    },
}


def _head(argv: list[str]) -> list[str]:
    return argv[:argv.index("--")] if "--" in argv else list(argv)


def expand_help_all(argv: list[str]) -> list[str]:
    """Turn ``--help-all`` (before ``--``) into argparse's own ``--help``."""
    out, passthrough = [], False
    for value in argv:
        if value == "--":
            passthrough = True
        out.append("--help" if not passthrough and value == HELP_ALL else value)
    return out


def _lookup(parser: argparse.ArgumentParser, token: str):
    """Return the option action ``token`` names, mirroring argparse matching."""
    name = token.split("=", 1)[0]
    table = parser._option_string_actions
    if name in table:
        return table[name], "=" in token
    if token.startswith("--"):
        matches = {table[o] for o in table if o.startswith(name)} if parser.allow_abbrev else set()
        if len(matches) == 1:
            return matches.pop(), "=" in token
        return None, False
    if len(token) > 2 and token[:2] in table:
        return table[token[:2]], True
    return None, False


def _looks_like_option(token: str) -> bool:
    return token.startswith("-") and token != "-" and not re.fullmatch(r"-\d+(\.\d+)?", token)


def _positionals(parser: argparse.ArgumentParser, tokens: list[str]) -> list[tuple[int, str]]:
    """(index, token) for each positional in ``tokens``, option values skipped."""
    found, index = [], 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not _looks_like_option(token):
            found.append((index - 1, token))
            continue
        action, inline = _lookup(parser, token)
        if action is None or inline or action.nargs == 0:
            continue
        if action.nargs in (None, "?") or isinstance(action.nargs, int):
            wanted = 1 if action.nargs in (None, "?") else action.nargs
            while wanted and index < len(tokens) and not _looks_like_option(tokens[index]):
                index += 1
                wanted -= 1
        else:
            while index < len(tokens) and not _looks_like_option(tokens[index]):
                index += 1
    return found


def _subparsers(parser: argparse.ArgumentParser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _clause(help_text: str, path: tuple[str, ...]) -> str:
    """Pick the part of a shared flag's help that is about this leaf.

    Shared flags carry per-action clauses such as ``host stack up/down: the
    stack slug; host exec/logs: a recorded stack``. Keep the clause whose
    scope names this leaf's most specific word, plus the unscoped clauses
    that follow it (``remote ssh: the command; it also needs --confirm``),
    else the whole text.
    """
    pieces = re.split(r"(;\s+|\.\s+(?=[a-z`-][^:()]{0,119}:\s))", help_text)
    clauses = []  # (text, separator before it)
    for index in range(0, len(pieces), 2):
        part = pieces[index].strip()
        if part:
            clauses.append((part, pieces[index - 1] if index else ""))
    scoped = []  # [scope words, text]; unscoped clauses after a scope join it
    for part, separator in clauses:
        scope, sep, rest = part.partition(":")
        if sep and len(scope) < 120 and "(" not in scope and rest.strip():
            scoped.append([set(re.split(r"[\s/|,`]+", scope)), rest.strip()])
        elif scoped:
            scoped[-1][1] += separator.rstrip() + " " + part
    for word in reversed(path):
        for scope_words, rest in scoped:
            if word in scope_words:
                return rest
    if len(clauses) == 1 and len(scoped) == 1:
        return scoped[0][1]
    return help_text


def _flag_text(parser, action, words) -> tuple[str, str]:
    """Return ``(prefix, help text)`` for one flag of a leaf."""
    invocation = ", ".join(action.option_strings)
    if action.nargs != 0:
        formatter = parser._get_formatter()
        metavar = formatter._format_args(action, action.dest.upper())
        if action.choices and not action.help and len(invocation + metavar) > 28:
            metavar = action.metavar or action.dest.upper()  # the text lists the choices
        invocation += " " + metavar
    text = " ".join((action.help or "").split())
    if text:
        try:
            text = text % {"default": action.default, "prog": parser.prog}
        except (KeyError, TypeError, ValueError):
            pass
        text = _clause(text, words[1:])
    elif action.choices:
        text = "one of " + ", ".join(str(choice) for choice in action.choices)
    prefix = f"  {invocation:<28} "
    if len(prefix) > _LINE_WIDTH // 2:  # e.g. a long choices metavar
        prefix = f"  {invocation}\n" + " " * 31
    return prefix, text


def _fit(prefix: str, text: str, width: int, max_lines: int) -> list[str]:
    """Wrap ``text`` after ``prefix`` onto at most ``max_lines`` lines.

    Text that does not fit is cut after its last whole clause that does,
    so a contract such as ``required for every ... (including read-only
    commands)`` is not cut mid-sentence; only a first clause too long for
    the space is cut, at a word boundary.
    """
    head, _, prefix = prefix.rpartition("\n")
    indent = " " * len(prefix)
    room = max(width - len(indent), 20)

    def wrap(body: str) -> list[str]:
        return textwrap.wrap(body, room, break_long_words=False, break_on_hyphens=False)

    lines = wrap(text)
    if len(lines) > max_lines:
        cuts = [m.start() for m in re.finditer(r"[;.](?=\s)", text)]
        fitting = [cut for cut in cuts if len(wrap(text[:cut + 1] + " ...")) <= max_lines]
        if fitting:
            lines = wrap(text[:fitting[-1] + 1] + " ...")
        else:
            lines = lines[:max_lines]
            last = lines[-1]
            while len(last) + 3 > room and " " in last:
                last = last.rsplit(" ", 1)[0]
            lines[-1] = last.rstrip(" ;,.") + "..."
    lines = [prefix + (lines[0] if lines else ""), *(indent + line for line in lines[1:])]
    return ([head] if head else []) + [line.rstrip() for line in lines]


def _flag_blocks(parser, actions, words, budget: int) -> list[list[str]]:
    """Render each flag on up to ``_FLAG_LINES`` lines within ``budget`` lines.

    Over budget, the wrapped flag that loses the least text goes back to
    one line, until the leaf fits.
    """
    width = min(shutil.get_terminal_size((_LINE_WIDTH, 24)).columns, _LINE_WIDTH)
    texts = [_flag_text(parser, action, words) for action in actions]
    blocks = [_fit(prefix, text, width, _FLAG_LINES) for prefix, text in texts]
    while sum(map(len, blocks)) > budget:
        candidates = []
        for index, (prefix, text) in enumerate(texts):
            short = _fit(prefix, text, width, 1)
            if len(short) < len(blocks[index]):
                kept = sum(len(line.strip()) for line in short)
                candidates.append((len(text) - kept, index, short))
        if not candidates:
            break
        # Least text lost first; on a tie, fold the later flag.
        _, index, short = min(candidates, key=lambda item: (item[0], -item[1]))
        blocks[index] = short
    return blocks


def render(command: str, subparser: argparse.ArgumentParser, path: tuple[str, ...],
           leaf: Leaf) -> str:
    lines = [f"usage: sb {' '.join((command, *path))} [options]"
             + (f" {leaf.args}" if leaf.args else ""),
             leaf.summary, "", "options:"]
    words = (command, *path)
    tail = ["", "example:", f"  {leaf.example}"]
    if leaf.json:
        tail += ["", "json:", *textwrap.wrap(leaf.json, _LINE_WIDTH - 2, initial_indent="  ",
                                             subsequent_indent="    ")]
    tail += ["", f"Pass --help-all to see all {command} options."]
    actions = [subparser._option_string_actions[flag] for flag in leaf.flags]
    for block in _flag_blocks(subparser, actions, words,
                              _LEAF_LINES - len(lines) - len(tail)):
        lines += block
    return "\n".join(lines + tail) + "\n"


def _render_group(command: str, action: str, leaves) -> str:
    lines = [f"usage: sb {command} {action} {{{','.join(sub for sub, _ in leaves)}}} [options]",
             "", f"{action} actions with leaf help:"]
    for sub, leaf in leaves:
        lines.append(f"  {sub:<12} {leaf.summary}")
    lines += ["", f"Run sb {command} {action} <action> --help for its flags.",
              f"Pass --help-all to see all {command} options."]
    return "\n".join(lines) + "\n"


def leaf_help(parser: argparse.ArgumentParser, argv: list[str]) -> str | None:
    """Return concise help for ``argv`` or ``None`` to keep argparse's help.

    Only ``-h``/``--help`` after the command and before ``--`` count, and
    ``--help-all`` always means the full flat help.
    """
    head = _head(argv)
    if HELP_ALL in head:
        return None
    sub = _subparsers(parser)
    if sub is None:
        return None
    top = _positionals(parser, head)
    if not top or top[0][1] not in LEAVES or top[0][1] not in sub.choices:
        return None
    start, command = top[0]
    after = head[start + 1:]
    if not any(token in _HELP_FLAGS for token in after):
        return None
    subparser = sub.choices[command]
    found = [token for _, token in _positionals(subparser, after)]
    table = LEAVES[command]
    if () in table:
        return render(command, subparser, (), table[()])
    if not found:
        return None
    action = found[0]
    if len(found) > 1 and (action, found[1]) in table:
        path = (action, found[1])
        return render(command, subparser, path, table[path])
    if (action,) in table:
        return render(command, subparser, (action,), table[(action,)])
    group = [(key[1], leaf) for key, leaf in table.items() if len(key) == 2 and key[0] == action]
    if group:
        return _render_group(command, action, group)
    return None
