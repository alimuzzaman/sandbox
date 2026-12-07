"""The nonsecret machine projection shared by hosting and its control service."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat


def project_machine_id(raw: str) -> str:
    """Preserve the authenticated host protocol's machine-id-v1 projection."""
    if not isinstance(raw, str):
        raise ValueError("stable machine identity is unavailable")
    value = raw.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("stable machine identity is unavailable")
    return hashlib.sha256(
        b"sandbox-host-machine-id-v1\0" + value.encode("ascii"),
    ).hexdigest()[:24]


def machine_identity() -> str:
    """Read only the bounded, root-owned Linux identity file, never a credential."""
    descriptor = -1
    try:
        descriptor = os.open(Path("/etc/machine-id"), os.O_RDONLY | os.O_NOFOLLOW)
        observed = os.fstat(descriptor)
        if (not stat.S_ISREG(observed.st_mode) or observed.st_uid != 0
                or stat.S_IMODE(observed.st_mode) & 0o022 or observed.st_size > 64):
            raise ValueError("stable machine identity is unavailable")
        raw = os.read(descriptor, 65)
        if len(raw) > 64:
            raise ValueError("stable machine identity is unavailable")
        return project_machine_id(raw.decode("ascii"))
    except (OSError, UnicodeError):
        raise ValueError("stable machine identity is unavailable") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
