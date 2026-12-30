"""Application boundary for durable job use cases.

Concrete submission, observation, cancellation, and retention behavior is added behind
this module so CLI and MCP adapters share one service contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import nullcontext
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from sandbox.jobs.models import (CI_MAX_AGE_SECONDS, CI_RETENTION_DAYS, ArtifactQuery, JobSubmission,
                                 OutputProfile, OutputQuery, SourceIdentity,
                                 Health, output_profile_from_definition, validate_job_id)
from sandbox.jobs.output import JobOutputStore, present_output
from sandbox.jobs.health import classify
from sandbox.jobs.models import Lifecycle
from sandbox.jobs.process import (ProcessIdentity, capture_process_identity,
                                  signal_owned_process_group, verify_owned_process_identity,
                                  verify_process_identity, is_boot_session_identity,
                                  process_absence_proven)
from sandbox.jobs.artifacts import ArtifactNotFound
from sandbox.jobs.registry import JobNotFound, JobTransitionConflict
from sandbox.jobs.scheduler import HOST_WIDE_REFUSALS, WorkspaceBusy
from sandbox.services.redaction import require_safe_argv
from sandbox.sync.projection import ProjectionPending, ProjectionTerminal


MAX_AGGREGATE_RESULT_BYTES = 262_144
SOURCE_CONTENT_VERSION = 1
SYNC_LAUNCH_HANDOFF_GRACE_SECONDS = 30
from sandbox.jobs.launch_recovery import failed_launch_result, launch_lost, lost_launch_result, slot_held
from sandbox.jobs import artifacts as artifact_store
from sandbox.jobs.stop_recovery import settle_uncertain_stop

QUEUE_EXPIRY_GRACE_SECONDS = 24 * 60 * 60
# An accepted job's supervisor records its identity within seconds of launch;
# one that has not after this long was lost with its launcher.
SUPERVISOR_LAUNCH_GRACE_SECONDS = 120


def _require_measured_materialization(submission):
    if (submission.materialization_source_root is not None
            and submission.source.content_digest is None
            and submission.retry_of_job_id is None):
        raise ValueError('measured_source_contract_required')


class SupervisorLaunchFailed(RuntimeError):
    """The job was recorded, then failed before its supervisor started.

    The message starts with ``supervisor_launch_failed``: callers match it. The
    cause's own text is withheld for the reason given in ``_launch_failure``.
    """

    error_code = "supervisor_launch_failed"
    retryable = False

    def __init__(self, job_id: str, stage: str, exc: BaseException) -> None:
        super().__init__(
            f"supervisor_launch_failed: job {job_id} is recorded as failed and its command did "
            f"not run ({type(exc).__name__} at the {stage} step). `sb job-status {job_id} --json` "
            "shows the record; fix the cause, then start a new job")


def _launch_failure(stage: str, exc: BaseException) -> dict:
    """Bounded launch-failure evidence: stage, exception class, errno only.

    The message is withheld because it can carry paths or argv; the class and
    errno are enough to tell a missing interpreter from a full disk.
    """
    errno = getattr(exc, "errno", None)
    return {"stage": stage, "error_class": type(exc).__name__[:64],
            "errno": errno if isinstance(errno, int) else None}
CHILD_IDENTITY_PUBLISH_WAIT_SECONDS = 1.0
# Admission poll while a stdin-bound server exec waits for a free slot.
INPUT_SLOT_POLL_SECONDS = 0.5
# Queued jobs read per page by one drain pass (spec 083); a pass reads every page.
DRAIN_PAGE_SIZE = 500


def _parse_retention_timestamp(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


class InputSlotWaitInterrupted(Exception):
    """The admitting process was told to stop while a stdin job waited for a slot."""


class JobServiceProtocol(Protocol):
    def submit(self, submission, *, anonymous_input=None): ...
    def get(self, job_id: str, *, reconcile: bool = True): ...
    def list(self, query): ...
    def read_output(self, job_id: str, query): ...


@dataclass
class JobService:
    """Foundational service composition; execution use cases are added in US1."""

    repository: Any
    storage: Any
    components: Any
    launcher: Any = None
    scheduler: Any = None
    runtime_selector: Any = None
    workspace_registry: Any = None
    sync_gateway: Any = None
    mount_controller: Any = None
    # Per thread, so a drain in one thread never silences another's.
    _drain_local: Any = field(default_factory=threading.local, repr=False, compare=False)

    def submit(self, submission: JobSubmission, *, anonymous_input=None):
        input_binding = None
        input_proof = submission.execution_policy_provenance or {}
        if anonymous_input is not None:
            from sandbox.jobs.anonymous_input import AnonymousJobInput, AnonymousInputUnavailable
            if (type(anonymous_input) is not AnonymousJobInput or submission.kind != 'server-cli'
                    or submission.depends_on or submission.sync_relationship_id is not None):
                raise AnonymousInputUnavailable('anonymous input requires a fixed independent server CLI job')
            anonymous_input.fileno()
            input_binding = dict(anonymous_input.binding)
            if (input_proof.get('server_cli.stdin_sha256') != input_binding['sha256']
                    or input_proof.get('server_cli.stdin_size') != str(input_binding['size'])):
                raise AnonymousInputUnavailable('original job does not bind this anonymous input')
        elif any(key.startswith('server_cli.stdin_') for key in input_proof):
            from sandbox.jobs.anonymous_input import AnonymousInputUnavailable
            raise AnonymousInputUnavailable('original stdin must be held before job acceptance')
        if submission.kind == 'server-cli':
            from sandbox.application.server_cli import installed_cli, FixedServerCLI, ServerCLIUnavailable
            if submission.target_kind != 'local' or submission.argv[0] != str(installed_cli()):
                raise ValueError('server CLI requires the fixed installed local executable')
            component = self.components.get('server_cli')
            if component is None or type(component.component) is not FixedServerCLI:
                raise ServerCLIUnavailable('fixed installed CLI component is not assembled')
            component.component.environment(submission)
        # Also checked when the job is recorded; here no workspace exists yet.
        require_safe_argv(submission.argv)
        pending_sync = False
        request_digest = submission.canonical_digest()
        if submission.sync_relationship_id is not None:
            if self.sync_gateway is None:
                raise RuntimeError("synchronized_job_authority_unavailable")
            replay = self.repository.replay(submission)
            if replay is not None:
                return self._accepted(replay, replay=True)
            select = getattr(self.sync_gateway, "select_submission", None)
            if callable(select):
                submission = select(submission)
            try:
                submission = self.sync_gateway.prepare_submission(submission)
            except ProjectionPending:
                pending_sync = True
        guard = (
            self.workspace_registry.submission_guard(submission)
            if (not pending_sync and self.workspace_registry is not None and
                hasattr(self.workspace_registry, "submission_guard"))
            else nullcontext()
        )
        from sandbox.workspaces.content import checkout_guard, verify_content
        content_guard = (checkout_guard(submission.project_root)
                         if submission.source.content_digest is not None else nullcontext())
        with content_guard, guard:
            replay = (
                None if submission.sync_relationship_id is not None
                else self.repository.replay(submission)
            )
            if replay is not None:
                return self._accepted(replay, replay=True)
            # Refuse a full disk now, while no workspace and no job row exist.
            self.storage.require_capacity(0)
            _require_measured_materialization(submission)
            # Workspace validation/materialization and durable acceptance share
            # the same controller lock as terminal deletion. A checkout cannot
            # disappear between these two commits.
            workspace_id = None
            workspace_authority_digest = None
            if not pending_sync and self.workspace_registry is not None:
                previous_authority_digest = None
                if submission.retry_of_job_id is not None:
                    previous_authority_digest = self.repository.get(
                        submission.retry_of_job_id).get("workspace_authority_digest")
                workspace = (
                    self.workspace_registry.ensure_submission(
                        submission,
                        expected_previous_authority_digest=previous_authority_digest,
                    )
                    if submission.retry_of_job_id is not None
                    else self.workspace_registry.ensure_submission(submission)
                )
                workspace_id = getattr(workspace, "workspace_id", None)
                if not isinstance(workspace_id, str):
                    raise RuntimeError("workspace_identity_ambiguous")
                authority = getattr(workspace, "metadata", {}).get(
                    "ci_cleanup_authority")
                if isinstance(authority, dict):
                    workspace_authority_digest = authority.get("digest")
                if self.mount_controller is not None and getattr(workspace, "metadata", {}).get("work_fd") is not None:
                    meta = workspace.metadata
                    try:
                        mount_res = self.mount_controller.mount_materialization(
                            work_fd=meta["work_fd"],
                            source_fd=meta.get("source_fd"),
                        )
                        if mount_res.get("ok") and mount_res.get("mount_identity_digest"):
                            workspace_authority_digest = mount_res["mount_identity_digest"]
                    except Exception:
                        pass
            if submission.source.content_digest is not None:
                verify_content(submission.project_root, submission.source.content_digest,
                               expected_commit=submission.source.commit)
            row, replay = self.repository.accept(

                submission, workspace_id=workspace_id,
                workspace_authority_digest=workspace_authority_digest,
                request_digest=request_digest)
        if replay:
            return self._accepted(row, replay=True)
        if submission.compatibility_differences:
            self.repository.record_compatibility_differences(
                row["job_id"], list(submission.compatibility_differences))
        stage = "storage"
        try:
            self.storage.job_dir(row["job_id"], create=True)
            if pending_sync:
                row = self.repository.transition(
                    row["job_id"], Lifecycle.QUEUED,
                    queue_reason="sync_generation_pending",
                )
                row["_queue_details"] = {
                    "reason": "sync_generation_pending",
                    "position": None,
                    "blocking_jobs": [],
                }
                return self._accepted(row, replay=False)
            if submission.sync_relationship_id is not None:
                self.sync_gateway.pin_job(row, submission)
            stage = "descriptor"
            descriptor = self._descriptor(row, submission)
            if input_binding is not None:
                descriptor['anonymous_input'] = input_binding
            descriptor_path = self.storage.write_json_atomic(row["job_id"], "descriptor.json", descriptor)
            # The release that admitted the job, a bare JSON string beside the
            # descriptor (sandbox.jobs.scope.admitted_release).
            self.storage.write_json_atomic(row["job_id"], "release.json",
                                           str(Path(__file__).resolve().parents[2]))
            stage = "scheduling"
            dependency_state, dependency_reason = self._dependency_state(row)
            if dependency_state == "blocked":
                row = self.repository.transition(row["job_id"], Lifecycle.CANCELLED,
                    termination_reason="dependency_failed",
                    result_json=__import__("json").dumps({"dependencies": list(submission.depends_on)}, sort_keys=True))
                self._finalize_terminal_workspace(row["job_id"])
                return self._accepted(row, replay=False)
            if dependency_state != "ready":
                row = self.repository.transition(row["job_id"], Lifecycle.QUEUED,
                    queue_reason=dependency_reason or "dependency")
                return self._accepted(row, replay=False)
            if self.scheduler is not None:
                parallel_safe = (submission.parallel_safe or
                                 submission.workspace_mode == "isolated")
                busy = None
                try:
                    self.scheduler.acquire(row, parallel_safe=parallel_safe)
                except WorkspaceBusy as refused:
                    busy = refused
                if busy is not None and input_binding is not None:
                    # The stdin descriptor lives only in this process, so the
                    # job cannot be queued for a later launcher. Wait for a
                    # slot within the caller's bound instead (same job row).
                    busy = self._await_input_slot(row, parallel_safe, anonymous_input, busy)
                    if busy is not None:
                        if busy.kind == "admitted":
                            # Cancelled while it waited; nothing was launched.
                            return self._accepted(self.repository.get(row["job_id"]), replay=False)
                        row = self.repository.transition(row['job_id'], Lifecycle.FAILED,
                            termination_reason='anonymous_stdin_capacity_unavailable')
                        self._finalize_terminal_workspace(row['job_id'])
                        return self._accepted(row, replay=False)
                if busy is not None:
                    queue = self.scheduler.queue_details(row)
                    row = self.repository.transition(
                        row["job_id"], Lifecycle.QUEUED,
                        queue_reason=busy.queue_reason,
                        queue_position=queue["position"],
                    )
                    row["_queue_details"] = queue
                    return self._accepted(row, replay=False)
            stage = "supervisor_spawn"
            if anonymous_input is None:
                self._launch(descriptor_path)
            else:
                self._launch(descriptor_path, anonymous_input=anonymous_input)
        except BaseException as exc:
            if self.scheduler is not None:
                self.scheduler.release(row["job_id"])
            self.repository.transition(row["job_id"], "failed", termination_reason="supervisor_launch_failed",
                result_json=__import__("json").dumps({"launch_failure": _launch_failure(stage, exc)},
                                                     sort_keys=True))
            self._finalize_terminal_workspace(row["job_id"])
            raise SupervisorLaunchFailed(row["job_id"], stage, exc) from exc
        return self._accepted(row, replay=False)

    def _await_input_slot(self, row: dict, parallel_safe: bool, anonymous_input, busy):
        """Retry admission while this process holds the job's only stdin descriptor.

        Returns None once a slot is acquired, else the last refusal. Nothing is
        launched while it waits, so retrying keeps the one job and request. A
        refusal of kind ``admitted`` means the job moved on (cancelled) and
        ends the wait.
        """
        import signal
        import threading
        previous = {}
        stopped = []
        sleeping = False
        if threading.current_thread() is threading.main_thread():
            # SIGTERM (a stopped login session or service) or SIGHUP would end
            # this process without marking the row, leaving it "accepted" with
            # no supervisor. Record the signal and raise between polls, never
            # inside scheduler.acquire's transaction, so submit() marks it failed.
            def interrupted(signum, _frame):
                stopped.append(signal.Signals(signum).name)
                if sleeping:
                    raise InputSlotWaitInterrupted(stopped[0])
            for signum in (signal.SIGHUP, signal.SIGTERM):
                previous[signum] = signal.signal(signum, interrupted)
        try:
            while busy.kind != "admitted":
                remaining = anonymous_input.admission_wait_remaining()
                if remaining <= 0:
                    return busy
                sleeping = True
                try:
                    if stopped:
                        raise InputSlotWaitInterrupted(stopped[0])
                    time.sleep(min(INPUT_SLOT_POLL_SECONDS, remaining))
                finally:
                    sleeping = False
                try:
                    self.scheduler.acquire(row, parallel_safe=parallel_safe)
                    return None
                except WorkspaceBusy as refused:
                    busy = refused
            return busy
        finally:
            for signum, handler in previous.items():
                if handler is not None:  # installed from C; nothing to restore from Python
                    signal.signal(signum, handler)

    def _dependency_state(self, row: dict) -> tuple[str, str | None]:
        """Resolve label-based edges within a parent without touching child pipes."""
        try:
            labels = tuple(__import__("json").loads(row.get("depends_on_json") or "[]"))
        except (TypeError, ValueError):
            labels = ()
        if not labels:
            return "ready", None
        parent_id = row.get("parent_job_id")
        siblings = self.repository.children(parent_id) if parent_id else []
        by_label = {item["workspace_label"]: item for item in siblings}
        terminal = {item.value for item in (
            Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
            Lifecycle.CANCELLED, Lifecycle.INTERRUPTED,
        )}
        missing = [label for label in labels if label not in by_label]
        if missing:
            return "waiting", "dependency_missing"
        dependencies = [by_label[label] for label in labels]
        if any(item["lifecycle"] not in terminal for item in dependencies):
            return "waiting", "dependency"
        if row.get("failure_policy", "fail-fast") == "fail-fast" and any(
                item["lifecycle"] != Lifecycle.SUCCEEDED.value for item in dependencies):
            return "blocked", "dependency_failed"
        return "ready", None

    def _descriptor(self, row: dict, submission: JobSubmission) -> dict:
        nonce = os.urandom(32)
        environment = None
        if submission.kind == 'server-cli':
            from sandbox.application.server_cli import FixedServerCLI, ServerCLIUnavailable
            component = self.components.get('server_cli')
            if component is None or type(component.component) is not FixedServerCLI:
                raise ServerCLIUnavailable('fixed installed CLI component is not assembled')
            environment = component.component.environment(submission)
        # Runtime selection is part of the immutable submission decision.  A
        # supervisor must never reinterpret a managed job as host-executable
        # after a config/import/registry failure.
        execution_runtime = "host"
        if self.runtime_selector is not None and submission.kind != 'server-cli':
            execution_runtime = (
                "managed_native" if self.runtime_selector(
                    row["project_root"], label="default",
                ) else "host"
            )
        cleanup_context = None
        if self.workspace_registry is not None and hasattr(
                self.workspace_registry, "terminal_cleanup_context"):
            cleanup_context = self.workspace_registry.terminal_cleanup_context()
        return {"job_id": row["job_id"], "registry_path": str(self.repository.path),
                "runtime_dir": str(self.storage.root.parent), "argv": __import__("json").loads(row["command_json"]),
                "project_root": row["project_root"], "label": "default",
                "cwd": str(Path(row["project_root"]) / row["cwd_relative"]),
                "deadline_seconds": row["deadline_seconds"],
                "cancel_grace_seconds": row.get("cancel_grace_seconds", 20),
                "stall_seconds": row["stall_seconds"], "cancel_on_stall": bool(row["cancel_on_stall"]),
                "nonce_hash": hashlib.sha256(nonce).hexdigest(), "environment": environment,
                "execution_runtime": execution_runtime,
                "server_cli_deadline_at": ((submission.execution_policy_provenance or {}).get('server_cli.absolute_deadline_at')
                    if submission.kind == 'server-cli' else None),
                "server_cli_parent": ({'job_id': submission.parent_job_id,
                    'deadline_at': submission.execution_policy_provenance['server_cli.parent_deadline_at']}
                    if submission.kind == 'server-cli' and submission.parent_job_id else None),
                "artifact_paths": list(submission.artifact_paths),
                "workspace_cleanup": cleanup_context,
                # Fixed, non-secret identity only. The supervisor injects these
                # exact values without copying or enumerating its environment.
                "authoritative_context": {
                    "job_id": row["job_id"],
                    "execution_kind": row['kind'],
                    "request_id": row.get("request_id"),
                    "project_identity": row.get("project_identity"),
                    "project_root_digest": "sha256:" + hashlib.sha256(
                        str(row.get("project_root") or "").encode()).hexdigest(),
                    "source_identity": row.get("source_identity"),
                    "source_commit": row.get("source_commit"),
                    "source_dirty_digest": row.get("source_dirty_digest"),
                },
                "generation": ({
                    "relationship_id": submission.sync_relationship_id,
                    "generation_id": submission.sync_generation_id,
                    "source_access": submission.source_access,
                } if submission.sync_relationship_id is not None else None)}

    def _launch(self, descriptor_path: Path, *, anonymous_input=None) -> None:
        if self.launcher:
            if anonymous_input is None:
                self.launcher(descriptor_path)
            else:
                self.launcher(descriptor_path, anonymous_input=anonymous_input)
            return
        # The CLI can be invoked through an absolute path over SSH, where the
        # caller's cwd is not the staged Sandbox checkout.  The detached child
        # must start in the package root for ``-m sandbox.jobs.supervisor`` to
        # resolve reliably after the parent exits.
        # ``package_root`` is the resolved release directory, so the job keeps
        # running from the release it was admitted with after an install
        # moves ``current``. Its own systemd scope lets it outlive a restart
        # of the service that launched it (sandbox.jobs.scope).
        package_root = Path(__file__).resolve().parents[2]
        from sandbox.jobs.scope import admitted_release, scoped_launch
        # A queued job can be started by another release's supervisor when it
        # frees a slot (drain_after_release); it still runs from the release
        # that admitted it, which its descriptor names.
        package_root, interpreter = admitted_release(descriptor_path, package_root, sys.executable)
        argv, _environment = scoped_launch(
            [interpreter, "-m", "sandbox.jobs.supervisor", str(descriptor_path)],
            job_id=Path(descriptor_path).parent.name)
        process = subprocess.Popen(argv,
            stdin=subprocess.DEVNULL if anonymous_input is None else anonymous_input.fileno(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=package_root, start_new_session=True, close_fds=True)
        # This is intentionally a fire-and-forget control-plane process: its
        # durable descriptor and registry own lifecycle after acceptance. Avoid
        # retaining a parent Popen handle whose destructor would falsely warn
        # when the caller exits before the detached supervisor finishes.
        process._child_created = False  # type: ignore[attr-defined]

    @staticmethod
    def _accepted(row: dict, *, replay: bool) -> dict:
        try:
            job_id = validate_job_id(row.get("job_id"))
        except (AttributeError, TypeError, ValueError) as exc:
            # A durable acceptance without a repository identity cannot be
            # resumed, observed, or safely replayed. Fail at the boundary
            # rather than returning a misleading accepted response.
            raise RuntimeError("supervisor_acceptance_missing_job_id") from exc
        source = {
            "identity": row.get("source_identity"),
            "commit": row.get("source_commit"),
            "dirty_digest": row.get("source_dirty_digest"),
        }
        if not isinstance(source["identity"], str) or not source["identity"]:
            raise RuntimeError("supervisor_acceptance_missing_source_identity")
        from sandbox.services.source_fingerprint import source_has_changes
        source["dirty"] = source_has_changes(source["dirty_digest"])
        from sandbox.jobs.acceptance import retained_content_digest
        measured = retained_content_digest(row)
        if measured is not None:
            source['content_digest'] = measured
        result = {"ok": True, "job_id": job_id, "status": "accepted", "kind": row["kind"],
                "target": {"kind": row["target_kind"], "remote": row["remote_name"]},
                "workspace": row["workspace_label"], "output_profile": row["output_profile"],
                "source": source,
                "deadline": {"seconds": row["deadline_seconds"], "source": row["deadline_source"],
                             "reminder": row.get("deadline_reminder")},
                "execution_policy": {
                    "profile": row["execution_profile"], "stall_seconds": row["stall_seconds"],
                    "deadline_seconds": row["deadline_seconds"],
                    "deadline_source": row["deadline_source"],
                    "deadline_reminder": row.get("deadline_reminder"),
                    "cancel_grace_seconds": row.get("cancel_grace_seconds", 20),
                    "cancel_on_stall": bool(row["cancel_on_stall"]),
                    "cleanup_policy": row["cleanup_policy"],
                    "provenance": json.loads(row.get("execution_policy_provenance_json") or "{}"),
                },
                "cleanup_policy": row["cleanup_policy"],
                "idempotent_replay": replay}
        from sandbox.jobs.acceptance import retained_acceptance_fields
        result.update(retained_acceptance_fields(row))
        if row.get("sync_relationship_id") is not None:
            result["generation"] = {
                "relationship_id": row["sync_relationship_id"],
                "generation_id": row.get("sync_generation_id"),
                "source_access": row.get("source_access"),
            }
        if row.get("lifecycle") == Lifecycle.QUEUED.value:
            result["queue"] = row.get("_queue_details") or {
                "reason": row.get("queue_reason") or "queued",
                "position": row.get("queue_position"),
            }
        elif row.get("lifecycle") in {item.value for item in (Lifecycle.CANCELLED, Lifecycle.FAILED)}:
            result["lifecycle"] = row["lifecycle"]
            result["termination_reason"] = row.get("termination_reason")
        return result

    def _is_aggregate(self, snapshot: dict) -> bool:
        if snapshot.get('kind') == 'server-cli':
            return False  # It retains its own supervisor even when it submits children.
        return snapshot.get("kind") in {"matrix", "plan"} or bool(
            self.repository.children(snapshot["job_id"]))

    def get(self, job_id: str, *, reconcile: bool = True):
        snapshot = self.repository.snapshot(job_id)
        # A CI matrix's children are themselves kind="ci".  Treat only an
        # actual aggregate (or a dedicated matrix/plan record) as a parent;
        # otherwise a dependency-ready CI child would never reach its
        # scheduler/launcher during status reconciliation.
        if self._is_aggregate(snapshot):
            return self._get_parent(snapshot)
        if (snapshot["lifecycle"] == Lifecycle.QUEUED.value and snapshot.get("kind") == "ci"
                and self._queue_expired(snapshot)):
            if self._expire_queued_job(snapshot):
                self._finalize_terminal_workspace(job_id)
            return self.repository.snapshot(job_id)
        if snapshot["lifecycle"] == Lifecycle.QUEUED.value and self._drain_instead():
            # A status read of a queued job first offers free slots to older
            # jobs, oldest first (spec 083), then reads its own job as before;
            # the order gate in acquire keeps it from jumping ahead.
            self.drain_queue()
            self._drain_local.active = True
            try:
                return self.get(job_id, reconcile=reconcile)
            finally:
                self._drain_local.active = False
        if (
            snapshot["lifecycle"] == Lifecycle.QUEUED.value
            and snapshot.get("queue_reason") in {
                "sync_generation_launching",
                "sync_generation_launch_committed",
            }
        ):
            snapshot["queue"] = {
                "reason": snapshot["queue_reason"],
                "position": None,
                "blocking_jobs": [],
            }
            return snapshot
        if (
            snapshot["lifecycle"] == Lifecycle.QUEUED.value
            and snapshot.get("queue_reason") == "sync_generation_pending"
        ):
            try:
                submission = self._submission_from_snapshot(job_id)
                selected = self.sync_gateway.select_submission(submission)
                if selected.sync_generation_id != submission.sync_generation_id:
                    self.repository.retarget_pending_sync(job_id, selected)
                    submission = selected
                prepared = self.sync_gateway.prepare_submission(submission)
            except ProjectionPending:
                snapshot["queue"] = {
                    "reason": "sync_generation_pending",
                    "position": None,
                    "blocking_jobs": [],
                }
                return snapshot
            except ProjectionTerminal as exc:
                snapshot = self.repository.transition(
                    job_id, Lifecycle.FAILED,
                    termination_reason=exc.code,
                )
                self._finalize_terminal_workspace(job_id)
                return self.repository.snapshot(job_id)
            guard = (
                self.workspace_registry.submission_guard(prepared)
                if (self.workspace_registry is not None and
                    hasattr(self.workspace_registry, "submission_guard"))
                else nullcontext()
            )
            with guard:
                workspace_id = None
                authority_digest = None
                if self.workspace_registry is not None:
                    workspace = self.workspace_registry.ensure_submission(prepared)
                    workspace_id = getattr(workspace, "workspace_id", None)
                    authority = getattr(workspace, "metadata", {}).get(
                        "ci_cleanup_authority")
                    if isinstance(authority, dict):
                        authority_digest = authority.get("digest")
                snapshot = self.repository.bind_sync_projection(
                    job_id, prepared, workspace_id=workspace_id,
                    workspace_authority_digest=authority_digest,
                )
                descriptor = self._descriptor(snapshot, prepared)
                self.storage.write_json_atomic(
                    job_id, "descriptor.json", descriptor,
                )
                self.sync_gateway.pin_job(snapshot, prepared)
        if snapshot["lifecycle"] == Lifecycle.QUEUED.value:
            dependency_state, dependency_reason = self._dependency_state(snapshot)
            if dependency_state == "blocked":
                snapshot = self.repository.transition(snapshot["job_id"], Lifecycle.CANCELLED,
                    termination_reason="dependency_failed")
            elif dependency_state != "ready":
                snapshot["queue_reason"] = dependency_reason or snapshot.get("queue_reason") or "dependency"
                self._record_queue_reason(snapshot)
                snapshot["queue"] = {
                    "reason": snapshot["queue_reason"], "position": None,
                    "blocking_jobs": [],
                }
                return snapshot
            if snapshot["lifecycle"] == Lifecycle.QUEUED.value:
                claimed_here = False
                stage = "scheduling"
                try:
                    if (
                        snapshot.get("sync_relationship_id") is not None
                        and snapshot.get("queue_reason") == "sync_generation_pending"
                    ):
                        owner = capture_process_identity(os.getpid())
                        if owner is None:
                            raise RuntimeError("sync_launch_owner_unavailable")
                        claimed = self.repository.claim_pending_sync_launch(
                            job_id, owner_boot_id=owner.host_boot_id,
                            owner_pid=owner.pid,
                            owner_start_identity=owner.start_identity,
                        )
                        if claimed is None:
                            return self.repository.snapshot(job_id)
                        snapshot = claimed
                        claimed_here = True
                    if (snapshot.get("queue_reason") == "sync_generation_launching"
                            and not claimed_here):
                        # Another caller owns this launch claim; only it may
                        # admit, commit or reset it.
                        return self.repository.snapshot(job_id)
                    if self.scheduler is not None:
                        self.scheduler.acquire(
                            snapshot,
                            parallel_safe=(bool(snapshot.get("parallel_safe")) or
                                           snapshot["workspace_mode"] == "isolated"),
                        )
                    if snapshot.get("queue_reason") == "sync_generation_launching":
                        committed = self.repository.commit_pending_sync_launch(
                            job_id, owner_boot_id=owner.host_boot_id,
                            owner_pid=owner.pid,
                            owner_start_identity=owner.start_identity,
                        )
                        if committed is None:
                            if self.scheduler is not None:
                                self.scheduler.release(job_id)
                            return self.repository.snapshot(job_id)
                        snapshot = committed
                    stage = "supervisor_spawn"
                    self._launch(self.storage.job_dir(job_id) / "descriptor.json")
                    snapshot = self.repository.snapshot(job_id)
                except WorkspaceBusy as busy:
                    if claimed_here and snapshot.get("queue_reason") == "sync_generation_launching":
                        snapshot = self.repository.reset_pending_sync_launch(job_id)
                    snapshot["queue_reason"] = busy.queue_reason
                    if busy.kind != "admitted":
                        self._record_queue_reason(snapshot)
                    if self.scheduler is not None:
                        snapshot["queue"] = self.scheduler.queue_details(snapshot)
                        snapshot["queue_position"] = snapshot["queue"]["position"]
                except BaseException as exc:
                    if self.scheduler is not None:
                        self.scheduler.release(job_id)
                    self.repository.transition(
                        job_id, Lifecycle.FAILED,
                        termination_reason="supervisor_launch_failed",
                        result_json=failed_launch_result(_launch_failure(stage, exc)),
                    )
                    self._finalize_terminal_workspace(job_id)
                    raise SupervisorLaunchFailed(job_id, stage, exc) from exc
        if reconcile:
            if self.scheduler is not None and snapshot["lifecycle"] in {"accepted", "queued", "running", "cancelling"}:
                self.scheduler.renew(job_id, deadline_seconds=snapshot["deadline_seconds"])
            health, evidence = classify(snapshot)
            # A fast child can disappear between the classifier's PID probe and
            # its supervisor's terminal transition. If the recorded supervisor
            # still owns its identity, retain ACTIVE/finalizing evidence and let
            # that supervisor publish the authoritative exit code instead of
            # manufacturing an orphaned interruption.
            if health in {Health.ORPHANED, Health.PROCESS_MISSING} and self._supervisor_is_owned(snapshot):
                health = Health.ACTIVE
                evidence = {**evidence, "child_alive": False,
                            "reasons": ["recorded child exited while its verified supervisor finalizes the result"]}
            if snapshot["lifecycle"] not in {item.value for item in (Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT, Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
                self.repository.set_health(job_id, health, evidence)
                interruption_reasons = {
                    "supervisor_unresponsive": "supervisor_heartbeat_stale",
                    "orphaned": "orphaned_process_identity",
                    "process_missing": "child_process_missing",
                }
                # A cancelling job has already recorded a verified owner intent.
                # Its supervisor must retain control of the terminal outcome after
                # the process group exits, rather than a concurrent status read
                # relabeling it as an unrelated interruption.
                reason = interruption_reasons.get(health.value) if snapshot["lifecycle"] == Lifecycle.RUNNING.value else None
                if health == Health.SUPERVISOR_UNRESPONSIVE and evidence.get("supervisor_identity_valid") is not False:
                    # A stale heartbeat diagnoses liveness; it is not proof
                    # of ownership loss. Use the classifier's same observation;
                    # an unavailable second probe cannot invalidate that proof.
                    reason = None
                if reason is not None:
                    with artifact_store.ending(self.storage, self.repository, job_id) as may_end:
                        if may_end:
                            try:
                                self.repository.transition(job_id, Lifecycle.INTERRUPTED,
                                    termination_reason=reason, output_completeness="partial",
                                    result_json=json.dumps({"reconciled": True,
                                        "evidence": evidence.get("reasons", [])}, sort_keys=True))
                            except ValueError:
                                pass
                snapshot = self.repository.snapshot(job_id)
            snapshot["health"] = health.value
            snapshot["health_evidence"] = evidence
        if self.scheduler is not None and snapshot["lifecycle"] in {item.value for item in (Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT, Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
            self.scheduler.release(job_id)
            if self._drain_instead():
                self.drain_queue()
        if snapshot["lifecycle"] in {item.value for item in (
                Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
            self._finalize_terminal_workspace(job_id)
            snapshot = self.repository.snapshot(job_id)
        if self.scheduler is not None and snapshot["lifecycle"] == Lifecycle.QUEUED.value:
            queue = self.scheduler.queue_details(snapshot)
            snapshot["queue"] = queue
            snapshot["queue_position"] = queue["position"]
        if snapshot.get("sync_relationship_id") is not None:
            snapshot["generation"] = {
                "relationship_id": snapshot["sync_relationship_id"],
                "generation_id": snapshot.get("sync_generation_id"),
                "source_access": snapshot.get("source_access"),
            }
        if snapshot.get('kind') == 'server-cli':
            snapshot['child_jobs'] = [{'job_id': child['job_id'], 'lifecycle': child['lifecycle'],
                'request_id': child.get('request_id')} for child in self.repository.children(job_id)]
        return snapshot

    def _submission_from_snapshot(self, job_id: str) -> JobSubmission:
        canonical = self.repository.submission_snapshot(job_id)
        if canonical is None:
            raise RuntimeError("synchronized_job_snapshot_unavailable")
        source = canonical["source"]
        return JobSubmission(
            kind=canonical["kind"], project_root=canonical["project_root"],
            project_identity=canonical["project_identity"],
            target_kind=canonical["target_kind"],
            remote_name=canonical.get("remote_name"),
            workspace_label=canonical["workspace_label"],
            workspace_mode=canonical["workspace_mode"],
            argv=tuple(canonical["argv"]),
            deadline_seconds=canonical["deadline_seconds"],
            source=SourceIdentity(
                source["identity"], source.get("commit"),
                source.get("dirty_digest"), source.get('content_digest'),
            ),
            request_id=canonical.get("request_id"),
            parent_job_id=canonical.get("parent_job_id"),
            retry_of_job_id=canonical.get("retry_of_job_id"),
            attempt=canonical.get("attempt", 1),
            cwd_relative=canonical["cwd_relative"],
            execution_profile=canonical["execution_profile"],
            output_profile=canonical["output_profile"],
            output_profile_definition=canonical.get("output_profile_definition"),
            deadline_source=canonical["deadline_source"],
            deadline_reminder=canonical.get("deadline_reminder"),
            stall_seconds=canonical["stall_seconds"],
            cancel_grace_seconds=canonical.get("cancel_grace_seconds", 20),
            cancel_on_stall=bool(canonical["cancel_on_stall"]),
            cleanup_policy=canonical["cleanup_policy"],
            execution_policy_provenance=canonical.get(
                "execution_policy_provenance"),
            environment_keys=tuple(canonical.get("environment_keys", ())),
            artifact_paths=tuple(canonical.get("artifact_paths", ())),
            depends_on=tuple(canonical.get("depends_on", ())),
            failure_policy=canonical.get("failure_policy", "fail-fast"),
            compatibility_differences=tuple(
                canonical.get("compatibility_differences", ())),
            sync_relationship_id=canonical.get("sync_relationship_id"),
            sync_generation_id=canonical.get("sync_generation_id"),
            source_access=canonical.get("source_access"),
            parallel_safe=bool(canonical.get("parallel_safe")),
            materialization_source_root=canonical.get(
                "materialization_source_root"),
        )

    def _finalize_terminal_workspace(self, job_id: str) -> dict:
        from sandbox.application.workspace_service import finalize_terminal_workspace

        context = None
        if self.workspace_registry is not None and hasattr(
                self.workspace_registry, "terminal_cleanup_context"):
            context = self.workspace_registry.terminal_cleanup_context()
        try:
            return finalize_terminal_workspace(
                self.repository, job_id, context,
                workspace_service=self.workspace_registry)
        finally:
            if self.mount_controller is not None:
                job_row = self.repository.get(job_id)
                if job_row and job_row.get("workspace_authority_digest"):
                    try:
                        self.mount_controller.unmount_materialization(job_row["workspace_authority_digest"])
                    except Exception:
                        pass
            if self.sync_gateway is not None:
                self.sync_gateway.release_job(job_id)


    @staticmethod
    def _supervisor_is_owned(snapshot: dict) -> bool:
        process = snapshot.get("process") or {}
        pid = process.get("supervisor_pid")
        start = process.get("supervisor_start_identity")
        boot = process.get("host_boot_id")
        nonce = process.get("supervisor_nonce_hash")
        if not pid or not start or not boot or not nonce:
            return False
        observed = capture_process_identity(int(pid))
        if observed is None:
            return False
        expected = ProcessIdentity(boot, int(pid), start, nonce)
        observed = ProcessIdentity(observed.host_boot_id, observed.pid,
                                   observed.start_identity, nonce,
                                   observed.process_group_id)
        return verify_process_identity(expected, observed)

    def _get_parent(self, snapshot: dict, *, stale_matrix: bool = False) -> dict:
        """Reconcile original aggregate members; expose retries separately."""
        members = self.repository.children(snapshot["job_id"])
        original_rows = [child for child in members if not child.get("retry_of_job_id")]
        retry_rows = [child for child in members if child.get("retry_of_job_id")]
        terminal = {item.value for item in (
            Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
            Lifecycle.CANCELLED, Lifecycle.INTERRUPTED,
        )}
        if stale_matrix and any(child["lifecycle"] not in terminal for child in members):
            return snapshot
        read = self.repository.snapshot if stale_matrix else self.get
        children = [read(child["job_id"]) for child in original_rows]
        retry_attempts = [read(child["job_id"]) for child in retry_rows]
        if not stale_matrix and snapshot.get("failure_policy", "fail-fast") == "fail-fast" and any(
                child["lifecycle"] in {Lifecycle.FAILED.value, Lifecycle.TIMED_OUT.value,
                                        Lifecycle.INTERRUPTED.value} for child in children):
            for child in children:
                if child["lifecycle"] in {Lifecycle.ACCEPTED.value, Lifecycle.QUEUED.value,
                                           Lifecycle.RUNNING.value, Lifecycle.CANCELLING.value}:
                    try:
                        self.cancel(child["job_id"])
                    except RuntimeError:
                        pass
            children = [self.repository.snapshot(child["job_id"]) for child in original_rows]
        states = [child["lifecycle"] for child in children]
        if not states:
            lifecycle = Lifecycle.INTERRUPTED.value if stale_matrix else snapshot["lifecycle"]
        elif all(state in terminal for state in states):
            if any(state == Lifecycle.FAILED.value for state in states):
                lifecycle = Lifecycle.FAILED.value
            elif any(state == Lifecycle.TIMED_OUT.value for state in states):
                lifecycle = Lifecycle.TIMED_OUT.value
            elif any(state == Lifecycle.CANCELLED.value for state in states):
                lifecycle = Lifecycle.CANCELLED.value
            elif any(state == Lifecycle.INTERRUPTED.value for state in states):
                lifecycle = Lifecycle.INTERRUPTED.value
            else:
                lifecycle = Lifecycle.SUCCEEDED.value
        elif any(state in {Lifecycle.RUNNING.value, Lifecycle.CANCELLING.value} for state in states):
            lifecycle = Lifecycle.RUNNING.value
        else:
            lifecycle = Lifecycle.QUEUED.value
        current = snapshot["lifecycle"]
        normalized = self._normalized_aggregate_result(children, lifecycle)
        if current not in terminal and lifecycle != current:
            try:
                # A newly accepted parent can observe already-terminal children
                # on its first read. Preserve lifecycle validation by publishing
                # the intermediate queued state before its terminal result.
                if current == Lifecycle.ACCEPTED.value and lifecycle in terminal:
                    snapshot = self.repository.transition(snapshot["job_id"], Lifecycle.QUEUED,
                        expected_lifecycles=frozenset({Lifecycle.ACCEPTED.value}))
                fields = {"result_json": json.dumps(normalized, sort_keys=True)} if lifecycle in terminal else {}
                if stale_matrix:
                    fields["termination_reason"] = "matrix_reconciled" if members else "matrix_expired"
                if stale_matrix or lifecycle in terminal:
                    # Settle only the membership read above, with every
                    # descendant terminal, in the transition's transaction: a
                    # child admitted after that read keeps the parent open.
                    fields["quiescent_matrix_members"] = frozenset(child["job_id"] for child in members)
                    fields["expected_lifecycles"] = frozenset({snapshot["lifecycle"]})
                snapshot = self.repository.transition(snapshot["job_id"], lifecycle, **fields)
            except (ValueError, JobTransitionConflict):
                # A child can finish between the read and transition. The next
                # status request will reconcile from the authoritative children.
                snapshot = self.repository.snapshot(snapshot["job_id"])
        persisted = self._decode_result(snapshot.get("result_json"))
        result = persisted if snapshot["lifecycle"] in terminal and persisted is not None else normalized
        aggregate = self._aggregate_result(children)
        effective_lifecycle = snapshot["lifecycle"]
        active_children = [child["job_id"] for child in (*children, *retry_attempts)
                           if child["lifecycle"] not in terminal]
        health = "terminal" if effective_lifecycle in terminal else (
            "active" if effective_lifecycle == "running" else "quiet")
        if effective_lifecycle in terminal and active_children:
            # A parent recorded terminal by an older runtime can still own
            # running children. Never report that as finished: name them so
            # `job-cancel <parent>` (which cancels every active child) is the
            # obvious next step.
            health = Health.ORPHANED.value
        return {**snapshot, "children": children, "retry_attempts": retry_attempts,
                "aggregate": aggregate, "result": result, "health": health,
                "active_children": active_children}

    @staticmethod
    def _decode_result(value: object) -> dict | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            result = json.loads(value)
        except (TypeError, ValueError):
            return None
        return result if isinstance(result, dict) else None

    @staticmethod
    def _aggregate_result(children: list[dict]) -> dict:
        counts: dict[str, int] = {}
        for child in children:
            state = child["lifecycle"]
            counts[state] = counts.get(state, 0) + 1
        return {"children": len(children), "counts": counts,
                "passed": counts.get(Lifecycle.SUCCEEDED.value, 0),
                "failed": sum(counts.get(state, 0) for state in (
                    Lifecycle.FAILED.value, Lifecycle.TIMED_OUT.value,
                    Lifecycle.CANCELLED.value, Lifecycle.INTERRUPTED.value,
                ))}

    @classmethod
    def _normalized_aggregate_result(cls, children: list[dict], conclusion: str) -> dict:
        """Build bounded terminal summary; detailed children stay outside result_json."""
        summary = cls._aggregate_result(children)
        terminal = {
            Lifecycle.SUCCEEDED.value, Lifecycle.FAILED.value, Lifecycle.TIMED_OUT.value,
            Lifecycle.CANCELLED.value, Lifecycle.INTERRUPTED.value,
        }
        references = []
        for child in children:
            reference = {
                "job_id": child["job_id"],
                "retry_of_job_id": child.get("retry_of_job_id"),
                "attempt": child.get("attempt"),
                "kind": child.get("kind"),
                "workspace": child.get("workspace_label"),
                "lifecycle": child.get("lifecycle"),
                "exit_code": child.get("exit_code"),
                "termination_reason": child.get("termination_reason"),
                "output_completeness": child.get("output_completeness"),
                "artifact_count": artifact_store.kept_count(child.get("artifacts", ())),
                "compatibility_difference_count": len(child.get("compatibility_differences", ())),
                "cleanup": {"policy": child.get("cleanup_policy"), "state": child.get("cleanup_state")},
            }
            references.append(reference)
        base = {**summary, "kind": "aggregate", "conclusion": conclusion,
                "complete": all(item.get("lifecycle") in terminal for item in children)}
        if any(item.get("kind") == "ci" for item in children):
            base["context"] = cls._ci_result_context(children)

        def candidate(count: int) -> dict:
            return {**base, "child_outcomes": references[:count],
                    "child_outcomes_truncated": count < len(references),
                    "child_outcomes_returned": count}

        low, high = 0, len(references)
        while low < high:
            middle = (low + high + 1) // 2
            encoded = json.dumps(candidate(middle), sort_keys=True).encode()
            if len(encoded) <= MAX_AGGREGATE_RESULT_BYTES:
                low = middle
            else:
                high = middle - 1
        result = candidate(low)
        if len(json.dumps(result, sort_keys=True).encode()) > MAX_AGGREGATE_RESULT_BYTES:
            raise RuntimeError("aggregate_result_limit_exceeded")
        return result

    @staticmethod
    def _ci_result_context(children: list[dict]) -> dict:
        """Keep the CI execution facts needed to interpret a retained parent result.

        This is deliberately a small, immutable summary rather than a duplicate of
        each child snapshot.  The child records remain available through normal job
        status calls, while the terminal parent result survives later cleanup.
        """
        ci_children = [item for item in children if item.get("kind") == "ci"]
        first = ci_children[0] if ci_children else {}
        source = {"identity": first.get("source_identity")}
        if first.get("source_commit") is not None:
            source["commit"] = first["source_commit"]
        if first.get("source_dirty_digest") is not None:
            source["dirty_digest"] = first["source_dirty_digest"]

        workflows: list[str] = []
        accepted: list[str] = []
        safe_mode_skips: list[str] = []
        graph_children = []
        for child in ci_children:
            try:
                argv = json.loads(child.get("command_json") or "[]")
            except (TypeError, ValueError):
                argv = []
            for value in argv:
                if (isinstance(value, str) and ".github/workflows/" in value and
                        value.endswith((".yml", ".yaml")) and value not in workflows):
                    workflows.append(value)
            for difference in child.get("compatibility_differences", ()):
                identifier = difference.get("difference_id") or difference.get("id")
                if not identifier or not difference.get("accepted"):
                    continue
                if identifier not in accepted:
                    accepted.append(identifier)
                if identifier.startswith("safe-mode:") and identifier not in safe_mode_skips:
                    safe_mode_skips.append(identifier)
            if len(graph_children) < 512:
                graph_children.append({"job_id": child["job_id"],
                                       "workspace": child.get("workspace_label")})

        # These caps leave room for the separately bounded child-outcome list.
        return {
            "engine": {"name": "act", "version": "unobserved"},
            "workflows": workflows[:128],
            "source": source,
            "graph": {"children": graph_children,
                      "children_truncated": len(ci_children) > len(graph_children)},
            "accepted_differences": accepted[:512],
            "safe_mode_skips": safe_mode_skips[:512],
        }

    def list(self, query=None):
        query = dict(query or {})
        rows = self.repository.list(**query)
        if self.scheduler is not None:
            self.scheduler.refresh_list_queue_positions(rows)
        return rows

    @staticmethod
    def _queue_expired(row: dict, *, now: datetime | None = None) -> bool:
        """Whether an accepted/queued job is past any point it could still matter.

        A queued job's deadline measures execution, so the queue wait is not
        bounded by it; a job that has not started within its deadline plus
        ``QUEUE_EXPIRY_GRACE_SECONDS`` is abandoned inventory, not pending work.
        Sync-owned queue states have their own owner checks above.
        """
        if str(row.get("queue_reason") or "").startswith("sync_generation"):
            return False
        try:
            accepted = datetime.fromisoformat(str(row.get("accepted_at", "")).replace("Z", "+00:00"))
        except ValueError:
            return False
        if accepted.tzinfo is None:
            return False
        age = (now or datetime.now(timezone.utc)) - accepted
        if row.get("kind") in {"ci", "matrix"}:
            return age >= timedelta(seconds=CI_MAX_AGE_SECONDS)
        try:
            deadline = int(row.get("deadline_seconds") or 0)
        except (TypeError, ValueError):
            return False
        if deadline <= 0:
            return False
        return age > timedelta(seconds=deadline + QUEUE_EXPIRY_GRACE_SECONDS)

    def _expire_queued_job(self, row: dict) -> bool:
        try:
            self.repository.transition(row["job_id"], Lifecycle.INTERRUPTED,
                termination_reason="queue_expired", output_completeness="unknown",
                expected_lifecycles=frozenset({row["lifecycle"]}),
                require_unlaunched=row.get("kind") == "ci",
                result_json=json.dumps({
                    "reconciled": True,
                    "evidence": "job never started within its queue retention window",
                }, sort_keys=True))
        except (ValueError, JobTransitionConflict):
            return False
        if self.scheduler is not None:
            self.scheduler.release(row["job_id"])
        return True

    def reconcile_startup(self, *, limit: int = 200) -> dict:
        """Reconcile active jobs whose supervisor or child identity is gone.

        A process that survives a supervisor restart is not automatically healthy:
        without a matching durable ownership record it is unsafe to claim success or
        send signals to it.  The best available output remains retained and the job
        is explicitly interrupted for later inspection only when loss is proved.
        Legacy or unavailable boot identity remains unresolved, without rewriting
        its owner record or releasing its workspace.
        """
        interrupted = []
        if self.sync_gateway is not None:
            self.sync_gateway.release_terminal_jobs(self.repository)
        terminal = {item.value for item in (
            Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
            Lifecycle.CANCELLED, Lifecycle.INTERRUPTED,
        )}
        # The newest page alone misses old active rows on a busy host, so scan
        # active rows separately and keep the newest page for terminal sync.
        # Expired matrix parents get their own oldest-first page: more than
        # ``limit`` newer active rows would otherwise keep them out forever.
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=CI_MAX_AGE_SECONDS)
                  ).isoformat().replace("+00:00", "Z")
        rows, seen = [], set()
        for row in (*self.repository.list_expired_matrices(accepted_before=cutoff, limit=limit),
                    *self.repository.list(limit=limit, active_only=True),
                    *self.repository.list(limit=limit)):
            if row["job_id"] not in seen:
                seen.add(row["job_id"])
                rows.append(row)
        for row in rows:
            if (
                row["lifecycle"] in terminal
                and row.get("sync_relationship_id") is not None
                and self.sync_gateway is not None
            ):
                self.sync_gateway.release_job(row["job_id"])
                continue
            if row["lifecycle"] not in terminal and self._is_aggregate(row):
                # A matrix/plan parent has no supervisor or process of its own;
                # its lifecycle is derived from its children by _get_parent.
                # Expiring or interrupting it here would make the parent
                # terminal while a child it owns keeps running (2672614f).
                if row.get("kind") == "matrix" and self._queue_expired(row):
                    self._get_parent(row, stale_matrix=True)
                continue
            if (
                row["lifecycle"] == Lifecycle.QUEUED.value
                and row.get("queue_reason") in {
                    "sync_generation_launching",
                    "sync_generation_launch_committed",
                }
            ):
                if not is_boot_session_identity(row.get('launch_owner_boot_id')):
                    continue
                owner_pid = row.get("launch_owner_pid")
                observed_owner = capture_process_identity(
                    int(owner_pid)) if owner_pid else None
                if ((observed_owner is None and not process_absence_proven(owner_pid))
                        or (observed_owner is not None and
                            not is_boot_session_identity(observed_owner.host_boot_id))):
                    continue
                if (
                    observed_owner is not None
                    and observed_owner.host_boot_id == row.get("launch_owner_boot_id")
                    and observed_owner.start_identity
                    == row.get("launch_owner_start_identity")
                ):
                    continue
                if row.get("queue_reason") == "sync_generation_launch_committed":
                    try:
                        committed_at = datetime.fromisoformat(
                            str(row.get("updated_at", "")).replace("Z", "+00:00")
                        )
                        committed_age = datetime.now(timezone.utc) - committed_at
                    except (TypeError, ValueError):
                        committed_age = None
                    if (
                        committed_age is not None
                        and timedelta(0) <= committed_age
                        < timedelta(seconds=SYNC_LAUNCH_HANDOFF_GRACE_SECONDS)
                    ):
                        continue
                self.repository.transition(
                    row["job_id"], Lifecycle.INTERRUPTED,
                    termination_reason="sync_launch_owner_lost",
                )
                self._finalize_terminal_workspace(row["job_id"])
                interrupted.append(row["job_id"])
                continue
            if row["lifecycle"] in {Lifecycle.ACCEPTED.value, Lifecycle.QUEUED.value}:
                if launch_lost(row, self.repository.snapshot, SUPERVISOR_LAUNCH_GRACE_SECONDS,
                               holds_slot=lambda job_id: slot_held(self.repository, job_id)):
                    # Accepted, a slot held, but no supervisor ever recorded
                    # itself: the launch died with its launcher (a service
                    # stopped while systemd-run was still in its cgroup, a
                    # crash). Fail it loudly so a replay sees the outcome
                    # instead of "accepted" forever, and free its slot.
                    try:
                        # Only while still accepted: a supervisor that recorded
                        # itself and moved to running since the check wins.
                        self.repository.transition(row["job_id"], Lifecycle.FAILED,
                            termination_reason="supervisor_launch_failed", output_completeness="unknown",
                            result_json=lost_launch_result(),
                            expected_lifecycles=frozenset({Lifecycle.ACCEPTED.value}))
                        if self.scheduler is not None:
                            self.scheduler.release(row["job_id"])
                        self._finalize_terminal_workspace(row["job_id"])
                        interrupted.append(row["job_id"])
                    except (ValueError, JobTransitionConflict):
                        pass
                    continue
                if self._queue_expired(row) and self._expire_queued_job(row):
                    interrupted.append(row["job_id"])
                continue
            if row["lifecycle"] not in {Lifecycle.RUNNING.value, Lifecycle.CANCELLING.value}:
                continue
            process = self.repository.snapshot(row["job_id"]).get("process") or {}
            if not is_boot_session_identity(process.get('host_boot_id')):
                # Another installed client may have created this active row.
                # Changing the observer's identity format is not supervisor loss.
                continue
            supervisor_pid = process.get("supervisor_pid")
            if not supervisor_pid or not process.get("supervisor_start_identity"):
                try:
                    self.repository.transition(row["job_id"], Lifecycle.INTERRUPTED,
                        termination_reason="missing_supervisor_identity", output_completeness="unknown",
                        result_json=__import__("json").dumps({
                            "reconciled": True, "evidence": "active job has no durable supervisor identity"
                        }, sort_keys=True))
                    if self.scheduler is not None:
                        self.scheduler.release(row["job_id"])
                    interrupted.append(row["job_id"])
                except ValueError:
                    pass
                continue
            observed = capture_process_identity(int(supervisor_pid))
            if ((observed is None and not process_absence_proven(int(supervisor_pid)))
                    or (observed is not None and not is_boot_session_identity(observed.host_boot_id))):
                continue
            if observed is not None:
                observed = ProcessIdentity(observed.host_boot_id, observed.pid,
                    observed.start_identity, process["supervisor_nonce_hash"], observed.process_group_id)
            expected = ProcessIdentity(process["host_boot_id"], int(supervisor_pid),
                process["supervisor_start_identity"], process["supervisor_nonce_hash"])
            if verify_process_identity(expected, observed):
                child_pid = process.get("child_pid")
                child_start = process.get("child_start_identity")
                if not child_pid or not child_start:
                    continue
                child_observed = capture_process_identity(int(child_pid))
                if child_observed is not None:
                    child_observed = ProcessIdentity(child_observed.host_boot_id, child_observed.pid,
                        child_observed.start_identity, process["supervisor_nonce_hash"],
                        child_observed.process_group_id)
                child_expected = ProcessIdentity(process["host_boot_id"], int(child_pid), child_start,
                    process["supervisor_nonce_hash"], process.get("child_pgid"))
                if verify_process_identity(child_expected, child_observed):
                    continue
                # A fast child can exit after the verified supervisor records its
                # identity but before that supervisor publishes the terminal
                # result. The live supervisor remains the only safe owner of that
                # transition. A different live process at the recorded PID is a
                # real ownership mismatch and must still interrupt immediately.
                if child_observed is None:
                    continue
                reason = "child_process_identity_mismatch"
                try:
                    with artifact_store.ending(self.storage, self.repository, row["job_id"]) as may_end:
                        if not may_end:
                            continue
                        self.repository.transition(row["job_id"], Lifecycle.INTERRUPTED,
                            termination_reason=reason, output_completeness="partial",
                            result_json=__import__("json").dumps({
                                "reconciled": True,
                                "evidence": "recorded child identity no longer matches",
                            }, sort_keys=True))
                    if self.scheduler is not None:
                        self.scheduler.release(row["job_id"])
                    interrupted.append(row["job_id"])
                except ValueError:
                    pass
                continue
            settled = settle_uncertain_stop(
                self.repository, row["job_id"], process,
                ending=artifact_store.ending(self.storage, self.repository, row["job_id"]))
            if settled is not None:
                if settled:
                    if self.scheduler is not None:
                        self.scheduler.release(row["job_id"])
                    interrupted.append(row["job_id"])
                continue
            try:
                with artifact_store.ending(self.storage, self.repository, row["job_id"]) as may_end:
                    if not may_end:
                        # Another collector is still copying from the workspace.
                        # The job keeps it; a later reconcile looks again.
                        continue
                    self.repository.transition(row["job_id"], Lifecycle.INTERRUPTED,
                        termination_reason="supervisor_lost", output_completeness="partial",
                        result_json=__import__("json").dumps({
                            "reconciled": True, "evidence": "recorded supervisor identity no longer matches"
                        }, sort_keys=True))
                if self.scheduler is not None:
                    self.scheduler.release(row["job_id"])
                interrupted.append(row["job_id"])
            except ValueError:
                pass
        stale = self.scheduler.reconcile_stale() if self.scheduler is not None else []
        for job_id in interrupted:
            self._finalize_terminal_workspace(job_id)
        if self._drain_instead():
            self.drain_queue()
        return {"ok": True, "interrupted": interrupted, "released_leases": stale}

    def _drain_instead(self) -> bool:
        return self.scheduler is not None and not getattr(self._drain_local, "active", False)

    def _record_queue_reason(self, snapshot: dict) -> None:
        if self.scheduler is not None:
            self.scheduler.record_snapshot_reason(snapshot)

    def drain_queue(self) -> list[str]:
        """Offer free host slots to queued jobs, oldest first (spec 083).

        Each job goes through the normal admission path of ``get``. The pass
        stops at the first host-wide refusal (no slot, floor, policy), except
        that with no slot free it keeps looking for nested jobs that run on
        their waiting parent's slot and for jobs a reserved lane admits, and
        continues past refusals that concern one job (its workspace, an older
        job first, already admitted, a dependency wait, a launch failure).
        Re-entrant calls in the same thread are no-ops. Returns the ids of the
        jobs admitted to a slot or ended during the pass.
        """
        scheduler = self.scheduler
        if scheduler is None or getattr(self._drain_local, "active", False):
            return []
        self._drain_local.active = True
        changed = []
        try:
            scheduler.refresh_policy()
            # One finite pass: jobs accepted after it starts wait for the next.
            newest = scheduler.newest_queued()
            if newest is None:
                return changed
            after = None
            while True:
                page = scheduler.queued_in_order(after=after, limit=DRAIN_PAGE_SIZE)
                if not page:
                    return changed
                for accepted_at, job_id in page:
                    if (accepted_at, job_id) > newest:
                        return changed
                    full = scheduler.free_slots() <= 0
                    borrowing = scheduler.can_borrow(job_id) if (
                        not full or scheduler.is_nested(job_id)) else False
                    if full and not borrowing and not scheduler.lane_has_room(job_id):
                        # No slot for this one, but a nested job further on may
                        # still run on its waiting parent's slot, and a short
                        # job on a free reserved lane slot (decisions 0002, 0015).
                        continue
                    scheduler.last_refusal = None
                    held_before = scheduler.holds_slot(job_id) or scheduler.is_admitted(job_id)
                    try:
                        self.get(job_id, reconcile=False)
                    except Exception:
                        pass  # that job failed; the next one may still start
                    if (((scheduler.holds_slot(job_id) or scheduler.is_admitted(job_id))
                            and not held_before) or not scheduler.is_queued(job_id)):
                        changed.append(job_id)
                    if scheduler.last_refusal in HOST_WIDE_REFUSALS and not borrowing:
                        if scheduler.last_refusal == "capacity":
                            continue  # only nested jobs on a waiting parent's slot can start
                        return changed
                after = page[-1]
        finally:
            self._drain_local.active = False

    def read_output(self, job_id: str, query: OutputQuery | None = None):
        query = query or OutputQuery()
        snapshot = self.repository.snapshot(job_id)
        if any(not stream.get("available", True) for stream in snapshot.get("output", ())):
            raise RuntimeError("output_unavailable")
        # Resolve presentation policy before opening retained bytes.  A custom
        # profile's byte/event budget is an observation cap, not merely a
        # post-render truncation hint; this keeps source reads bounded as well.
        profile = self._output_profile(snapshot, query.profile)
        bounded = replace(
            query,
            max_bytes=min(query.max_bytes, profile.max_bytes),
            max_events=min(query.max_events, profile.max_events),
        )
        page = JobOutputStore(self.storage, self.repository, job_id).read(bounded)
        return present_output(page, profile)

    def _output_profile(self, snapshot: dict, name: str) -> OutputProfile:
        """Resolve a declarative presentation profile from the job composition."""
        from sandbox.config.runtime import BUILTIN_OUTPUT_PROFILES

        definitions = dict(BUILTIN_OUTPUT_PROFILES)
        if self.components is not None:
            spec = self.components.get("profiles") if hasattr(self.components, "get") else None
            configured = getattr(spec, "component", {}).get("output", {}) if spec is not None else {}
            if isinstance(configured, dict):
                definitions.update(configured)
        canonical = self.repository.submission_snapshot(snapshot["job_id"])
        if canonical and name == canonical.get("output_profile"):
            definition = canonical.get("output_profile_definition")
            if definition:
                return output_profile_from_definition(name, definition)
        definition = definitions.get(name)
        if not isinstance(definition, dict):
            raise RuntimeError("unknown_output_profile")
        return output_profile_from_definition(name, definition)

    def cancel(self, job_id: str, *, force: bool = False):
        snapshot = self.repository.snapshot(job_id)
        server_children = []
        if snapshot.get('kind') == 'server-cli':
            self.repository.server_cli_ancestry(job_id)  # refuse corrupt/cyclic parent links before traversal
            self.repository.request_server_cli_cancellation(job_id)
            pending = list(self.repository.children(job_id))
            seen = {job_id}
            while pending:
                child = pending.pop(0)
                if child['job_id'] in seen:
                    raise RuntimeError('job_descendant_cycle')
                seen.add(child['job_id'])
                if child['lifecycle'] in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}:
                    # A completed process is not signalled. Its active children
                    # still belong to the original cancellation authority.
                    pending.extend(self.repository.children(child['job_id']))
                    continue
                if child['lifecycle'] not in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}:
                    try:
                        server_children.append(self.cancel(child['job_id'], force=force))
                    except RuntimeError as exc:
                        if str(exc) != 'already_terminal':
                            raise
                        # The listed child can finish before recursive cancel
                        # reads it. Only a fresh positive terminal observation
                        # permits continuing to the parent's own live process.
                        current = self.repository.snapshot(child['job_id'])
                        if (current.get('job_id') != child['job_id'] or current.get('lifecycle')
                                not in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}):
                            raise
                        server_children.append(current)
        if self._is_aggregate(snapshot):
            children = self.repository.children(job_id)
            cancelled = []
            for child in children:
                if child["lifecycle"] not in {item.value for item in (
                    Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                    Lifecycle.CANCELLED, Lifecycle.INTERRUPTED,
                )}:
                    cancelled.append(self.cancel(child["job_id"], force=force))
            return self._get_parent(self.repository.snapshot(job_id)) | {"cancelled_children": cancelled}
        if snapshot["lifecycle"] in {item.value for item in (Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT, Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
            if server_children:
                return {**snapshot, 'cancelled_children': server_children}
            raise RuntimeError("already_terminal")
        process = snapshot.get("process") or {}
        if not process.get("child_pid") or not process.get("child_pgid"):
            if snapshot["lifecycle"] in {Lifecycle.ACCEPTED.value, Lifecycle.QUEUED.value}:
                if snapshot.get("queue_reason") == "sync_generation_launch_committed":
                    raise RuntimeError("process_launch_in_progress")
                try:
                    self.repository.transition(job_id, Lifecycle.CANCELLED,
                        termination_reason="cancelled_before_process_start",
                        expected_lifecycles=frozenset({Lifecycle.ACCEPTED.value,
                                                       Lifecycle.QUEUED.value}),
                        unless_queue_reason="sync_generation_launch_committed")
                except JobTransitionConflict:
                    # A launch won after the snapshot was read: decide again
                    # from the job's current state (lifecycles only move on).
                    return self.cancel(job_id, force=force)
                if self.scheduler is not None:
                    self.scheduler.release(job_id)
                self._finalize_terminal_workspace(job_id)
                if self._drain_instead():
                    self.drain_queue()
                return self.repository.snapshot(job_id)
            # The supervisor publishes the child identity immediately after
            # launching it. A caller can observe RUNNING in the small window
            # before that durable record is written; wait for publication, but
            # keep the same fail-closed refusal if it never arrives.
            if snapshot["lifecycle"] in {
                    Lifecycle.RUNNING.value, Lifecycle.CANCELLING.value,
            }:
                deadline = time.monotonic() + CHILD_IDENTITY_PUBLISH_WAIT_SECONDS
                while time.monotonic() < deadline:
                    time.sleep(0.01)
                    snapshot = self.repository.snapshot(job_id)
                    if snapshot["lifecycle"] in {item.value for item in (
                            Lifecycle.SUCCEEDED, Lifecycle.FAILED,
                            Lifecycle.TIMED_OUT, Lifecycle.CANCELLED,
                            Lifecycle.INTERRUPTED)}:
                        return snapshot
                    process = snapshot.get("process") or {}
                    if process.get("child_pid") and process.get("child_pgid"):
                        break
            if not process.get("child_pid") or not process.get("child_pgid"):
                raise RuntimeError("process_identity_mismatch")
        identity = ProcessIdentity(process["host_boot_id"], int(process["child_pid"]),
            process["child_start_identity"], process["supervisor_nonce_hash"], int(process["child_pgid"]))
        # Verify before the process-lifecycle transition and signal. The earlier
        # server-CLI lineage fence blocks admission/effects; it makes no claim
        # that this process was signalled or that owned work has stopped.
        if not verify_owned_process_identity(identity):
            raise RuntimeError("process_identity_mismatch")
        if snapshot["lifecycle"] != Lifecycle.CANCELLING.value:
            try:
                self.repository.transition(job_id, Lifecycle.CANCELLING)
            except ValueError:
                # A second canceller or the supervisor can win this transition.
                current = self.repository.snapshot(job_id)
                if current["lifecycle"] in {item.value for item in (
                        Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                        Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
                    return current
                if current["lifecycle"] != Lifecycle.CANCELLING.value:
                    raise
        current = self.repository.snapshot(job_id)
        if current["lifecycle"] != Lifecycle.CANCELLING.value:
            return current
        identity_fields = ("host_boot_id", "child_pid", "child_pgid",
                           "child_start_identity", "supervisor_nonce_hash")
        if any((current.get("process") or {}).get(key) != process.get(key)
               for key in identity_fields):
            raise RuntimeError("process_identity_mismatch")
        # A child can still exit in the short interval after verification.  The
        # supervisor sees the persisted intent and finalizes it as cancelled.
        try:
            delivered = signal_owned_process_group(identity, 9 if force else 15)
        except ProcessLookupError:
            delivered = False
        if not delivered:
            # The supervisor still owns terminal classification after a natural
            # exit. Persisted cancelling state is not a claim that a signal ran.
            return self.repository.snapshot(job_id) | {"signal_delivery": "process_unavailable"}
        return self.repository.snapshot(job_id)

    def list_artifacts(self, job_id: str):
        snapshot = self.repository.snapshot(job_id)
        return artifact_store.listed(snapshot, snapshot["artifacts"])

    def read_metrics(self, job_id: str, *, limit: int = 500):
        from sandbox.jobs import metrics
        try:
            index = self.repository.snapshot(job_id).get("metrics")
        except JobNotFound:
            return metrics.job_not_found(job_id)
        if index is not None and not index.get("available", True):
            return metrics.unavailable(job_id, "expired")
        try:
            samples = metrics.read(self.storage, job_id, limit=limit)
        except (OSError, ValueError):
            return metrics.unavailable(job_id, "unreadable")
        if not samples:
            # Cleanup can remove the file between the index and file reads.
            try:
                snapshot = self.repository.snapshot(job_id)
            except JobNotFound:
                return metrics.job_not_found(job_id)
            index = snapshot.get("metrics")
            reason = "expired" if index is not None and not index.get("available", True) else "missing"
            if reason == "missing" and snapshot.get("lifecycle") in (
                    Lifecycle.ACCEPTED, Lifecycle.QUEUED, Lifecycle.RUNNING, Lifecycle.CANCELLING):
                reason = "pending"
            return metrics.unavailable(job_id, reason)
        return {"ok": True, "job_id": job_id, "samples": samples}

    def _capture_read_completion(self, job_id: str) -> tuple:
        """Observe retained completion, not the running publication interval."""
        from sandbox.jobs.artifacts import ArtifactError
        rows = self.repository.server_cli_ancestry(job_id)
        if (not rows or rows[0]['job_id'] != job_id or rows[0]['kind'] != 'server-cli'
                or rows[0]['lifecycle'] not in {'succeeded', 'failed'}
                or any(row.get('server_cli_cancel_requested') is not False
                       or row['lifecycle'] in {'cancelling', 'cancelled', 'timed_out', 'interrupted'}
                       for row in rows)):
            raise ArtifactError('private capture completion is unavailable')
        return tuple((row['job_id'], row['parent_job_id'], row['lifecycle'],
                      row['server_cli_cancel_requested']) for row in rows)

    def get_artifact(self, job_id: str, artifact_id: str, *, offset: int = 0, max_bytes: int = 1_048_576) -> bytes:
        query = ArtifactQuery(artifact_id=artifact_id, offset=offset, max_bytes=max_bytes, encoding="bytes")
        for artifact in self.list_artifacts(job_id):
            if artifact["artifact_id"] == artifact_id:
                if artifact.get("status", "available") != "available":
                    artifact_store.require_available(artifact)
                from sandbox.jobs.artifacts import ArtifactError, PRIVATE_CAPTURE_KIND, read_private_capture
                if artifact.get('kind') == PRIVATE_CAPTURE_KIND:
                    completed = self._capture_read_completion(job_id)
                    content = read_private_capture(self.storage, job_id, artifact,
                        offset=query.offset, max_bytes=query.max_bytes)
                    if self._capture_read_completion(job_id) != completed:
                        raise ArtifactError('private capture completion changed while reading')
                    return content
                path = self.storage.job_dir(job_id) / artifact["stored_relative_path"]
                with path.open("rb") as handle:
                    handle.seek(query.offset)
                    return handle.read(query.max_bytes)
        raise ArtifactNotFound(job_id, artifact_id)

    def retry(self, job_id: str, *, request_id: str | None = None):
        previous = self.repository.get(job_id)
        if previous["kind"] in {"matrix", "plan"} or self.repository.children(job_id):
            raise RuntimeError("aggregate_retry_unsupported")
        if previous["lifecycle"] not in {item.value for item in (
                Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
            raise RuntimeError("job_not_terminal")
        canonical = self.repository.submission_snapshot(job_id)
        if canonical is not None:
            source = canonical["source"]
            submission = JobSubmission(
                kind=canonical["kind"], project_root=canonical["project_root"],
                project_identity=canonical["project_identity"], target_kind=canonical["target_kind"],
                remote_name=canonical.get("remote_name"), workspace_label=canonical["workspace_label"],
                workspace_mode=canonical["workspace_mode"], argv=tuple(canonical["argv"]),
                deadline_seconds=canonical["deadline_seconds"],
                source=SourceIdentity(source["identity"], source.get("commit"), source.get("dirty_digest"), source.get('content_digest')),
                request_id=request_id, retry_of_job_id=job_id,
                # Standalone jobs remain standalone. CI/matrix children retain
                # their actual parent, never a guessed root/self relationship.
                parent_job_id=previous.get("parent_job_id"),
                attempt=int(previous["attempt"]) + 1, cwd_relative=canonical["cwd_relative"],
                execution_profile=canonical["execution_profile"], output_profile=canonical["output_profile"],
                output_profile_definition=canonical.get("output_profile_definition"),
                deadline_source=canonical["deadline_source"], stall_seconds=canonical["stall_seconds"],
                deadline_reminder=canonical.get("deadline_reminder"),
                cancel_grace_seconds=canonical.get("cancel_grace_seconds", 20),
                cancel_on_stall=bool(canonical["cancel_on_stall"]),
                cleanup_policy=canonical["cleanup_policy"],
                materialization_source_root=canonical.get(
                    "materialization_source_root"),
                execution_policy_provenance=canonical.get("execution_policy_provenance"),
                environment_keys=tuple(canonical.get("environment_keys", ())),
                artifact_paths=tuple(canonical.get("artifact_paths", ())),
                depends_on=tuple(canonical.get("depends_on", ())),
                failure_policy=canonical.get("failure_policy", "fail-fast"),
                compatibility_differences=tuple(canonical.get("compatibility_differences", ())),
            )
        else:
            # Safe legacy fallback for rows accepted before schema v3. Only
            # fields historically persisted in bounded columns/tables can be
            # reconstructed; absent artifact declarations are not invented.
            snapshot = self.repository.snapshot(job_id)
            differences = tuple({
                "id": item["difference_id"], "workflow": item.get("workflow_path", ""),
                "location": item.get("location", ""), "severity": item.get("severity", "notice"),
                "accepted": bool(item.get("accepted")), "detail": item.get("detail", ""),
                "catalog_version": item.get("catalog_version", "unknown"),
            } for item in snapshot.get("compatibility_differences", ()))
            submission = JobSubmission(
                kind=previous["kind"], project_root=previous["project_root"],
                project_identity=previous["project_identity"], target_kind=previous["target_kind"],
                remote_name=previous["remote_name"], workspace_label=previous["workspace_label"],
                workspace_mode=previous["workspace_mode"], argv=tuple(json.loads(previous["command_json"])),
                deadline_seconds=previous["deadline_seconds"],
                source=SourceIdentity(previous["source_identity"], previous["source_commit"],
                                      previous["source_dirty_digest"]),
                request_id=request_id, retry_of_job_id=job_id,
                parent_job_id=previous.get("parent_job_id"), attempt=int(previous["attempt"]) + 1,
                cwd_relative=previous["cwd_relative"], execution_profile=previous["execution_profile"],
                output_profile=previous["output_profile"], deadline_source=previous["deadline_source"],
                deadline_reminder=previous.get("deadline_reminder"), stall_seconds=previous["stall_seconds"],
                cancel_grace_seconds=previous.get("cancel_grace_seconds", 20),
                cancel_on_stall=bool(previous["cancel_on_stall"]),
                cleanup_policy=previous["cleanup_policy"],
                execution_policy_provenance=json.loads(previous.get("execution_policy_provenance_json") or "{}"),
                environment_keys=tuple(json.loads(previous["environment_keys_json"])),
                depends_on=tuple(json.loads(previous.get("depends_on_json") or "[]")),
                failure_policy=previous.get("failure_policy", "fail-fast"),
                compatibility_differences=differences,
            )
        return self.submit(submission)

    def cleanup(self, job_id: str, *, logs: bool = True, artifacts: bool = True,
                metrics: bool = True) -> dict:
        import shutil
        state = self.repository.get(job_id)
        if state.get('kind') == 'server-cli' and any(
                child['lifecycle'] not in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}
                for child in self.repository.children(job_id)):
            raise RuntimeError('nested_job_cleanup_protected')
        if state["lifecycle"] not in {item.value for item in (Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT, Lifecycle.CANCELLED, Lifecycle.INTERRUPTED)}:
            raise RuntimeError("active_job_protected")
        directory = self.storage.job_dir(job_id)
        removed = []
        workspace_cleanup_pending = False
        workspace_cleanup_failed = False
        retired_materialization = False
        started = []  # kinds whose removal began; a failure may leave them partial
        # Retire the materialization before deleting anything: if retirement
        # refuses, the job's files stay in place and nothing is reported removed.
        if (artifacts and self.workspace_registry is not None and
                hasattr(self.workspace_registry, "retire_terminal_materialization") and
                (not hasattr(self.workspace_registry, "has_retained_materialization") or
                 self.workspace_registry.has_retained_materialization(state))):
            retired_materialization = self.workspace_registry.retire_terminal_materialization(state)
        cleanup_state = "retained"
        try:
            if logs:
                output = directory / "output"
                if output.exists():
                    started.append("logs"); shutil.rmtree(output); removed.append("logs")
            if artifacts:
                artifact_dir = directory / "artifacts"
                if artifact_dir.exists():
                    started.append("artifacts"); shutil.rmtree(artifact_dir); removed.append("artifacts")
                if retired_materialization:
                    removed.append("workspace_materialization")
                if (self.workspace_registry is not None and
                        hasattr(self.workspace_registry, "release_terminal_job") and
                        state.get("kind") == "ci" and
                        state.get("cleanup_state") != "completed"):
                    try:
                        rel_res = self.workspace_registry.release_terminal_job(state, self.repository)
                        from sandbox.resources.ci_teardown import cleanup_completed
                        if cleanup_completed(rel_res):
                            removed.append("workspace_cleanup")
                        elif not (isinstance(rel_res, dict) and rel_res.get("ok") is True):
                            workspace_cleanup_failed = True
                        workspace_cleanup_pending = not cleanup_completed(rel_res)
                    except Exception:
                        workspace_cleanup_failed = True
                        workspace_cleanup_pending = True

            if metrics:
                metric_file = directory / "metrics.jsonl"
                metric_dir = directory / "metrics"
                metric_removed = False
                if metric_file.exists() or metric_dir.exists():
                    started.append("metrics")
                if metric_file.exists():
                    metric_file.unlink()
                    metric_removed = True
                if metric_dir.exists():
                    shutil.rmtree(metric_dir)
                    metric_removed = True
                if metric_removed:
                    removed.append("metrics")
            self.repository.mark_retained_metadata_unavailable(
                job_id, logs=logs, artifacts=artifacts, metrics=metrics)
            remaining = any((directory / name).exists() for name in ("output", "artifacts", "metrics", "metrics.jsonl"))
            if (not remaining and self.workspace_registry is not None and
                    hasattr(self.workspace_registry, "has_retained_materialization")):
                remaining = self.workspace_registry.has_retained_materialization(state)
            if (not remaining and not workspace_cleanup_pending and
                    hasattr(self.workspace_registry, "forget_request_workspace") and
                    self.workspace_registry.forget_request_workspace(state, self.repository)):
                removed.append("workspace_record")
            cleanup_state = "retained" if remaining or workspace_cleanup_pending else "completed"
            self.repository.set_cleanup_state(job_id, cleanup_state)
        except Exception:
            # A step failed after data may already be gone: keep the true
            # removal record, mark it retained and report the failure.
            workspace_cleanup_failed = True
            cleanup_state = "retained"
            if retired_materialization and "workspace_materialization" not in removed:
                removed.append("workspace_materialization")
            removed.extend(kind for kind in started if kind not in removed)
            try:
                self.repository.mark_retained_metadata_unavailable(
                    job_id, logs="logs" in removed, artifacts="artifacts" in removed,
                    metrics="metrics" in removed)
            except Exception:
                pass
            try:
                self.repository.set_cleanup_state(job_id, cleanup_state)
            except Exception:
                pass
        return {"ok": not workspace_cleanup_failed, "job_id": job_id, "removed": removed, "cleanup_state": cleanup_state}

    def retention_sweep(self, *, retention_days: int = 7, limit: int = 200,
                        storage_pressure: bool = False,
                        cursor: str | None = None,
                        cursor_job_id: str | None = None,
                        max_scanned: int | None = None) -> dict:
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
            raise ValueError("retention_days must be a non-negative whole number")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive whole number")
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=retention_days)
        ci_cutoff = now - timedelta(days=min(CI_RETENTION_DAYS, retention_days))
        cleaned = []
        sweep_ok = True
        if storage_pressure and not self.storage.is_under_pressure():
            storage_pressure = False
        before_finished_at = None if storage_pressure else cutoff.isoformat().replace("+00:00", "Z")
        if max_scanned is None:
            max_scanned = max(limit * 2, 200)
        elif isinstance(max_scanned, bool) or not isinstance(max_scanned, int) or max_scanned < 1:
            raise ValueError("max_scanned must be a positive whole number")
        total_scanned = 0
        explicit_cursor = cursor is not None or cursor_job_id is not None
        current_cursor = cursor if cursor is not None else cursor_job_id
        if not explicit_cursor and hasattr(self.repository, "get_retention_bookmark"):
            current_cursor = self.repository.get_retention_bookmark(storage_pressure=storage_pressure)
        truncated = False
        exhausted = False

        if not hasattr(self.repository, "list_retention_candidates"):
            raise NotImplementedError(
                "Job repository must support list_retention_candidates for retention sweeps"
            )

        while len(cleaned) < limit and total_scanned < max_scanned:
            batch_limit = min(limit - len(cleaned), 50, max_scanned - total_scanned)
            try:
                rows = self.repository.list_retention_candidates(
                    limit=batch_limit,
                    before_finished_at=before_finished_at,
                    ci_before_finished_at=(ci_cutoff.isoformat().replace("+00:00", "Z")
                                           if not storage_pressure and ci_cutoff != cutoff else None),
                    cursor_job_id=current_cursor,
                )
            except ValueError as exc:
                if explicit_cursor or current_cursor is None or "cursor is stale" not in str(exc):
                    raise
                current_cursor = None
                continue
            if not rows:
                exhausted = True
                break
            if len(rows) < batch_limit:
                exhausted = True
            total_scanned += len(rows)
            for row in rows:
                current_cursor = row["job_id"]
                if row.get("lifecycle") not in {item.value for item in (
                    Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                    Lifecycle.CANCELLED, Lifecycle.INTERRUPTED,
                )}:
                    continue
                finished = _parse_retention_timestamp(row.get("finished_at"))
                job_cutoff = ci_cutoff if row.get("kind") == "ci" else cutoff
                if finished is None:
                    finished = _parse_retention_timestamp(row.get("accepted_at"))
                if finished is None:
                    if not storage_pressure:
                        continue
                elif not storage_pressure and finished > job_cutoff:
                    # Do not declare entire sweep exhausted on a single row!
                    # Skip future/anomalous row and continue scanning.
                    continue

                retained_materialization = False
                materialization_error = False
                if (self.workspace_registry is not None and
                        hasattr(self.workspace_registry, "has_retained_materialization")):
                    try:
                        retained_materialization = self.workspace_registry.has_retained_materialization(row)
                    except Exception:
                        materialization_error = True

                if materialization_error:
                    sweep_ok = False
                    cleaned.append({
                        "cleanup_state": "retained",
                        "job_id": row["job_id"],
                        "ok": False,
                        "removed": [],
                    })
                elif ((storage_pressure or finished is None or finished <= job_cutoff) and
                        (row.get("cleanup_state") != "completed" or
                         retained_materialization)):
                    try:
                        outcome = self.cleanup(row["job_id"])
                    except Exception:
                        sweep_ok = False
                        outcome = {
                            "cleanup_state": "retained",
                            "job_id": row["job_id"],
                            "ok": False,
                            "removed": [],
                        }
                    else:
                        if not outcome.get("ok", True):
                            sweep_ok = False
                    if outcome.get("removed") or not outcome.get("ok", True):
                        cleaned.append(outcome)
                if storage_pressure and not self.storage.is_under_pressure():
                    exhausted = True
                    break
                if len(cleaned) >= limit:
                    break
            if exhausted:
                break

        if not exhausted and (len(cleaned) >= limit or total_scanned >= max_scanned):
            truncated = True
            out_cursor = current_cursor
        else:
            truncated = False
            out_cursor = None

        if not explicit_cursor and hasattr(self.repository, "set_retention_bookmark"):
            self.repository.set_retention_bookmark(out_cursor if truncated else None,
                                                   storage_pressure=storage_pressure)

        return {
            "ok": sweep_ok,
            "retention_days": retention_days,
            "storage_pressure": storage_pressure,
            "cleaned": cleaned,
            "limit": limit,
            "cursor": out_cursor,
            "truncated": truncated,
        }

    def submit_matrix(self, submissions: list[JobSubmission], *, allow_project_variants: bool = False) -> dict:
        from contextlib import ExitStack
        from sandbox.workspaces.content import checkout_guard, verify_content
        for item in submissions:
            require_safe_argv(item.argv)  # Before the parent and its first children are recorded.
            _require_measured_materialization(item)
        with ExitStack() as stack:
            roots = sorted({item.project_root for item in submissions if item.source.content_digest is not None})
            for root in roots:
                stack.enter_context(checkout_guard(root))
            for item in submissions:
                if item.source.content_digest is not None:
                    verify_content(item.project_root, item.source.content_digest, expected_commit=item.source.commit)
            return self._submit_matrix_bound(submissions, allow_project_variants=allow_project_variants)

    def _submit_matrix_bound(self, submissions, *, allow_project_variants):
        if not submissions:
            raise ValueError("matrix requires at least one child submission")
        first = submissions[0]
        if any(item.target_kind != first.target_kind or item.remote_name != first.remote_name or
               (not allow_project_variants and item.project_root != first.project_root)
               for item in submissions):
            raise ValueError("matrix children must share one target and project")
        submissions = self._order_matrix_submissions(submissions)
        parent = JobSubmission(
            kind="matrix", project_root=first.project_root,
            project_identity=first.project_identity, target_kind=first.target_kind,
            remote_name=first.remote_name, workspace_label="matrix-parent",
            argv=("sandbox-matrix-parent",), deadline_seconds=max(item.deadline_seconds for item in submissions),
            source=first.source, workspace_mode="persistent", output_profile=first.output_profile,
            execution_profile=first.execution_profile, deadline_source=first.deadline_source,
            failure_policy="continue" if all(item.failure_policy == "continue" for item in submissions)
            else "fail-fast",
        )
        parent_row, replay = self.repository.accept(parent)
        if replay:
            return self._get_parent(parent_row)
        self.storage.job_dir(parent_row["job_id"], create=True)
        accepted = []
        for submission in submissions:
            if submission.workspace_mode != "isolated":
                raise ValueError("matrix children require isolated workspaces")
            accepted.append(self.submit(replace(submission, parent_job_id=parent_row["job_id"])))
        return {**self._accepted(parent_row, replay=False), "kind": "matrix", "parent_job_id": parent_row["job_id"],
                "children": accepted, "summary": {"submitted": len(accepted)}}

    @staticmethod
    def _order_matrix_submissions(submissions: list[JobSubmission]) -> list[JobSubmission]:
        """Topologically order label-based matrix edges before acceptance.

        The registry stores edges as stable workspace labels so a remote control
        request can be replayed without exposing internal job IDs. Ordering the
        batch first also handles YAML where a dependent job is declared before
        its prerequisite.
        """
        by_label = {item.workspace_label: item for item in submissions}
        if len(by_label) != len(submissions):
            raise ValueError("matrix workspace labels must be unique")
        pending = list(submissions)
        ordered: list[JobSubmission] = []
        completed: set[str] = set()
        while pending:
            if any(label not in by_label for item in pending for label in item.depends_on):
                raise ValueError("matrix dependency references an unknown workspace label")
            ready = [item for item in pending if all(label in completed for label in item.depends_on)]
            if not ready:
                raise ValueError("matrix dependency graph contains a cycle")
            for item in ready:
                ordered.append(item)
                completed.add(item.workspace_label)
                pending.remove(item)
        return ordered
