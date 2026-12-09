"""Explicit manifest for common project configuration providers."""

from __future__ import annotations

from collections.abc import Mapping

from .delivery import delivery_config_provider
from .domains import normalize_domain_policy
from .instance_lifecycle import normalize_instance_lifecycle
from .job_scheduler import JobSchedulerConfigError, machine_job_scheduler_provider
from .local_runtime import machine_local_runtime
from .object_cache import normalize_object_cache
from .hosting_images import (
    HostingImageConfigError,
    machine_image_policy_provider,
    project_image_intent_provider,
)
from .host_guards import HostGuardConfigError, machine_forbidden_roots, machine_guard_check
from .public_domain import PublicDomainConfigError, machine_public_base_domain
from .php_extensions import normalize_php_extensions
from .runtime import normalize_runtime_policy
from .secrets import normalize_secret_config
from .server_config import (
    ServerConfigPolicyError, machine_cache_status_header, machine_enabled_authorities,
)
from .storage_monitor import StorageMonitorConfigError, normalize_storage_monitor
from .wordpress_runtime import normalize_wordpress_runtime


COMMON_CONFIG_PROVIDERS = (
    ("runtime", lambda result: normalize_runtime_policy(result.get("runtime")),
     "sandbox.config.runtime", 10),
    ("instanceLifecycle", lambda result: normalize_instance_lifecycle(
        result.get("instanceLifecycle")),
     "sandbox.config.instance_lifecycle", 15),
    ("domains", normalize_domain_policy, "sandbox.config.domains", 20),
    ("wordpressRuntime", normalize_wordpress_runtime,
     "sandbox.config.wordpress_runtime", 30),
    ("phpExtensions", lambda result: normalize_php_extensions(result.get("phpExtensions")),
     "sandbox.config.php_extensions", 35),
    ("secrets", normalize_secret_config, "sandbox.config.secrets", 40),
    ("hostingImages", project_image_intent_provider,
     "sandbox.config.hosting_images", 50),
    ("delivery", delivery_config_provider, "sandbox.config.delivery", 55),
    ("objectCache", lambda result: normalize_object_cache(result.get("objectCache")),
     "sandbox.config.object_cache", 60),
)


def _machine_storage_monitor(result: Mapping) -> dict:
    """Extract the raw nested machine block before normalizing it."""
    resources = result.get("resources")
    if resources is None:
        if "resources" in result:
            raise StorageMonitorConfigError(
                "machine resources configuration must be an object",
                "invalid_schedule_field",
            )
        raw = None
    elif not isinstance(resources, Mapping):
        raise StorageMonitorConfigError(
            "machine resources configuration must be an object",
            "invalid_schedule_field",
        )
    else:
        raw = resources.get("monitor")
    return normalize_storage_monitor(raw)


def _machine_secret_organizer(config):
    # Imported here: the secrets package must not load with every config read.
    from sandbox.secrets.organizer import machine_secret_organizer
    return machine_secret_organizer(config)


# Machine configuration has a different raw shape from project descriptors:
# the provider reads ``resources.monitor`` and apply_machine_config writes the
# normalized value back into that same nested block.  Keep this sibling tuple
# explicit rather than making project-scoped consumers aware of machine state.
MACHINE_CONFIG_PROVIDERS = (
    ("resources.monitor", _machine_storage_monitor,
     "sandbox.config.storage_monitor", 10),
    ("hosting.images.policies", machine_image_policy_provider,
     "sandbox.config.hosting_images", 20),
    ("jobs.scheduler", machine_job_scheduler_provider,
     "sandbox.config.job_scheduler", 30),
    ("controller.local_runtime", machine_local_runtime,
     "sandbox.config.local_runtime", 40),
    ("server_config.cache_status_header", machine_cache_status_header,
     "sandbox.config.server_config", 50),
    ("server_config.authorities", machine_enabled_authorities,
     "sandbox.config.server_config", 60),
    ("hosting.native.forbidden_roots", machine_forbidden_roots,
     "sandbox.config.host_guards", 70),
    ("hosting.site_baseline.guard_check", machine_guard_check,
     "sandbox.config.host_guards", 80),
    ("secret_organizer", _machine_secret_organizer,
     "sandbox.secrets.organizer", 90),
    ("hosting.public_base_domain", machine_public_base_domain,
     "sandbox.config.public_domain", 100),
)


def apply_common_config(result: dict) -> dict:
    if type(result) is not dict:
        raise ValueError("project configuration must be a built-in object")
    resolved = dict(result)
    for key, provider, _owner, _order in sorted(COMMON_CONFIG_PROVIDERS, key=lambda item: item[3]):
        # PHP extensions remain additive. Instance lifecycle is different: its
        # default must be materialized into every newly resolved descriptor so
        # normal ensure/apply is the explicit adoption point. Persisted legacy
        # registry rows are not rewritten merely by loading the catalog.
        if key in {"phpExtensions", "delivery", "objectCache"} and key not in resolved:
            continue
        if key == "hostingImages":
            raw_images = resolved.get("_hosting_images_raw")
            if raw_images is None:
                # No explicit primary-layer carrier means this value came from
                # a non-authoritative/global layer.  It must not survive as
                # project intent.
                resolved.pop(key, None)
                continue
            if (type(raw_images) is dict
                    and raw_images.get("declared") is False):
                # Override files, labels, and global defaults cannot introduce
                # or inherit project image intent when the primary file omits it.
                resolved.pop(key, None)
                continue
        if key in {"phpExtensions", "instanceLifecycle"} and resolved.get(key) is None and key in resolved:
            raise ValueError(f"{key} must be an object when declared")
        resolved[key] = provider(resolved)
    resolved.pop("_domains_raw", None)
    resolved.pop("_persisted_hostname", None)
    resolved.pop("_wordpress_runtime_raw", None)
    resolved.pop("_secrets_raw", None)
    resolved.pop("_hosting_images_raw", None)
    return resolved


def apply_machine_config(result: dict) -> dict:
    """Apply registered machine providers without mutating the raw mapping."""
    if type(result) is not dict:
        raise ValueError("machine configuration must be a built-in object")
    resolved = dict(result)
    for key, provider, _owner, _order in sorted(
        MACHINE_CONFIG_PROVIDERS, key=lambda item: item[3]
    ):
        if key == "resources.monitor":
            monitor = provider(resolved)
            resources = resolved.get("resources")
            resources = {} if resources is None else dict(resources)
            resources["monitor"] = monitor
            resolved["resources"] = resources
        elif key == "hosting.images.policies":
            # Optional means inert: do not materialize a new hosting block on
            # machines that have not opted in to immutable OCI verification.
            hosting = resolved.get("hosting")
            if hosting is None:
                continue
            if type(hosting) is not dict:
                raise HostingImageConfigError("input_invalid", "policy")
            if "images" not in hosting:
                continue
            policies = provider(resolved)
            hosting = dict(hosting)
            images = dict(hosting["images"])
            images["policies"] = policies
            hosting["images"] = images
            resolved["hosting"] = hosting
        elif key == "jobs.scheduler":
            # Inert when absent, like hosting images: the scheduler applies its
            # built-in defaults without a materialized block.
            if "jobs" not in resolved:
                continue
            try:
                policy = provider(resolved)
            except JobSchedulerConfigError:
                # The scheduler is the only consumer and refuses admission
                # with the code itself; a jobs typo must not also refuse
                # unrelated machine consumers such as the storage monitor.
                continue
            jobs = dict(resolved["jobs"])
            jobs["scheduler"] = policy.as_mapping()
            resolved["jobs"] = jobs
        elif key == "controller.local_runtime":
            # Optional means inert: only a machine that declared a controller
            # block gets the normalized mode written back (spec 082).
            if "controller" not in resolved:
                continue
            mode = provider(resolved)
            controller = dict(resolved["controller"] or {})
            controller["local_runtime"] = mode
            resolved["controller"] = controller
        elif key == "server_config.cache_status_header":
            if "server_config" not in resolved:
                continue
            try:
                header = provider(resolved)
            except ServerConfigPolicyError:
                # Server config commands report this without blocking other consumers.
                continue
            resolved["server_config"] = {**resolved["server_config"], "cache_status_header": header}
        elif key == "server_config.authorities":
            block = resolved.get("server_config")
            if not isinstance(block, dict) or "authorities" not in block:
                continue
            try:
                granted = provider(resolved)
            except ServerConfigPolicyError:
                continue
            resolved["server_config"] = {**block, "authorities": sorted(granted)}
        elif key in {"hosting.native.forbidden_roots", "hosting.site_baseline.guard_check"}:
            # Inert when absent. The hosting code reads these from the host's own
            # sandbox.local.yml and refuses on an invalid value; a typo here must
            # not stop unrelated machine consumers such as the storage monitor.
            section, field = key.split(".")[1:]
            hosting = resolved.get("hosting")
            block = hosting.get(section) if isinstance(hosting, dict) else None
            if not isinstance(block, dict) or block.get(field) is None:
                continue
            try:
                value = provider(resolved)
            except HostGuardConfigError:
                continue
            resolved["hosting"] = {**hosting, section: {**block, field: list(value)}}
        elif key == "hosting.public_base_domain":
            # Inert when absent; deploy and preview read the local file and refuse.
            hosting = resolved.get("hosting")
            if not isinstance(hosting, dict) or hosting.get("public_base_domain") is None:
                continue
            try:
                resolved["hosting"] = {**hosting, "public_base_domain": provider(resolved)}
            except PublicDomainConfigError:
                continue
        elif key == "secret_organizer":
            # Inert when absent. `sb secrets organize` and `migrate` read the
            # local file themselves and refuse on an invalid block.
            if resolved.get(key) is None:
                continue
            from sandbox.secrets.organizer import SecretOrganizerConfigError
            try:
                resolved[key] = provider(resolved)
            except SecretOrganizerConfigError:
                continue
        else:
            resolved[key] = provider(resolved)
    return resolved
