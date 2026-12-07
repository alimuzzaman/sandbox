"""Owner-bound baseline sequencing; public composition remains disabled.

The installed owner adapter must supply a trusted isolated storage port. No
socket/client can supply a callback, descriptor, path or OwnerJobOperation.
This module neither installs that adapter nor grants remote broker authority.
"""
from __future__ import annotations

import json
import tempfile
from typing import Protocol

from . import BaselineError
from . import login_state
from .engine import HostedEngine
from .gate import BaselineGate
from .models import BaselineRequest, GuardEvidence, validate_request_id
from .operations import OwnerJobOperation
from .targets import HostedSiteTarget, HostedTargetRepository
from .worker import ArchiveManifest
from .wordpress import ColdLayout, inspect_layout, stop_writers, require_stopped, restart_previous
from sandbox.hosting.endpoints.authority import CanonicalTarget, TargetOwnership


class IsolatedStorage(Protocol):
    """Trusted adapter validates helper image/mounts and supervises cessation.

    Each operation must check require_authority before its effects, bound its
    full lifetime and keep all descriptors/payloads private. Archive inspection
    is complete; restore verifies a private copy before destruction. This port
    is not an installed capability and has no public argument representation.
    """
    def capture(self, bundle_fd: int, layout: ColdLayout, *, require_authority) -> ArchiveManifest: ...
    def inspect(self, bundle_fd: int, layout: ColdLayout, *, require_authority) -> ArchiveManifest: ...
    def restore(self, bundle_fd: int, layout: ColdLayout, expected: ArchiveManifest,
                *, require_authority) -> None: ...
    def ready(self, target: HostedSiteTarget, layout: ColdLayout, *, require_authority) -> bool: ...


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BaselineError("baseline_guard_unready", "private driver evidence is malformed")
        result[key] = value
    return result


class IsolatedStorageFactory(Protocol):
    def bind(self, operation: OwnerJobOperation, token: str, target: HostedSiteTarget) -> IsolatedStorage: ...


class BaselineService:
    def __init__(self, targets: HostedTargetRepository, target: HostedSiteTarget,
                 gate: BaselineGate, engine: HostedEngine, ownership: TargetOwnership,
                 storage: IsolatedStorageFactory):
        canonical = CanonicalTarget.for_owner(targets.owner, target.project, target.environment)
        if (gate.repository.target != canonical or ownership.target != canonical
                or engine.target != canonical or gate.repository.incarnation != target.incarnation):
            raise BaselineError("baseline_binding_mismatch", "baseline composition belongs to another target")
        targets.validate(target)
        self.targets, self.target, self.gate = targets, target, gate
        self.engine, self.ownership, self.storage = engine, ownership, storage

    def status(self, request_id: str) -> dict:
        """No admission, execution, recovery, publication or release on this path."""
        validate_request_id(request_id)
        result = self.gate.inspect(request_id)
        original = result.get("action")
        return {**result, "action": "baseline-status",
                "operation": original if original in {"snapshot", "reset"} else None,
                "endpoint": result.get("endpoint", self.targets.owner.public()),
                "remote": result.get("remote"), "name": self.target.name,
                "target": self.target.project + "/" + self.target.environment,
                "replayed": False}

    def _binding(self, request):
        if (type(request) is not BaselineRequest
                or (request.project, request.environment, request.name, request.copy_id, request.incarnation) !=
                   (self.target.project, self.target.environment, self.target.name,
                    self.target.copy_id, self.target.incarnation)):
            raise BaselineError("baseline_binding_mismatch", "baseline request belongs to another copy")
        if request.endpoint_kind == "local" and request.endpoint_id != self.targets.owner.identity:
            raise BaselineError("baseline_binding_mismatch", "baseline owner endpoint changed")

    def _require(self, operation, token):
        operation.require()
        self.ownership.require()
        current = self.targets.require(self.target.project, self.target.environment)
        if current.as_mapping() != self.target.as_mapping():
            raise BaselineError("baseline_target_changed", "recorded target changed during baseline work")
        self.gate.require_quiesced(token)

    def _execute(self, operation, token, argv, stdin=None):
        """Private fixed driver commands, tracked until fresh Engine cessation."""
        require = lambda: self._require(operation, token)
        require()
        if stdin is not None and (type(stdin) is not bytes or len(stdin) > 131072):
            raise BaselineError("baseline_failed", "private driver input exceeds its bound")
        containers = {service: identity for service, identity, _image in inspect_layout(
            self.engine, self.target).services}
        identity = self.engine.create_exec(containers[self.target.capability.wordpress_service],
                                           argv, timeout=300, deadline=operation.deadline_monotonic)
        self.gate.track_exec(token, identity)
        require()
        stream = self.gate.dispatch_exec(token, identity, start=lambda identity, acknowledge:
            self.engine.start_exec(identity, acknowledge, require_authority=require))
        try:
            if stdin is None:
                capture = stream.capture(None)
            else:
                with tempfile.TemporaryFile() as data:
                    data.write(stdin)
                    data.seek(0)
                    capture = stream.capture(data.fileno())
            require()
            observed = self.gate.inspect_exec_terminal(token, identity, inspect=self.engine.inspect_exec)
            stream.acknowledge_cessation(observed)
        finally:
            stream.close()
        if (observed["ExitCode"] != 0 or capture.stdout_truncated or capture.stderr_truncated
                or capture.stderr):
            raise BaselineError("baseline_failed", "private driver command did not complete cleanly")
        return capture.stdout

    def _guard(self, execute):
        body = execute(self.target.capability.guard_check)
        if len(body) > 8192:
            raise BaselineError("baseline_guard_unready", "guard evidence exceeds its bound")
        try:
            return GuardEvidence.parse(json.loads(body, object_pairs_hook=_pairs))
        except (ValueError, UnicodeError, TypeError):
            raise BaselineError("baseline_guard_unready", "required guard evidence is unavailable") from None

    def run(self, request: BaselineRequest, operation: OwnerJobOperation, *, confirm: bool = False) -> dict:
        self._binding(request)
        if type(operation) is not OwnerJobOperation or operation.request != request or operation.owner != self.targets.owner:
            raise BaselineError("baseline_admission_invalid", "server-created owner operation is required")
        if request.action == "reset" and confirm is not True:
            raise BaselineError("baseline_request_invalid", "reset requires explicit confirmation")
        binding = {"capability_digest": self.target.capability_digest,
                   "authority_digest": self.targets.owner.authority_digest.removeprefix("sha256:"),
                   "job_id": operation.job_id}
        # Exact retained replay is observation only, including after expiry.
        if self.gate.inspect(request.request_id)["state"] != "missing":
            return self.gate.admit(request, **binding)["result"]
        if self.target.autologin is None:
            raise BaselineError("baseline_unsupported", "current login authority cannot be preserved for this layout")
        operation.require()
        self.ownership.require()
        admitted = self.gate.admit(request, **binding)
        if admitted["replayed"]:
            return admitted["result"]
        token = admitted["token"]
        try:
            self.gate.quiesce(token)
            require = lambda: self._require(operation, token)
            execute = lambda argv, stdin=None: self._execute(operation, token, argv, stdin)
            require()
            storage = self.storage.bind(operation, token, self.target)
            guard = self._guard(execute)
            layout = inspect_layout(self.engine, self.target)
            repository = self.gate.repository
            saved = repository.snapshot(request.snapshot)
            if request.action == "snapshot" and saved is not None:
                raise BaselineError("baseline_exists", "baseline names are create-only")
            if request.action == "reset":
                self._validate_snapshot(saved, layout)
            key = repository.bundle_key(request)
            with repository.bundle(key, create=True) as bundle:
                current_login = None
                if request.action == "reset":
                    self.gate.checkpoint(token, "preserving-login", effects_entered=False)
                    current_login = login_state.capture_current(self.target.autologin,
                        execute=execute, require_authority=require)
                    login_state.persist(current_login, bundle, require_authority=require)
                self.gate.checkpoint(token, "quiesced", effects_entered=True)
                stop_writers(self.engine, self.target, layout, require_authority=require)
                if request.action == "snapshot":
                    self.gate.checkpoint(token, "capturing")
                    archive = storage.capture(bundle, layout, require_authority=require)
                    if type(archive) is not ArchiveManifest:
                        raise BaselineError("baseline_invalid", "archive worker returned no complete manifest")
                    archive = ArchiveManifest.parse(archive.as_mapping())
                else:
                    self.gate.checkpoint(token, "restoring")
                    with repository.bundle(saved["bundle"]) as original:
                        archive = storage.inspect(original, layout, require_authority=require)
                        if (type(archive) is not ArchiveManifest or archive.archive_bytes != saved["archive_bytes"]
                                or archive.archive_sha256 != saved["archive_sha256"]):
                            raise BaselineError("baseline_invalid", "selected private archive integrity changed")
                        archive = ArchiveManifest.parse(archive.as_mapping())
                        require_stopped(self.engine, layout, require_authority=require)
                        storage.restore(original, layout, archive, require_authority=require)
                self.gate.checkpoint(token, "restarting")
                restart_previous(self.engine, self.target, layout, require_authority=require,
                                 deadline=operation.deadline_monotonic)
                if current_login is not None:
                    # Use the durable private copy, not a surviving in-memory value.
                    preserved = login_state.load(bundle, require_authority=require)
                    login_state.overlay_current(self.target.autologin, preserved,
                        execute=execute, require_authority=require)
                self.gate.checkpoint(token, "verifying")
                restored_guard = self._guard(execute)
                expected_guard = guard.policy_digest if request.action == "snapshot" else saved["guard_digest"]
                if (restored_guard.policy_digest != expected_guard
                        or storage.ready(self.target, layout, require_authority=require) is not True):
                    raise BaselineError("baseline_guard_unready", "restored guard or readiness is not proven")
                require()
                if request.action == "snapshot":
                    repository.publish_snapshot(request.snapshot, {
                        "schema_version": 1, "target": repository.target.key,
                        "incarnation": request.incarnation, "capability": self.target.capability_digest,
                        "layout": layout.as_mapping(), "bundle": key,
                        "archive_bytes": archive.archive_bytes, "archive_sha256": archive.archive_sha256,
                        "guard_digest": restored_guard.policy_digest})
                require()
                self.gate.finish(token, success=True)
            return self.gate.inspect(request.request_id)
        except BaseException as exc:
            code = exc.code if isinstance(exc, BaselineError) else "baseline_failed"
            try:
                self.gate.finish(token, success=False, code=code, uncertain=True)
            except BaseException:
                # Publication failure or lost authority cannot authorize release.
                pass
            raise BaselineError(code, "baseline operation did not establish released completion") from None

    def _validate_snapshot(self, saved, layout):
        import re
        fields = {"schema_version", "target", "incarnation", "capability", "layout", "bundle",
                  "archive_bytes", "archive_sha256", "guard_digest"}
        if (type(saved) is not dict or set(saved) != fields or type(saved["schema_version"]) is not int
                or saved["schema_version"] != 1 or saved["target"] != self.gate.repository.target.key
                or saved["incarnation"] != self.target.incarnation
                or saved["capability"] != self.target.capability_digest or saved["layout"] != layout.as_mapping()
                or not isinstance(saved["bundle"], str) or not re.fullmatch(r"bundle-[0-9a-f]{64}", saved["bundle"])
                or type(saved["archive_bytes"]) is not int or not 1 <= saved["archive_bytes"] <= 32 << 30
                or any(not isinstance(saved[field], str) or not re.fullmatch(r"[0-9a-f]{64}", saved[field])
                       for field in ("archive_sha256", "guard_digest"))):
            raise BaselineError("baseline_invalid", "baseline is missing or incompatible with the current copy")
