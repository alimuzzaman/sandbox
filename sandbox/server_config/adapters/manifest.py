"""Deterministic v1 server-config adapter manifest."""

from __future__ import annotations

from sandbox.config.server_config import CACHE_AUTHORITY, PLUGIN_RULES_AUTHORITY

from .base import AdapterDescriptor, AdapterRegistry


NGINX_DESCRIPTOR = AdapterDescriptor(
    server_type="nginx",
    adapter_id="wordpress-cache/nginx/1",
    authority_versions=(CACHE_AUTHORITY, PLUGIN_RULES_AUTHORITY),
    renderer_revision="wordpress-cache-v1/nginx/1",
    active_image_families=("nginx",),
    web_service="nginx",
    mount_layout="server-config-mount-v1/nginx",
    readiness_contract="target-origin-effective-generation/v1",
)


_DESCRIPTORS = (
    NGINX_DESCRIPTOR,
    AdapterDescriptor(
        server_type="litespeed",
        adapter_id="wordpress-cache/openlitespeed/1",
        authority_versions=("wordpress-cache-v1",),
        renderer_revision="wordpress-cache-v1/openlitespeed/1",
        active_image_families=("litespeedtech/openlitespeed",),
        web_service="wp",
        mount_layout="server-config-mount-v1/openlitespeed-capability-gated",
        readiness_contract="target-origin-effective-vhost/v1",
    ),
)


def default_adapter_registry() -> AdapterRegistry:
    return AdapterRegistry(_DESCRIPTORS)
