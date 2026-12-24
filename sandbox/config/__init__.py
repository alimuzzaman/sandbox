"""Project descriptor and kind-specific schema ownership."""

from importlib import import_module

_EXPORTS = {"SchemaRegistry": "registry", "discover_project_kind": "descriptors",
            "resolve_project_config": "facade"}
__all__ = sorted(_EXPORTS)


def __getattr__(name: str):
    # Loaded when asked for: a job read needs one small module of this package,
    # and these three load every schema and runtime.
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = globals()[name] = getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
    return value
