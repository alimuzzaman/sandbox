"""Declared hosted endpoint operations; availability still requires preflight."""
from __future__ import annotations

from dataclasses import dataclass

from .models import EndpointRefusal, Selection


@dataclass(frozen=True)
class EndpointDeclaration:
    kind: str
    operations: frozenset[str]


_OWNER_OPERATIONS = frozenset({
    "stack-up", "stack-list", "host-status", "stack-ttl", "host-exec",
    "host-login-url", "stack-snapshot", "stack-reset", "stack-baseline-status",
    "stack-down", "stack-reap",
})

ENDPOINT_MANIFEST = (
    EndpointDeclaration("local", _OWNER_OPERATIONS),
    EndpointDeclaration("remote", _OWNER_OPERATIONS),
)


def require_operation(selection: Selection, operation: str) -> None:
    for declaration in ENDPOINT_MANIFEST:
        if declaration.kind == selection.endpoint and operation in declaration.operations:
            return
    raise EndpointRefusal("host_endpoint_invalid", "operation is unavailable for this endpoint")
