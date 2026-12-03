"""Normalize WordPress backend selection without conflating job runtime policy."""

from __future__ import annotations

from collections.abc import Mapping
import copy


_KEYS = {"mode", "adapter", "php", "database", "webServer", "resources", "egress"}
_MODES = {"compose": "compose", "incumbent-native": "incumbent_native",
          "managed-native": "managed_native", "owned-native": "owned_native"}
_INTERNAL_MODES = frozenset(_MODES.values())


def raw_wordpress_runtime_layer(document):
    if not isinstance(document, Mapping):
        raise ValueError("project configuration must be an object")
    value = document.get("wordpressRuntime", {})
    if value is None: value = {}
    if not isinstance(value, Mapping):
        raise ValueError("wordpressRuntime must be an object")
    return copy.deepcopy(dict(value))


def _validate(layer, label):
    if not isinstance(layer, Mapping):
        raise ValueError(f"wordpress runtime {label} must be an object")
    unknown = set(layer) - _KEYS
    if unknown:
        raise ValueError(f"wordpressRuntime has unknown keys: {sorted(unknown)}")
    result = copy.deepcopy(dict(layer))
    if "mode" in result and result["mode"] not in _MODES:
        raise ValueError("wordpressRuntime mode must be compose, incumbent-native, "
                         "managed-native, or owned-native")
    for key in ("adapter", "php", "database", "webServer"):
        if key in result and (not isinstance(result[key], str) or not result[key]
                              or any(ord(char) < 32 or ord(char) == 127 for char in result[key])):
            raise ValueError(f"wordpressRuntime {key} is invalid")
    if "resources" in result and not isinstance(result["resources"], Mapping):
        raise ValueError("wordpressRuntime resources must be an object")
    if "egress" in result and not isinstance(result["egress"], list):
        raise ValueError("wordpressRuntime egress must be a list")
    return result


def _persisted(value):
    """The mode an existing instance was created with, or None for a new one."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("persisted wordpress runtime must be an object")
    mode = value.get("mode")
    if mode not in _INTERNAL_MODES:
        raise ValueError("persisted wordpress runtime mode is invalid")
    adapter = value.get("adapter") or ("compose" if mode == "compose" else None)
    if not isinstance(adapter, str) or not adapter:
        raise ValueError("persisted wordpress runtime adapter is invalid")
    return {"mode": mode, "adapter": adapter}


def normalize_wordpress_runtime(result):
    """Select one WordPress backend from the configuration layers.

    Layers, strongest first:

    - ``machine_override``: the project's gitignored override file, an explicit
      per-site, per-machine choice;
    - ``project``: the committed project file. Only an explicit ``compose`` is
      a selection here (the per-site Docker fallback); a native request there
      still needs a machine-local opt-in;
    - ``persisted``: the mode an existing instance was created with. It only
      outranks the machine default, so changing the default never converts an
      existing instance;
    - ``machine_default``: ``defaults.wordpressRuntime`` in the machine's
      ``sandbox.local.yml``, written by an explicit install;
    - Compose.
    """
    raw = result.get("_wordpress_runtime_raw", {})
    if not isinstance(raw, Mapping):
        raise ValueError("wordpress runtime provenance must be an object")
    project = _validate(raw.get("project", {}), "project requirement")
    machine = _validate(raw.get("machine_override", {}), "machine override")
    machine_default = _validate(raw.get("machine_default", {}), "machine default")
    persisted = _persisted(raw.get("persisted"))
    selected = {**machine_default, **project, **machine}
    requested = selected.get("mode", "compose")
    requested_mode = _MODES[requested]
    machine_mode = machine.get("mode")
    project_mode = project.get("mode")
    default_mode = machine_default.get("mode")
    adapter = selected.get("adapter")
    reason = "selected"
    if machine_mode is not None:
        mode, source, explicit = _MODES[machine_mode], "machine_override", True
    elif project_mode == "compose" and default_mode is not None:
        mode, source, explicit = "compose", "project_requirement", True
    elif project_mode not in (None, "compose") and (
            default_mode is None or _MODES[project_mode] != _MODES[default_mode]
            or (project.get("adapter") and project.get("adapter") != machine_default.get("adapter"))):
        mode, source, explicit = "compose", "project_requirement", False
        reason = "explicit_selection_required"
    elif persisted is not None and default_mode is not None:
        mode, source, explicit = persisted["mode"], "persisted", True
        adapter = persisted["adapter"]
    elif default_mode is not None:
        mode, source, explicit = _MODES[default_mode], "machine_default", True
        adapter = machine_default.get("adapter") or adapter
    else:
        mode = "compose"
        source = "machine_override" if machine else "default"
        explicit = bool(machine)
    if mode == "compose":
        adapter = "compose"
    elif not adapter:
        raise ValueError("native wordpressRuntime requires adapter")
    return {
        "mode": mode, "adapter": adapter, "source": source, "explicit": explicit,
        "requestedMode": requested_mode, "reason": reason,
        "php": selected.get("php"), "database": selected.get("database"),
        "webServer": selected.get("webServer"),
        "resources": copy.deepcopy(selected.get("resources", {})),
        "egress": copy.deepcopy(selected.get("egress", [])),
        "projectRequirements": project,
    }
