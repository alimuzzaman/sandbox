"""Single-writer authority and fail-closed ingress publication for one target.

The server keeps this object and its repository writer lock for its lifetime.
Inspection never reopens ingress. A restarted gate starts denied even if the
last durable document contains a successful historical release.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import math
import re
import secrets
import threading
import time

from . import BaselineError
from .models import BASELINE_SCOPE, BaselineRequest, MAX_GENERATION, SafetyProjection
from .repository import BaselineRepository

_PHASES = frozenset({"accepted", "quarantined", "quiesced", "capturing", "preserving-login",
                     "restoring", "restarting", "verifying", "complete", "failed", "uncertain"})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class BaselineGate:
    def __init__(self, repository: BaselineRepository):
        self.repository = repository
        self._mutex = threading.RLock()
        self._drained = threading.Condition(self._mutex)
        self._writer = None
        self._document = None
        self._released = False
        self._publication_failed = False
        self._live_tokens: set[str] = set()
        self._pending_exec_starts: set[str] = set()
        self._ingress_requests: set[str] = set()

    def __enter__(self):
        if self._writer is not None:
            raise BaselineError("baseline_gate_busy", "gate lifetime is already active")
        self._live_tokens.clear()
        self._pending_exec_starts.clear()
        self._released = False
        writer = self.repository.writer()
        writer.__enter__()
        self._writer = writer
        try:
            document = self.repository.read_authority()
            if document is not None:
                self._validate(document)
            self._document = document
            return self
        except BaseException:
            self._writer.__exit__(None, None, None)
            self._writer = None
            raise

    def __exit__(self, *exc):
        with self._mutex:
            self._released = False
            self._live_tokens.clear()
            self._pending_exec_starts.clear()
            self._drained.notify_all()
            if self._writer is not None:
                self._writer.__exit__(*exc)
                self._writer = None

    def _validate(self, document: dict) -> None:
        required = {"schema_version", "target", "incarnation", "generation", "released", "active", "requests", "writers"}
        if (type(document) is not dict or set(document) != required
                or type(document["schema_version"]) is not int or document["schema_version"] != 2
                or document["target"] != self.repository.target.key
                or document["incarnation"] != self.repository.incarnation
                or type(document["released"]) is not bool
                or type(document["requests"]) is not dict or type(document["writers"]) is not dict
                or len(document["writers"]) > 4096):
            raise BaselineError("baseline_evidence_unavailable", "invalid gate authority document")
        SafetyProjection.parse(document["generation"], not document["released"])
        active = document["active"]
        if active is not None:
            if (type(active) is not dict or set(active) != {"kind", "id", "token", "execs", "workers", "state", "quiesced"}
                    or active["kind"] not in {"apply", "exec", "snapshot", "reset", "login", "destroy", "heal"}
                    or not isinstance(active["id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", active["id"])
                    or not isinstance(active["token"], str) or not _DIGEST.fullmatch(active["token"])
                    or active["state"] not in {"running", "failed", "uncertain"}
                    or type(active["quiesced"]) is not bool
                    or type(active["execs"]) is not dict or type(active["workers"]) is not dict
                    or set(active["execs"]) & set(active["workers"]) or document["released"]):
                raise BaselineError("baseline_evidence_unavailable", "invalid current gate owner")
            for exec_id, execution in (*active["execs"].items(), *active["workers"].items()):
                if (not isinstance(exec_id, str) or not _DIGEST.fullmatch(exec_id)
                        or type(execution) is not dict or set(execution) != {"state"}
                        or execution["state"] not in {"created", "start-dispatched", "started", "terminal"}):
                    raise BaselineError("baseline_evidence_unavailable", "invalid tracked engine execution")
        elif not document["released"]:
            raise BaselineError("baseline_evidence_unavailable", "unreleased authority lacks its owner")
        for request_id, writer in document["writers"].items():
            if (not isinstance(request_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", request_id)
                    or type(writer) is not dict
                    or set(writer) not in ({"kind", "state", "code", "execs", "workers"},
                                          {"kind", "state", "code", "execs", "workers", "job_id"})
                    or ('job_id' in writer and (type(writer['job_id']) is not str
                        or re.fullmatch(r'(?:[0-9a-f]{16}|[0-9a-f]{32})', writer['job_id']) is None))
                    or writer["kind"] not in {"apply", "exec", "login", "destroy", "heal"}
                    or writer["state"] not in {"running", "complete", "failed", "uncertain"}
                    or not isinstance(writer["code"], str)
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", writer["code"])
                    or any(type(writer[key]) is not dict for key in ("execs", "workers"))):
                raise BaselineError("baseline_evidence_unavailable", "invalid retained writer outcome")
            for identity, execution in (*writer["execs"].items(), *writer["workers"].items()):
                if (not isinstance(identity, str) or not _DIGEST.fullmatch(identity)
                        or type(execution) is not dict or set(execution) != {"state"}
                        or execution["state"] not in {"created", "start-dispatched", "started", "terminal"}):
                    raise BaselineError("baseline_evidence_unavailable", "invalid retained writer execution")
            if writer["state"] == "running" and (active is None or active["id"] != request_id
                                                   or active["kind"] != writer["kind"]):
                raise BaselineError("baseline_evidence_unavailable", "retained writer lacks its active owner")
            if writer["state"] == "complete" and any(
                    execution != {"state": "terminal"} for key in ("execs", "workers")
                    for execution in writer[key].values()):
                raise BaselineError("baseline_evidence_unavailable", "completed writer lacks cessation")
        for request_id, record in document["requests"].items():
            if type(record) is not dict or set(record) != {"binding", "result"}:
                raise BaselineError("baseline_evidence_unavailable", "invalid baseline request record")
            binding, result = record["binding"], record["result"]
            if type(binding) is not dict or set(binding) != {"request", "capability", "authority", "job_id"}:
                raise BaselineError("baseline_evidence_unavailable", "invalid baseline request binding")
            request = BaselineRequest.parse(binding["request"])
            if (request.request_id != request_id or request.incarnation != self.repository.incarnation
                    or (request.project, request.environment) !=
                       (self.repository.target.project, self.repository.target.environment)
                    or any(not isinstance(binding[key], str) or not _DIGEST.fullmatch(binding[key])
                           for key in ("capability", "authority"))
                    or not isinstance(binding["job_id"], str) or len(binding["job_id"]) > 128
                    or type(result) is not dict or result.get("phase") not in _PHASES
                    or result.get("request_id") != request_id
                    or result.get("state") not in {"accepted", "running", "complete", "failed", "uncertain"}
                    or type(result.get("effects_entered")) is not bool):
                raise BaselineError("baseline_evidence_unavailable", "invalid retained baseline result")

    def _new_document(self) -> dict:
        return {"schema_version": 2, "target": self.repository.target.key,
                "incarnation": self.repository.incarnation, "generation": 1,
                "released": False, "active": None, "requests": {}, "writers": {}}

    def _commit(self, document: dict, *, release: bool = False) -> None:
        if self._writer is None or self._publication_failed:
            raise BaselineError("baseline_gate_unavailable", "gate publication is unavailable")
        # Every caller holds _mutex through BOTH durability and publication.
        # HTTP checks cannot observe a release before file and directory fsync.
        self._released = False
        self._validate(document)
        try:
            self.repository.commit_authority(document)
        except BaseException:
            self._publication_failed = True
            self._live_tokens.clear()
            raise
        self._document = document
        self._released = bool(release and document["released"])

    def _advance(self, document: dict) -> None:
        if document["generation"] >= MAX_GENERATION:
            raise BaselineError("baseline_generation_exhausted", "gate generation cannot advance")
        document["generation"] += 1

    def safety(self) -> dict:
        with self._mutex:
            generation = self._document["generation"] if self._document is not None else None
            released = bool(self._writer is not None and self._released and not self._publication_failed)
            return {"fenced": not released, "ingress": "released" if released else "denied",
                    "current_generation": generation}

    @contextmanager
    def ingress_request(self):
        """Reserve the whole external forwarding lifetime under current release.

        The fixed gate proxy enters before reading a body or dispatching any
        upstream bytes, and exits after closing upstream response/connection.
        It must mediate every public path; one-shot auth adapters cannot use
        this interface as permission to forward later outside the reservation.
        """
        with self._mutex:
            if self.safety()["fenced"]:
                raise BaselineError("baseline_ingress_denied", "target ingress is quarantined")
            request = secrets.token_hex(16)
            self._ingress_requests.add(request)
        try:
            yield
        finally:
            with self._mutex:
                self._ingress_requests.discard(request)
                self._drained.notify_all()

    def quiesce(self, token: str, *, timeout: float = 30) -> None:
        """Acknowledge exclusion only after every admitted request has drained."""
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise BaselineError("baseline_request_invalid", "invalid ingress drain deadline")
        deadline = time.monotonic() + timeout
        with self._drained:
            self._require_token(token)
            if self._released:
                raise BaselineError("baseline_ingress_uncertain", "ingress admission has not closed")
            while self._ingress_requests:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BaselineError("baseline_ingress_busy", "admitted ingress has not drained; fence retained")
                self._drained.wait(remaining)
                self._require_token(token)
            document = self._require_token(token)
            document["active"]["quiesced"] = True
            self._advance(document)
            self._commit(document)

    def require_quiesced(self, token: str) -> None:
        with self._mutex:
            document = self._require_token(token)
            if (document["active"]["quiesced"] is not True or self._released
                    or self._ingress_requests):
                raise BaselineError("baseline_ingress_uncertain", "request lifetime exclusion is not proven")

    def _require_token(self, token: str) -> dict:
        if (self._publication_failed or self._document is None
                or self._document["active"] is None
                or not isinstance(token, str)
                or token not in self._live_tokens
                or not secrets.compare_digest(self._document["active"]["token"], token)):
            raise BaselineError("baseline_target_fenced", "current operation authority is unavailable")
        active = self._document["active"]
        if active["state"] != "running":
            raise BaselineError("baseline_target_fenced", "terminal writer authority cannot be reused")
        if (active["kind"] in {"snapshot", "reset"}
                and self._document["requests"][active["id"]]["result"]["state"]
                    in {"complete", "failed", "uncertain"}):
            raise BaselineError("baseline_target_fenced", "terminal baseline results are immutable")
        return copy.deepcopy(self._document)

    def claim_writer(self, kind: str, request_id: str, *, job_id: str | None = None) -> str:
        """Internal owner-bound mutators; a new target admits only first apply.

        The transport authenticates the peer uid. The caller separately holds
        the canonical host lease and supplies no paths or uid in this request.
        A stale success after gate restart cannot authorize another writer.
        """
        if (kind not in {"apply", "exec", "login", "destroy", "heal"}
                or not isinstance(request_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", request_id)):
            raise BaselineError("baseline_request_invalid", "invalid writer identity")
        if job_id is not None and (type(job_id) is not str
                or re.fullmatch(r'(?:[0-9a-f]{16}|[0-9a-f]{32})', job_id) is None):
            raise BaselineError('baseline_request_invalid', 'invalid original writer job identity')
        with self._mutex:
            if self._document is None:
                if kind != "apply":
                    raise BaselineError("baseline_target_fenced", "uninitialized gate only admits first apply")
                document = self._new_document()
            else:
                if self.safety()["fenced"] or self._document["active"] is not None:
                    raise BaselineError("baseline_target_fenced", "target retains an unresolved fence")
                document = copy.deepcopy(self._document)
                self._advance(document)
            token = secrets.token_hex(32)
            if (request_id in document["writers"] or request_id in document["requests"]
                    or len(document["writers"]) >= 4096):
                raise BaselineError("baseline_request_conflict", "writer identity is retained or journal is full")
            document.update(released=False, active={"kind": kind, "id": request_id,
                                                    "token": token, "execs": {}, "workers": {}, "state": "running",
                                                    "quiesced": False})
            document["writers"][request_id] = {"kind": kind, "state": "running", "code": "writer_running",
                                               "execs": {}, "workers": {},
                                               **({'job_id': job_id} if job_id is not None else {})}
            self._commit(document)
            self._live_tokens.add(token)
            return token

    def admit(self, request: BaselineRequest, *, capability_digest: str,
              authority_digest: str, job_id: str) -> dict:
        binding = {"request": request.canonical_mapping(), "capability": capability_digest,
                   "authority": authority_digest, "job_id": job_id}
        if ((request.project, request.environment, request.incarnation) !=
                (self.repository.target.project, self.repository.target.environment, self.repository.incarnation)
                or any(not isinstance(value, str) or not _DIGEST.fullmatch(value)
                       for value in (capability_digest, authority_digest))
                or not isinstance(job_id, str) or not job_id or len(job_id) > 128):
            raise BaselineError("baseline_request_invalid", "baseline authority binding is invalid")
        with self._mutex:
            if request.request_id in (self._document or {}).get("writers", {}):
                raise BaselineError("baseline_request_conflict", "request identity belongs to another writer")
            existing = (self._document or {}).get("requests", {}).get(request.request_id)
            if existing is not None:
                if existing["binding"] != binding:
                    raise BaselineError("baseline_request_conflict", "request identity was already used")
                return {"replayed": True, "result": self.inspect(request.request_id, replayed=True)}
            if self.safety()["fenced"] or self._document["active"] is not None:
                raise BaselineError("baseline_target_fenced", "target safety is not released")
            document = copy.deepcopy(self._document)
            self._advance(document)
            token = secrets.token_hex(32)
            document["active"] = {"kind": request.action, "id": request.request_id,
                                  "token": token, "execs": {}, "workers": {}, "state": "running", "quiesced": False}
            document["released"] = False
            result = {"schema_version": 1, "ok": True, "code": "baseline_accepted",
                      "action": request.action, "endpoint": {"kind": request.endpoint_kind, "id": request.endpoint_id},
                      "remote": request.remote, "name": request.name,
                      "target": request.project + "/" + request.environment,
                      "incarnation": request.incarnation, "snapshot": request.snapshot,
                      "request_id": request.request_id, "scope": list(BASELINE_SCOPE),
                      "state": "accepted", "phase": "accepted", "effects_entered": False,
                      "job_id": job_id}
            document["requests"][request.request_id] = {"binding": binding, "result": result}
            self._commit(document)
            self._live_tokens.add(token)
            return {"replayed": False, "token": token, "result": self.inspect(request.request_id)}

    def checkpoint(self, token: str, phase: str, *, effects_entered: bool = True) -> None:
        if phase not in _PHASES - {"complete", "failed", "uncertain", "accepted"} or type(effects_entered) is not bool:
            raise BaselineError("baseline_request_invalid", "invalid baseline phase")
        with self._mutex:
            document = self._require_token(token)
            self.require_quiesced(token)
            active = document["active"]
            if active["kind"] not in {"snapshot", "reset"}:
                raise BaselineError("baseline_request_invalid", "writer is not a baseline request")
            result = document["requests"][active["id"]]["result"]
            result.update(state="running", phase=phase,
                          effects_entered=result["effects_entered"] or effects_entered)
            self._advance(document)
            self._commit(document)

    def track_exec(self, token: str, engine_exec_id: str) -> None:
        self._track_execution(token, engine_exec_id, namespace="execs")

    def track_worker(self, token: str, container_id: str) -> None:
        self._track_execution(token, container_id, namespace="workers")

    def _track_execution(self, token: str, engine_exec_id: str, *, namespace: str) -> None:
        if not isinstance(engine_exec_id, str) or not _DIGEST.fullmatch(engine_exec_id):
            raise BaselineError("baseline_request_invalid", "invalid engine exec identity")
        with self._mutex:
            document = self._require_token(token)
            self.require_quiesced(token)
            if any(engine_exec_id in document["active"][key] for key in ("execs", "workers")):
                raise BaselineError("baseline_request_conflict", "engine exec identity is already tracked")
            document["active"][namespace][engine_exec_id] = {"state": "created"}
            self._advance(document)
            self._commit(document)

    def dispatch_exec(self, token: str, engine_exec_id: str, *, start):
        return self._dispatch_execution(token, engine_exec_id, start=start, namespace="execs")

    def dispatch_worker(self, token: str, container_id: str, *, start):
        return self._dispatch_execution(token, container_id, start=start, namespace="workers")

    def _dispatch_execution(self, token: str, engine_exec_id: str, *, start, namespace: str):
        """The trusted engine port dispatches exactly one start under authority.

        ``start(exec_id, acknowledge)`` opens the selected Engine start stream
        and invokes acknowledge only after positive start acknowledgement. It
        must do so synchronously before returning, with no background/retry
        dispatch. This port belongs to the gate process, never a socket caller.
        A caller cannot turn a created/nonrunning exec into terminal evidence.
        """
        with self._mutex:
            document = self._require_token(token)
            self.require_quiesced(token)
            execution = document["active"][namespace].get(engine_exec_id)
            if execution != {"state": "created"}:
                raise BaselineError("baseline_exec_uncertain", "exec start is not newly authorized")
            execution["state"] = "start-dispatched"
            self._advance(document)
            self._commit(document)
            self._pending_exec_starts.add(engine_exec_id)
        acknowledged = False
        dispatch_open = True

        def acknowledge(observed_id: str):
            nonlocal acknowledged
            with self._mutex:
                document = self._require_token(token)
                if (not dispatch_open or acknowledged or observed_id != engine_exec_id
                        or engine_exec_id not in self._pending_exec_starts
                        or document["active"][namespace].get(engine_exec_id) != {"state": "start-dispatched"}):
                    raise BaselineError("baseline_exec_uncertain", "exec start acknowledgement is not authoritative")
                document["active"][namespace][engine_exec_id] = {"state": "started"}
                self._advance(document)
                self._commit(document)
                self._pending_exec_starts.remove(engine_exec_id)
                acknowledged = True

        try:
            result = start(engine_exec_id, acknowledge)
        finally:
            with self._mutex:
                dispatch_open = False
        if not acknowledged:
            raise BaselineError("baseline_exec_uncertain", "exec start delivery is unresolved")
        return result

    def inspect_exec_terminal(self, token: str, engine_exec_id: str, *, inspect) -> dict:
        return self._inspect_execution_terminal(token, engine_exec_id, inspect=inspect, namespace="execs")

    def inspect_worker_terminal(self, token: str, container_id: str, *, inspect) -> dict:
        return self._inspect_execution_terminal(token, container_id, inspect=inspect, namespace="workers")

    def _inspect_execution_terminal(self, token: str, engine_exec_id: str, *, inspect, namespace: str) -> dict:
        """Collect fresh Engine evidence AFTER acknowledged start under authority.

        The bounded trusted engine port is invoked here, while holding the
        publication mutex. This accepts neither a precollected observation nor
        a caller timestamp. The socket adapter cannot supply this callable.
        """
        with self._mutex:
            document = self._require_token(token)
            if (engine_exec_id in self._pending_exec_starts
                    or document["active"][namespace].get(engine_exec_id) != {"state": "started"}):
                raise BaselineError("baseline_exec_uncertain", "engine exec start is not acknowledged")
            observation = inspect(engine_exec_id)
            # Revalidate even a reentrant trusted port before publishing proof.
            document = self._require_token(token)
            if (document["active"][namespace].get(engine_exec_id) != {"state": "started"}
                    or engine_exec_id in self._pending_exec_starts
                    or type(observation) is not dict or observation.get("ID") != engine_exec_id
                    or observation.get("Running") is not False
                    or type(observation.get("ExitCode")) is not int
                    or (namespace == "workers" and (type(observation.get("Pid")) is not int
                                                    or observation["Pid"] != 0))):
                raise BaselineError("baseline_exec_uncertain", "subsequent engine exec cessation is not proven")
            document["active"][namespace][engine_exec_id] = {"state": "terminal"}
            self._advance(document)
            self._commit(document)
            return observation

    def finish(self, token: str, *, success: bool, code: str = "ok", uncertain: bool = False) -> None:
        if (type(success) is not bool or type(uncertain) is not bool
                or not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code)
                or (success and (uncertain or code != "ok")) or (not success and code == "ok")):
            raise BaselineError("baseline_request_invalid", "invalid terminal outcome")
        with self._mutex:
            document = self._require_token(token)
            active = document["active"]
            if success:
                self.require_quiesced(token)
            if success and (self._pending_exec_starts
                            or (active["kind"] == "exec" and not active["execs"])
                            or any(value != {"state": "terminal"}
                                   for key in ("execs", "workers") for value in active[key].values())):
                raise BaselineError("baseline_exec_uncertain", "tracked engine execution may still be running")
            if active["kind"] in {"snapshot", "reset"}:
                result = document["requests"][active["id"]]["result"]
                terminal = "complete" if success else "uncertain" if uncertain else "failed"
                result.update(ok=success, code=code, state=terminal, phase=terminal)
            else:
                document["writers"][active["id"]] = {
                    "kind": active["kind"], "state": "complete" if success else "uncertain" if uncertain else "failed",
                    "code": code, "execs": copy.deepcopy(active["execs"]),
                    "workers": copy.deepcopy(active["workers"]),
                    **({'job_id': document['writers'][active['id']]['job_id']}
                       if 'job_id' in document['writers'][active['id']] else {})}
            self._advance(document)
            document["released"] = success
            if success:
                document["active"] = None
            else:
                active["state"] = "uncertain" if uncertain else "failed"
            # Failure retains durable ownership and denial. No finally-unlock,
            # TTL takeover, historical replay or read-side recovery clears it.
            self._commit(document, release=success)
            self._live_tokens.discard(token)

    def inspect_writer(self, request_id: str) -> dict:
        """Retained original writer outcome, with current safety kept separate."""
        from .models import validate_request_id
        validate_request_id(request_id)
        with self._mutex:
            record = copy.deepcopy((self._document or {}).get('writers', {}).get(request_id))
            return {'schema_version': 1, 'action': 'writer-status',
                    'operation': record['kind'] if record is not None else None,
                    'request_id': request_id, 'incarnation': self.repository.incarnation,
                    'job_id': record.get('job_id') if record is not None else None,
                    'state': record['state'] if record is not None else 'missing',
                    'code': record['code'] if record is not None else 'host_writer_result_unknown',
                    'ok': bool(record is not None and record['state'] == 'complete'), **self.safety()}

    def deny_completed_writer(self, request_id: str, *, generation: int) -> None:
        """Uncertain terminal publication/lease cleanup retains current denial.

        Historical completion stays immutable. This never recovers, retries or
        releases a writer and cannot clear an independent execution fence.
        """
        if type(generation) is not int or not 1 <= generation <= MAX_GENERATION:
            raise BaselineError('baseline_request_invalid', 'invalid completed writer generation')
        with self._mutex:
            status = self.inspect_writer(request_id)
            active = self._document['active'] if self._document is not None else None
            if (status['state'] == 'complete' and status['fenced'] is True
                    and active is not None and active['id'] == request_id and active['state'] == 'uncertain'):
                return
            if (status['state'] != 'complete' or status['current_generation'] != generation
                    or self._document['active'] is not None):
                raise BaselineError('baseline_target_fenced', 'completed writer changed before denial')
            document = copy.deepcopy(self._document)
            self._advance(document)
            document['released'] = False
            record = document['writers'][request_id]
            document['active'] = {'kind': record['kind'], 'id': request_id, 'token': secrets.token_hex(32),
                'execs': copy.deepcopy(record['execs']), 'workers': copy.deepcopy(record['workers']),
                'state': 'uncertain', 'quiesced': False}
            # This retained terminal owner is never added to live token grants.
            self._commit(document)

    def inspect_exec(self, request_id: str) -> dict:
        """Original independent exec evidence only; inspection never clears a fence.

        Cessation requires at least one started, subsequently inspected Engine
        exec. Empty/no-start/unknown evidence cannot mean a command ceased.
        A controller restart keeps retained observations but denies ingress.
        """
        from .models import validate_request_id
        validate_request_id(request_id)
        with self._mutex:
            record = copy.deepcopy((self._document or {}).get("writers", {}).get(request_id))
            active = (self._document or {}).get("active")
            if record is not None and record["kind"] == "exec":
                if active is not None and active["kind"] == "exec" and active["id"] == request_id:
                    record.update(state=active["state"], execs=copy.deepcopy(active["execs"]),
                                  workers=copy.deepcopy(active["workers"]))
                ceased = (bool(record["execs"]) and all(value == {"state": "terminal"}
                          for key in ("execs", "workers") for value in record[key].values()))
                state, code = record["state"], record["code"]
            else:
                record, ceased, state, code = None, False, "missing", "host_exec_result_unknown"
            return {"schema_version": 1, "action": "exec-status", "operation": "exec",
                    "request_id": request_id, "incarnation": self.repository.incarnation,
                    "job_id": record.get('job_id') if record is not None else None,
                    "state": state, "code": code, "cessation": "proven" if ceased else "unknown",
                    "ok": bool(record is not None and record["state"] == "complete" and ceased),
                    **self.safety()}

    def inspect(self, request_id: str, *, replayed: bool = False) -> dict:
        if (not isinstance(request_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", request_id)):
            raise BaselineError("baseline_request_invalid", "invalid baseline request identity")
        with self._mutex:
            record = (self._document or {}).get("requests", {}).get(request_id)
            if record is None:
                return {"schema_version": 1, "ok": False, "code": "baseline_result_unknown",
                        "action": "baseline-status", "request_id": request_id, "state": "missing",
                        "incarnation": self.repository.incarnation, "replayed": False, **self.safety()}
            result = copy.deepcopy(record["result"])
            result.update(replayed=replayed, **self.safety())
            return result
