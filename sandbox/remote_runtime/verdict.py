"""The single compatibility rule (spec 061 FR-002, FR-003, FR-008)."""
from __future__ import annotations

import functools
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from sandbox.remote_runtime.protocol import ControlProtocol, local_protocol

COMPATIBLE = "compatible"
PROTOCOL_NEWER = "protocol_newer"
PROTOCOL_TOO_OLD = "protocol_too_old"
EXACT_ONLY = "exact_only"
UNKNOWN = "unknown"
STATES = (COMPATIBLE, PROTOCOL_NEWER, PROTOCOL_TOO_OLD, EXACT_ONLY, UNKNOWN)

STRICT_ENVIRONMENT = "SANDBOX_STRICT_RUNTIME"


def strict_requested(flag: bool | None = None, environ=None) -> bool:
    """Strict mode from the ``--strict-runtime`` flag or ``SANDBOX_STRICT_RUNTIME=1``."""
    if flag:
        return True
    environ = os.environ if environ is None else environ
    return environ.get(STRICT_ENVIRONMENT, "").strip() == "1"


@dataclass(frozen=True)
class Verdict:
    state: str
    ok: bool
    reason: str
    local_revision: str | None
    installed_revision: str | None
    local_protocol: ControlProtocol | None
    installed_protocol: ControlProtocol | None
    strict: bool = False
    extra: dict = field(default_factory=dict)

    def as_mapping(self) -> dict:
        return {
            "state": self.state, "ok": self.ok, "reason": self.reason,
            "strict": self.strict,
            "local": {"revision": self.local_revision,
                      "protocol": self.local_protocol.as_mapping()
                      if self.local_protocol else None},
            "installed": {"revision": self.installed_revision,
                          "protocol": self.installed_protocol.as_mapping()
                          if self.installed_protocol else None},
        }


def compatibility(*, local_revision: str | None, installed_revision: str | None,
                  installed_protocol: ControlProtocol | None,
                  determinate: bool = True, strict: bool = False,
                  local: ControlProtocol | None = None) -> Verdict:
    """Decide whether this controller may operate the installed runtime.

    ``determinate`` is False when the installed state cannot be established
    (probe failure, indeterminate rollback); the verdict is then ``unknown``.
    Strict mode additionally requires the exact installed revision.
    """
    local = local or local_protocol()

    def make(state, ok, reason):
        return Verdict(state, ok, reason, local_revision, installed_revision,
                       local, installed_protocol, strict)

    if not determinate or not installed_revision or not local_revision:
        return make(UNKNOWN, False, "installed_runtime_state_unknown")
    same_revision = installed_revision == local_revision
    if installed_protocol is None:
        if same_revision:
            return make(EXACT_ONLY, True, "undeclared_runtime_same_revision")
        return make(EXACT_ONLY, False, "undeclared_runtime_requires_exact_revision")
    if local.spoken > installed_protocol.spoken:
        state, ok, reason = PROTOCOL_NEWER, False, "controller_protocol_newer_than_runtime"
    elif local.spoken < installed_protocol.oldest_served:
        state, ok, reason = PROTOCOL_TOO_OLD, False, "controller_protocol_older_than_runtime_serves"
    else:
        state, ok, reason = COMPATIBLE, True, "protocol_served"
    if strict and ok and not same_revision:
        return make(state, False, "strict_requires_exact_revision")
    return make(state, ok, reason)


@functools.lru_cache(maxsize=None)
def required_protocol(verb: str) -> int | None:
    """The oldest runtime protocol that serves ``verb``'s payloads, or None.

    Read from this checkout's ``control_shapes.json`` (``verbs.<verb>.since``,
    kept by ``python -m sandbox.remote_runtime.shapes --write``). A missing,
    stale or malformed record gives None, and the global rule applies.
    """
    try:
        manifest = json.loads(Path(__file__).with_name("control_shapes.json")
                              .read_text(encoding="utf-8"))
        local = local_protocol()
        if manifest.get("spoken") != local.spoken:
            return None
        since = manifest["verbs"][verb]["since"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if type(since) is not int or not 1 <= since <= local.spoken:
        return None
    return since


def _installed_protocol(verdict: dict) -> ControlProtocol | None:
    installed = verdict.get("installed")
    value = installed.get("protocol") if isinstance(installed, dict) else None
    if not isinstance(value, dict):
        return None
    try:
        return ControlProtocol(value.get("spoken"), value.get("oldest_served"))
    except ValueError:
        return None


def serves_verb(verdict: dict, verb: str) -> bool:
    """A ``protocol_newer`` runtime still serves ``verb`` (decision 0014).

    True only when strict mode is off, the installed runtime speaks at least
    the protocol at which ``verb``'s payloads last changed, and it still
    serves this controller's protocol.
    """
    required = required_protocol(verb)
    installed = _installed_protocol(verdict)
    local = local_protocol()
    return (verdict.get("state") == PROTOCOL_NEWER and verdict.get("strict") is False
            and required is not None and installed is not None
            and required <= installed.spoken < local.spoken
            and local.spoken >= installed.oldest_served)


def admitted(status, verb: str | None = None) -> tuple[bool, str]:
    """Read the verdict a ``remote service status`` envelope already carries.

    Returns ``(ok, state)`` with ``state`` always one of :data:`STATES`. The
    envelope is remote-derived input, so only the finite ``state``, the
    boolean ``ok`` and, for ``verb``, the validated installed protocol are
    trusted. With ``verb``, a ``protocol_newer`` runtime that still serves that
    verb's payloads is admitted (:func:`serves_verb`). An envelope without a
    verdict (an older controller module or a test double) falls back to the
    exact rule.
    """
    if not isinstance(status, dict):
        return False, UNKNOWN
    verdict = status.get("compatibility")
    if isinstance(verdict, dict):
        state = verdict.get("state")
        if state in STATES and isinstance(verdict.get("ok"), bool):
            if not verdict["ok"] and verb is not None and serves_verb(verdict, verb):
                return True, state
            return verdict["ok"] and state != UNKNOWN, state
        return False, UNKNOWN
    revision_state = status.get("runtime_revision_state")
    if revision_state == "match":
        return True, EXACT_ONLY
    if revision_state == "mismatch":
        return False, EXACT_ONLY
    return False, UNKNOWN


def explicitly_refused(status) -> bool:
    """True when the envelope carries a verdict that refuses the effect.

    Callers that also accept ``runtime_revision_state == "match"`` must check
    this first: a strict refusal (``strict_pin_unverifiable``, a broken pin)
    leaves the revisions matching, and only the verdict says no. An
    indeterminate (``unknown``) non-strict verdict is not an explicit refusal;
    those callers keep their own handling of unknown state.
    """
    if not isinstance(status, dict):
        return False
    verdict = status.get("compatibility")
    if not isinstance(verdict, dict) or verdict.get("ok") is not False:
        return False
    return verdict.get("strict") is True or verdict.get("state") != UNKNOWN
