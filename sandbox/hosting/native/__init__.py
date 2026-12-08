"""Native hosting: ``sb host`` targets that run without a container engine.

See docs/research/rexenv-runtime.md section 7. A native target names RexEnv sites
Sandbox owns, loopback upstreams someone else runs, and the login gate as
``sandbox-login@<target>.service``. This package holds the record, the unit and
the probe/exec/heal/destroy operations; wiring into ``sb host`` comes later.
"""
from sandbox.hosting.native.models import (
    KIND_LOGIN_GATE, KIND_REXENV_SITE, KIND_UPSTREAM, RECORD_SCHEMA, NativeHostingError,
    NativeRouteSpec, NativeServiceSpec, NativeTargetRecord, login_port_for, login_unit_name,
)
from sandbox.hosting.native.login_unit import LoginUnitController, render_environment, render_unit
from sandbox.hosting.native.services import (
    destroy_native_target, exec_native_service, heal_native_target, probe_native_target,
)

__all__ = [
    "KIND_LOGIN_GATE", "KIND_REXENV_SITE", "KIND_UPSTREAM", "RECORD_SCHEMA",
    "LoginUnitController", "NativeHostingError", "NativeRouteSpec", "NativeServiceSpec",
    "NativeTargetRecord", "destroy_native_target", "exec_native_service", "heal_native_target",
    "login_port_for", "login_unit_name", "probe_native_target", "render_environment", "render_unit",
]
