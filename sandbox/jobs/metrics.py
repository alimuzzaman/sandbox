"""Portable best-effort process metrics for job health observation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path


def sample(pid: int, *, proc_root: Path = Path("/proc"), disk_path: str | Path = ".") -> dict:
    result = {"timestamp": time.time(), "pid": pid, "cpu_seconds": None,
              "rss_bytes": None, "io_read_bytes": None, "io_write_bytes": None,
              "state": None, "process_count": None, "disk_free_bytes": None,
              "movement_digest": None, "capabilities": []}
    stat = proc_root / str(pid) / "stat"
    status = proc_root / str(pid) / "status"
    io = proc_root / str(pid) / "io"
    try:
        values = stat.read_text().split()
        ticks = os.sysconf("SC_CLK_TCK")
        result["cpu_seconds"] = (int(values[13]) + int(values[14])) / ticks
        result["state"] = values[2]
        result["capabilities"].append("proc_stat")
    except (OSError, ValueError, IndexError):
        pass
    try:
        for line in status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                result["rss_bytes"] = int(line.split()[1]) * 1024
                result["capabilities"].append("proc_rss")
                break
    except (OSError, ValueError, IndexError):
        pass
    try:
        pairs = dict(line.split(":", 1) for line in io.read_text().splitlines())
        result["io_read_bytes"] = int(pairs.get("read_bytes", 0).strip())
        result["io_write_bytes"] = int(pairs.get("write_bytes", 0).strip())
        result["capabilities"].append("proc_io")
    except (OSError, ValueError):
        pass
    if result["rss_bytes"] is None or result["state"] is None:
        try:
            ps = subprocess.run(["ps", "-o", "rss=,state=", "-p", str(pid)], text=True,
                                capture_output=True, timeout=2, check=False)
            fields = ps.stdout.split()
            if ps.returncode == 0 and len(fields) >= 2:
                result["rss_bytes"] = int(fields[0]) * 1024
                result["state"] = fields[1]
                result["capabilities"].append("portable_ps")
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        result["process_count"] = len([entry for entry in proc_root.iterdir() if entry.name.isdigit()])
        result["capabilities"].append("process_count")
    except OSError:
        pass
    try:
        result["disk_free_bytes"] = shutil.disk_usage(disk_path).free
        result["capabilities"].append("disk_free")
    except OSError:
        pass
    movement = {key: result[key] for key in ("cpu_seconds", "rss_bytes", "io_read_bytes", "io_write_bytes", "state")}
    result["movement_digest"] = hashlib.sha256(json.dumps(movement, sort_keys=True).encode()).hexdigest()
    return result


def append(storage, repository, job_id: str, value: dict) -> dict:
    path = storage.job_dir(job_id) / "metrics.jsonl"
    encoded = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with path.open("ab") as handle:
        os.chmod(path, 0o600); handle.write(encoded); handle.flush(); os.fsync(handle.fileno())
    lines = path.read_bytes().splitlines()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    repository.upsert_metrics_index(job_id, samples=len(lines), first_at=str(json.loads(lines[0])["timestamp"]),
        last_at=str(value["timestamp"]), sha256=digest, complete=False)
    return value


def read(storage, job_id: str, *, limit: int = 500) -> list[dict]:
    path = storage.job_dir(job_id) / "metrics.jsonl"
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return []
    samples = [json.loads(line) for line in content.splitlines()[-limit:]]
    if any(not isinstance(value, dict) for value in samples):
        raise ValueError("invalid process metric sample")
    return samples


UNAVAILABLE = {
    "pending": "This job has no process samples yet. Retry while it runs.",
    "missing": "No process metrics were recorded or retained for this job.",
    "expired": "This job's process metrics were removed by cleanup.",
    "unreadable": "This job's retained process metrics could not be read.",
}


def unavailable(job_id: str, reason: str) -> dict:
    return {"ok": False, "job_id": job_id, "code": "metrics_unavailable",
            "status": "unavailable", "reason": reason, "error": UNAVAILABLE[reason],
            "retryable": reason == "pending", "samples": []}


def job_not_found(job_id: str) -> dict:
    return {"ok": False, "job_id": job_id, "code": "job_not_found", "status": "not_found",
            "error": "No job with that ID was found.", "retryable": False, "samples": []}
