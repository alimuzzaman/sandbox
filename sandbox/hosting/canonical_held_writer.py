"""Process-local held writer proof for trusted supervisor composition.

There is no installed/public factory. A descriptor, credential receipt, context
frame or caller mapping cannot issue this proof. Credential admission remains
086-owned; this proof asserts only the currently held canonical writer fence.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
import re
import threading
import time

from .baselines import BaselineError
from .baselines.gate import BaselineGate
from .baselines.release import VerifiedWorkerRelease
from .baselines.operations import OwnerJobOperation
from .baselines.models import OwnerWriterRequest
from .owner_authority import InstalledOwnerAuthority
from sandbox.hosting.endpoints.authority import CanonicalTarget, TargetOwnership


def _refuse():
    raise BaselineError('host_writer_unavailable', 'current supervisor writer authority is unavailable')


def _current_authority(authority):
    if type(authority) is InstalledOwnerAuthority:
        return authority.require_current(effects=True)
    if type(authority) is VerifiedWorkerRelease:
        import json
        authority.require(effects=True)
        return json.loads(authority._binding_bytes)
    _refuse()


@dataclass(frozen=True)
class HeldWriterBinding:
    installation_id: str
    installation_incarnation: str
    runtime_revision: str
    policy_digest: str
    canonical_target_key: str
    target_incarnation: str
    request_id: str
    operation_id: str
    intent_digest: str

    def __post_init__(self):
        for field, size in (('installation_id', 32), ('installation_incarnation', 32),
                            ('runtime_revision', 24), ('policy_digest', 64),
                            ('canonical_target_key', 64), ('intent_digest', 64)):
            value = getattr(self, field)
            if type(value) is not str or re.fullmatch(r'[0-9a-f]{%d}' % size, value) is None:
                _refuse()
        if (type(self.target_incarnation) is not str
                or re.fullmatch(r'i-[0-9a-f]{32}', self.target_incarnation) is None):
            _refuse()
        for value, limit in ((self.request_id, 64), (self.operation_id, 128)):
            if type(value) is not str or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,%d}' % (limit - 1), value) is None:
                _refuse()


class HeldWriterProof:
    __slots__ = ()

    def __new__(cls):
        raise TypeError('held writer proofs are supervisor-issued')

    def __repr__(self):
        return '<private held writer proof>'

    def __reduce__(self):
        raise TypeError('held writer proofs cannot cross process boundaries')


_PROOFS = {}
_PROOFS_LOCK = threading.RLock()


def require_held_writer(proof: HeldWriterProof, *, expected: HeldWriterBinding) -> None:
    """086 calls before consumption/effects, inside the supervisor hold scope.

    expected is comparison data from genuine committed intent, never authority.
    Current credential grants/deadline/cancellation need independent 086 checks.
    """
    if type(proof) is not HeldWriterProof or type(expected) is not HeldWriterBinding:
        _refuse()
    with _PROOFS_LOCK:
        issuer = _PROOFS.get(proof)
    if issuer is None:
        _refuse()
    issuer._require(proof, expected)


class WriterSupervisor:
    """Only the installed actor adapter may compose an instance.

    A hold does not admit work or finish/release an operation. It scopes a
    concrete proof to one callback lifetime while original writer ownership
    remains held. Source staging separately requires SourceAuthority.
    """
    def __init__(self):
        raise TypeError('use installed supervisor composition')

    def _require_current(self, binding):
        self._operation.require()
        if os.getpid() != self._pid or time.monotonic() >= self._deadline:
            _refuse()
        current = _current_authority(self._authority)
        if ((binding.installation_id, binding.installation_incarnation, binding.runtime_revision,
             binding.policy_digest) != (current['installation_id'], current['incarnation'],
                                       current['runtime_revision'], current['policy_digest'])
                or binding.canonical_target_key != self._ownership.target.key
                or binding.target_incarnation != self._gate.repository.incarnation
                or binding.request_id != self._ownership.request_id):
            _refuse()
        self._ownership.require()
        self._gate.require_quiesced(self._token)
        with self._gate._mutex:
            active = self._gate._require_token(self._token)['active']
            if (active['id'] != binding.request_id
                    or active['kind'] != self._operation.request.action):
                _refuse()
        if time.monotonic() >= self._deadline:
            _refuse()

    def _require(self, proof, expected):
        # Reject cross-thread use before acquiring the callback's lifetime lock.
        # A consumer cannot deadlock its issuer by handing proof to a worker.
        current = self._current
        if self._pid != os.getpid() or current is None or current[2] != threading.get_ident():
            _refuse()
        with self._mutex:
            if (self._current is None or self._current != (proof, expected, threading.get_ident())
                    or self._binding != expected):
                _refuse()
            self._require_current(expected)

    @contextmanager
    def hold(self, binding: HeldWriterBinding):
        if type(binding) is not HeldWriterBinding:
            _refuse()
        with self._mutex:
            if self._current is not None or (self._binding is not None and self._binding != binding):
                _refuse()
            self._require_current(binding)
            self._binding = binding
            proof = object.__new__(HeldWriterProof)
            self._current = (proof, binding, threading.get_ident())
            with _PROOFS_LOCK:
                _PROOFS[proof] = self
            try:
                yield proof
                self._require(proof, binding)
            except BaseException:
                # Never finally-unlock or claim that failed consumption ceased.
                try:
                    self._gate.finish(self._token, success=False,
                                      code='host_writer_uncertain', uncertain=True)
                except BaseException:
                    pass
                raise
            finally:
                with _PROOFS_LOCK:
                    _PROOFS.pop(proof, None)
                self._current = None


def _compose_current_writer(*, release: VerifiedWorkerRelease, gate: BaselineGate,
                            ownership: TargetOwnership, token: str,
                            operation: OwnerJobOperation) -> WriterSupervisor:
    """Compatibility WP worker specialization; no generic worker requirement."""
    if type(release) is not VerifiedWorkerRelease:
        _refuse()
    return compose_current_writer_authority(authority=release, gate=gate,
        ownership=ownership, token=token, operation=operation)


def compose_current_writer_authority(*, authority, gate: BaselineGate,
                                    ownership: TargetOwnership, token: str,
                                    operation: OwnerJobOperation) -> WriterSupervisor:
    """Private installed-actor adapter, not a client-callable proof issuer.

    The actual owner dispatcher must already own the canonical lease and live
    gate token. Its genuine admitted operation supplies the finite deadline.
    No handler currently installs or calls this composition function.
    """
    if (type(authority) not in {VerifiedWorkerRelease, InstalledOwnerAuthority} or type(gate) is not BaselineGate
            or type(ownership) is not TargetOwnership or type(operation) is not OwnerJobOperation
            or type(operation.request) is not OwnerWriterRequest
            or operation.owner != authority._owner
            or (operation.request.project, operation.request.environment, operation.request.incarnation,
                operation.request.request_id) != (ownership.target.project, ownership.target.environment,
                    gate.repository.incarnation, ownership.request_id)
            or gate.repository.target != ownership.target):
        _refuse()
    operation.require()
    deadline = operation.deadline_monotonic
    if (type(deadline) is not float
            or not math.isfinite(deadline) or deadline <= time.monotonic()
            or CanonicalTarget.for_owner(authority._owner, ownership.target.project,
                                         ownership.target.environment) != ownership.target):
        _refuse()
    _current_authority(authority)
    ownership.require()
    gate.require_quiesced(token)
    with gate._mutex:
        active = gate._require_token(token)['active']
        if active['kind'] != operation.request.action or active['id'] != operation.request.request_id:
            _refuse()
    result = object.__new__(WriterSupervisor)
    result._authority, result._release = authority, authority
    result._gate, result._ownership, result._token = gate, ownership, token
    result._deadline, result._pid = deadline, os.getpid()
    result._operation = operation
    result._mutex = threading.RLock()
    result._binding, result._current = None, None
    return result
