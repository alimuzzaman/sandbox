"""Owned filesystem layout and atomic persistence helpers for durable jobs."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import stat
from pathlib import Path
from typing import Any

from .models import validate_job_id


class StoragePressureError(RuntimeError):
    """Free disk is below the reserve that job storage keeps."""

    error_code = "job_storage_low"
    retryable = False


class JobStorage:
    def __init__(self, runtime_dir: str | Path, *, free_disk_reserve: int = 2_147_483_648):
        self.root = Path(runtime_dir).expanduser().resolve() / "jobs"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass
        self.free_disk_reserve = int(free_disk_reserve)

    @classmethod
    def open_existing(cls, runtime_dir: str | Path, *, free_disk_reserve: int = 2_147_483_648):
        """Open an already-owned ledger layout without creating/chmodding it."""
        root = Path(runtime_dir).expanduser().resolve() / 'jobs'
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError('existing job storage is not private owner state')
        value = cls.__new__(cls)
        value.root = root
        value.free_disk_reserve = int(free_disk_reserve)
        return value

    def job_dir(self, job_id: str, *, create: bool = False) -> Path:
        path = self.root / validate_job_id(job_id)
        if create:
            self.require_capacity(0)
            path.mkdir(mode=0o700, parents=False, exist_ok=False)
        return path

    def require_capacity(self, incoming_bytes: int) -> None:
        free = shutil.disk_usage(self.root).free
        if free - max(0, incoming_bytes) < self.free_disk_reserve:
            raise StoragePressureError(
                f"job storage free-disk reserve would be crossed: {free // 1_048_576} MB free, "
                f"{self.free_disk_reserve // 1_048_576} MB reserved. Free some disk space "
                "(`sb resources plan` shows what can go), then retry")

    def is_under_pressure(self) -> bool:
        return shutil.disk_usage(self.root).free < self.free_disk_reserve

    @staticmethod
    def safe_relative(value: str | Path) -> Path:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("job storage path must be relative and contained")
        return path

    def write_json_atomic(self, job_id: str, relative: str | Path,
                          value: Any, *, mode: int = 0o600) -> Path:
        directory = self.job_dir(job_id)
        target = directory / self.safe_relative(relative)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self.require_capacity(len(payload))
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return target
