"""Runtime-neutral original-owner writer and credential admission composition.

No WordPress target, guard, archive worker or service name is required. Concrete
WP completion is a separate fixed specialization. No installed route or
capability is registered merely by importing this module.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import inspect
import os
import threading
import time
from weakref import WeakKeyDictionary

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.gate import BaselineGate as CanonicalWriterGate
from sandbox.hosting.baselines.operations import OwnerJobOperation
from sandbox.hosting.baselines.models import OwnerWriterRequest
from sandbox.hosting.canonical_held_writer import compose_current_writer_authority
from sandbox.hosting.endpoints.authority import TargetOwnership
from sandbox.hosting.endpoints.transport import LocalTransport
from sandbox.hosting.owner_authority import read_current_owner_authority
from sandbox.hosting.owner_targets import read_registered_owner_target, require_current as require_target
from sandbox.hosting.recovery.repository import RecoveryRepository


def _require_owner_target(target):
    from .owner_plans import PreparedOwnerTarget
    if type(target) is PreparedOwnerTarget:
        target.require_current()
    else:
        require_target(target)


def _refuse(code='host_owner_writer_unavailable'):
    raise BaselineError(code, 'registered owner writer composition is unavailable')


@dataclass(frozen=True)
class _CompletedWriter:
    operation: OwnerJobOperation
    authority: object
    target: object
    ownership: TargetOwnership
    gate: CanonicalWriterGate
    receipt: object
    intent: object
    generation: int
    pid: int
    thread: int

    def require(self, writer, *, terminal=False):
        if (type(writer) is not RegisteredOwnerWriter or writer._live or writer._effects_open
                or (os.getpid(), threading.get_ident()) != (self.pid, self.thread)
                or writer.operation is not self.operation or writer.authority is not self.authority
                or writer.target is not self.target or writer.ownership is not self.ownership
                or writer.gate is not self.gate):
            _refuse('host_writer_completion_unavailable')
        if terminal:
            self.operation._require_original_observation()
        else:
            self.operation.require()
        self.authority.require_current(effects=True)
        if self.receipt is not None:
            if terminal:
                try:
                    from sandbox.hosting.shared_credentials.admission import require_succeeded_operation
                except ImportError:
                    _refuse('host_terminal_observer_unavailable')
                require_succeeded_operation(self.receipt, intent_digest=self.intent.intent_digest())
            else:
                from sandbox.hosting.shared_credentials.admission import require_committed
                require_committed(self.receipt, intent_digest=self.intent.intent_digest())
        if terminal:
            # Prepared target's live credential grant intentionally refuses a
            # terminal row. The original measured plan still must be current.
            from .owner_plans import PreparedOwnerTarget
            if type(self.target) is PreparedOwnerTarget:
                self.target.plan.require_current()
                from .owner_claims import _observe_claimed_target
                _observe_claimed_target(self.target, operation=self.operation)
            else:
                _require_owner_target(self.target)
        else:
            _require_owner_target(self.target)
            from .owner_plans import PreparedOwnerTarget
            if type(self.target) is PreparedOwnerTarget:
                from .owner_claims import require_claimed_prepared_target
                require_claimed_prepared_target(self.target, operation=self.operation)
        self.ownership._require_lease()
        status = self.gate.inspect_writer(self.operation.request.request_id)
        if (status['state'] != 'complete' or status['operation'] != self.operation.request.action
                or status['incarnation'] != self.operation.request.incarnation
                or status['current_generation'] != self.generation
                or status['fenced'] is not False or status['ingress'] != 'released'):
            _refuse('host_writer_completion_unavailable')
        if terminal:
            self.operation._require_original_observation()
        else:
            self.operation.require()

        if self.receipt is not None:
            # Lease/source observation can block. Do not let an earlier grant
            # check authorize final acknowledgement or lease retirement.
            if terminal:
                require_succeeded_operation(self.receipt, intent_digest=self.intent.intent_digest())
            else:
                require_committed(self.receipt, intent_digest=self.intent.intent_digest())
        self.authority.require_current(effects=True)
        if terminal:
            self.operation._require_original_observation()
        else:
            self.operation.require()

    def deny(self):
        self.gate.deny_completed_writer(self.operation.request.request_id, generation=self.generation)


_COMPLETED = WeakKeyDictionary()
_RETIRED = WeakKeyDictionary()
_COMPLETED_LOCK = threading.RLock()


class RegisteredOwnerWriter:
    def __init__(self):
        raise TypeError('use genuine original owner writer composition')

    def require_current(self):
        if not self._effects_open:
            _refuse('host_writer_effect_scope_closed')
        self._require_current(native=True)

    def _require_current(self, *, native):
        if not self._live:
            _refuse()
        self.operation.require()
        self.authority.require_current(effects=True)
        if self._credential_receipt is not None:
            from sandbox.hosting.shared_credentials.admission import require_committed
            require_committed(self._credential_receipt, intent_digest=self._credential_intent.intent_digest())
        _require_owner_target(self.target)
        if self._claim_completed:
            from .owner_claims import require_claimed_prepared_target
            require_claimed_prepared_target(self.target, operation=self.operation)
        self.ownership.require()
        self.gate.require_quiesced(self._token)
        if native and self._native_mutations is not None:
            from sandbox.hosting.shared_credentials.native_locks import require_native_mutations
            require_native_mutations(self._native_mutations)

    def require_monitor_current(self):
        """Fixed stream monitor observes revocation without using writer proof.

        It authorizes no new effect or credential consumption. Native locks and
        held proof remain on the effect thread while the stream is supervised.
        Closing that effect scope revokes this observer immediately.
        """
        if not self._effects_open:
            _refuse('host_writer_effect_scope_closed')
        self._require_current(native=False)

    def require_completed(self):
        """Observe factory completion after all scopes; never admit effects."""
        with _COMPLETED_LOCK:
            completed = _COMPLETED.get(self)
        if completed is None or (completed.pid, completed.thread) != (os.getpid(), threading.get_ident()):
            _refuse('host_writer_completion_unavailable')
        try:
            completed.require(self)
        except BaseException:
            # Current denial is independent from the retained historical result.
            try:
                completed.deny()
            except BaseException:
                pass
            raise

    def retire_completed(self, receipt=None):
        """Retire this exact lease after durable final acknowledgement.

        Credential execution needs 086's genuine terminal observer. Any unknown
        cleanup retains denial and cannot trigger another consumer dispatch.
        """
        with _COMPLETED_LOCK:
            completed = _COMPLETED.get(self)
        if completed is None:
            _refuse('host_writer_completion_unavailable')
        if ((completed.pid, completed.thread) != (os.getpid(), threading.get_ident())
                or receipt is not completed.receipt):
            _refuse('host_writer_completion_unavailable')
        try:
            completed.require(self, terminal=completed.receipt is not None)
            completed.ownership._retire_completed_lease()
        except BaseException:
            try:
                completed.deny()
            except BaseException:
                pass
            raise
        with _COMPLETED_LOCK:
            _COMPLETED.pop(self, None)
            _RETIRED[self] = completed

    def withhold_success(self):
        """Final acknowledgement failure denies ingress without replay/effects."""
        with _COMPLETED_LOCK:
            completed = _COMPLETED.get(self) or _RETIRED.get(self)
        if (completed is None or (completed.pid, completed.thread) !=
                (os.getpid(), threading.get_ident()) or self._live):
            _refuse('host_writer_completion_unavailable')
        completed.deny()

    def require_source(self, endpoint, project):
        self.require_current()
        if (endpoint != self.target.owner or project != self.target.project
                or self.operation.request.action != 'apply' or self._native_scopes <= 0):
            _refuse('host_source_authority_unavailable')
        from .owner_plans import PreparedOwnerTarget
        if type(self.target) is PreparedOwnerTarget and not self._claim_completed:
            _refuse('host_target_claim_required')

    def claim_target(self, claim_request):
        """Fixed admitted first-create step; callers never supply the proof."""
        self.require_current()
        if self._scopes != 1 or self._credential_writer_proof is None:
            _refuse('host_target_claim_invalid')
        from .owner_claims import claim_admitted_target
        result = claim_admitted_target(self._credential_receipt, operation=self.operation,
            held_writer=self._credential_writer_proof, claim_request=claim_request)
        self._claim_completed = True
        self.require_current()
        return result

    @contextmanager
    def credential_execution(self, receipt, *, intent, native_mutations):
        try:
            from sandbox.hosting.shared_credentials.admission import require_committed
            from sandbox.hosting.shared_credentials.service import held_credential_execution, _host_binding
        except ImportError:
            _refuse('host_credential_admission_unavailable')
        self.require_current()
        if self.operation.request.action != 'apply' or self._scopes:
            _refuse('host_credential_admission_required')
        if (type(native_mutations) is not tuple or not native_mutations
                or any(type(item) is not tuple or len(item) != 2
                       or type(item[0]) is not RecoveryRepository or type(item[1]) is not str
                       for item in native_mutations)):
            _refuse('host_native_mutation_registration_unavailable')
        owner_repository, owner_key = self.target.owner_native_mutation
        def identity(item):
            repository, key = item
            return str(repository.state_path), str(repository.lock_dir), key
        identities = tuple(identity(item) for item in native_mutations)
        if (len(set(identities)) != len(identities)
                or identity((owner_repository, owner_key)) not in identities):
            _refuse('host_native_mutation_registration_unavailable')
        # Negative protocol guard only. A matching signature grants nothing;
        # the actual service must validate the complete registered binding set.
        if 'native_mutations' not in inspect.signature(held_credential_execution).parameters:
            _refuse('host_native_mutation_scope_unavailable')
        row = require_committed(receipt, intent_digest=intent.intent_digest())
        if (intent.request_id != self.operation.request.request_id
                or intent.source_commit != self.operation.source_revision
                or intent.environment != self.target.environment
                or intent.target_ref.incarnation != self.target.incarnation
                or intent.target_ref.copy_id != self.target.copy_id):
            _refuse('host_credential_binding_changed')
        expected = _host_binding(intent, row, self.target.canonical_key)
        self._scopes += 1
        try:
            # No owner native lock is held outside this shared scope: the
            # service owns the complete sorted set once, including owner key.
            with self.supervisor.hold(expected) as proof:
                with held_credential_execution(receipt, intent=intent, held_writer=proof,
                        canonical_target_key=self.target.canonical_key,
                        native_mutations=native_mutations):
                    self._native_scopes += 1
                    self._credential_writer_proof = proof
                    try:
                        yield self
                    finally:
                        self._credential_writer_proof = None
                        self._native_scopes -= 1
            self.require_current()
        finally:
            self._scopes -= 1

    def request_success(self):
        self.require_current()
        if self.operation.request.action == 'destroy':
            _refuse('host_writer_completion_unavailable')
        self._success_requested = True

    def _validate_runtime_ready(self):
        """Fixed runtime observer, optionally strengthened by actual WP adapter."""
        if self._specialization is not None:
            from sandbox.hosting.baselines.factory import CurrentOwnerWriter
            if type(self._specialization) is not CurrentOwnerWriter or self._specialization._core is not self:
                _refuse('host_baseline_specialization_required')
            self._specialization._validate_ready()
            return
        from sandbox.core import _hosting
        from sandbox.commands import hosting
        validated = _hosting.validate_manifest(self.target.manifest_path, self.target.environment)
        if 'site_baseline' in validated:
            # Generic authority never substitutes for the WP guard/storage
            # specialization. Hub-only targets do not enter this branch.
            _refuse('host_baseline_specialization_required')
        remaining = int(self.operation.deadline_monotonic - time.monotonic())
        if remaining <= 0:
            _refuse()
        self.require_current()
        source = self.target.owner.home / 'deploy-src/hosts' / self.target.project
        runtime = self.target.owner.home / 'runtime/hosts' / self.target.project / self.target.environment
        observation = hosting._observe_host_runtime(validated, self.target.owner, str(source), str(runtime),
                                                    deadline_seconds=min(30, remaining), transport_grace_seconds=0)
        classified = hosting._classify_host_observation(validated, observation, self.target.source_commit)
        if not hosting._host_observation_is_exact_ready(validated, classified, self.target.source_commit):
            _refuse('host_runtime_unready')
        self.require_current()

    def _validate_completion(self):
        if not self._success_requested or self._scopes:
            _refuse('host_writer_completion_unavailable')
        from .owner_plans import PreparedOwnerTarget
        if type(self.target) is PreparedOwnerTarget and not self._claim_completed:
            _refuse('host_target_claim_required')
        self._validate_runtime_ready()
        self.require_current()
        self._completion_verified = True

    def _publish_success(self):
        # Every caller, credential proof and native lock context has exited.
        # No further source/engine effect can be authorized by this writer.
        if (not self._success_requested or self._scopes or self._effects_open
                or not self._completion_verified):
            _refuse('host_writer_completion_unavailable')
        self._require_current(native=False)
        self.gate.finish(self._token, success=True)


def _credential_native_scope(target, operation, receipt, intent, native_mutations):
    """Only genuine committed intent may select the registered native lock set."""
    if receipt is None or intent is None:
        _refuse('host_credential_admission_required')
    try:
        from sandbox.hosting.shared_credentials.admission import require_committed
        from sandbox.hosting.shared_credentials.native_locks import hold_native_mutations
    except ImportError:
        _refuse('host_credential_admission_unavailable')
    row = require_committed(receipt, intent_digest=intent.intent_digest())
    if (row.canonical_intent != intent.canonical_json()
            or intent.request_id != operation.request.request_id
            or intent.source_commit != operation.source_revision
            or intent.environment != target.environment
            or intent.target_ref.copy_id != target.copy_id
            or intent.target_ref.incarnation != target.incarnation):
        _refuse('host_credential_binding_changed')
    if type(native_mutations) is not tuple:
        _refuse('host_native_mutation_registration_unavailable')
    repository, key = target.owner_native_mutation
    expected = (str(repository.state_path.resolve()), str(repository.lock_dir.resolve()), key)
    identities = []
    for item in native_mutations:
        if (type(item) is not tuple or len(item) != 2 or type(item[0]) is not RecoveryRepository
                or type(item[1]) is not str):
            _refuse('host_native_mutation_registration_unavailable')
        identities.append((str(item[0].state_path.resolve()), str(item[0].lock_dir.resolve()), item[1]))
    if expected not in identities or len(set(identities)) != len(identities):
        _refuse('host_native_mutation_registration_unavailable')
    # Complete alias coverage is independently revalidated by the credential
    # admission resolver; this comparison requires the actual owner key too.
    return hold_native_mutations(native_mutations,
        timeout_seconds=min(row.effective_deadline - time.time(),
                            operation.deadline_monotonic - time.monotonic()))


@contextmanager
def compose_registered_owner_writer(operation: OwnerJobOperation, *, gate: CanonicalWriterGate,
                                    credential_receipt=None, intent=None, native_mutations=None):
    """Existing generic target, with native locks before the canonical lease."""
    if (type(operation) is not OwnerJobOperation or type(operation.request) is not OwnerWriterRequest
            or type(gate) is not CanonicalWriterGate):
        _refuse()
    operation.require()
    authority = read_current_owner_authority()
    target = read_registered_owner_target(name=operation.request.name)
    with _compose_bound_owner_writer(operation, gate=gate, authority=authority, target=target,
            credential_receipt=credential_receipt, intent=intent, native_mutations=native_mutations) as writer:
        yield writer


@contextmanager
def compose_prepared_owner_writer(operation: OwnerJobOperation, *, gate: CanonicalWriterGate,
                                  credential_receipt, intent, native_mutations):
    """Fresh target uses its original bound preparation, never a preclaim."""
    from .owner_job_admission import _PreparedPeerOperation
    from .owner_plans import PreparedOwnerTarget
    if (type(operation) is not OwnerJobOperation or type(operation.request) is not OwnerWriterRequest
            or type(operation._peer_authority) is not _PreparedPeerOperation
            or type(operation._peer_authority.target) is not PreparedOwnerTarget
            or type(gate) is not CanonicalWriterGate):
        _refuse()
    operation.require()
    target = operation._peer_authority.target
    if (credential_receipt is not target._receipt or intent is not target._intent):
        _refuse('host_target_preparation_changed')
    authority = read_current_owner_authority()
    with _compose_bound_owner_writer(operation, gate=gate, authority=authority, target=target,
            credential_receipt=credential_receipt, intent=intent, native_mutations=native_mutations) as writer:
        yield writer


@contextmanager
def _compose_bound_owner_writer(operation, *, gate, authority, target,
                                 credential_receipt, intent, native_mutations):
    request = operation.request
    if (authority.owner != operation.owner or target.owner != operation.owner
            or (target.project, target.environment, target.copy_id, target.incarnation, target.source_commit,
                target.source_root) != (request.project, request.environment, request.copy_id,
                    request.incarnation, operation.source_revision, operation.source_root)
            or gate.repository.target != target.canonical or gate.repository.incarnation != target.incarnation):
        _refuse('host_target_binding_changed')
    authority.require_current(effects=True)
    repository, key = target.owner_native_mutation
    if request.action == 'apply':
        native_scope = _credential_native_scope(target, operation, credential_receipt, intent, native_mutations)
    else:
        if credential_receipt is not None or intent is not None or native_mutations is not None:
            _refuse('host_credential_binding_changed')
        native_scope = repository.effect_lock(key,
            timeout_seconds=min(30, operation.deadline_monotonic - time.monotonic()))
    token, writer = None, None
    try:
        with native_scope:
            operation.require()
            authority.require_current(effects=True)
            _require_owner_target(target)
            token = gate.claim_writer(request.action, request.request_id, job_id=operation.job_id)
            gate.quiesce(token)
            transport = LocalTransport(authority.owner)
            def fence(actual, original):
                operation.require()
                authority.require_current(effects=True)
                _require_owner_target(target)
                gate.require_quiesced(token)
                if actual != target.canonical or original != request.request_id:
                    _refuse('host_target_binding_changed')
            ownership = TargetOwnership.acquire(target.canonical, request.request_id,
                run=lambda command: transport.run(command, timeout=min(30,
                    operation.deadline_monotonic - time.monotonic())), assert_fence=fence)
            writer = object.__new__(RegisteredOwnerWriter)
            writer.operation, writer.authority, writer.target = operation, authority, target
            writer.gate, writer.ownership, writer._token = gate, ownership, token
            writer._live, writer._scopes, writer._success_requested = True, 0, False
            writer._effects_open, writer._completion_verified = True, False
            writer._claim_completed, writer._credential_writer_proof = False, None
            writer._native_scopes, writer._specialization = 1, None
            writer._native_mutations = native_mutations
            writer._credential_receipt, writer._credential_intent = credential_receipt, intent
            writer.supervisor = compose_current_writer_authority(authority=authority, gate=gate,
                ownership=ownership, token=token, operation=operation)
            writer.require_current()
            if request.action == 'apply':
                with writer.credential_execution(credential_receipt, intent=intent,
                                                native_mutations=native_mutations):
                    yield writer
            else:
                yield writer
            # Credential completion and held-proof exits have both revalidated
            # before runtime completion publishes success under the native hold.
            writer._validate_completion()
            writer._effects_open = False
        writer._publish_success()
        completed = _CompletedWriter(operation, authority, target, writer.ownership, gate,
            credential_receipt, intent, gate.safety()['current_generation'], os.getpid(), threading.get_ident())
        with _COMPLETED_LOCK:
            _COMPLETED[writer] = completed
    except BaseException:
        if token is not None:
            try:
                gate.finish(token, success=False, code='host_writer_uncertain', uncertain=True)
            except BaseException:
                pass
        raise
    finally:
        if writer is not None:
            writer._live = False
