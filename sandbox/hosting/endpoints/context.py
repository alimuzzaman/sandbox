"""Bounded owner-context frames for the authenticated endpoint transport."""
from __future__ import annotations

import json
from pathlib import Path

from sandbox.config.hosting_local import machine_local_hosting_provider

from .models import EndpointRefusal, OwnerLocal

CONTEXT_CAPABILITY = "hosting_owner_context_v1"


def owner_frame(owner: OwnerLocal) -> dict:
    return {"schema_version": 1, "capability": CONTEXT_CAPABILITY,
            "machine_identity": owner.machine_identity, "uid": owner.uid,
            "home": str(owner.home), "revision": owner.revision,
            "policy": owner.policy.as_mapping()}


def _closed(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate owner context field")
        result[key] = value
    return result


def parse_owner_frame(raw: str, *, revision: str) -> OwnerLocal:
    """Only authenticated transport output enters here, never caller paths."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 8192:
        raise EndpointRefusal("host_endpoint_invalid", "owner context frame is oversized or missing")
    try:
        value = json.loads(raw, object_pairs_hook=_closed)
        if (type(value) is not dict
                or set(value) != {"schema_version", "capability", "machine_identity", "uid",
                                  "home", "revision", "policy"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["capability"] != CONTEXT_CAPABILITY
                or not isinstance(value["home"], str)
                or value["home"] != str(Path(value["home"]))):
            raise ValueError
        policy = machine_local_hosting_provider({"hosting": {"local": value["policy"]}})
        if policy is None:
            raise ValueError
        owner = OwnerLocal(value["machine_identity"], value["uid"], Path(value["home"]),
                           value["revision"], policy)
    except (ValueError, TypeError):
        raise EndpointRefusal("host_endpoint_invalid", "owner context frame is invalid") from None
    if owner.revision != revision:
        raise EndpointRefusal("host_endpoint_revision_mismatch", "installed owner context revision differs")
    return owner


# The source root is derived from the registered installed sb path, not from
# public command input. The remote interpreter imports its own installed code.
OWNER_FRAME_PROGRAM = "\n".join((
    "import json, pathlib, sys",
    "root = pathlib.Path(sys.argv[1]).resolve(strict=True)",
    "sys.path.insert(0, str(root))",
    "from sandbox.hosting.endpoints.local import owner_local",
    "from sandbox.hosting.endpoints.context import owner_frame",
    "print(json.dumps(owner_frame(owner_local()), sort_keys=True))",
))
