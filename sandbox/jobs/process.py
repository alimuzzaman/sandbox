"""Portable process identity and scoped process-group signaling."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

# How long to look for proof that a group Darwin refuses to signal has ended.
GROUP_END_PROOF_SECONDS = 2.0


@dataclass(frozen=True)
class ProcessIdentity:
    host_boot_id: str
    pid: int
    start_identity: str
    nonce_hash: str
    process_group_id: int | None = None


def _darwin_boot_id() -> str | None:
    """Observe the current kernel boot session without a host-name fallback."""
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=2, check=False,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"},
        )
        if result.returncode != 0 or not isinstance(result.stdout, bytes) or len(result.stdout) > 64:
            return None
        value = result.stdout.decode("ascii").strip().lower()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) is None:
        return None
    return value


def _boot_id(proc_root: Path) -> str | None:
    path = proc_root / "sys/kernel/random/boot_id"
    try:
        return path.read_text().strip()
    except OSError:
        if platform.system() == "Darwin":
            # Never reinterpret an old hostname-bound record as this boot.
            # Missing native proof leaves process ownership unverified.
            return _darwin_boot_id()
        return None


def is_boot_session_identity(value: object) -> bool:
    """Legacy host names cannot prove a boot boundary or process loss."""
    return isinstance(value, str) and re.fullmatch(
        r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) is not None


def process_absence_proven(pid: int) -> bool:
    """Separate a missing PID from unavailable/denied identity observation."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def boot_changed(process: dict, *, proc_root: Path = Path("/proc")) -> bool:
    """Whether this host proves it restarted since ``process`` was recorded.

    No process outlives its kernel, so this alone proves that all of them are
    gone. An unreadable or legacy identity on either side proves nothing.
    """
    recorded, current = process.get("host_boot_id"), _boot_id(proc_root)
    return (is_boot_session_identity(recorded) and is_boot_session_identity(current)
            and recorded != current)


def _group_absence_proven(process_group_id: int) -> bool:
    """Whether the kernel reports no process, not even a zombie, in the group."""
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def recorded_work_ceased(process: dict, descendants: list, *,
                         proc_root: Path = Path("/proc")) -> dict | None:
    """Proof that nothing recorded for a job still runs; ``None`` when unproven.

    Either the host restarted since, or on the same boot the child's process
    group is empty and the supervisor, the child and every recorded descendant
    are absent. A reused PID or group ID counts as running, and missing or
    denied evidence is never absence. No signal is sent.
    """
    boot = _boot_id(proc_root)
    if boot_changed(process, proc_root=proc_root):
        return {"boot_id": boot, "boot_changed": True}
    group = process.get("child_pgid")
    pids = [*descendants, process.get("child_pid"), process.get("supervisor_pid")]
    if (not is_boot_session_identity(boot) or boot != process.get("host_boot_id")
            or type(group) is not int or group <= 1
            or any(type(pid) is not int or pid <= 1 for pid in pids)
            or not _group_absence_proven(group)
            or not all(process_absence_proven(pid) for pid in pids)):
        return None
    return {"boot_id": boot, "pgid": group, "recorded_pids": sorted(set(pids)),
            "group_absent": True, "recorded_pids_absent": True}


def _linux_start_identity(pid: int, proc_root: Path) -> str | None:
    try:
        text = (proc_root / str(pid) / "stat").read_text()
    except OSError:
        return None
    close = text.rfind(")")
    if close < 0:
        return None
    fields = text[close + 2:].split()
    return fields[19] if len(fields) > 19 else None


def _portable_start_identity(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
            text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value or None


def capture_process_identity(pid: int, *, nonce: str = "", proc_root: Path = Path("/proc"),
                             process_group_id: int | None = None) -> ProcessIdentity | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    start = _linux_start_identity(pid, proc_root)
    if start is None:
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        start = _portable_start_identity(pid)
    if start is None:
        return None
    boot_id = _boot_id(proc_root)
    if boot_id is None:
        return None
    return ProcessIdentity(
        boot_id, pid, start,
        hashlib.sha256(nonce.encode()).hexdigest(),
        process_group_id=process_group_id,
    )


def verify_process_identity(expected: ProcessIdentity,
                            observed: ProcessIdentity | None) -> bool:
    return bool(observed and expected.host_boot_id == observed.host_boot_id
                and expected.pid == observed.pid
                and expected.start_identity == observed.start_identity
                and expected.nonce_hash == observed.nonce_hash)


def verify_owned_process_identity(expected: ProcessIdentity) -> bool:
    """Confirm that a durable child identity still owns its recorded process group."""
    if expected.process_group_id is None or expected.process_group_id <= 0:
        return False
    observed = capture_process_identity(
        expected.pid, nonce="", process_group_id=expected.process_group_id,
    )
    # Nonce material is intentionally not recoverable. Carry the durable hash into the
    # observed identity after PID/start/boot collection so verification remains exact.
    if observed is not None:
        observed = ProcessIdentity(
            observed.host_boot_id, observed.pid, observed.start_identity,
            expected.nonce_hash, observed.process_group_id,
        )
    return verify_process_identity(expected, observed)


def group_members(process_group_id: int) -> list[tuple[int, str]]:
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


def signal_process_group(process_group_id: int, signal_number: int) -> bool:
    """Signal a group the caller owns; ``False`` when it had already ended.

    Darwin refuses with ``EPERM``, not ``ESRCH``, while an unreaped zombie
    still pins an ended group. That is an exit race only when ``ps`` shows no
    live member; otherwise the refusal stands. The signal is never sent twice.
    """
    try:
        os.killpg(process_group_id, signal_number)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        if platform.system() != "Darwin":
            raise
        deadline = time.monotonic() + GROUP_END_PROOF_SECONDS
        while True:
            # A ``ps`` that does not answer proves nothing: ask again.
            with suppress(OSError, subprocess.SubprocessError):
                if all(state.startswith("Z") for _, state in group_members(process_group_id)):
                    return False
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def signal_owned_process_group(expected: ProcessIdentity, signal_number: int) -> bool:
    if not verify_owned_process_identity(expected):
        return False
    return signal_process_group(expected.process_group_id, signal_number)
