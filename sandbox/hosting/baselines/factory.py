"""Concrete original-owner-job composition inside an existing live host actor.

The caller supplies the actual supervisor-held gate and listener objects, never
client descriptors. This composes real installed ports; it neither provisions
listeners nor registers capabilities. Absent installed authority refuses before
writer admission. Cross-process job dispatch remains a separate missing port.
"""
from __future__ import annotations

from contextlib import contextmanager

from . import BaselineError
from .engine import HostedEngine
from .gate import BaselineGate
from .listeners import GateListenerDescriptors
from .models import GuardEvidence, OwnerWriterRequest
from .operations import OwnerJobOperation
from .release import VerifiedWorkerRelease
from .service import BaselineService, _pairs
from .storage import IsolatedStorageFactory, installed_worker_source_digest
from .targets import HostedTargetRepository
from .wordpress import inspect_layout
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import owner_local
from sandbox.hosting.owner_writer import compose_registered_owner_writer


def _refuse(code='host_writer_unavailable'):
    raise BaselineError(code, 'original owner writer composition is unavailable')


class CurrentInstallationPort:
    """Fixed genuine 089 providers, imported only at installed composition."""
    def read_binding(self):
        try:
            from sandbox.installation.binding import read_installation_binding
        except ImportError:
            _refuse('host_installation_binding_unavailable')
        return read_installation_binding()

    def validate_current(self, binding):
        try:
            from sandbox.installation.binding import validate_current
        except ImportError:
            _refuse('host_installation_binding_unavailable')
        return validate_current(binding)

    def read_extension(self, name, binding):
        try:
            from sandbox.installation.extensions import read_extension
        except ImportError:
            _refuse('host_installation_extension_unavailable')
        return read_extension(name, binding)


class CurrentOwnerWriter:
    def __init__(self):
        raise TypeError('use original owner writer composition')

    def require_current(self):
        if not self._live:
            _refuse()
        self._core.require_current()
        self.operation.require()
        self.descriptors.require(effects=True)
        self.release.require(effects=True)
        self.ownership.require()
        self.gate.require_quiesced(self._token)
        if self.targets.require(self.target.project, self.target.environment, ready=False).as_mapping() != self.target.as_mapping():
            _refuse('baseline_target_changed')

    def _execute(self, service, argv, stdin=None):
        self.require_current()
        if (type(argv) is not tuple or not argv or service not in self.target.services
                or (stdin is not None and (type(stdin) is not int or stdin < 0))):
            _refuse('host_exec_request_invalid')
        layout = inspect_layout(self.engine, self.target)
        containers = {name: identity for name, identity, _image in layout.services}
        identity = self.engine.create_exec(containers[service], argv, timeout=3600,
                                           deadline=self.operation.deadline_monotonic)
        self.gate.track_exec(self._token, identity)
        self.require_current()
        stream = self.gate.dispatch_exec(self._token, identity, start=lambda value, acknowledge:
            self.engine.start_exec(value, acknowledge, require_authority=self._core.require_monitor_current))
        try:
            capture = stream.capture(stdin)
            self.require_current()
            terminal = self.gate.inspect_exec_terminal(self._token, identity, inspect=self.engine.inspect_exec)
            stream.acknowledge_cessation(terminal)
        finally:
            stream.close()
        if terminal['ExitCode'] != 0:
            _refuse('host_exec_failed')
        return capture

    def exec_service(self, service, argv, *, stdin=None):
        """Owner-only original job argv; not an agent or credential grant."""
        if self.operation.request.action != 'exec':
            _refuse('host_exec_admission_required')
        return self._execute(service, argv, stdin)

    @contextmanager
    def credential_execution(self, receipt, *, intent, native_mutations):
        """Compatibility for explicit scopes; factory apply already owns one."""
        with self._core.credential_execution(receipt, intent=intent, native_mutations=native_mutations):
            yield

    def request_success(self):
        """Request publication after the actual outer credential scope exits."""
        self.require_current()
        self._core.request_success()

    def require_completed(self):
        self._core.require_completed()

    def retire_completed(self, receipt=None):
        self._core.retire_completed(receipt)

    def withhold_success(self):
        self._core.withhold_success()

    def _validate_ready(self):
        # The outer factory invokes this only after every caller context exits.
        import json
        self.require_current()
        result = self._execute(self.target.capability.wordpress_service, self.target.capability.guard_check)
        if result.stdout_truncated or result.stderr_truncated or result.stderr or len(result.stdout) > 8192:
            _refuse('baseline_guard_unready')
        try:
            GuardEvidence.parse(json.loads(result.stdout, object_pairs_hook=_pairs))
        except (ValueError, TypeError, UnicodeError):
            _refuse('baseline_guard_unready')
        layout = inspect_layout(self.engine, self.target)
        if self.storage.bind(self.operation, self._token, self.target).ready(
                self.target, layout, require_authority=self.require_current) is not True:
            _refuse('baseline_guard_unready')
        self.require_current()


@contextmanager
def compose_original_owner_writer(operation: OwnerJobOperation, *, gate: BaselineGate,
                                  descriptors: GateListenerDescriptors,
                                  credential_receipt=None, intent=None, native_mutations=None):
    """WordPress specialization consumes the runtime-neutral owner factory.

    The generic core owns native ordering, canonical lease, original job and
    final publication. This adapter adds the actual WP topology, immutable
    helper/listener and guard/readiness checks. Hub-only apply uses the core
    directly and requires none of these WordPress ports.
    """
    if (type(operation) is not OwnerJobOperation or type(operation.request) is not OwnerWriterRequest
            or type(gate) is not BaselineGate or type(descriptors) is not GateListenerDescriptors):
        _refuse()
    operation.require()
    owner = owner_local()
    if operation.owner != owner:
        _refuse()
    targets = HostedTargetRepository(owner)
    request = operation.request
    target = targets.require(request.project, request.environment, ready=False)
    canonical = CanonicalTarget.for_owner(owner, target.project, target.environment)
    if ((target.name, target.copy_id, target.incarnation, target.source_revision) !=
            (request.name, request.copy_id, request.incarnation, operation.source_revision)
            or gate.repository.target != canonical or gate.repository.incarnation != target.incarnation
            or descriptors._target.as_mapping() != target.as_mapping()):
        _refuse('baseline_binding_mismatch')
    engine = HostedEngine(owner, canonical)
    from sandbox.core._paths import ROOT
    release = VerifiedWorkerRelease.from_installed_port(CurrentInstallationPort(), owner, engine,
        expected_source_digest=installed_worker_source_digest(ROOT))
    release.require(effects=True)
    descriptors.require(effects=True)
    if release.descriptor != descriptors.release.descriptor:
        _refuse('baseline_binding_mismatch')
    writer = None
    try:
        with compose_registered_owner_writer(operation, gate=gate, credential_receipt=credential_receipt,
                                            intent=intent, native_mutations=native_mutations) as core:
            if core.target.canonical != canonical:
                _refuse('baseline_binding_mismatch')
            writer = object.__new__(CurrentOwnerWriter)
            writer._core = core
            writer.operation, writer.gate, writer.descriptors = operation, gate, descriptors
            writer.target, writer.targets, writer.engine = target, targets, engine
            writer.release, writer.ownership = release, core.ownership
            writer.repository = core.target.owner_native_mutation[0]
            writer.storage = IsolatedStorageFactory(gate.repository, release, engine, gate)
            writer.baselines = BaselineService(targets, target, gate, engine, core.ownership, writer.storage)
            writer._token, writer._live, writer.supervisor = core._token, True, core.supervisor
            core._specialization = writer
            writer.require_current()
            yield writer
    finally:
        if writer is not None:
            writer._live = False
