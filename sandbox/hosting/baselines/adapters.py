"""Shared CLI/MCP request validation and explicit unavailable-runtime refusal.

No public factory constructs an owner context or effect service until the
installed listener, storage, writer-fence and acceptance contracts are complete.
"""
from __future__ import annotations

from . import BaselineError
from .models import validate_request_id, validate_snapshot_name, validate_stack_name
from sandbox.hosting.endpoints.models import EndpointRefusal, Selection

BASELINE_ACTIONS = ("snapshot", "reset", "baseline-status")


class BaselineAdapter:
    def request(self, action: str, *, here: bool = False, remote: str | None = None,
                name: str, request_id: str, snapshot: str | None = None, confirm: bool = False) -> dict:
        selection = None
        try:
            selection = Selection.from_options(here=here, remote=remote)
            if action not in BASELINE_ACTIONS or type(confirm) is not bool:
                raise BaselineError("baseline_request_invalid", "invalid baseline operation")
            validate_stack_name(name)
            validate_request_id(request_id)
            if action != "baseline-status":
                validate_snapshot_name(snapshot)
            elif snapshot is not None:
                raise BaselineError("baseline_request_invalid", "inspection does not select a snapshot")
            if action == "reset" and not confirm:
                raise BaselineError("baseline_request_invalid", "reset requires explicit confirmation")
        except (BaselineError, EndpointRefusal) as exc:
            return {"schema_version": 1, "ok": False, "code": exc.code,
                    "error": str(exc), "action": action, "state": "refused",
                    "fenced": True, "ingress": "unknown", "current_generation": None}
        endpoint = ({"kind": "local", "state": "unresolved"} if selection.endpoint == "local"
                    else {"kind": "remote", "id": selection.remote})
        return {"schema_version": 1, "ok": False,
                "code": "host_local_unavailable" if selection.endpoint == "local" else "baseline_unsupported",
                "error": "hosted baseline runtime composition and acceptance are unavailable",
                "action": action, "state": "refused", "endpoint": endpoint,
                "remote": selection.remote, "name": name, "request_id": request_id,
                "fenced": True, "ingress": "unknown", "current_generation": None}


def baseline_adapter_factory() -> BaselineAdapter:
    """The only public composition today is an inert adapter, never a grant."""
    return BaselineAdapter()
