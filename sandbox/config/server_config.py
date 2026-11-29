"""Machine policy for instance server configuration fragments."""

from __future__ import annotations

from collections.abc import Mapping
import re


_CACHE_STATUS_HEADER = re.compile(r"x-[a-z0-9][a-z0-9-]{0,53}-cache", re.IGNORECASE | re.ASCII)


class ServerConfigPolicyError(ValueError):
    """Invalid operator policy for server configuration fragments."""


def normalize_cache_status_header(header: object) -> str | None:
    if header is None:
        return None
    if not isinstance(header, str) or not _CACHE_STATUS_HEADER.fullmatch(header):
        raise ServerConfigPolicyError("server_config.cache_status_header must be an X-<name>-Cache header")
    return header.lower()


def machine_cache_status_header(config: Mapping | None) -> str | None:
    block = (config or {}).get("server_config", {})
    if not isinstance(block, Mapping):
        raise ServerConfigPolicyError("server_config must be an object")
    return normalize_cache_status_header(block.get("cache_status_header"))
