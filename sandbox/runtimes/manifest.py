"""Truthful runtime mode declarations; only evidence-backed modes are adoptable."""

from __future__ import annotations

import shutil

RUNTIME_DECLARATIONS = (
    {"adapter_id": "compose", "modes": ("compose",),
     "platforms": ("linux", "darwin", "windows"), "isolation": "compose",
     "support_tier": "adoptable", "evidence_id": "existing-compose-live-suite",
     "adoptable": True},
    {"adapter_id": "ubuntu-nspawn", "modes": ("managed_native",),
     "platforms": ("ubuntu-24.04",), "isolation": "managed_container",
     "capabilities": ("outbound_credential_mediation",),
     "support_tier": "implemented_unproven", "evidence_id": None,
     "adoptable": False},
    {"adapter_id": "herd", "modes": ("incumbent_native",),
     "platforms": ("linux", "darwin"), "isolation": "trusted_shared_host",
     "support_tier": "implemented_unproven", "evidence_id": None,
     "adoptable": False},
    {"adapter_id": "valet", "modes": ("incumbent_native",),
     "platforms": ("darwin",), "isolation": "trusted_shared_host",
     "support_tier": "implemented_unproven", "evidence_id": None,
     "adoptable": False},
    # Sandbox's own RexEnv instance: a dedicated Unix user, systemd slice and
    # network namespace on the host (docs/research/rexenv-runtime.md). Not a
    # container boundary; workspaces in it share one user and database root.
    # Evidence: tests/live_rexenv_acceptance.py, durable job d333f849 on
    # xspeed-dev, 2026-12-09 (17 passed, 3 co-tenant/no-Docker checks skipped).
    {"adapter_id": "rexenv", "modes": ("owned_native",),
     "platforms": ("linux",), "isolation": "dedicated_host_user",
     "support_tier": "adoptable", "evidence_id": "rexenv-live-suite-2026-12-09-d333f849",
     "adoptable": True},
    {"adapter_id": "declared-posix", "modes": ("incumbent_native",),
     "platforms": ("linux", "darwin"), "isolation": "trusted_shared_host",
     "support_tier": "conditional", "evidence_id": None,
     "adoptable": False},
)

DETECT_ONLY_RUNTIME_DECLARATIONS = (
    {"adapter_id": "local", "platforms": ("linux", "darwin", "windows"), "executable": None},
    {"adapter_id": "xampp", "platforms": ("linux", "darwin", "windows"), "executable": None},
    {"adapter_id": "laragon", "platforms": ("windows",), "executable": None},
    {"adapter_id": "wamp", "platforms": ("windows",), "executable": None},
)


def detect_only_runtime_declarations(platform, *, which=shutil.which):
    """Report public executable/platform signals without reading product state."""
    return tuple({**declaration, "mode": "detect_only", "isolation": "unknown",
                  "adoptable": False, "available": platform in declaration["platforms"],
                  "reason": "detection_only_no_private_state_access"}
                 for declaration in DETECT_ONLY_RUNTIME_DECLARATIONS)
