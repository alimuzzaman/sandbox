"""Read `docker compose ps --format json`, whatever form this Compose version prints."""
from __future__ import annotations

import json


def compose_ps_rows(stdout: object) -> tuple[list[dict], bool]:
    """Service rows of `compose ps --format json`, and whether all of it was readable.

    Compose prints one JSON array or one object per line, by version. Empty
    output is readable and lists nothing. One-off `compose run` containers are
    left out: they are not the instance's services.
    """
    raw = stdout.strip() if isinstance(stdout, str) else ""
    if not raw:
        return [], True
    readable = True
    try:
        decoded = json.loads(raw)
        items = decoded if isinstance(decoded, list) else [decoded]
    except ValueError:
        items = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                decoded = json.loads(line)
            except ValueError:
                readable = False
                continue
            items.extend(decoded if isinstance(decoded, list) else [decoded])
    rows = []
    for item in items:
        if not (isinstance(item, dict) and isinstance(item.get("Service"), str) and item["Service"]
                and isinstance(item.get("State"), str) and item["State"]):
            readable = False
        elif "com.docker.compose.oneoff=True" not in str(item.get("Labels") or ""):
            rows.append(item)
    return rows, readable
