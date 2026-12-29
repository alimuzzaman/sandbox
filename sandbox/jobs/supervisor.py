"""Detached host-local supervisor for durable job execution."""

from __future__ import annotations

import argparse
import json
import os
import selectors
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path

from . import digest
from .models import CI_MAX_AGE_SECONDS, Health, Lifecycle
from .output import JobOutputStore, OutputError
from .process import capture_process_identity
from .registry import JobRepository
from .storage import JobStorage
from .artifacts import collect as collect_artifacts, keep_after_failure
from .metrics import append as append_metric, sample as sample_metric
from sandbox.services.redaction import redact_structure, redact_text
from . import exec_reaper

# Waits out the install gate's hold of job admission (pins.INSTALL_GATE),
# which the unit's TimeoutStopSec=30 bounds, and other short writers.
SUPERVISOR_BUSY_TIMEOUT_MS = 60_000

# The process group is read with ``ps``: soon after launch and after both
# output pipes close, then ever less often, down to once a second.
_PROBE_MIN_SECONDS = 0.05
_PROBE_MAX_SECONDS = 1.0
# Between two ``ps`` runs, how often the job's own process tree is read.
_TREE_SECONDS = 0.05
_TREE_LIMIT = 256
# After SIGKILL, how much longer to keep asking a ``ps`` that does not answer.
_UNREADABLE_STOP_SECONDS = 10.0


def _server_cli_parent_reason(descriptor, repository):
    parent = descriptor.get('server_cli_parent')
    context = descriptor.get('authoritative_context') or {}
    if not isinstance(context, dict):
        return 'parent_context_unavailable'
    selected = context.get('execution_kind') == 'server-cli'
    if parent is None and not selected:
        return None
    from datetime import datetime, timezone
    try:
        from .server_cli_lineage import check_server_cli_lineage, ServerCliLineageError
        if parent is not None:
            deadline = datetime.fromisoformat(parent['deadline_at'])
            if datetime.now(timezone.utc) >= deadline:
                return 'parent_deadline_exceeded'
        # Old descriptors retain their immediate link; the repository follows
        # that actual chain rather than trusting a caller-supplied root ID.
        current_job = descriptor.get('job_id')
        job_id = current_job if current_job is not None else parent['job_id']
        rows = repository.server_cli_ancestry(job_id)
        if (not isinstance(rows, list) or not rows or rows[0].get('kind') != 'server-cli'
                or (current_job is not None and rows[0].get('job_id') != current_job)
                or (current_job is not None and parent is not None and rows[0].get('parent_job_id') != parent['job_id'])):
            return 'parent_context_unavailable'
        check_server_cli_lineage(rows, pending_self=current_job is not None)
    except ServerCliLineageError as exc:
        return exc.reason
    except Exception:
        return 'parent_context_unavailable'
    return None


_CHILD_CONTEXT_KEYS = {
    "job_id": "SANDBOX_DURABLE_JOB_ID",
    "execution_kind": 'SANDBOX_DURABLE_EXECUTION_KIND',
    "request_id": "SANDBOX_DURABLE_REQUEST_ID",
    "project_identity": "SANDBOX_DURABLE_PROJECT_IDENTITY",
    "project_root_digest": "SANDBOX_DURABLE_PROJECT_ROOT_DIGEST",
    "source_identity": "SANDBOX_DURABLE_SOURCE_IDENTITY",
    "source_commit": "SANDBOX_DURABLE_SOURCE_COMMIT",
    "source_dirty_digest": "SANDBOX_DURABLE_SOURCE_DIRTY_DIGEST",
    # WordPress exec jobs only (exec_reaper.BOUND_KINDS): the job's deadline
    # in epoch seconds, the receipt the command's outcome is reported in, the
    # registry ID its container carries as a label, and the registry's path
    # (read once before the command starts, for the job's lifecycle).
    "deadline_at": "SANDBOX_DURABLE_DEADLINE_AT",
    "exec_receipt": "SANDBOX_DURABLE_EXEC_RECEIPT",
    "exec_registry_id": "SANDBOX_DURABLE_EXEC_REGISTRY_ID",
    "exec_registry": "SANDBOX_DURABLE_EXEC_REGISTRY",
}
_EXEC_CONTEXT = ("deadline_at", "exec_receipt", "exec_registry_id", "exec_registry")


@contextmanager
def _child_identity_context(value: object, environment=None):
    """Temporarily add only fixed authoritative keys for one child launch.

    The detached supervisor is single-purpose. This intentionally does not
    enumerate, copy, unpack, log, or persist the inherited environment.
    """
    context = value if isinstance(value, dict) else {}
    if environment is not None:
        # Only the adapter's explicit synthetic identity environment is copied,
        # never os.environ. Other durable jobs retain their existing behavior.
        child = dict(environment)
        for field, environment_key in _CHILD_CONTEXT_KEYS.items():
            item = context.get(field)
            if item is None:
                continue
            if not isinstance(item, str) or not item or '\0' in item:
                raise ValueError('durable child identity context is invalid')
            child[environment_key] = item
        yield child
        return
    previous = {}
    changed = []
    try:
        for field, environment_key in _CHILD_CONTEXT_KEYS.items():
            item = context.get(field)
            if item is None:
                continue
            if not isinstance(item, str) or not item or "\x00" in item:
                raise ValueError("durable child identity context is invalid")
            previous[environment_key] = os.environ.get(environment_key)
            os.environ[environment_key] = item
            changed.append(environment_key)
        yield
    finally:
        for environment_key in changed:
            old = previous[environment_key]
            if old is None:
                os.environ.pop(environment_key, None)
            else:
                os.environ[environment_key] = old


def _linux_cgroup_path(pid: int) -> str | None:
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text(
                encoding="ascii").splitlines():
            hierarchy, controllers, path = line.split(":", 2)
            if hierarchy == "0" and controllers == "" and path.startswith("/"):
                return path
    except (OSError, UnicodeError, ValueError):
        return None
    return None


def _inherited_server_cli_stdin(descriptor, current, *, fd=0):
    binding = descriptor.get('anonymous_input')
    if binding is None:
        return subprocess.DEVNULL
    from .anonymous_input import validate_inherited_input
    if current.get('kind') != 'server-cli':
        raise RuntimeError('anonymous input requires the fixed server CLI contract')
    proof = json.loads(current.get('execution_policy_provenance_json') or '{}')
    if (not isinstance(binding, dict) or proof.get('server_cli.stdin_sha256') != binding.get('sha256')
            or proof.get('server_cli.stdin_size') != str(binding.get('size'))):
        raise RuntimeError('retained anonymous input binding changed')
    stdin = validate_inherited_input(fd, binding)
    os.lseek(stdin, 0, os.SEEK_SET)
    return stdin


def _server_cli_deadline_remaining(descriptor, current):
    value = descriptor.get('server_cli_deadline_at')
    if value is None:
        return None
    if current.get('kind') != 'server-cli':
        raise RuntimeError('absolute owner deadline requires the fixed CLI job')
    proof = json.loads(current.get('execution_policy_provenance_json') or '{}')
    if proof.get('server_cli.absolute_deadline_at') != value:
        raise RuntimeError('retained original deadline changed')
    from sandbox.application.server_cli_exec import remaining_deadline
    return remaining_deadline(value)


def run_descriptor(path: str | Path) -> int:
    descriptor_path = Path(path).resolve()
    descriptor = json.loads(descriptor_path.read_text())
    job_id = descriptor["job_id"]
    # A supervisor outlives installs and other short registry writers: wait
    # out a held write lock rather than fail the job with "database is locked".
    # Admission already initialized this registry. Opening it must not take
    # the global writer lock for schema initialization again.
    repository = JobRepository.open_existing(
        descriptor["registry_path"], read_only=False, busy_timeout_ms=SUPERVISOR_BUSY_TIMEOUT_MS)
    storage = JobStorage(descriptor["runtime_dir"], free_disk_reserve=descriptor.get("free_disk_reserve", 0))
    command = None
    selector = None
    release_authority = True
    observed_descendants: set[int] = set()
    exec_receipt = None
    exec_job = False
    exec_registry_id = None
    try:
        current = repository.get(job_id)
        if current["lifecycle"] in {
                Lifecycle.SUCCEEDED.value, Lifecycle.FAILED.value, Lifecycle.TIMED_OUT.value,
                Lifecycle.CANCELLED.value, Lifecycle.INTERRUPTED.value,
        }:
            return 0
        if current["lifecycle"] not in {Lifecycle.ACCEPTED.value, Lifecycle.QUEUED.value}:
            raise RuntimeError(f"supervisor cannot start a {current['lifecycle']} job")
        identity = capture_process_identity(os.getpid())
        if identity is None:
            raise RuntimeError("could not capture supervisor process identity")
        repository.put_process_identity(job_id, host_boot_id=identity.host_boot_id,
            supervisor_pid=identity.pid, supervisor_start_identity=identity.start_identity,
            supervisor_nonce_hash=descriptor["nonce_hash"])
        repository.transition(job_id, Lifecycle.RUNNING)
        output = JobOutputStore(storage, repository, job_id, secrets=descriptor.get("redaction_secrets", ()))
        ci_deadline = None
        if current["kind"] == "ci":
            accepted = datetime.fromisoformat(current["accepted_at"].replace("Z", "+00:00"))
            if accepted.tzinfo is None:
                raise ValueError("CI acceptance time has no time zone")
            remaining = accepted.timestamp() + CI_MAX_AGE_SECONDS - time.time()
            if remaining <= 0:
                repository.transition(job_id, Lifecycle.TIMED_OUT, termination_reason="deadline_exceeded")
                return 124
            ci_deadline = time.monotonic() + remaining
            descriptor["deadline_seconds"] = min(int(descriptor["deadline_seconds"]), max(1, int(remaining)))
        parent_reason = _server_cli_parent_reason(descriptor, repository)
        if parent_reason is not None:
            repository.transition(job_id, Lifecycle.TIMED_OUT if parent_reason == 'parent_deadline_exceeded' else Lifecycle.CANCELLED,
                termination_reason=parent_reason)
            return 124 if parent_reason == 'parent_deadline_exceeded' else 130
        if _managed_native_job(descriptor):
            if descriptor.get('anonymous_input') is not None:
                raise RuntimeError('anonymous input is unavailable for managed project execution')
            return _run_managed_native(descriptor, repository, output)
        stdin = _inherited_server_cli_stdin(descriptor, current)
        original_remaining = _server_cli_deadline_remaining(descriptor, current)
        child_context = dict(descriptor.get("authoritative_context") or {})
        for field in _EXEC_CONTEXT:
            child_context.pop(field, None)
        if (child_context.get("execution_kind") in exec_reaper.BOUND_KINDS
                and descriptor.get('environment') is None):
            # The child labels its one-off container with this job and registry ID.
            exec_job = True
            try:
                exec_registry_id = exec_reaper.registry_id(repository)
                child_context["exec_registry_id"] = exec_registry_id
            except Exception:  # noqa: BLE001 - without it the child refuses to launch
                pass
            child_context["exec_registry"] = str(repository.path)
            exec_receipt = storage.job_dir(job_id) / exec_reaper.RECEIPT_NAME
            exec_reaper.write_receipt(exec_receipt, {"state": "reserved"})
            child_context["deadline_at"] = f"{time.time() + int(descriptor['deadline_seconds']):.3f}"
            child_context["exec_receipt"] = str(exec_receipt)
        with _child_identity_context(child_context, descriptor.get('environment')) as environment:
            command = subprocess.Popen(
                descriptor["argv"], cwd=descriptor["cwd"],
                env=environment, stdin=stdin,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, close_fds=True)
        release_authority = False
        child = capture_process_identity(command.pid)
        if child is None:
            raise RuntimeError("could not capture child process identity")
        # ``start_new_session=True`` makes the child its own process-group
        # leader.  Reading its group with ``os.getpgid`` races a fast command
        # that exits between identity capture and the lookup; its PID is the
        # authoritative group ID established at launch.
        repository.put_process_identity(job_id, host_boot_id=identity.host_boot_id,
            supervisor_pid=identity.pid, supervisor_start_identity=identity.start_identity,
            supervisor_nonce_hash=descriptor["nonce_hash"], child_pid=command.pid,
            child_pgid=command.pid,
            child_cgroup_path=(
                child_cgroup if (child_cgroup := _linux_cgroup_path(command.pid))
                not in {None, "/", _linux_cgroup_path(os.getpid())} else None),
            child_start_identity=child.start_identity)
        observed_at = _iso()
        repository.put_heartbeat(job_id, supervisor_at=observed_at, health_evidence={
            "process_alive": True, "child_observed": True, "owned_descendants": [],
        }, child_observed_at=observed_at, last_activity_at=observed_at,
            last_progress_at=observed_at)
        selector = selectors.DefaultSelector()
        selector.register(command.stdout, selectors.EVENT_READ, "stdout")
        selector.register(command.stderr, selectors.EVENT_READ, "stderr")
        deadline = time.monotonic() + int(descriptor["deadline_seconds"])
        if ci_deadline is not None:
            deadline = min(deadline, ci_deadline)
        if original_remaining is not None:
            deadline = min(deadline, time.monotonic() + _server_cli_deadline_remaining(descriptor, current))
        next_metric = time.monotonic()
        timed_out = False
        stall_cancelled = False
        last_metric_digest = None
        last_progress_monotonic = time.monotonic()
        last_progress_at = _iso()
        next_probe, probe_interval, streams_open = 0.0, _PROBE_MIN_SECONDS, True
        next_tree, tree = 0.0, set()
        # A stalled job's heartbeat is written once a second, not on every
        # 50 ms pass: each write moves the registry WAL, and a registry that
        # changes faster than a snapshot reads it refuses every nested apply's
        # admission (recovery_context_invalid, xspeed-dev 2026-11-22).
        next_stall_beat = 0.0
        leader_alive, group_running, active_descendants = True, True, []
        streams_eof = False
        stopped = True
        group_exited = False

        while True:
            now = time.monotonic()
            parent_reason = _server_cli_parent_reason(descriptor, repository)
            if parent_reason is not None:
                if parent_reason == 'parent_deadline_exceeded':
                    timed_out = True
                if repository.get(job_id)['lifecycle'] != Lifecycle.CANCELLING.value:
                    repository.transition(job_id, Lifecycle.CANCELLING, termination_reason=parent_reason)
            if streams_open and not selector.get_map():
                # Both pipes just closed: the command is probably ending.
                streams_open, next_probe, probe_interval = False, now, _PROBE_MIN_SECONDS
            if now >= next_tree:
                tree = _group_children(command.pid, tree)
                observed_descendants.update(tree)
                next_tree = now + _TREE_SECONDS
            probed = now >= next_probe or now >= deadline
            if probed:
                # A slow or failed ``ps`` says nothing about the job: keep the
                # last answer and ask again.
                with suppress(OSError, subprocess.SubprocessError):
                    leader_alive, group_running, active_descendants = _group_state(command)
                    observed_descendants.update(active_descendants)
                next_probe = time.monotonic() + probe_interval
                probe_interval = min(probe_interval * 2, _PROBE_MAX_SECONDS)

            if not group_running:
                group_exited = True
                drained = _drain_selector(selector, output, max_duration=1.0)
                streams_eof = drained and not bool(selector.get_map())
                break

            if time.monotonic() >= next_metric and group_running:
                metric = append_metric(storage, repository, job_id, sample_metric(command.pid))
                movement_digest = metric.get("movement_digest")
                metric_movement = movement_digest is not None and movement_digest != last_metric_digest
                if metric_movement:
                    last_progress_monotonic = time.monotonic()
                    last_progress_at = _iso()
                last_metric_digest = movement_digest
                repository.put_heartbeat(job_id, supervisor_at=_iso(), health_evidence={
                    "process_alive": True, "metric_movement": metric_movement,
                    "owned_descendants": sorted(active_descendants),
                }, last_metric_at=_iso(), last_progress_at=last_progress_at,
                    metric_digest=str(movement_digest or ""))
                next_metric = time.monotonic() + 1

            stall_seconds = int(descriptor.get("stall_seconds", 300))
            stalled = group_running and (time.monotonic() - last_progress_monotonic >= stall_seconds)
            if stalled and time.monotonic() >= next_stall_beat:
                next_stall_beat = time.monotonic() + 1
                repository.put_heartbeat(job_id, supervisor_at=_iso(), health_evidence={
                    "process_alive": True, "stalled": True,
                    "cancel_on_stall": bool(descriptor.get("cancel_on_stall", False)),
                    "owned_descendants": sorted(active_descendants),
                }, last_progress_at=last_progress_at)
            # Each stop below first looks at the group again: one that already
            # exited by itself gets the fuller check after this loop.
            if stalled and not stall_cancelled and descriptor.get("cancel_on_stall", False):
                if not probed:
                    next_probe = 0.0
                    continue
                stall_cancelled = True
                repository.transition(job_id, Lifecycle.CANCELLING)
                stopped = _stop_failed_child(command, int(descriptor.get("cancel_grace_seconds", 20)))
                drained = _drain_selector(selector, output, max_duration=1.0)
                streams_eof = drained and not bool(selector.get_map())
                break

            if time.monotonic() >= deadline and group_running:
                if not probed:
                    continue
                timed_out = True
                stopped = _stop_failed_child(command, int(descriptor.get("cancel_grace_seconds", 20)))
                drained = _drain_selector(selector, output, max_duration=1.0)
                streams_eof = drained and not bool(selector.get_map())
                break

            if repository.get(job_id)["lifecycle"] == Lifecycle.CANCELLING.value:
                if not probed:
                    next_probe = 0.0
                    continue
                stopped = _stop_failed_child(command, int(descriptor.get("cancel_grace_seconds", 20)))
                drained = _drain_selector(selector, output, max_duration=1.0)
                streams_eof = drained and not bool(selector.get_map())
                break

            if selector.get_map():
                remaining_deadline = max(0.01, deadline - time.monotonic())
                select_timeout = min(0.05, remaining_deadline)
                events = selector.select(timeout=select_timeout)
                for key, _ in events:
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if chunk:
                        output.append(key.data, chunk)
                        last_progress_monotonic = time.monotonic()
                        last_progress_at = _iso()
                        repository.put_heartbeat(job_id, supervisor_at=_iso(), health_evidence={
                            "process_alive": True, "progress": True,
                            "owned_descendants": sorted(active_descendants),
                        }, last_output_at=_iso(), last_activity_at=_iso(), last_progress_at=last_progress_at)
                    else:
                        selector.unregister(key.fileobj)
            else:
                time.sleep(0.05)

        if not stopped:
            raise RuntimeError("owned job work cessation could not be proven")
        # A group that exited by itself was stopped by nothing, so prove its
        # cessation here, while the unreaped leader still pins its group and
        # session IDs against reuse.
        unproven = (_normal_exit_unproven(command, job_id, observed_descendants, streams_eof)
                    if group_exited else None)
        return_code = command.wait(timeout=1)

        release_authority = stopped
        selector.close()
        command.stdout.close()
        command.stderr.close()
        output.finish("stdout")
        output.finish("stderr")
        integrity = output.complete()
        output_completeness = "complete" if streams_eof else "partial"
        # Docker can accept a create after the child process group exits.
        # Terminal exec status alone cannot prove source consumer cessation.
        cessation = json.dumps({"owned_work_stopped": not exec_job, "stop_error": None,
            "owned_descendants": sorted(observed_descendants),
            **({"unproven": "exec_container_cessation_unverified"} if exec_job else {})})
        if unproven is not None:
            # Something the job started may still run: record that instead
            # of the proof, so no lease takeover or recovery relies on it.
            cessation = json.dumps({"owned_work_stopped": False, "stop_error": None,
                "owned_descendants": sorted(observed_descendants), "unproven": unproven})
        receipt = exec_reaper.read_receipt(exec_receipt) if exec_receipt is not None else None
        if receipt is not None:
            if receipt.get("output_complete") is False:
                # The container's streams were cut short or never attached:
                # the retained output is not the command's whole output.
                output_completeness = "partial"
            # Which of the command's streams was cut at its bound, each on its
            # own, in the job's durable result.
            cessation = json.dumps({**json.loads(cessation), **{
                f"{stream}_truncated": receipt.get(f"{stream}_truncated") is True
                for stream in ("stdout", "stderr")}})
            if receipt.get("outcome") == "deadline_exceeded":
                # The child stopped the command at the job's own deadline,
                # keeping time to remove its container: a deadline expiry,
                # unlike an argv that itself exits 124.
                timed_out = True
                return_code = 124

        # A failed run's reports are what its reader needs. Keep them while the
        # workspace is still this job's; nothing here changes the outcome below.
        if (timed_out or stall_cancelled or return_code != 0
                or repository.get(job_id)["lifecycle"] == Lifecycle.CANCELLING.value):
            keep_after_failure(storage, repository, descriptor)
        if timed_out:
            # A timed-out WordPress exec always records 124, whatever signal
            # ended its child, as the job's own result says.
            terminal_exit_code = 124 if (exec_job or return_code is None or return_code == 0) \
                else return_code
            repository.transition(job_id, Lifecycle.TIMED_OUT, exit_code=terminal_exit_code,
                termination_reason="deadline_exceeded", output_completeness=output_completeness,
                integrity_sha256=integrity, result_json=cessation)
            return 124
        if stall_cancelled:
            terminal_exit_code = 130 if (return_code is None or return_code == 0) else return_code
            repository.transition(job_id, Lifecycle.CANCELLED, exit_code=terminal_exit_code,
                termination_reason="cancelled_on_stall", output_completeness=output_completeness,
                integrity_sha256=integrity, result_json=cessation)
            return 130
        if repository.get(job_id)["lifecycle"] == Lifecycle.CANCELLING.value:
            terminal_exit_code = 130 if (return_code is None or return_code == 0) else return_code
            repository.transition(job_id, Lifecycle.CANCELLED, exit_code=terminal_exit_code,
                termination_reason="cancelled_by_request", output_completeness=output_completeness,
                integrity_sha256=integrity, result_json=cessation)
            return 130
        # A command that exits 0 without a declared artifact fails the job. A
        # missing artifact never masks the command's own failure: that case was
        # handled above, and the child exit status stays the diagnosis.
        if return_code == 0 and descriptor.get("artifact_paths"):
            collect_artifacts(storage, repository, job_id, project_root=descriptor["cwd"],
                              declared_paths=tuple(descriptor["artifact_paths"]))
        target = Lifecycle.SUCCEEDED if return_code == 0 else Lifecycle.FAILED
        termination_reason = _child_termination_reason(return_code)
        repository.transition(job_id, target, exit_code=return_code,
            termination_reason=termination_reason,
            output_completeness=output_completeness, integrity_sha256=integrity,
            result_json=cessation)
        return 0 if return_code == 0 else 1
    except BaseException as exc:
        release_authority = False
        output_error = isinstance(exc, OutputError)
        pressure = output_error and "pressure" in str(exc)
        try:
            release_authority = _finalize_failure(
                command, descriptor, repository,
                reason=("storage_pressure" if pressure else "output_storage_failed")
                    if output_error else "supervisor_error",
                completeness=("storage_pressure" if pressure else "write_failed")
                    if output_error else "partial",
                detail={"error": type(exc).__name__, "detail": str(exc)},
                observed_descendants=observed_descendants, exec_job=exec_job,
                exec_registry_id=exec_registry_id, storage=storage)
        except Exception:
            pass
        return 1
    finally:
        if selector is not None:
            with suppress(Exception):
                selector.close()
        if command is not None:
            for stream in (command.stdout, command.stderr):
                if stream is not None:
                    with suppress(Exception):
                        stream.close()
        try:
            if release_authority:
                repository.release_leases(job_id)
        except Exception:
            pass
        if exec_job:
            # The generated Compose file holds resolved environment; a child
            # killed before its own cleanup leaves it behind.
            with suppress(OSError):
                (storage.job_dir(job_id) / exec_reaper.OVERRIDE_NAME).unlink()
            # The job has ended: remove its own container at any age (one the
            # child could not), and other ended jobs' leftovers.
            exec_reaper.sweep_quietly(repository, ended_job=job_id)
        if command is not None and release_authority:
            # Containers the command labelled as this job's own.
            from sandbox.jobs import labelled_containers
            swept = labelled_containers.remove_for_job(job_id)
            if swept["removed"] or swept["failed"]:
                with suppress(Exception):
                    repository.append_event(job_id, "job_containers_removed", swept)
        try:
            from sandbox.application.workspace_service import finalize_terminal_workspace
            if release_authority:
                finalize_terminal_workspace(
                    repository, job_id, descriptor.get("workspace_cleanup"))
        except Exception:
            # Terminal command truth is already durable. Cleanup failures are
            # recorded by the shared seam and must never rewrite that result.
            pass
        registry_path = repository.path
        repository.close()
        if release_authority:
            # The freed slot goes to the oldest queued job now, not when some
            # client next reads a status (spec 083). Never fails the job.
            try:
                from sandbox.application.context import drain_after_release
                drain_after_release(registry_path)
            except Exception:
                pass


def _drain_selector(selector: selectors.DefaultSelector, output: JobOutputStore, *, max_duration: float = 1.0) -> bool:
    """Drain remaining output from registered selector streams up to a finite duration.

    Returns True if all registered streams reached EOF, False if the drain deadline expired.
    """
    drain_deadline = time.monotonic() + max_duration
    while selector.get_map():
        remaining = drain_deadline - time.monotonic()
        if remaining <= 0:
            return False
        timeout = min(0.05, max(0.005, remaining))
        events = selector.select(timeout=timeout)
        if not events:
            if time.monotonic() >= drain_deadline:
                return False
            continue
        for key, _ in events:
            chunk = os.read(key.fileobj.fileno(), 65536)
            if chunk:
                output.append(key.data, chunk)
            else:
                selector.unregister(key.fileobj)
    return True


def _group_members(process_group_id: int) -> list[tuple[int, str]]:
    """Observe group membership without reaping its launch-owned PID anchor."""
    result = subprocess.run(
        ["ps", "-axo", "pid=,pgid=,stat="], capture_output=True, text=True,
        timeout=2, check=True,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"})
    members = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            if int(parts[1]) == process_group_id:
                members.append((int(parts[0]), parts[2]))
    return members


def _group_state(command: subprocess.Popen) -> tuple[bool, bool, list[int]]:
    """Return (leader_alive, any_group_running, active_descendants) for command's launch group."""
    members = _group_members(command.pid)
    leader_alive = False
    active_descendants = []
    for pid, state in members:
        if state.startswith("Z"):
            continue
        if pid == command.pid:
            leader_alive = True
        else:
            active_descendants.append(pid)
    return leader_alive, (leader_alive or bool(active_descendants)), active_descendants


_PROC = Path("/proc")


def _group_children(process_group_id: int, active: set[int]) -> set[int]:
    """The launch leader's descendants now in its group, read without ``ps``.

    Catches a process that joins the group and leaves it again between two
    ``ps`` runs. ``active`` is the previous answer: a member whose parent has
    exited is no longer in the leader's tree. Only live members are followed,
    and at most ``_TREE_LIMIT`` of them, so a sample stays cheap; ``ps`` still
    lists the whole group. Without ``/proc`` children lists it finds nothing.
    """
    def in_group(pid):
        with suppress(OSError, ValueError, IndexError):
            state, _, group = (_PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()[:3]
            return int(group) == process_group_id and state != "Z"
        return False

    found = {pid for pid in active if in_group(pid)}
    seen, pending = {process_group_id, *found}, [process_group_id, *found]
    while pending and len(seen) <= _TREE_LIMIT:
        for listing in _PROC.glob(f"{pending.pop()}/task/*/children"):
            with suppress(OSError, ValueError):
                for child in set(map(int, listing.read_text().split())) - seen:
                    if len(seen) > _TREE_LIMIT:
                        return found
                    seen.add(child)
                    if in_group(child):
                        found.add(child)
                        pending.append(child)
    return found


def _normal_exit_unproven(command: subprocess.Popen, job_id: str, observed_descendants: set[int],
                          streams_eof: bool) -> str | None:
    """Why a group that exited by itself cannot be proven stopped, or ``None``.

    The group is already empty. Call this before reaping the leader: its
    zombie keeps the group and session IDs from being reused. A process that
    left the group (``setsid``, job control, a double-fork daemon) still
    counts when it holds the job's output pipes, stays in the job's session,
    is a descendant the supervisor saw earlier, or (where ``/proc`` exists)
    still carries this job's ``SANDBOX_DURABLE_JOB_ID``. A reused PID refuses
    too. Not detected: a process that cleared its environment or changed user
    after leaving both the group and the session, as on the stop paths, or a
    container the job asked Docker for: container processes never carry the
    job's ID, so readable or not, they are not counted.
    """
    if not streams_eof:
        return "output_pipes_held"
    try:
        reason = _environment_unproven(job_id, command.pid)
        if reason is not None:
            return reason
        result = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,stat="], capture_output=True, text=True,
            timeout=2, check=True,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"})
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid, pgid = int(parts[0]), int(parts[1])
            if parts[2].startswith("Z"):
                continue
            if pgid == command.pid:
                return "group_member_running"
            if pid in observed_descendants:
                return "descendant_running"
            try:
                if os.getsid(pid) == command.pid:
                    return "session_member_running"
            except ProcessLookupError:
                continue
    except (OSError, subprocess.SubprocessError, ValueError):
        return "process_table_unavailable"
    return None


# Like each ``ps`` call: reading another process's environment takes its mmap
# lock, so one stuck in uninterruptible sleep must not hold up the job's end.
_ENVIRONMENT_SCAN_SECONDS = 2.0


def _environment_unproven(job_id: str, command_pid: int) -> str | None:
    """Run the environment scan with a time limit; the reason it fails, or ``None``.

    The scan runs in a daemon thread. A read still blocked at the limit is
    left behind: its sleep is killable, so it cannot keep the supervisor
    from exiting.
    """
    outcome: list = []

    def scan() -> None:
        try:
            outcome.append(_job_environment_holders(job_id, command_pid))
        except BaseException as exc:  # handed to the caller below
            outcome.append(exc)

    thread = threading.Thread(target=scan, name="job-environment-scan", daemon=True)
    thread.start()
    thread.join(_ENVIRONMENT_SCAN_SECONDS)
    if not outcome:
        return "process_environment_scan_timed_out"
    holders = outcome[0]
    if isinstance(holders, BaseException):
        raise holders
    if holders is None:
        return "process_environment_unavailable"
    return "job_environment_running" if holders else None


def _job_environment_holders(job_id: str, command_pid: int) -> list[int] | None:
    """Same-user PIDs whose environment names this job; ``None`` when unreadable.

    Every durable child starts with ``SANDBOX_DURABLE_JOB_ID`` and its
    descendants inherit it. Without ``/proc`` (macOS) nothing is scanned.

    A same-user process P whose environment cannot be read (it is
    non-dumpable, as an SSH server's per-connection process is) is skipped
    when it provably started before the command. Otherwise its parent chain
    decides (``_job_lineage``). A job descendant only ever has job processes
    as ancestors, or, once orphaned, whoever adopted it: a child subreaper
    among its ancestors or init. Those adopters are the supervisor's own
    ancestors, the supervisor and the command, the set A computed before the
    scan. So walking up from P's parent:

    - a process in A makes the scan ``None``: P may be the job's, directly
      or as an adopted orphan;
    - a process whose readable environment names the job makes P a holder;
    - a process outside A that started strictly before the command cannot
      be a job process, so P is not the job's and is skipped (a Tailscale
      SSH incubator under the root ``tailscaled``, for example);
    - any other process (outside A, started at or after the command, its
      environment unreadable or without the marker) continues the walk.

    Before that walk, P is skipped when its cgroup (v2) lies outside every
    cgroup the job can reach (``_job_cgroups``): a forked child inherits its
    parent's cgroup, and an unprivileged process can move only within what
    its user was delegated. A container's process (``docker-<id>.scope``,
    placed there by containerd, adopted by init), a system service's, or
    another login session's (a concurrent job's)
    is never the job's own fork (a renderer container's non-dumpable
    ``chrome`` runs as the owner's UID on xspeed-dev).

    A link that cannot be read, a parent that started after its child (its
    PID was reused) or a chain longer than 64 makes the scan ``None``, unless
    P itself has exited meanwhile, which skips it. The newer-parent check is
    required: without it a reused parent PID would let the walk continue up an
    unrelated chain to an old outsider and wrongly skip P. This assumes no
    supervisor ancestor adopts a job orphan as a subreaper and then clears its
    subreaper flag; nothing Sandbox runs under does that.
    """
    if not _PROC.is_dir():
        return []
    marker = ("SANDBOX_DURABLE_JOB_ID=" + job_id).encode()
    adopters = _job_adopters(command_pid)
    reachable = _job_cgroups()
    command_start: int | None = None
    holders: set[int] = set()
    # Twice, as the takeover's own scans do: a process that forks and exits
    # while one pass runs leaves a child that only a later listing shows.
    for _ in range(2):
        for directory in _PROC.iterdir():
            if not directory.name.isdigit() or int(directory.name) == os.getpid():
                continue
            try:
                if directory.stat().st_uid != os.geteuid():
                    continue
                environment = (directory / "environ").read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                try:
                    stat = _parent_and_start(directory)
                except (FileNotFoundError, ProcessLookupError):
                    continue  # it has exited since the listing
                if _defunct(directory):
                    # Its environment is gone, and some kernels refuse the read
                    # (the command's own unreaped zombie on xspeed-dev); it runs
                    # nothing, and its live children are listed themselves.
                    continue
                if reachable is not None and _outside(directory, reachable):
                    continue
                if command_start is None:
                    with suppress(OSError):  # the unreaped leader keeps its stat
                        command = _parent_and_start(_PROC / str(command_pid))
                        command_start = command[1] if command else None
                if command_start is None or stat is None:
                    return None
                if stat[1] < command_start:
                    continue
                lineage = _job_lineage(directory, stat, command_start, adopters, marker)
                if lineage is None:
                    return None
                if lineage:
                    holders.add(int(directory.name))
                continue
            if marker in environment.split(b"\0"):
                holders.add(int(directory.name))
    return sorted(holders)


_LINEAGE_DEPTH = 64


def _cgroup(directory: Path) -> str | None:
    """A process's cgroup v2 path, or ``None`` (unreadable, v1 or hybrid).

    Stricter than ``_linux_cgroup_path``: on a hybrid host the unified path
    alone does not show where a process sits, so no conclusion is drawn.
    """
    try:
        lines = (directory / "cgroup").read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if len(lines) != 1 or not lines[0].startswith("0::/"):
        return None
    return lines[0][3:]


def _job_cgroups() -> tuple[str, ...] | None:
    """Every cgroup a job descendant can be in without privilege, or ``None``.

    The supervisor's own cgroup subtree (forks inherit it, and a delegated
    subtree is where a descendant may move itself) and its user manager's
    (``systemd-run --user``, a tmux server). ``None`` turns the cgroup rule off.

    This assumes no cgroup delegated to the user lies above the supervisor's
    own other than ``user@<uid>.service``: true for SSH session scopes and
    ``systemctl --user`` units, where Sandbox runs supervisors. A supervisor
    in a child of another delegated subtree (a ``Delegate=yes`` system unit)
    would let a job move a process into a sibling this rule skips.
    """
    own = _cgroup(_PROC / str(os.getpid()))
    if own is None:
        return None
    uid = os.geteuid()
    return (own, f"/user.slice/user-{uid}.slice/user@{uid}.service")


def _outside(directory: Path, reachable: tuple[str, ...]) -> bool:
    """Whether a process provably sits in a cgroup no job descendant can reach."""
    path = _cgroup(directory)
    if path is None:
        return False
    return not any(path == root or path.startswith(root.rstrip("/") + "/") for root in reachable)


def _job_adopters(command_pid: int) -> frozenset[int] | None:
    """A: every process that can adopt an orphaned job descendant, or ``None``.

    That is the supervisor's ancestors up to init (PID 1, always included),
    the supervisor and the command. ``None`` when a link cannot be read.
    """
    adopters = {1, os.getpid(), command_pid}
    pid = os.getpid()
    for _ in range(_LINEAGE_DEPTH):
        if pid <= 1:  # 0: a parent outside this PID namespace
            return frozenset(adopters)
        try:
            stat = _parent_and_start(_PROC / str(pid))
        except OSError:
            return None
        if stat is None:
            return None
        pid = stat[0]
        adopters.add(pid)
    return None


def _job_lineage(directory: Path, stat: tuple[int, int], command_start: int,
                 adopters: frozenset[int] | None, marker: bytes) -> bool | None:
    """Walk an unreadable process's parent chain (see ``_job_environment_holders``).

    ``False``: not the job's. ``True``: an ancestor names the job. ``None``:
    it may be the job's.
    """
    if adopters is None:
        return None
    parent, child_start = stat
    for _ in range(_LINEAGE_DEPTH):
        if parent in adopters:
            return None
        link = _PROC / str(parent)
        try:
            parent_stat = _parent_and_start(link)
        except (FileNotFoundError, ProcessLookupError):
            parent_stat = None
        if parent_stat is None or parent_stat[1] > child_start:
            return False if _exited(directory) else None
        try:
            environment = (link / "environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            return False if _exited(directory) else None
        except OSError:
            pass  # unreadable: another user's, or non-dumpable
        else:
            if marker in environment.split(b"\0"):
                return True
        if parent_stat[1] < command_start:
            return False
        parent, child_start = parent_stat
    return None


def _exited(directory: Path) -> bool:
    return not (directory / "stat").exists()


def _defunct(directory: Path) -> bool:
    """Whether every thread of the process has exited (a zombie, or gone).

    A zombie leader can still have live threads, so each task is checked.
    Anything that cannot be read is not defunct.
    """
    def state(stat: Path) -> bytes | None:
        try:
            data = stat.read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            return b"X"
        except OSError:
            return None
        close = data.rfind(b")")
        fields = data[close + 2:].split() if close >= 0 else []
        return fields[0] if fields else None

    if state(directory / "stat") not in (b"Z", b"X"):
        return False
    try:
        tasks = list((directory / "task").iterdir())
    except (FileNotFoundError, ProcessLookupError):
        return True  # reaped since its stat was read
    except OSError:
        return False
    if not tasks:
        return _exited(directory)
    # Read the leader again: a thread that execs meanwhile becomes the leader.
    return (all(state(task / "stat") in (b"Z", b"X") for task in tasks)
            and state(directory / "stat") in (b"Z", b"X"))


def _parent_and_start(directory: Path) -> tuple[int, int] | None:
    """A process's parent PID and start time in clock ticks since boot.

    Fields 4 and 22 of ``/proc/<pid>/stat``, which stays readable when the
    process is non-dumpable. Raises ``FileNotFoundError`` when the process is
    gone; ``None`` when the file cannot be read or parsed.
    """
    try:
        data = (directory / "stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        raise
    except OSError:
        return None
    close = data.rfind(b")")
    fields = data[close + 2:].split()
    if close < 0 or len(fields) <= 19 or not fields[1].isdigit() or not fields[19].isdigit():
        return None
    return int(fields[1]), int(fields[19])


def _child_running(command: subprocess.Popen) -> bool:
    # poll() reaps a fast-exiting leader, allowing its PID/group ID to be
    # reused before an output failure can stop descendants. Keep the direct
    # child waitable until the pipe loop finishes instead.
    return any(pid == command.pid and not state.startswith("Z")
               for pid, state in _group_members(command.pid))


def _group_running(process_group_id: int) -> bool | None:
    """Whether the group has a live member; ``None`` when ``ps`` gave no answer."""
    try:
        return any(not state.startswith("Z") for _, state in _group_members(process_group_id))
    except (OSError, subprocess.SubprocessError):
        return None


def _stop_failed_child(command: subprocess.Popen, grace_seconds: int) -> bool:
    """Bound failure cleanup to the session created by this Popen only.

    An unreaped direct child reserves its PID even after exit; consequently
    killpg cannot target a reused group. Once reaped, only absence is safe to
    establish: do not signal a group whose ownership we can no longer prove.
    A ``ps`` that does not answer neither withholds a signal nor counts as
    proof that the group stopped.
    """
    if command.returncode is not None:
        try:
            os.killpg(command.pid, 0)
        except ProcessLookupError:
            return True
        return False
    for signal_number, seconds in ((15, grace_seconds), (9, 2)):
        if _group_running(command.pid) is False:
            command.wait(timeout=1)
            return True
        _signal_group(command.pid, signal_number)
        end = time.monotonic() + seconds
        while True:
            running = _group_running(command.pid)
            if running is False:
                command.wait(timeout=1)
                return True
            more = _UNREADABLE_STOP_SECONDS if running is None and signal_number == 9 else 0
            if time.monotonic() >= end + more:
                break
            time.sleep(0.05)
    return False


def _finalize_failure(command, descriptor, repository, *, reason, completeness, detail,
                      observed_descendants: set[int] | None = None, exec_job: bool = False,
                      exec_registry_id: str | None = None, storage: JobStorage | None = None) -> bool:
    stopped = command is None
    stop_error = None
    if command is not None:
        try:
            stopped = _stop_failed_child(command, int(descriptor.get("cancel_grace_seconds", 20)))
        except BaseException as exc:
            stop_error = type(exc).__name__
    job_id = descriptor["job_id"]
    descendants = sorted(observed_descendants) if observed_descendants is not None else []
    detail = redact_structure({**detail, "termination_reason": reason,
                               "owned_work_stopped": stopped and not exec_job, "stop_error": stop_error,
                               "owned_descendants": descendants,
                               **({"unproven": "exec_container_cessation_unverified"} if exec_job else {})})
    if not stopped:
        # Immutable evidence also fences later startup reconciliation. Merely
        # losing this supervisor must not turn uncertain cessation into proof.
        repository.append_event(job_id, "supervisor_stop_uncertain", detail)
        repository.put_heartbeat(job_id, supervisor_at=_iso(), health_evidence=detail)
        repository.set_health(job_id, Health.ORPHANED, detail)
        if repository.get(job_id)["lifecycle"] == Lifecycle.RUNNING.value:
            repository.transition(job_id, Lifecycle.CANCELLING,
                termination_reason=reason, output_completeness=completeness,
                result_json=json.dumps(detail))
        return False
    if command is not None and storage is not None:
        keep_after_failure(storage, repository, descriptor)
    try:
        repository.transition(job_id, Lifecycle.FAILED, termination_reason=reason,
            output_completeness=completeness, result_json=json.dumps(detail))
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if (command is not None and exec_registry_id is not None
                and code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}):
            exec_reaper.sweep_stopped_exec(job_id, exec_registry_id)
        raise
    return True


def _iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _child_termination_reason(return_code: int) -> str | None:
    """Classify a child kill without mistaking it for proof of an OOM event.

    POSIX shells expose SIGKILL as 128 + 9 (137), while ``Popen`` can surface
    the same event as ``-9``.  The host supervisor cannot independently prove
    whether an operator, Docker, or the kernel sent that signal, so the stable
    classification deliberately remains ``process_killed``; callers can use
    host/cgroup evidence to distinguish OOM from another kill.
    """
    if return_code == 0:
        return None
    if return_code in {-9, 137}:
        return "process_killed"
    return "exit_nonzero"


def _managed_native_job(descriptor) -> bool:
    """Do not host-Popen a managed-native durable payload."""
    runtime = descriptor.get("execution_runtime")
    if runtime not in {"host", "managed_native"}:
        raise RuntimeError("durable descriptor runtime selection is missing")
    return runtime == "managed_native"


def _run_managed_native(descriptor, repository, output: JobOutputStore) -> int:
    """Execute a managed durable payload through the adapter-owned gateway.

    This synchronous boundary is deliberate: the installed helper owns the
    bounded guest process and deadline.  The host supervisor only persists the
    already-bounded result and never interprets or host-executes project argv.
    """
    from sandbox.application.context import execute_project
    from sandbox.runtimes.base import ExecutionRequest

    if descriptor.get("artifact_paths"):
        repository.transition(
            descriptor["job_id"], Lifecycle.FAILED,
            termination_reason="adapter_native_artifacts_unavailable",
            result_json=json.dumps({"error": "managed durable artifacts require an adapter-native transport"}),
        )
        return 1
    result = execute_project({}, ExecutionRequest(
        descriptor.get("project_root") or descriptor["cwd"],
        descriptor.get("label", "default"),
        "durable_job",
        tuple(descriptor["argv"]),
        int(descriptor["deadline_seconds"]),
    ))
    stdout = result.data.get("stdout", "")
    stderr = result.data.get("stderr", "")
    output.append("stdout", stdout.encode() if isinstance(stdout, str) else bytes(stdout))
    output.append("stderr", stderr.encode() if isinstance(stderr, str) else bytes(stderr))
    output.finish("stdout")
    output.finish("stderr")
    integrity = output.complete()
    target = Lifecycle.SUCCEEDED if result.ok else Lifecycle.FAILED
    reason = redact_structure(result.data.get("reason", {}))
    if not isinstance(reason, dict):
        reason = {"code": "redaction_failed"}
    reason_code = reason.get("code") if isinstance(reason, dict) else None
    repository.transition(
        descriptor["job_id"], target, exit_code=result.exit_code,
        termination_reason=None if result.ok else (reason_code or "isolated_payload_failed"),
        output_completeness="complete", integrity_sha256=integrity,
        result_json=json.dumps({"state": result.state, "reason": reason}, sort_keys=True),
    )
    return 0 if result.ok else 1


def _signal_group(process_group_id: int, signal_number: int) -> None:
    """Signal the launch-owned group without converting an exit race to failure."""
    try:
        os.killpg(process_group_id, signal_number)
    except ProcessLookupError:
        # The deadline check and signal can race normal child completion. The
        # subsequent ``wait`` observes the actual result and finalizes it.
        pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("descriptor")
    args = parser.parse_args(argv)
    code = run_descriptor(args.descriptor)
    # The job has ended and its slot is free; a kill from here on loses only this.
    digest.run(args.descriptor)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
