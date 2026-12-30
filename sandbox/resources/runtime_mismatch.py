"""One refusal text for a remote runtime this controller cannot use.

Says which side is older, both revisions and protocols, and the one command to
run. Built from finite states, integers and hex values only, so no remote text
reaches the caller.
"""
from __future__ import annotations

import re


def _hex(value, length: int = 12) -> str | None:
    return (value[:length] if isinstance(value, str)
            and re.fullmatch(r"[0-9a-f]{7,64}", value) else None)


def _spoken(status, side: str) -> int | None:
    protocols = status.get("control_protocol") if isinstance(status, dict) else None
    declared = protocols.get(side) if isinstance(protocols, dict) else None
    value = declared.get("spoken") if isinstance(declared, dict) else None
    return value if type(value) is int and value > 0 else None


def _side(revision, protocol, source=None) -> str:
    parts = [f"runtime {_hex(revision) or 'unknown'}",
             f"control protocol {protocol if protocol is not None else 'not reported'}"]
    if source:
        parts.append(f"source commit {source[:12]}")
    return ", ".join(parts)


def mismatch_message(status, remote=None, *, state: str | None = None,
                     installed=None, controller=None) -> str:
    """The refusal for ``status``, a ``remote service status`` envelope or None.

    ``installed`` and ``controller`` are the known revisions, for a status that
    could not be read or does not name them.
    """
    from sandbox.remote_runtime.protocol import local_protocol
    from sandbox.remote_runtime.refusal import (
        migrate_plan_remedy, remote_name_or_none, status_remedy,
    )
    from sandbox.remote_runtime.verdict import (
        COMPATIBLE, EXACT_ONLY, PROTOCOL_NEWER, PROTOCOL_TOO_OLD, UNKNOWN, admitted,
    )

    observed = status if isinstance(status, dict) else {}
    state = state or admitted(status)[1]
    name = remote_name_or_none(remote)
    shown = name or "<remote>"
    source = _hex(observed.get("installed_source_revision"), 40)
    verdict = observed.get("compatibility")
    strict = isinstance(verdict, dict) and verdict.get("strict") is True
    inspect = status_remedy(name) if name else f"./sb remote service status {shown}"
    plan = (migrate_plan_remedy(name) if name
            else f"./sb remote service migrate {shown} --plan")
    sides = ("the remote runs "
             + _side(observed.get("installed_runtime_revision") or installed,
                     _spoken(status, "installed"), source)
             + "; this controller is "
             + _side(observed.get("local_runtime_revision") or controller,
                     _spoken(status, "local") or local_protocol().spoken))
    checkout = f"a Sandbox checkout at {source}" if source else "a checkout at the installed revision"
    # The command comes before the detail: some envelopes keep only 240 characters.
    migrate = (f"Run `{plan}` (changes nothing)",
               "Migrating replaces the runtime for every controller of this remote; to leave it "
               f"as it is, use {checkout}")
    if strict and state != UNKNOWN:
        text, action = "strict runtime mode needs the exact revision", migrate
    elif state == PROTOCOL_NEWER:
        text, action = "the remote runtime is older than this controller", migrate
    elif state == PROTOCOL_TOO_OLD:
        # Migrating would put the older runtime on the remote.
        text = "this controller is older than the remote runtime serves"
        action = (f"Update this Sandbox checkout, or use {checkout}, then check it with `{inspect}`", None)
    elif state == EXACT_ONLY:
        text, action = ("the remote runtime declares no control protocol, so only its exact "
                        "revision is accepted"), migrate
    elif state == COMPATIBLE:
        text = "the remote runtime serves this controller, but its revision changed during the command"
        action = (f"Run the command again; if it repeats, run `{inspect}`", None)
    else:
        text, action = "the remote runtime's state could not be read", (f"Run `{inspect}`", None)
    command, note = action
    return (f"{text} (compatibility: {state}). {command}. "
            f"{sides[0].upper()}{sides[1:]}." + (f" {note}." if note else ""))
