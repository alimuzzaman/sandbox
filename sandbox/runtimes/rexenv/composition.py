"""What composition gives the RexEnv backend: a binding store and a site resolver.

docs/research/rexenv-runtime.md section 5: the binding lives in Sandbox's own
instance registry record, next to ``wordpress_runtime``, which marks the
instance as RexEnv for every later command (``sb wp``, snapshot, the Compose
guard). The resolver turns an operation request into a ``RexEnvSite`` from the
project descriptor. Registry and descriptor access are injected, so this module
reads no state file itself.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import os
from pathlib import Path
import sys
from typing import Any

from ..base import OperationRequest
from .adapter import RexEnvRefusal, RexEnvSite, require_supported, unsupported
from .binding import _PHP_RE, canonical_url

RUNTIME_RECORD = {"mode": "owned_native", "adapter": "rexenv"}
DEFAULT_PHP = "8.3"
_SCALARS = (str, int, float, bool, type(None))


def is_rexenv_record(entry: object) -> bool:
    runtime = entry.get("wordpress_runtime") if isinstance(entry, Mapping) else None
    return isinstance(runtime, Mapping) and runtime.get("mode") == "owned_native" \
        and runtime.get("adapter", "rexenv") == "rexenv"


class RegistryBindingStore:
    """Keeps each binding in its instance's registry record.

    The record must exist before the first save: the resolver reserves it for a
    new instance. Saving ``None`` (after a confirmed delete) removes the record,
    because the instance no longer exists anywhere.
    """

    def __init__(self, *, find_instance: Callable[[str], Mapping | None],
                 put: Callable[..., Any], remove: Callable[..., Any]) -> None:
        self._find = find_instance
        self._put = put
        self._remove = remove

    def load(self, instance: str) -> Mapping | None:
        entry = self._find(instance)
        binding = entry.get("rexenv") if isinstance(entry, Mapping) else None
        return dict(binding) if isinstance(binding, Mapping) else None

    def save(self, instance: str, binding: Mapping | None) -> None:
        entry = self._find(instance)
        if not isinstance(entry, Mapping) or not entry.get("root"):
            raise RexEnvRefusal("binding_owner_missing",
                                f"instance '{instance}' has no single registry record")
        if not is_rexenv_record(entry):
            raise RexEnvRefusal("binding_owner_mismatch",
                                f"instance '{instance}' is not a RexEnv instance")
        root, label = entry["root"], entry.get("label", "default")
        if binding is None:
            self._remove(root, label=label)
            return
        settled = binding.get("site_id") is not None \
            and binding.get("pending_operation_id") is None
        fields: dict[str, Any] = {"rexenv": dict(binding),
                                  "wordpress_runtime": dict(RUNTIME_RECORD),
                                  "status": "ready" if settled else "pending"}
        if settled:
            fields["url"] = binding.get("canonical_url")
        self._put(root, label=label, **fields)


def _object_cache(value: object) -> str | None:
    if value in (None, "", False):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        names = [str(item) for item in value]
        return None if not names else names[0] if len(names) == 1 else ",".join(names)
    return str(value)


def site_plugins(descriptor: Mapping, root: str) -> tuple[dict[str, str], tuple[str, ...],
                                                         tuple[str, ...]]:
    """Linked plugins, the ones to activate, and the ones RexEnv does not install.

    Only local paths are linked. An active WordPress.org or zip plugin is
    refused (the site would differ from what the project declares); an
    inactive one is reported as not installed. On-demand catalog entries are a
    Compose feature and are left out.
    """
    resolved = descriptor.get("plugins_resolved")
    if resolved is None:
        if descriptor.get("plugins"):
            raise RexEnvRefusal("invalid_descriptor", "the project descriptor has no "
                                "resolved plugin list")
        resolved = {}
    if not isinstance(resolved, Mapping):
        raise RexEnvRefusal("invalid_descriptor", "resolved plugins must be a mapping")
    plugins: dict[str, str] = {}
    activate: list[str] = []
    skipped: list[str] = []
    for slug, item in sorted(resolved.items()):
        if not isinstance(item, Mapping) or item.get("on_demand"):
            continue
        source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
        kind, value = source.get("kind"), source.get("value")
        if kind == "path" and isinstance(value, str) and value:
            path = Path(value).expanduser()
            plugins[str(slug)] = str(path if path.is_absolute() else (Path(root) / path).resolve())
            if item.get("active"):
                activate.append(str(slug))
        elif item.get("active"):
            raise unsupported("wordpress.plugin-source",
                              f"plugin {slug} comes from {kind or 'an unknown source'}; "
                              "RexEnv links local plugin paths only")
        else:
            skipped.append(str(slug))
    return plugins, tuple(activate), tuple(skipped)


def site_constants(descriptor: Mapping) -> dict[str, Any]:
    constants = descriptor.get("constants") or {}
    if not isinstance(constants, Mapping):
        raise RexEnvRefusal("invalid_constant", "constants must be a mapping")
    for name, value in constants.items():
        if not isinstance(value, _SCALARS):
            # The value may be a secret: name the constant only.
            raise RexEnvRefusal("invalid_constant", f"constant {name} must be text, a number, "
                                "a boolean or null on RexEnv")
    return dict(constants)


class SiteResolver:
    """Resolve an operation request to the ``RexEnvSite`` it acts on.

    An existing record keeps its instance name and canonical URL. Only
    ``ensure`` may reserve a new record, under the same name lock Compose
    allocation uses, so two creates never pick one name.
    """

    def __init__(self, *, load_descriptor: Callable[..., Mapping],
                 registry_get: Callable[..., Mapping | None],
                 put: Callable[..., Any],
                 load_binding: Callable[[str], Mapping | None],
                 taken_names: Callable[[], set],
                 derive_name: Callable[..., str],
                 wp_dir: Callable[[str], Any],
                 name_lock: Callable[[], Any] = contextlib.nullcontext,
                 notice: Callable[[str], None] | None = None) -> None:
        self._load_descriptor = load_descriptor
        self._registry_get = registry_get
        self._put = put
        self._load_binding = load_binding
        self._taken_names = taken_names
        self._derive_name = derive_name
        self._wp_dir = wp_dir
        self._name_lock = name_lock
        self._notice = notice or (lambda text: print(text, file=sys.stderr))

    def _descriptor(self, request: OperationRequest) -> Mapping:
        config_file = request.arguments.get("config_file")
        if config_file is None:
            return self._load_descriptor(request.project_root, label=request.label)
        return self._load_descriptor(request.project_root, label=request.label,
                                     config_file=config_file)

    def _instance(self, request: OperationRequest, root: str) -> str:
        entry = self._registry_get(root, label=request.label)
        if isinstance(entry, Mapping) and entry.get("instance"):
            if not is_rexenv_record(entry):
                raise RexEnvRefusal("runtime_mode_change", f"instance '{entry['instance']}' "
                                    "runs on Docker Compose; export it, create a RexEnv "
                                    "instance under a new label, then import")
            return str(entry["instance"])
        if request.operation != "ensure":
            raise RexEnvRefusal("instance_missing", "this project has no RexEnv instance; "
                                "create one with ./sb ensure --runtime rexenv")
        with self._name_lock():
            entry = self._registry_get(root, label=request.label)
            if isinstance(entry, Mapping) and entry.get("instance"):
                return self._instance(request, root)
            name = self._derive_name(root, set(self._taken_names()), label=request.label)
            self._put(root, label=request.label, instance=name, status="pending",
                      wordpress_runtime=dict(RUNTIME_RECORD))
        return name

    def _docroot(self, instance: str, binding: Mapping) -> str:
        """RexEnv's own docroot once bound; Sandbox's path only before create."""
        return str(binding.get("docroot") or os.fspath(self._wp_dir(instance)))

    def _recorded_site(self, request: OperationRequest) -> RexEnvSite:
        """The site an existing record names, without reading the project.

        Status, start, stop, exec and destroy act on what was created, so a
        changed or deleted project never strands an instance.
        """
        entry = self._registry_get(request.project_root, label=request.label)
        if not isinstance(entry, Mapping) or not entry.get("instance"):
            raise RexEnvRefusal("instance_missing", "this project has no RexEnv instance; "
                                "create one with ./sb ensure --runtime rexenv")
        if not is_rexenv_record(entry):
            raise RexEnvRefusal("runtime_mode_change", f"instance '{entry['instance']}' "
                                "is not a RexEnv instance")
        instance = str(entry["instance"])
        binding = self._load_binding(instance) or {}
        return RexEnvSite(
            instance=instance,
            wp_dir=self._docroot(instance, binding),
            php_version=str(binding.get("php_version") or DEFAULT_PHP),
            canonical_url=str(binding.get("canonical_url") or canonical_url(instance)),
            server=str(binding.get("server") or "nginx"),
        )

    def __call__(self, request: OperationRequest) -> RexEnvSite:
        if request.operation not in {"ensure", "apply"}:
            return self._recorded_site(request)
        descriptor = self._descriptor(request)
        root = str(descriptor.get("root") or request.project_root)
        plugins, activate, skipped = site_plugins(descriptor, root)
        constants = site_constants(descriptor)
        php = str(request.arguments.get("php") or descriptor.get("phpVersion") or DEFAULT_PHP)
        if not _PHP_RE.fullmatch(php):
            raise unsupported("wordpress.php", f"PHP {php} is not available in RexEnv "
                              "(7.4 or 8.0 to 8.5)")
        features = dict(
            server=str(descriptor.get("server") or "nginx"),
            plugins=plugins, activate=activate, constants=constants,
            xdebug=bool(descriptor.get("xdebug")),
            multisite=bool(descriptor.get("multisite")),
            object_cache=_object_cache(descriptor.get("objectCache")
                                       or descriptor.get("object_cache")),
        )
        if request.operation == "ensure":
            # Refuse what RexEnv cannot run before a new record is reserved.
            require_supported(RexEnvSite(instance="check", wp_dir=os.sep + "check",
                                         php_version=php,
                                         canonical_url=canonical_url("check"), **features))
        instance = self._instance(request, root)
        binding = self._load_binding(instance) or {}
        if skipped:
            self._notice(f"RexEnv does not install WordPress.org or zip plugins; "
                         f"not installed: {', '.join(skipped)}")
        return RexEnvSite(
            instance=instance,
            wp_dir=self._docroot(instance, binding),
            php_version=php,
            canonical_url=str(binding.get("canonical_url") or canonical_url(instance)),
            **features,
        )
