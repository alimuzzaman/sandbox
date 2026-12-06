"""Owner-only target locking and atomic recovery state commits."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from sandbox.core._paths import RUNTIME_DIR
from sandbox.core._hosting import target_mutation_capability
from sandbox.hosting.state_partition import layout
from sandbox.hosting.images.staging_models import (
    AtomicHostStateEvidence, DurableTerminalAuthorityEvidence, staging_digest,
)

from .models import (
    MAX_PHASES, MAX_RECEIPT_BYTES, RESULT_CLASSES, RESULT_FAMILIES,
    RecoveryAction, RecoveryRequest, RecoveryResult,
)


MAX_ATTEMPTS = 64
MAX_TOMBSTONES = 4096

# Decision 0001: a host apply reserves its loopback port and hostnames under a
# brief global state lock, runs its effects under the target lock only, and
# then commits or drops the reservation under a second brief global lock.
RESERVATION_FIELD = "apply_reservation"
RESERVATION_SCHEMA = 1
RESERVATION_PENDING = "pending"
# A retry that replaces an unresolved predecessor's reservation carries it
# here; only a successful apply or the target's removal drops it.
SUPERSEDED_FIELD = "superseded"
MAX_SUPERSEDED = 16
# Zone dependent that stands for a target partition nobody could read.
UNREADABLE_DEPENDENT = "<unreadable_target_partition>"
_UNCHECKED = object()


def _digest(value) -> str:
    return "sha256:" + hashlib.sha256(layout.canonical(value).encode()).hexdigest()


def _normal_hostname(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().rstrip(".").lower()


def pending_reservation(record) -> dict | None:
    """The target's pending apply reservation, or None."""
    if not isinstance(record, dict):
        return None
    value = record.get(RESERVATION_FIELD)
    if (isinstance(value, dict) and value.get("schema_version") == RESERVATION_SCHEMA
            and value.get("state") == RESERVATION_PENDING):
        return value
    return None


def superseded_reservations(reservation) -> list[dict]:
    """The unresolved predecessor reservations ``reservation`` carries, oldest first."""
    if not isinstance(reservation, dict):
        return []
    return [item for item in reservation.get(SUPERSEDED_FIELD) or [] if isinstance(item, dict)]


def held_reservations(record) -> list[dict]:
    """Every reservation that still holds a port or name on ``record``.

    The pending one first, then each unresolved predecessor it superseded.
    """
    current = pending_reservation(record)
    if current is None:
        return []
    return [current, *superseded_reservations(current)]


def _carried(prior: dict | None) -> list[dict]:
    """The predecessor chain a new reservation must keep holding."""
    if prior is None:
        return []
    chain, seen = [], set()
    for item in [*superseded_reservations(prior),
                 {key: value for key, value in prior.items() if key != SUPERSEDED_FIELD}]:
        identity = item.get("operation_id")
        if identity in seen:
            continue
        seen.add(identity)
        chain.append(json.loads(json.dumps(item)))
    if len(chain) > MAX_SUPERSEDED:
        raise ValueError("reservation_chain_full: recover or destroy the target first")
    return chain


def new_reservation(record, *, operation_id: str, loopback_port: int, hostnames,
                    machine_identity: str | None) -> dict:
    """A pending reservation bound to the target record as it is right now.

    ``generation`` and ``operation_digest`` pin the record's ownership at
    reservation time; ``created_record`` says the reservation made the record.
    A pending reservation already on the record belongs to an apply whose
    outcome is unknown (it crashed, or was killed); it is carried in
    ``superseded`` so its port and names stay held until this apply succeeds.
    """
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("reservation needs an operation id")
    if loopback_port is not None and (type(loopback_port) is not int
                                      or not 1 <= loopback_port <= 65535):
        raise ValueError("reservation needs a valid loopback port")
    current = record if isinstance(record, dict) else {}
    carried = _carried(pending_reservation(record))
    reservation = {
        "schema_version": RESERVATION_SCHEMA,
        "state": RESERVATION_PENDING,
        "operation_id": operation_id,
        "loopback_port": loopback_port,
        "hostnames": sorted({name for name in map(_normal_hostname, hostnames or ()) if name}),
        "machine_identity": machine_identity if isinstance(machine_identity, str) else None,
        "reserved_at": int(time.time()),
        "generation": current.get("generation"),
        "operation_digest": _digest(current.get("hosting_operation")),
        "created_record": not isinstance(record, dict),
    }
    if carried:
        reservation[SUPERSEDED_FIELD] = carried
    return reservation


def released_reservation(reservation) -> dict | None:
    """What stays on the record when ``reservation`` itself is released.

    A released reservation that superseded an unresolved predecessor puts that
    predecessor back (with the rest of the chain), so a refused retry never
    frees a port or name whose earlier apply has no known outcome.
    """
    chain = superseded_reservations(reservation)
    if not chain:
        return None
    restored = json.loads(json.dumps(chain[-1]))
    restored.pop(SUPERSEDED_FIELD, None)
    if chain[:-1]:
        restored[SUPERSEDED_FIELD] = json.loads(json.dumps(chain[:-1]))
    return restored


def reservation_view(state: dict, target_key: str) -> dict:
    """``state`` plus every other target's pending reservation as a holder.

    The port allocator and hostname ownership read records only, so another
    target's reserved port is added as a synthetic ``<key>#reserved`` record
    (carrying its machine identity, so proven-distinct hosts still do not
    block each other) and its reserved hostnames join its ``hostnames``. The
    view is for checks and allocation only; it is never written.
    """
    view = layout.HostState(state)
    view.unreadable = getattr(state, "unreadable", frozenset())
    hosts = dict(state.get("hosts") or {})
    for key, record in list(hosts.items()):
        if key == target_key:
            continue
        held = held_reservations(record)
        if not held:
            continue
        merged = dict(record)
        names = {name for name in map(_normal_hostname, record.get("hostnames") or []) if name}
        for reservation in held:
            names |= {name for name in reservation.get("hostnames") or [] if isinstance(name, str)}
        merged["hostnames"] = sorted(names)
        hosts[key] = merged
        ports = set()
        for index, reservation in enumerate(held):
            port = reservation.get("loopback_port")
            if type(port) is not int or port == record.get("loopback_port") or port in ports:
                continue
            ports.add(port)
            synthetic = {"loopback_port": port}
            machine = reservation.get("machine_identity")
            if isinstance(machine, str):
                synthetic["hosting_operation"] = {"evidence": {"machine_identity": machine}}
            hosts[f"{key}#reserved" + (f".{index}" if index else "")] = synthetic
    try:
        from sandbox.hosting import stack_registry
        stacks = stack_registry.read().get("stacks") or {}
    except Exception:
        stacks = {}
    if isinstance(stacks, dict):
        for stack_id, stack in stacks.items():
            if not isinstance(stack, dict):
                continue
            s_remote = stack.get("remote")
            s_project = stack.get("project")
            s_env = stack.get("environment")
            stack_key = (f"{s_remote}/{s_project}/{s_env}"
                         if all(isinstance(v, str) and v for v in (s_remote, s_project, s_env))
                         else None)
            if stack_key == target_key:
                continue
            existing = hosts.get(stack_key) if stack_key else None
            existing_port = existing.get("loopback_port") if isinstance(existing, dict) else None
            for port in (stack.get("ports") or {}).values():
                if type(port) is not int or not 1 <= port <= 65535 or port == existing_port:
                    continue
                synthetic = {"loopback_port": port}
                if isinstance(existing, dict):
                    machine = ((existing.get("hosting_operation") or {}).get("evidence") or {}).get("machine_identity")
                    if isinstance(machine, str):
                        synthetic["hosting_operation"] = {"evidence": {"machine_identity": machine}}
                hosts[f"{stack_key or stack_id}#stack-port.{port}"] = synthetic
    view["hosts"] = hosts
    return view


def reserved_hostnames(state: dict, target_key: str | None = None) -> dict[str, str]:
    """Each hostname a pending (or superseded) reservation holds, and its target.

    ``target_key``'s own reservations are left out.
    """
    names: dict[str, str] = {}
    for key, record in sorted((state.get("hosts") or {}).items()):
        if key == target_key:
            continue
        for reservation in held_reservations(record):
            for name in map(_normal_hostname, reservation.get("hostnames") or ()):
                if name:
                    names.setdefault(name, key)
    return names


def in_flight_hostname_owner(state: dict, target_key: str, hostnames) -> str | None:
    """Another target whose pending reservation holds one of ``hostnames``."""
    wanted = {name for name in map(_normal_hostname, hostnames or ()) if name}
    held = reserved_hostnames(state, target_key)
    owners = sorted({held[name] for name in wanted if name in held})
    return owners[0] if owners else None


def zone_dependents(state: dict, zone_name: str | None, target_key: str) -> list[str]:
    """Other targets with a saved or reserved hostname in ``zone_name``.

    A zone's SSL mode is shared by every target in it, so an apply that
    switched the zone to ``strict`` may restore the old mode only when none of
    these exist. Unknown zone names count as dependents, and so does any
    target partition that could not be read: its hostnames are unknown, so it
    may need the zone strict.
    """
    zone = _normal_hostname(zone_name)
    hosts = state.get("hosts") or {}
    found = []
    unreadable = getattr(state, "unreadable", None) or frozenset()
    if any(digest != layout.digest16(target_key) for digest in unreadable):
        found.append(UNREADABLE_DEPENDENT)
    if zone is None:
        return found + sorted(key for key in hosts if key != target_key)
    for key, record in sorted(hosts.items()):
        if key == target_key or not isinstance(record, dict):
            continue
        names = {name for name in map(_normal_hostname, record.get("hostnames") or ()) if name}
        for row in record.get("records") or []:
            if isinstance(row, dict):
                names |= {name for name in map(_normal_hostname, (
                    row.get("hostname"), row.get("name"))) if name}
        for reservation in held_reservations(record):
            names |= {name for name in map(_normal_hostname, reservation.get("hostnames") or ())
                      if name}
        if any(name == zone or name.endswith("." + zone) for name in names):
            found.append(key)
    return found


def reservation_release_allowed(reservation, fresh_record, proof) -> bool:
    """Whether a failed apply may drop its reservation (decision 0001, spec 054).

    Only authoritative pre-effect proof frees a claim: admission refused
    before acceptance, or a delivery record that proves ``effects_started`` is
    False. Both also need the reservation to still be this exact one and the
    record's generation and hosting operation to be unchanged since it was
    made. An unknown acceptance, a lost reply, missing evidence or a fenced
    record keeps the reservation in place until recovery settles it.
    """
    if not isinstance(reservation, dict) or not isinstance(proof, dict):
        return False
    if not isinstance(fresh_record, dict) or pending_reservation(fresh_record) != reservation:
        return False
    if fresh_record.get("recovery_uncertainty") or fresh_record.get("active_operation"):
        return False
    if (fresh_record.get("generation") != reservation.get("generation")
            or _digest(fresh_record.get("hosting_operation")) != reservation.get("operation_digest")):
        return False
    admission = proof.get("admission")
    if admission == "refused":
        return True
    return admission == "not_accepted" and proof.get("effects_started") is False


class RecoveryRepository:
    def __init__(self, state_path: str | Path | None = None,
                 lock_dir: str | Path | None = None) -> None:
        raw_state = Path(state_path or (RUNTIME_DIR / "hosts.json")).expanduser()
        raw_locks = Path(lock_dir or (RUNTIME_DIR / "hosting" / "locks")).expanduser()
        self.state_path = raw_state.absolute()
        self.lock_dir = raw_locks.absolute()

    @property
    def partition(self) -> layout.PartitionStore:
        """Per-target files of converted remotes, beside the legacy document."""
        return layout.PartitionStore(self.state_path.parent)

    def load(self) -> dict:
        try:
            loaded = self.state_path.exists() or self.state_path.is_symlink()
            return layout.compose(self._load_legacy(), self.partition, legacy_loaded=loaded)
        except layout.TargetStateError:
            raise ValueError("invalid managed-host state format") from None

    def _load_legacy(self) -> dict:
        if not self.state_path.exists() and not self.state_path.is_symlink():
            return {"version": 1, "hosts": {}}
        self._ensure_state_parent(create=False)
        descriptor = self._open_owned_file(self.state_path, create=False,
                                           label="managed-host state")
        try:
            with os.fdopen(descriptor, "r") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            raise ValueError("invalid managed-host state format") from None
        # Feature 047 upgrades this shared document to v2. Recovery owns only
        # its fields inside each host record, so sibling image state remains
        # opaque and cannot become recovery authority.
        if value.get("version") not in {1, 2} or not isinstance(value.get("hosts"), dict):
            raise ValueError("invalid managed-host state format")
        return value

    def read_trace_activation_nested(self, target_key: str | None, *, budget,
                                     request_id=None, remote=None, environment=None) -> dict | None:
        """Bounded read of owner-validated activation state; no migration or locks."""
        budget.check()
        if not self.state_path.exists() and not self.state_path.is_symlink():
            state = {"version": 1, "hosts": {}}
        else:
            state = self._read_bounded_legacy(budget)
        try:
            state = layout.compose(state, self.partition)
        except layout.TargetStateError:
            raise ValueError("owner_record_invalid") from None
        if target_key is not None and layout.target_unreadable(state, target_key):
            raise ValueError("owner_record_invalid")
        budget.check()
        return self._trace_lookup(state, target_key, budget, request_id=request_id,
                                  remote=remote, environment=environment)

    def _read_bounded_legacy(self, budget) -> dict:
        self._ensure_state_parent(create=False)
        descriptor = self._open_owned_file(self.state_path, create=False,
                                           label="managed-host state")
        maximum = 8 * 1024 * 1024
        with os.fdopen(descriptor, "rb") as handle:
            if os.fstat(handle.fileno()).st_size > maximum:
                raise ValueError("owner_record_oversized")
            chunks = []
            size = 0
            while size <= maximum:
                budget.check()
                chunk = handle.read(min(65536, maximum + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            if size > maximum:
                raise ValueError("owner_record_oversized")
        budget.check()
        state = json.loads(b"".join(chunks))
        budget.check()
        if (type(state) is not dict or type(state.get("version")) is not int
                or state["version"] not in {1, 2} or type(state.get("hosts")) is not dict):
            raise ValueError("owner_record_invalid")
        return state

    @staticmethod
    def _trace_lookup(state: dict, target_key, budget, *, request_id, remote, environment):
        from sandbox.hosting.images.activation.repository import decode_activation_state
        if target_key is None:
            # A diagnostic lookup may recover the original native key from
            # retained state. It never resolves today's project manifest.
            if not all(isinstance(v, str) and v for v in (request_id, remote, environment)):
                return None
            if len(state['hosts']) > 640:
                raise ValueError('owner_record_oversized')
            matches = []
            for key, candidate in state['hosts'].items():
                budget.check()
                if (not isinstance(key, str) or len(key.split('/')) != 3
                        or key.split('/')[0] != remote or key.split('/')[2] != environment):
                    continue
                if not isinstance(candidate, dict):
                    raise ValueError('owner_record_invalid')
                raw = candidate.get('image_activation')
                if raw is None:
                    continue
                checked = decode_activation_state(raw)
                active = checked['active']
                if (request_id in checked['results'] or request_id in checked['tombstones']
                        or (active is not None and active['request_id'] == request_id)):
                    matches.append(checked)
            budget.check()
            if len(matches) > 1:
                raise ValueError('owner_binding_conflict')
            return matches[0] if matches else None
        record = state["hosts"].get(target_key)
        if record is None:
            return None
        if type(record) is not dict:
            raise ValueError("owner_record_invalid")
        nested = record.get("image_activation")
        result = None if nested is None else decode_activation_state(nested)
        budget.check()
        return result

    def read_activation_nested(self, target_key: str) -> dict | None:
        """Pure owner read; no activation transaction or mutation locks."""
        from sandbox.hosting.images.activation.repository import decode_activation_state
        record = self.load()["hosts"].get(target_key)
        if record is None:
            return None
        if not isinstance(record, dict):
            raise ValueError("recovery_receipt_invalid")
        nested = record.get("image_activation")
        return None if nested is None else decode_activation_state(nested)

    def read_delivery_projection(self, target_key: str, request_id: str | None = None) -> dict:
        """Read bounded nonsecret ordinary authority without changing owner state."""
        from .models import canonical_digest
        empty = {"schema_version": 1, "state": "missing", "reason": "authority_missing",
                 "generation": None, "admission": None, "active_owner": None,
                 "uncertainty": None, "recovery_results": []}
        state = self.load()
        record = state["hosts"].get(target_key)
        if record is None:
            return empty
        # target validates only this transient owner snapshot; it never persists.
        record = self.target(state, target_key)
        result = {**empty, "generation": record["generation"],
                  "active_owner": record.get("active_operation"),
                  "uncertainty": record.get("recovery_uncertainty")}
        result["recovery_results"] = [{key: item[key] for key in (
            "schema_version", "ok", "request_id", "request_digest", "original", "target",
            "generation", "result_family", "result_class", "action", "effect_scope",
            "evidence", "completed_at")}
            for item in record.get("recovery_attempts", [])
            if request_id is None or (item.get("original") or {}).get("request_id") == request_id
            or item.get("request_id") == request_id][-16:]
        operation = record.get("hosting_operation")
        if operation is None:
            return result
        if (not isinstance(operation, dict) or operation.get("schema_version") != 1
                or operation.get("accepted_before_effects") is not True):
            return {**result, "state": "unsupported", "reason": "legacy_authority"}
        if request_id is not None and operation.get("request_id") != request_id:
            return result
        admission = self._delivery_admission(operation, request_id)
        if admission is None:
            return {**result, "state": "unsupported", "reason": "legacy_authority"}
        return {**result, "state": "known", "reason": None, "admission": admission}

    def _delivery_admission(self, operation, request_id=None):
        from .models import canonical_digest
        if (not isinstance(operation, dict) or operation.get("schema_version") != 1
                or operation.get("accepted_before_effects") is not True):
            return None
        if request_id is not None and operation.get("request_id") != request_id:
            return None
        if (len(json.dumps(operation, ensure_ascii=True).encode()) > MAX_RECEIPT_BYTES
                or operation.get("digest") != canonical_digest({
                    key: value for key, value in operation.items() if key != "digest"})):
            raise ValueError("recovery_receipt_invalid")
        source, evidence, target = (operation.get(name) for name in ("source", "evidence", "target"))
        if not all(isinstance(value, dict) for value in (source, evidence, target)):
            raise ValueError("recovery_receipt_invalid")
        for field in ("job_id", "request_id", "project_identity"):
            if not self._valid_id(operation.get(field)):
                raise ValueError("recovery_receipt_invalid")
        if 'invocation_root_digest' in operation and not self._valid_digest(operation['invocation_root_digest']):
            raise ValueError('recovery_receipt_invalid')
        for field in ("digest", "project_root_digest"):
            if not self._valid_digest(operation.get(field)):
                raise ValueError("recovery_receipt_invalid")
        for field in ("remote", "project", "environment"):
            if not self._valid_id(target.get(field)):
                raise ValueError("recovery_receipt_invalid")
        if (type(operation.get("starting_generation")) is not int or operation["starting_generation"] < 0
                or type(operation.get("accepted_at")) is not int or operation["accepted_at"] <= 0
                or source.get("clean") is not True
                or not isinstance(source.get("commit"), str)
                or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", source["commit"]) is None
                or not self._valid_digest(source.get("identity"))):
            raise ValueError("recovery_receipt_invalid")
        safe_evidence = {}
        for field in ("host_identity", "runtime_identity", "source_identity", "config_digest",
                      "manifest_digest", "edge_intent_digest", "phase_receipt_digest"):
            value = evidence.get(field)
            if (field != "phase_receipt_digest" or value is not None) and not self._valid_digest(value):
                raise ValueError("recovery_receipt_invalid")
            safe_evidence[field] = value
        from .models import validate_edge_intent, validate_source_artifact
        artifact = None
        try:
            if 'artifact' in source:
                artifact = validate_source_artifact(source['artifact'], source['commit'])
            edge = validate_edge_intent(evidence.get("edge_intent"))
        except (TypeError, ValueError):
            raise ValueError("recovery_receipt_invalid") from None
        if (canonical_digest(edge) != safe_evidence["edge_intent_digest"]
                or ((evidence.get('source_revision') is not None
                     and evidence.get('source_revision') != artifact['revision'])
                    if artifact is not None else evidence.get("source_revision") != source["commit"])
                or evidence.get("source_clean") is not True
                or source.get("state_identity") != safe_evidence["source_identity"]
                or any(not evidence.get(key) for key in (
                    "secret_binding_metadata_id", "secret_binding_revision", "secret_binding_key_version"))):
            raise ValueError("recovery_receipt_invalid")
        identity = evidence.get("machine_identity")
        if not isinstance(identity, str) or re.fullmatch(r"[0-9a-f]{24}", identity) is None:
            raise ValueError("recovery_receipt_invalid")
        safe_evidence["machine_identity"] = identity
        admission = {field: operation[field] for field in (
            "job_id", "request_id", "project_identity", "project_root_digest",
            "starting_generation", "accepted_at", "accepted_before_effects", "digest")}
        admission.update(source_schema=2 if artifact is not None else 1, target={key: target[key] for key in (
            "remote", "project", "environment")}, source={key: source[key] for key in (
            "clean", "commit", "identity")}, evidence=safe_evidence,
            authority_reference={"kind": "hosting_operation", "digest": operation["digest"]})
        if artifact is not None:
            admission['source']['artifact'] = artifact
        if 'invocation_root_digest' in operation:
            admission['invocation_root_digest'] = operation['invocation_root_digest']
        return admission

    def read_exact_delivery_admission(self, target_key, *, budget, require_idle=False):
        """Read only one recorded admission, without recovery/history projection.

        Conversion selects the authoritative owner document. No file scan,
        migration, target lock creation or runtime/source validation occurs.
        """
        parts = target_key.split('/')
        if len(parts) != 3 or not all(self._valid_id(item) for item in parts):
            raise ValueError('owner_binding_invalid')
        def bounded_json(path, maximum):
            budget.check()
            fd = self._open_owned_file(path, create=False, label='delivery binding')
            with os.fdopen(fd, 'rb') as handle:
                if os.fstat(handle.fileno()).st_size > maximum:
                    raise ValueError('owner_record_oversized')
                raw = handle.read(maximum + 1)
            budget.check()
            if len(raw) > maximum:
                raise ValueError('owner_record_oversized')
            value = json.loads(raw)
            budget.check()
            return value
        conversion_path = self.partition.conversion_path
        conversion = (bounded_json(conversion_path, 1024 * 1024)
                      if conversion_path.exists() or conversion_path.is_symlink()
                      else {'version': 1, 'remotes': {}})
        if (type(conversion) is not dict or type(conversion.get('version')) is not int
                or conversion['version'] != 1 or type(conversion.get('remotes')) is not dict):
            raise ValueError('owner_record_invalid')
        selected = conversion['remotes'].get(parts[0])
        state = selected.get('state') if isinstance(selected, dict) else None
        if selected is not None and state not in (layout.CONVERTED, layout.IN_PROGRESS):
            raise ValueError('owner_record_invalid')
        if state == layout.IN_PROGRESS:
            raise ValueError('owner_binding_unavailable')
        if state == layout.CONVERTED:
            path = self.partition.path_for(target_key)
            if not path.exists() and not path.is_symlink():
                return None
            value = bounded_json(path, 2 * 1024 * 1024)
            if (not isinstance(value, dict) or value.get('version') != 2
                    or value.get('state_key') != target_key):
                raise ValueError('owner_record_invalid')
            record = value.get('record')
        else:
            if not self.state_path.exists() and not self.state_path.is_symlink():
                return None
            record = self._read_bounded_legacy(budget)['hosts'].get(target_key)
        budget.check()
        if record is None:
            return None
        if not isinstance(record, dict):
            raise ValueError('owner_record_invalid')
        if require_idle:
            from sandbox.hosting.host_exec import busy_reason
            if busy_reason(record, None) is not None:
                raise ValueError('owner_source_custody_unavailable')
        operation = record.get('hosting_operation')
        if operation is None:
            return None
        admission = self._delivery_admission(operation)
        budget.check()
        if admission is not None and admission['target'] != dict(zip(('remote', 'project', 'environment'), parts)):
            raise ValueError('owner_binding_invalid')
        return admission

    def read_committed_admission(self, target_key: str, expected_digest: str,
                                 request_id: str | None = None) -> dict:
        """Read back exact committed authority; absence never clears a fence."""
        result = self.read_delivery_projection(target_key, request_id)
        if result["admission"] is None or result["admission"]["digest"] != expected_digest:
            raise ValueError("recovery_receipt_unavailable")
        return result

    @contextmanager
    def target_lock(self, target_key: str, *, timeout_seconds: float = 30):
        with self.effect_lock(target_key, timeout_seconds=timeout_seconds):
            with self.state_lock(timeout_seconds=timeout_seconds):
                yield

    @contextmanager
    def effect_lock(self, target_key: str, *, timeout_seconds: float = 30):
        digest = hashlib.sha256(target_key.encode()).hexdigest()
        self._ensure_owned_directory(self.lock_dir)
        path = self.lock_dir / f"{digest}.lock"
        # hosts.json is one shared document. Hold its transaction lock for the
        # whole read/modify/write interval so different targets cannot replace
        # each other's state from stale snapshots.
        descriptor = self._open_owned_file(path, create=True, label="recovery effect lock")
        deadline = time.monotonic() + timeout_seconds
        try:
            self._acquire(descriptor, deadline)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    @contextmanager
    def zone_ssl_lock(self, zone_id: str, *, timeout_seconds: float = 120):
        """Serialize one Cloudflare zone's SSL mode read, change and restore.

        Lock order (decision 0001): target lock, registration lock, broker
        lock, zone SSL lock, then ``state.lock`` innermost. Never take it
        while ``state.lock`` is held.
        """
        if not isinstance(zone_id, str) or not zone_id:
            raise ValueError("zone SSL lock needs a zone id")
        digest = hashlib.sha256(zone_id.encode()).hexdigest()
        self._ensure_owned_directory(self.lock_dir)
        path = self.lock_dir / f"zone-ssl-{digest}.lock"
        descriptor = self._open_owned_file(path, create=True, label="zone SSL lock")
        deadline = time.monotonic() + timeout_seconds
        try:
            self._acquire(descriptor, deadline)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def zone_strict_dependents(self, zone_name: str | None, target_key: str, *,
                               timeout_seconds: float = 30) -> list[str]:
        """Fresh ``zone_dependents`` read under a brief state lock."""
        with self.state_lock(timeout_seconds=timeout_seconds):
            return zone_dependents(self.load(), zone_name, target_key)

    @contextmanager
    def state_lock(self, *, timeout_seconds: float = 30):
        self._ensure_owned_directory(self.lock_dir)
        path = self.lock_dir / "state.lock"
        descriptor = self._open_owned_file(path, create=True, label="recovery state lock")
        deadline = time.monotonic() + timeout_seconds
        try:
            self._acquire(descriptor, deadline)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    @staticmethod
    def _acquire(descriptor: int, deadline: float) -> None:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("operation_busy")
                time.sleep(0.02)

    @staticmethod
    def _owned_mode(info: os.stat_result, *, directory: bool) -> bool:
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        return (expected_type(info.st_mode) and info.st_uid == os.geteuid() and
                stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600) and
                (info.st_nlink >= 1 if directory else info.st_nlink == 1))

    @staticmethod
    def _walk_existing_parents(path: Path) -> None:
        """Reject every symlink/non-directory before creating a managed child."""
        absolute = path.absolute()
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if not current.exists() and not current.is_symlink():
                return
            try:
                info = current.lstat()
            except OSError:
                raise ValueError("recovery parent path is unsafe") from None
            if (stat.S_ISLNK(info.st_mode) and
                    str(current) in {"/var", "/tmp"} and info.st_uid == 0):
                # Canonical macOS compatibility aliases. User-controlled
                # symlinked parents remain strictly non-authorizing.
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("recovery parent path is unsafe")

    def _ensure_state_parent(self, *, create: bool) -> None:
        path = self.state_path.parent
        self._walk_existing_parents(path)
        if not path.exists():
            if not create:
                raise ValueError("managed-host state parent is unsafe")
            self._ensure_owned_directory(path)
            return
        info = path.lstat()
        # Existing Sandbox runtime directories historically use 0755. They are
        # compatible when controller-owned and not group/world writable; the
        # managed file itself remains exact owner-only 0600.
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or
                stat.S_IMODE(info.st_mode) & 0o022):
            raise ValueError("managed-host state parent is unsafe")

    def _ensure_owned_directory(self, path: Path) -> None:
        self._walk_existing_parents(path)
        if path.exists() or path.is_symlink():
            try:
                info = path.lstat()
            except OSError:
                raise ValueError("recovery lock directory is unsafe") from None
            if not self._owned_mode(info, directory=True):
                raise ValueError("recovery lock directory is unsafe")
            return
        parent = path.parent
        if parent != path and not parent.exists():
            self._ensure_owned_directory(parent)
        created = False
        try:
            path.mkdir(mode=0o700)
            created = True
        except FileExistsError:
            pass
        info = path.lstat()
        if not self._owned_mode(info, directory=True):
            raise ValueError("recovery lock directory is unsafe")
        if created:
            parent = os.open(
                path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(parent)
            finally:
                os.close(parent)

    def _open_owned_file(self, path: Path, *, create: bool, label: str) -> int:
        existed = path.exists() or path.is_symlink()
        flags = os.O_RDWR if create else os.O_RDONLY
        flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        try:
            descriptor = os.open(path, flags, 0o600)
        except OSError:
            raise ValueError(f"{label} is unsafe") from None
        try:
            info = os.fstat(descriptor)
            if not self._owned_mode(info, directory=False):
                raise ValueError(f"{label} is unsafe")
            if create and not existed:
                os.fsync(descriptor)
                parent = os.open(
                    path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                    getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def target(self, state: dict, target_key: str) -> dict:
        if layout.target_unreadable(state, target_key):
            raise ValueError("invalid managed-host state format")
        record = state["hosts"].setdefault(target_key, {})
        generation = record.setdefault("generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise ValueError("invalid hosting generation")
        attempts = record.setdefault("recovery_attempts", [])
        tombstones = record.setdefault("recovery_tombstones", {})
        if not isinstance(attempts, list) or len(attempts) > MAX_ATTEMPTS:
            raise ValueError("invalid recovery attempt state")
        if not isinstance(tombstones, dict) or len(tombstones) > MAX_TOMBSTONES:
            raise ValueError("invalid recovery tombstone state")
        attempts[:] = [self._validated_terminal(item, tombstone=False)
                       for item in attempts]
        validated_tombstones = {}
        for identity, item in tombstones.items():
            safe = self._validated_terminal(item, tombstone=True)
            if identity != safe["request_id"]:
                raise ValueError("invalid recovery tombstone state")
            validated_tombstones[identity] = safe
        record["recovery_tombstones"] = tombstones = validated_tombstones
        ids = [item["request_id"] for item in attempts]
        if len(ids) != len(set(ids)) or set(ids) & set(tombstones):
            raise ValueError("duplicate recovery identity")
        terminals = [*attempts, *tombstones.values()]
        if any((item["result_family"] == "success" and
                item["generation"]["resulting"] > generation) or
               (item["result_class"] == "effect_unknown" and
                item["generation"]["resulting"] != generation)
               for item in terminals):
            raise ValueError("invalid recovery terminal generation")
        uncertainty = record.get("recovery_uncertainty")
        if uncertainty is not None and not self._valid_uncertainty(uncertainty):
            raise ValueError("invalid recovery uncertainty")
        active = record.get("active_operation")
        if active is not None and not self._valid_active(active):
            raise ValueError("invalid active recovery operation")
        if active is not None and active["expected_generation"] != generation:
            raise ValueError("invalid active recovery operation")
        terminal_ids = {item["request_id"] for item in terminals}
        terminal_digests = {item["request_digest"] for item in terminals}
        provisional = record.get("recovery_provisional")
        if provisional is not None and not self._valid_provisional(provisional):
            raise ValueError("invalid recovery provisional state")
        if provisional is not None and provisional["expected_generation"] != generation:
            raise ValueError("invalid recovery provisional state")
        if provisional is not None and (
                provisional["request_id"] in terminal_ids or
                provisional["request_digest"] in terminal_digests):
            raise ValueError("invalid recovery provisional state")
        if active is not None and (
                active["request_id"] in terminal_ids or
                active["request_digest"] in terminal_digests):
            raise ValueError("invalid active recovery operation")
        provisional_phase = (isinstance(active, dict) and
                             active.get("phase") == "reconciliation_provisional")
        if provisional_phase != (provisional is not None):
            raise ValueError("invalid recovery provisional state")
        if provisional_phase and (
                provisional.get("request_id") != active.get("request_id") or
                provisional.get("request_digest") != active.get("request_digest") or
                provisional.get("expected_generation") !=
                active.get("expected_generation")):
            raise ValueError("invalid recovery provisional state")
        if active is not None and uncertainty is not None:
            raise ValueError("invalid recovery uncertainty")
        if uncertainty is not None:
            terminal = next((item for item in [*attempts, *tombstones.values()]
                             if item["request_id"] == uncertainty["request_id"]), None)
            if (terminal is None or terminal["request_digest"] != uncertainty["request_digest"] or
                    terminal["result_class"] != "effect_unknown" or
                    terminal["generation"]["resulting"] != uncertainty["generation"]):
                raise ValueError("invalid recovery uncertainty")
        return record

    @classmethod
    def _validated_terminal(cls, value: object, *, tombstone: bool) -> dict:
        """Return the exact safe replay schema; persisted extras never escape."""
        required = {"ok", "schema_version", "action", "result_family", "result_class",
                    "request_id", "request_digest", "original", "target", "generation",
                    "effect_scope", "evidence", "phases", "completed_at"}
        optional = {"accepted_at", "started_at"}
        if tombstone:
            required.add("effect_unknown")
        try:
            encoded = json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        except (TypeError, ValueError):
            raise ValueError("invalid recovery tombstone state" if tombstone else
                             "invalid recovery attempt state") from None
        if (not isinstance(value, dict) or not required <= set(value) or
                set(value) - required - optional or len(encoded) > MAX_RECEIPT_BYTES):
            raise ValueError("invalid recovery tombstone state" if tombstone else
                             "invalid recovery attempt state")
        action = value.get("action")
        scope = value.get("effect_scope")
        expected_scope = {RecoveryAction.OBSERVE_RECONCILE.value: "receipt_only",
                          RecoveryAction.CONTINUE_EDGE.value: "edge_only"}.get(action)
        family = value.get("result_family")
        result_class = value.get("result_class")
        original = value.get("original")
        target = value.get("target")
        generation = value.get("generation")
        evidence = value.get("evidence")
        phases = value.get("phases")
        timestamps = [value.get("completed_at")]
        timestamps.extend(value[name] for name in optional if name in value)
        valid_success = ((action == RecoveryAction.OBSERVE_RECONCILE.value and
                          result_class == "observation_reconciled") or
                         (action == RecoveryAction.CONTINUE_EDGE.value and
                          result_class == "edge_only_completed"))
        valid_effect_unknown = (action == RecoveryAction.CONTINUE_EDGE.value and
                                family == "uncertain" and result_class == "effect_unknown")
        expected_family = (
            "success" if result_class in {"observation_reconciled", "edge_only_completed"}
            else "uncertain" if result_class == "effect_unknown"
            else "failed" if result_class in {
                "observation_failed", "edge_failed", "persistence_failed"}
            else "refused")
        valid = (
            value.get("schema_version") == 1 and expected_scope == scope and
            family in RESULT_FAMILIES and result_class in RESULT_CLASSES and
            family == expected_family and
            value.get("ok") is (family == "success") and
            cls._valid_id(value.get("request_id")) and
            cls._valid_digest(value.get("request_digest")) and
            isinstance(original, dict) and set(original) == {"job_id", "request_id"} and
            cls._valid_id(original.get("job_id")) and cls._valid_id(original.get("request_id")) and
            isinstance(target, dict) and set(target) == {"remote", "project", "environment"} and
            all(cls._valid_id(target.get(name)) for name in target) and
            isinstance(generation, dict) and set(generation) == {"expected", "resulting"} and
            all(isinstance(generation.get(name), int) and
                not isinstance(generation.get(name), bool) and generation[name] >= 0
                for name in generation) and
            isinstance(evidence, dict) and set(evidence) == {"id", "complete", "expires_at"} and
            (evidence.get("id") is None or cls._valid_digest(evidence.get("id"))) and
            evidence.get("complete") is (evidence.get("id") is not None) and
            (evidence.get("expires_at") is None or
             (isinstance(evidence.get("expires_at"), int) and
              not isinstance(evidence.get("expires_at"), bool) and
              evidence.get("expires_at") >= 0)) and
            isinstance(phases, list) and len(phases) <= MAX_PHASES and
            all(isinstance(item, dict) and set(item) == {"phase", "state"} and
                cls._valid_id(item.get("phase")) and cls._valid_id(item.get("state"))
                for item in phases) and
            all(isinstance(item, int) and not isinstance(item, bool) and item >= 0
                for item in timestamps) and
            (("accepted_at" in value) == ("started_at" in value)) and
            ((family == "success" and valid_success and
              generation["resulting"] == generation["expected"] + 1 and
              evidence.get("id") is not None) or
             (family != "success" and result_class not in {
                 "observation_reconciled", "already_reconciled", "edge_only_completed"} and
              generation["resulting"] == generation["expected"])) and
            (family == "uncertain") is valid_effect_unknown)
        if tombstone:
            valid = valid and value.get("effect_unknown") is (result_class == "effect_unknown") and not phases
        if not valid:
            raise ValueError("invalid recovery tombstone state" if tombstone else
                             "invalid recovery attempt state")
        safe = {name: value[name] for name in required | optional if name in value}
        return json.loads(json.dumps(
            safe, sort_keys=True, separators=(",", ":"), ensure_ascii=True))

    @staticmethod
    def _valid_uncertainty(value: object) -> bool:
        required = {"schema_version", "request_id", "request_digest", "action",
                    "generation", "effect_scope"}
        return (isinstance(value, dict) and set(value) == required and
                value.get("schema_version") == 1 and
                RecoveryRepository._valid_id(value.get("request_id")) and
                RecoveryRepository._valid_digest(value.get("request_digest")) and
                value.get("action") == RecoveryAction.CONTINUE_EDGE.value and
                isinstance(value.get("generation"), int) and
                not isinstance(value.get("generation"), bool) and
                value.get("generation") >= 0 and value.get("effect_scope") == "edge_only")

    @staticmethod
    def _valid_active(value: object) -> bool:
        if (not isinstance(value, dict) or value.get("schema_version") != 1 or
                not RecoveryRepository._valid_id(value.get("request_id")) or
                not RecoveryRepository._valid_digest(value.get("request_digest")) or
                value.get("action") not in {item.value for item in RecoveryAction}):
            return False
        generation = value.get("expected_generation")
        if (not isinstance(generation, int) or isinstance(generation, bool) or
                generation < 0):
            return False
        action = value.get("action")
        phase = value.get("phase")
        entered = value.get("effect_entered")
        required = {"schema_version", "request_id", "request_digest", "action",
                    "expected_generation", "accepted_at", "started_at", "phase",
                    "effect_entered"}
        if phase == "effect_entered":
            required.add("effect_entered_at")
        if set(value) != required or any(
                not isinstance(value.get(name), int) or
                isinstance(value.get(name), bool) or value.get(name) < 0
                for name in ("accepted_at", "started_at")):
            return False
        if ("effect_entered_at" in required and
                (not isinstance(value.get("effect_entered_at"), int) or
                 isinstance(value.get("effect_entered_at"), bool) or
                 value.get("effect_entered_at") < 0)):
            return False
        return ((action == RecoveryAction.OBSERVE_RECONCILE.value and
                 phase in {"observation_pending", "reconciliation_provisional"} and
                 entered is False) or
                (action == RecoveryAction.CONTINUE_EDGE.value and
                 ((phase == "edge_pending" and entered is False) or
                  (phase == "effect_entered" and entered is True))))

    @staticmethod
    def _valid_id(value: object) -> bool:
        return (isinstance(value, str) and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", value) is not None)

    @staticmethod
    def _valid_digest(value: object) -> bool:
        return (isinstance(value, str) and
                re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None)

    @staticmethod
    def _valid_provisional(value: object) -> bool:
        generation = value.get("expected_generation") if isinstance(value, dict) else None
        created = value.get("created_at") if isinstance(value, dict) else None
        required = {"schema_version", "request_id", "request_digest",
                    "operation_digest", "evidence_id", "expected_generation",
                    "authorizing", "created_at"}
        return (isinstance(value, dict) and set(value) == required and
                value.get("schema_version") == 1 and
                RecoveryRepository._valid_id(value.get("request_id")) and
                RecoveryRepository._valid_digest(value.get("request_digest")) and
                RecoveryRepository._valid_digest(value.get("operation_digest")) and
                RecoveryRepository._valid_digest(value.get("evidence_id")) and
                isinstance(generation, int) and not isinstance(generation, bool) and
                generation >= 0 and value.get("authorizing") is False and
                isinstance(created, int) and not isinstance(created, bool) and created >= 0 and
                len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()) <= 2048)

    @classmethod
    def replay(cls, record: dict, request: RecoveryRequest) -> dict | None:
        for attempt in record.get("recovery_attempts", []):
            if attempt.get("request_id") == request.request_id:
                attempt = cls._validated_terminal(attempt, tombstone=False)
                if attempt.get("request_digest") != request.digest:
                    raise ValueError("binding_mismatch")
                return cls._public_terminal(attempt)
        tombstone = (record.get("recovery_tombstones") or {}).get(request.request_id)
        if tombstone is not None:
            tombstone = cls._validated_terminal(tombstone, tombstone=True)
            if tombstone.get("request_digest") != request.digest:
                raise ValueError("binding_mismatch")
            return cls._public_terminal(tombstone)
        return None

    @staticmethod
    def _public_terminal(value: dict) -> dict:
        public = {key: item for key, item in value.items() if key != "effect_unknown"}
        return json.loads(json.dumps(
            public, sort_keys=True, separators=(",", ":"), ensure_ascii=True))

    def begin(self, state: dict, target_key: str, request: RecoveryRequest) -> None:
        record = self.target(state, target_key)
        active = record.get("active_operation")
        if isinstance(active, dict):
            same_observation_resume = (
                request.action is RecoveryAction.OBSERVE_RECONCILE and
                active.get("request_id") == request.request_id and
                active.get("request_digest") == request.digest and
                active.get("action") == request.action.value and
                active.get("phase") == "observation_pending" and
                active.get("effect_entered") is False)
            if same_observation_resume:
                return
            raise ValueError("operation_busy")
        if record["generation"] != request.expected_generation:
            raise ValueError("generation_conflict")
        if (len(record["recovery_attempts"]) >= MAX_ATTEMPTS and
                len(record["recovery_tombstones"]) >= MAX_TOMBSTONES):
            raise ValueError("retention_full")
        now = int(time.time())
        record["active_operation"] = {
            "schema_version": 1,
            "request_id": request.request_id,
            "request_digest": request.digest,
            "action": request.action.value,
            "expected_generation": request.expected_generation,
            "accepted_at": now,
            "started_at": now,
            "phase": ("observation_pending" if
                      request.action is RecoveryAction.OBSERVE_RECONCILE else "edge_pending"),
            "effect_entered": False,
        }
        self._write(state)

    def mark_effect_entered(self, state: dict, target_key: str,
                            request: RecoveryRequest) -> None:
        record = self.target(state, target_key)
        active = record.get("active_operation")
        if (not isinstance(active, dict) or active.get("request_id") != request.request_id or
                active.get("request_digest") != request.digest or
                active.get("action") != RecoveryAction.CONTINUE_EDGE.value or
                active.get("phase") != "edge_pending" or active.get("effect_entered") is not False):
            raise ValueError("operation_busy")
        active["phase"] = "effect_entered"
        active["effect_entered"] = True
        active["effect_entered_at"] = int(time.time())
        self._write(state)

    def provision_reconciliation(self, state: dict, target_key: str,
                                 request: RecoveryRequest, *, operation_digest: str,
                                 evidence_id: str) -> None:
        record = self.target(state, target_key)
        active = record.get("active_operation")
        if (not isinstance(active, dict) or active.get("request_id") != request.request_id or
                active.get("request_digest") != request.digest or
                active.get("action") != RecoveryAction.OBSERVE_RECONCILE.value or
                active.get("phase") != "observation_pending" or
                active.get("effect_entered") is not False or
                record["generation"] != request.expected_generation or
                not self._valid_digest(operation_digest) or
                not self._valid_digest(evidence_id)):
            raise ValueError("operation_busy")
        provisional = {
            "schema_version": 1,
            "request_id": request.request_id,
            "request_digest": request.digest,
            "operation_digest": operation_digest,
            "evidence_id": evidence_id,
            "expected_generation": request.expected_generation,
            "authorizing": False,
            "created_at": int(time.time()),
        }
        record["recovery_provisional"] = provisional
        active["phase"] = "reconciliation_provisional"
        self._write(state)

    def commit(self, state: dict, target_key: str, request: RecoveryRequest,
               result: RecoveryResult, *, receipt: dict | None = None) -> dict:
        record = self.target(state, target_key)
        active = record.get("active_operation")
        if (isinstance(active, dict) and
                (active.get("request_id") != request.request_id or
                 active.get("request_digest") != request.digest)):
            raise ValueError("operation_busy")
        if record["generation"] != request.expected_generation:
            raise ValueError("generation_conflict")
        replay = self.replay(record, request)
        if replay is not None:
            return replay
        payload = result.as_dict()
        if isinstance(active, dict):
            payload["accepted_at"] = active.get("accepted_at")
            payload["started_at"] = active.get("started_at")
        payload["completed_at"] = int(time.time())
        safe = self._validated_terminal(payload, tombstone=False)
        if (safe["request_id"] != request.request_id or
                safe["request_digest"] != request.digest or
                safe["action"] != request.action.value or
                safe["effect_scope"] != request.effect_scope or
                safe["target"] != request.target.as_dict() or
                safe["generation"]["expected"] != request.expected_generation):
            raise ValueError("invalid recovery attempt state")
        if safe["ok"]:
            record["generation"] = safe["generation"]["resulting"]
            if receipt is not None:
                record["recovery_receipt"] = receipt
                record["consumed_observation_authority"] = {
                    "schema_version": 1,
                    "operation_digest": receipt.get("operation_digest"),
                    "request_id": request.request_id,
                    "starting_generation": request.expected_generation,
                    "resulting_generation": safe["generation"]["resulting"],
                }
        if (isinstance(active, dict) and
                active.get("request_id") == request.request_id and
                active.get("request_digest") == request.digest):
            record.pop("recovery_provisional", None)
        if safe["result_class"] == "effect_unknown":
            # A different request must never repeat an effect whose outcome is
            # unknown. Only a future explicit reconciliation authority may
            # clear this target-level fence.
            record["recovery_uncertainty"] = {
                "schema_version": 1,
                "request_id": request.request_id,
                "request_digest": request.digest,
                "action": request.action.value,
                "generation": record["generation"],
                "effect_scope": request.effect_scope,
            }
        record["recovery_attempts"].append(safe)
        while len(record["recovery_attempts"]) > MAX_ATTEMPTS:
            old = record["recovery_attempts"].pop(0)
            if len(record["recovery_tombstones"]) >= MAX_TOMBSTONES:
                raise ValueError("retention_full")
            tombstone = {
                "schema_version": 1,
                "ok": old["result_family"] == "success",
                "request_id": old["request_id"],
                "request_digest": old["request_digest"],
                "action": old["action"],
                "effect_scope": old["effect_scope"],
                "result_family": old["result_family"],
                "result_class": old["result_class"],
                "generation": old["generation"],
                "original": old.get("original"),
                "target": old.get("target"),
                "evidence": old.get("evidence"),
                "phases": [],
                "effect_unknown": old["result_class"] == "effect_unknown",
                "completed_at": old.get("completed_at"),
            }
            for name in ("accepted_at", "started_at"):
                if name in old:
                    tombstone[name] = old[name]
            record["recovery_tombstones"][old["request_id"]] = tombstone
        if (isinstance(active, dict) and
                active.get("request_id") == request.request_id and
                active.get("request_digest") == request.digest):
            record["active_operation"] = None
        self._write(state)
        return self._public_terminal(safe)

    def commit_target(self, target_key: str, record, *, expected=_UNCHECKED,
                      timeout_seconds: float = 30) -> str:
        """Fresh read-and-patch of one target under a brief state lock.

        Only ``target_key``'s record changes; sibling targets and top-level
        keys come from the fresh read, so a stale view cannot replace them.
        ``expected`` is the canonical record this writer last saw; a different
        record on disk is ``generation_conflict``. ``record=None`` removes it.
        Returns the canonical text of what was committed.
        """
        with self.state_lock(timeout_seconds=timeout_seconds):
            fresh = self.load()
            if layout.target_unreadable(fresh, target_key):
                raise ValueError("invalid managed-host state format")
            hosts = fresh.setdefault("hosts", {})
            if expected is not _UNCHECKED and layout.canonical(hosts.get(target_key)) != expected:
                raise ValueError("generation_conflict")
            if record is None:
                hosts.pop(target_key, None)
            else:
                hosts[target_key] = json.loads(json.dumps(record))
            self._write(fresh)
        return layout.canonical(record)

    def target_scoped(self, target_key: str, record, *, timeout_seconds: float = 30):
        """A view of this repository whose ``_write`` commits one target only.

        ``record`` is the target's record as this writer last committed it.
        """
        return _TargetScopedRepository(self, target_key, record,
                                       timeout_seconds=timeout_seconds)

    def finish_reservation(self, target_key: str, reservation: dict, *,
                           succeeded: bool, proof=None, timeout_seconds: float = 30) -> str:
        """Commit or drop an apply reservation under a brief state lock.

        Returns ``committed`` (apply succeeded; the record holds the port and
        names now; any superseded predecessor is settled by that success),
        ``released`` (authoritative pre-effect proof), ``restored`` (released,
        and the unresolved predecessor it superseded holds its claim again),
        ``kept`` (fenced for recovery) or ``absent`` (no longer this
        reservation).
        """
        with self.state_lock(timeout_seconds=timeout_seconds):
            fresh = self.load()
            if layout.target_unreadable(fresh, target_key):
                return "kept"
            hosts = fresh.setdefault("hosts", {})
            record = hosts.get(target_key)
            current = pending_reservation(record)
            if current is None or current.get("operation_id") != reservation.get("operation_id"):
                return "absent"
            if not succeeded:
                if not reservation_release_allowed(reservation, record, proof):
                    return "kept"
                restored = released_reservation(reservation)
                if restored is not None:
                    # Never free a predecessor whose outcome is still unknown.
                    record[RESERVATION_FIELD] = restored
                    self._write(fresh)
                    return "restored"
                if reservation.get("created_record") and set(record) <= {RESERVATION_FIELD}:
                    hosts.pop(target_key)
                    self._write(fresh)
                    return "released"
            record.pop(RESERVATION_FIELD, None)
            self._write(fresh)
            return "committed" if succeeded else "released"

    def target_mutation_port(self, capability: str, *, timeout_seconds: float = 30):
        """Return the shared target owner for one registered capability."""
        return _TargetMutationPort(self, capability, timeout_seconds=timeout_seconds)

    def activation_host_state_port(self):
        """Return the only Feature 051 outer hosts.json transaction port."""
        return _ActivationHostStatePort(self)

    def _write(self, state: dict) -> None:
        try:
            layout.persist(state, self.partition, self._write_legacy)
        except layout.TargetStateError:
            raise ValueError("invalid managed-host state format") from None

    def _write_legacy(self, state: dict) -> None:
        self._ensure_state_parent(create=True)
        if self.state_path.exists() or self.state_path.is_symlink():
            descriptor = self._open_owned_file(
                self.state_path, create=False, label="managed-host state")
            os.close(descriptor)
        descriptor, temporary = tempfile.mkstemp(
            prefix="hosts-", suffix=".json", dir=self.state_path.parent)
        try:
            with os.fdopen(descriptor, "w") as handle:
                json.dump(state, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.state_path)
            parent = os.open(self.state_path.parent, os.O_RDONLY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


class _TargetMutationPort:
    def __init__(self, repository: RecoveryRepository, capability: str,
                 *, timeout_seconds: float = 30) -> None:
        self.repository = repository
        self.capability = capability
        self.capability_revision = target_mutation_capability(capability)
        self.timeout_seconds = timeout_seconds
        self._owned_target = None
        self._ownership_depth = 0

    @contextmanager
    def target_mutation_transaction(self, target_identity: str):
        # Membership was checked before any lock or state path was opened.
        target_mutation_capability(self.capability)
        if self._ownership_depth:
            if self._owned_target != target_identity:
                raise ValueError("operation_busy")
            self._ownership_depth += 1
            try:
                yield self
            finally:
                self._ownership_depth -= 1
            return
        with self.repository.effect_lock(target_identity, timeout_seconds=self.timeout_seconds):
            self._owned_target = target_identity
            self._ownership_depth = 1
            try:
                yield self
            finally:
                self._ownership_depth = 0
                self._owned_target = None


class _TargetScopedRepository:
    """The repository as one target's apply sees it between its brief locks.

    Every attribute is the underlying repository's except ``_write``, which
    commits only this target's record from the given state through
    ``commit_target`` with a generation check against the last commit. It
    never writes another target or a top-level key back from a stale view.
    """

    def __init__(self, repository: RecoveryRepository, target_key: str, record,
                 *, timeout_seconds: float = 30) -> None:
        self._repository = repository
        self._target_key = target_key
        self._baseline = layout.canonical(record)
        self._timeout_seconds = timeout_seconds

    def __getattr__(self, name):
        return getattr(self._repository, name)

    @property
    def target_key(self) -> str:
        return self._target_key

    def _write(self, state: dict) -> None:
        record = (state.get("hosts") or {}).get(self._target_key)
        self._baseline = self._repository.commit_target(
            self._target_key, record, expected=self._baseline,
            timeout_seconds=self._timeout_seconds)


class _ActivationHostStatePort:
    """Narrow nested read/CAS/atomic commit port held under state.lock.

    The activation package provides only a validated nested candidate. This
    object alone loads and writes the outer document and preserves every
    unknown/legacy sibling field.
    """

    def __init__(self, repository: RecoveryRepository) -> None:
        self.repository = repository
        self._state = None
        self._target = None

    @contextmanager
    def atomic_host_state_transaction(self, target_identity: str):
        if self._state is not None:
            raise ValueError("operation_busy")
        with self.repository.state_lock():
            self._state = self.repository.load()
            self._target = target_identity
            try:
                yield self
            finally:
                self._state = None
                self._target = None

    def _record(self, target_identity: str) -> dict:
        if self._state is None or self._target != target_identity:
            raise ValueError("operation_busy")
        hosts = self._state.setdefault("hosts", {})
        record = hosts.setdefault(target_identity, {})
        generation = record.setdefault("generation", 0)
        if type(generation) is not int or generation < 0:
            raise ValueError("generation_conflict")
        return record

    @staticmethod
    def activation_acceptance_receipt(target_identity: str, *, holder: str,
                                      request_id: str, request_digest: str,
                                      proof_digest: str) -> str:
        body = {"target_identity": target_identity, "holder": holder,
                "request_id": request_id, "request_digest": request_digest,
                "proof_digest": proof_digest}
        return "host-acceptance/" + hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def read_activation_nested(self, target_identity: str) -> dict | None:
        record = self._record(target_identity)
        active = record.get("active_operation")
        if isinstance(active, dict) and active.get("action") == "destroy":
            # An unfinished `host destroy` may still be tearing the stack down.
            raise ValueError("operation_busy")
        value = record.get("image_activation")
        if value is None:
            from sandbox.hosting.images.activation.repository import empty_activation_state
            value = empty_activation_state()
            value["generation"] = record["generation"]
        return json.loads(json.dumps(value))

    def compare_and_commit_activation(self, target_identity: str, *, expected_generation: int,
                                      candidate: dict, holder: str, request_id: str,
                                      request_digest: str, proof_digest: str,
                                      acceptance_receipt: str) -> AtomicHostStateEvidence:
        from sandbox.hosting.images.activation.repository import encode_activation_state
        record = self._record(target_identity)
        if record["generation"] != expected_generation:
            raise ValueError("generation_conflict")
        safe = encode_activation_state(candidate)
        if safe["generation"] != expected_generation:
            raise ValueError("generation_conflict")
        active = safe.get("active")
        pin = active.get("proof_pin") if isinstance(active, dict) else None
        if (not isinstance(active, dict) or active.get("holder") != holder or
                active.get("request_id") != request_id or
                active.get("request_digest") != request_digest or
                not isinstance(pin, dict) or pin.get("proof_digest") != proof_digest or
                pin.get("host_acceptance_receipt") != acceptance_receipt):
            raise ValueError("binding_mismatch")
        record["image_activation"] = safe
        self.repository._write(self._state)
        return self._accepted_evidence(holder, request_id, request_digest, proof_digest,
                                       acceptance_receipt)

    def lookup_activation_acceptance(self, target_identity: str, *, holder: str,
                                     request_id: str, request_digest: str,
                                     proof_digest: str) -> AtomicHostStateEvidence:
        record = self._record(target_identity)
        nested = record.get("image_activation") or {}
        active = nested.get("active")
        result = (nested.get("results") or {}).get(request_id)
        if isinstance(result, dict) and isinstance(result.get("result"), dict):
            result = {**result["result"], "holder": result.get("holder"),
                      "proof_pin": result.get("proof_pin")}
        candidate = active if isinstance(active, dict) and active.get("request_id") == request_id else result
        if not isinstance(candidate, dict) or candidate.get("request_digest") != request_digest:
            return self._atomic_evidence(holder, request_id, request_digest, proof_digest,
                                         "absent", None)
        pin = candidate.get("proof_pin") or {}
        receipt = pin.get("host_acceptance_receipt")
        if candidate.get("holder", holder) != holder or pin.get("proof_digest") != proof_digest \
                or not isinstance(receipt, str):
            return self._atomic_evidence(holder, request_id, request_digest, proof_digest,
                                         "ambiguous", None)
        return self._accepted_evidence(holder, request_id, request_digest, proof_digest, receipt)

    def absent_activation_evidence(self, target_identity: str, *, holder: str,
                                   request_id: str, request_digest: str,
                                   proof_digest: str) -> AtomicHostStateEvidence:
        existing = self.lookup_activation_acceptance(
            target_identity, holder=holder, request_id=request_id,
            request_digest=request_digest, proof_digest=proof_digest)
        if existing.state == "accepted":
            return self._atomic_evidence(holder, request_id, request_digest, proof_digest,
                                         "ambiguous", None)
        return self._atomic_evidence(holder, request_id, request_digest, proof_digest,
                                     "absent", None)

    @staticmethod
    def _accepted_evidence(holder, request_id, request_digest, proof_digest, receipt):
        return _ActivationHostStatePort._atomic_evidence(
            holder, request_id, request_digest, proof_digest, "accepted", receipt)

    @staticmethod
    def _atomic_evidence(holder, request_id, request_digest, proof_digest, state, receipt):
        body = {"holder": holder, "activation_request_id": request_id,
                "activation_request_digest": request_digest, "proof_digest": proof_digest,
                "state": state, "acceptance_receipt": receipt}
        return AtomicHostStateEvidence(
            **body, evidence_digest=staging_digest(
                "sandbox.hosting.images.atomic-host-state-evidence.v1", body))

    def validate_atomic_host_state_evidence(self, evidence: object) -> bool:
        if type(evidence) is not AtomicHostStateEvidence:
            return False
        expected = self._atomic_evidence(
            evidence.holder, evidence.activation_request_id,
            evidence.activation_request_digest, evidence.proof_digest,
            evidence.state, evidence.acceptance_receipt)
        return expected == evidence

    def validate_durable_terminal_authority(self, evidence: object) -> bool:
        if type(evidence) is not DurableTerminalAuthorityEvidence:
            return False
        target = self._target
        if target is None:
            return False
        record = self._record(target)
        try:
            from sandbox.hosting.images.activation.repository import decode_activation_state, ActivationRepositoryError
            nested = decode_activation_state(record.get("image_activation"))
        except (TypeError, ValueError, ActivationRepositoryError):
            return False
        terminal = next((item for item in (nested.get("results") or {}).values()
                         if isinstance(item, dict) and isinstance(item.get("result"), dict)
                         and item["result"].get("result_class") != "uncertain"
                         and item["result"].get("transaction_digest") == evidence.terminal_receipt), None)
        if terminal is None:
            settled = next((item for item in nested.get("settlements", {}).values()
                if item["terminal_receipt"]["terminal_digest"] == evidence.terminal_receipt), None)
            if settled is None:
                return False
            pin = settled["proof_pin"]
            terminal = {"proof_pin": pin, "holder": pin["holder"], "proof_digest": pin["proof_digest"]}
        pin = terminal.get("proof_pin")
        return (isinstance(pin, dict) and terminal.get("holder") == evidence.holder
                and terminal.get("proof_digest") == evidence.proof_digest
                and pin.get("holder") == evidence.holder
                and pin.get("proof_digest") == evidence.proof_digest
                and pin.get("host_acceptance_receipt") == evidence.acceptance_receipt)

    def durable_terminal_authority_evidence(self, lease: object, *,
                                            terminal_receipt: str) -> DurableTerminalAuthorityEvidence:
        body = {"holder": lease.holder, "proof_digest": lease.proof_digest,
                "acceptance_receipt": lease.acceptance_receipt,
                "terminal_receipt": terminal_receipt}
        return DurableTerminalAuthorityEvidence(
            **body, evidence_digest=staging_digest(
                "sandbox.hosting.images.durable-terminal-authority.v1", body))

    def update_activation_nested(self, target_identity: str, expected_generation: int, update):
        record = self._record(target_identity)
        if record["generation"] != expected_generation:
            raise ValueError("generation_conflict")
        candidate = update(record.get("image_activation"))
        from sandbox.hosting.images.activation.repository import encode_activation_state
        safe = encode_activation_state(candidate)
        if safe["generation"] not in {expected_generation, expected_generation + 1}:
            raise ValueError("generation_conflict")
        record["image_activation"] = safe
        record["generation"] = safe["generation"]
        self.repository._write(self._state)
        return json.loads(json.dumps(safe))

    def store_activation_recovery_provisional(self, target_identity: str,
                                              expected_generation: int,
                                              provisional: dict) -> None:
        from sandbox.hosting.images.activation.repository import decode_activation_state, encode_activation_state
        record = self._record(target_identity)
        if record["generation"] != expected_generation:
            raise ValueError("generation_conflict")
        nested = decode_activation_state(record.get("image_activation"))
        existing = nested.get("recovery_provisional")
        if existing is not None and existing != provisional:
            raise ValueError("operation_busy")
        nested["recovery_provisional"] = json.loads(json.dumps(provisional))
        record["image_activation"] = encode_activation_state(nested)
        self.repository._write(self._state)

    def commit_activation_recovery_result(self, target_identity: str, expected_generation: int,
                                          request_id: str, request_digest: str, *,
                                          code: str, promote: bool, close_active: bool) -> dict:
        from sandbox.hosting.images.activation.models import ActivationResult, MAX_RESULTS, MAX_TOMBSTONES
        from sandbox.hosting.images.activation.repository import decode_activation_state, encode_activation_state
        record = self._record(target_identity)
        if record["generation"] != expected_generation:
            raise ValueError("generation_conflict")
        nested = decode_activation_state(record.get("image_activation"))
        existing = nested["recovery_results"].get(request_id)
        if existing is not None:
            if existing.get("request_digest") != request_digest:
                raise ValueError("binding_mismatch")
            return json.loads(json.dumps(existing))
        from sandbox.hosting.images.activation.models import MAX_RECOVERY_RESULTS
        if len(nested["recovery_results"]) >= MAX_RECOVERY_RESULTS:
            raise ValueError("retention_full")
        provisional = nested.get("recovery_provisional")
        if not isinstance(provisional, dict) or provisional.get("request_id") != request_id \
                or provisional.get("request_digest") != request_digest \
                or provisional.get("authorizing") is not False:
            raise ValueError("operation_busy")
        active = nested.get("active")
        activation_request_id = active.get("request_id") if isinstance(active, dict) else None
        if not isinstance(activation_request_id, str):
            raise ValueError("operation_busy")
        promoted = False
        if promote:
            candidate = active.get("candidate_generation") if isinstance(active, dict) else None
            if not isinstance(candidate, dict):
                code = "effect_unknown"
                close_active = False
            else:
                nested["previous"] = nested["current"]
                nested["current"] = candidate
                nested["generation"] = expected_generation + 1
                record["generation"] = expected_generation + 1
                promoted = True
        if code in {"committed", "recovery_no_effect"}:
            terminal = ActivationResult(
                1, code == "committed", "success" if code == "committed" else "refused",
                code, active["operation"], active["request_id"], active["request_digest"],
                active["starting_generation"], record["generation"], active["transaction_digest"],
                (active.get("candidate_generation") or {}).get("generation_digest") if promoted else None,
                (active.get("running_observation") or {}).get("observation_digest") if promoted else None)
            nested["results"][activation_request_id] = {
                "result": terminal.as_mapping(), "holder": active["holder"],
                "proof_digest": active["proof_pin"]["proof_digest"],
                "proof_pin": json.loads(json.dumps(active["proof_pin"]))}
            while len(nested["results"]) > MAX_RESULTS:
                compact_id = next(iter(nested["results"]))
                if compact_id == activation_request_id and len(nested["results"]) > 1:
                    compact_id = next(key for key in nested["results"] if key != activation_request_id)
                compact = nested["results"].pop(compact_id)["result"]
                if len(nested["tombstones"]) >= MAX_TOMBSTONES:
                    raise ValueError("retention_full")
                nested["tombstones"][compact_id] = {
                    "request_id": compact_id, "request_digest": compact["request_digest"],
                    "result_class": compact["result_class"], "code": compact["code"]}
        result = {"schema_version": 1,
                  "ok": code == "committed",
                  "request_id": request_id,
                  "activation_request_id": activation_request_id,
                  "request_digest": request_digest, "code": code,
                  "promoted": promoted, "starting_generation": expected_generation,
                  "resulting_generation": record["generation"]}
        nested["recovery_results"][request_id] = result
        nested["recovery_provisional"] = None
        if close_active or promoted:
            nested["active"] = None
        record["image_activation"] = encode_activation_state(nested)
        self.repository._write(self._state)
        return json.loads(json.dumps(result))
