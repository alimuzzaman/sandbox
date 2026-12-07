"""Object-cache service sidecars for WordPress stacks (``objectCache``)."""

from __future__ import annotations

from collections.abc import Mapping


OBJECT_CACHE_SERVICES = ("redis", "memcached")


class ObjectCacheConfigError(ValueError):
    """Invalid ``objectCache`` project configuration."""


def normalize_object_cache(value: object) -> tuple[str, ...]:
    """Return the enabled services, in a fixed order.

    ``{"redis": true, "memcached": false}`` enables Redis only. Unknown
    services and non-boolean values are refused, so a typo fails the apply
    that introduced it instead of starting nothing.
    """
    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise ObjectCacheConfigError("objectCache must be an object such as {\"redis\": true}")
    unknown = sorted(str(key) for key in value if key not in OBJECT_CACHE_SERVICES)
    if unknown:
        raise ObjectCacheConfigError(
            "objectCache supports only " + ", ".join(OBJECT_CACHE_SERVICES)
            + "; unknown: " + ", ".join(unknown)
        )
    for key, enabled in value.items():
        if not isinstance(enabled, bool):
            raise ObjectCacheConfigError(f"objectCache.{key} must be true or false")
    return tuple(name for name in OBJECT_CACHE_SERVICES if value.get(name) is True)
