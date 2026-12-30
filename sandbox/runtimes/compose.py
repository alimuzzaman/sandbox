from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

from sandbox.config.instance_lifecycle import normalize_instance_lifecycle

from .base import OperationRequest, OperationResult, RuntimeDependencies


_SAFE = re.compile(r"[^a-z0-9-]+")
_SAFE_SERVICE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_SAFE_RUNTIME_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_WORKSPACE_FAMILY_MARKER = re.compile(r"-workspace-[0-9a-f]{14}")

# ``BoundedProcessRunner`` already enforces this limit for the normal
# dependency used by the adapter.  Keep the limit at this seam as well so a
# custom process dependency cannot turn an adapter result (or a durable job
# receipt carrying it) into an unbounded payload.  Preserve both edges when a
# caller supplies more than the bounded amount: the beginning usually carries
# the command/setup context while the end usually carries the assertion and
# exit summary that explains a failed test.
_MAX_EXEC_OUTPUT = 1_048_576
_EXEC_OUTPUT_TRUNCATION_MARKER = "\n...[output truncated]...\n"
_MISSING_NETWORK = re.compile(
    r"\bnetwork\b[^\r\n]{0,240}\bnot found\b", re.IGNORECASE,
)


def _bounded_exec_output(value: object) -> str:
    """Return one bounded, edge-preserving execution stream."""
    text = value if isinstance(value, str) else str(value or "")
    encoded = text.encode("utf-8", errors="replace")
    marker = _EXEC_OUTPUT_TRUNCATION_MARKER.encode("utf-8")
    if len(encoded) <= _MAX_EXEC_OUTPUT:
        return text
    if _MAX_EXEC_OUTPUT < len(marker):
        return encoded[:_MAX_EXEC_OUTPUT].decode(errors="ignore")
    available = _MAX_EXEC_OUTPUT - len(marker)
    head = available // 2
    tail = available - head
    # Ignore only incomplete UTF-8 endpoints; replacing them can expand the
    # byte count beyond the declared bound.
    return (encoded[:head] + marker + encoded[-tail:]).decode(errors="ignore")


def _missing_network_failure(stdout: object, stderr: object) -> bool:
    """Classify one bounded Compose missing-network diagnostic."""
    evidence = "\n".join(
        value[-4096:] for value in (stdout, stderr)
        if isinstance(value, str) and value
    )
    return bool(_MISSING_NETWORK.search(evidence))


def _raise_range_collision(stderr: object) -> None:
    """A granted subnet hit a network Sandbox did not observe: typed, no retry."""
    from sandbox.remote_network.override import classify_create_failure
    from sandbox.remote_network.ranges import RangeError

    refusal = classify_create_failure(stderr if isinstance(stderr, str) else "")
    if refusal is not None:
        raise RangeError(refusal["code"], refusal["message"], retryable=False)


def _valid_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535


def node_store_family_id(runtime_id: str) -> str:
    """Return one exact, collision-preserving Compose node-store family."""
    if not isinstance(runtime_id, str) or not _SAFE_RUNTIME_ID.fullmatch(runtime_id):
        raise ValueError("Compose runtime id is invalid for node-store family")
    markers = tuple(_WORKSPACE_FAMILY_MARKER.finditer(runtime_id))
    if not markers:
        return _node_store_family_component(runtime_id)
    if len(markers) != 1 or markers[0].end() != len(runtime_id):
        return runtime_id
    marker = markers[0]
    family = runtime_id[:marker.start()] + runtime_id[marker.end():]
    if not family or not _SAFE_RUNTIME_ID.fullmatch(family):
        raise ValueError("Compose node-store family is ambiguous")
    return _node_store_family_component(family)


def _node_store_family_component(runtime_id: str) -> str:
    """Fit one canonical runtime identity before the fixed workspace marker."""
    if len(runtime_id) <= 38:
        return runtime_id
    digest = hashlib.sha256(runtime_id.encode()).hexdigest()[:8]
    return f"{runtime_id[:29].rstrip('-')}-{digest}"


# `compose up` also downloads and builds images, so it gets this long when the
# adapter's own limit is shorter. The health wait after it has its own limit.
_UP_TIMEOUT_SECONDS = 900.0


class ComposeAdapter:
    """Framework-neutral local Compose runtime.

    PHP, Node, Laravel/Sail, Astro, and Docker-native projects all use this
    adapter. The repository declares the Compose file, public service, port,
    and health path; the adapter never executes discovered package scripts.
    """

    adapter_id = "compose"
    kinds = ("compose",)

    def __init__(self, dependencies: RuntimeDependencies, registry: Any, *, timeout: float = 120.0):
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or
                not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Compose timeout must be a finite positive number")
        self.dependencies = dependencies
        self.registry = registry
        self.timeout = timeout
        self.capabilities = frozenset({"instance_creation_receipt_v1",
            "ensure", "status", "start", "stop", "resume", "suspend", "logs",
            "exec", "apply", "destroy", "open", "ownership_repair",
        })
        self.optional_capabilities = frozenset({"ownership_repair"})

    @staticmethod
    def _remote_only_refusal(request: OperationRequest) -> OperationResult | None:
        """Refuse before any engine call on a remote-only controller (spec 082)."""
        from sandbox.config.local_runtime import (
            LocalRuntimeConfigError, remote_only_message,
        )
        from sandbox.core._docker import local_runtime_selection
        try:
            selection = local_runtime_selection()
        except LocalRuntimeConfigError as exc:
            code, message = "local_runtime_invalid", str(exc)
        else:
            if not selection.remote_only:
                return None
            code, message = "local_runtime_none", remote_only_message(selection)
        return OperationResult(False, request.operation, request.project_root, "compose",
                               {"error": {"code": code, "message": message},
                                "mutated": False})

    @staticmethod
    def _runtime_id(root: str, label: str, taken: set[str], *,
                    source_family: str | None = None,
                    require_source_family: bool = False) -> str:
        root_path = Path(root).resolve(strict=False)
        base = _SAFE.sub("-", root_path.name.lower()).strip("-") or "project"
        suffix = "" if label == "default" else f"-{_SAFE.sub('-', label.lower()).strip('-')}"
        markers = tuple(_WORKSPACE_FAMILY_MARKER.finditer(base))
        workspace_marker = None
        source_root = root_path
        if len(markers) == 1 and markers[0].end() == len(base):
            workspace_marker = markers[0].group(0)
            source_base = base[:markers[0].start()]
            if source_base:
                base = source_base
                source_root = root_path.parent / source_base
        candidate = f"{base}{suffix}"[:48].strip("-") or "project"
        digest = hashlib.sha256(
            f"{source_root.resolve(strict=False)}\0{label}".encode()
        ).hexdigest()[:8]
        collision = f"{candidate[:39].rstrip('-')}-{digest}"
        if workspace_marker is not None:
            plain = f"{_node_store_family_component(candidate)}{workspace_marker}"
            collided = f"{_node_store_family_component(collision)}{workspace_marker}"
            if source_family is not None:
                if (not _SAFE_RUNTIME_ID.fullmatch(source_family) or
                        _WORKSPACE_FAMILY_MARKER.search(source_family)):
                    raise ValueError("registered Compose source family is invalid")
                return f"{_node_store_family_component(source_family)}{workspace_marker}"
            if require_source_family:
                raise ValueError(
                    "opted-in Compose workspace requires a registered source family"
                )
            if collided in taken or collision in taken:
                return collided
            if plain in taken:
                return plain
            if candidate in taken:
                # A bare set cannot prove that the occupied candidate belongs
                # to this workspace's canonical source. Preserve isolation by
                # using the path-bound collision identity. The invoke path
                # supplies a registry-pinned source family when one exists.
                return collided
            return plain
        if candidate not in taken:
            return candidate
        return collision

    def _descriptor(self, request: OperationRequest) -> dict[str, Any]:
        config_file = request.arguments.get("config_file")
        if config_file is None:
            descriptor = self.registry.load_project_config(
                request.project_root, label=request.label,
            )
        else:
            descriptor = self.registry.load_project_config(
                request.project_root, label=request.label, config_file=config_file,
            )
        if not isinstance(descriptor, dict) or descriptor.get("kind") != "compose":
            raise ValueError("project is not configured as a generic Compose project")
        try:
            compose_file = Path(descriptor["compose_file"]).resolve()
            root = (Path(descriptor["root"]).resolve() if descriptor.get("root")
                    else Path(request.project_root).resolve())
            compose_file.relative_to(root)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise ValueError("Compose descriptor paths are invalid") from exc
        if not root.is_dir():
            raise ValueError("Compose project root does not exist")
        if not compose_file.is_file():
            raise ValueError(f"Compose file does not exist: {compose_file}")
        service = descriptor.get("service")
        if not isinstance(service, str) or not _SAFE_SERVICE.fullmatch(service):
            raise ValueError("Compose service name is invalid")
        if not _valid_port(descriptor.get("internal_port")):
            raise ValueError("Compose internal port is invalid")
        health_path = descriptor.get("health_path")
        if (not isinstance(health_path, str) or not health_path.startswith("/") or
                not health_path or any(ord(char) < 32 or ord(char) == 127 for char in health_path)):
            raise ValueError("Compose health path is invalid")
        if "http_port" in descriptor and descriptor["http_port"] is not None and not _valid_port(descriptor["http_port"]):
            raise ValueError("Compose HTTP port is invalid")
        startup_timeout = descriptor.get("startup_timeout_seconds")
        if startup_timeout is not None and (
                isinstance(startup_timeout, bool) or not isinstance(startup_timeout, (int, float))
                or not math.isfinite(startup_timeout) or not 30 <= startup_timeout <= 3600):
            raise ValueError("Compose startup timeout is invalid")
        recreate_on_ensure = descriptor.get("recreate_on_ensure")
        if recreate_on_ensure is not None and not isinstance(recreate_on_ensure, bool):
            raise ValueError("Compose recreate-on-ensure setting is invalid")
        lifecycle = normalize_instance_lifecycle(descriptor.get("instanceLifecycle"))
        return {**descriptor, "root": str(root), "compose_file": str(compose_file),
                "startup_timeout_seconds": float(startup_timeout) if startup_timeout is not None else None,
                "recreate_on_ensure": recreate_on_ensure,
                "instanceLifecycle": lifecycle}

    def _record(self, request: OperationRequest, **fields: Any) -> dict[str, Any] | None:
        return self.registry.registry_get(request.project_root, label=request.label)

    def _artifact_dir(self, runtime_id: str) -> Path:
        base = Path(os.environ.get("SANDBOX_HOME", Path.home() / "sandbox"))
        path = base / "runtime" / "projects" / runtime_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _compose(self, descriptor: dict[str, Any], runtime_id: str, *args: str):
        return self.dependencies.process.run(
            ["docker", "compose", "--project-name", f"sandbox-{runtime_id}",
             "--project-directory", descriptor["root"], "--file", descriptor["compose_file"], *args],
            cwd=descriptor["root"], timeout=self.timeout,
        )

    def _overlay(self, descriptor: dict[str, Any], runtime_id: str, http_port: int) -> Path:
        path = self._artifact_dir(runtime_id) / "sandbox.override.yaml"
        service = descriptor["service"]
        resources = descriptor.get("resources") or {"cpus": 2.0, "memoryMB": 4096, "pids": 512}
        content = (
            "services:\n"
            f"  {service}:\n"
            "    ports:\n"
            f"      - \"127.0.0.1:{http_port}:{int(descriptor['internal_port'])}\"\n"
            f"    cpus: \"{float(resources['cpus']):g}\"\n"
            f"    mem_limit: \"{int(resources['memoryMB'])}m\"\n"
            f"    pids_limit: {int(resources['pids'])}\n"
        )
        if descriptor.get("node_store") is True:
            family = node_store_family_id(runtime_id)
            volume = f"sandbox-nodestore-{family}"
            modules = f"/sandbox-node/node_modules/{runtime_id}"
            content += (
                "    volumes:\n"
                f"      - \"{volume}:/sandbox-node\"\n"
                "    environment:\n"
                "      SANDBOX_NODE_STORE: /sandbox-node/store\n"
                f"      SANDBOX_NODE_MODULES: {modules}\n"
                "      npm_config_store_dir: /sandbox-node/store\n"
                "volumes:\n"
                f"  {volume}:\n"
                f"    name: {volume}\n"
            )
        path.write_text(content)
        return path

    def _ranges(self, descriptor: dict[str, Any], project_args: list[str]):
        """This host's development-range runtime, or ``None`` without ranges."""
        from sandbox.remote_network import runtime as range_runtime
        base = list(project_args)

        def compose_config(_instance: str) -> dict:
            result = self.dependencies.process.run(
                ["docker", "compose", *base, "config", "--format", "json"],
                cwd=descriptor["root"], timeout=30, json_output=True)
            if result.returncode != 0:
                raise RuntimeError("Compose config failed before range allocation")
            return json.loads(result.stdout)

        return range_runtime.default_runtime(compose_config=compose_config,
                                             workspace_of=lambda _instance: Path(descriptor["root"]).name)

    def _compose_args(self, descriptor: dict[str, Any], runtime_id: str, *args: str) -> list[str]:
        overlay = self._overlay(descriptor, runtime_id, int(self._record_port(descriptor, runtime_id)))
        return ["--file", descriptor["compose_file"], "--file", str(overlay), *args]

    def _ownership_repair(self, request: OperationRequest, descriptor: dict[str, Any],
                          project_args: list[str], service: str,
                          runtime_id: str) -> OperationResult:
        """Give entries a root container wrote back to the Sandbox user.

        Scope is the host sources of the service's bind mounts that lie inside
        the project root, nothing else: they are re-mounted at fresh paths so
        no named volume or outside path is nested beneath them, ``find`` does
        not follow symlinks, and ``chown -h`` never dereferences one. Only entries not already owned by the target
        uid:gid are touched. A one-off container from the service image runs
        as root without starting dependencies, so a stopped instance can still
        be repaired.
        """
        uid = request.arguments.get("uid", os.geteuid())
        gid = request.arguments.get("gid", os.getegid())
        if (isinstance(uid, bool) or isinstance(gid, bool) or not isinstance(uid, int)
                or not isinstance(gid, int) or uid < 0 or gid < 0):
            raise ValueError("ownership repair requires a numeric uid and gid")
        timeout = request.arguments.get("timeout", 300)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 1 <= timeout <= 3600):
            raise ValueError("ownership repair timeout is invalid")
        base = {"instance": runtime_id, "root": descriptor["root"], "kind": "compose",
                "adapter": self.adapter_id, "service": service, "uid": uid, "gid": gid}
        config = self.dependencies.process.run(
            ["docker", "compose", *project_args, "config", "--format", "json"],
            cwd=descriptor["root"], timeout=30, json_output=True,
        )
        try:
            volumes = json.loads(config.stdout or "{}")["services"][service].get("volumes") or []
        except (KeyError, TypeError, ValueError, AttributeError):
            volumes = None
        if config.returncode != 0 or not isinstance(volumes, list):
            return OperationResult(False, "ownership_repair", descriptor["root"], "compose", {
                **base, "repaired": False, "reason": {"code": "compose_config_unavailable"},
                "stderr": _bounded_exec_output(config.stderr)})
        root = Path(descriptor["root"]).resolve(strict=False)
        sources = set()
        for volume in volumes:
            if not isinstance(volume, dict) or volume.get("type") != "bind":
                continue
            source = volume.get("source")
            if not isinstance(source, str) or not source:
                continue
            resolved = Path(source).resolve(strict=False)
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            sources.add(resolved)
        # Keep only outermost sources; a nested bind is covered by its parent.
        sources = sorted(item for item in sources
                         if not any(other != item and other in item.parents for other in sources))
        if not sources:
            return OperationResult(True, "ownership_repair", descriptor["root"], "compose", {
                **base, "repaired": False, "targets": [],
                "reason": {"code": "no_workspace_bind_mount"}})
        # Each host source is mounted again at a fresh path with nothing nested
        # beneath it, so entries hidden under a named volume in the service's
        # normal layout (an empty root-owned node_modules mountpoint, say) are
        # repaired too, and no volume content outside the workspace is reached.
        mounts, paths = [], []
        for index, source in enumerate(sources):
            path = f"/sandbox-ownership-repair/{index}"
            mounts += ["--volume", f"{source}:{path}"]
            paths.append(path)
        owner = f"{uid}:{gid}"
        argv = [*paths, "(", "!", "-user", str(uid), "-o", "!", "-group", str(gid), ")",
                "-exec", "chown", "-h", owner, "{}", "+"]
        result = self.dependencies.process.run(
            ["docker", "compose", *project_args, "run", "--rm", "--no-deps", "-T",
             "--user", "0:0", *mounts, "--entrypoint", "find", service, *argv],
            cwd=descriptor["root"], timeout=float(timeout),
        )
        ok = result.returncode == 0
        targets = [str(item) for item in sources]
        return OperationResult(ok, "ownership_repair", descriptor["root"], "compose", {
            **base, "repaired": ok, "targets": targets,
            "exit_code": int(result.returncode),
            **({} if ok else {"reason": {"code": "ownership_repair_failed"},
                              "stderr": _bounded_exec_output(result.stderr)})})

    def _record_port(self, descriptor: dict[str, Any], runtime_id: str) -> int:
        record = self.registry.registry_find_instance(runtime_id) or {}
        if record.get("http_port"):
            return int(record["http_port"])
        preferred = descriptor.get("http_port")
        return int(self.dependencies.ports.allocate(int(preferred)) if preferred else self.dependencies.ports.allocate())

    def _operation_timeout(self, request: OperationRequest) -> float:
        """Return the bounded deadline supplied by a durable execution job."""
        value = request.arguments.get("timeout")
        if value is None:
            return self.timeout
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value) or value <= 0):
            raise ValueError("generic Compose execution timeout must be a finite positive number")
        return float(value)

    def invoke(self, request: OperationRequest) -> OperationResult:
        # RuntimeService.invoke holds this project's writer lock for
        # ensure/apply/destroy/start/stop/resume/suspend/ownership_repair.
        return self._invoke_coordinated(request)

    def _invoke_coordinated(self, request: OperationRequest) -> OperationResult:
        refusal = self._remote_only_refusal(request)
        if refusal is not None:
            return refusal
        context = request.arguments.get('creation_context')
        if context is None:
            return self._invoke_impl(request)
        from sandbox.server_config.creation_requests import (
            validate_resolved_context, reserve_creation_request, scope_key,
            request_key, lookup_creation_receipt, finish_creation_fields, replay_creation_result,
            read_creation_request, reconcile_scope,
        )
        from sandbox.core._paths import RUNTIME_DIR
        descriptor = self._descriptor(request)
        from sandbox.server_config.models import validate_creation_context
        context = validate_creation_context(context)
        context = validate_resolved_context(context, descriptor, label=request.label,
            create_allowed=(bool(request.arguments.get('create', False))
                            if request.operation == 'ensure' else context['intent_fields']['create_allowed']))
        pull_seconds = 0.0
        with self.registry.project_lock(descriptor['root']):
            record = self._record(request)
            expected = request.arguments.get('expected_incarnation')
            if expected is not None and (record or {}).get('instance_incarnation_id') != expected:
                raise ValueError('instance_incarnation_changed')
            if request.operation == 'ensure':
                # Before the reservation: a request stopped while it downloads can be sent again.
                if read_creation_request(scope_key(context), request_key(context)) is None:
                    pull_seconds = self._pull_missing_images(descriptor)
                guard = reserve_creation_request(scope_key(context), request_key(context), context['operation_id'], context['intent_digest'])
                if guard['state'] == 'existing':
                    proof = replay_creation_result(record, context, expected)
                    return OperationResult(proof.get('ok', False), request.operation, descriptor['root'], 'compose', proof)
            else:
                proof = lookup_creation_receipt(record, context, expected)
                if expected is None or not proof.get('ok'):
                    raise ValueError('creation_request_unknown')
                if proof['creation_receipt']['completion'] != 'succeeded':
                    raise ValueError('creation_request_unknown')
                from sandbox.server_config.creation_requests import reserve_creation_reconcile
                if (request.operation == 'apply' and
                        read_creation_request(reconcile_scope(context), request_key(context)) is None):
                    pull_seconds = self._pull_missing_images(descriptor)
                reserve_creation_reconcile(context)
            try:
                with self.registry.project_lock(RUNTIME_DIR / '.instance-ports'):
                    result = self._invoke_impl(request, descriptor=descriptor,
                                               pull_seconds=pull_seconds)
            except Exception:
                if request.operation == 'ensure':
                    try:
                        record = self._record(request)
                        proof = lookup_creation_receipt(record, context, expected)
                        if proof.get('ok') and proof['creation_receipt']['completion'] == 'pending':
                            self.registry.registry_put(descriptor['root'], label=request.label,
                                **finish_creation_fields(record, context, succeeded=False))
                    except Exception:
                        pass
                raise
            if request.operation != 'ensure':
                return result
            record = self._record(request)
            proof = lookup_creation_receipt(record, context, expected)
            if not proof.get('ok'):
                return OperationResult(False, request.operation, descriptor['root'], 'compose', proof)
            record = self.registry.registry_put(descriptor['root'], label=request.label,
                **finish_creation_fields(record, context, succeeded=result.ok))
            receipt = lookup_creation_receipt(record, context, expected)['creation_receipt']
            return OperationResult(result.ok, result.operation, result.project_root,
                result.project_kind, dict(result.data, creation_receipt=receipt))

    def _service_state(self, project_args: list[str], root: str, service: str) -> str:
        """`web is exited (exit code 1)` for a service that is not healthy."""
        rows: list[Any] = []
        try:
            result = self.dependencies.process.run(
                ["docker", "compose", *project_args, "ps", "-a", "--format", "json", service],
                cwd=root, timeout=30)
            for line in (result.stdout or "").splitlines():
                decoded = json.loads(line)
                rows.extend(decoded if isinstance(decoded, list) else [decoded])
        except (OSError, TypeError, ValueError):
            rows = []
        row = next((item for item in rows if isinstance(item, dict)
                    and item.get("Service") == service and item.get("State")), None)
        if row is None:
            return f"the state of {service} could not be read"
        state = f"{service} is {row['State']}"
        if row["State"] == "running":
            return state + " but its health path did not answer"
        return state + f" (exit code {row.get('ExitCode', 'unknown')})"

    def _pull_missing_images(self, descriptor: dict[str, Any]) -> float:
        """Download the images a start needs, without a port; return the seconds it took.

        Other projects wait for the port lock while `up` runs, so the slow part comes
        first. Best effort: `up` still gets whatever is missing here and reports the error.
        Images Compose builds are left to `up`: their name holds the instance name, which
        is chosen under the lock, and a second build would replace an image in use.
        """
        started = time.monotonic()
        run, root = self.dependencies.process.run, descriptor["root"]
        compose = ["docker", "compose", "--project-name", "sandbox-pull", "--project-directory", root,
                   "--file", descriptor["compose_file"]]
        try:
            config = run([*compose, "config", "--format", "json"], cwd=root, timeout=30)
            services = json.loads(config.stdout)["services"] if config.returncode == 0 else {}
            wanted, waiting = [], [descriptor["service"]]
            while waiting:
                name = waiting.pop()
                if name in services and name not in wanted:
                    wanted.append(name)
                    waiting.extend(services[name].get("depends_on") or {})
            # --policy replaces the declared one, so `never` must not reach the command.
            names = sorted(name for name in wanted if services[name].get("image")
                           and not services[name].get("build")
                           and services[name].get("pull_policy") not in {"never", "build"})
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            names = []
        if names:
            run([*compose, "pull", "--quiet", "--policy", "missing", *names], cwd=root,
                timeout=max(self.timeout, _UP_TIMEOUT_SECONDS))
        return time.monotonic() - started

    def _up_timeout(self, pull_seconds: float) -> float:
        """What is left of the start's time after an earlier download."""
        return max(self.timeout, _UP_TIMEOUT_SECONDS - pull_seconds)

    def _invoke_impl(self, request: OperationRequest, *, descriptor: dict[str, Any] | None = None,
                     pull_seconds: float = 0.0) -> OperationResult:
        # Holds an instance's development-range lifecycle lock, when taken,
        # until the operation returns (spec 063).
        with contextlib.ExitStack() as range_lock:
            return self._invoke_ranged(request, descriptor=descriptor, range_lock=range_lock,
                                       pull_seconds=pull_seconds)

    def _invoke_ranged(self, request: OperationRequest, *, descriptor: dict[str, Any] | None,
                       range_lock: contextlib.ExitStack, pull_seconds: float = 0.0) -> OperationResult:
        # Covered creation consumes the descriptor whose intent was validated.
        # Reloading here could execute changed configuration under the old receipt.
        if descriptor is None:
            descriptor = self._descriptor(request)
        op = request.operation
        record = self._record(request)
        registry_records = tuple(self.registry.registry_all().values())
        taken = {str(e.get("instance")) for e in registry_records if e.get("instance")}
        source_family = None
        root_path = Path(descriptor["root"]).resolve(strict=False)
        root_markers = tuple(_WORKSPACE_FAMILY_MARKER.finditer(root_path.name.lower()))
        if len(root_markers) == 1 and root_markers[0].end() == len(root_path.name):
            source_root = root_path.with_name(root_path.name[:root_markers[0].start()])
            matches = {
                str(entry.get("instance"))
                for entry in registry_records
                if entry.get("instance")
                and entry.get("label", "default") == request.label
                and Path(str(entry.get("root", ""))).resolve(strict=False) == source_root
            }
            if len(matches) > 1:
                raise ValueError("registered Compose source family is ambiguous")
            if matches:
                source_family = matches.pop()
        runtime_id = (
            str(record.get("instance")) if record else
            self._runtime_id(
                descriptor["root"], request.label, taken,
                source_family=source_family,
                require_source_family=descriptor.get("node_store") is True,
            )
        )
        if descriptor.get("node_store") is True and len(root_markers) == 1:
            if source_family is None:
                raise ValueError(
                    "opted-in Compose workspace requires a registered source family"
                )
            if node_store_family_id(runtime_id) != node_store_family_id(source_family):
                raise ValueError(
                    "registered Compose workspace family does not match its source"
                )
        http_port = int(record.get("http_port")) if record and record.get("http_port") else self._record_port(descriptor, runtime_id)
        if op == 'ensure' and request.arguments.get('creation_context') is not None:
            import secrets
            from sandbox.server_config.creation_requests import pending_receipts
            context = request.arguments['creation_context']
            incarnation = (record or {}).get('instance_incarnation_id') or 'inc_' + secrets.token_hex(16)
            receipts = pending_receipts(record, context, runtime_id, incarnation,
                                        'reused' if record else 'created')
            record = self.registry.registry_put(descriptor['root'], label=request.label,
                instance=runtime_id, kind='compose', status='pending',
                http_port=http_port, instance_incarnation_id=incarnation,
                creation_receipts=receipts)
        overlay = self._overlay(descriptor, runtime_id, http_port)
        project_args = ["--project-name", f"sandbox-{runtime_id}", "--project-directory", descriptor["root"], "--file", descriptor["compose_file"], "--file", str(overlay)]
        service = descriptor["service"]
        if op == "ownership_repair" and record is None:
            raise ValueError("Compose ownership repair requires a provisioned instance")
        ranges = self._ranges(descriptor, project_args)
        if ranges is not None:
            # Spec 063: allocate before the stack's networks exist, then pass
            # the subnet override last on every call for this instance.
            # Ownership repair's `compose run` creates the service's networks too.
            creates = {"ensure", "apply", "ownership_repair"}
            if op in creates | {"destroy"}:
                # Shared for the creators, exclusive for destroy through its release.
                range_lock.enter_context(ranges.lifecycle(runtime_id, exclusive=op == "destroy"))
            if op in creates:
                ranges.prepare(runtime_id)
            project_args += ranges.compose_args(runtime_id)

        if op in {"resume", "suspend"} and record is None:
            raise ValueError(f"Compose {op} requires a provisioned instance")
        if op == "suspend" and descriptor["instanceLifecycle"]["mode"] != "idle_stop":
            raise ValueError("Compose suspend requires instanceLifecycle.mode idle_stop")
        if op == "ownership_repair":
            return self._ownership_repair(request, descriptor, project_args, service, runtime_id)

        if op == "ensure":
            config = self.dependencies.process.run(["docker", "compose", *project_args, "config", "--services"], cwd=descriptor["root"], timeout=30)
            if config.returncode != 0 or service not in config.stdout.split():
                raise ValueError(f"declared Compose service {service!r} was not found")
            up = ["docker", "compose", *project_args, "up", "-d"]
            if descriptor.get("recreate_on_ensure"):
                up.append("--force-recreate")
            up_timeout = self._up_timeout(pull_seconds)
            started = self.dependencies.process.run([*up, service], cwd=descriptor["root"], timeout=up_timeout)
            if getattr(started, "termination_reason", None) == "timeout":
                raise RuntimeError(
                    f"Compose did not finish downloading or building images and starting "
                    f"{service!r} within {up_timeout + pull_seconds:.0f} seconds; run it again, finished image "
                    "layers are kept")
            if started.returncode != 0:
                _raise_range_collision(started.stderr)
                raise RuntimeError(started.stderr or "Compose failed to start")
            url = f"http://127.0.0.1:{http_port}"
            startup_timeout = descriptor.get("startup_timeout_seconds")
            deadline = time.monotonic() + (float(startup_timeout) if startup_timeout is not None else self.timeout)
            while time.monotonic() < deadline:
                if self.dependencies.http.probe(url + descriptor["health_path"], timeout=2):
                    data = {**(record or {}), "instance": runtime_id, "root": descriptor["root"], "label": request.label, "kind": "compose", "adapter": self.adapter_id, "service": service, "http_port": http_port, "url": url, "health_path": descriptor["health_path"], "framework": descriptor.get("framework"), "status": "ready", "instanceLifecycle": descriptor["instanceLifecycle"], "lifecycleState": "ready"}
                    stored = {key: value for key, value in data.items() if key != "root"}
                    self.registry.registry_put(descriptor["root"], **stored)
                    return OperationResult(True, op, descriptor["root"], "compose", data)
                time.sleep(0.1)
            logs = self.dependencies.process.run(
                ["docker", "compose", *project_args, "logs", "--no-color", "--tail", "100", service],
                cwd=descriptor["root"], timeout=30,
            )
            detail = "\n".join(part.strip() for part in (logs.stderr, logs.stdout) if part.strip())[-4096:]
            if record is None:
                # Keep a handle on the started stack, so status, logs and
                # delete work on it and the next ensure reuses its port.
                self.registry.registry_put(
                    descriptor["root"], label=request.label, instance=runtime_id,
                    kind="compose", adapter=self.adapter_id, service=service,
                    http_port=http_port, url=url, health_path=descriptor["health_path"],
                    framework=descriptor.get("framework"), status="pending",
                    instanceLifecycle=descriptor["instanceLifecycle"])
            elif record.get("status") != "pending":
                # An earlier `ready` is no longer true; the rest still is.
                self.registry.registry_put(descriptor["root"], **{
                    **{key: value for key, value in record.items() if key != "root"},
                    "label": request.label, "status": "pending"})
            message = ("generic Compose service did not pass its health check: "
                       f"{self._service_state(project_args, descriptor['root'], service)}. "
                       f"The stack is kept as instance {runtime_id!r}: read "
                       f"`sb logs --instance {runtime_id}`, fix the service, then rerun ensure")
            if not detail:
                message += (f". Reading its log failed with exit code {logs.returncode}"
                            if logs.returncode else ". The service printed nothing to its log")
            raise RuntimeError(f"{message}:\n{detail}" if detail else message)

        if op == "status":
            result = self.dependencies.process.run(["docker", "compose", *project_args, "ps", "--format", "json"], cwd=descriptor["root"], timeout=30)
            raw_output = result.stdout or ""
            compose_output = raw_output[-10000:]
            states = []
            malformed = (getattr(result, "stdout_truncated", False) is True
                         or len(raw_output.encode("utf-8")) > 1024 * 1024)
            if raw_output.strip() and not malformed:
                try:
                    # Compose versions emit either one array or JSON rows.
                    decoded = json.loads(raw_output)
                    states = decoded if isinstance(decoded, list) else [decoded]
                except (TypeError, ValueError):
                    try:
                        states = [json.loads(line) for line in raw_output.splitlines()
                                  if line.strip()]
                    except (TypeError, ValueError):
                        malformed = True
                malformed = malformed or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("Service"), str)
                    or not isinstance(item.get("State"), str)
                    for item in states
                )
            matching = [] if malformed else [
                item for item in states if item["Service"] == service
            ]
            health_state = "unknown"
            if result.returncode != 0 or malformed or len(matching) > 1:
                status = "error"
            elif not matching:
                status = "stopped"
            elif matching[0]["State"] != "running":
                status = "stopped"
            elif matching[0].get("Health") in {"unhealthy", "starting"}:
                status = "unhealthy"
                health_state = matching[0]["Health"]
            else:
                healthy = self.dependencies.http.probe(
                    f"http://127.0.0.1:{http_port}" + descriptor["health_path"], timeout=2
                )
                health_state = "healthy" if healthy else "unhealthy"
                status = "ready" if healthy else "unhealthy"
            lifecycle_state = (
                "ready" if status == "ready" else
                "asleep" if status == "stopped" and descriptor["instanceLifecycle"]["mode"] == "idle_stop" else
                "stopped" if status == "stopped" else
                "error"
            )
            data = {"instance": runtime_id, "root": descriptor["root"], "label": request.label, "kind": "compose", "adapter": self.adapter_id, "service": service, "http_port": http_port, "url": f"http://127.0.0.1:{http_port}", "status": status, "health": health_state, "lifecycleState": lifecycle_state, "instanceLifecycle": descriptor["instanceLifecycle"], "compose": compose_output, "observation": {"source": "compose", "freshness": "live", "complete": not malformed}}
            return OperationResult(result.returncode == 0 and not malformed and len(matching) <= 1, op, descriptor["root"], "compose", data)

        commands = {
            "start": ["start", service],
            "stop": ["stop", service],
            # These names are deliberately narrower lifecycle contracts. They
            # preserve the Compose project and volumes; unlike ensure/destroy,
            # they never reconcile files or remove containers.
            "resume": ["start"],
            "suspend": ["stop", "--timeout", str(descriptor["instanceLifecycle"]["stopGraceSeconds"])],
            "logs": ["logs", "--no-color", service],
            "apply": ["up", "-d", "--force-recreate", service],
            "destroy": ["down"],
        }
        if op == "exec":
            command = request.arguments.get("argv")
            if (not isinstance(command, (list, tuple)) or not command or
                    any(not isinstance(x, str) or not x or "\x00" in x for x in command)):
                raise ValueError("generic exec requires a non-empty argv list")
            commands[op] = ["exec", "-T", service, *command]
        if op not in commands:
            raise ValueError(f"unsupported Compose operation: {op}")
        operation_timeout = (
            max(self.timeout, descriptor["instanceLifecycle"]["stopGraceSeconds"] + 10)
            if op == "suspend" else
            self._up_timeout(pull_seconds) if op == "apply" else self.timeout
        )
        if op == "destroy":
            # Spec 021 keeps project volumes on destroy, so ``down`` never
            # gets ``-v``.  Anonymous volumes have no name to keep and leak
            # once their container is gone; ``rm -v`` removes only those.
            # Best effort: ``down`` below stays the authoritative teardown.
            self.dependencies.process.run(
                ["docker", "compose", *project_args, "rm", "--stop", "--force", "-v"],
                cwd=descriptor["root"], timeout=operation_timeout,
            )
        result = self.dependencies.process.run(
            ["docker", "compose", *project_args, *commands[op]], cwd=descriptor["root"],
            timeout=self._operation_timeout(request) if op == "exec" else operation_timeout,
        )
        if result.returncode != 0:
            if op == "exec":
                # Keep execution failures in the transport-neutral result
                # contract.  Raising here used to merge stdout and stderr into
                # a 4 KiB exception tail; the caller (and, for remote runs,
                # the outer durable supervisor) could no longer distinguish
                # test output from Compose diagnostics or recover the child
                # exit status.  A failed exec is observational and therefore
                # must not write a ready/stopped registry record.
                return OperationResult(
                    False, op, descriptor["root"], "compose",
                    {
                        "instance": runtime_id,
                        "root": descriptor["root"],
                        "label": request.label,
                        "kind": "compose",
                        "adapter": self.adapter_id,
                        "service": service,
                        "http_port": http_port,
                        "url": f"http://127.0.0.1:{http_port}",
                        "status": "error",
                        "stdout": _bounded_exec_output(result.stdout),
                        "stderr": _bounded_exec_output(result.stderr),
                        "exit_code": int(result.returncode),
                        "reason": {"code": "compose_exec_failed"},
                    },
                )
            if op == "start" and _missing_network_failure(result.stdout, result.stderr):
                recovery = (
                    f"./sb down --instance {runtime_id} && "
                    f"./sb up --instance {runtime_id}"
                )
                return OperationResult(
                    False, op, descriptor["root"], "compose",
                    {
                        "instance": runtime_id,
                        "status": "error",
                        "lifecycleState": "error",
                        "mutated": False,
                        "error": {
                            "code": "stale_container_network",
                            "message": (
                                "the managed Docker network is missing; no containers "
                                "or volumes were removed"
                            ),
                        },
                        "recovery": {"command": recovery},
                    },
                )
            if op == "apply":
                _raise_range_collision(result.stderr)
            detail = "\n".join(part.strip() for part in (result.stderr, result.stdout) if part.strip())
            raise RuntimeError(detail or f"Compose {op} failed")
        if op == "resume":
            url = f"http://127.0.0.1:{http_port}"
            deadline = time.monotonic() + descriptor["instanceLifecycle"]["wakeTimeoutSeconds"]
            while time.monotonic() < deadline:
                if self.dependencies.http.probe(url + descriptor["health_path"], timeout=2):
                    break
                time.sleep(0.1)
            else:
                data = dict(
                    record or {}, instance=runtime_id, root=descriptor["root"],
                    label=request.label, kind="compose", adapter=self.adapter_id,
                    service=service, http_port=http_port, url=url, status="error",
                    lifecycleState="error", instanceLifecycle=descriptor["instanceLifecycle"],
                    output=result.stdout[-10000:], mutated=True,
                    reason={"code": "resume_readiness_failed"},
                )
                return OperationResult(False, op, descriptor["root"], "compose", data)
        lifecycle_state = "asleep" if op in {"stop", "suspend"} and descriptor["instanceLifecycle"]["mode"] == "idle_stop" else "stopped" if op in {"stop", "suspend", "destroy"} else "ready"
        data = dict(record or {}, instance=runtime_id, root=descriptor["root"], label=request.label, kind="compose", adapter=self.adapter_id, service=service, http_port=http_port, url=f"http://127.0.0.1:{http_port}", status="stopped" if op in {"stop", "suspend", "destroy"} else "ready", lifecycleState=lifecycle_state, instanceLifecycle=descriptor["instanceLifecycle"], output=result.stdout[-10000:])
        if op == "destroy":
            if ranges is not None:
                ranges.release(runtime_id)
            self.registry.registry_remove(descriptor["root"], label=request.label)
            # Registry removal is the source-of-truth mutation; remove the
            # corresponding aggregate-proxy route immediately afterward. The
            # proxy facade owns Caddy regeneration/reload, so the adapter does
            # not duplicate Caddy policy or use a destructive Compose flag.
            domain = (record or {}).get("domain")
            if domain:
                self.dependencies.proxy.remove(str(domain))
            self._artifact_dir(runtime_id).mkdir(parents=True, exist_ok=True)
        elif op in {"apply", "start", "stop", "resume", "suspend"}:
            # These operations hold the project writer lock from before the record read.
            # Observations/exec must never restore an old incarnation or receipt.
            stored = {key: value for key, value in data.items() if key != "root"}
            self.registry.registry_put(descriptor["root"], **stored)
        if op == "exec":
            # Callers need bounded process output, including its beginning.
            data["output"] = _bounded_exec_output(result.stdout)
        return OperationResult(True, op, descriptor["root"], "compose", data)
