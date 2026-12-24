from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # Only named in annotations; importing it loads every runtime and config module.
    from sandbox.runtimes.base import OperationRequest


_UNATTRIBUTED_WORKSPACE_STATUSES = frozenset({
    "unresolved", "conflict", "incomplete", "invalid", "indeterminate",
})


def resolve_project_identity(
    project_dir: str | Path,
    *,
    label: str | None = None,
    remote: str | None = None,
) -> dict:
    """Resolve the canonical kind-neutral project identity for all transports.

    CLI and MCP composition roots call this wrapper instead of reproducing
    project-root hashing or plugin-slug inference.  The normalized descriptor
    remains the source of truth; registry metadata is additive and never
    changes the identity for a given root/label.
    """
    import sandbox_core as sc
    from sandbox.config.facade import project_identity

    descriptor = sc.load_project_config(str(Path(project_dir).expanduser().resolve()), label=label)
    identity = project_identity(descriptor, label=label, remote=remote)
    try:
        records = sc.registry_list_for_root(identity["canonical_root"])
    except Exception:
        records = []
    selected = None
    selected_label = identity["label"]
    if label is not None:
        selected = next((record for record in records if record.get("label") == label), None)
    elif records:
        if len(records) == 1:
            selected = records[0]
        else:
            selected = next((record for record in records if record.get("is_default")), None)
            if selected is not None:
                selected_label = selected.get("label", selected_label)
    if selected:
        identity = {
            **identity,
            "label": selected_label,
            "instance": selected.get("instance"),
            "status": selected.get("status"),
            "adapter": selected.get("adapter") or identity["adapter"],
            "capabilities": tuple(selected.get("capabilities") or identity["capabilities"]),
        }
    return identity


@dataclass(frozen=True)
class ApplicationDependencies:
    """Concrete dependencies are assembled at transport composition roots."""

    registry: Any
    process: Any
    http: Any
    ports: Any
    paths: Any
    proxy: Any
    clock: Any | None = None


class ProjectRootNotAllowedError(ValueError):
    """Policy refused the project context; its path is intentionally omitted."""


def validate_project_root(project_dir: str | Path) -> Path:
    """Validate an existing or prospective context without loading configuration."""
    import sandbox_core as sc
    root = Path(project_dir).expanduser().resolve()
    if not sc._is_allowed(root):
        raise ProjectRootNotAllowedError("project root is not allowed")
    return root


def load_project_descriptor(project_dir: str | Path) -> dict:
    """Load one normalized project descriptor behind the composition seam."""
    import sandbox_core as sc
    root = validate_project_root(project_dir)
    return sc.load_project_config(str(root))


def runtime_neutral_dependencies(
    *, registry: Any, allowed_roots, proxy: Any, process: Any | None = None,
    http: Any | None = None, ports: Any | None = None, paths: Any | None = None,
    clock: Any | None = None,
) -> ApplicationDependencies:
    """Build generic mechanisms; callers retain runtime-specific proxy policy."""
    from sandbox.services import (
        AllowedRootPathPolicy, BoundedProcessRunner, SocketPortAllocator,
        UrlHttpProbe,
    )

    return ApplicationDependencies(
        registry=registry,
        process=process or BoundedProcessRunner(),
        http=http or UrlHttpProbe(),
        ports=ports or SocketPortAllocator(),
        paths=paths or AllowedRootPathPolicy(allowed_roots),
        proxy=proxy,
        clock=clock,
    )


def server_config_dependencies(
    *, registry: Any, server_config_root: str | Path,
    project_identity_resolver, clock=None, repository_factory=None,
    adapters=None,
):
    """Compose server-config mechanisms from explicit local dependencies.

    Construction performs no registry, repository, runtime, or environment
    reads.  The feature package therefore remains independent of the legacy
    compatibility facade and all host/remote activation authorities.
    """
    from sandbox.server_config.context import ServerConfigDependencies, SystemClock
    from sandbox.server_config.adapters.manifest import default_adapter_registry
    from sandbox.server_config.repository import ServerConfigRepository

    root = Path(server_config_root)
    if repository_factory is None:
        def repository_factory(incarnation):
            return ServerConfigRepository(root, incarnation)
    return ServerConfigDependencies(
        registry=registry,
        server_config_root=root,
        project_identity_resolver=project_identity_resolver,
        repository_factory=repository_factory,
        adapters=adapters or default_adapter_registry(),
        clock=clock or SystemClock(),
    )


def get_server_config_service(cfg: Any = None, instance_name: str | None = None, **overrides) -> Any:
    """Compose ServerConfigService for an instance without exposing OCI or host authority."""
    import sandbox_core as sc
    from sandbox.config.server_config import machine_cache_status_header, machine_enabled_authorities
    from sandbox.server_config.context import SystemClock, project_instance_context
    from sandbox.server_config.gateway import LocalDockerServerConfigGateway
    from sandbox.server_config.models import ServerType
    from sandbox.server_config.repository import ServerConfigRepository
    from sandbox.server_config.service import ServerConfigService
    from sandbox.server_config.adapters.nginx import NginxAdapter
    from sandbox.server_config.adapters.openlitespeed import OpenLiteSpeedAdapter

    if overrides.get("service") is not None:
        return overrides["service"]

    record = None
    if instance_name:
        record = sc.registry_find_instance(instance_name)
    else:
        root = sc.find_project_root()
        if root:
            record = sc.registry_get(root)
    if not record:
        return None

    incarnation = record.get("instance_incarnation_id")
    if not incarnation:
        return None

    raw_server = record.get("server") or "nginx"
    try:
        server_type = ServerType(raw_server)
    except (TypeError, ValueError):
        return None

    server_config_root = overrides.get("server_config_root") or (sc.sandbox_base() / "runtime" / "server-config")
    clock = overrides.get("clock") or SystemClock()
    repo = overrides.get("repository") or ServerConfigRepository(server_config_root, incarnation)

    context = project_instance_context(
        record=record,
        project_identity=record.get("identity") or f"project:{record.get('instance')}",
        server_config_root=server_config_root,
    )

    gateway = overrides.get("gateway")
    if gateway is None:
        gateway = LocalDockerServerConfigGateway(
            instance_name=str(record.get("instance")),
            server_type=server_type,
            incarnation_id=incarnation,
            server_config_root=server_config_root,
        )

    adapter_types = {ServerType.NGINX: NginxAdapter, ServerType.LITESPEED: OpenLiteSpeedAdapter}
    if server_type not in adapter_types:
        return None
    adapter = overrides.get("adapter") or adapter_types[server_type](
        gateway=gateway, cache_status_header=machine_cache_status_header(cfg),
        enabled_authorities=machine_enabled_authorities(cfg),
    )

    return ServerConfigService(
        repository=repo,
        adapter=adapter,
        clock=clock,
        instance_authority=context.authority,
    )


def domain_service(cfg, **overrides):
    """Compose scoped naming policy without importing a compatibility facade."""
    import platform as host_platform
    import stat
    from pathlib import Path
    import sandbox_core as sc

    from sandbox.application.domain_service import DomainService
    from sandbox.application.instance_service import persist_hostname_intent
    from sandbox.network.adapters.resolved import ResolvedAdapter
    from sandbox.network.authority import DnsmasqAuthority
    from sandbox.network.detection import ResolverDetector
    from sandbox.network.manifest import built_in_resolver_registry
    from sandbox.network.repository import DomainRepository
    from sandbox.network.verification import DomainVerifier
    from sandbox.services import (
        BoundedProcessRunner, SocketDnsEndpointAllocator, UrlHttpProbe,
    )

    config_loader = overrides.pop("config_loader", sc.load_project_config)

    network_root = sc.sandbox_base() / "runtime" / "network"
    state_path = network_root / "resolver-state.json"
    process = overrides.pop("process", BoundedProcessRunner())
    http = overrides.pop("http", UrlHttpProbe())
    platform = overrides.pop(
        "platform", "darwin" if host_platform.system() == "Darwin" else "linux",
    )
    observer = overrides.pop(
        "observer", ResolverDetector(process=process, platform=platform).observe,
    )
    repository_helper = Path(__file__).resolve().parents[2] / "tools" / "resolver-helper.sh"
    installed_helper = "/usr/local/libexec/sandbox-resolver-helper"
    implementations = {}
    if platform == "linux":
        implementations["systemd-resolved"] = ResolvedAdapter(
            process=process, helper=installed_helper,
            repository_helper=str(repository_helper), network_root=network_root,
        )
    dnsmasq_path = Path("/usr/sbin/dnsmasq")
    dnsmasq = None
    try:
        details = dnsmasq_path.lstat()
        if (stat.S_ISREG(details.st_mode) and details.st_uid == 0
                and details.st_nlink == 1 and not details.st_mode & 0o022):
            dnsmasq = str(dnsmasq_path)
    except OSError:
        pass
    authority = overrides.pop("authority", None)
    if authority is None and dnsmasq:
        authority = DnsmasqAuthority(
            network_root / "authority", process=process, binary=dnsmasq,
        )

    ingress = overrides.pop("ingress", None)
    if ingress is None:
        try:
            ingress = ingress_service(cfg, process=process, http=http)
        except Exception:
            ingress = None

    def compatibility_offer(root, label):
        """Build the status offer from the same effective ingress selection B uses.

        The old compatibility address was a useful apply fallback, but using it
        for status silently converted a disabled/failed selection into an
        auto-detected route.  A missing or unavailable selection now produces
        an empty offer; the diagnostic layer reports that capability gap
        without probing a guessed endpoint.
        """
        record = sc.registry_get(root, label=label) or {}
        port = record.get("wordpress_port") or record.get("http_port")
        fallback = record.get("url") or (
            f"http://localhost:{port}" if port else "http://localhost"
        )
        offer = {
            "accepted_addresses": (),
            "fallback_url": fallback,
            "capabilities": {"wildcard": True, "tls": True},
        }
        if ingress is not None:
            try:
                loaded = config_loader(root, label=label)
                domains = loaded.get("domains") if isinstance(loaded, Mapping) else None
                if not isinstance(domains, Mapping):
                    return offer
                # ``load_project_config`` returns this normalized policy.  Keep
                # the effective pin and provenance together, including the
                # explicit ``disabled`` value; never derive a new pin by
                # re-detecting the host when either is malformed.
                pin = domains.get("ingress")
                pin_source = domains.get("ingressSource")
                if pin_source is None:
                    pin_source = "default"
                if pin_source not in {"default", "project", "machine_override"}:
                    return offer
                if pin is not None:
                    if not isinstance(pin, str):
                        return offer
                    if pin != "disabled" and (
                        not pin or len(pin) > 63 or not pin[0].islower()
                        or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-"
                               for char in pin)
                    ):
                        return offer
                    if pin_source == "default":
                        return offer
                elif pin_source != "default":
                    return offer
                selection = ingress.select(
                    required_protocols=("http",),
                    pin=pin,
                    pin_source=pin_source,
                )
                if pin == "disabled":
                    return offer
                addresses = tuple(selection.accepted_addresses or ())
                if selection.adapter_id and addresses:
                    offer["accepted_addresses"] = addresses
                    offer["probe"] = {
                        "address": addresses[0], "port": 80, "protocol": "http",
                    }
            except Exception:
                # Selection failure is itself diagnostic evidence; retaining
                # the old compatibility address here would be an implicit
                # auto-detection path.
                pass
        return offer

    verifier_impl = DomainVerifier(process=process, http=http, platform=platform)
    verifier = overrides.pop("verifier", verifier_impl.verify)
    diagnostic_verifier = overrides.pop("diagnostic_verifier", verifier_impl.diagnose)

    def interactive_consent(owner_id):
        answer = input(
            "Allow Sandbox to install its fixed resolver helper and add a scoped "
            f"local DNS route through {owner_id}? [y/N] ",
        ).strip().lower()
        return answer in {"y", "yes"}

    return DomainService(
        config_loader=config_loader,
        project_registry=overrides.pop("project_registry", sc),
        adapters=overrides.pop(
            "adapters",
            built_in_resolver_registry(implementations),
        ),
        repository=overrides.pop("repository", DomainRepository(state_path)),
        process=process,
        http=http,
        endpoints=overrides.pop("endpoints", SocketDnsEndpointAllocator()),
        observer=observer,
        ingress_offer=overrides.pop("ingress_offer", compatibility_offer),
        clock=overrides.pop("clock", None),
        authority=authority,
        verifier=verifier,
        consent_decider=overrides.pop("consent_decider", interactive_consent),
        platform=platform,
        identity_persister=overrides.pop(
            "identity_persister",
            lambda root, label, hostname, source: persist_hostname_intent(
                sc, root, label, hostname, source,
            ),
        ),
        binding_observer=overrides.pop(
            "binding_observer",
            lambda binding, adapter: adapter.observe(binding)
            if hasattr(adapter, "observe") else None,
        ),
        authority_observer=overrides.pop(
            "authority_observer",
            authority.status if authority is not None else None,
        ),
        diagnostic_verifier=diagnostic_verifier,
        **overrides,
    )


def ingress_service(cfg, **overrides):
    """Compose listener truth, owned state, consent, and transaction services."""
    import platform as host_platform
    import sandbox_core as sc
    from sandbox.application.ingress_service import IngressService
    from sandbox.ingress.adapters.caddy import CaddyAdapter
    from sandbox.ingress.detection import IngressDetector
    from sandbox.ingress.listeners import ListenerObserver, SocketBindProbe
    from sandbox.ingress.manifest import built_in_ingress_registry
    from sandbox.ingress.repository import IngressRepository
    from sandbox.ingress.transaction import IngressTransactionRunner
    from sandbox.ingress.verification import IngressVerifier
    from sandbox.services import BoundedProcessRunner, UrlHttpProbe

    platform = overrides.pop(
        "platform", "darwin" if host_platform.system() == "Darwin" else "linux",
    )
    process = overrides.pop("process", BoundedProcessRunner())
    http = overrides.pop("http", UrlHttpProbe())
    network_root = sc.sandbox_base() / "runtime" / "network"
    observer = overrides.pop(
        "listener_observer", ListenerObserver(platform=platform, process=process),
    )
    detector = overrides.pop(
        "detector", IngressDetector(listener_observer=observer, platform=platform),
    )
    implementations = {}
    if platform == "linux":
        implementations["system-caddy"] = CaddyAdapter(
            helper=overrides.pop(
                "ingress_helper", "/usr/local/libexec/sandbox-ingress-helper",
            ),
            process=process, network_root=network_root,
        )
    registry = overrides.pop("registry", built_in_ingress_registry(implementations))
    repository = overrides.pop(
        "repository", IngressRepository(network_root / "ingress-state.json"),
    )
    verifier = overrides.pop("verifier", IngressVerifier(
        http=http, baseline_urls=lambda plan: tuple(plan.get("_baseline_urls", ())),
    ))
    transaction_runner = overrides.pop(
        "transaction_runner",
        IngressTransactionRunner(
            baseline_probe=verifier.baseline, route_probe=verifier.route,
        ),
    )

    def interactive_consent(identity):
        answer = input(
            f"Allow Sandbox to add an attributable route to {identity}? [y/N] ",
        ).strip().lower()
        return answer in {"y", "yes"}

    bind_address = overrides.pop("bind_address", "127.0.0.77")

    def sandbox_owns(endpoint) -> bool:
        """True when Sandbox's own proxy already serves this endpoint.

        Docker publishes the proxy's ports, so the listening process belongs to
        the container runtime and looks foreign to listener evidence alone. Ask
        the default provider whether the endpoint is its own before calling it a
        conflict (037 US1 scenario 3).
        """
        from sandbox.core._domains import proxy_endpoint_owned

        try:
            return proxy_endpoint_owned(endpoint.address, endpoint.port)
        except Exception:
            return False

    health_context = overrides.pop("caddy_health_context", None)

    def caddy_health():
        from sandbox.core._domains import sandbox_caddy_health

        if isinstance(health_context, Mapping) and not health_context.get("ok"):
            return {"ok": False, "state": "degraded", "mutated": False,
                    "reason": {"code": "project_route_context_unavailable",
                               "message": "The project route context is unavailable."},
                    "routes": (), "scope": "project"}
        domains = (health_context.get("domains")
                   if isinstance(health_context, Mapping) else None)
        return sandbox_caddy_health(cfg or {}, domains=domains)

    return IngressService(
        detector=detector, registry=registry, repository=repository,
        transaction_runner=transaction_runner,
        bind_address=bind_address,
        bind_probe=overrides.pop("bind_probe", SocketBindProbe()),
        consent_decider=overrides.pop("consent_decider", interactive_consent),
        sandbox_owner=overrides.pop("sandbox_owner", sandbox_owns),
        caddy_health=overrides.pop("caddy_health", caddy_health),
        clock=overrides.pop("clock", None), platform=platform, **overrides,
    )


def clean_url_service(cfg, **overrides):
    """Compose the A→B→A ingress/DNS handshake without transport globals."""
    from sandbox.application.clean_url_service import CleanUrlService
    return CleanUrlService(
        ingress=overrides.pop("ingress", ingress_service(cfg)),
        domains=overrides.pop("domains", domain_service(cfg)),
        **overrides,
    )


_NATIVE_HELPER_PREFLIGHT_PROBES = (
    ("cgroup_delegation", "cgroup-delegation"),
    ("private_network", "private-network"),
    ("nftables", "nftables"),
    ("seccomp", "seccomp"),
)


def _native_helper_preflight_results(process, helper):
    import json

    failed = {gate: False for gate, _probe in _NATIVE_HELPER_PREFLIGHT_PROBES}
    try:
        result = process.run(("sudo", "-n", helper, "preflight-probes"), timeout=20)
        if (type(result.returncode) is not int or
                not isinstance(result.stdout, str)):
            return failed
        observed = json.loads(result.stdout or "")
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return failed
    if (not isinstance(observed, dict) or
            set(observed) != {"schema", "ok", "state", "probes"} or
            observed.get("schema") != "sandbox.native-helper-preflight/v1" or
            type(observed.get("ok")) is not bool or
            not isinstance(observed.get("state"), str) or
            observed["state"] not in {"ready", "blocked"} or
            not isinstance(observed.get("probes"), list) or
            len(observed["probes"]) != len(_NATIVE_HELPER_PREFLIGHT_PROBES)):
        return failed
    allowed_states = {
        "ready", "failed", "timeout", "collision", "helper_unavailable",
    }
    values = {}
    for item, (gate, expected_probe) in zip(
            observed["probes"], _NATIVE_HELPER_PREFLIGHT_PROBES):
        if (not isinstance(item, dict) or set(item) != {"ok", "probe", "state"} or
                type(item.get("ok")) is not bool or
                item.get("probe") != expected_probe or
                not isinstance(item.get("state"), str) or
                item["state"] not in allowed_states or
                item["ok"] != (item["state"] == "ready")):
            return failed
        values[gate] = item["ok"]
    aggregate = all(values.values())
    if (observed["ok"] != aggregate or
            observed["state"] != ("ready" if aggregate else "blocked") or
            result.returncode != (0 if aggregate else 69)):
        return failed
    return values


def _native_helper_effective_probe(process, helper, gate, cache=None):
    if gate not in dict(_NATIVE_HELPER_PREFLIGHT_PROBES):
        return None
    if cache is None:
        cache = _native_helper_preflight_results(process, helper)
    elif not cache:
        cache.update(_native_helper_preflight_results(process, helper))
    return cache[gate]


def native_isolation_preflight(cfg, **overrides):
    """Compose read-only effective managed-native prerequisite probes."""
    from pathlib import Path
    import shutil

    from sandbox.isolation.preflight import IsolationPreflight
    from sandbox.services import BoundedProcessRunner
    process = overrides.pop("process", BoundedProcessRunner())
    helper = overrides.pop("helper", "/usr/local/libexec/sandbox-native-helper")
    probe_cache = {}

    def facts():
        values = {}
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1); values[key] = value.strip().strip('"')
        except OSError: pass
        version = 0
        try:
            output = (process.run(("systemd", "--version"), timeout=2).stdout or "").split()
            version = int(output[1]) if len(output) > 1 else 0
        except (OSError, ValueError, IndexError): pass
        return {"os_id": values.get("ID"), "version_id": values.get("VERSION_ID"),
                "systemd_version": version}

    def effective(gate):
        helper_result = _native_helper_effective_probe(
            process, helper, gate, cache=probe_cache,
        )
        if helper_result is not None:
            return helper_result
        if gate == "pid1_systemd":
            try: return Path("/proc/1/comm").read_text().strip() == "systemd"
            except OSError: return False
        if gate == "cgroup_v2": return Path("/sys/fs/cgroup/cgroup.controllers").is_file()
        if gate == "user_namespaces":
            try: return int(Path("/proc/sys/user/max_user_namespaces").read_text()) > 0
            except (OSError, ValueError): return False
        if gate == "apparmor_enforcing":
            try: return "Y" in Path("/sys/module/apparmor/parameters/enabled").read_text()
            except OSError: return False
        if gate == "seccomp": return False
        return False

    facts_provider = overrides.pop("facts", facts)

    def inspection_facts():
        probe_cache.clear()
        return facts_provider()

    return IsolationPreflight(
        facts=inspection_facts,
        command_probe=overrides.pop("command_probe", lambda command: shutil.which(command) is not None),
        effective_probe=overrides.pop("effective_probe", effective),
    )


def managed_package_planner(cfg, **overrides):
    """Compose read-only configured-source APT planning; never installs."""
    from sandbox.runtimes.managed.packages import AptPackageSimulator, ManagedPackagePlanner
    from sandbox.services import BoundedProcessRunner
    process = overrides.pop("process", BoundedProcessRunner())
    apt = overrides.pop("apt", AptPackageSimulator(process=process))
    return ManagedPackagePlanner(simulate=apt.simulate, sources=apt.sources)


def managed_host_service_baseline(cfg, **overrides):
    """Compose the fixed privileged foreign-service snapshot observer."""
    from sandbox.runtimes.managed.packages import PrivilegedHostServiceBaseline
    from sandbox.services import BoundedProcessRunner

    return PrivilegedHostServiceBaseline(
        process=overrides.pop("process", BoundedProcessRunner()),
        helper=overrides.pop("helper", "/usr/local/libexec/sandbox-native-helper"),
    )


def managed_package_service(cfg, *, web_server="nginx", **overrides):
    """Compose the explicit TTY-only host prerequisite transaction."""
    from pathlib import Path
    from sandbox.runtimes.managed.packages import (
        ManagedPackageService, NativeHostPackageApplier,
        PrivilegedHostServiceBaseline,
    )
    from sandbox.services import BoundedProcessRunner

    process = overrides.pop("process", BoundedProcessRunner())
    planner = overrides.pop("planner", managed_package_planner(cfg, process=process))
    repository_helper = Path(__file__).resolve().parents[2] / "tools/native-helper/native-helper.py"
    applier = overrides.pop("applier", NativeHostPackageApplier(
        process=process, repository_helper=str(repository_helper),
        installed_helper="/usr/local/libexec/sandbox-native-helper",
    ))
    baseline = overrides.pop(
        "baseline",
        PrivilegedHostServiceBaseline(
            process=process, helper="/usr/local/libexec/sandbox-native-helper",
        ),
    )

    def confirmation(plan):
        packages = ", ".join(f"{item['name']}={item['version']}"
                             for item in plan.host_packages
                             if item.get("name") in {"systemd-container", "bubblewrap", "nftables",
                                                     "debootstrap", "e2fsprogs"})
        print(f"Host prerequisites: {packages}")
        print("nginx/Apache, PHP and MariaDB will be installed only inside instance images.")
        answer = input(f"Apply native install plan {plan.simulation_digest}? [y/N] ").strip().lower()
        return answer in {"y", "yes"}

    return ManagedPackageService(
        replanner=overrides.pop("replanner", lambda: planner.plan(web_server=web_server)),
        apply_transaction=overrides.pop("apply_transaction", applier.apply),
        baseline_observer=overrides.pop("baseline_observer", baseline.observe),
        confirmation=overrides.pop("confirmation", confirmation),
        prepare_transaction=overrides.pop("prepare_transaction", applier.prepare),
    )

def wordpress_proxy_facade(cfg, *, core=None):
    """Read-only compatibility facade for retired aggregate proxy state.

    New route authority belongs to the composed ingress/resolver services.  The
    historical aggregate proxy has no root-owned applied receipt, so this
    facade validates declarations but deliberately preserves its state.
    """
    if core is None:
        import sandbox.core as core

    from sandbox.services import CallbackProxyManager

    def declared(config, hostname, port=None):
        for instance in core.resolve_instances(config).values():
            if instance.get("domain") != hostname:
                continue
            if port is None or int(instance.get("wordpress_port", 0)) == int(port):
                return True
        return False

    def validate(plan):
        if not declared(cfg, str(plan["hostname"]), int(plan["port"])):
            raise ValueError("proxy plan does not match a declared WordPress route")

    def apply_route(_hostname, _port):
        return None

    def remove_route(hostname):
        if declared(cfg, hostname):
            raise ValueError(f"proxy route {hostname!r} is still declared")
        return None

    return CallbackProxyManager(
        apply_route=apply_route,
        remove_route=remove_route,
        validate_plan=validate,
    )


def wordpress_runtime_dependencies(cfg, *, core=None, registry=None, **overrides):
    """Compose bounded mechanisms with the existing WordPress proxy facade."""
    if core is None:
        import sandbox.core as core
    if registry is None:
        import sandbox_core as sc
        registry = sc
    # Projects live in the developer's own directories, so the runtime must
    # accept the same roots the rest of the product does (home plus any
    # SANDBOX_PROJECT_ROOTS entries) alongside the checkout and the state base.
    # Limiting it to the latter two rejected every real project outright.
    default_roots = [core.ROOT, core.BASE]
    try:
        default_roots.extend(registry._allowed_roots())
    except (AttributeError, OSError, RuntimeError):
        pass
    allowed_roots = overrides.pop("allowed_roots", tuple(dict.fromkeys(default_roots)))
    return runtime_neutral_dependencies(
        registry=registry,
        allowed_roots=allowed_roots,
        proxy=overrides.pop("proxy", wordpress_proxy_facade(cfg, core=core)),
        **overrides,
    )


def managed_native_dependencies(cfg, *, registry, allowed_roots,
                                native_repository=None, **overrides):
    """Compose managed-native mechanisms without selecting a host fallback.

    Construction is deliberately inert: helper-backed mechanisms are injected
    for later capability-gated operations, not invoked while a runtime service
    is being composed.
    """
    from sandbox.isolation.apparmor import ManagedAppArmor
    from sandbox.isolation.bubblewrap import BubblewrapCompiler
    from sandbox.isolation.credentials import (
        CredentialInjector, HelperCredentialInstaller, NativeCredentialStore,
    )
    from sandbox.isolation.launcher import IsolationLauncher
    from sandbox.isolation.network import EgressGrantReconciler, ManagedNetwork
    from sandbox.isolation.resources import ResourcePolicyCompiler
    from sandbox.isolation.verification import IsolationVerifier
    from sandbox.runtimes.managed.adapter import (
        ManagedNativeCleanup, ManagedProvisioner, ManagedRuntimeDependencies,
    )
    from sandbox.runtimes.managed.database import ManagedDatabase
    from sandbox.runtimes.managed.helper import (
        ManagedCleanupObserver, ManagedIsolationObserver, ManagedMachineExecutor,
    )
    from sandbox.runtimes.managed.image import ManagedImage, ManagedRootfs
    from sandbox.runtimes.managed.machine import ManagedMachine
    from sandbox.runtimes.managed.packages import PackagePlanStager
    from sandbox.runtimes.managed.plan import ManagedPlanBuilder, ManagedPolicyStore
    from sandbox.runtimes.managed.services import ManagedServiceCompiler, ManagedServiceSupervisor
    from sandbox.runtimes.managed.wordpress import ManagedWordPressBootstrap
    from sandbox.services import AllowedRootPathPolicy, BoundedProcessRunner, UrlHttpProbe

    process = overrides.pop("process", BoundedProcessRunner())
    helper = overrides.pop("helper", "/usr/local/libexec/sandbox-native-helper")
    isolation = overrides.pop("isolation", None)
    if isolation is None:
        isolation = native_isolation_preflight(cfg, process=process)
    packages = overrides.pop("packages", None)
    if packages is None:
        packages = managed_package_planner(cfg, process=process)
    grants = overrides.pop("grants", EgressGrantReconciler(process=process, helper=helper))
    network = overrides.pop("network", ManagedNetwork(process=process, helper=helper))
    database = overrides.pop("database", ManagedDatabase(process=process, helper=helper))
    services = overrides.pop(
        "services", ManagedServiceSupervisor(process=process, helper=helper),
    )
    credential_installer = overrides.pop(
        "credential_installer", HelperCredentialInstaller(process=process, helper=helper),
    )
    native_root = registry.sandbox_base() / "runtime" / "native"
    credential_store = overrides.pop(
        "credential_store", NativeCredentialStore(native_root / "credentials"),
    )
    credentials = overrides.pop("credentials", CredentialInjector(
        secret_provider=credential_store, installer=credential_installer,
    ))
    observer = overrides.pop(
        "observer", ManagedIsolationObserver(process=process, helper=helper),
    )
    verifier = overrides.pop("verifier", IsolationVerifier(observe=observer))
    image = overrides.pop("image", ManagedImage(process=process, helper=helper))
    apparmor = overrides.pop("apparmor", ManagedAppArmor(process=process, helper=helper))
    machine = overrides.pop("machine", ManagedMachine(process=process, helper=helper))
    policy = overrides.pop("policy", ManagedPolicyStore(process=process, helper=helper))
    service_compiler = overrides.pop("service_compiler", ManagedServiceCompiler())
    credential_broker_compiler = overrides.pop("credential_broker_compiler", None)
    if credential_broker_compiler is not None:
        # The historical v1 plan compiler is test-only. T043 forbids composing
        # it into a managed runtime, even through an explicit override.
        raise ValueError("legacy credential broker plan composition is disabled")
    paths = overrides.pop("paths", AllowedRootPathPolicy(allowed_roots))
    plan_builder = overrides.pop("plan_builder", None)
    if plan_builder is None and native_repository is not None:
        plan_builder = ManagedPlanBuilder(
            repository=native_repository, packages=packages,
            resources=ResourcePolicyCompiler(), network=network, image=image,
            apparmor=apparmor, machine=machine, database=database,
            services=service_compiler,
            descriptor_resolver=registry.load_project_config,
            paths=paths,
            credential_broker_compiler=credential_broker_compiler,
        )
    wordpress = overrides.pop(
        "wordpress", ManagedWordPressBootstrap(process=process, helper=helper),
    )
    rootfs = overrides.pop(
        "rootfs", ManagedRootfs(process=process, helper=helper, stager=PackagePlanStager()),
    )
    provisioner = overrides.pop("provisioner", None)
    if provisioner is None and native_repository is not None:
        provisioner = ManagedProvisioner(
            policy=policy, apparmor=apparmor, image=image, rootfs=rootfs,
            machine=machine, network=network, verifier=verifier,
            credentials=credentials, database=database, wordpress=wordpress,
            services=services, health=lambda plan: services.backend_health(plan["services"]),
            repository=native_repository, grants=grants,
        )
    launcher = overrides.pop("launcher", IsolationLauncher(
        verifier=verifier, bubblewrap=BubblewrapCompiler("/usr/bin/bwrap"),
        machine_exec=ManagedMachineExecutor(process=process, helper=helper),
    ))
    credential_repository = overrides.pop("credential_repository", None)
    credential_broker = overrides.pop("credential_broker", None)
    if credential_broker is not None:
        from sandbox.runtimes.managed.services import CredentialV2GuestBridge
        if type(credential_broker) is not CredentialV2GuestBridge:
            raise ValueError("credential broker v2 composition is required")
    credential_supervisor = overrides.pop("credential_supervisor", None)
    if credential_supervisor is not None:
        from sandbox.isolation.credential_controller_lifecycle_v2 import (
            ManagedCredentialLifecycleV2,
        )
        if type(credential_supervisor) is not ManagedCredentialLifecycleV2:
            raise ValueError("credential v2 lifecycle composition is required")
    credential_health = overrides.pop("credential_health", None)
    credential_recovery = overrides.pop("credential_recovery", None)
    credential_acceptance = overrides.pop("credential_acceptance", None)
    if credential_acceptance is not None:
        from sandbox.runtimes.managed.credential_acceptance import (
            CredentialAcceptanceControllerV2,
        )
        if type(credential_acceptance) is not CredentialAcceptanceControllerV2:
            raise ValueError("credential acceptance v2 composition is required")
    cleanup = overrides.pop("cleanup", None)
    if cleanup is None and native_repository is not None:
        cleanup = ManagedNativeCleanup(
            repository=native_repository, services=services, database=database,
            network=network, machine=machine, image=image, policy=policy,
            observe=ManagedCleanupObserver(
                process=process, helper=helper, credential_status=None,
            ),
            credential_broker=None,
        )
    return ManagedRuntimeDependencies(
        process=process,
        http=overrides.pop("http", UrlHttpProbe()),
        paths=paths,
        registry=registry,
        isolation=isolation,
        packages=packages,
        network=network, database=database, services=services, credentials=credentials,
        grants=grants,
        credential_repository=credential_repository,
        credential_broker=credential_broker,
        credential_supervisor=credential_supervisor,
        credential_health=credential_health,
        credential_recovery=credential_recovery,
        credential_acceptance=credential_acceptance,
        verifier=verifier, launcher=launcher, plan_builder=plan_builder,
        provisioner=provisioner, cleanup=cleanup,
        **overrides,
    )


def rexenv_backend():
    """Sandbox's RexEnv backend, wired to the instance registry.

    The runtime service registers this for ``owned_native``/``rexenv``. Delete
    and status call it directly for a recorded RexEnv instance, so a changed or
    missing project directory never strands the instance.
    """
    import sandbox.core as core
    import sandbox_core as sc

    from sandbox.runtimes.rexenv.adapter import RexEnvBackend
    from sandbox.runtimes.rexenv.client import RexClient
    from sandbox.runtimes.rexenv.composition import RegistryBindingStore, SiteResolver

    rexenv_store = RegistryBindingStore(find_instance=sc.registry_find_instance,
                                        put=sc.registry_put, remove=sc.registry_remove)
    rexenv = RexEnvBackend(
        RexClient(),
        store=rexenv_store,
        resolve_site=SiteResolver(
            load_descriptor=sc.load_project_config,
            registry_get=sc.registry_get,
            put=sc.registry_put,
            load_binding=rexenv_store.load,
            taken_names=lambda: set(core.resolve_instances(core.load_config())) | {
                entry.get("instance") for entry in sc.registry_all().values()
                if entry.get("instance")},
            derive_name=core._derive_instance_name,
            wp_dir=core.wp_dir,
            name_lock=lambda: sc.project_lock(core.RUNTIME_DIR / ".instance-ports"),
        ),
    )
    # The CLI commands behind these run through the operation-boundary
    # dispatch (sandbox.runtimes.rexenv.dispatch), not through invoke(). The
    # CLI refuses the other commands that need wordpress.cli (REXENV_DISPATCHED).
    rexenv.capabilities = frozenset({
        *rexenv.capabilities,
        "wordpress.cli", "wordpress.snapshot", "wordpress.restore", "wordpress.reset",
    })
    return rexenv


def runtime_service(cfg):
    """Compose WordPress compatibility and the framework-neutral Compose adapter."""
    import sandbox.core as core
    import os
    import platform as host_platform
    import shutil
    import sandbox_core as sc
    from pathlib import Path

    from sandbox.application.runtime_service import RuntimeService
    from sandbox.runtimes.compose import ComposeAdapter
    from sandbox.runtimes import builtin_adapter_registry
    from sandbox.runtimes.registry import RuntimeBackendRegistry
    from sandbox.runtimes.managed.adapter import (
        ManagedNativeAdapter, _proof_candidate_authority,
    )
    from sandbox.runtimes.manifest import RUNTIME_DECLARATIONS
    from sandbox.runtimes.managed.repository import NativeRepository
    from sandbox.runtimes.incumbent import version_from
    from sandbox.runtimes.incumbent.herd import HerdAdapter
    from sandbox.runtimes.incumbent.valet import ValetAdapter
    from sandbox.runtimes.registry import register_rexenv_backend

    def resolve_descriptor(root, label=None, config_file=None):
        return sc.load_project_config(root, label=label, config_file=config_file)

    def ensure(request: OperationRequest):
        return core.ensure_instance(
            cfg,
            request.project_root,
            label=request.label,
            create=bool(request.arguments.get("create", False)),
            php_version=request.arguments.get("php_version"),
            wp_version=request.arguments.get("wp_version"),
            config_label=request.arguments.get("config_label"),
            config_file=request.arguments.get("config_file"),
            creation_context=request.arguments.get("creation_context"),
            expected_incarnation=request.arguments.get("expected_incarnation"),
            runtime_selected=True,
        )

    def apply(request: OperationRequest):
        return core.apply_config(
            cfg, request.project_root, label=request.label,
            config_file=request.arguments.get("config_file"),
            creation_context=request.arguments.get("creation_context"),
            expected_incarnation=request.arguments.get("expected_incarnation"),
        )

    def status(request: OperationRequest):
        entry = sc.registry_get(request.project_root, label=request.label)
        identity = resolve_project_identity(
            request.project_root, label=request.label,
        )
        # Registry state is a snapshot, not a live health claim.  Preserve the
        # historical fields while surfacing the identity and observation
        # boundary to callers; live adapters perform their own bounded probe.
        return {
            "ok": entry is not None,
            **(entry or {}),
            "identity": identity["identity"],
            "canonical_root": identity["canonical_root"],
            "display_name": identity["display_name"],
            "kind": identity["kind"],
            "label": identity["label"],
            "adapter": identity["adapter"],
            "capabilities": identity["capabilities"],
            "observation": {"source": "registry", "freshness": "snapshot"},
        }

    def _stream_truncated(result, stream: str) -> bool:
        """A stream cut by any bounding pass: the runner's own, or the exec result's 1 MiB."""
        from sandbox.runtimes.compose import _bounded_exec_output
        raw = getattr(result, stream, "") or ""
        return bool(getattr(result, f"{stream}_truncated", False)) or _bounded_exec_output(raw) != raw

    def wordpress_exec(request: OperationRequest):
        import contextlib
        import json
        import os
        import secrets
        import signal
        import subprocess
        import threading
        import time
        from pathlib import Path
        from sandbox.jobs import exec_reaper
        from sandbox.runtimes.compose import _bounded_exec_output

        command = request.arguments.get("argv")
        if (not isinstance(command, (list, tuple)) or not command or
                any(not isinstance(item, str) or not item or "\x00" in item for item in command)):
            raise ValueError("exec requires a non-empty argv list without NUL bytes")
        entry = sc.registry_get(request.project_root, label=request.label)
        if not isinstance(entry, dict) or not entry.get("instance"):
            return {"ok": False, "mutated": False, "exit_code": 126,
                    "stderr": "no provisioned instance exists; run sb ensure first"}
        timeout = request.arguments.get("timeout", 900)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            raise ValueError("exec timeout must be a positive integer")
        instance = entry["instance"]
        # One budget for preflight and launch alike: every step gets what is
        # left of it, never a fresh floor.
        end = time.monotonic() + timeout
        if core._is_herd_instance(instance):
            return {"ok": False, "mutated": False, "exit_code": 126, "instance": instance,
                    "stderr": "exec runs argv in a one-off container of the wp service; this "
                              "instance is served by Herd and has none, so use sb wp or a host shell"}
        # A container is created only inside a wordpress-exec job: its labels
        # name the job and the registry that owns it, so the sweep can remove
        # it once the job ends (exec_reaper). Any other entry point (an older
        # controller's runtime-exec job, a direct call) is refused before
        # Docker runs.
        job_id = os.environ.get("SANDBOX_DURABLE_JOB_ID")
        receipt = os.environ.get("SANDBOX_DURABLE_EXEC_RECEIPT")
        registry = os.environ.get("SANDBOX_DURABLE_EXEC_REGISTRY_ID")
        registry_path = os.environ.get("SANDBOX_DURABLE_EXEC_REGISTRY")
        try:
            project = exec_reaper.project_name(job_id)
        except ValueError:
            project = None
        if (project is None or not receipt or not registry or not registry_path
                or os.environ.get("SANDBOX_DURABLE_EXECUTION_KIND") not in exec_reaper.BOUND_KINDS
                or not os.environ.get("SANDBOX_DURABLE_DEADLINE_AT")):
            return {"ok": False, "mutated": False, "exit_code": 126, "instance": instance,
                    "reason": {"code": "wordpress_exec_requires_job"},
                    "stderr": "WordPress exec runs only inside a wordpress-exec durable job "
                              "(sb exec or MCP instance_exec submit one); an older controller "
                              "submits runtime-exec, so update it and run exec again"}

        def refused(code, problem):
            if time.monotonic() >= end:
                # A step that failed because the budget ran out timed out.
                exec_reaper.write_receipt(receipt, {
                    "state": "finished", "outcome": "deadline_exceeded", "exit_code": None,
                    "attach_ok": None, "output_complete": False})
                return {"ok": False, "mutated": False, "exit_code": 124, "instance": instance,
                        "reason": {"code": "exec_timed_out", "timeout_seconds": timeout},
                        "stderr": "sandbox: the command's time ran out before it was started\n"}
            exec_reaper.write_receipt(receipt, {"state": "refused", "outcome": "refused"})
            return {"ok": False, "mutated": False, "exit_code": 126, "instance": instance,
                    "reason": {"code": code, "detail": problem},
                    "stderr": f"sandbox: WordPress exec launch refused: {problem}\n"}

        nonce = secrets.token_hex(16)
        # One engine for the whole launch, resolved once: preflight, create,
        # the nonce lookup, start, inspect and removal all use it, so a
        # context switch mid-launch cannot split them across engines.
        try:
            target = core.exec_engine_target(deadline=end)
        except core.ExecEngineUnavailable as exc:
            return refused("wordpress_exec_launch_refused", str(exc))
        try:
            definition = core.exec_service_definition(
                instance, job_id=job_id, project=project, argv=list(command), nonce=nonce,
                registry=registry, deadline=end, target=target)
        except core.ExecUnsupportedServiceShape as exc:
            return refused("wordpress_exec_unsupported_service_shape", str(exc))
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return refused("wordpress_exec_service_unavailable",
                           f"the wp service cannot be copied for a one-off container: {exc}")
        # A stack that is not up (its networks, volumes or running wp
        # container) refuses cleanly, before anything is created.
        not_up = "{}; bring the stack up with `sb up` and run exec again"
        try:
            missing = core.exec_prerequisites(definition, deadline=end, target=target)
        except core.ExecEngineUnavailable as exc:
            return refused("wordpress_exec_launch_refused", str(exc))
        if missing is not None:
            return refused("wordpress_exec_stack_not_up", not_up.format(missing))
        override = Path(receipt).parent / exec_reaper.OVERRIDE_NAME

        class Cancellation:
            state = None

            def terminal_status(self):
                return self.state

        cancellation = Cancellation()
        prelaunch_code = "wordpress_exec_launch_refused"
        ended = None
        previous = {}
        if threading.current_thread() is threading.main_thread():
            def cancel(_signum, _frame):
                cancellation.state = "cancelled"
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.signal(signum, cancel)
        exec_reaper.write_receipt(receipt, {"state": "starting"})
        container = created = started = None
        reason = exit_code = attach_ok = ran = problem = prelaunch = cleanup = None
        try:
            descriptor = os.open(override, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                json.dump(definition, handle)
            problem = core.exec_definition_round_trips(instance, override, definition,
                                                       deadline=end, target=target)
            if problem is None and time.monotonic() < end and not cancellation.state:
                # Create only, in the job's own Compose project; the start is
                # separate so Docker, not the client, reports the exit status.
                try:
                    created = core.exec_compose(
                        instance, project, override, "up", "--no-start", "--no-deps",
                        core.EXEC_SERVICE, timeout=120.0, deadline=end, cancellation=cancellation,
                        target=target)
                except core.ExecLaunchRefused as exc:
                    prelaunch = str(exc)
                reason = getattr(created, "termination_reason", None)
                owned = (core.exec_owned_containers(nonce, deadline=end, target=target)
                         if created is not None and reason is None else None)
                if owned and len(owned) == 1:
                    container = owned[0]
                elif created is not None and reason is None:
                    problem = (f"the container create failed: {(created.stderr or '').strip()[:300]}"
                               if created.returncode != 0 else
                               "the container create did not leave exactly one labelled container")
            if container is not None and problem is None and reason is None:
                # Last checks before the command runs, each one read: the
                # stack is still up, and the job is still running (not
                # cancelled or ended while the container was created).
                # Otherwise the created container is removed below and the
                # command never starts.
                try:
                    if not core.exec_stack_running(definition, deadline=end, target=target):
                        prelaunch = not_up.format("the stack's wp service is not running")
                        prelaunch_code = "wordpress_exec_stack_not_up"
                except core.ExecEngineUnavailable as exc:
                    prelaunch = str(exc)
                if prelaunch is None:
                    lifecycle = exec_reaper.job_lifecycle(registry_path, job_id)
                    if lifecycle != "running":
                        reason = ("cancelled" if lifecycle in ("cancelling", "cancelled")
                                  else "interrupted")
                        ended = lifecycle or "unreadable"
            if reason is None and time.monotonic() >= end:
                reason = "timeout"
            if container is not None and problem is None and reason is None and prelaunch is None:
                # A start client that times out or is cancelled leaves the
                # container to the removal below (rm -f stops it first).
                started = core.exec_docker("start", "-a", container,
                                           timeout=end - time.monotonic(),
                                           cancellation=cancellation, max_output=1_048_576,
                                           target=target)
                reason = getattr(started, "termination_reason", None)
                if started is None and reason is None and time.monotonic() >= end:
                    reason = "timeout"
                if started is not None and reason is None:
                    # The attached client returns when the container exits or
                    # when the attachment breaks. Docker must show the
                    # container started (a non-zero StartedAt: an attach that
                    # failed first never starts it) and no longer running.
                    # Outcome probes share the command's budget.
                    state = core.exec_docker("inspect", "--format",
                                             "{{.State.Running}} {{.State.StartedAt}}", container,
                                             timeout=min(15.0, end - time.monotonic()),
                                             target=target)
                    fields = state.stdout.split() if core._exec_ok(state) else []
                    running, started_at = fields if len(fields) == 2 else (None, None)
                    # None: Docker did not say, which is not "never started".
                    ran = None if started_at is None else not started_at.startswith("0001-01-01")
                    if ran and running == "false":
                        waited = core.exec_docker("wait", container,
                                                  timeout=min(30.0, end - time.monotonic()),
                                                  target=target)
                        if (waited is not None and waited.returncode == 0
                                and waited.termination_reason is None
                                and waited.stdout.strip().isdigit()):
                            exit_code = int(waited.stdout.strip())
                    # Whole output: both streams at EOF, the container started
                    # and exited, and the attach client exited with the
                    # container's code; an attach error exits with its own.
                    attach_ok = exit_code is not None and started.returncode == exit_code
                    if exit_code is None and time.monotonic() >= end:
                        reason = "timeout"
        finally:
            with contextlib.suppress(OSError):
                override.unlink()
            # Everything carrying this launch's nonce, whether or not its ID
            # was learned. Whatever survives is the sweep's (exec_reaper).
            # Removal has its own fixed budget, apart from the command's.
            with contextlib.suppress(Exception):
                cleanup = core.exec_remove_owned(nonce, target=target)
            reason = reason or ("cancelled" if cancellation.state else None)
            outcome = ("deadline_exceeded" if reason == "timeout" else
                       "cancelled" if reason is not None else "completed")
            # Capped streams are never the command's whole output: the
            # runner's flags cover its capture, decoding and redaction passes,
            # and the result's own bound is checked here too. Each stream is
            # recorded on its own, from the result its text comes from.
            truncated = {stream: _stream_truncated(origin, stream) for stream, origin in (
                ("stdout", started), ("stderr", started if started is not None else created))}
            capped = any(truncated.values())
            exec_reaper.write_receipt(receipt, {
                "state": "finished", "outcome": outcome, "exit_code": exit_code, "started": ran,
                "attach_exit": getattr(started, "returncode", None), "attach_ok": attach_ok,
                "stdout_truncated": truncated["stdout"], "stderr_truncated": truncated["stderr"],
                "output_capped": capped, "output_complete": bool(attach_ok) and not capped})
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        if prelaunch is not None and reason is None:
            return refused(prelaunch_code, prelaunch)
        source = started if started is not None else created
        removed = bool(cleanup and cleanup["removed_verified"])
        data = {"ok": exit_code == 0 and reason is None and bool(attach_ok),
                "mutated": False, "instance": instance, "service": "wp", "container": container,
                "container_removed": removed,
                "stdout": _bounded_exec_output(getattr(started, "stdout", "") or ""),
                "stderr": _bounded_exec_output(getattr(source, "stderr", "") or ""),
                "exit_code": (124 if reason == "timeout" else 130 if reason is not None
                              else exit_code if exit_code is not None else 125)}
        if reason is not None:
            data["reason"] = {"code": "exec_timed_out" if reason == "timeout" else f"exec_{reason}",
                              **({"timeout_seconds": timeout} if reason == "timeout" else {})}
            if ended is not None:
                # The job was no longer running when its command was about to start.
                data["reason"]["job_lifecycle"] = ended
                data["stderr"] += (f"\nsandbox: the job was {ended} before its command started; "
                                   "the command did not run\n")
        elif problem is not None:
            data["reason"] = {"code": "wordpress_exec_service_unavailable", "detail": problem}
            data["stderr"] += f"\nsandbox: {problem}\n"
        elif started is not None and ran is False:
            data["output_incomplete"] = True
            data["reason"] = {"code": "exec_not_started",
                              "detail": "Docker never started the container; the command did not run"}
            data["stderr"] += "\nsandbox: the container was never started; the command did not run\n"
        elif exit_code is None:
            data["output_incomplete"] = True
            data["reason"] = {"code": "exec_attach_failed",
                              "detail": "the attachment ended and Docker did not report the "
                                        "container's exit status"}
            data["stderr"] += "\nsandbox: lost the container's output; it was stopped and removed\n"
        elif not attach_ok:
            data["output_incomplete"] = True
            data["reason"] = {"code": "exec_output_incomplete",
                              "detail": "the attach client exited with its own status, not the "
                                        "container's; its output may be incomplete"}
            data["stderr"] += "\nsandbox: the command's output may be incomplete\n"
        if not removed:
            data["stderr"] += ("\nsandbox: the exec container was not confirmed removed; the next "
                               "cleanup sweep removes it (sb job-reconcile runs one)\n")
        for stream, origin in (("stdout", started), ("stderr", source)):
            if _stream_truncated(origin, stream):
                data[f"{stream}_truncated"] = True
        return data

    def _wordpress_power(request: OperationRequest, operation: str):
        """Start/stop an existing Docker WordPress stack without reconciling it.

        This is intentionally narrower than ``ensure``/``apply``: idle wake and
        suspend may only operate on the registry identity and generated Compose
        file already owned by Sandbox.  They never install WordPress, rebuild an
        image, remove containers, or touch volumes.
        """
        entry = sc.registry_get(request.project_root, label=request.label)
        if not isinstance(entry, dict) or not entry.get("instance"):
            return {"ok": False, "mutated": False,
                    "error": {"code": "unknown_instance", "message": "no provisioned instance exists"}}
        instance = str(entry["instance"])
        # The supervised activation service outlives config changes and newly
        # created instances. Resolve this operation from the current config.
        instance_cfg = core.resolve_instances(core.load_config()).get(instance) or {}
        if instance_cfg.get("server") == "herd":
            return {"ok": False, "mutated": False,
                    "error": {"code": "unsupported_runtime", "message": "host-served instances cannot be suspended"}}
        from sandbox.config.instance_lifecycle import normalize_instance_lifecycle
        try:
            lifecycle = normalize_instance_lifecycle(instance_cfg.get("instance_lifecycle"))
        except ValueError as exc:
            return {"ok": False, "mutated": False,
                    "error": {"code": "invalid_instance_lifecycle", "message": str(exc)}}
        if operation == "suspend" and lifecycle.get("mode") != "idle_stop":
            return {"ok": False, "mutated": False,
                    "error": {"code": "lifecycle_not_opted_in", "message": "instance lifecycle mode is always_on"}}
        compose_operation = "start" if operation == "resume" else "stop"
        grace = int(lifecycle["stopGraceSeconds"])
        compose_args = ((compose_operation,) if operation == "resume" else
                        (compose_operation, "--timeout", str(grace)))
        result = core.compose(
            *compose_args, instance=instance, check=False, capture=True,
            timeout=float(lifecycle["wakeTimeoutSeconds"] if operation == "resume" else grace + 10),
        )
        command_ok = getattr(result, "returncode", 1) == 0
        ready = (command_ok and (operation != "resume" or core._wait_reachable(
            instance_cfg, timeout=int(lifecycle["wakeTimeoutSeconds"]), backend_only=True)))
        ok = bool(command_ok and ready)
        data = {
            "instance": instance,
            "status": "ready" if operation == "resume" and ok else "stopped" if ok else "error",
            "lifecycleState": "ready" if operation == "resume" and ok else "asleep" if operation == "suspend" and ok else "error",
            "instanceLifecycle": lifecycle,
            "stdout": str(getattr(result, "stdout", "") or "")[-4096:],
            "stderr": str(getattr(result, "stderr", "") or "")[-4096:],
        }
        if not ok:
            data["error"] = {
                "code": ("resume_readiness_failed" if command_ok and operation == "resume"
                         else "compose_lifecycle_failed"),
                "message": ("instance did not become reachable before the wake deadline"
                            if command_ok and operation == "resume"
                            else "Docker Compose lifecycle operation failed"),
            }
        if command_ok:
            sc.registry_put(
                request.project_root, label=request.label,
                status=data["status"], lifecycleState=data["lifecycleState"],
                instanceLifecycle=lifecycle,
            )
        return {"ok": ok, "mutated": command_ok, **data}

    dependencies = runtime_neutral_dependencies(
        registry=sc, allowed_roots=(core.ROOT, core.BASE),
        proxy=wordpress_proxy_facade(cfg, core=core),
    )
    compose = ComposeAdapter(dependencies, sc)
    compose.capabilities = frozenset({
        *compose.capabilities,
        "compose.exec",
        "compose.remote-deploy",
    })
    adapters = builtin_adapter_registry(
        {"ensure": ensure, "apply": apply, "status": status, "exec": wordpress_exec,
         "resume": lambda request: _wordpress_power(request, "resume"),
         "suspend": lambda request: _wordpress_power(request, "suspend")}, compose=compose,
    )
    adapters.for_kind("wordpress").adapter.capabilities = frozenset({
            *adapters.for_kind("wordpress").adapter.capabilities,
            "compose.exec", "instance_creation_receipt_v1",
            "wordpress.cli", "wordpress.exec", "wordpress.rest",
            "wordpress.snapshot", "wordpress.restore", "wordpress.reset",
            "wordpress.database", "wordpress.files", "wordpress.mail",
            "wordpress.abilities", "wordpress.multisite",
            "wordpress.remote-deploy", "wordpress.remote-preview",
        })
    backends = RuntimeBackendRegistry()
    wordpress_adapter = adapters.for_kind("wordpress").adapter
    backends.register(
        "compose", wordpress_adapter, project_kinds=("wordpress",), modes=("compose",),
        owner="sandbox.runtimes.wordpress", order=10,
    )
    native_repository = NativeRepository(
        sc.sandbox_base() / "runtime" / "native" / "state.json",
    )
    # Same roots the rest of the product accepts: the checkout, the state base,
    # and the developer's own project directories. Restricting the managed
    # runtime to the first two made every real project fail ensure with
    # "path is outside allowed roots".
    managed_roots = [core.ROOT, core.BASE]
    try:
        managed_roots.extend(sc._allowed_roots())
    except (AttributeError, OSError, RuntimeError):
        pass
    managed_dependencies = managed_native_dependencies(
        cfg, registry=sc, allowed_roots=tuple(dict.fromkeys(managed_roots)),
        native_repository=native_repository,
    )
    managed_declaration = next(
        value for value in RUNTIME_DECLARATIONS
        if value["adapter_id"] == "ubuntu-nspawn"
    )
    managed_evidence = (
        managed_declaration.get("evidence_id")
        if managed_declaration.get("adoptable") is True
        and managed_declaration.get("support_tier") == "adoptable"
        else None
    )
    managed = ManagedNativeAdapter(
        preflight=managed_dependencies.isolation, repository=native_repository,
        dependencies=managed_dependencies, evidence_id=managed_evidence,
        proof_candidate_authority=_proof_candidate_authority(
            os.environ.get("SANDBOX_NATIVE_PROOF_CANDIDATE"),
        ),
    )
    backends.register(
        "ubuntu-nspawn", managed, project_kinds=("wordpress",),
        modes=("managed_native",), owner="sandbox.runtimes.managed.adapter", order=20,
    )

    # Incumbent adapters are explicit, validate-only backends.  They are
    # registered in the existing runtime backend registry so a descriptor that
    # explicitly selects ``herd`` or ``valet`` resolves to that adapter; the
    # default selection remains Compose and no incumbent declaration is
    # promoted to adoptable status by this composition root.
    platform = "darwin" if host_platform.system() == "Darwin" else "linux"

    def host_php_version():
        try:
            observed = dependencies.process.run(("php", "-v"), timeout=10)
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        return version_from(observed)

    herd = HerdAdapter(
        process=dependencies.process,
        executable=shutil.which("herd") or "herd",
        platform=platform,
        php_version=host_php_version,
    )
    valet = ValetAdapter(
        process=dependencies.process,
        executable=shutil.which("valet") or "valet",
        platform=platform,
        php_version=host_php_version,
    )
    backends.register(
        "herd", herd, project_kinds=("wordpress",),
        modes=("incumbent_native",), owner="sandbox.runtimes.incumbent.herd", order=30,
    )
    backends.register(
        "valet", valet, project_kinds=("wordpress",),
        modes=("incumbent_native",), owner="sandbox.runtimes.incumbent.valet", order=40,
    )
    register_rexenv_backend(backends, rexenv_backend())

    def persisted_selection(root, label):
        owner = f"{Path(root).expanduser().resolve()}::{label}"
        state = native_repository.snapshot()
        selected = state["selections"].get(owner)
        if selected: return selected
        backend = next((value for value in state["backends"].values()
                        if value.get("owner") == owner), None)
        if backend:
            return {"mode": backend.get("mode"), "adapter": backend.get("adapter"),
                    "populated": True}
        # The runtime an existing instance was created with (Compose unless
        # its record says otherwise); it keeps that runtime.
        entry = sc.registry_get(root, label=label)
        if not isinstance(entry, dict) or not entry.get("instance") \
                or entry.get("kind") == "compose" or entry.get("runtime_mode"):
            # Generic Compose projects and managed-native records are not
            # WordPress runtime selections; the native repository owns the latter.
            return None
        runtime = entry.get("wordpress_runtime")
        if isinstance(runtime, dict) and runtime.get("mode"):
            return {"mode": runtime["mode"],
                    "adapter": runtime.get("adapter")
                    or ("compose" if runtime["mode"] == "compose" else None),
                    "populated": True}
        return {"mode": "compose", "adapter": "compose", "populated": True}

    return RuntimeService(resolve_descriptor=resolve_descriptor, adapters=adapters,
                          backends=backends, resolve_persisted=persisted_selection)


def managed_native_credential_repository():
    """Open existing managed-native binding metadata for read-only status.

    The application context owns Sandbox state-path composition. Returning
    ``None`` for an absent state file avoids creating a global directory during
    a status-only command; ``CredentialRepository`` uses the repository's
    read-only snapshot path for an existing file.
    """
    import sandbox_core as sc
    from pathlib import Path

    from sandbox.runtimes.managed.credential_repository import CredentialRepository
    from sandbox.runtimes.managed.repository import NativeRepository

    path = Path(sc.sandbox_base()) / "runtime" / "native" / "state.json"
    if not path.is_file():
        return None
    return CredentialRepository(NativeRepository(path))


def managed_native_credential_broker(
    *, instance_id, credential_repository, resolver, proof, egress, upstream,
    owner=None, max_concurrent=16, clock=None, drain_seconds=5.0,
):
    """Permanent production refusal for the historical v1 broker factory."""
    del (instance_id, credential_repository, resolver, proof, egress, upstream,
         owner, max_concurrent, clock, drain_seconds)
    raise ValueError("credential_broker_v1_disabled")


def managed_native_credential_controller_authority_provider_v2(machine_id):
    """Fixed controller-process provider factory; absent review stays closed.

    No default application graph owns the registered-source, proof, audit, and
    egress authorities required by the standalone controller service yet.
    Returning ``None`` is an explicit closed result, not a provider registry or
    a v1 fallback.
    """

    if (not isinstance(machine_id, str)
            or __import__("re").fullmatch(r"sb-[a-f0-9]{12,32}", machine_id) is None):
        raise ValueError("credential_controller_v2_machine_invalid")
    return None


def wordpress_runtime_service(cfg):
    """Backward-compatible name for the shared runtime composition root."""
    return runtime_service(cfg)


def preflight_instance_capability(cfg, instance: str, capability: str):
    import sandbox_core as sc

    from sandbox.runtimes.base import OperationError

    owner = sc.registry_find_instance(instance)
    if not owner or not owner.get("root"):
        return OperationError(
            code="unknown_instance_owner",
            message=f"instance {instance!r} has no registered project owner",
            requested_capability=capability,
        )
    return runtime_service(cfg).check(
        owner["root"], capability, label=owner.get("label", "default")
    )


def preflight_project_capability(cfg, project_root: str, capability: str, *, label: str = "default"):
    """Validate a project-scoped operation before any remote or local mutation."""
    return runtime_service(cfg).check(project_root, capability, label=label)


def execute_project(cfg, execution):
    """Run one validated project payload through its selected runtime adapter."""
    from sandbox.runtimes.base import (
        ExecutionRequest, ExecutionResult, OperationError, OperationRequest,
    )
    if not isinstance(execution, ExecutionRequest):
        raise ValueError("project execution request is invalid")
    operation = {
        "wordpress_cli": "wordpress_cli", "wp_eval": "wordpress_cli",
        "exec": "exec", "composer": "exec", "plugin_activation": "exec",
        "phpunit": "test", "durable_job": "exec",
    }[execution.entry_path]
    arguments = {"execution": execution}
    if execution.config_file is not None:
        arguments["config_file"] = execution.config_file
    result = runtime_service(cfg).invoke(OperationRequest(
        execution.project_root, operation, label=execution.label,
        arguments=arguments,
    ))
    if isinstance(result, OperationError):
        return ExecutionResult(False, 126, "blocked", {
            "stdout": "", "stderr": result.message,
            "reason": {"code": result.code, "message": result.message},
        })
    data = dict(result.data)
    return ExecutionResult(result.ok, data.get("exit_code", 0 if result.ok else 126),
                           data.get("state", "ready" if result.ok else "blocked"), {
        "stdout": data.get("stdout", ""), "stderr": data.get("stderr", ""),
        "reason": data.get("reason", {"code": "ready" if result.ok else
                                        "isolated_payload_failed"}),
    })


def managed_native_project_selected(project_root: str, *, label: str = "default",
                                    config_file: str | None = None) -> bool:
    """Read the selected runtime through the application boundary.

    Legacy execution callers use this solely to fail closed before dispatching
    project-controlled argv to Compose, Herd, or a host subprocess.
    """
    import sandbox_core as sc

    config = (sc.load_project_config(project_root, label=label, config_file=config_file)
              if config_file is not None else sc.load_project_config(project_root, label=label))
    runtime = config.get("wordpressRuntime", {}) if isinstance(config, dict) else {}
    return runtime.get("mode", "compose") == "managed_native"


def managed_native_instance_selected(instance: str, *,
                                     config_file: str | None = None) -> tuple[str, str] | None:
    """Return a managed instance owner, or ``None`` for legacy runtimes."""
    import sandbox_core as sc

    owner = sc.registry_find_instance(instance) or {}
    root, label = owner.get("root"), owner.get("label", "default")
    selected = (managed_native_project_selected(
        str(root), label=label, config_file=config_file,
    ) if config_file is not None else managed_native_project_selected(
        str(root), label=label,
    )) if root else False
    if not selected:
        return None
    return str(root), label


def _remote_workspace_control(resolved_target, action, request=None):
    """Delegate workspace control by durable identity, never checkout lookup."""
    from sandbox.core import _remote
    from sandbox.transports.remote_workspaces import RemoteWorkspaceTransport

    remote = _remote.get_remote(resolved_target.remote_name)
    identity = (getattr(request, "project_identity", None)
                or getattr(resolved_target, "sources", {}).get("identity"))
    workspace_id = getattr(request, "workspace_id", None)
    plan_id = getattr(request, "migration_plan_id", None)
    confirm = bool(getattr(request, "confirm", False))

    transport = RemoteWorkspaceTransport(
        remote_lookup=lambda _name: remote,
        ssh_run=_remote.ssh_run,
        remote_sb_path=_remote.remote_sb_path,
        timeout_seconds=60,
    )
    if action == "list":
        return transport.list(
            resolved_target.remote_name, project_identity=identity,
            workspace_id=workspace_id,
            limit=getattr(request, "limit", 50),
            active_only=getattr(request, "active_only", False),
            measure_sizes=getattr(request, "measure_sizes", False),
        )
    if action == "migration_plan":
        return transport.migration_plan(
            resolved_target.remote_name, identity,
            inventory_digest=getattr(request, "inventory_digest", None),
            index_generation=getattr(request, "index_generation", None),
        )
    if action == "retire_plan":
        return transport.retire_plan(
            resolved_target.remote_name, getattr(request, "legacy_workspace_ids", ()))
    if action == "retire_apply":
        return transport.retire_apply(resolved_target.remote_name, plan_id, confirm=confirm)
    if action == "migration_apply":
        return transport.migration_apply(
            resolved_target.remote_name, plan_id, confirm=confirm,
            project_identity=identity,
        )
    if action == "create":
        deployed = _remote.deploy_exact_working_tree(
            remote, resolved_target.project_root)
        prepared_path = _remote.prepare_remote_workspace(
            remote, resolved_target.project_root,
            resolved_target.workspace_label,
            deployed_path=deployed["target_path"],
        )
        prepared = {
            **deployed,
            "source_checkout_locator": deployed["target_path"],
            "target_path": prepared_path,
        }
        receipt = _remote.register_workspace_deployment_receipt(
            remote, prepared, identity)
        try:
            payload = transport.create(
                resolved_target.remote_name, identity,
                resolved_target.workspace_label,
                mode=getattr(request, "mode", "persistent"),
                deployment_receipt=receipt,
            )
        except Exception as exc:
            from sandbox.transports.remote_workspaces import RemoteWorkspaceError
            raise RemoteWorkspaceError(
                "workspace_create_indeterminate",
                "exact tree was prepared but controller registration was not confirmed; retry with the same project and label",
            ) from exc
        return {**payload, "source": {
            "commit": deployed.get("commit"),
            "dirty": bool(deployed.get("dirty")),
        }}

    if workspace_id is None:
        workspace_id, refusal = _resolve_remote_workspace_label(
            transport, resolved_target.remote_name, identity,
            resolved_target.workspace_label)
        if refusal is not None:
            return refusal
    if action == "status":
        return transport.status(
            resolved_target.remote_name, workspace_id,
            project_identity=identity)
    if action in {"reset", "destroy"}:
        result = getattr(transport, action)(
            resolved_target.remote_name, workspace_id, confirm=confirm,
            project_identity=identity)
        if isinstance(result, dict) and result.get("checkout_retained") is True:
            from sandbox.workspaces.guidance import checkout_retention
            result = {**result, "checkout_retention": checkout_retention(
                resolved_target.remote_name)}
        return result
    raise RuntimeError(f"unsupported remote workspace action {action!r}")


# Label resolution lists up to this many records. The listing is sorted by
# label and keeps destroyed records, so the remote's default page of 50 could
# end before the requested label and report a workspace as missing.
_LABEL_RESOLUTION_LIMIT = 500


def _label_candidates(listing: dict, label: str) -> list[dict]:
    """The workspaces carrying ``label``, each counted once.

    The same workspace may be listed twice: as its index record and as the
    legacy ``workspace.json`` leaf that record already owns through its
    ``legacy:<namespace>:<label>`` alias. Neither copy is a second workspace.
    """
    unique: dict[Any, dict] = {}
    for index, item in enumerate(listing.get("workspaces") or ()):
        if not isinstance(item, dict) or item.get("label") != label:
            continue
        key = item.get("workspace_id")
        key = key if isinstance(key, str) and key else ("", index)
        current = unique.get(key)
        if current is None or (
                current.get("status") in _UNATTRIBUTED_WORKSPACE_STATUSES and
                item.get("status") not in _UNATTRIBUTED_WORKSPACE_STATUSES):
            unique[key] = item
    candidates = list(unique.values())
    alias_owner = {}
    for item in candidates:
        aliases = item.get("aliases")
        for alias in aliases if isinstance(aliases, (list, tuple)) else ():
            if isinstance(alias, str):
                alias_owner[alias] = item.get("workspace_id")
    return [item for item in candidates
            if alias_owner.get(f"legacy:{item.get('namespace')}:{label}",
                               item.get("workspace_id")) == item.get("workspace_id")]


def _resolve_remote_workspace_label(transport, remote_name, identity, label):
    """Return ``(workspace_id, None)`` or ``(None, refusal)`` for one label.

    Live records are searched first; destroyed ones only when no live record
    carries the label, so status can still report a destroyed workspace.
    """
    listing: dict = {}
    matches: list[dict] = []
    for active_only in (True, False):
        listing = transport.list(
            remote_name, project_identity=identity,
            limit=_LABEL_RESOLUTION_LIMIT, active_only=active_only)
        matches = _label_candidates(listing, label)
        if matches:
            break
    # The controller lists unattributed legacy records under every project so
    # an incomplete index stays visible. They are not candidates for this
    # project's lifecycle control: when exactly one attributed record carries
    # the label, it is the workspace.
    attributed = [item for item in matches
                  if item.get("status") not in _UNATTRIBUTED_WORKSPACE_STATUSES]
    if len(matches) != 1 and len(attributed) == 1:
        matches = attributed
    if len(matches) == 1 and matches[0].get("workspace_id"):
        return matches[0]["workspace_id"], None
    if listing.get("ok") is False:
        return None, listing
    list_command = f"./sb workspace list --remote {remote_name} --json"
    if not matches:
        searched = len(listing.get("workspaces") or ())
        scope = (f" among the first {searched} records listed"
                 if searched >= _LABEL_RESOLUTION_LIMIT else "")
        return None, {"ok": False, "code": "workspace_not_found", "label": label,
                      "error": f"no workspace carries label '{label}' for this project{scope}",
                      "next_step": (f"{list_command} shows this project's workspaces; "
                                    "pass --workspace-id <id> to select one")}
    workspace_ids = sorted({
        item["workspace_id"] for item in matches
        if isinstance(item.get("workspace_id"), str)
    })
    candidates = [
        {key: item.get(key) for key in ("workspace_id", "status", "source",
                                        "lifecycle", "namespace", "created_at")}
        for item in sorted(matches, key=lambda entry: str(entry.get("workspace_id")))
        if isinstance(item.get("workspace_id"), str)
    ]
    return None, {"ok": False, "code": "workspace_identity_ambiguous",
                  "error": ("workspace ID is required for remote lifecycle control: "
                            f"{len(workspace_ids)} workspaces carry label '{label}' "
                            f"and {len(attributed)} of them belong to this project: "
                            + ", ".join(workspace_ids)),
                  "workspace_ids": workspace_ids, "candidates": candidates,
                  "next_step": ("rerun with --workspace-id <id> (one of "
                                + ", ".join(workspace_ids)
                                + "); records with status 'unresolved' are legacy "
                                "entries not attributed to this project")}


def _remote_workspace_service_status(resolved_target):
    """Read the selected remote MCP service status for workspace preflight.

    WorkspaceService owns the fail-closed decision; this composition seam only
    resolves the already-selected remote and delegates the bounded, secret-safe
    live probe to the remote adapter.  No registry/state file is read here.
    """
    from sandbox.core import _remote

    remote = getattr(resolved_target, "remote", None)
    if not isinstance(remote, dict):
        remote_name = getattr(resolved_target, "remote_name", None)
        if not isinstance(remote_name, str) or not remote_name:
            return {"ownership": "unknown", "runtime_revision_state": "unavailable"}
        remote = _remote.get_remote(remote_name)
    if not isinstance(remote, dict):
        # Let the application boundary classify absent evidence as unavailable
        # without exposing the requested name or any registry payload.
        return {"ownership": "unknown", "runtime_revision_state": "unavailable"}
    return _remote.remote_runtime_status_for_operation(remote)


def _resolve_workspace_deployment_receipt(receipt_id: str, project_identity: str) -> dict:
    """Resolve one owner-only exact-tree receipt without exposing its path."""
    import json
    import re
    from sandbox.core._paths import RUNTIME_DIR

    if not isinstance(receipt_id, str) or not re.fullmatch(
            r"wdr_[0-9a-f]{64}", receipt_id):
        raise RuntimeError("workspace deployment receipt is invalid")
    root = RUNTIME_DIR / "workspaces" / "deployment-receipts"
    path = root / f"{receipt_id}.json"
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("workspace deployment receipt was not found")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1 or
            payload.get("receipt_id") != receipt_id or
            payload.get("project_identity") != project_identity):
        raise RuntimeError("workspace deployment receipt does not match the project")
    locator = payload.get("checkout_locator")
    if not isinstance(locator, str) or not locator:
        raise RuntimeError("workspace deployment receipt has no checkout locator")
    checkout = Path(locator).resolve(strict=False)
    home = RUNTIME_DIR.parent.resolve(strict=False)
    try:
        checkout.relative_to(home / "deploy-src")
    except ValueError as exc:
        raise RuntimeError("workspace deployment receipt escapes deploy storage") from exc
    if not checkout.is_dir() or checkout.is_symlink():
        raise RuntimeError("workspace deployment receipt target is unavailable")
    source_locator = payload.get("source_checkout_locator")
    if not isinstance(source_locator, str) or not source_locator:
        raise RuntimeError("workspace deployment receipt has no source checkout locator")
    source_checkout = Path(source_locator).resolve(strict=False)
    try:
        source_checkout.relative_to(home / "deploy-src")
    except ValueError as exc:
        raise RuntimeError("workspace deployment source receipt escapes deploy storage") from exc
    if (not source_checkout.is_dir() or source_checkout.is_symlink() or
            source_checkout == checkout):
        raise RuntimeError("workspace deployment source receipt is unavailable")
    return {
        "checkout_locator": str(checkout),
        "source_checkout_locator": str(source_checkout),
        "source_identity": payload.get("source_identity"),
        "commit": payload.get("commit"),
        "dirty_digest": payload.get("dirty_digest"),
    }


def workspace_ownership_projection() -> dict:
    """Read the workspace ownership index without initialization or mutation."""
    from sandbox.core._paths import RUNTIME_DIR
    from sandbox.jobs.registry import read_resource_index
    from sandbox.workspaces.repository import read_only_projection

    return read_only_projection(
        RUNTIME_DIR / "workspaces" / "index.sqlite3",
        RUNTIME_DIR / "jobs" / "workspaces",
        job_index_reader=lambda: read_resource_index(
            RUNTIME_DIR / "jobs" / "registry.sqlite3"),
    )


def target_service():
    """The target resolver alone: configuration and the remote registry, read
    only. Unlike ``durable_job_dependencies`` it opens no job or workspace
    repository and runs no reconciliation, so diagnostics can use it."""
    import sandbox_core as sc

    from sandbox.application.target_service import TargetService
    from sandbox.core._remote import get_remote, list_remotes, get_execution_remote
    return TargetService(config_loader=sc.load_project_config, remote_lookup=get_remote,
                         remote_list=list_remotes, capability_discovery=get_execution_remote)


def durable_job_dependencies(*, exec_startup_sweep: bool = True):
    """Compose host-local durable-job services for CLI and MCP adapters.

    ``exec_startup_sweep=False`` skips the detached exec container sweep,
    for a caller that runs and reports its own (``sb job-reconcile``).
    """
    import time
    import sandbox_core as sc

    from sandbox.application.job_service import JobService
    from sandbox.application.workspace_service import WorkspaceService
    from sandbox.config.runtime import BUILTIN_EXECUTION_PROFILES, BUILTIN_OUTPUT_PROFILES
    from sandbox.core._paths import RUNTIME_DIR
    from sandbox.jobs.manifest import builtin_job_component_registry
    from sandbox.jobs.process import capture_process_identity
    from sandbox.jobs.registry import JobRepository
    from sandbox.jobs.storage import JobStorage
    from sandbox.jobs.scheduler import JobScheduler, host_scheduler_policy
    from sandbox.workspaces import WorkspaceRepository

    repository = JobRepository(RUNTIME_DIR / "jobs" / "registry.sqlite3")
    storage = JobStorage(RUNTIME_DIR)
    profiles = {
        "execution": BUILTIN_EXECUTION_PROFILES,
        "output": BUILTIN_OUTPUT_PROFILES,
    }
    components = builtin_job_component_registry(
        repository=repository, storage=storage,
        process_identity=capture_process_identity, clock=time, profiles=profiles,
    )
    target = target_service()
    # The slot limit and floors are this host's own ``jobs.scheduler`` config,
    # re-read at each admission (no service restart needed after a change).
    scheduler = JobScheduler(repository, policy_loader=host_scheduler_policy)
    workspace_repository = WorkspaceRepository(
        RUNTIME_DIR / "workspaces" / "index.sqlite3",
        storage.root / "workspaces",
        job_index_reader=lambda: __import__(
            "sandbox.jobs.registry", fromlist=["read_resource_index"]
        ).read_resource_index(repository.path),
    )
    workspace_repository.reconcile_startup()

    def workspace_resource_bindings(submission):
        # Only the default workspace claims the project's default instance;
        # ci-*/lint/other labels run beside it and must not compete for it.
        if getattr(submission, "workspace_label", "default") != "default":
            return ()
        entry = sc.registry_get(submission.project_root, label="default") or {}
        instance = entry.get("instance")
        if not isinstance(instance, str) or not instance:
            return ()
        return (
            ("runtime_instance", instance),
            ("compose_project", f"sandbox-{instance}"),
        )

    workspace = WorkspaceService(
        target, storage, _remote_workspace_control, scheduler,
        repository=workspace_repository,
        resource_binding_resolver=workspace_resource_bindings,
        deployment_receipt_resolver=_resolve_workspace_deployment_receipt,
        deployment_root=RUNTIME_DIR.parent / "deploy-src",
        remote_service_status=_remote_workspace_service_status)
    job = JobService(
        repository, storage, components, scheduler=scheduler,
        runtime_selector=managed_native_project_selected,
        workspace_registry=workspace,
    )
    # A controller process may start after its host or a prior supervisor was
    # interrupted. Reconcile bounded active state before exposing services so
    # callers never inherit a stale running/lease claim as healthy work.
    job.reconcile_startup()
    # Exec containers whose jobs ended are removed here too, by a detached
    # sweep (status and cancel never wait for Docker), at most once a minute
    # and only where exec jobs ran (exec_reaper.startup_sweep).
    if exec_startup_sweep:
        from sandbox.jobs import exec_reaper
        exec_reaper.startup_sweep(repository)
    return {
        "job_service": job,
        "target_service": target,
        "workspace_service": workspace,
    }


def _close_job_dependencies(dependencies) -> None:
    for name in ("job_service", "workspace_service"):
        repository = getattr(dependencies.get(name), "repository", None)
        close = getattr(repository, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def drain_after_release(registry_path) -> bool:
    """Start the oldest queued jobs after a supervisor freed its slot (spec 083).

    Only for this host's own registry, so a supervisor of a temporary registry
    (tests, tools) never touches host state. Building the services reconciles
    and drains. Then it runs one small retention sweep (the `sb job-retention`
    default), so finished jobs' output rows cannot grow the registry
    past the delivery snapshot cap when nobody runs retention by hand. Errors
    are swallowed: the job's result is already durable.
    """
    from sandbox.core._paths import RUNTIME_DIR
    try:
        if Path(registry_path).resolve() != (RUNTIME_DIR / "jobs" / "registry.sqlite3").resolve():
            return False
        dependencies = durable_job_dependencies()
    except Exception:
        return False
    try:
        dependencies["job_service"].retention_sweep(
            retention_days=RETENTION_DAYS_AFTER_RELEASE, limit=RETENTION_JOBS_PER_RELEASE,
            max_scanned=RETENTION_JOBS_PER_RELEASE)
    except Exception:
        pass
    try:
        # Jobs cleaned before cleanup pruned their output rows.
        dependencies["job_service"].repository.prune_unavailable_output_events(
            limit=RETENTION_JOBS_PER_RELEASE)
    except Exception:
        pass
    _close_job_dependencies(dependencies)
    return True


# Each finished job looks at most at this many retention candidates (so a
# backlog of policy-retained CI rows cannot turn one release into a long run of
# cleanups), and a host catches up over its next releases.
RETENTION_DAYS_AFTER_RELEASE = 7
RETENTION_JOBS_PER_RELEASE = 10


def run_admission_tick() -> None:
    """One pass of the remote service's admission tick (spec 083).

    Fresh services get their own registry connection, so the tick never shares
    the request threads' connection. Building them runs startup reconciliation
    (ending jobs whose owner is proved gone) and then the oldest-first drain.
    """
    dependencies = durable_job_dependencies()
    try:
        dependencies["job_service"].retention_sweep(
            retention_days=RETENTION_DAYS_AFTER_RELEASE, limit=RETENTION_JOBS_PER_RELEASE,
            max_scanned=RETENTION_JOBS_PER_RELEASE)
    finally:
        _close_job_dependencies(dependencies)


def sync_service_dependencies():
    """Compose opt-in sync service without initializing runtime."""
    from sandbox.application.sync_service import build_sync_service
    return build_sync_service()


def creation_query(project_dir, *, label='default', context=None,
                   expected_incarnation=None, prepare=None, config_file=None,
                   capability_kind=None, capability_runtime_mode="compose"):
    """Pure owner projection; no runtime service, ensure, or state bootstrap."""
    import sandbox_core as sc
    from sandbox.server_config.models import creation_intent_fields, creation_digest
    from sandbox.server_config.creation_requests import lookup_creation_receipt
    from sandbox.config.facade import project_identity
    if capability_kind is not None:
        # Controller support for the caller's already-selected source runtime.
        # This is not proof of a target descriptor; ensure rechecks that input.
        if context is not None or prepare is not None or capability_kind not in {'wordpress', 'compose'} or capability_runtime_mode != 'compose':
            raise ValueError('unsupported_capability')
        return {'ok': True, 'schema_version': 1,
                'capabilities': ['instance_creation_receipt_v1'],
                'kind': capability_kind, 'scope': 'controller_support'}
    pconf = sc.load_project_config(project_dir, label=label, config_file=config_file)
    kind = pconf.get('kind', 'wordpress')
    runtime = pconf.get('wordpressRuntime') or {}
    supported = kind in {'wordpress', 'compose'} and runtime.get('mode', 'compose') == 'compose' and pconf.get('server') != 'herd'
    if not supported:
        return {'ok': False, 'schema_version': 1, 'error': {'code': 'unsupported_capability'}}
    if prepare is not None:
        if not isinstance(prepare, dict) or set(prepare) - {'delivery_intent_digest', 'target_scope_digest', 'create_allowed', 'config_label'} or type(prepare.get('create_allowed')) is not bool:
            raise ValueError('creation_context_invalid')
        fields = creation_intent_fields(pconf, project_identity=project_identity(pconf, label=label)['identity'], target_scope_digest=prepare['target_scope_digest'], delivery_intent_digest=prepare['delivery_intent_digest'], label=label, create_allowed=prepare['create_allowed'], config_label=prepare.get('config_label'))
        return {'ok': True, 'schema_version': 1, 'intent_fields': fields, 'intent_digest': creation_digest(fields)}
    if context is None:
        return {'ok': True, 'schema_version': 1, 'capabilities': ['instance_creation_receipt_v1'], 'kind': kind}
    from sandbox.server_config.models import validate_creation_context
    context = validate_creation_context(context)
    if context['project_identity'] != project_identity(pconf, label=label)['identity'] or context['project_root_digest'] != creation_digest(str(Path(pconf['root']).resolve())) or context['label'] != label:
        raise ValueError('creation_request_conflict')
    from sandbox.project_registry.json import JsonRegistryRepository
    from sandbox.core._paths import RUNTIME_DIR
    records = JsonRegistryRepository(Path(RUNTIME_DIR) / 'registry.json').read_only_all()
    target_root = Path(pconf['root']).resolve()
    selected = [record for record in records.values()
                if Path(record.get('root', '')).resolve() == target_root and record.get('label') == label]
    if len(selected) > 1:
        raise ValueError('creation_request_conflict')
    return lookup_creation_receipt(selected[0] if selected else None, context, expected_incarnation)
