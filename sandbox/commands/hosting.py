from __future__ import annotations

import json
import hashlib
import sys
import hmac
import os
import re
import secrets
import subprocess
import base64
import shlex
import socket
import ssl
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
from contextlib import contextmanager, nullcontext
from getpass import getpass
from pathlib import Path

from sandbox.core import die, info, ok
from sandbox.core._paths import RUNTIME_DIR
from sandbox.registry import CommandSpec, register_specs
from sandbox.sync.repository import SyncRepository
from sandbox.sync.service import SyncService
from sandbox.sync.models import failure_envelope, validate_sync_envelope
from sandbox.transports.remote_sync import HostSourceSyncTransport
import sandbox.core._hosting as hosting
import sandbox.core._remote as remote
import sandbox.core._cloudflare as cloudflare
import sandbox.core._secrets as personal_secrets
from sandbox.hosting import edge_cache
from sandbox.services.source_fingerprint import source_has_changes
from sandbox.hosting.front_door import refresh as front_door_refresh
from sandbox.hosting.stack_template import branch_allowed
from sandbox.hosting.zone_coverage import COVERAGE_NAME_INELIGIBLE, COVERAGE_STORE_UNAVAILABLE, CoverageError, targets
from sandbox.hosting.zone_coverage.client import ZoneCoverageClient
from sandbox.delivery.hosting import HostingAttempt, RetainedDelivery
from sandbox.delivery.models import DeliveryError, operation_summary
from sandbox.delivery.service import outcome_lines, outcome_summary
from sandbox.hosting.recovery.models import (
    MAX_RECEIPT_BYTES, RecoveryAction, RecoveryRequest, TargetIdentity,
    canonical_digest, validate_edge_intent,
)
from sandbox.hosting.recovery.repository import (
    RESERVATION_FIELD, RecoveryRepository, in_flight_hostname_owner, new_reservation,
    reservation_view,
)
from sandbox.hosting.recovery.service import RecoveryAuthorityError, RecoveryService
from sandbox.resources.host_memory.remote import RemoteProtocolError
from sandbox.hosting.server_cli_target import host_target, is_owner_target, can_operate_host, push_host_commits
from sandbox.hosting.server_cli_dispatch import dispatch_host_if_selected


_HOST_SYNC_WATCH_EXCLUDES = frozenset({
    ".git", ".sandbox", ".cache", ".pytest_cache", ".mypy_cache",
    "node_modules", "vendor", "build", "dist", "out", "coverage",
    "runtime", "cache", "caches", "logs", "tmp", "temp", "uploads",
    "storage", "__pycache__", ".venv", "venv",
})

# Hosted applications may declare a primary service plus a larger worker set.
# Keep the observer bounded, but allow the current production topology to be
# inspected instead of failing before any read-only evidence is collected.
_HOST_OBSERVATION_MAX_SERVICES = 32
_HOST_OBSERVATION_MAX_KEYS = 16
_HOST_OBSERVATION_MAX_ROWS = 64
_HOST_OBSERVATION_MAX_CONFIGURED_SERVICES = 64
_HOST_OBSERVATION_MAX_CONFIG_DIGESTS = 64
_HOST_OBSERVATION_MAX_PHASES = 6 + _HOST_OBSERVATION_MAX_SERVICES
_HOST_OBSERVATION_MAX_OUTPUT_BYTES = 64 * 1024
_HOST_OBSERVATION_MAX_RECEIPT_BYTES = 128 * 1024
# A complete observation runs a bounded set of Compose, Git, image, and one
# batched container-inspect command. Ten seconds was shorter than a healthy
# loaded host needs, causing successful applies to lose their receipt. Keep a
# hard two-minute ceiling, but let each coherent snapshot finish.
_HOST_POST_COMPOSE_OBSERVATION_DEADLINE_SECONDS = 120.0
_HOST_POST_COMPOSE_OBSERVATION_ATTEMPT_SECONDS = 45
_HOST_POST_COMPOSE_OBSERVATION_INITIAL_BACKOFF_SECONDS = 1.0
_HOST_POST_COMPOSE_OBSERVATION_MAX_BACKOFF_SECONDS = 4.0
# The apply controller usually runs on a laptop. If the machine sleeps after
# Compose has finished, the read-only poll wakes with a dead network and would
# spend its whole budget on transport errors, then report a successful apply
# as failed. A wall-clock jump the monotonic clock did not see means the
# process was suspended; renew the read-only budget a bounded number of times.
_HOST_SUSPEND_GAP_SECONDS = 15.0
_HOST_POST_COMPOSE_OBSERVATION_MAX_RENEWALS = 3
_HOST_NO_BUILD_CONFIG_MAX_BYTES = 1_048_576
_HOST_SOURCE_SNAPSHOT_MAX_FILES = 4096
_HOST_SOURCE_SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024
_SOURCE_STATE_IDENTITY_VERSION = 2
_INITIALIZER_STATUS_CODES = frozenset({
    "marker_invalid", "observation_unavailable", "compose_project_missing",
    "compose_config_unavailable", "compose_config_hash_unavailable",
    "compose_config_hash_invalid", "image_identity_unavailable",
    "expected_image_identity_invalid", "container_inspect_unavailable",
    "container_labels_invalid", "project_label_mismatch", "service_label_mismatch",
    "config_hash_label_mismatch", "container_image_identity_invalid",
    "container_image_identity_mismatch", "container_created_missing",
    "container_created_invalid", "container_precedes_apply",
    "container_state_unknown", "container_still_running",
    "initializer_exit_nonzero", "multiple_containers",
})


def _immutable_image_artifact_schema(value: object) -> int:
    """Return only an explicit supported artifact schema; never guess v1."""
    if type(value) is not dict:
        raise ValueError("immutable image artifact schema is invalid")
    version = value.get("schema_version")
    if type(version) is not int or version not in {1, 2}:
        raise ValueError("immutable image artifact schema is unsupported")
    return version


def _host_sync_watch_signature(source_root: str) -> str:
    """Metadata-only fingerprint; content screening stays in SyncService."""
    digest = hashlib.sha256()
    count = 0
    root = Path(source_root).resolve(strict=True)
    for directory, directories, filenames in os.walk(root, topdown=True, followlinks=False):
        directories[:] = sorted(
            name for name in directories if name.lower() not in _HOST_SYNC_WATCH_EXCLUDES
        )
        for name in sorted(filenames):
            path = Path(directory) / name
            try:
                stat_result = path.lstat()
            except OSError:
                continue
            digest.update(path.relative_to(root).as_posix().encode("utf-8", "surrogateescape"))
            digest.update(
                f"\0{stat_result.st_mode}\0{stat_result.st_size}\0"
                f"{stat_result.st_mtime_ns}\0{stat_result.st_ino}".encode()
            )
            count += 1
            if count > 20_000:
                raise hosting.HostingError("host sync watch source exceeds the 20000-file watch bound")
    digest.update(f"\0{count}".encode())
    return digest.hexdigest()


def _host_sync_context(validated: dict, remote_name: str) -> tuple[str, str, dict]:
    source_root = str(Path(validated["source_root"]).resolve())
    project = str(validated["project"])
    environment = str(validated["environment"])
    digest = hashlib.sha256(
        f"{source_root}\0{remote_name}\0{project}\0{environment}".encode()
    ).hexdigest()
    workspace_id = "host-" + hashlib.sha256(
        f"{project}\0{environment}".encode()
    ).hexdigest()[:32]
    return workspace_id, source_root, {"identity": f"host:{digest}", "root": source_root}


def _host_sync_service(validated: dict, remote_name: str, entry: dict):
    workspace_id, source_root, identity = _host_sync_context(validated, remote_name)
    service = SyncService(
        repository=SyncRepository(RUNTIME_DIR / "sync" / "journal.json"),
        transport_factory=lambda: HostSourceSyncTransport(
            remote_lookup=lambda _name: entry,
            ssh_run=remote.ssh_run,
            ssh_process=remote.ssh_process,
            resolve_home=remote.resolve_sandbox_home,
            project_slug=validated["project"],
        ),
        identity_resolver=lambda _root, *, remote: identity,
    )
    return service, workspace_id, source_root


def _host_sync_request_id(args, suffix: str | None = None) -> str:
    explicit = getattr(args, "request_id", None)
    base = explicit.strip() if isinstance(explicit, str) and explicit.strip() else (
        f"host-sync-{int(time.time() * 1000)}"
    )
    if suffix:
        base = f"{base}-{suffix}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", base):
        raise hosting.HostingError(
            "--request-id must use letters, numbers, dots, underscores, colons, or hyphens"
        )
    return base


def _host_sync_emit(result: dict, args, *, watch: bool = False) -> dict:
    try:
        result = validate_sync_envelope(result)
    except (KeyError, TypeError, ValueError):
        result = _host_sync_boundary_failure()
    if getattr(args, "json", False):
        payload = dict(result)
        if watch:
            payload["watch"] = True
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")), flush=True)
        return result
    generation = result.get("generation") or {}
    generation_id = generation.get("id") if isinstance(generation, dict) else None
    if result.get("ok"):
        suffix = f" generation={generation_id}" if generation_id else ""
        print(f"host sync {result.get('status', 'complete')}{suffix}", flush=True)
    else:
        print(
            f"host sync failed: {result.get('message', 'synchronization failed')} "
            f"({result.get('code', 'sync_failed')})", flush=True,
        )
    return result


def _host_sync_boundary_failure() -> dict:
    """Return a fixed envelope; never accept exception diagnostics as input."""
    return failure_envelope(
        code="remote_unavailable", status="failed",
        relationship_id="host_sync_boundary", remote_name="redacted-remote",
        request_id="host_sync_request", retryable=False,
    )


def _cmd_host_sync(validated: dict, entry: dict, remote_name: str, args) -> None:
    service = None
    source_root = None
    workspace_id = None
    started = False
    failure = None
    failure_emitted = False
    try:
        if not can_operate_host(entry):
            raise RuntimeError("remote is not provisioned")
        service, workspace_id, source_root = _host_sync_service(validated, remote_name, entry)
        common = {
            "project_dir": source_root, "remote": remote_name,
            "workspace_id": workspace_id,
            "explicit_includes": tuple(getattr(args, "include", None) or ()),
        }
        request_id = _host_sync_request_id(args)
        if not getattr(args, "watch", False):
            result = service.once(**common, request_id=request_id)
            result = _host_sync_emit(result, args)
            if not result.get("ok"):
                raise SystemExit(1)
            return

        seconds = getattr(args, "watch_seconds", 3600)
        interval = getattr(args, "interval", 0.25)
        debounce = getattr(args, "debounce", 0.5)
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 86400:
            raise hosting.HostingError("--watch-seconds must be between 1 and 86400")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 0.1 <= interval <= 10:
            raise hosting.HostingError("--interval must be between 0.1 and 10 seconds")
        if isinstance(debounce, bool) or not isinstance(debounce, (int, float)) or not 0.1 <= debounce <= 10:
            raise hosting.HostingError("--debounce must be between 0.1 and 10 seconds")

        watch_started_at = time.monotonic()
        service.start(source_root, remote=remote_name, workspace_id=workspace_id, mode="live")
        started = True
        last_signature = None
        attempted_signature = None
        quiet_since = watch_started_at - float(debounce)
        sequence = 0
        while time.monotonic() - watch_started_at < seconds:
            now = time.monotonic()
            signature = _host_sync_watch_signature(source_root)
            if signature != last_signature:
                last_signature = signature
                quiet_since = now
                attempted_signature = None
            if now - quiet_since >= float(debounce) and attempted_signature != signature:
                result = service.once(
                    **common, request_id=_host_sync_request_id(args, f"{sequence:08d}")
                )
                result = _host_sync_emit(result, args, watch=True)
                if not result.get("ok"):
                    failure = result
                    failure_emitted = True
                    break
                attempted_signature = signature
            time.sleep(float(interval))
            sequence += 1
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except Exception:
        failure = _host_sync_boundary_failure()
    finally:
        stopped = None
        if started and service is not None and source_root is not None and workspace_id is not None:
            try:
                stopped = service.stop(
                    source_root, remote=remote_name, workspace_id=workspace_id,
                )
            except Exception:
                if failure is None:
                    failure = _host_sync_boundary_failure()
        if failure is not None and not failure_emitted:
            _host_sync_emit(failure, args, watch=bool(getattr(args, "watch", False)))
        elif failure is None and stopped is not None:
            _host_sync_emit(stopped, args, watch=True)
    if failure is not None:
        raise SystemExit(1)


def _emit(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data))
        return
    print(f"{data['project']} / {data['environment']}")
    for warning in data.get("warnings", []):
        print(f"  warning: {warning}")
    for route in data.get("routes", []):
        suffix = f" -> {route['target']}" if route.get("target") else ""
        print(f"  {route['mode']}: {route['hostname']}{suffix}")
    external = data.get("external_dns") or (data.get("cloudflare") or {}).get("external_dns")
    if external:
        print("  DNS managed outside Sandbox (never written): " + ", ".join(external))
    for blocker in data.get("blockers", []):
        cause = f" ({blocker['cause']})" if blocker.get("cause") else ""
        print(f"  blocker: {blocker['code']}{cause}: {blocker['message']}")


def _validate_all_environments(project_dir: str | Path) -> list[dict]:
    """Validate every declared environment without contacting a remote.

    Each result keeps its own success/error state so callers can fix one
    environment without losing the evidence for the others.  Validation is
    intentionally still performed one environment at a time through the
    canonical manifest validator.
    """
    results: list[dict] = []
    for name in hosting.environment_names(project_dir):
        try:
            results.append({"ok": True, **hosting.validate_manifest(project_dir, name)})
        except hosting.HostingError as exc:
            results.append({"ok": False, "environment": name, "error": str(exc)})
    return results


class _ZoneLookup:
    """One apply's zone lookups, each candidate asked once.

    Only a definite "no such zone" answer is remembered; any other provider
    error is asked again, as before.
    """

    def __init__(self, client) -> None:
        self._client = client
        self._found: dict[str, dict] = {}
        self._missing: dict[str, str] = {}

    def zone(self, name: str) -> dict:
        if name in self._found:
            return self._found[name]
        if name in self._missing:
            raise cloudflare.CloudflareError(self._missing[name], "zone_not_found")
        try:
            zone = self._client.zone(name)
        except cloudflare.CloudflareError as exc:
            if getattr(exc, "code", None) == "zone_not_found":
                self._missing[name] = str(exc)
            raise
        self._found[name] = zone
        return zone


def _zone_for_hostname(client, hostname: str) -> dict:
    """Find the closest Cloudflare zone without assuming a public suffix list."""
    labels = hostname.removeprefix("*.").split(".")
    errors = []
    for offset in range(len(labels) - 1):
        candidate = ".".join(labels[offset:])
        try:
            return client.zone(candidate)
        except cloudflare.CloudflareError as exc:
            errors.append(str(exc))
    raise cloudflare.CloudflareError(errors[-1] if errors else f"no zone found for {hostname}")


def _provider_managed_record(record: dict) -> bool:
    """An address record Cloudflare keeps for one of its products, such as a Worker's
    custom domain. The DNS API can neither change it nor add an address beside it.
    Read-only mail records (MX, TXT) do not block an address."""
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    return (record.get("type") in {"A", "AAAA", "CNAME"}
            and (meta.get("read_only") is True or record.get("read_only") is True))


def _cloudflare_drift(plan: dict) -> dict:
    """Read only the exact declared records; unrelated DNS is never queried for mutation."""
    if not cloudflare.cloudflare_token():
        return {"configured": False, "records": [], "ssl": None}
    managed = []
    try:
        client = cloudflare.Client()
        zones = {}
        records = []
        for wanted in plan["records"]:
            hostname = wanted["hostname"]
            desired_proxy = wanted["proxied"]
            zone = zones.get(hostname)
            if zone is None:
                zone = _zone_for_hostname(client, hostname)
                zones[hostname] = zone
            record_type = "AAAA" if ":" in wanted["address"] else "A"
            live = client.records(zone["id"], hostname)
            managed += [{"hostname": hostname, "type": record["type"]} for record in live
                        if _provider_managed_record(record)]
            existing = [record for record in live if record.get("type") == record_type]
            cname_ok = False
            if desired_proxy and wanted.get("mode") == "redirect" and wanted.get("target"):
                target_host = hosting.normalize_hostname(urllib.parse.urlsplit(wanted["target"]).hostname or "", wildcard=False)
                cname_ok = any(record.get("type") == "CNAME" and record.get("proxied") is desired_proxy and
                               hosting.normalize_hostname(str(record.get("content") or ""), wildcard=False) == target_host
                               for record in live)
            records.append({
                "hostname": hostname,
                "type": record_type,
                "desired_address": wanted["address"],
                "proxied": desired_proxy,
                "exists": cname_ok or any(record.get("content") == wanted["address"] and
                                             record.get("proxied") is desired_proxy for record in existing),
            })
        ssl = None
        if any(record["proxied"] for record in plan["records"]):
            ssl = {zone["name"]: client.current_ssl_mode(zone["id"])
                   for zone in {entry["id"]: entry for entry in zones.values()}.values()}
        result = {"configured": True, "records": records, "ssl": ssl}
    except cloudflare.CloudflareError as exc:
        # Planning remains useful when Cloudflare credentials expire; do not
        # turn this read-only diagnostic into a mutation prerequisite.
        result = {"configured": True, "records": [], "ssl": None, "error": str(exc)}
    if managed:
        result["provider_managed"] = [
            row for index, row in enumerate(managed) if row not in managed[:index]]
    return result


def _without_values(text: str, values) -> str:
    """``text`` with each value replaced, longest first: one value can be a part of another."""
    for value in sorted(filter(None, values), key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return text


def _secret_status(validated: dict, *, provider_values=None) -> tuple[dict[str, str], list[str]]:
    from sandbox.hosting.secret_resolution import resolve_provider_values

    values = dict(resolve_provider_values(validated) if provider_values is None else provider_values)
    missing: list[str] = []
    provider_keys = validated["secrets"].get("provider_profiles", {})
    for source_key in sorted(_declared_secret_sources(validated)):
        if source_key in provider_keys:
            if not values.get(source_key):
                missing.append(source_key)
            continue
        value = personal_secrets.resolve_secret(source_key)
        if value:
            values[source_key] = value
        else:
            missing.append(source_key)
    return values, missing


def _cmd_host_image_build_local(args) -> None:
    from sandbox.config.descriptors import _load_mapping, primary_config
    from sandbox.hosting import local_images
    from sandbox.hosting.secret_resolution import owner_scoped, require_key_store_python

    project_dir = Path(args.project_dir or ".").resolve()
    timeout = 7200 if args.timeout is None else args.timeout
    if not 1 <= timeout <= 86400:
        die("--timeout must be between 1 and 86400 seconds")
    source_values: dict[str, str] = {}

    def shown(message) -> str:
        from sandbox.services.redaction import redact_text
        return redact_text(str(message), exact_values=[value for value in source_values.values() if value])

    try:
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=project_dir,
            env=remote.git_environment(), capture_output=True, text=True,
            check=False, timeout=15)
        if status.returncode != 0 or status.stdout.strip():
            raise local_images.LocalImageError(
                "local_images_source_dirty", "local image build requires a clean checkout")
        commit, checkout, prefix = local_images.resolve_commit(project_dir, args.revision)
        with tempfile.TemporaryDirectory(prefix="sandbox-local-images-") as temporary:
            materialized = Path(temporary) / "source"
            local_images.materialize_checkout(checkout, commit, materialized)
            selected = materialized if prefix == "." else materialized / prefix
            config_path = primary_config(selected)
            if config_path is not None and "hostingImages" in _load_mapping(config_path):
                raise local_images.LocalImageError(
                    "local_images_authority_conflict",
                    "local images cannot satisfy the declared hostingImages authority")
            validated = hosting.validate_manifest(selected, args.environment)
            if validated.get("hostingImages") is not None:
                raise local_images.LocalImageError(
                    "local_images_authority_conflict",
                    "local images cannot satisfy the declared hostingImages authority")
            if validated["compose"].get("build", True) is not False:
                raise local_images.LocalImageError(
                    "local_images_build_enabled",
                    "set compose.build to false before producing local deployment images")
            source_dir = Path(validated["source_root"]).resolve()
            source_revision, _source_checkout = remote._source_tree_commit(
                source_dir, source_dir, commit)
            source_root_relative = source_dir.relative_to(materialized.resolve()).as_posix()
            if validated["secrets"].get("provider_profiles") and not owner_scoped(validated):
                raise local_images.LocalImageError(
                    "hosting_secret_profile_denied",
                    "local images need hosting use profiles with secrets.provider_scope: owner")
            validated["checkout_root"] = str(checkout)
            require_key_store_python(validated)
            resolved_values, missing = _secret_status(validated)
            source_values.update(resolved_values)
            if missing:
                raise local_images.LocalImageError(
                    "local_images_secret_missing",
                    "required hosting secrets are unavailable")
            runtime_dir = Path(temporary) / "runtime"
            runtime_dir.mkdir(mode=0o700)
            env_path = runtime_dir / "environment.env"
            env_path.write_text(hosting.render_env_file(
                validated, source_values, pushed_commit_sha=source_revision))
            env_path.chmod(0o600)
            compose = ["docker", "compose", "--env-file", str(env_path),
                       "-p", hosting.compose_project_name(validated)]
            for file_name in validated["compose"]["files"]:
                compose.extend(["-f", str(source_dir / file_name)])
            child_env = local_images.local_environment({
                "DOCKER_DEFAULT_PLATFORM": local_images.DEFAULT_PLATFORM,
                "SANDBOX_HOST_ENV_FILE": str(env_path),
            })
            for destination, source in {
                    **validated["secrets"]["required"],
                    **validated["secrets"]["generated"]}.items():
                if source in source_values:
                    child_env[destination] = source_values[source]
            derived = validated.get("deploy", {}).get("derived_environment", {})
            if derived:
                resolved = hosting.resolve_environment(validated, source_values, source_revision)
                child_env.update({key: resolved[key] for key in derived})
            output_dir = local_images.default_output_directory(
                RUNTIME_DIR, validated, commit)
            if getattr(args, "receipt_version", "v1") == "v2":
                output_dir = output_dir / "v2"
            progress = None
            if not args.json:
                def progress(message):
                    info("host image build-local: " + shown(message)[:500])
            receipt = local_images.build_local_images(
                validated=validated, commit=commit, source_revision=source_revision,
                config_command=shlex.join(
                    [*compose, "--profile", "*", "config", "--format", "json"]),
                build_command=lambda services: shlex.join(
                    [*compose, "build", "--with-dependencies", *services]),
                compose_project=hosting.compose_project_name(validated),
                source_dir=str(source_dir), runtime_dir=str(runtime_dir),
                output_dir=output_dir, platform=local_images.DEFAULT_PLATFORM,
                environment=child_env, timeout=timeout,
                receipt_version=getattr(args, "receipt_version", "v1"),
                source_root_relative=source_root_relative, progress=progress,
                symbolic_secrets=validated["secrets"]["required"].keys()
                | validated["secrets"]["generated"].keys())
        result = {"ok": True, "action": "build-local", "project": receipt["project"],
                  "environment": receipt["environment"], "commit": receipt["commit"],
                  "platform": receipt["platform"],
                  "receipt": str(output_dir / local_images.RECEIPT_FILE_NAME),
                  "receipt_digest": receipt["receipt_digest"],
                  "services": sorted(receipt["services"]),
                  "artifacts": sorted(receipt["artifacts"])}
    except (local_images.LocalImageError, hosting.HostingError, OSError,
            subprocess.SubprocessError) as exc:
        message = str(exc).split(": ", 1)[-1]
        payload = {"ok": False, "code": getattr(exc, "code", "local_images_build_failed"),
                   "message": shown(message)[:500]}
        if args.json:
            print(json.dumps(payload, sort_keys=True))
            raise SystemExit(1)
        die(payload["message"])
    _emit(result, args.json)


def _cmd_host_image_storage_admission(args) -> None:
    from sandbox.hosting import local_images
    from sandbox.transports import remote_local_images
    if not args.remote or (not args.receipt and (not args.project or not args.environment)):
        die("storage-admission requires --remote and either --receipt or --project with --environment")
    if args.confirm:
        die("storage-admission is read-only; --confirm is not accepted")
    try:
        storage = remote_local_images.inspect_storage(args.remote, receipt_path_value=args.receipt,
                                                       project=args.project, environment=args.environment)
        payload = {"ok": storage["ok"], "action": "storage-admission", "storage": storage}
    except (local_images.LocalImageError, remote_local_images.RemoteLocalImageError):
        payload = {"ok": False, "code": "storage_inspection_unavailable",
                   "message": "storage admission evidence unavailable; no reservation created"}
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        storage = payload.get("storage", {})
        verdict = "not required" if storage.get("floor_applied") is False else "passed" if payload["ok"] else "blocked"
        reason = storage.get("reason") or payload.get("code") or "none"
        print(f"Storage admission: {verdict}; reason: {reason}")
        if payload.get("message"):
            print(payload["message"])
        if storage:
            for key in ("free", "floor", "reserve", "reserved", "archive", "estimate", "margin"):
                value, gib = storage.get(key + "_bytes"), storage.get(key + "_gib")
                print(f"{key}: unknown" if value is None else f"{key}: {value} bytes ({gib} GiB)")
            print(f"live reservations: {storage.get('live_reservations')}; provisional: {storage.get('provisional')}; advisory; no reservation created")
            if storage.get("snapshot_at") is not None:
                print(f"point-in-time snapshot: {storage['snapshot_at']}")
    if not payload["ok"]:
        raise SystemExit(1)


def _cmd_host_image_push_local(args) -> None:
    from sandbox.delivery.context import registered_host_digest
    from sandbox.hosting import local_images
    from sandbox.transports import remote_local_images
    from sandbox.jobs.models import ResolvedTarget
    from sandbox.readiness.gate import require_ready
    from sandbox.transports.remote_jobs import RemoteJobAdmissionError
    from sandbox.resources.host_memory.remote import RemoteProtocolError

    if not args.confirm:
        die("host image push-local is protected; pass --confirm")
    if not args.remote or not args.receipt:
        die("host image push-local requires --remote and --receipt")
    timeout = 7200 if args.timeout is None else args.timeout
    artifact_timeout = 3600 if args.artifact_timeout is None else args.artifact_timeout
    if not 1 <= timeout <= 86400 or not 1 <= artifact_timeout <= 86400:
        die("local image transfer timeouts must be between 1 and 86400 seconds")
    upload_streams = getattr(args, "upload_streams", None)
    if upload_streams is not None and (type(upload_streams) is not int or not 1 <= upload_streams <= 8):
        die("--upload-streams must be 1–8; default 8 for v2, serial fallback 1")
    try:
        with remote.registered_remote_lock(remote.registration_lock_name(args.remote)):
            entry = remote_local_images._entry(args.remote)
            # Transfer requires no project manifest: the receipt directory is
            # the controller context, and the explicitly locked registration
            # is the gate's resolved target.
            project_root = str(Path(args.receipt).expanduser().resolve().parent)
            target = ResolvedTarget(
                project_root=project_root, kind="remote", remote_name=args.remote,
                workspace_label="default", namespace="host-local-images",
                sources={"remote_selection": "explicit"}, remote=entry)
            require_ready(project_root, args.remote, target=target)
            home = remote.resolve_sandbox_home(entry)
            progress = None if args.json else lambda message: info(
                "host image push-local: " + remote.redact_text(message)[:500])
            try:
                machine_identity = _authenticated_machine_identity(args.remote)
            except RemoteProtocolError as exc:
                if exc.code != "remote_runtime_revision_mismatch":
                    raise
                service = entry.get("mcp_service") or {}
                registered = service.get("runtime_revision") if isinstance(service, dict) else None
                controller = remote._remote_mcp_runtime_revision()
                def fingerprint(value):
                    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{24}", value) else "unknown"
                status = shlex.join(["./sb", "remote", "service", "status", args.remote, "--json"])
                raise remote_local_images.RemoteLocalImageError(
                    "remote_runtime_revision_mismatch",
                    f"Identity refused before archive transfer: registered {fingerprint(registered)}, "
                    f"controller {fingerprint(controller)}, live unknown through this error; inspect with `{status}`. "
                    "Use a compatible reviewed controller; runtime adoption needs owner approval. "
                    "Retry the same receipt after reconciliation; bypass none.") from None
            result = remote_local_images.push_receipt(
                args.remote, args.receipt, timeout=timeout,
                artifact_timeout=artifact_timeout,
                machine_identity=machine_identity,
                registered_host_digest=registered_host_digest(entry, args.remote, home),
                progress=progress, entry=entry, upload_streams=upload_streams)
        payload = {"ok": True, "action": "push-local", "remote": args.remote,
                   "receipt_digest": result["receipt"]["receipt_digest"],
                   "remote_receipt_digest": result["remote_receipt_digest"],
                   "loaded": result["loaded"], "skipped": result["skipped"],
                   "transferred_bundles": result.get("transferred_bundles", []),
                   "transferred_bytes": result.get("transferred_bytes", 0)}
        if result["receipt"]["schema"] == local_images.RECEIPT_SCHEMA_V2:
            payload["reservation_cleanup_pending"] = result.get("reservation_cleanup_pending", False)
            payload["upload"] = result.get("upload")
    except RemoteJobAdmissionError as exc:
        if args.json:
            print(json.dumps(exc.to_payload(remote=args.remote, operation="push-local"),
                             sort_keys=True))
            raise SystemExit(1)
        die(str(exc))
    except (local_images.LocalImageError, remote_local_images.RemoteLocalImageError) as exc:
        if isinstance(exc, remote_local_images.RemoteLocalImageError) and exc.failure is not None:
            from sandbox.transports.chunk_failures import public_failure, render_failure
            payload = public_failure(exc, receipt=args.receipt, remote=args.remote, streams=upload_streams)
            if args.json:
                print(json.dumps(payload, sort_keys=True))
                raise SystemExit(1)
            die(render_failure(payload))
        payload = {"ok": False, "code": exc.code,
                   "message": remote.redact_text(str(exc).split(": ", 1)[-1])[:500]}
        if args.json:
            print(json.dumps(payload, sort_keys=True))
            raise SystemExit(1)
        die(payload["message"])
    except Exception:
        # An unexpected client failure may occur after remote writes. Never
        # claim a clean failure or expose exception text containing inputs.
        payload = {"ok": False, "code": "local_images_transfer_unknown",
                   "message": "Local image transfer outcome is unknown; re-observe the same receipt."}
        if args.json:
            print(json.dumps(payload, sort_keys=True))
            raise SystemExit(1)
        die(payload["message"])
    _emit(payload, args.json)


def _declared_secret_sources(validated: dict) -> set[str]:
    mappings = {**validated["secrets"]["required"], **validated["secrets"]["generated"]}
    sources = set(mappings.values())
    basic_auth = validated.get("basic_auth") or {}
    if basic_auth:
        sources.add(basic_auth["password_secret"])
    return sources


def _generate_missing_secrets(validated: dict, missing) -> list[str]:
    """Create the declared generated secrets among ``missing``; return their names."""
    wanted = sorted(set(validated["secrets"]["generated"].values()) & set(missing))
    if not wanted:
        return []
    with personal_secrets.hosting_binding_broker_lock():
        # ``missing`` was read without the lock: another run may have created one since.
        created = [key for key in wanted if not personal_secrets.resolve_secret(key)]
        for key in created:
            personal_secrets.write_secret(key, personal_secrets.generate_secret())
    return created


def _cmd_host_secrets(validated: dict, args) -> None:
    from sandbox.hosting.secret_resolution import HostingSecretRefusal, resolve_provider_values

    set_key = getattr(args, "set_secret", None)
    if set_key:
        if set_key in validated["secrets"].get("provider_profiles", {}):
            raise HostingSecretRefusal(
                "hosting_secret_profile_denied", "provider-backed items cannot be set through host secrets")
        declared = _declared_secret_sources(validated)
        if set_key not in declared:
            die(f"'{set_key}' is not declared by this hosting environment")
    provider_values = resolve_provider_values(validated)
    values, missing = _secret_status(validated, provider_values=provider_values)
    if set_key:
        value = getpass(f"Value for {set_key}: ")
        if not value:
            die("secret value cannot be empty")
        personal_secrets.write_secret(set_key, value)
        values[set_key] = value
        missing = [key for key in missing if key != set_key]
    if getattr(args, "generate_secrets", False):
        _generate_missing_secrets(validated, missing)
        values, missing = _secret_status(validated, provider_values=provider_values)
    result = {
        "ok": not missing,
        "project": validated["project"],
        "environment": validated["environment"],
        "required": sorted(_declared_secret_sources(validated)),
        "present": sorted(values),
        "missing": missing,
    }
    if args.json:
        print(json.dumps(result))
    else:
        print(f"{result['project']} / {result['environment']}")
        print("  present: " + (", ".join(result["present"]) or "none"))
        print("  missing: " + (", ".join(result["missing"]) or "none"))


# Markers that identify the line a remote command actually failed on. Compose
# writes build progress to stderr, so the head of the stream is noise; without
# this the reported error is a list of "Image ... Building" lines.
_FAILURE_MARKERS = (
    "failed to solve", "ERROR:", "error:", "error during connect",
    "no such file or directory", "permission denied", "not found",
)

# BuildKit's snapshotter metadata can retain an active snapshot entry whose
# on-disk directory is gone. Every cache-reusing build then fails to stat it,
# with the same snapshot id every run. `docker builder prune` does not clear
# this -- it lives in containerd-overlayfs/metadata_v2.db, not cache.db.
_STALE_SNAPSHOT_MARKER = "failed to stat active key during commit"
_HOST_APPLY_ROLLBACK_RESERVE_MB = 32
_CADDY_LOCK_WAIT_SECONDS = 30
_CADDY_PHASE_TIMEOUT_SECONDS = 30
_CADDY_TRANSACTION_TIMEOUT_SECONDS = 150
_CADDY_LOCK_PATH = "/run/lock/sandbox-hosting-caddy.lock"
# Serialises port recheck + compose up between targets (_locked_host_compose_up).
_COMPOSE_PUBLISH_LOCK_PATH = "/run/lock/sandbox-hosting-compose-publish.lock"


def _remote_failure_message(text: str, limit: int = 2000) -> str:
    """Report the decisive failure line rather than the head of the stream."""
    from sandbox.hosting.apply_output import redact_owner_diagnostic
    text = remote.redact_text(redact_owner_diagnostic(text or ""))
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "remote command failed"
    decisive = [line for line in lines if any(marker in line for marker in _FAILURE_MARKERS)]
    message = "\n".join(decisive[-6:] if decisive else lines)
    if len(message) > limit:
        # Truncate the head: the cause lands at the tail of a build log.
        message = "... " + message[-(limit - 4):]
    return message


class HostRemoteCommandFailed(RuntimeError):
    """A remote command exited non-zero: a known result, not an uncertain one."""

    def __init__(self, message: str, *, phase: str, exit_code: int,
                 kill_evidence: dict | None = None):
        super().__init__(message)
        self.phase = phase
        self.exit_code = exit_code
        self.kill_evidence = kill_evidence


class HostComposePublishBusy(HostRemoteCommandFailed):
    """Another target's compose up held the publish lock for the whole wait.

    Nothing ran; the apply exits ports.LOCK_BUSY_EXIT so a follow retries it.
    """

    code = "hosting_compose_publish_busy"


def _run_locked_compose_up(entry, command, **kwargs):
    """_remote_checked for a _locked_host_compose_up command, naming a busy lock."""
    from sandbox.hosting import ports
    from sandbox.remote_network.override import classify_create_failure
    try:
        return _remote_checked(entry, command, **kwargs)
    except HostRemoteCommandFailed as exc:
        if exc.exit_code != ports.LOCK_BUSY_EXIT:
            if classify_create_failure(str(exc)):
                raise hosting.HostingRefusal(
                    "range_network_collision", "Docker refused the network subnet; "
                    "inspect the host's network-range list before retrying") from None
            raise
        raise HostComposePublishBusy(
            "hosting_compose_publish_busy: another target's compose up held the server's "
            "compose-publish lock for the whole wait; nothing ran, retry the apply",
            phase="compose_publish_wait", exit_code=exc.exit_code) from None


# Phases that only build images (or never started). A failure here changes
# nothing the running deployment depends on, so the delivery can be recorded
# as failed outright.
_PRE_EFFECT_PHASES = frozenset({"initializer_build", "compose_build", "compose_publish_wait"})
_SSH_TRANSPORT_EXIT = 255


def _decode_timeout_output(value: object) -> str:
    """Normalize partial ``TimeoutExpired`` output without leaking bytes repr."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value or "").strip()


def _logged_remote_command(command: str, log_path: str, *, phase: str = "unclassified") -> str:
    """Tee a named remote phase to a protected apply log while preserving rc."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", phase):
        raise ValueError("invalid apply-log phase")
    log = shlex.quote(log_path)
    status = f"{log}.status.$$"
    return (
        "set +e; "
        f"{{ printf '[Sandbox] apply phase=%s event=started at=%s\\n' {shlex.quote(phase)} \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"; {command}; "
        "rc=$?; printf '[Sandbox] apply phase=%s event=finished at=%s exit=%s\\n' "
        f"{shlex.quote(phase)} \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\" \"$rc\"; "
        f"printf '%s' \"$rc\" > {status}; exit \"$rc\"; }} "
        f"2>&1 | tee -a {log}; "
        f"rc=$(cat {status} 2>/dev/null || printf '125'); rm -f {status}; exit \"$rc\""
    )



def _marked_remote_command(command: str, log_path: str, *, phase: str) -> str:
    """Write start/finish markers for a phase whose stdout must stay clean."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", phase):
        raise ValueError("invalid apply-log phase")
    log = shlex.quote(log_path)
    stamp = "\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\""
    return (
        "set +e; "
        f"printf '[Sandbox] apply phase=%s event=started at=%s\\n' {shlex.quote(phase)} {stamp} >> {log}; "
        f"out=$({command}); rc=$?; "
        f"printf '[Sandbox] apply phase=%s event=finished at=%s exit=%s\\n' {shlex.quote(phase)} {stamp} \"$rc\" >> {log}; "
        "printf '%s' \"$out\"; exit \"$rc\""
    )

# Build, compose, and init phases where a SIGKILL (137 / -9) is worth a
# bounded memory probe. Other remote calls keep the bare failure.
_KILL_CLASSIFIED_PHASES = frozenset({
    "initializer_build", "compose_build", "compose_recreate", "compose_converge",
    "initializer_run", "runtime_start",
})
_KILL_EXIT_CODES = frozenset({137, -9})
_KILL_PROBE_TIMEOUT = 30
_OOM_OUTPUT_PATTERN = re.compile(r"out of memory|\boom[-_ ]?kill|OOMKilled", re.IGNORECASE)
# One read-only command: this Compose project's exited/dead containers with
# State.OOMKilled (other projects on the host must not be blamed), a
# time-bounded kernel OOM-killer count (journal first, dmesg as a fallback;
# both may be denied without sudo, which reports "unavailable"), and three
# /proc/meminfo fields. Nothing here writes, signals, or reads env/config.
_KILL_PROBE_SCRIPT = r"""set +e
ids=
if [ -n "$1" ]; then
  ids=$( { timeout 8 docker ps -aq --filter "label=com.docker.compose.project=$1" --filter status=exited
           timeout 8 docker ps -aq --filter "label=com.docker.compose.project=$1" --filter status=dead; } 2>/dev/null | head -n 50)
fi
if [ -n "$ids" ]; then
  timeout 8 docker inspect --format '{{.Name}} {{.State.OOMKilled}}' $ids 2>/dev/null \
    | awk '$2=="true"{sub(/^\//,"",$1); print "oom_container " $1}' | head -n 5
fi
pat='out of memory|oom-kill|killed process'
if out=$(timeout 5 journalctl -k --since '-30min' --no-pager -q 2>/dev/null); then
  printf 'kernel_source journal\nkernel_oom %s\n' "$(printf '%s\n' "$out" | grep -ciE "$pat")"
elif out=$(timeout 5 dmesg 2>/dev/null); then
  printf 'kernel_source dmesg\nkernel_oom %s\n' "$(printf '%s\n' "$out" | tail -n 300 | grep -ciE "$pat")"
else
  echo 'kernel_source unavailable'
fi
awk '/^(MemTotal|MemAvailable|SwapFree):/{sub(":","",$1); print "mem " $1 " " $2}' /proc/meminfo 2>/dev/null
exit 0"""


def _parse_kill_probe(raw: str, output_tail: str) -> dict:
    """Turn bounded probe lines into a classification; ignore anything else."""
    containers: list[str] = []
    memory: dict[str, int] = {}
    kernel_source = "unavailable"
    kernel_oom = 0
    for line in (raw or "").splitlines()[:64]:
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_container" and re.fullmatch(
                r"[A-Za-z0-9_.-]{1,128}", parts[1]) and len(containers) < 5:
            containers.append(parts[1])
        elif len(parts) == 2 and parts[0] == "kernel_source" and parts[1] in {
                "journal", "dmesg", "unavailable"}:
            kernel_source = parts[1]
        elif len(parts) == 2 and parts[0] == "kernel_oom" and parts[1].isdigit():
            kernel_oom = min(int(parts[1]), 1_000_000)
        elif len(parts) == 3 and parts[0] == "mem" and parts[1] in {
                "MemTotal", "MemAvailable", "SwapFree"} and parts[2].isdigit():
            memory[parts[1]] = int(parts[2])
    if containers or _OOM_OUTPUT_PATTERN.search(output_tail or ""):
        classification = "container_oom"
    elif kernel_oom > 0:
        classification = "host_memory_pressure"
    else:
        classification = "process_killed"
    return {
        "classification": classification,
        "oom_containers": containers,
        "kernel_source": kernel_source,
        "kernel_oom_lines": kernel_oom,
        "memory_kb": memory,
    }


def _kill_evidence_summary(evidence: dict) -> str:
    parts = [f"kill_classification={evidence['classification']}"]
    if evidence.get("oom_containers"):
        parts.append("oom_containers=" + ",".join(evidence["oom_containers"]))
    parts.append(f"kernel_source={evidence.get('kernel_source', 'unavailable')}")
    for key in ("MemTotal", "MemAvailable", "SwapFree"):
        if key in evidence.get("memory_kb", {}):
            parts.append(f"{key}={evidence['memory_kb'][key]}kB")
    return " ".join(parts)


_COMPOSE_PROJECT_ARG = re.compile(
    r"(?:\s-p|\s--project-name)[ =]'?(sandbox-host-[A-Za-z0-9_.-]+)")


def _classify_remote_kill(entry: dict, output_tail: str,
                          log_path: str | None, phase: str,
                          command: str = "") -> dict:
    """Best-effort OOM classification; never raises into the failure path."""
    match = _COMPOSE_PROJECT_ARG.search(command)
    project = match.group(1) if match else ""
    try:
        result = remote.ssh_run(
            entry,
            f"timeout {_KILL_PROBE_TIMEOUT - 5} sh -c "
            f"{shlex.quote(_KILL_PROBE_SCRIPT)} kill-probe {shlex.quote(project)}",
            timeout=_KILL_PROBE_TIMEOUT,
        )
        if result.returncode != 0:
            raise RuntimeError("kill probe failed")
        evidence = _parse_kill_probe(result.stdout or "", output_tail)
    except Exception:  # noqa: BLE001 - the original failure must win
        evidence = {"classification": "classification_unavailable",
                    "oom_containers": [], "kernel_source": "unavailable",
                    "kernel_oom_lines": 0, "memory_kb": {}}
    if log_path:
        try:
            remote.ssh_run(entry, (
                "printf '[Sandbox] apply phase=%s event=kill_classification at=%s %s\\n' "
                f"{shlex.quote(phase)} \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\" "
                f"{shlex.quote(_kill_evidence_summary(evidence))} "
                f">> {shlex.quote(log_path)}"
            ), timeout=15)
        except Exception:  # noqa: BLE001 - logging is best effort
            pass
    return evidence


def _remote_checked(entry: dict, command: str, timeout: int = 180, *,
                   progress=None, log_path: str | None = None,
                   log_phase: str = "unclassified", input_data=None,
                   private_output: bool = False) -> str:
    if input_data is not None and (progress is not None or log_path):
        raise ValueError("a streamed remote command cannot take input")
    from sandbox.hosting import apply_output
    owner_logged = bool(log_path) and is_owner_target(entry)
    protected = apply_output.protects_direct(entry)
    if log_path and not owner_logged and not protected:
        command = _logged_remote_command(command, log_path, phase=log_phase)
    if protected and progress is not None:
        observer = progress
        progress = lambda line: observer(apply_output.redact_owner_diagnostic(line))  # noqa: E731
    try:
        if owner_logged:
            result = apply_output.run_owner_logged(entry, command, log_path, log_phase,
                                                   timeout=timeout, progress=progress)
        elif protected and log_path:
            result = apply_output.run_direct_logged(entry, command, log_path, log_phase,
                                                    timeout=timeout, progress=progress)
        elif progress is not None or log_path:
            result = remote.ssh_stream(entry, command, timeout=timeout,
                                       on_line=progress)
        else:
            # A byte cap can split a UTF-8 sequence. Ask for raw output
            # and decode after checking that the command succeeded.
            if private_output and input_data is None:
                input_data = b""
            stdin = {} if input_data is None else {"input_data": input_data}
            result = remote.ssh_run(entry, command, timeout=timeout, **stdin)
    except subprocess.TimeoutExpired as exc:
        if private_output:
            raise RuntimeError(f"remote log read timed out after {timeout} seconds") from None
        partial = "\n".join(
            value for value in (
                _decode_timeout_output(getattr(exc, "stdout", None)),
                _decode_timeout_output(getattr(exc, "stderr", None)),
            ) if value
        )
        detail = _remote_failure_message(partial)
        suffix = f"; partial output:\n{detail}" if detail != "remote command failed" else ""
        raise RuntimeError(
            f"remote command timed out after {timeout} seconds{suffix}"
        ) from None
    if private_output and result.returncode:
        if result.returncode == 44:
            raise RuntimeError("apply log unavailable: protected file is absent or unreadable")
        raise RuntimeError(f"remote log read failed (exit {result.returncode})")
    if result.returncode == _SSH_TRANSPORT_EXIT and not is_owner_target(entry):
        # ssh's own failure code: the link dropped, so the remote phase may
        # still have finished. Never report this as a known command failure.
        raise RuntimeError(
            f"SSH connection lost during remote phase {log_phase} (exit 255); "
            "the remote command may have completed. Check the phase markers with "
            "`sb host logs --apply-log` before retrying.\nlast output:\n"
            + _remote_failure_message(result.stderr or result.stdout, limit=800)
        )
    if result.returncode != 0:
        message = _remote_failure_message(result.stderr or result.stdout)
        evidence = None
        if (result.returncode in _KILL_EXIT_CODES
                and log_phase in _KILL_CLASSIFIED_PHASES):
            tail = "\n".join((result.stderr or result.stdout or "").splitlines()[-40:])
            evidence = _classify_remote_kill(entry, tail, log_path, log_phase, command)
            message = f"{message}\n{_kill_evidence_summary(evidence)}"
        raise HostRemoteCommandFailed(
            message, phase=log_phase, exit_code=result.returncode,
            kill_evidence=evidence,
        )
    if private_output and isinstance(result.stdout, bytes):
        return result.stdout.decode("utf-8", "replace")
    return result.stdout or ""


def _disk_free_mb(value: object) -> int | None:
    """Return a bounded integer disk metric without accepting booleans or floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 1_000_000_000 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if 0 <= parsed <= 1_000_000_000 else None
    return None


def _remote_disk_free_mb(entry: dict, home: str) -> int:
    """Read free space for the filesystem containing the Sandbox home.

    Provisioned remotes expose the authenticated diagnostics endpoint. The SSH
    ``df`` fallback keeps hosting usable for older SSH-only registrations, while
    still failing closed if neither read-only observation path works.
    """
    diagnostics_error = None
    if remote.control_ready(entry):
        try:
            diagnostics = remote.remote_diagnostics(entry)
            free = _disk_free_mb(diagnostics.get("disk_free_mb"))
            if free is not None:
                return free
            diagnostics_error = "remote diagnostics omitted disk_free_mb"
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            diagnostics_error = str(exc) or type(exc).__name__
    if is_owner_target(entry) or entry.get("ssh"):
        result = remote.ssh_run(
            entry,
            f"set -eu; df -Pm {shlex.quote(home)} | awk 'NR == 2 {{print $4; exit}}'",
            timeout=30,
        )
        if result.returncode == 0:
            free = _disk_free_mb((result.stdout or "").strip())
            if free is not None:
                return free
        ssh_error = _remote_failure_message(result.stderr or result.stdout)
        if diagnostics_error:
            raise hosting.HostingError(
                f"could not read remote disk availability ({diagnostics_error}; {ssh_error})"
            )
        raise hosting.HostingError(f"could not read remote disk availability ({ssh_error})")
    if diagnostics_error:
        raise hosting.HostingError(f"could not read remote disk availability ({diagnostics_error})")
    raise hosting.HostingError("host apply requires a provisioned remote disk diagnostic")


def _prepare_host_apply(entry: dict, home: str, validated: dict) -> str | None:
    """Reject low-disk applies and reserve rollback space before mutation.

    The reservation is released on success and before rollback. Deleting it
    first gives Caddy/DNS rollback a bounded amount of filesystem headroom even
    when a Compose build consumes the remaining space after preflight.
    """
    # Empty entries are used by offline unit tests and fail later on their first
    # real remote operation. Every registered remote has one of these identities.
    if not entry or not (is_owner_target(entry) or entry.get("ssh") or remote.control_ready(entry)):
        return None
    minimum = int(validated["deploy"].get("min_free_disk_mb", 1024))
    free = _remote_disk_free_mb(entry, home)
    required = minimum + _HOST_APPLY_ROLLBACK_RESERVE_MB
    if free < required:
        raise hosting.HostingError(
            f"insufficient remote disk for host apply: {free} MiB free, "
            f"requires at least {required} MiB (including rollback reserve)"
        )
    reservation = (
        f"{home}/.sandbox/host-apply-"
        f"{validated['project']}-{validated['environment']}.rollback.reserve"
    )
    parent = str(__import__("posixpath").dirname(reservation))
    command = (
        f"set -eu; mkdir -p {shlex.quote(parent)}; "
        f"if command -v fallocate >/dev/null 2>&1 && "
        f"fallocate -l {_HOST_APPLY_ROLLBACK_RESERVE_MB}M {shlex.quote(reservation)}; then :; "
        f"else dd if=/dev/zero of={shlex.quote(reservation)} "
        f"bs=1048576 count={_HOST_APPLY_ROLLBACK_RESERVE_MB} conv=fsync status=none; fi; "
        f"chmod 0600 {shlex.quote(reservation)}"
    )
    _remote_checked(entry, command, timeout=60)
    return reservation


def _release_host_apply_reservation(entry: dict, reservation: str | None) -> None:
    if reservation:
        _remote_checked(entry, f"rm -f {shlex.quote(reservation)}", timeout=30)


def _remote_basic_auth_hash(entry: dict, password: str) -> str:
    """Hash a Basic Auth password on the remote without placing it in argv."""
    result = remote.ssh_run(entry, "caddy hash-password", timeout=60,
                            input_data=password + "\n")
    value = (result.stdout or "").strip()
    if result.returncode != 0 or not value or "\n" in value or not value.startswith("$"):
        raise RuntimeError("remote Caddy could not generate the Basic Auth password hash")
    return value


def _write_remote_text(entry: dict, path: str, text: str, mode: str = "0600") -> None:
    from sandbox.hosting.runtime_file_writer import PROGRAM
    if mode not in {"0600", "0644"}:
        raise hosting.HostingError("runtime file mode is invalid")
    payload = text.encode()
    if len(payload) > 16 * 1024 * 1024:
        raise hosting.HostingError("runtime file is too large")
    frame = len(payload).to_bytes(8, "big") + payload
    command = shlex.join(["python3", "-c", PROGRAM, path, mode])
    if is_owner_target(entry):
        result = entry.process(command, timeout=30, input_data=frame)
    else:
        result = remote.ssh_run(entry, command, timeout=30, input_data=frame)
    try:
        receipt = json.loads(result.stdout)
    except (ValueError, TypeError):
        receipt = None
    if (result.returncode == 1 and isinstance(receipt, dict)
            and set(receipt) == {"ok", "status"} and receipt["ok"] is False
            and receipt["status"] == "not_published"):
        # This completed invocation did not replace its destination. Earlier
        # effects and any existing unknown-completion fence remain unchanged.
        raise hosting.HostingError("runtime file publication refused before replacement")
    if (result.returncode or not isinstance(receipt, dict) or receipt.get("ok") is not True
            or not isinstance(receipt.get("status"), str)
            or receipt.get("status") not in {"already_current", "published"}):
        # Retain only fixed receipt metadata in the original job's error. Raw
        # output may contain interpreter diagnostics or intended-recipient data.
        receipt_hint = ("empty" if result.stdout in (None, "", b"") else
                        "invalid_json" if receipt is None else "invalid_shape")
        if (isinstance(receipt, dict) and set(receipt) == {"ok", "status"}
                and type(receipt["ok"]) is bool
                and isinstance(receipt["status"], str)
                and receipt["status"] in {"already_current", "published", "not_published", "publication_unknown"}):
            receipt_hint = receipt["status"]
        exit_hint = (str(result.returncode) if type(result.returncode) is int
                     and -255 <= result.returncode <= 255 else "unavailable")
        if is_owner_target(entry):
            from sandbox.hosting.server_cli_target import withhold_owner_completion
            withhold_owner_completion(entry)
        raise hosting.HostingError(
            "runtime file publication unavailable; "
            f"writer_exit={exit_hint}; writer_receipt={receipt_hint}; "
            "preserve the original operation before recovery")


def _compose_prefix(validated: dict, source_dir: str, override_path: str, env_path: str) -> str:
    parts = [f"SANDBOX_HOST_ENV_FILE={env_path}", "docker", "compose", "--env-file", env_path,
             "-p", hosting.compose_project_name(validated)]
    for file_name in validated["compose"]["files"]:
        parts.extend(["-f", str(__import__("pathlib").Path(source_dir) / file_name)])
    parts.extend(["-f", override_path])
    return " ".join(shlex.quote(part) for part in parts)


def _caddy_transaction_command(path: str, temporary: str | None, digest: str,
                               *, operation: str, remove: bool, force: bool = False) -> str:
    """Build one locked Caddy transaction with bounded observable phases.

    One remote shell owns the host-global flock for the entire fragment
    install, aggregate validation, reload, and service observation sequence.
    Keeping the phases in one session prevents another host apply from
    interleaving between validation and reload while each external command is
    still independently bounded by ``timeout``.
    """
    # force (spec 081 private closure): validate and reload even when the file already
    # matches, so a fragment a failed earlier reload left loaded is unloaded too.
    # Without it the script is byte-identical to the one every other caller runs.
    force_arg = "force_reload=${6:-0}\n" if force else ""
    noop_guard = ' && [ "$force_reload" != 1 ]' if force else ""
    script = f"""set -eu
path=$1
temporary=$2
desired_digest=$3
operation=$4
remove_fragment=$5
{force_arg}phase() {{
  printf '[Sandbox] caddy phase=%s state=%s digest=%s\\n' "$1" "$2" "$desired_digest"
}}
finish() {{
  rc=$?
  if [ "$rc" -ne 0 ] && [ "$operation" = rollback ]; then
    phase rollback rollback_incomplete
  fi
  trap - EXIT
  exit "$rc"
}}
trap finish EXIT
install -d -m 0755 /etc/caddy/conf.d
import_changed=0
if [ ! -f /etc/caddy/Caddyfile ]; then
  printf '%s\\n' 'import /etc/caddy/conf.d/*.caddy' > /etc/caddy/Caddyfile
  import_changed=1
elif ! grep -q 'import /etc/caddy/conf.d/\\*.caddy' /etc/caddy/Caddyfile; then
  printf '\\n%s\\n' 'import /etc/caddy/conf.d/*.caddy' >> /etc/caddy/Caddyfile
  import_changed=1
fi
current_digest=absent
if [ -f "$path" ]; then
  current_digest=$(sha256sum "$path" | awk '{{print $1}}')
fi
if [ "$remove_fragment" = 1 ]; then
  desired_state=absent
else
  desired_state=$desired_digest
fi
if [ "$current_digest" = "$desired_state" ]; then
  phase digest unchanged
else
  phase digest changed
fi
if [ "$current_digest" = "$desired_state" ] && [ "$import_changed" = 0 ]{noop_guard}; then
  if [ "$temporary" != - ]; then rm -f "$temporary"; fi
  if [ "$operation" = apply ]; then
    phase noop unchanged
  fi
  if ! timeout {_CADDY_PHASE_TIMEOUT_SECONDS} systemctl is-active --quiet caddy; then
    phase observe failed
    exit 72
  fi
  phase observe active
  if [ "$operation" = rollback ]; then
    phase rollback rollback_complete
  fi
  exit 0
fi
if [ "$remove_fragment" = 1 ]; then
  rm -f "$path"
else
  install -m 0644 "$temporary" "$path"
  rm -f "$temporary"
fi
phase install passed
if ! timeout {_CADDY_PHASE_TIMEOUT_SECONDS} caddy validate --config /etc/caddy/Caddyfile; then
  phase validate failed
  exit 70
fi
phase validate passed
if ! timeout {_CADDY_PHASE_TIMEOUT_SECONDS} systemctl reload caddy; then
  phase reload failed
  exit 71
fi
phase reload passed
if ! timeout {_CADDY_PHASE_TIMEOUT_SECONDS} systemctl is-active --quiet caddy; then
  phase observe failed
  exit 72
fi
phase observe active
if [ "$operation" = apply ]; then
  phase complete changed
else
  phase rollback rollback_complete
fi
"""
    temporary_value = temporary or "-"
    return (
        "set -eu; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        "$SUDO install -d -m 0755 /run/lock; "
        f"$SUDO flock -w {_CADDY_LOCK_WAIT_SECONDS} {shlex.quote(_CADDY_LOCK_PATH)} "
        f"sh -c {shlex.quote(script)} sandbox-caddy "
        f"{shlex.quote(path)} {shlex.quote(temporary_value)} {shlex.quote(digest)} "
        f"{shlex.quote(operation)} {'1' if remove else '0'}"
        + (" 1" if force else "")
    )


def _configure_host_caddy(entry: dict, name: str, content: str,
                          previous: str | None = None, *,
                          log_path: str | None = None) -> dict:
    path = f"/etc/caddy/conf.d/{name}.caddy"
    digest = hashlib.sha256(content.encode()).hexdigest()
    temporary = f"/tmp/{name}.{digest}.caddy"
    _write_remote_text(entry, temporary, content, "0644")
    output = _remote_checked(
        entry,
        _caddy_transaction_command(
            path, temporary, digest, operation="apply", remove=False,
        ),
        timeout=_CADDY_TRANSACTION_TIMEOUT_SECONDS,
        log_path=log_path,
        log_phase="edge_caddy_apply",
    )
    state = "unchanged" if "phase=noop state=unchanged" in output else "changed"
    return {"state": state, "digest": digest}


def _restore_host_caddy(entry: dict, name: str, previous: str | None, *,
                        log_path: str | None = None) -> dict:
    path = f"/etc/caddy/conf.d/{name}.caddy"
    digest = "absent"
    temporary = None
    if previous is not None:
        digest = hashlib.sha256(previous.encode()).hexdigest()
        temporary = f"/tmp/{name}.rollback.{digest}.caddy"
        _write_remote_text(entry, temporary, previous, "0644")
    try:
        _remote_checked(
            entry,
            _caddy_transaction_command(
                path, temporary, digest, operation="rollback",
                remove=previous is None,
            ),
            timeout=_CADDY_TRANSACTION_TIMEOUT_SECONDS,
            log_path=log_path,
            log_phase="rollback_caddy_restore",
        )
    except Exception as exc:
        raise hosting.HostingError(f"rollback_incomplete: Caddy restore failed: {exc}") from exc
    return {"state": "rollback_complete", "digest": digest}


def _read_remote_strict(entry: dict, path: str) -> str | None:
    """A remote file's text, or None only when it is confirmed absent; else raises."""
    from sandbox.hosting.front_door import exact_read
    result = remote.ssh_run(entry, exact_read.command(path), timeout=30)
    if result.returncode == 0:
        try:
            return exact_read.decode(result.stdout)
        except exact_read.ExactReadError as exc:
            raise hosting.HostingError(f"route state unknown: {path} could not be read: {exc}") from None
    if result.returncode == exact_read.ABSENT_EXIT:
        return None
    raise hosting.HostingError(f"route state unknown: {path} could not be read (exit {result.returncode})")


def _reconcile_host_caddy(entry: dict, name: str, keep: str, *,
                          log_path: str | None = None) -> dict:
    """Install ``keep`` with a forced validate and reload (Caddy's reload is synchronous
    and fails when the new configuration does not load)."""
    path = f"/etc/caddy/conf.d/{name}.caddy"
    digest = hashlib.sha256(keep.encode()).hexdigest()
    temporary = f"/tmp/{name}.close.{digest}.caddy"
    _write_remote_text(entry, temporary, keep, "0644")
    _remote_checked(
        entry,
        _caddy_transaction_command(path, temporary, digest, operation="apply",
                                   remove=False, force=True),
        timeout=_CADDY_TRANSACTION_TIMEOUT_SECONDS,
        log_path=log_path,
        log_phase="edge_caddy_private_closure",
    )
    return {"state": "reconciled", "digest": digest}


def _read_remote_optional(entry: dict, path: str) -> str | None:
    from sandbox.hosting.front_door import exact_read
    result = remote.ssh_run(entry, exact_read.command(path), timeout=30)
    if result.returncode != 0:
        return None
    try:
        return exact_read.decode(result.stdout)
    except exact_read.ExactReadError as exc:
        raise hosting.HostingError(f"route state unknown: {path} could not be read: {exc}") from None


def _origin_certificate(entry: dict, validated: dict, runtime: dict, state_entry: dict,
                        client: cloudflare.Client, home: str) -> tuple[str, str, dict]:
    name = f"sandbox-host-{validated['project']}-{validated['environment']}"
    base = f"/etc/caddy/certs/{name}"
    cert_path, key_path, csr_path = f"{base}/origin.pem", f"{base}/origin.key", f"{base}/origin.csr"
    certificate = state_entry.get("certificate") if isinstance(state_entry, dict) else None
    present = remote.ssh_run(entry, f"test -s {shlex.quote(cert_path)} -a -s {shlex.quote(key_path)}", timeout=30)
    if present.returncode == 0:
        return cert_path, key_path, certificate or {"id": None, "hostnames": runtime["certificate_hostnames"]}
    primary = next(route["hostname"] for route in validated["routes"] if route.get("primary"))
    from sandbox.hosting.front_door import exact_read as _exact
    command = (
        "set -e; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"$SUDO install -d -o root -g caddy -m 0750 {shlex.quote(base)}; "
        f"if [ ! -s {shlex.quote(key_path)} ]; then $SUDO openssl ecparam -name prime256v1 -genkey -noout -out {shlex.quote(key_path)}; $SUDO chown root:caddy {shlex.quote(key_path)}; $SUDO chmod 0640 {shlex.quote(key_path)}; fi; "
        f"$SUDO openssl req -new -key {shlex.quote(key_path)} -subj {shlex.quote('/CN=' + primary)} -out {shlex.quote(csr_path)}; "
        f"$SUDO sh -c {shlex.quote(_exact.SCRIPT)} sandbox-read {shlex.quote(csr_path)}"
    )
    try:
        # Byte for byte: the redacting owner channel can rewrite base64 PEM text.
        csr = _exact.decode(_remote_checked(entry, command, timeout=60))
    except _exact.ExactReadError as exc:
        raise hosting.HostingError(f"origin CSR could not be read: {exc}") from None
    issued = client.create_origin_certificate(csr, runtime["certificate_hostnames"])
    certificate_text = issued.get("certificate")
    if not isinstance(certificate_text, str) or not certificate_text.strip():
        raise cloudflare.CloudflareError("Cloudflare did not return an Origin CA certificate")
    temporary = f"/tmp/{name}-origin.pem"
    _write_remote_text(entry, temporary, certificate_text, "0644")
    _remote_checked(entry, (
        "if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"$SUDO install -o root -g caddy -m 0644 {shlex.quote(temporary)} {shlex.quote(cert_path)}; rm -f {shlex.quote(temporary)}"
    ))
    return cert_path, key_path, {"id": issued.get("id"), "hostnames": runtime["certificate_hostnames"]}


class _CaddyHostEdge:
    """Host edge on a Caddy front door: the historical path, call for call.

    Every method delegates to the pre-existing helper with the same arguments in
    the same order, so a Caddy remote receives byte-identical files and commands.
    """

    mode = "caddy"

    def __init__(self, entry: dict):
        self.entry = entry

    def preflight(self, validated: dict, name: str) -> None:
        return None

    def read_previous(self, name: str) -> str | None:
        return _read_remote_optional(self.entry, f"/etc/caddy/conf.d/{name}.caddy")

    def read_strict(self, name: str) -> str | None:
        return _read_remote_strict(self.entry, f"/etc/caddy/conf.d/{name}.caddy")

    def deny_route(self, validated: dict, runtime: dict, name: str, current: str | None) -> str:
        # Caddy keeps serving TLS for its site addresses itself (managed certificates).
        return hosting.caddyfile({**validated, "route_deny": True}, runtime["loopback_port"])

    def reconcile(self, name: str, keep: str, *, log_path: str | None = None) -> dict:
        return _reconcile_host_caddy(self.entry, name, keep, log_path=log_path)

    def certificate(self, proxied: bool, validated: dict, runtime: dict,
                    state_entry: dict, client, home: str, name: str):
        if proxied:
            return _origin_certificate(self.entry, validated, runtime, state_entry, client, home)
        return None, None, None

    def restorable(self, text: str) -> bool:
        """Spec 084: Caddy's forced reload fails unless the configuration loads."""
        return bool(text)

    def existing_certificate_for_refresh(self, proxied: bool, validated: dict, name: str):
        """Check only (spec 084): the certificate paths the route already uses."""
        if not proxied:
            # Caddy manages these site addresses' certificates itself; the refresh
            # serves exactly the names the installed route serves, so none is added.
            return None, None
        base = f"/etc/caddy/certs/{name}"
        cert_path, key_path = f"{base}/origin.pem", f"{base}/origin.key"
        present = remote.ssh_run(
            self.entry, f"test -s {shlex.quote(cert_path)} -a -s {shlex.quote(key_path)}", timeout=30)
        if present.returncode != 0:
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.CERTIFICATE_MISSING,
                "the route's Cloudflare origin certificate is not on the remote")
        return cert_path, key_path

    def render(self, validated: dict, port: int, cert_path, key_path,
               secret_values: dict) -> str:
        basic_hash = None
        if validated.get("basic_auth"):
            password_secret = validated["basic_auth"]["password_secret"]
            basic_hash = _remote_basic_auth_hash(self.entry, secret_values[password_secret])
        return hosting.caddyfile(validated, port, cert_path, key_path, basic_hash)

    def configure(self, name: str, content: str, previous: str | None, *,
                  log_path: str | None = None) -> dict:
        return _configure_host_caddy(self.entry, name, content, previous, log_path=log_path)

    def after_dns(self, validated: dict, port: int, secret_values: dict, cert_path,
                  certificate, name: str, *, log_path: str | None = None):
        return certificate

    def restore(self, name: str, previous: str | None, *, log_path: str | None = None) -> dict:
        return _restore_host_caddy(self.entry, name, previous, log_path=log_path)


class _NginxHostEdge:
    """Host edge on a host-incumbent nginx (docs/remote-hosting.md, nginx front door)."""

    mode = "nginx"

    def __init__(self, entry: dict):
        from sandbox.hosting.front_door import nginx as nginx_edge
        self.entry = entry
        self.nginx = nginx_edge
        self.features: dict | None = None

    @staticmethod
    def route_name(name: str) -> str:
        return name.removeprefix("sandbox-")

    def preflight(self, validated: dict, name: str) -> None:
        facts = self.nginx.preflight(
            self.entry, declared=[route["hostname"] for route in validated["routes"]],
            own_file=self.nginx.route_file(self.route_name(name)))
        self.features = self.nginx.features(facts)

    def read_previous(self, name: str) -> str | None:
        return self.nginx.read_route(self.entry, self.route_name(name))

    def read_strict(self, name: str) -> str | None:
        return self.nginx.read_route_strict(self.entry, self.route_name(name))

    def deny_route(self, validated: dict, runtime: dict, name: str, current: str | None) -> str:
        """Every name 404, on HTTPS too with whatever certificate the route has.

        A certificate that does not cover a new hostname still keeps the HTTPS listener
        (that name fails TLS rather than reach another server). With no certificate at
        all, a current route that listens on 443 is refused: closing it would hand
        HTTPS for its names to whatever default server the host has.
        """
        route = self.route_name(name)
        paths = self.nginx.existing_certificate(self.entry, route)
        # Conservative: any sign of TLS in an existing route (any listen form, a
        # certificate anywhere, QUIC or HTTP/2) counts as HTTPS to keep closed.
        if paths is None and current is not None and re.search(
                r"443|\bssl\b|ssl_certificate|\bquic\b|\bhttp2\b", current):
            raise hosting.HostingError(
                "private_closure_https_unavailable: the current route may serve HTTPS and "
                "this route has no certificate, so a deny route cannot keep HTTPS closed")
        cert_path, key_path = paths if paths else (None, None)
        return self.nginx.render_host_conf(
            {**validated, "route_deny": True}, runtime["loopback_port"], name=route,
            cert_path=cert_path, key_path=key_path, ipv6=bool(self.entry.get("origin_ipv6")),
            **(self.features or {}))

    def reconcile(self, name: str, keep: str, *, log_path: str | None = None) -> dict:
        return self.nginx.reconcile_route(
            self.entry, self.route_name(name), keep,
            log=lambda output: self._log(log_path, output))

    def certificate(self, proxied: bool, validated: dict, runtime: dict,
                    state_entry: dict, client, home: str, name: str):
        hostnames = list(runtime["certificate_hostnames"])
        route = self.route_name(name)
        if hosting.wildcard_zone(validated):
            return _wildcard_certificate(self.entry, validated, state_entry, client)
        if proxied:
            cert_path, key_path, certificate = self.nginx.ensure_origin_certificate(
                self.entry, route, hostnames, client)
            # A reused certificate reports no id; keep the recorded one so destroy can revoke it.
            prior = state_entry.get("certificate") if isinstance(state_entry, dict) else None
            if (certificate.get("id") is None and isinstance(prior, dict) and prior.get("id")
                    and sorted(prior.get("hostnames") or []) == certificate.get("hostnames")):
                certificate = {**certificate, "id": prior["id"]}
            return cert_path, key_path, certificate
        if self.nginx.public_certificate_present(self.entry, route, hostnames):
            cert_path, key_path = self.nginx.public_paths(route)
            return cert_path, key_path, {"id": None, "hostnames": sorted(hostnames),
                                         "issuer": "public"}
        from sandbox.hosting import login_service as login
        if login.is_private(validated.get("login_service")):
            # Spec 081: a private route keeps HTTPS closed with the certificate it has
            # while after_dns issues one covering the new names; never HTTP only.
            existing = self.nginx.existing_certificate(self.entry, route)
            if existing is not None:
                return existing[0], existing[1], {"id": None, "hostnames": [],
                                                  "issuer": "pending", "pending": True}
        # DNS-only and not issued yet: serve the ACME challenge first, issue
        # after the DNS step points the hostname here (after_dns).
        return None, None, None

    def restorable(self, text: str) -> bool:
        """Spec 084: a forced re-install can prove this route loaded (it has a marker)."""
        return bool(self.nginx.route_marker(text) and self.nginx._probe_host(text))

    def existing_certificate_for_refresh(self, proxied: bool, validated: dict, name: str):
        """Check only (spec 084): a certificate covering every name, never issued here."""
        hostnames = sorted({route["hostname"] for route in validated["routes"]})
        route = self.route_name(name)
        zone = hosting.wildcard_zone(validated)
        if zone:
            from sandbox.hosting.front_door import wildcard_cert
            present = wildcard_cert.certificate_current(self.entry, zone, min_days=0)
            paths = wildcard_cert.paths(zone)
        elif proxied:
            present = self.nginx.origin_certificate_present(self.entry, route, hostnames)
            paths = self.nginx.origin_paths(route)
        else:
            present = self.nginx.public_certificate_present(self.entry, route, hostnames)
            paths = self.nginx.public_paths(route)
        if not present:
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.CERTIFICATE_MISSING,
                "the route has no certificate covering every declared name; a refresh "
                "never issues one")
        return paths

    def render(self, validated: dict, port: int, cert_path, key_path,
               secret_values: dict) -> str:
        if self.features is None:
            self.preflight(validated, f"sandbox-host-{validated['project']}-{validated['environment']}")
        password = None
        if validated.get("basic_auth"):
            password = secret_values[validated["basic_auth"]["password_secret"]]
        name = self.route_name(
            f"sandbox-host-{validated['project']}-{validated['environment']}")
        return self.nginx.render_host_conf(
            validated, port, name=name, cert_path=cert_path, key_path=key_path,
            basic_auth_password=password, ipv6=bool(self.entry.get("origin_ipv6")),
            **(self.features or {}))

    def _log(self, log_path: str | None, output: str) -> None:
        if not log_path or not output:
            return
        lines = [line for line in output.splitlines() if line.startswith("[Sandbox] nginx ")]
        if lines:
            remote.ssh_run(self.entry, f"cat >> {shlex.quote(log_path)}", timeout=30,
                           input_data="\n".join(lines) + "\n")

    def configure(self, name: str, content: str, previous: str | None, *,
                  log_path: str | None = None) -> dict:
        return self.nginx.apply_route(
            self.entry, self.route_name(name), content,
            log=lambda output: self._log(log_path, output))

    def after_dns(self, validated: dict, port: int, secret_values: dict, cert_path,
                  certificate, name: str, *, log_path: str | None = None):
        if cert_path is not None and not (certificate or {}).get("pending"):
            return certificate
        hostnames = [route["hostname"] for route in validated["routes"]]
        cert_path, key_path, certificate = self.nginx.ensure_public_certificate(
            self.entry, self.route_name(name), hostnames)
        content = self.render(validated, port, cert_path, key_path, secret_values)
        self.configure(name, content, None, log_path=log_path)
        return certificate

    def restore(self, name: str, previous: str | None, *, log_path: str | None = None) -> dict:
        try:
            return self.nginx.restore_route(self.entry, self.route_name(name), previous)
        except Exception as exc:
            raise hosting.HostingError(f"rollback_incomplete: nginx restore failed: {exc}") from exc


def _wildcard_refusal(cause: str, message: str) -> hosting.HostingError:
    """A wildcard refusal that carries a ``_WILDCARD_BLOCKERS`` key for ``host plan``."""
    refusal = hosting.HostingError(message)
    refusal.wildcard_cause = cause
    return refusal


def _host_edge_wildcard_front_door(validated: dict, entry: dict) -> None:
    from sandbox.hosting.front_door import front_door_mode
    if hosting.wildcard_zone(validated) and front_door_mode(entry) != "nginx":
        raise _wildcard_refusal("front_door_not_nginx",
                                "front_door_capability_unavailable: cloudflare.dns: wildcard "
                                "needs the nginx front door")


def _host_edge_preflight(validated: dict, entry: dict) -> None:
    """Refuse an nginx-fronted apply before any remote change (Caddy: no call)."""
    from sandbox.hosting.front_door import front_door_mode
    _host_edge_wildcard_front_door(validated, entry)
    if front_door_mode(entry) == "caddy":
        return
    name = f"sandbox-host-{validated['project']}-{validated['environment']}"
    _host_edge(entry).preflight(validated, name)


def _add_front_door_plan(plan: dict, validated: dict, entry: dict) -> None:
    """Add the nginx front-door view to a read-only plan; Caddy plans are unchanged."""
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode
    from sandbox.hosting.front_door import nginx as nginx_edge
    try:
        mode = front_door_mode(entry)
    except FrontDoorError as exc:
        plan["front_door"] = {"mode": None, "error": str(exc)}
        return
    if mode == "caddy":
        return
    name = f"host-{validated['project']}-{validated['environment']}"
    proxied = bool(validated["cloudflare"]["proxied"])
    runtime = plan.get("runtime") or {}
    port = runtime.get("loopback_port") or 18000
    view = {"mode": mode, "route_file": nginx_edge.route_file(name),
            "certificate": "cloudflare-origin-ca" if proxied else "public-certbot",
            "nginx_conf": nginx_edge.render_host_conf(
                validated, port, name=name,
                cert_path=nginx_edge.origin_paths(name)[0] if proxied else nginx_edge.public_paths(name)[0],
                key_path=nginx_edge.origin_paths(name)[1] if proxied else nginx_edge.public_paths(name)[1],
                redact_basic_auth=True, ipv6=bool(entry.get("origin_ipv6")))}
    try:
        facts = nginx_edge.preflight(
            entry, declared=[route["hostname"] for route in validated["routes"]],
            own_file=nginx_edge.route_file(name))
        view["preflight"] = {"ok": True, "nginx_version": facts.get("version")}
    except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        view["preflight"] = {"ok": False, "error": remote.redact_text(str(exc))[:800]}
    plan["front_door"] = view
    if isinstance(plan.get("runtime"), dict):
        plan["runtime"].pop("caddyfile", None)


def _host_edge(entry: dict):
    """Select the host edge adapter from the remote's registered front door."""
    from sandbox.hosting.front_door import HOST_ROUTES, require_capability
    mode = require_capability(entry, HOST_ROUTES)
    return _NginxHostEdge(entry) if mode == "nginx" else _CaddyHostEdge(entry)


def _build_checked(entry: dict, prefix: str, command: str, service_args: str,
                   timeout: int = 900, *, progress=None,
                   log_path: str | None = None,
                   log_phase: str = "unclassified") -> str:
    """Run a building compose command, recovering from a stale BuildKit snapshot.

    A single `--no-cache` build regenerates the affected layer as a valid
    committed snapshot; cache-reusing builds hit the good one afterwards. This
    is preferred over clearing the snapshotter metadata, which needs dockerd
    stopped and so takes every container on the host down with it.
    """
    try:
        return _remote_checked(entry, command, timeout=timeout,
                               progress=progress, log_path=log_path,
                               log_phase=log_phase)
    except RuntimeError as error:
        if _STALE_SNAPSHOT_MARKER not in str(error):
            raise
        message = "stale BuildKit snapshot on the remote; rebuilding without cache"
        if progress is None:
            info(message)
        else:
            progress(message)
        _remote_checked(entry, f"{prefix} build --no-cache {service_args}",
                        timeout=timeout * 2, progress=progress, log_path=log_path,
                        log_phase=log_phase)
        return _remote_checked(entry, command, timeout=timeout,
                               progress=progress, log_path=log_path,
                               log_phase=log_phase)


_BUILD_CONTEXT_WARN_MB = 100


def _build_context_probe_command(source_dir: str, *,
                                 threshold_mb: int = _BUILD_CONTEXT_WARN_MB) -> str:
    """Render a bounded, read-only warning probe for the remote build context.

    The shipped source is the Git commit plus a capped overlay of untracked,
    not-ignored files, so a local `.pnpm-store` or `node_modules` never travels.
    The remote checkout is reset with `git clean -fd` (no `-x`), so ignored
    directories that containers wrote there persist and Docker sends them as
    build context. This lists top-level directories of the source checkout over
    the threshold that `.dockerignore` does not exclude (top-level patterns
    only). It never mutates, never fails the apply (`|| true`), and stops after
    a 20 second walk budget.
    """
    program = "\n".join((
        "import fnmatch,os,sys,time",
        "root=sys.argv[1];limit=int(sys.argv[2])*1048576;end=time.monotonic()+20",
        "if not os.path.isdir(root):raise SystemExit(0)",
        "rules=[]",
        "try:",
        " with open(os.path.join(root,'.dockerignore'),encoding='utf-8',errors='replace') as f:",
        "  for line in f.read(65536).splitlines():",
        "   line=line.strip()",
        "   if not line or line.startswith('#'):continue",
        "   neg=line.startswith('!');line=line[1:] if neg else line",
        "   line=line.lstrip('/')",
        "   while line.startswith('./'):line=line[2:]",
        "   if line.startswith('**/'):line=line[3:]",
        "   for tail in ('/**','/*','/'):",
        "    if line.endswith(tail):line=line[:-len(tail)];break",
        "   if line and '/' not in line:rules.append((neg,line))",
        "except OSError:pass",
        "def ignored(name):",
        " state=False",
        " for neg,pattern in rules:",
        "  if fnmatch.fnmatchcase(name,pattern):state=not neg",
        " return state",
        "def size(top):",
        " total=0",
        " for base,dirs,files in os.walk(top):",
        "  for name in files:",
        "   try:total+=os.lstat(os.path.join(base,name)).st_size",
        "   except OSError:pass",
        "  if time.monotonic()>end:return total,False",
        " return total,True",
        "found=[]",
        "try:entries=sorted(os.listdir(root))",
        "except OSError:raise SystemExit(0)",
        "for name in entries:",
        " path=os.path.join(root,name)",
        " if name=='.git' or os.path.islink(path) or not os.path.isdir(path) or ignored(name):continue",
        " if time.monotonic()>end:break",
        " total,complete=size(path)",
        " if total>=limit:found.append((total,name,complete))",
        "for total,name,complete in sorted(found,reverse=True)[:10]:",
        " safe=''.join(c if c.isprintable() else '?' for c in name)[:80]",
        " size_text=('at least ' if not complete else '')+str(total//1048576)+' MB'",
        " print('build context warning: '+safe+'/ is '+size_text+' in the remote source checkout and not excluded by .dockerignore; Docker sends it with every build')",
    ))
    probe = shlex.join(["timeout", "-k", "5", "30", "python3", "-c", program,
                        source_dir, str(int(threshold_mb))])
    return f"{{ {probe}; }} 2>/dev/null || true"


def _built_images_record_command(prefix: str, services: list[str], runtime_dir: str, *,
                                 mode: str = "record",
                                 recorded_images: dict[str, str] | None = None) -> str:
    """Write this target's ``built-images`` record on the host (decision 0009).

    ``mode``:

    - ``pending``, before a ``compose build``: claim every ``image`` in the
      closure of ``services`` (built or used) as ``<tag> pending`` unless already
      recorded, so another target's destroy keeps it until this target's
      containers use it.
    - ``record``, after a successful build: give the built tags (services with
      both ``build`` and ``image``) their ``<tag> <image id>``; a tag that does
      not resolve stays ``pending``, still a claim but never removed as ours.
    - ``claim``, for ``compose.build: false``: claim each ``image`` the services
      use as ``pending`` unless ``recorded_images`` supplies a verified
      delivered ``<tag>: <image id>`` mapping (from ``--local-images``) that
      matches ``docker image inspect --format '{{.Id}}'`` under the lock.

    Writes take the host-wide ``.built-images.lock`` that destroy's image step
    holds, waiting up to 60s. After that ``pending`` and ``record`` write anyway
    (the build that follows recreates the tag); ``claim`` refuses instead, since
    an unlocked claim could land after a running destroy read the records. The file is 0600 and replaced
    atomically; this run's tags are kept first within 64 rows. Best effort: it
    always exits 0 and prints ``skipped`` when a tag was not recorded.
    """
    from sandbox.hosting.destroy import BUILT_IMAGES_FILE, BUILT_IMAGES_LOCK
    if mode not in {"pending", "record", "claim"}:
        raise ValueError(f"unknown built image record mode {mode!r}")
    if recorded_images and mode != "claim":
        raise ValueError("recorded_images is only supported with mode='claim'")
    delivered_json = json.dumps(recorded_images or {}, sort_keys=True, separators=(",", ":"))
    program = "\n".join((
        "import fcntl,json,os,re,subprocess,sys,tempfile,time",
        "mode,command,path,lock,delivered_raw=sys.argv[1:6];wanted=sys.argv[6:]",
        "SAFE=re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/:@-]*$');SHA=re.compile(r'^sha256:[0-9a-f]{64}$');ID=re.compile(r'^(sha256:[0-9a-f]{64}|pending)$')",
        "def tagged(ref):",
        " for head in ('docker.io/','index.docker.io/'):",
        "  if ref.startswith(head):ref=ref[len(head):];break",
        " if ref.startswith('library/') and ref.count('/')==1:ref=ref[len('library/'):]",
        " return ref if '@' in ref or ':' in ref.rsplit('/',1)[-1] else ref+':latest'",
        "notes=[];delivered={};ambiguous=set()",
        "try:",
        " raw_delivered=json.loads(delivered_raw)",
        " if not isinstance(raw_delivered,dict):raise ValueError('bad')",
        " for k,v in raw_delivered.items():",
        "  if isinstance(k,str) and isinstance(v,str) and SHA.match(v):",
        "   nk=tagged(k)",
        "   if SAFE.match(nk):",
        "    if nk in delivered and delivered[nk]!=v:ambiguous.add(nk)",
        "    else:delivered[nk]=v",
        " for nk in ambiguous:delivered.pop(nk,None)",
        "except Exception:",
        " delivered={};notes.append('invalid delivered image map')",
        "try:",
        " out=subprocess.run(command,shell=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=60,check=True).stdout",
        " services=json.loads(out.decode('utf-8'))['services']",
        " assert isinstance(services,dict)",
        "except Exception:",
        " print('built image record skipped: the Compose model is unavailable');raise SystemExit(0)",
        "seen=set();todo=list(wanted)",
        "while todo:",
        " name=todo.pop()",
        " if name in seen or not isinstance(services.get(name),dict):continue",
        " seen.add(name);deps=services[name].get('depends_on') or ()",
        " todo.extend(deps if isinstance(deps,(dict,list)) else ())",
        "refs=sorted({tagged(services[n]['image']) for n in seen",
        "             if (mode!='record' or services[n].get('build') is not None)",
        "             and isinstance(services[n].get('image'),str)} )",
        "if any(not SAFE.match(ref) for ref in refs):notes.append('unsafe tag names')",
        "refs=[ref for ref in refs if SAFE.match(ref)]",
        "held=open(lock,'a');end=time.monotonic()+60;written=''",
        "while True:",
        " try:fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB);break",
        " except OSError:",
        "  if time.monotonic()<=end:time.sleep(0.5);continue",
        "  if mode=='claim':print('claim refused: the image lock stayed busy');raise SystemExit(0)",
        "  written='; written without the lock';break",
        "rows={}",
        "try:",
        " with open(path) as handle:",
        "  for line in handle:",
        "   parts=line.split()",
        "   if len(parts)==2 and SAFE.match(parts[0]) and ID.match(parts[1]):rows[parts[0]]=parts[1]",
        "except OSError:pass",
        "recorded=0",
        "for ref in refs:",
        " if mode=='pending':",
        "  rows.setdefault(ref,'pending');continue",
        " if mode=='claim' and ref not in delivered:",
        "  rows.setdefault(ref,'pending');continue",
        " r=subprocess.run(['docker','image','inspect','--format','{{.Id}}','--',ref],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=30)",
        " image=r.stdout.decode('utf-8','replace').strip()",
        " expected=delivered.get(ref) if mode=='claim' else None",
        " if r.returncode==0 and SHA.match(image) and (expected is None or image==expected):rows[ref]=image;recorded+=1",
        " else:rows[ref]='pending';notes.append(ref+(' id mismatch' if expected is not None and r.returncode==0 and image else ' not inspectable'))",
        "ordered=[(k,rows[k]) for k in refs if k in rows]+[(k,v) for k,v in sorted(rows.items()) if k not in refs]",
        "if len(ordered)>64:notes.append(str(len(ordered)-64)+' rows over the limit')",
        "fd,tmp=tempfile.mkstemp(dir=os.path.dirname(path),prefix='.built-images-')",
        "try:",
        " with os.fdopen(fd,'w') as handle:handle.write(''.join(k+' '+v+'\\n' for k,v in ordered[:64]))",
        " os.chmod(tmp,0o600);os.replace(tmp,path)",
        "except OSError:",
        " os.unlink(tmp);print('built image record skipped: the record could not be written');raise SystemExit(0)",
        "count=recorded if mode=='record' else len(refs)",
        "print(mode+' '+str(count)+' image tags'+written+('; skipped: '+', '.join(notes)[:150] if notes else ''))",
    ))
    hosts = runtime_dir.rsplit("/", 2)[0]
    probe = shlex.join(["timeout", "-k", "5", "120", "python3", "-c", program, mode,
                        f"{prefix} --profile '*' config --format json",
                        f"{runtime_dir}/{BUILT_IMAGES_FILE}", f"{hosts}/{BUILT_IMAGES_LOCK}",
                        delivered_json, *services])
    return f"{{ {probe}; }} 2>/dev/null || echo 'built image record skipped'"


def _record_built_images(entry: dict, prefix: str, services: list[str], runtime_dir: str,
                         progress=None, *, mode: str = "record",
                         recorded_images: dict[str, str] | None = None) -> None:
    """Best effort: a failed record only leaves those tags unproven for destroy.

    One exception: a ``claim`` that could not take the image lock refuses the
    apply, because the preflight that follows cannot prove the image survives a
    destroy that is running now.
    """
    try:
        note = _remote_checked(entry, _built_images_record_command(
            prefix, services, runtime_dir, mode=mode, recorded_images=recorded_images),
                               timeout=150)
    except RuntimeError:
        note = "built image record skipped"
    note = note.strip().splitlines()[-1][:200] if isinstance(note, str) and note.strip() else ""
    if note.startswith("claim refused"):
        raise RuntimeError(
            "image claim refused: another target's destroy held the image lock for 60s; retry the apply"
        )
    if progress is not None and ("skipped" in note or "without the lock" in note):
        progress(note + "; destroy will keep the images it could not record")


def _no_build_image_preflight_command(prefix: str, services: list[str]) -> str:
    """Render one bounded, read-only check for explicit local service images."""
    config_command = f"{prefix} --profile '*' config --format json"
    program = "\n".join((
        "import json,os,selectors,signal,subprocess,sys,time",
        f"MAX_OUTPUT={_HOST_NO_BUILD_CONFIG_MAX_BYTES};end=time.monotonic()+60",
        "def fail():",
        " print('no-build image preflight failed: every declared target/init service must resolve to an explicit existing image',file=sys.stderr)",
        " raise SystemExit(1)",
        "command=sys.argv[1];declared=sys.argv[2:]",
        "if not declared:fail()",
        "q=subprocess.Popen(command,shell=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)",
        "selector=selectors.DefaultSelector();selector.register(q.stdout,selectors.EVENT_READ)",
        "raw=bytearray();invalid=False",
        "while True:",
        " remaining=end-time.monotonic()",
        " if remaining<=0:invalid=True;break",
        " ready=selector.select(remaining)",
        " if not ready:invalid=True;break",
        " chunk=os.read(q.stdout.fileno(),65536)",
        " if not chunk:break",
        " raw.extend(chunk)",
        " if len(raw)>MAX_OUTPUT:invalid=True;break",
        "selector.close()",
        "if invalid:",
        " try:os.killpg(q.pid,signal.SIGKILL)",
        " except ProcessLookupError:pass",
        "q.wait()",
        "if invalid or q.returncode:fail()",
        "try:document=json.loads(bytes(raw).decode('utf-8'))",
        "except Exception:fail()",
        "configured=document.get('services') if isinstance(document,dict) else None",
        "if not isinstance(configured,dict):fail()",
        "images=[]",
        "for name in declared:",
        " service=configured.get(name)",
        " image=service.get('image') if isinstance(service,dict) else None",
        " if not isinstance(image,str) or not image.strip():fail()",
        " if service.get('pull_policy') == 'build':fail()",
        " images.append(image.strip())",
        "for image in images:",
        " remaining=end-time.monotonic()",
        " if remaining<=0:fail()",
        " try:result=subprocess.run(['docker','image','inspect','--format','{{.Id}}',image],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=min(10,remaining),check=False)",
        " except (OSError,subprocess.SubprocessError):fail()",
        " if result.returncode or not (result.stdout or '').strip():fail()",
        "print(json.dumps({'ok':True,'services':len(declared)},separators=(',',':')))",
    ))
    return shlex.join(["python3", "-c", program, config_command, *services])


def _preflight_no_build_images(entry: dict, prefix: str, services: list[str],
                               *, progress=None) -> None:
    """Refuse a no-build apply unless each declared image already exists."""
    _remote_checked(
        entry, _no_build_image_preflight_command(prefix, services), timeout=65,
    )
    if progress is not None:
        progress("No-build image preflight passed")


def _initializer_status_command(prefix: str, service: str, *, not_before: float = 0.0,
                                marker_path: str = "",
                                wait_for_completion: bool = True) -> str:
    """Build a bounded read-only proof for a Compose-owned initializer.

    The first ``compose up`` may already execute an initializer through its
    dependency graph. A second ``compose run`` would execute it twice, so the
    caller must prove the current project/service, config hash, image identity,
    and successful terminal exit before deciding to skip the explicit run.
    """
    program = "\n".join((
        "import datetime,json,os,re,shlex,subprocess,sys,time",
        "raw_prefix=shlex.split(sys.argv[1]);env=dict(os.environ)",
        "while raw_prefix and '=' in raw_prefix[0] and raw_prefix[0].split('=',1)[0].isidentifier():",
        " key,value=raw_prefix.pop(0).split('=',1);env[key]=value",
        "prefix=raw_prefix;service=sys.argv[2];not_before=float(sys.argv[3]);marker_path=sys.argv[4];wait_for_completion=sys.argv[5]=='1';deadline=time.monotonic()+900",
        "project=None",
        "for i,value in enumerate(prefix[:-1]):",
        " if value in ('-p','--project-name'):project=prefix[i+1]",
        " if value.startswith('--project-name='):project=value.split('=',1)[1]",
        "def emit(status,reason=None):",
        " print(json.dumps({'schema_version':2,'status':status,'reason':reason},separators=(',',':')))",
        " raise SystemExit(0)",
        "if marker_path:",
        " try:",
        "  with open(marker_path,encoding='ascii') as marker:not_before=float(marker.read().strip())",
        " except (OSError,TypeError,ValueError):emit('foreign','marker_invalid')",
        "probe_timeout=30 if wait_for_completion else 5",
        "def call(argv,timeout=None,input_text=None):",
        " if timeout is None:timeout=probe_timeout",
        " try:return subprocess.run(argv,input=input_text,env=env,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=timeout,check=False)",
        " except (OSError,subprocess.SubprocessError):emit('foreign','observation_unavailable')",
        "def compose(*args,max_bytes=65536):",
        " result=call([*prefix,*args])",
        " if result.returncode or not isinstance(result.stdout,str) or len(result.stdout.encode('utf-8'))>max_bytes:emit('foreign','compose_config_unavailable')",
        " return result.stdout.strip()",
        # Compose's hash subcommand skips env_file resolution. Resolve first,
        # then hash its escaped serialization over stdin. Never log the model.
        "resolved=compose('config','--format','json',max_bytes=8*1024*1024)",
        "if not project:emit('foreign','compose_project_missing')",
        "hashed=call(['docker','compose','-p',project,'-f','-','config','--hash',service],input_text=resolved)",
        "resolved=None",
        "if hashed.returncode or not isinstance(hashed.stdout,str):emit('foreign','compose_config_hash_unavailable')",
        "config_hash=hashed.stdout.strip()",
        "if not config_hash or '\\n' in config_hash or len(config_hash)>256:emit('foreign','compose_config_hash_invalid')",
        "hash_parts=config_hash.split()",
        "if len(hash_parts)==2 and hash_parts[0]==service:config_hash=hash_parts[1]",
        "elif len(hash_parts)!=1:emit('foreign','compose_config_hash_invalid')",
        "if re.fullmatch(r'[0-9a-f]{64}',config_hash) is None:emit('foreign','compose_config_hash_invalid')",
        "ids=[row for row in compose('ps','-aq',service).splitlines() if row]",
        "if not ids:emit('absent')",
        "if len(ids)!=1:emit('ambiguous','multiple_containers')",
        "image_ids=[row for row in compose('images','-q',service).splitlines() if row]",
        "if len(image_ids)!=1:emit('foreign','image_identity_unavailable')",
        "def image_digest(value,reason):",
        " if not isinstance(value,str):emit('foreign',reason)",
        " digest=value.removeprefix('sha256:')",
        " if re.fullmatch(r'[0-9a-f]{64}',digest) is None:emit('foreign',reason)",
        " return digest",
        "expected_image=image_digest(image_ids[0],'expected_image_identity_invalid')",
        "container=ids[0]",
        "def inspect():",
        " raw=call(['docker','inspect','--format','{{json .}}',container])",
        " if raw.returncode or len(raw.stdout)>65536:emit('foreign','container_inspect_unavailable')",
        " try:value=json.loads(raw.stdout)",
        " except (TypeError,ValueError,json.JSONDecodeError):emit('foreign','container_inspect_unavailable')",
        " return value if isinstance(value,dict) else emit('foreign','container_inspect_unavailable')",
        "while True:",
        " value=inspect();config=value.get('Config') or {}",
        " labels=(config.get('Labels') or {}) if isinstance(config,dict) else None",
        " if not isinstance(labels,dict):emit('foreign','container_labels_invalid')",
        " if labels.get('com.docker.compose.project')!=project:emit('foreign','project_label_mismatch')",
        " if labels.get('com.docker.compose.service')!=service:emit('foreign','service_label_mismatch')",
        " if labels.get('com.docker.compose.config-hash')!=config_hash:emit('foreign','config_hash_label_mismatch')",
        " try:actual_image=image_digest(value.get('Image'),'container_image_identity_invalid')",
        " except SystemExit:raise",
        " if actual_image!=expected_image:emit('foreign','container_image_identity_mismatch')",
        " state=value.get('State') or {};status=state.get('Status') if isinstance(state,dict) else None",
        " if status in ('running','created','restarting'):",
        "  if not wait_for_completion or time.monotonic()>=deadline:emit('running','container_still_running')",
        "  time.sleep(min(2,deadline-time.monotonic()));continue",
        " created=value.get('Created')",
        " if not isinstance(created,str):emit('foreign','container_created_missing')",
        " try:created_at=datetime.datetime.fromisoformat(created.replace('Z','+00:00')).timestamp()",
        " except (TypeError,ValueError,OverflowError):emit('foreign','container_created_invalid')",
        " if created_at < not_before:emit('foreign','container_precedes_apply')",
        " if status=='exited' and state.get('ExitCode')==0:emit('succeeded')",
        " if status=='exited':emit('failed','initializer_exit_nonzero')",
        " emit('foreign','container_state_unknown')",
    ))
    return shlex.join([
        "python3", "-c", program, prefix, service, repr(float(not_before)), marker_path,
        "1" if wait_for_completion else "0",
    ])


def _initializer_dependency_evidence(entry: dict, prefix: str, service: str,
                                     *, not_before: float = 0.0,
                                     marker_path: str = "",
                                     wait_for_completion: bool = True,
                                     log_path: str | None = None) -> dict:
    """Return bounded status and field-level reason for one initializer proof."""
    command = _initializer_status_command(
        prefix, service, not_before=not_before, marker_path=marker_path,
        wait_for_completion=wait_for_completion,
    )
    if log_path:
        command = _marked_remote_command(command, log_path, phase="initializer_proof")
    try:
        raw = _remote_checked(entry, command, timeout=930 if wait_for_completion else 60)
    except RuntimeError as exc:
        raise RuntimeError(f"initializer {service} proof failed: {exc}") from exc
    try:
        receipt = json.loads((raw or "").strip())
    except (TypeError, ValueError, json.JSONDecodeError):
        raise RuntimeError(f"initializer {service} proof was unavailable") from None
    schema = receipt.get("schema_version") if type(receipt) is dict else None
    if (type(receipt) is not dict or schema not in {1, 2}
            or receipt.get("status") not in {
                "absent", "succeeded", "failed", "running", "foreign", "ambiguous",
            }
            or (schema == 1 and set(receipt) != {"schema_version", "status"})
            or (schema == 2 and (set(receipt) != {"schema_version", "status", "reason"}
                                 or receipt.get("reason") is not None
                                 and receipt.get("reason") not in _INITIALIZER_STATUS_CODES))):
        raise RuntimeError(f"initializer {service} proof was malformed")
    return {"status": receipt["status"],
            "reason": receipt.get("reason") if schema == 2 else None}


def _initializer_dependency_status(entry: dict, prefix: str, service: str,
                                    *, not_before: float = 0.0, marker_path: str = "") -> str:
    """Return the exact status for one Compose-owned initializer."""
    return _initializer_dependency_evidence(
        entry, prefix, service, not_before=not_before, marker_path=marker_path,
    )["status"]


def _assert_login_service_applicable(validated: dict) -> None:
    """Refuse to apply a login service whose expiry has passed or is too far out."""
    declaration = validated.get("login_service")
    if not declaration:
        return
    from sandbox.hosting import login_service as login
    try:
        login.assert_applicable(declaration, now=time.time())
    except login.LoginServiceError as exc:
        raise hosting.HostingError(str(exc)) from None


def _preflight_login_service(entry: dict, prefix: str, validated: dict,
                             loopback_port: int | None = None) -> None:
    """Refuse an apply when the capture service or login service publishes a port."""
    from sandbox.hosting import login_service as login
    declaration = validated["login_service"]
    capture = (declaration.get("capture") or {}).get("service")
    gate_port = login.gate_loopback_port(loopback_port) if loopback_port else None
    try:
        login.check_preflight(_remote_checked(
            entry, login.preflight_command(
                prefix, capture, login.preflight_upstreams(declaration, validated["compose"]["service"]),
                gate_port),
            timeout=75))
    except login.LoginServiceError as exc:
        raise hosting.HostingError(str(exc)) from None
    except (RuntimeError, subprocess.SubprocessError, OSError):
        raise hosting.HostingError(
            "login_service_preflight_failed: the Compose topology could not be read") from None


def _host_port_observation(entry, remote_name, compose_project):
    """Observe through the selected bounded channel before any target effects.

    Only compose_project's containers are scanned strictly; other targets'
    containers only claim ports, so their concurrent applies cannot fail it.
    """
    from sandbox.hosting import ports
    home = remote.resolve_sandbox_home(entry)
    machine = _authenticated_machine_identity(remote_name)
    result = remote.ssh_run_bounded(entry, "id -u", timeout=15, max_output=128,
                                    terminate_on_output_limit=True)
    if (result.returncode or getattr(result, "termination_reason", None)
            or getattr(result, "stdout_truncated", False)
            or getattr(result, "stderr_truncated", False)
            or not re.fullmatch(r"[0-9]+\n?", result.stdout or "")):
        raise hosting.HostingError("hosting_port_observation_identity_unavailable")
    identity = {"target": machine, "uid": int(result.stdout.strip()), "home": home}
    try:
        snapshot = ports.observe_ports(
            lambda command, **kwargs: remote.ssh_run_bounded(entry, command, **kwargs),
            identity=identity, runtime_dir=f"{home}/runtime", own_projects=[compose_project])
    except ports.PortObservationError as exc:
        raise hosting.HostingError(f"hosting_port_observation_failed: {exc}") from None
    return snapshot


def _port_alias_keys(state, key, owner, identity):
    """Only retained physical machine evidence proves a saved alias."""
    suffix = key.split("/", 1)[-1]
    return [name for name, rec in state.get("hosts", {}).items()
            if name != key and name.split("/", 1)[-1] == suffix
            and isinstance(rec, dict) and rec.get("compose_project") == owner
            and ((rec.get("hosting_operation") or {}).get("evidence") or {}).get(
                "machine_identity") == identity["target"]]


def _port_reallocation(args, validated, entry, state, observation):
    """Authorize one failed predecessor, never infer an old bind from argv."""
    from sandbox.hosting import ports
    from sandbox.hosting.panel_records import parse_target_summary, summary_path
    from sandbox.delivery.hosting import recorded_operation_lookup
    from sandbox.delivery.context import target_for_project
    from sandbox.delivery.repository import DeliveryRepository
    from sandbox.core._paths import RUNTIME_DIR
    old = getattr(args, "reallocate_loopback_port", None)
    if old is None:
        return state, None
    def refuse():
        raise hosting.HostingError("hosting_port_reallocation_evidence_mismatch")
    key = hosting.state_key(args.remote, validated)
    if getattr(state, "unreadable", None):
        refuse()
    rec = state.get("hosts", {}).get(key) or {}
    op = rec.get("hosting_operation") or {}
    if not isinstance(rec.get("port_reallocation_history", []), list):
        refuse()
    if op.get("digest") != canonical_digest({k: v for k, v in op.items() if k != "digest"}):
        refuse()
    _assert_no_active_host_operation(state, key)
    generation = getattr(args, "expected_generation", None)
    original = getattr(args, "original_request_id", None)
    if (type(old) is not int or not 1 <= old <= 65535 or not original
            or type(generation) is not int or generation < 0
            or rec.get("generation", 0) != generation):
        refuse()
    context = _durable_host_context(validated["project_root"])
    if context["request_id"] == original:
        refuse()
    previous = (op.get("evidence") or {}).get("port_allocation")
    if op.get("request_id") == context["request_id"] and previous:
        # Replays stay bound to the admitted new number, never rescan a new one.
        if (previous.get("old_port") != old or previous.get("original_request_id") != original
                or previous.get("generation") != generation):
            refuse()
        pinned = json.loads(json.dumps(state))
        pinned["hosts"][key]["loopback_port"] = previous["new_port"]
        return pinned, previous
    if (op.get("target") != {"remote": args.remote, "project": validated["project"],
                            "environment": validated["environment"]}
            or op.get("request_id") != original or not op.get("job_id")
            or op.get("starting_generation") != generation
            or op.get("accepted_before_effects") is not True
            or (op.get("evidence") or {}).get("machine_identity") != observation["identity"]["target"]):
        refuse()
    job = _recovery_job_lookup(op["job_id"])
    submission = job.get("submission") or {}
    if (job.get("job_id") != op["job_id"] or job.get("lifecycle") != "failed"
            or submission.get("version") != 1 or submission.get("request_id") != original):
        refuse()
    from sandbox.hosting.recovery.policy import _host_apply_arguments
    arguments = _host_apply_arguments(submission.get("argv"))
    if (arguments is None or arguments["environment"] != validated["environment"]
            or arguments["remote"] != args.remote
            or submission.get("project_identity") != op.get("project_identity")
            or "sha256:" + hashlib.sha256(str(submission.get("project_root") or "").encode()).hexdigest()
               != op.get("project_root_digest")
            or (submission.get("source") or {}).get("identity") != (op.get("source") or {}).get("identity")):
        refuse()
    project_arg = Path(arguments["project_dir"]).expanduser()
    if not project_arg.is_absolute():
        project_arg = Path(submission["project_root"]) / str(submission.get("cwd_relative") or ".") / project_arg
    if "sha256:" + hashlib.sha256(str(project_arg.resolve()).encode()).hexdigest() != op.get(
            "invocation_root_digest", op.get("project_root_digest")):
        refuse()
    target = target_for_project(validated.get("manifest_root") or validated["project_root"],
                                args.remote, environment=validated["environment"])
    retained = recorded_operation_lookup(DeliveryRepository(RUNTIME_DIR.parent), target, op, original)
    if (not retained or retained.get("job_id") != op["job_id"]
            or retained.get("execution_state") not in {"failed", "interrupted"}
            or retained.get("terminal_snapshot_digest") is None
            or retained.get("delivery_succeeded") is not False):
        refuse()
    path = summary_path(observation["identity"]["home"], validated["project"], validated["environment"])
    program = ("import pathlib,sys; p=pathlib.Path(sys.argv[1]); "
               "assert not p.is_symlink() and p.stat().st_size<=65536; "
               "sys.stdout.write(p.read_text())")
    result = remote.ssh_run_bounded(entry, shlex.join(["python3", "-c", program, path]),
        timeout=20, max_output=65536, terminate_on_output_limit=True)
    if (result.returncode or getattr(result, "termination_reason", None)
            or getattr(result, "stdout_truncated", False) or getattr(result, "stderr_truncated", False)):
        refuse()
    summary = parse_target_summary(json.loads(result.stdout))
    if (summary["project"] != validated["project"] or summary["environment"] != validated["environment"]
            or summary["compose_project"] != hosting.compose_project_name(validated)
            or summary["remote"] != args.remote or summary["last_apply"]["status"] != "failed"
            or summary["last_apply"]["request_id"] != original or summary["loopback_port"] != old
            or rec.get("loopback_port", old) != old):
        refuse()
    owner = {"project": summary["compose_project"], "service": validated["compose"]["service"],
             "container_port": validated["compose"]["container_port"]}
    try:
        live_primary = ports.primary_ports(observation, owner)
    except ports.PortObservationError:
        refuse()  # An ambiguous own primary is never relocation evidence.
    if (live_primary
            or any(row["project"] == summary["compose_project"] and row["port"] == old
                   for row in observation["publications"])):
        refuse()  # Never relocate a live primary, even if another bind conflicts.
    if not any(row["port"] == old for section in ("listeners", "publications")
               for row in observation[section]):
        refuse()  # A reservation hint alone is not an actual binding conflict.
    try:
        ports.check_pair(observation, old, owner)
    except ports.PortObservationError:
        pass
    else:
        refuse()  # An old port that is actually free needs no reassignment.
    pinned = json.loads(json.dumps(state))
    pinned.setdefault("hosts", {}).setdefault(key, {})["loopback_port"] = old
    return pinned, {"old_port": old, "original_request_id": original,
                    "job_id": op["job_id"], "operation_digest": op["digest"],
                    "terminal_snapshot_digest": retained["terminal_snapshot_digest"],
                    "generation": generation, "summary_digest": canonical_digest(summary),
                    "identity": observation["identity"],
                    "old_binding": {section: [row for row in observation[section] if row["port"] == old]
                                    for section in ("listeners", "publications", "reservations")}}


# A waiting up adds its wait to its own SSH timeout. A blue-green apply can wait
# twice (side start, then base up); the stack job's deadline carries two waits
# beyond its 600 s of slack (host_stack._submission_timeout).
_COMPOSE_PUBLISH_MAX_WAIT_SECONDS = 300


def _compose_publish_lock_wait(validated) -> int:
    """How long one compose up waits for another before refusing busy."""
    budget = int(validated["compose"].get("build_timeout_seconds", 900))
    return min(_COMPOSE_PUBLISH_MAX_WAIT_SECONDS, max(30, budget - 120))


def _locked_host_compose_up(command, *, compose, compose_project, loopback_port,
                           port_identity, port_engine_id, wait, login_gate=False):
    """Same admitted pair, same up, under the server's compose-publish lock.

    The lock serialises port recheck + Compose up between targets, so no other
    target's up binds the admitted pair in between. It is not an edge lock:
    route installs, certificate reloads and Caddy transactions never wait on a
    recreate. A lock held past the wait exits ports.LOCK_BUSY_EXIT before
    anything runs (reported as hosting_compose_publish_busy).

    Privilege is only for the root-owned lock. Run probe and Compose back as
    the observed account, never as root merely because flock requires sudo.
    Route transactions must remain outside this command to avoid nesting.

    The command references the private Compose environment file by path.
    Only Compose configuration and port metadata enter the lock arguments.
    """
    from sandbox.hosting import ports, login_service
    if not port_identity:
        raise hosting.HostingError("hosting_port_observation_required")
    owner = {"project": compose_project, "service": compose["service"],
             "container_port": compose["container_port"]}
    gate = ({"project": owner["project"], "service": login_service.SERVICE_NAME,
             "container_port": login_service.INTERNAL_PORT}
            if login_gate else None)
    check = ports.recheck_command(identity=port_identity,
        runtime_dir=f"{port_identity['home']}/runtime", port=loopback_port,
        owner=owner, gate_owner=gate, gate_offset=login_service.GATE_PORT_OFFSET,
        engine_id=port_engine_id)
    joined = check + " && " + command
    return ports.lock_context_command(joined, uid=port_identity["uid"],
                                      locks=(_COMPOSE_PUBLISH_LOCK_PATH,),
                                      wait=wait)


class HostSideComposePublicationUnknown(hosting.HostingError):
    """The side file may have been replaced without a trustworthy receipt."""


class _SideLoad:
    """Blue-green apply by side-loading (docs/research/blue-green-stack-apply.md).

    prepare() admits the side network against the candidate Compose inputs.
    start() runs the new revision's colored services as the side project on
    P + 1000, health-checks them and moves the route there, so the base can be
    recreated while the side serves. A failure before the route moves leaves
    the base and route untouched. Once ``serving``, ``route`` is the rollback
    baseline and the side stays up until finish().
    """

    def __init__(self, entry: dict, validated: dict, runtime: dict, *, edge, caddy_name: str,
                 previous_route: str | None, previous_entry: dict, runtime_dir: str,
                 remote_home: str):
        from sandbox.hosting import blue_green, login_service
        self.bg = blue_green
        self.gate = login_service.SERVICE_NAME
        self.entry = entry
        self.validated = validated
        self.runtime = runtime
        self.edge = edge
        self.caddy_name = caddy_name
        self.previous_route = previous_route
        self.previous_entry = previous_entry or {}
        self.port = runtime["loopback_port"]
        self.side_port = blue_green.side_port(self.port)
        self.project = blue_green.side_project(validated)
        self.network = blue_green.side_network(validated)
        self.strategy = validated["deploy"]["blue_green_plan"]["strategy"]
        self.serving = False
        self.route = None
        self.colored: list[str] = []
        self.shared: list[str] = []
        self.side_file = f"{runtime_dir}/side.compose.json"
        self.remote_home = remote_home
        self.skipped: str | None = None
        self.subnet: str | None = None
        self.resume_route: str | None = None

    # -- helpers ---------------------------------------------------------
    def _ineligible(self, reason: str, progress) -> bool:
        if self.strategy == "blue-green":
            raise hosting.HostingError(f"blue_green_ineligible: {reason}")
        self.skipped = reason
        if progress is not None:
            progress(f"Blue-green skipped ({reason}); recreating in place")
        return False

    def _side_prefix(self, env_file: str) -> str:
        return " ".join(shlex.quote(part) for part in (
            f"SANDBOX_HOST_ENV_FILE={env_file}", "docker", "compose", "--env-file", env_file,
            "-p", self.project, "-f", self.side_file))

    def _side_present(self) -> bool:
        label = shlex.quote(f"label=com.docker.compose.project={self.project}")
        return bool(_remote_checked(self.entry, f"docker ps -aq --filter {label}", timeout=30).strip())

    def _base_running(self, service: str) -> str:
        base = shlex.quote(f"label=com.docker.compose.project={self.runtime['compose_project']}")
        name = shlex.quote(f"label=com.docker.compose.service={service}")
        return f"docker ps -q --filter {base} --filter {name}"

    def _connected(self) -> list[str]:
        """Shared services the side reaches by alias (never the login gate)."""
        return [name for name in self.shared if name != self.gate]

    # A shared service under a restart policy can be between exit and restart
    # right after `up` (a setup container that exits and comes back), and
    # Docker refuses to connect a restarting container. Retry for ~30 s.
    CONNECT_ATTEMPTS = 15
    CONNECT_DELAY_SECONDS = 2

    def connect_script(self) -> str:
        """One && chain: every connected shared service has a running container
        and that container is on the side network under its service alias.

        Membership is read from the container itself, which also covers one
        that stopped after joining. A failure exits 9 and names the service,
        container and Docker's own error on stderr.
        """
        net = shlex.quote(self.network)
        steps = []
        for name in self._connected():
            alias = shlex.quote(name)
            joined = ("docker inspect -f '{{json .NetworkSettings.Networks}}' \"$c\" 2>/dev/null"
                      " | grep -qF " + shlex.quote(f'"{self.network}"'))
            steps.append(
                "{ ids=$(" + self._base_running(name) + ") && [ -n \"$ids\" ] || "
                "{ echo " + shlex.quote(f"blue-green: shared service {name} has no running container "
                                        f"to join {self.network}") + " >&2; exit 9; }; "
                "for c in $ids; do n=0; "
                "until err=$(docker network connect --alias " + alias + " " + net + " \"$c\" 2>&1) "
                "|| " + joined + "; do n=$((n+1)); "
                f"if [ \"$n\" -ge {self.CONNECT_ATTEMPTS} ]; then "
                "echo \"blue-green: shared service " + name + " container $c did not join "
                + self.network + ": $err\" >&2; exit 9; fi; "
                f"sleep {self.CONNECT_DELAY_SECONDS}; done; done; }}")
        return " && ".join(steps) if steps else "true"

    def _load(self, prefix: str, progress, *, candidate: str | None = None) -> bool:
        """Resolve privately on the host. Only the service split crosses the transport."""
        from sandbox.hosting import blue_green_render

        publication = None if candidate is not None else (
            self.side_file, {"colored": self.colored, "shared": self.shared})
        owner_publication = publication is not None and is_owner_target(self.entry)
        command = blue_green_render.command(
            prefix, self.validated, base=self.runtime["compose_project"], gate=self.gate,
            port=self.side_port, publication=publication)
        try:
            receipt = json.loads(_remote_checked(self.entry, command, timeout=120,
                                                input_data=candidate))
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            if publication is None and not isinstance(exc, (HostRemoteCommandFailed, ValueError, TypeError)):
                raise
            receipt = None
        status = receipt.get("status") if isinstance(receipt, dict) else None
        ineligible = (status == "ineligible" and set(receipt) == {"status", "reason"}
                      and isinstance(receipt["reason"], str))
        if publication is not None:
            if receipt == {"status": "ready"}:
                return True
            if receipt == {"status": "changed"}:
                return self._ineligible("the Compose service split changed after admission", progress)
            if receipt == {"status": "publication_refused"}:
                raise hosting.HostingError("runtime file publication refused before replacement")
            if not ineligible and receipt != {"status": "unavailable"}:
                if owner_publication:
                    from sandbox.hosting.server_cli_target import withhold_owner_completion
                    withhold_owner_completion(self.entry)
                raise HostSideComposePublicationUnknown(
                    "blue_green_side_publication_unknown: preserve the original operation") from None
        if ineligible:
            return self._ineligible(remote.redact_text(receipt["reason"])[:500], progress)
        if status != "ready":
            return self._ineligible("the resolved Compose model is unavailable", progress)
        compose = self.validated["compose"]
        declared = {compose["service"], *compose.get("background_services", ()),
                    *compose.get("init_services", ()), self.gate}
        colored, shared = receipt.get("colored"), receipt.get("shared")
        if (not isinstance(colored, list) or not isinstance(shared, list)
                or any(not isinstance(name, str) or name not in declared for name in colored + shared)
                or compose["service"] not in colored or set(colored) & set(shared)):
            return self._ineligible("the resolved Compose service split is unusable", progress)
        self.colored, self.shared = colored, shared
        missing = [name for name in self._connected() if not _remote_checked(
            self.entry, self._base_running(name), timeout=30).strip()]
        if missing:
            return self._ineligible("shared services are not running: " + ", ".join(missing), progress)
        return True

    def _leftover_unusable(self, prefix: str, candidate: str, present: bool) -> str | None:
        """None when the side a failed apply left serving can keep serving."""
        if not present:
            return "the side the route points at is gone"
        try:
            _verify_remote_health(self.entry, {**self.runtime, "loopback_port": self.side_port}, None)
        except RuntimeError:
            return "the side the route points at is unhealthy"
        strategy, self.strategy = self.strategy, "auto"  # report, never refuse, here
        try:
            loaded = self._load(prefix, None, candidate=candidate)
        finally:
            self.strategy = strategy
        if not loaded:
            return f"the side the route points at no longer fits this manifest ({self.skipped})"
        label = shlex.quote(f"label=com.docker.compose.project={self.project}")
        services = set(_remote_checked(
            self.entry, f"docker ps -a --filter {label} --format "
            + shlex.quote('{{.Label "com.docker.compose.service"}}'), timeout=30).split())
        if services != set(self.colored):
            return "the side the route points at runs other services than this manifest side-loads"
        return None

    # -- phases ----------------------------------------------------------
    def prepare(self, prefix: str, rendered: str, environment: str, progress=None) -> bool:
        """Admit a new side, or recognize the side already serving on a retry."""
        from sandbox.hosting import login_service, network_ranges
        if self.strategy == "in-place":
            return False
        if login_service.is_private(self.validated.get("login_service")):
            return self._ineligible("a private target closes its route first", progress)
        # Live facts decide (the route and a running base primary below); a failed
        # earlier apply leaves its record pending while the old revision serves.
        if self.previous_entry.get("loopback_port") != self.port:
            return self._ineligible("no earlier apply on this loopback port", progress)
        route = self.edge.read_previous(self.caddy_name)
        present = self._side_present()
        candidate = json.dumps({"override": rendered, "environment": environment})
        if self.bg.serves_port(route, self.side_port):
            # A previous apply failed after its switch: the route is on the side.
            reason = self._leftover_unusable(prefix, candidate, present)
            if reason is None:
                self.resume_route = route
                return True
            # The base is not serving either, so recreating it in place costs no
            # extra downtime, and the normal route render moves traffic back to P.
            # Under both strategies: refusing would keep the target down.
            self.skipped = reason
            if progress is not None:
                progress(f"Blue-green: {reason}; recreating in place and moving the route back")
            self._cleanup_quietly(progress)
            return False
        if present:
            try:
                self.teardown(progress)
            except Exception:
                return self._ineligible("a stale side project could not be removed", progress)
        if not self.bg.serves_port(route, self.port):
            return self._ineligible(f"the installed route does not serve 127.0.0.1:{self.port}", progress)
        primary = self._base_running(self.validated["compose"]["service"])
        if not _remote_checked(self.entry, f"{primary} --filter status=running", timeout=60).strip():
            return self._ineligible("the base primary service is not running", progress)
        if not self._load(prefix, progress, candidate=candidate):
            return False
        self.subnet = network_ranges.side_subnet(
            self.entry, self.remote_home, self.runtime["compose_project"])
        return True

    def release_unused_admission(self, progress) -> None:
        """Release after a pre-start failure only when inventory proves absence."""
        from sandbox.hosting.network_ranges import release_command
        from sandbox.hosting.server_cli_target import owner_effect_unknown

        if self.subnet is None or owner_effect_unknown(self.entry):
            return
        try:
            _remote_checked(self.entry, release_command(
                self.remote_home, self.runtime["compose_project"], side_only=True), timeout=120)
        except Exception as exc:
            if progress is not None:
                progress(f"Blue-green: side subnet cleanup incomplete ({remote.redact_text(str(exc))[:200]})")

    def start(self, prefix: str, env_file: str, progress=None,
              apply_log: str | None = None, *, images_verified: bool = False) -> bool:
        """Start the admitted side after the base files and images are ready."""
        if self.resume_route is not None:
            _remote_checked(self.entry, self.connect_script(), timeout=120)
            self.serving, self.route = True, self.resume_route
            if progress is not None:
                progress(f"Blue-green: the side project already serves on {self.side_port}")
            return True
        subnet_flag = f" --subnet {shlex.quote(self.subnet)}" if self.subnet else ""
        base = shlex.quote(self.runtime["compose_project"])
        net = shlex.quote(self.network)
        owned_networks = self._owned_networks()
        up = (f"{{ networks=$({owned_networks}) && "
              f"{{ [ -n \"$networks\" ] || docker network create{subnet_flag} "
              f"--label sandbox.hostside={base} {net} >/dev/null; }}; }} && "
              f"{{ {self.connect_script()}; }} && "
              f"{self._side_prefix(env_file)} up -d --no-build "
              f"--pull {'never' if images_verified else 'missing'} --no-deps "
              + " ".join(shlex.quote(name) for name in self.colored))
        side_runtime = {**self.runtime, "compose_project": self.project,
                        "loopback_port": self.side_port}
        publish_wait = _compose_publish_lock_wait(self.validated)
        try:
            command = _locked_host_compose_up(
                up, compose=self.validated["compose"], compose_project=self.project,
                loopback_port=self.side_port, port_identity=self.runtime.get("port_identity"),
                port_engine_id=self.runtime.get("port_engine_id"), wait=publish_wait)
            # Use the stable live paths so the side model retains valid references
            # to any Compose input paths that survive interpolation.
            loaded = self._load(prefix, progress)
        except HostSideComposePublicationUnknown:
            raise
        except Exception:
            self.release_unused_admission(progress)
            raise
        if not loaded:
            self.release_unused_admission(progress)
            return False
        if progress is not None:
            progress(f"Blue-green: starting {', '.join(self.colored)} beside the running "
                     f"revision on 127.0.0.1:{self.side_port} (shared: {', '.join(self.shared) or 'none'})")
        try:
            _run_locked_compose_up(self.entry, command, timeout=max(300, int(
                self.validated["compose"].get("build_timeout_seconds", 900)))
                + publish_wait,
                progress=progress, log_path=apply_log, log_phase="blue_green_side_start")
        except HostComposePublishBusy:
            # Nothing started; an in-place recreate would wait on the same lock.
            self._cleanup_quietly(progress)
            raise
        except HostRemoteCommandFailed:
            # A known refusal (busy side port, the port recheck, Docker refusing
            # the side): nothing serving changed, so auto recreates in place. A
            # lost link or timeout may still be running under the locks: re-raise.
            self._cleanup_quietly(progress)
            return self._ineligible("the side project could not start (see apply log)", progress)
        try:
            _verify_remote_health(self.entry, side_runtime, progress)
        except Exception as exc:
            self._cleanup_quietly(progress)
            raise hosting.HostingError(
                "blue_green_side_unhealthy: the new revision did not become healthy beside the "
                f"running one; the running revision keeps serving untouched ({exc})") from exc
        current = None
        try:
            current = self.edge.read_previous(self.caddy_name)
            switched = self.bg.swap_upstream(current, self.port, self.side_port)
            self.edge.configure(self.caddy_name, switched, current, log_path=apply_log)
        except Exception as exc:
            if current is not None:
                try:
                    self.edge.restore(self.caddy_name, current, log_path=apply_log)
                except Exception:
                    pass  # The apply rollback restores the same pre-apply route.
            self._cleanup_quietly(progress)
            raise hosting.HostingError(
                f"blue_green_switch_failed: the route stayed on the running revision ({exc})") from exc
        self.serving, self.route = True, switched
        if progress is not None:
            progress(f"Blue-green: route switched to the new revision on {self.side_port}")
        return True

    def base_up_command(self, prefix: str, pull_flag: str) -> str:
        """Step 6: shared services converge and rejoin the side network; colored
        ones are recreated. Never an unscoped up."""
        if not self.colored:
            raise hosting.HostingError("blue_green_internal: no colored services to recreate")
        shared = " ".join(shlex.quote(name) for name in self.shared)
        colored = " ".join(shlex.quote(name) for name in self.colored)
        if shared:
            first = (f"{prefix} up -d{pull_flag} --no-build --no-deps --remove-orphans {shared} && "
                     f"{{ {self.connect_script()}; }} && ")
            orphans = ""
        else:
            first, orphans = "", " --remove-orphans"
        return (first + f"{prefix} up -d{pull_flag} --no-build --no-deps --force-recreate "
                f"--renew-anon-volumes{orphans} {colored}")

    def teardown(self, progress=None) -> None:
        """Remove the side (containers with their anonymous volumes, network,
        side file); never the base's named volumes. Raises when incomplete."""
        from sandbox.hosting.network_ranges import release_command

        label = shlex.quote(f"label=com.docker.compose.project={self.project}")
        side_file = shlex.quote(self.side_file)
        _remote_checked(self.entry, (
            f"docker ps -aq --filter {label} | xargs -r docker rm -f -v >/dev/null && "
            f"{{ networks=$({self._owned_networks()}) || exit 1; "
            'for network in $networks; do '
            "containers=$(docker network inspect -f '{{range $k, $v := .Containers}}{{$k}} {{end}}' \"$network\") || exit 1; "
            'for c in $containers; do docker network disconnect -f "$network" "$c" >/dev/null 2>&1 || true; done; '
            'docker network rm "$network" >/dev/null || exit 1; done; } && '
            f"{{ {release_command(self.remote_home, self.runtime['compose_project'], side_only=True)}; }} && "
            f"rm -f {side_file}"), timeout=120)
        if progress is not None:
            progress("Blue-green: side project removed")

    def _owned_networks(self) -> str:
        label = shlex.quote(f"label=sandbox.hostside={self.runtime['compose_project']}")
        name = shlex.quote(f"name=^{re.escape(self.network)}$")
        return f"docker network ls -q --filter {label} --filter {name}"

    def finish(self, progress=None) -> None:
        """After the route is verified back on the base: the side is no longer
        a rollback target, then it goes (also a leftover from an earlier apply)."""
        self.serving, self.route = False, None
        try:
            # Idempotent: also clears a network or side file a partial teardown left.
            self.teardown(None)
        except Exception as exc:  # The base serves; the next apply or destroy removes it.
            if progress is not None:
                progress(f"Blue-green: side cleanup incomplete ({remote.redact_text(str(exc))[:200]})")

    def _cleanup_quietly(self, progress) -> None:
        try:
            self.teardown(progress)
        except Exception as exc:  # The base still serves; destroy also removes it.
            if progress is not None:
                progress(f"Blue-green: side cleanup incomplete ({remote.redact_text(str(exc))[:200]})")


def _run_compose(entry: dict, validated: dict, source_dir: str, runtime_dir: str,
                 runtime: dict, progress=None, apply_log: str | None = None,
                 *, force_recreate: bool = True,
                 runtime_convergence_proof: dict | None = None,
                 local_images_verified: bool = False,
                 local_images_delivered: dict[str, str] | None = None,
                 side_load: "_SideLoad | None" = None,
                 before_recreate=None, remote_home: str | None = None) -> None:
    """``before_recreate`` runs last before the containers are replaced, after every build."""
    _assert_login_service_applicable(validated)
    proof = runtime_convergence_proof or {}
    revisions = [proof.get(key) for key in (
        "requested_revision", "recorded_revision", "observed_runtime_revision",
    )]
    targeted_proven = (
        len(set(revisions)) == 1
        and isinstance(revisions[0], str)
        and re.fullmatch(r"[0-9a-f]{40}", revisions[0]) is not None
        and isinstance(proof.get("requested_config_digest"), str)
        and proof.get("requested_config_digest") == proof.get("recorded_config_digest")
        and proof.get("topology_state") == "ready"
        and proof.get("health_state") == "ready"
        and proof.get("source_revision_state") == "ready"
    )
    if not force_recreate and not targeted_proven:
        raise RuntimeError(
            "targeted Compose convergence requires exact source, config, and "
            "topology proof with ready health"
        )
    override = f"{runtime_dir}/compose.override.yml"
    env_file = f"{runtime_dir}/environment.env"
    rendered = runtime["compose_override"]
    if remote_home is not None:
        from sandbox.hosting import network_ranges
        rendered = network_ranges.compose_override(
            entry, home=remote_home, project=hosting.compose_project_name(validated),
            source_dir=source_dir, compose_files=validated["compose"]["files"],
            environment=runtime["environment"], base=rendered)
    prefix = _compose_prefix(validated, source_dir, override, env_file)
    init_services = tuple(validated["compose"].get("init_services", ()))
    side_admitted = False
    if side_load is not None:
        if init_services and side_load.strategy != "in-place":
            side_load._ineligible("init services run as Compose dependencies of the recreate", progress)
        elif force_recreate and not init_services:
            side_admitted = side_load.prepare(prefix, rendered, runtime["environment"], progress)
    try:
        _write_remote_text(entry, override, rendered, "0600")
        _write_remote_text(entry, env_file, runtime["environment"], "0600")
        from sandbox.hosting.apply_output import protects_direct
        # A protected apply opens and tightens the log itself, without following links.
        if apply_log and not is_owner_target(entry) and not protects_direct(entry):
            _remote_checked(
                entry,
                f"umask 077; : >> {shlex.quote(apply_log)}; chmod 0600 {shlex.quote(apply_log)}",
                timeout=30,
            )
        if validated.get("login_service"):
            _preflight_login_service(entry, prefix, validated, runtime.get("loopback_port"))
        runtime_services = [
            shlex.quote(validated["compose"]["service"]),
            *(shlex.quote(service) for service in validated["compose"].get("background_services", [])),
        ]
        service_args = " ".join(runtime_services)
        built_services = [validated["compose"]["service"], *validated["compose"].get("background_services", [])]
        build = validated["compose"].get("build", True)
        build_timeout = validated["compose"].get("build_timeout_seconds", 900)
        if not build:
            declared_services = [
                validated["compose"]["service"],
                *validated["compose"].get("background_services", []),
                *validated["compose"].get("init_services", []),
            ]
            # Claim used images before preflight (decision 0009); for --local-images,
            # record verified delivered artifact IDs so destroy can safely remove them.
            _record_built_images(entry, prefix, declared_services, runtime_dir, progress,
                                 mode="claim", recorded_images=local_images_delivered)
            _preflight_no_build_images(
                entry, prefix, declared_services, progress=progress,
            )
        initializer_marker = f"{runtime_dir}/.initializer-started-at"
        if force_recreate and init_services:
            _remote_checked(
                entry,
                "umask 077; "
                f"printf '%s\\n' \"$(date +%s)\" > {shlex.quote(initializer_marker)}; "
                f"chmod 0600 {shlex.quote(initializer_marker)}",
                timeout=30,
            )
        if force_recreate and build and init_services:
            init_args = " ".join(shlex.quote(service) for service in init_services)
            if progress is not None:
                progress("Initializer image build started")
            _record_built_images(entry, prefix, list(init_services), runtime_dir, progress, mode="pending")
            _build_checked(
                entry, prefix, f"{prefix} build --with-dependencies {init_args}", init_args,
                timeout=build_timeout, progress=progress, log_path=apply_log,
                log_phase="initializer_build",
            )
            _record_built_images(entry, prefix, list(init_services), runtime_dir, progress)
            if progress is not None:
                progress("Initializer image build completed")
        build_flag = " --build" if force_recreate and build else " --no-build"
        if progress is not None:
            progress(
                f"Compose {'build/recreate' if force_recreate else 'targeted convergence'} started "
                f"(timeout {build_timeout}s; "
                f"build={'enabled' if build else 'disabled'})"
            )
        # Replace the image's anonymous application volume on each deployment so
        # code/config changes are not shadowed by a previous container. Persistent
        # data must be declared as named volumes (for WordPress: database/uploads).
        converge_flags = (
            f"{build_flag} --force-recreate --always-recreate-deps --renew-anon-volumes"
            if force_recreate else " --no-build" if not build else ""
        )
        if force_recreate and build:
            # Build before touching containers: a build failure is then a known,
            # effect-free failure with its own phase in apply.log, instead of an
            # uncertain one buried in interleaved `up --build` output.
            # --with-dependencies: `up --no-build` below starts depends_on services
            # too, and on a fresh host their images do not exist yet.
            _record_built_images(entry, prefix, built_services, runtime_dir, progress, mode="pending")
            _build_checked(
                entry, prefix,
                f"{_build_context_probe_command(source_dir)}; "
                f"{prefix} build --with-dependencies {service_args}", service_args,
                timeout=build_timeout, progress=progress, log_path=apply_log,
                log_phase="compose_build",
            )
            _record_built_images(entry, prefix, built_services, runtime_dir, progress)
            converge_flags = " --no-build --force-recreate --always-recreate-deps --renew-anon-volumes"
    except Exception:
        if side_admitted:
            side_load.release_unused_admission(progress)
        raise
    pull_flag = " --pull never" if local_images_verified else ""
    command = f"{prefix} up -d{pull_flag}{converge_flags} --remove-orphans {service_args}"
    if side_admitted and side_load.start(prefix, env_file, progress, apply_log,
                                        images_verified=local_images_verified):
        command = side_load.base_up_command(prefix, pull_flag)
    publish_wait = _compose_publish_lock_wait(validated)
    command = _locked_host_compose_up(
        command, compose=validated["compose"], compose_project=runtime["compose_project"],
        loopback_port=runtime["loopback_port"], port_identity=runtime.get("port_identity"),
        port_engine_id=runtime.get("port_engine_id"), wait=publish_wait,
        login_gate=bool(validated.get("login_service")))
    if before_recreate is not None:
        before_recreate()
    try:
        _run_locked_compose_up(
            entry, command, timeout=build_timeout + publish_wait,
            progress=progress, log_path=apply_log,
            log_phase="compose_recreate" if force_recreate else "compose_converge",
        )
    except HostComposePublishBusy as exc:
        if side_load is None or not side_load.serving:
            raise
        # The route already moved to the new side: the runtime did change, so
        # this is an ordinary (uncertain) recreate failure, not a busy refusal.
        raise HostRemoteCommandFailed(
            "the route already moved to the new blue-green side, then the base up was "
            "refused busy (another target held the compose-publish lock); the new revision "
            "serves from the side; retry the apply to finish it",
            phase="compose_recreate", exit_code=exc.exit_code) from None
    if progress is not None:
        progress(f"Compose {'build/recreate' if force_recreate else 'targeted convergence'} completed")
    for init_service in init_services if force_recreate else ():
        evidence = _initializer_dependency_evidence(
            entry, f"{prefix} --profile jobs", init_service,
            marker_path=initializer_marker, log_path=apply_log,
        )
        status = evidence["status"]
        if status == "succeeded":
            if progress is not None:
                progress(f"Init service {init_service} completed as a Compose dependency")
            continue
        if status != "absent":
            reason = evidence.get("reason")
            explanation = f" ({reason})" if reason else ""
            raise RuntimeError(
                f"initializer {init_service} has {status} evidence{explanation}; refusing replay"
            )
        no_build = " --no-build" if not build else ""
        _remote_checked(
            entry,
            f"{prefix} --profile jobs run --rm --pull never{no_build}"
            f" {shlex.quote(init_service)}",
            timeout=900, progress=progress, log_path=apply_log,
            log_phase="initializer_run",
        )
    # Dependent services wait on their dependencies' healthchecks here, so a
    # fixed 300s budget left slow stacks half-started. Use the manifest's
    # Compose budget, and on failure name each service's container state.
    start_timeout = max(300, int(build_timeout))
    try:
        _remote_checked(
            entry,
            f"{prefix} up -d{pull_flag}{' --no-build' if not build else ''} --no-deps {service_args}",
            timeout=start_timeout,
            progress=progress, log_path=apply_log,
            log_phase="runtime_start",
        )
    except RuntimeError as exc:
        states = _compose_service_states(entry, prefix)
        if not states:
            raise
        raise RuntimeError(f"{exc}; service states: {states}") from exc



def _compose_service_states(entry: dict, prefix: str) -> str:
    """Return a bounded `service=state` summary, or "" when unobservable."""
    try:
        raw = _remote_checked(
            entry, f"{prefix} ps -a --format '{{{{.Service}}}}={{{{.State}}}}'", timeout=30)
    except RuntimeError:
        return ""
    pairs = [line.strip() for line in raw.splitlines()
             if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}=[a-z]{1,16}", line.strip())]
    return ", ".join(sorted(pairs)[:32])

def _verify_remote_derived_environment(entry: dict, validated: dict,
                                       source_dir: str, runtime_dir: str,
                                       expected_sha: str, progress=None,
                                       log_path: str | None = None,
                                       *, observation: dict | None = None) -> dict:
    """Fail closed when a running service did not receive the pushed revision."""
    derived = validated["deploy"].get("derived_environment", {})
    # Fingerprints attest build inputs through the receipt/model, not container Env.
    if not any(provider == "pushed_commit_sha" for provider in derived.values()):
        return {"state": "not_declared", "checks": []}
    observation = observation or _observe_host_runtime(
        validated, entry, source_dir, runtime_dir,
    )
    classified = _classify_host_observation(validated, observation, expected_sha)
    source = classified["source_revision"]
    if source["state"] != "ready":
        failed = next((item for item in source["checks"] if item["state"] != "match"), {})
        raise RuntimeError(
            f"deployed service {failed.get('service', 'unknown')} source revision check failed "
            f"for {failed.get('key', 'unknown')} (state={failed.get('state', 'unavailable')})"
        )
    return classified


def _read_host_logs(validated: dict, entry: dict, *, lines: int, service: str | None = None) -> str:
    from sandbox.hosting.server_logs import CAPPED, check_lines, pick_service, safe_output
    check_lines(lines)
    home = remote.resolve_sandbox_home(entry)
    source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    prefix = _compose_prefix(
        validated,
        source_dir,
        f"{runtime_dir}/compose.override.yml",
        f"{runtime_dir}/environment.env",
    )
    services = [
        validated["compose"]["service"],
        *validated["compose"].get("background_services", []),
        *validated["compose"].get("init_services", []),
    ]
    # Compose exits with "no such service" when a manifest still names a
    # runtime, background, or initializer service absent from deployed compose
    # files. That should not hide present logs or turn topology drift into a
    # generic command failure. Read the
    # declared service names first, then request logs only for that intersection
    # and emit a bounded diagnostic for every missing declaration.
    declared = _remote_checked(
        entry, f"{prefix} --profile {shlex.quote('*')} config --services", timeout=60,
    )
    available = {
        line.strip() for line in (declared or "").splitlines()
        if line.strip()
    }
    if pick_service(service, available):
        services = [service]
    present = [name for name in services if name in available]
    missing = [name for name in services if name not in available]
    chunks = [
        f"[missing service: {name}]\n" for name in missing
    ]
    if present:
        service_args = " ".join(shlex.quote(name) for name in present)
        command = f"{prefix} --profile '*' logs --no-color --tail {lines + 1} {service_args} | {CAPPED}"
        logs = _remote_checked(
            entry, "bash -o pipefail -c " + shlex.quote(command) + " 2>/dev/null",
            timeout=60, private_output=True,
        )
        chunks.append(safe_output(logs, lines=lines, by_service=True))
    if not chunks:
        chunks.append("[no declared services found in deployed compose configuration]\n")
    return remote.redact_text("".join(chunks), shown_log=True)


def _host_logs_unavailable(args, exc: Exception) -> None:
    message = remote.redact_text(str(exc))[:500]
    if args.json:
        print(json.dumps({"ok": False, "code": "host_logs_unavailable",
                          "message": message}, sort_keys=True))
        raise SystemExit(1)
    die(message)


def _print_host_logs(args, payload: dict) -> None:
    output = payload["output"]
    if args.json:
        print(json.dumps(payload))
    else:
        print(output, end="" if output.endswith("\n") or not output else "\n")


def _server_recorded_logs(args) -> dict | None:
    """``host logs`` for a target this controller never applied, or None.

    Only the server's own record names the target; with no record there the
    caller keeps its original refusal.
    """
    entry = remote.get_remote(args.remote)
    if not isinstance(entry, dict) or not can_operate_host(entry):
        return None
    from sandbox.commands.host_stack import _store
    from sandbox.hosting import server_logs
    try:
        listing = _store(entry, None).list()
    except ValueError:
        # No SSH address is registered, so the server cannot be asked.
        return None
    found = server_logs.recorded(
        listing.get("records") or [], name=getattr(args, "name", None),
        target=getattr(args, "target", None), environment=getattr(args, "environment", None))
    if found is None:
        return None
    project, environment = found
    if getattr(args, "apply_log", False):
        output = _read_apply_log(entry, project, environment, args.lines)
    else:
        output = server_logs.read_containers(
            lambda command: _remote_checked(entry, command, timeout=60, private_output=True),
            project, environment, lines=args.lines, service=getattr(args, "service", None))
    return {"ok": True, "project": project, "environment": environment, "output": output}


def _read_apply_log(entry: dict, project: str, environment: str, lines: int) -> str:
    """The end of a target's apply log. Older logs were written before redaction, so redact here."""
    from sandbox.hosting.server_logs import safe_output
    path = f"{remote.resolve_sandbox_home(entry)}/runtime/hosts/{project}/{environment}/apply.log"
    return safe_output(_remote_checked(entry, _host_apply_log_read_command(path, lines),
                                       timeout=60, private_output=True), lines=lines)


def _host_apply_log_read_command(path: str, lines: int) -> str:
    """Read a bounded apply-log tail with an explicit missing-file failure."""
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 1000:
        raise hosting.HostingError("--lines must be between 1 and 1000")
    from sandbox.hosting.server_logs import CAPPED
    quoted_path = shlex.quote(path)
    return (
        f"if [ -f {quoted_path} ] && [ -r {quoted_path} ]; then "
        f"{CAPPED} {quoted_path}; else "
        "printf '%s\\n' '[Sandbox] apply log unavailable: protected file is absent or unreadable' >&2; "
        "exit 44; fi"
    )


def _host_observation_command(prefix: str, services: list[str],
                              revision_keys: list[str], deadline_seconds: int,
                              *, config_paths: tuple[str, ...] = (),
                              source_dir: str = "") -> str:
    """Build one remote observer with one monotonic total deadline."""
    if len(services) > _HOST_OBSERVATION_MAX_SERVICES:
        raise ValueError("host observation exceeds the declared service limit")
    if len(revision_keys) > _HOST_OBSERVATION_MAX_KEYS:
        raise ValueError("host observation exceeds the revision-key limit")
    revision_format = (
        '{{json .Id}}{{printf "\\t"}}'
        '{{json (index .Config.Labels "com.docker.compose.service")}}'
    )
    for key in revision_keys:
        revision_format += (
            '{{range .Config.Env}}{{if eq (index (split . "=") 0) '
            + json.dumps(key) + '}}{{printf "\\t"}}{{json .}}{{end}}{{end}}'
        )
    payload = base64.b64encode(json.dumps({
        "prefix": prefix, "services": services,
        "revision_keys": revision_keys, "deadline_seconds": deadline_seconds,
        "revision_format": revision_format,
        "config_paths": list(config_paths),
        "source_dir": source_dir,
    }, separators=(",", ":")).encode()).decode()
    program = "\n".join((
        "import base64,hashlib,json,os,selectors,signal,subprocess,sys,time",
        f"MAX_OUTPUT_BYTES={_HOST_OBSERVATION_MAX_OUTPUT_BYTES}",
        f"MAX_ROWS={_HOST_OBSERVATION_MAX_ROWS}",
        f"MAX_CONFIGURED={_HOST_OBSERVATION_MAX_CONFIGURED_SERVICES}",
        f"MAX_PHASES={_HOST_OBSERVATION_MAX_PHASES}",
        "p=json.loads(base64.b64decode(sys.argv[1]));end=time.monotonic()+p['deadline_seconds']",
        "r={'schema_version':1,'complete':False,'configured_services':[],'rows':[],'revision_checks':[],'phases':[],'images':[],'config_digests':[],'source_head':None,'source_branch':None,'source_clean':False,'epoch_start':None,'epoch_end':None,'bounded':True}",
        "expired=False",
        "def stop(q):",
        " try:os.killpg(q.pid,signal.SIGKILL)",
        " except ProcessLookupError:pass",
        "def run(phase,command):",
        " global expired",
        " remaining=end-time.monotonic()",
        " if remaining<=0:",
        "  expired=True",
        "  if len(r['phases'])<MAX_PHASES:r['phases'].append({'phase':phase,'state':'deadline'})",
        "  return None",
        " q=subprocess.Popen(command,shell=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)",
        " selector=selectors.DefaultSelector();selector.register(q.stdout,selectors.EVENT_READ)",
        " raw=bytearray();truncated=False;timed_out=False",
        " while True:",
        "  remaining=end-time.monotonic()",
        "  if remaining<=0:",
        "   timed_out=True;expired=True;stop(q);break",
        "  ready=selector.select(remaining)",
        "  if not ready:",
        "   timed_out=True;expired=True;stop(q);break",
        "  chunk=os.read(q.stdout.fileno(),65536)",
        "  if not chunk:break",
        "  space=max(0,MAX_OUTPUT_BYTES-len(raw));raw.extend(chunk[:space])",
        "  if len(chunk)>space:truncated=True",
        " selector.close()",
        " if not timed_out:",
        "  remaining=end-time.monotonic()",
        "  if remaining<=0:timed_out=True;expired=True;stop(q)",
        "  else:",
        "   try:q.wait(timeout=remaining)",
        "   except subprocess.TimeoutExpired:timed_out=True;expired=True;stop(q)",
        " q.wait()",
        " if timed_out:",
        "  if len(r['phases'])<MAX_PHASES:r['phases'].append({'phase':phase,'state':'timeout'})",
        "  return None",
        " output=bytes(raw).decode('utf-8','replace');encoded=output.encode('utf-8')",
        " if len(encoded)>MAX_OUTPUT_BYTES:truncated=True",
        " output=encoded[:MAX_OUTPUT_BYTES].decode('utf-8','ignore')",
        " state='partial' if truncated else ('unavailable' if q.returncode else 'complete')",
        " if len(r['phases'])<MAX_PHASES:r['phases'].append({'phase':phase,'state':state,'bytes':len(output.encode('utf-8')),'truncated':truncated})",
        " return output",
        "quoted=' '.join(__import__('shlex').quote(x) for x in p['config_paths'])",
        "source=__import__('shlex').quote(p['source_dir'])",
        "git='env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C LC_ALL=C GIT_OPTIONAL_LOCKS=0 GIT_CONFIG_NOSYSTEM=1 git -c core.fsmonitor=false -c core.untrackedCache=false'",
        "epoch_command=\"(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true); docker info --format '{{.ID}}' 2>/dev/null; \"+git+\" -C \"+source+\" rev-parse HEAD; \"+git+\" -C \"+source+\" branch --show-current; \"+git+\" -C \"+source+\" status --porcelain; for f in \"+quoted+\"; do test -f \\\"$f\\\" && sha256sum -- \\\"$f\\\" || printf 'missing\\n'; done; \"+p['prefix']+\" ps --format json; \"+p['prefix']+\" --profile '*' images --format json\"",
        "marker=run('epoch_start',epoch_command)",
        "if marker is not None:r['epoch_start']='sha256:'+hashlib.sha256(marker.encode()).hexdigest()",
        "configured=None if expired else run('compose_config',p['prefix']+\" --profile '*' config --services\")",
        "if configured is not None:r['configured_services']=[x.strip() for x in configured.splitlines() if x.strip()][:MAX_CONFIGURED]",
        "git_state=None if expired else run('source_git',git+\" -C \"+source+\" rev-parse HEAD && \"+git+\" -C \"+source+\" branch --show-current && \"+git+\" -C \"+source+\" status --porcelain\")",
        "if git_state is not None:",
        " lines=git_state.splitlines();r['source_head']=lines[0] if lines else None;r['source_branch']=lines[1] if len(lines)>1 else None;r['source_clean']=len(lines)==2",
        "rows=None if expired else run('compose_runtime',p['prefix']+' ps --format json')",
        "if rows is not None:",
        " try:parsed=json.loads(rows)",
        " except Exception:parsed=None",
        " if isinstance(parsed,list):r['rows'].extend([x for x in parsed if isinstance(x,dict)][:MAX_ROWS])",
        " elif isinstance(parsed,dict):r['rows'].append(parsed)",
        " else:",
        "  for line in rows.splitlines():",
        "   if len(r['rows'])>=MAX_ROWS:break",
        "   try:item=json.loads(line)",
        "   except Exception:continue",
        "   if isinstance(item,dict):r['rows'].append(item)",
        "images=None if expired else run('compose_images',p['prefix']+' --profile \\'*\\' images --format json')",
        "if images is not None:",
        " try:parsed_imgs=json.loads(images)",
        " except Exception:parsed_imgs=None",
        " img_items=parsed_imgs if isinstance(parsed_imgs,list) else [parsed_imgs] if isinstance(parsed_imgs,dict) else []",
        " if not img_items:",
        "  for line in images.splitlines():",
        "   try:item=json.loads(line)",
        "   except Exception:continue",
        "   if isinstance(item,dict):img_items.append(item)",
        " for item in img_items[:32]:",
        "  if isinstance(item,dict):",
        "   service=item.get('Service') or item.get('Name');image_id=item.get('ID')",
        "   if service and image_id:r['images'].append({'name':str(service)[:128],'id':str(image_id)[:160]})",
        "if p['config_paths'] and not expired:",
        " command='for f in '+quoted+\"; do test -f \\\"$f\\\" && sha256sum -- \\\"$f\\\" || printf 'missing  %s\\n' \\\"$f\\\"; done\"",
        " digests=run('config_digests',command)",
        " if digests is not None:",
        "  for index,line in enumerate(digests.splitlines()[:len(p['config_paths'])]):",
        "   value=line.split()[0] if line.split() else ''",
        "   if len(value)==64:r['config_digests'].append({'name':str(index),'digest':'sha256:'+value})",
        "if p['revision_keys']:",
        " values={};expected={};valid=not expired;ids=[];row_services=set()",
        " for row in r['rows']:",
        "  ident=row.get('ID') or row.get('Id');service=row.get('Service')",
        "  if service not in p['services']:continue",
        "  if not isinstance(ident,str) or not 12<=len(ident)<=64 or any(c not in '0123456789abcdef' for c in ident) or ident in ids or service in row_services:valid=False",
        "  else:ids.append(ident);expected[ident]=service;row_services.add(service)",
        " valid=valid and len(ids)==len(p['services']) and len(set(p['services']))==len(p['services'])",
        " output=None",
        " if valid:",
        "  command='docker inspect --format '+__import__('shlex').quote(p['revision_format'])+' '+' '.join(__import__('shlex').quote(x) for x in ids)",
        "  output=run('source_revisions',command)",
        "  valid=output is not None and r['phases'][-1]['state']=='complete'",
        " if valid:",
        "  for line in output.splitlines():",
        "   fields=line.split('\\t')",
        "   try:ident=json.loads(fields[0]);service=json.loads(fields[1]);environment=[json.loads(x) for x in fields[2:]]",
        "   except Exception:valid=False;break",
        "   matches=[short for short in ids if isinstance(ident,str) and ident.startswith(short)]",
        "   if len(matches)!=1 or expected[matches[0]]!=service or service in values:valid=False;break",
        "   selected={}",
        "   for item in environment:",
        "    if not isinstance(item,str):valid=False;break",
        "    key,equals,value=item.partition('=')",
        "    if equals and key in p['revision_keys']:",
        "     if key in selected or len(value) not in (40,64) or any(c not in '0123456789abcdef' for c in value):valid=False;break",
        "     selected[key]=value",
        "   if not valid:break",
        "   values[service]=selected",
        "  valid=valid and set(values)==set(p['services']) and len(values)==len(p['services'])",
        " for service in p['services']:",
        "  for key in p['revision_keys']:",
        "   r['revision_checks'].append({'service':service,'key':key,'observed':values.get(service,{}).get(key) if valid else None})",
        "marker=None if expired else run('epoch_end',epoch_command)",
        "if marker is not None:r['epoch_end']='sha256:'+hashlib.sha256(marker.encode()).hexdigest()",
        "r['complete']=bool(r['phases']) and not expired and all(x['state']=='complete' for x in r['phases'])",
        "print(json.dumps(r,separators=(',',':')))",
    ))
    return shlex.join(["python3", "-c", program, payload])


def _observe_host_runtime(validated: dict, entry: dict, source_dir: str,
                          runtime_dir: str, *, deadline_seconds: int = 60,
                          transport_grace_seconds: int = 5) -> dict:
    if not isinstance(deadline_seconds, int) or isinstance(deadline_seconds, bool) \
            or not 1 <= deadline_seconds <= 300:
        raise ValueError("host observation deadline must be between 1 and 300 seconds")
    if (not isinstance(transport_grace_seconds, int)
            or isinstance(transport_grace_seconds, bool)
            or not 0 <= transport_grace_seconds <= 5):
        raise ValueError("host observation transport grace must be between 0 and 5 seconds")
    services = [validated["compose"]["service"],
                *validated["compose"].get("background_services", [])]
    revision_keys = sorted(
        key for key, provider in validated["deploy"].get("derived_environment", {}).items()
        if provider == "pushed_commit_sha"
    )
    prefix = _compose_prefix(validated, source_dir,
                             f"{runtime_dir}/compose.override.yml",
                             f"{runtime_dir}/environment.env")
    compose_paths = tuple(
        f"{source_dir}/{name}" for name in validated["compose"]["files"])
    if len(compose_paths) + 3 > _HOST_OBSERVATION_MAX_CONFIG_DIGESTS:
        raise ValueError("host observation exceeds the Compose config digest limit")
    raw = _remote_checked(
        entry, _host_observation_command(
            prefix, services, revision_keys, deadline_seconds,
            config_paths=(*compose_paths,
                          f"{runtime_dir}/compose.override.yml",
                          f"{runtime_dir}/environment.env",
                          f"{runtime_dir}/recovery-phases.json"),
            source_dir=source_dir,
        ),
        timeout=deadline_seconds + transport_grace_seconds,
    )
    if len((raw or "").encode("utf-8", "replace")) > _HOST_OBSERVATION_MAX_RECEIPT_BYTES:
        return {"schema_version": 1, "complete": False, "bounded": True,
                "configured_services": [], "rows": [], "revision_checks": [],
                "images": [], "config_digests": [],
                "phases": [{"phase": "observation", "state": "receipt_too_large"}]}
    try:
        receipt = json.loads((raw or "").strip())
    except (TypeError, ValueError, json.JSONDecodeError):
        receipt = {"schema_version": 1, "complete": False,
                   "configured_services": [], "rows": [], "revision_checks": [],
                   "images": [], "config_digests": [],
                   "phases": [{"phase": "observation", "state": "unavailable"}]}
    if not isinstance(receipt, dict):
        raise RuntimeError("remote host observation returned an invalid receipt")
    for key, default in (("complete", False), ("configured_services", []),
                         ("rows", []), ("revision_checks", []), ("phases", []),
                         ("images", []), ("config_digests", [])):
        receipt.setdefault(key, default)
    def bounded_list(value, limit):
        return list(value)[:limit] if isinstance(value, list) else []
    receipt["configured_services"] = bounded_list(
        receipt["configured_services"], _HOST_OBSERVATION_MAX_CONFIGURED_SERVICES,
    )
    receipt["rows"] = bounded_list(receipt["rows"], _HOST_OBSERVATION_MAX_ROWS)
    receipt["revision_checks"] = bounded_list(
        receipt["revision_checks"],
        _HOST_OBSERVATION_MAX_SERVICES * _HOST_OBSERVATION_MAX_KEYS,
    )
    receipt["phases"] = bounded_list(receipt["phases"], _HOST_OBSERVATION_MAX_PHASES)
    receipt["images"] = bounded_list(receipt["images"], 32)
    receipt["config_digests"] = bounded_list(
        receipt["config_digests"], _HOST_OBSERVATION_MAX_CONFIG_DIGESTS)
    receipt["bounded"] = True
    return receipt


def _classify_host_observation(validated: dict, observation: dict,
                               expected_revision: str | None = None) -> dict:
    services = [validated["compose"]["service"],
                *validated["compose"].get("background_services", [])]
    configured_values = observation.get("configured_services", [])
    configured_values = configured_values if isinstance(configured_values, list) else []
    row_values = observation.get("rows", [])
    row_values = row_values if isinstance(row_values, list) else []
    check_values = observation.get("revision_checks", [])
    check_values = check_values if isinstance(check_values, list) else []
    phase_values = observation.get("phases", [])
    phase_values = phase_values if isinstance(phase_values, list) else []
    configured_all = {str(item) for item in configured_values if item}
    configured = [service for service in services if service in configured_all]
    rows = [item for item in row_values[:_HOST_OBSERVATION_MAX_ROWS]
            if isinstance(item, dict)]
    observed = {str(item.get("Service")): item for item in rows if item.get("Service")}
    running = [service for service in services
               if (observed.get(service) or {}).get("State") == "running"]
    missing_from_compose = sorted(set(services).difference(configured))
    missing_from_runtime = sorted(set(services).difference(running))
    topology = {"state": "degraded" if missing_from_compose or missing_from_runtime else "ready",
                "declared_services": services, "compose_services": configured,
                "running_services": running, "missing_from_compose": missing_from_compose,
                "missing_from_runtime": missing_from_runtime}
    service_rows = [{"service": service,
                     "state": (observed.get(service) or {}).get("State") or "unknown",
                     "health": (observed.get(service) or {}).get("Health") or "unknown"}
                    for service in services]
    if not observation.get("complete"):
        health = {"state": "unavailable", "reason": "remote observation was partial"}
    elif not configured or not rows:
        health = {"state": "unknown", "reason": "Compose returned incomplete service evidence"}
    elif topology["state"] != "ready":
        health = {"state": "degraded", "reason": "declared service topology differs from Compose/runtime"}
    elif any(item["state"] != "running" for item in service_rows):
        health = {"state": "degraded", "reason": "one or more services are not running"}
    elif any(item["health"] == "unknown" for item in service_rows):
        health = {"state": "unverified", "reason": "one or more running services have unknown health"}
    elif any(item["health"] != "healthy" for item in service_rows):
        health = {"state": "degraded", "reason": "one or more services are not healthy"}
    else:
        health = {"state": "ready"}
    checks = []
    # Shared blue-green services keep their container across revisions
    # (docs/research/blue-green-stack-apply.md); only colored ones must carry it.
    from sandbox.hosting.blue_green import revision_exempt
    exempt = revision_exempt(validated)
    for raw in check_values[
            :_HOST_OBSERVATION_MAX_SERVICES * _HOST_OBSERVATION_MAX_KEYS]:
        if not isinstance(raw, dict) or raw.get("service") in exempt:
            continue
        observed_revision = raw.get("observed")
        state = ("match" if expected_revision and observed_revision == expected_revision
                 else "missing" if not observed_revision else "mismatch")
        item = {"service": raw.get("service"), "key": raw.get("key"),
                "provider": "pushed_commit_sha",
                "expected": expected_revision,
                "state": state}
        if (state == "mismatch" and isinstance(observed_revision, str)
                and re.fullmatch(r"[0-9a-f]{7,40}", observed_revision)):
            item["observed"] = observed_revision
        checks.append(item)
    expected_pairs = {
        (service, key)
        for service in services if service not in exempt
        for key, provider in validated["deploy"].get("derived_environment", {}).items()
        if provider == "pushed_commit_sha"
    }
    actual_pairs = {(item["service"], item["key"]) for item in checks}
    source_ready = (bool(expected_pairs) and actual_pairs == expected_pairs
                    and len(checks) == len(expected_pairs) and all(
        item["state"] == "match" for item in checks
    ))
    distinct_observed = {
        item["observed"] for item in checks
        if "observed" in item and item["state"] == "mismatch"
    }
    if source_ready:
        observed_runtime_rev = expected_revision
    elif (distinct_observed and len(distinct_observed) == 1
          and all(item["state"] == "mismatch" for item in checks)):
        observed_runtime_rev = next(iter(distinct_observed))
    else:
        observed_runtime_rev = None
    return {"complete": bool(observation.get("complete")), "services": service_rows,
            "topology": topology, "health": health,
            "source_revision": {"state": "not_declared" if not expected_pairs else
                                "ready" if source_ready
                                else "degraded", "checks": checks},
            "observed_runtime_revision": observed_runtime_rev,
            "phases": phase_values[:_HOST_OBSERVATION_MAX_PHASES]}


class _HostRuntimeObservationNotReady(RuntimeError):
    """Bounded post-Compose observation failure with safe last evidence."""

    def __init__(self, message: str, *, observation: dict, classified: dict,
                 stable: bool = False) -> None:
        super().__init__(message)
        self.observation = observation
        self.classified = classified
        self.stable = stable


def _unavailable_host_observation() -> dict:
    return {
        "schema_version": 1,
        "complete": False,
        "bounded": True,
        "configured_services": [],
        "rows": [],
        "revision_checks": [],
        "images": [],
        "config_digests": [],
        "phases": [{"phase": "observation", "state": "unavailable"}],
    }


def _host_observation_is_exact_ready(validated: dict, classified: dict,
                                     expected_revision: str) -> bool:
    source_required = any(provider == "pushed_commit_sha" for provider in
                          validated["deploy"].get("derived_environment", {}).values())
    return (
        classified.get("complete") is True
        and classified["topology"]["state"] == "ready"
        and classified["health"]["state"] == "ready"
        and (
            not source_required
            or _source_revision_evidence_ready(validated, classified, expected_revision)
        )
    )


def _host_observation_has_stable_contradiction(classified: dict) -> bool:
    source_checks = classified.get("source_revision", {}).get("checks", [])
    if any(item.get("state") == "mismatch" for item in source_checks
           if isinstance(item, dict)):
        return True
    topology = classified.get("topology", {})
    return (
        classified.get("complete") is True
        and bool(topology.get("missing_from_compose"))
    )


_NOT_READY_SERVICES_NAMED = 8
# Only Compose's own words reach the message; anything else reads "unknown".
_COMPOSE_STATES = frozenset({"created", "running", "paused", "restarting", "removing", "exited", "dead"})
_COMPOSE_HEALTH = frozenset({"starting", "healthy", "unhealthy"})


def _not_ready_services(observation: dict, classified: dict) -> str:
    """``web running/unhealthy; worker running/no health check`` for a complete observation."""
    if classified.get("complete") is not True:
        return ""
    rows = {str(row.get("Service")): row for row in observation.get("rows") or []
            if isinstance(row, dict)}

    def word(value, known) -> str:
        return value if isinstance(value, str) and value in known else "unknown"

    named = []
    for item in classified.get("services") or []:
        state, health = item["state"], item["health"]
        if state == "running" and health == "healthy":
            continue
        row = rows.get(item["service"])
        if row is None:
            named.append(f"{item['service'][:64]} not running")
            continue
        # Compose gives an empty Health for a container without a health check. A
        # missing field proves nothing, so it stays "unknown".
        shown = "no health check" if row.get("Health") == "" else word(health, _COMPOSE_HEALTH)
        named.append(f"{item['service'][:64]} {word(state, _COMPOSE_STATES)}/{shown}")
    rest = len(named) - _NOT_READY_SERVICES_NAMED
    return "; ".join(named[:_NOT_READY_SERVICES_NAMED]) + (f"; and {rest} more" if rest > 0 else "")


def _poll_post_compose_host_observation(
        validated: dict, entry: dict, source_dir: str, runtime_dir: str,
        expected_revision: str, *,
        deadline_seconds: float = _HOST_POST_COMPOSE_OBSERVATION_DEADLINE_SECONDS,
        initial_backoff_seconds: float =
        _HOST_POST_COMPOSE_OBSERVATION_INITIAL_BACKOFF_SECONDS,
        max_backoff_seconds: float =
        _HOST_POST_COMPOSE_OBSERVATION_MAX_BACKOFF_SECONDS) -> tuple[dict, dict]:
    """Poll only read-only whole-runtime evidence after Compose has completed."""
    if (not isinstance(deadline_seconds, (int, float))
            or isinstance(deadline_seconds, bool)
            or not 0 < deadline_seconds <= 120):
        raise ValueError("post-Compose observation deadline must be between 0 and 120 seconds")
    if (not isinstance(initial_backoff_seconds, (int, float))
            or isinstance(initial_backoff_seconds, bool)
            or not 0 < initial_backoff_seconds <= 10):
        raise ValueError("post-Compose observation backoff must be between 0 and 10 seconds")
    if (not isinstance(max_backoff_seconds, (int, float))
            or isinstance(max_backoff_seconds, bool)
            or not initial_backoff_seconds <= max_backoff_seconds <= 10):
        raise ValueError("post-Compose maximum backoff must be between initial backoff and 10 seconds")

    end = time.monotonic() + float(deadline_seconds)
    backoff = float(initial_backoff_seconds)
    last_observation = _unavailable_host_observation()
    last_classified = _classify_host_observation(
        validated, last_observation, expected_revision)
    renewals = 0
    last_wall, last_mono = time.time(), time.monotonic()
    while True:
        wall, mono = time.time(), time.monotonic()
        if ((wall - last_wall) - (mono - last_mono) > _HOST_SUSPEND_GAP_SECONDS
                and renewals < _HOST_POST_COMPOSE_OBSERVATION_MAX_RENEWALS):
            renewals += 1
            end = mono + float(deadline_seconds)
            backoff = float(initial_backoff_seconds)
        last_wall, last_mono = wall, mono
        remaining = end - time.monotonic()
        if remaining < 1:
            break
        attempt_deadline = max(
            1,
            min(_HOST_POST_COMPOSE_OBSERVATION_ATTEMPT_SECONDS,
                int(remaining) if remaining >= 1 else 1),
        )
        try:
            last_observation = _observe_host_runtime(
                validated, entry, source_dir, runtime_dir,
                deadline_seconds=attempt_deadline,
                transport_grace_seconds=0,
            )
            last_classified = _classify_host_observation(
                validated, last_observation, expected_revision)
        except (RuntimeError, ValueError, subprocess.SubprocessError, OSError):
            # A read-only transport/parse failure may be transient. Retain the
            # last successful evidence, or the bounded unavailable receipt.
            pass
        else:
            if _host_observation_is_exact_ready(
                    validated, last_classified, expected_revision):
                return last_observation, last_classified
            if _host_observation_has_stable_contradiction(last_classified):
                raise _HostRuntimeObservationNotReady(
                    "remote runtime observation contains stable contradictory evidence",
                    observation=last_observation, classified=last_classified,
                    stable=True,
                )
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(backoff, remaining))
        backoff = min(float(max_backoff_seconds), backoff * 2)

    not_ready = _not_ready_services(last_observation, last_classified)
    raise _HostRuntimeObservationNotReady(
        "remote runtime source/topology/health did not become fully ready before deadline"
        + (f": {not_ready}" if not_ready else ""),
        observation=last_observation, classified=last_classified,
    )


def _host_config_digest(validated: dict, runtime: dict, *, binding_key: bytes | None = None) -> str:
    environment = str(runtime.get("environment") or "")
    if binding_key is None:
        # Compatibility callers without rendered secrets retain a deterministic
        # non-secret shape. Public apply always supplies the owner key.
        environment_identity = canonical_digest({
            "keys": sorted(line.partition("=")[0] for line in environment.splitlines()
                           if line and "=" in line)})
    else:
        environment_identity = "sha256:" + hmac.new(
            binding_key, b"hosting-config-environment-v1\0" + environment.encode(),
            hashlib.sha256).hexdigest()
    payload = {
        "compose": validated["compose"],
        "compose_override": runtime.get("compose_override"),
        "environment_identity": environment_identity,
        "services": [validated["compose"]["service"],
                     *validated["compose"].get("background_services", [])],
    }
    if runtime.get("port_allocation") is not None:
        payload["port_allocation"] = runtime["port_allocation"]
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _registered_host_identity(entry: dict, remote_name: str, home: str) -> str:
    """Bind the non-secret registered target without persisting private values."""
    if is_owner_target(entry):
        if remote_name != entry.remote_name or home != entry.sandbox_home():
            raise RecoveryAuthorityError("server CLI owner target changed")
        return entry.identity_digest()
    from sandbox.delivery.context import registered_host_digest
    return registered_host_digest(entry, remote_name, home)


def _desired_edge_intent(validated: dict, entry: dict) -> dict:
    """Return the canonical non-secret edge and DNS intent for one registration."""
    plan = hosting.desired_plan(
        validated, entry.get("origin_ipv4"), entry.get("origin_ipv6"))
    intent = {
        "records": sorted(({
            "hostname": item.get("hostname"), "address": item.get("address"),
            "proxied": item.get("proxied"), "mode": item.get("mode"),
            "target": item.get("target"),
        } for item in plan["records"]),
            key=lambda item: (str(item["hostname"]), str(item["address"]))),
        "routes": list(validated.get("routes") or []),
        "certificate_hostnames": sorted(
            {str(item.get("hostname")) for item in validated.get("routes", [])}),
        "proxied": bool((validated.get("cloudflare") or {}).get("proxied")),
        "healthcheck_path": (validated.get("healthcheck") or {}).get("path"),
        "basic_auth": {
            "enabled": bool(validated.get("basic_auth")),
            "username": (validated.get("basic_auth") or {}).get("username"),
        },
    }
    cache_purge = (validated.get("cloudflare") or {}).get("cache_purge") or {}
    if cache_purge.get("enabled") is True:
        intent["cache_purge"] = cache_purge
    if plan.get("external_dns"):
        intent["external_dns"] = list(plan["external_dns"])
    dns_coverage = validated.get("dns_coverage") or {}
    if dns_coverage.get("mode") == "shared":
        intent["dns_coverage"] = {"mode": "shared", "zone": dns_coverage["zone"]}
    elif dns_coverage.get("mode") == "exact" and dns_coverage.get("drift_rule") is True:
        intent["dns_coverage"] = {"mode": "exact", "zone": dns_coverage["zone"], "drift_rule": True}
    return validate_edge_intent(intent)


def _no_origin_address(remote_name: str) -> str:
    return (f"remote '{remote_name}' has no public origin address; "
            "run `./sb remote set-origin`")


# What ``host plan`` says for each cause. Fixed text only: the refusals themselves can
# hold configured values, such as the path of the ACME client.
_WILDCARD_BLOCKERS = {
    "front_door_not_nginx": "cloudflare.dns: wildcard needs the nginx front door on this remote",
    "zone_not_found": "the parent of the host names is not a Cloudflare zone this token can manage; "
                      "every host name must sit directly under the zone",
    "name_has_own_record": "a declared host name has its own DNS record that this target did not "
                           "create; remove it or use cloudflare.dns: exact",
    "names_below_name": "DNS names exist below a declared host name, so the wildcard would not "
                        "answer for it; use cloudflare.dns: exact",
    "wildcard_dns_conflict": "the zone's wildcard DNS record does not match this remote; correct "
                             "it in Cloudflare",
    "zone_not_listed": "the zone is not in tailnet_names.zones, so no certificate can be issued",
    "issuer_not_configured": "tailnet_names is missing or not valid in sandbox.local.yml",
    "acme_client_missing": "the ACME client lego was not found; install it or correct "
                           "tailnet_names.lego",
    "acme_client_untrusted": "the ACME client lego is not trusted; check its location, owner, "
                             "permissions and tailnet_names.lego_sha256",
    "issuer_not_ready": "the wildcard certificate issuer is not ready",
    "refused": "host apply refuses this wildcard target",
}


def _wildcard_front_door_cause(exc: BaseException) -> str:
    """The ``_WILDCARD_BLOCKERS`` key of a front-door refusal, from its codes only."""
    from sandbox.hosting.front_door import wildcard_cert
    from sandbox.hosting.tailnet_names import models
    code = getattr(exc, "code", None)
    if code == wildcard_cert.WILDCARD_DNS_CONFLICT:
        return "wildcard_dns_conflict"
    if code != wildcard_cert.WILDCARD_ISSUER_UNAVAILABLE:
        return "refused"
    # The issuer check wraps the broker's own refusal; only an unlisted zone has none.
    if exc.__context__ is None:
        return "zone_not_listed"
    return {models.CONFIG_MISSING: "issuer_not_configured",
            models.CONFIG_INVALID: "issuer_not_configured",
            models.ACME_CLIENT_MISSING: "acme_client_missing",
            models.ACME_CLIENT_UNTRUSTED: "acme_client_untrusted",
            }.get(getattr(exc.__context__, "code", None), "issuer_not_ready")


def _host_plan_blockers(validated: dict, entry: dict, remote_name: str,
                        target_record) -> list[dict]:
    """What ``host apply`` refuses with this manifest and remote, found by reads alone.

    Each entry repeats a check apply makes itself. Anything only possible or only
    likely to fail (a provider that did not answer, a service whose image may bring
    its own health check) is not a blocker. A shared zone coverage refusal stays
    exit-0 data under ``dns_coverage`` (spec 070).
    """
    blockers = []
    if not entry.get("origin_ipv4"):
        blockers.append({"code": "origin_address_missing",
                         "message": _no_origin_address(remote_name)})
    elif hosting.wildcard_zone(validated):
        try:
            # The front door needs no provider, so it is checked before the client.
            _host_edge_wildcard_front_door(validated, entry)
            _wildcard_preflight(entry, validated, target_record, cloudflare.Client())
        except hosting.HostingError as exc:
            cause = getattr(exc, "wildcard_cause", "refused")
            blockers.append({"code": "wildcard_certificate_unavailable", "cause": cause,
                             "message": _WILDCARD_BLOCKERS[cause]})
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            pass  # The provider or the server did not answer: nothing is proven.
    return blockers


def _guarded_host_apply_plan(validated: dict, entry: dict, remote_name: str,
                             *, allow_zone_ssl_change: bool) -> dict:
    """Recompute every registration-derived apply precondition under its guard."""
    if not can_operate_host(entry):
        raise hosting.HostingError("registered remote changed before host apply")
    if not entry.get("origin_ipv4"):
        raise hosting.HostingError(_no_origin_address(remote_name))
    plan = hosting.desired_plan(
        validated, entry.get("origin_ipv4"), entry.get("origin_ipv6"))
    plan["remote"] = remote_name
    plan["remote_selection"] = "explicit"
    plan["cloudflare"] = _cloudflare_drift(plan)
    managed = (plan["cloudflare"] or {}).get("provider_managed")
    if managed:
        names = ", ".join(f"{row['hostname']} ({row['type']})" for row in managed)
        raise hosting.HostingRefusal(
            "dns_record_provider_managed",
            f"Cloudflare itself manages the DNS record of {names}, usually for a Worker custom "
            "domain, so Sandbox cannot point it at this server. Remove the custom domain from the "
            "Worker, or take the hostname out of the manifest, then apply again. Nothing was changed")
    ssl = (plan["cloudflare"].get("ssl") if
           isinstance(plan.get("cloudflare"), dict) else None)
    if ssl and not allow_zone_ssl_change:
        non_strict = [zone for zone, mode in ssl.items() if mode != "strict"]
        if non_strict:
            raise hosting.HostingError(
                "these zones require --allow-zone-ssl-change: " +
                ", ".join(non_strict))
    return plan


def _control_dns_failure(exc: BaseException) -> str:
    """What the control connection said about its missing DNS record, else empty."""
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(seen) < 8 and not any(current is item for item in seen):
        detail = remote._dns_detail(current)
        if detail:
            return detail.removeprefix(": ")
        seen.append(current)
        current = current.__cause__ or current.__context__
    return ""


def _identity_failure(exc: BaseException, remote_name: str) -> str:
    """The cause of a failed identity read, from fixed texts; never the error's own."""
    detail = _control_dns_failure(exc)
    if detail:
        return detail
    from sandbox.application.server_cli_exec_cause import CAUSES, failure_cause
    return (f"{CAUSES[failure_cause(exc)].text} ({type(exc).__name__}); check it with "
            f"`{shlex.join(['./sb', 'remote', 'service', 'status', remote_name])}`")


def _target_identity_unavailable(exc: BaseException, remote_name: str) -> RecoveryAuthorityError:
    return RecoveryAuthorityError(
        f"recovery_target_identity_unavailable: {_identity_failure(exc, remote_name)}")


def _authenticated_machine_identity(remote_name: str, *, allow_partial: bool = False) -> str:
    """Use the authenticated identity port; optional telemetry is independent."""
    from sandbox.hosting.server_cli_target import selected_owner_target
    current = selected_owner_target(remote_name)
    if current is not None:
        return current.require_current().target_identity
    from sandbox.resources.context import authenticated_target_identity
    try:
        return authenticated_target_identity(remote_name)["target_identity"]
    except RemoteProtocolError as exc:
        if exc.code == "remote_runtime_revision_mismatch":
            raise
        raise _target_identity_unavailable(exc, remote_name) from exc
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise _target_identity_unavailable(exc, remote_name) from exc


@contextmanager
def _registered_recovery_authority(validated: dict, remote_name: str, operation: dict,
                                   authority: dict, *, lease: bool = False):
    """Hold supported registration stable from validation through commit.

    With ``lease`` (edge continuation), also hold the remote target lease (spec 081
    rollout). It is taken here, inside recovery's target serialization and before any
    effect is recorded, so another controller's lease is a refusal with no effect.
    """
    with remote.registered_remote_lock(remote.registration_lock_name(remote_name)):
        current = host_target(remote_name)
        if not can_operate_host(current):
            raise RecoveryAuthorityError("registered remote is unavailable")
        home = remote.resolve_sandbox_home(current)
        expected = operation.get("evidence") or {}
        if (_registered_host_identity(current, remote_name, home) !=
                expected.get("host_identity")):
            raise RecoveryAuthorityError("registered remote changed")
        machine_identity = _authenticated_machine_identity(remote_name)
        if machine_identity != expected.get("machine_identity"):
            raise RecoveryAuthorityError("stable machine identity changed")
        try:
            expected_edge_intent = validate_edge_intent(expected.get("edge_intent"))
            val = {key: value for key, value in validated.items() if key != "dns_coverage"}
            if "dns_coverage" in expected_edge_intent:
                val["dns_coverage"] = expected_edge_intent["dns_coverage"]
            current_edge_intent = _desired_edge_intent(val, current)
        except ValueError:
            raise RecoveryAuthorityError("registered edge intent is invalid") from None
        if (canonical_digest(current_edge_intent) !=
                expected.get("edge_intent_digest") or
                current_edge_intent != expected_edge_intent):
            raise RecoveryAuthorityError("registered edge intent changed")
        held = None
        if lease:
            try:
                held = _acquire_host_apply_lease(current, validated)
            except hosting.HostingError as exc:
                raise RecoveryAuthorityError(str(exc)) from None
        authority["entry"] = current
        authority["machine_identity"] = machine_identity
        authority["edge_intent"] = current_edge_intent
        try:
            yield
        finally:
            authority.clear()
            _release_host_apply_lease(current, held)


def _nonsecret_host_intent(validated: dict) -> str:
    declared_secrets = validated.get("secrets") or {}
    secret_shape = {
        name: sorted((declared_secrets.get(name) or {}).keys())
        for name in ("values", "required", "generated")
        if isinstance(declared_secrets.get(name), dict)
    }
    provider_profiles = declared_secrets.get("provider_profiles", {})
    return canonical_digest({
        "project": validated.get("project"),
        "environment": validated.get("environment"),
        "compose": validated.get("compose"),
        "deploy": validated.get("deploy"),
        "routes": validated.get("routes"),
        "healthcheck": validated.get("healthcheck"),
        "cloudflare": validated.get("cloudflare"),
        "edge_cache": (validated.get("cloudflare") or {}).get("cache_purge"),
        "basic_auth": {key: value for key, value in
                       (validated.get("basic_auth") or {}).items()
                       if key != "password"},
        "secret_shape": secret_shape,
        **({"provider_profiles": provider_profiles} if provider_profiles else {}),
        **({"provider_scope": declared_secrets["provider_scope"]}
           if declared_secrets.get("provider_scope") else {}),
    })


def _durable_host_context(project_dir: str) -> dict:
    from sandbox.delivery.admission import validate_durable_context
    return validate_durable_context(project_dir)


def _host_apply_argv(validated: dict, remote_name: str, args=None) -> list[str]:
    """Fixed apply intent shared by guidance and genuine nested submission."""
    argv = ["host", "apply", "--project-dir",
            validated.get('manifest_root') or validated['project_root'],
            "--remote", remote_name, "--environment", validated["environment"], "--confirm"]
    for name in ("local_images", "reallocate_loopback_port", "expected_generation",
                 "original_request_id", "lock_wait"):
        value = getattr(args, name, None)
        if value is not None:
            argv.extend(("--" + name.replace('_', '-'), str(value)))
    for name in ("allow_zone_ssl_change", "allow_record_overwrite", "purge_edge_cache", "json"):
        if getattr(args, name, False):
            argv.append("--" + name.replace('_', '-'))
    if getattr(args, "generate_secrets", False):
        argv.append("--generate")
    return argv


def _host_delivery_guidance(validated: dict, remote_name: str, *,
                            request_id: str | None = None, source_commit: str | None = None,
                            timeout: int = 900, json_output: bool = False, apply_args=None,
                            source_branch_token: str | None = None) -> list[str]:
    """A reviewable argv template, never an implicit job submission.

    `sb host stack up` submits exactly this argv, with its own request id,
    resolved commit and a timeout sized to the build.
    """
    executable = str(Path(__file__).resolve().parents[2] / 'sb')
    if source_commit is None:
        try:
            source_commit = _resolve_host_source_commit(validated["project_root"])
        except Exception:
            source_commit = "<full-clean-HEAD>"
    if request_id is None:
        import secrets
        req_token = secrets.token_hex(6)
        env_name = validated.get("environment", "env")
        request_id = f"deploy-{env_name}-{req_token}"
    from sandbox.hosting.server_cli_target import selected_owner_target
    owner_target = selected_owner_target(remote_name)
    apply_argv = _host_apply_argv(validated, remote_name, apply_args)
    if source_branch_token is not None:
        apply_argv.append(source_branch_token)
    if owner_target is not None:
        from sandbox.application.server_cli import local_server_cli_submission_argv
        context = owner_target.require_current()
        return local_server_cli_submission_argv(context.owner,
            apply_argv,
            project_dir=validated["project_root"], request_id=request_id,
            source_commit=source_commit, timeout_seconds=int(timeout), parent_job_id=context.job_id)
    # Admission binds the job to exactly the source root; without
    # --exact-project-dir, job-start would record the checkout above a source
    # in a subfolder and the apply would refuse with recovery_source_mismatch.
    return [executable, "job-start", "--local", "--project-dir", validated["project_root"],
            "--exact-project-dir", "--request-id", request_id, "--source-commit", source_commit,
            "--timeout", str(int(timeout)), *(["--json"] if json_output else []),
            "--", executable, *apply_argv]


def _submit_existing_owner_apply(validated: dict, args) -> bool:
    """An outer owner CLI is a parent, never application-source authority."""
    from sandbox.hosting.server_cli_target import selected_owner_target
    target = selected_owner_target(args.remote)
    if target is None:
        return False
    context = target.require_current()
    source_branch_token = None
    if validated.get("stack"):
        if Path(context.project_root).resolve() == Path(validated['project_root']).resolve():
            return False
    else:
        # Parentage comes from the kernel-proven retained row, never argv/env.
        # A local child must pass ordinary admission before it can run effects.
        if context.parent_job_id is not None:
            _durable_host_context(validated['project_root'])
            return False
        from sandbox.hosting.server_cli_dispatch import bound_source_branch, SOURCE_BRANCH_OPTION
        if bound_source_branch(validated['project_root']) is None:
            raise hosting.HostingError('recovery_source_mismatch')
        source_branch_token = next(value for value in context.argv
                                   if value.startswith(SOURCE_BRANCH_OPTION + '='))
    dirty, untracked = remote.capture_uncommitted(validated['project_root'])
    if dirty or untracked:
        raise hosting.HostingError('recovery_source_dirty')
    # Stacks use their owned rendered worktree. Project-dir uses only the
    # exact retained staged root/HEAD checked by bound_source_branch, never
    # the parent's generic source identity as delivery authority. The local
    # child must earn that authority through ordinary durable admission.
    # Submit while this parent is live; never replay its prepare argv later.
    source_commit = _resolve_host_source_commit(validated['project_root'])
    if not validated.get('stack') and source_commit != context.source_commit:
        raise hosting.HostingError('recovery_source_mismatch')
    _validate_apply_source(validated)
    argv = _host_delivery_guidance(validated, args.remote,
        request_id=context.request_id, source_commit=source_commit,
        timeout=900, json_output=True, apply_args=args, source_branch_token=source_branch_token)
    from sandbox.commands.host_stack import _submit
    job_id = _submit(argv)
    print(json.dumps({"ok": True, "status": "accepted", "job_id": job_id,
        "request_id": argv[argv.index('--request-id') + 1],
        "parent_job_id": context.job_id, "source_commit": source_commit,
        "completion": "pending"}, sort_keys=True))
    return True


def _host_recovery_eligibility(validated: dict, remote_name: str, *, apply_args=None) -> dict:
    from sandbox.delivery.admission import AdmissionError
    from sandbox.delivery.models import now
    from sandbox.resources.context import authenticated_target_identity
    failures, missing = [], []
    identity = None
    identity_error = ""
    context = None
    try:
        from sandbox.delivery.context import require_delivery_capabilities
        require_delivery_capabilities(['delivery_outcomes_v1',
            'ordinary_recovery_admission_v1', 'ordinary_source_artifact_v1'])
    except DeliveryError as exc:
        failures.append(exc.code)
    try:
        context = _durable_host_context(validated['project_root'])
    except AdmissionError as exc:
        if exc.code == 'recovery_context_required':
            missing = ['durable_job', 'original_request', 'retained_source', 'live_child_identity']
        else:
            failures.append(exc.code)
    try:
        from sandbox.hosting.server_cli_target import selected_owner_target
        local_target = selected_owner_target(remote_name)
        if local_target is not None:
            current_owner = local_target.require_current()
            identity = {"target_identity": current_owner.target_identity,
                        "ownership_marker": current_owner.owner.ownership_marker,
                        "runtime_revision": current_owner.runtime_revision}
        else:
            identity = authenticated_target_identity(remote_name)
    except RemoteProtocolError as exc:
        if exc.code == "remote_runtime_revision_mismatch":
            failures.append("remote_runtime_revision_mismatch")
        else:
            identity_error = _identity_failure(exc, remote_name)
            failures += (["control_dns_record_missing"] if _control_dns_failure(exc) else [])
            failures.append("recovery_target_identity_unavailable")
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        identity_error = _identity_failure(exc, remote_name)
        failures += (["control_dns_record_missing"] if _control_dns_failure(exc) else [])
        failures.append('recovery_target_identity_unavailable')
    try:
        _validate_apply_source(validated)
        dirty, untracked = remote.capture_uncommitted(validated['project_root'])
        if dirty or untracked:
            failures.append('recovery_source_dirty')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        failures.append('recovery_source_mismatch')
    try:
        repository = RecoveryRepository()
        target_key = hosting.state_key(remote_name, validated)
        owner = repository.read_delivery_projection(target_key)
        if owner['active_owner'] is not None or owner['uncertainty'] is not None:
            failures.append('recovery_owner_conflict')
        from sandbox.hosting.images.activation.repository import decode_activation_state
        image_owner = decode_activation_state(repository.read_activation_nested(target_key))
        if image_owner['active'] is not None or image_owner['recovery_provisional'] is not None:
            failures.append('recovery_owner_conflict')
    except (OSError, RuntimeError, ValueError):
        failures.append('recovery_receipt_unavailable')
    state = 'ineligible' if failures else 'requires_submission' if missing else 'eligible_at_plan'
    return {'eligible': state == 'eligible_at_plan', 'state': state,
            'code': failures[0] if failures else 'recovery_context_required' if missing else 'recovery_eligible',
            'checked_at': now(), 'authenticated_target_identity': identity,
            'prerequisite_failures': sorted(set(failures)), 'missing_bindings': missing,
            **({'target_identity_error': identity_error} if identity_error else {}),
            'job_id': (context or {}).get('job_id'), 'request_id': (context or {}).get('request_id'),
            'admission_state': 'not_admitted', 'effects_started': False,
            'submission_requirements': {'controller': 'local', 'source': 'clean_application_head',
                                        'request': 'original_replay_safe_id', 'timeout_seconds': 900},
            'prepare_argv': _host_delivery_guidance(validated, remote_name, apply_args=apply_args)}


def _accept_hosting_operation(state: dict, key: str, *, validated: dict,
                              entry: dict, remote_name: str, home: str,
                              source_state_identity: str, source_clean: bool,
                              source_commit: str, source_branch: str, config_digest: str,
                              secret_values: dict[str, str], save_state=None,
                              binding_key: bytes | None = None,
                              key_version: str | None = None,
                              machine_identity: str | None = None,
                              edge_intent: dict | None = None,
                              broker_locked: bool = False,
                              publish_binding_key: bool = False,
                              source_artifact: dict | None = None,
                              local_images_digest: str | None = None,
                              port_allocation: dict | None = None) -> dict | None:
    """Persist current-contract apply authority before the first host effect."""
    context = _durable_host_context(validated["project_root"])
    try:
        edge_intent = validate_edge_intent(edge_intent)
    except ValueError:
        raise hosting.HostingError("recovery_edge_intent_invalid") from None
    if (not machine_identity or
            not source_clean or source_has_changes(context.get("source_dirty_digest")) or
            context.get("source_commit") != source_commit):
        raise hosting.HostingError("recovery_source_mismatch")
    if source_artifact is not None:
        from sandbox.hosting.recovery.models import validate_source_artifact
        source_artifact = validate_source_artifact(source_artifact, source_commit)
        if not _host_source_artifact_matches(validated, source_commit, source_artifact):
            raise hosting.HostingError('recovery_source_mismatch')
    save_state = save_state or hosting.save_host_state
    record = (state.get("hosts") or {}).get(key) or {}
    generation = record.get("generation", 0)
    operation = {
        "schema_version": 1,
        "accepted_before_effects": True,
        "job_id": context["job_id"],
        "request_id": context["request_id"],
        "project_identity": context["project_identity"],
        "project_root_digest": context["project_root_digest"],
        "target": {"remote": remote_name, "project": validated["project"],
                   "environment": validated["environment"]},
        "compose_file_count": len(validated["compose"]["files"]),
        "expected_persistent_services": [
            validated["compose"]["service"],
            *validated["compose"].get("background_services", [])],
        "expected_initializer_services": list(
            validated["compose"].get("init_services", [])),
        "expected_one_shot_phases": [
            f"init:{name}" for name in validated["compose"].get("init_services", [])],
        "starting_generation": generation,
        "accepted_at": int(time.time()),
        "source": {"clean": True, "commit": source_commit,
                   "identity": context["source_identity"],
                   "state_identity": source_state_identity},
        "evidence": {
            "host_identity": _registered_host_identity(entry, remote_name, home),
            "machine_identity": machine_identity,
            "edge_intent": edge_intent,
            "edge_intent_digest": canonical_digest(edge_intent),
            "runtime_identity": canonical_digest({
                "project": validated["project"],
                "environment": validated["environment"],
                "compose_project": hosting.compose_project_name(validated),
            }),
            "source_identity": source_state_identity,
            "source_revision": source_commit,
            "source_branch": source_branch,
            "source_clean": True,
            "config_digest": config_digest,
            "local_images_digest": local_images_digest,
            "manifest_digest": _nonsecret_host_intent(validated),
            "topology": [validated["compose"]["service"],
                         *validated["compose"].get("background_services", []),
                         *validated["compose"].get("init_services", [])],
            "images": [],
            "config_file_digests": [],
            "phase_receipt_digest": None,
            "one_shot_phases": [
                {"phase": f"init:{name}", "state": "pending"}
                for name in validated["compose"].get("init_services", [])
            ],
            "pending_phases": ["edge"],
        },
        "phases": [],
    }
    if port_allocation is not None:
        operation["evidence"]["port_allocation"] = port_allocation
    if source_artifact is not None:
        operation['source']['artifact'] = source_artifact
        invocation_root = str(Path(validated.get('_invocation_root') or
            validated.get('manifest_root') or validated['project_root']).resolve())
        if invocation_root != str(Path(validated['project_root']).resolve()):
            operation['invocation_root_digest'] = 'sha256:' + hashlib.sha256(invocation_root.encode()).hexdigest()
        # Admission declares the object. Actual remote source proof is added by
        # the observer only after source publication and runtime checks.
        operation['evidence']['source_revision'] = None
    guard = nullcontext() if broker_locked else personal_secrets.hosting_binding_broker_lock()
    with guard:
        if binding_key is None or key_version is None:
            try:
                binding_key, key_version = personal_secrets.hosting_binding_key(
                    create=False)
            except ValueError:
                binding_key, key_version = personal_secrets.prepare_hosting_binding_key()
                publish_binding_key = True
        provider_profiles = validated["secrets"].get("provider_profiles", {})
        file_values = {name: value for name, value in secret_values.items()
                       if name not in provider_profiles}
        prospective = personal_secrets.prospective_hosting_binding_reference(
            key, file_values, key=binding_key, key_version=key_version,
            provider_bound=bool(provider_profiles))
        preflight = json.loads(json.dumps(operation))
        # Environment overrides cannot authorize recovery because the
        # registered secret source cannot prove they still match. Refuse before
        # publishing binding metadata or starting source/runtime effects.
        if prospective.get("environment_backed"):
            raise hosting.HostingError(
                "hosted apply requires registered secret-source values; "
                "environment overrides cannot authorize recovery"
            )
        preflight["evidence"].update({
            "secret_binding_metadata_id": prospective["metadata_id"],
            "secret_binding_revision": prospective["revision"],
            "secret_binding_key_version": prospective["key_version"],
        })
        preflight["digest"] = canonical_digest(preflight)
        if len(json.dumps(
                preflight, sort_keys=True, separators=(",", ":")).encode()) > MAX_RECEIPT_BYTES:
            raise hosting.HostingError("recovery_receipt_unavailable")
        if publish_binding_key:
            published_key, published_version = personal_secrets.hosting_binding_key(
                prepared=(binding_key, key_version))
            if published_key != binding_key or published_version != key_version:
                raise RuntimeError("hosting recovery binding key changed before publication")
        binding_metadata = personal_secrets.write_hosting_binding_metadata(
            key, file_values, key=binding_key, key_version=key_version,
            prepared=prospective, provider_bound=bool(provider_profiles))
        if (binding_metadata.get("revision") != prospective["revision"] or
                binding_metadata.get("key_version") != prospective["key_version"]):
            raise RuntimeError("hosting secret binding revision changed")
        record = state.setdefault("hosts", {}).setdefault(key, {})
        record.setdefault("generation", generation)
        record.pop("consumed_observation_authority", None)
        operation["evidence"].update({
            "secret_binding_metadata_id": binding_metadata["metadata_id"],
            "secret_binding_revision": binding_metadata["revision"],
            "secret_binding_key_version": key_version,
        })
        operation["digest"] = canonical_digest(operation)
        if len(json.dumps(operation, sort_keys=True, separators=(",", ":")).encode()) > MAX_RECEIPT_BYTES:
            raise hosting.HostingError("recovery_receipt_unavailable")
        if port_allocation is not None:
            history = record.setdefault("port_reallocation_history", [])
            if not any(isinstance(item, dict) and all(item.get(k) == v for k, v in port_allocation.items()) for item in history):
                history.append({**port_allocation, "previous_operation": record.get("hosting_operation")})
            record["loopback_port"] = port_allocation["new_port"]
        record["hosting_operation"] = operation
        save_state(state)
    return operation


def _destroy_owns(state: dict, key: str) -> bool:
    """True when an unfinished `host destroy` fences this target."""
    record = (state.get("hosts") or {}).get(key)
    active = record.get("active_operation") if isinstance(record, dict) else None
    return isinstance(active, dict) and active.get("action") == "destroy"


def _target_busy(message: str) -> hosting.HostingError:
    """A fenced or held target: a plain HostingError that also carries the
    ``host_target_busy`` code, so share callers report "busy, retry later"."""
    error = hosting.HostingError(message)
    error.code, error.detail = "host_target_busy", message
    return error


def _assert_no_active_host_operation(state: dict, key: str) -> None:
    record = state.setdefault("hosts", {}).setdefault(key, {})
    if record.get("active_operation") is not None:
        raise _target_busy("another host apply or recovery owns this target")
    if record.get("recovery_uncertainty") is not None:
        raise _target_busy("uncertain host recovery state fences this target")
    activation = record.get("image_activation")
    if isinstance(activation, dict) and activation.get("active") is not None:
        raise _target_busy("host image activation or recovery owns this target")


def _opaque_recovery_config_digests(observation: dict, compose_file_count: int,
                                    binding_key: bytes) -> list[dict]:
    """Blind only environment.env; never persist its raw content digest."""
    env_index = str(compose_file_count + 1)
    result = []
    for item in list(observation.get("config_digests") or [])[:
                     _HOST_OBSERVATION_MAX_CONFIG_DIGESTS]:
        if not isinstance(item, dict):
            continue
        name, digest = item.get("name"), item.get("digest")
        if name == env_index:
            digest = personal_secrets.opaque_hosting_digest(
                digest, key=binding_key, label="environment.env")
        result.append({"name": name, "digest": digest})
    return sorted(result, key=lambda item: str(item.get("name")))


def _with_host_writer_lock(validated: dict, remote_name: str, callback):
    """Serialize same-target writers with apply/recovery and reload their state."""
    hosting.require_site_baseline_runtime(validated)
    repository = RecoveryRepository()
    key = hosting.state_key(remote_name, validated)
    with repository.target_mutation_port("login-url").target_mutation_transaction(key):
        with repository.state_lock():
            state = hosting.load_host_state()
            _assert_no_active_host_operation(state, key)
            return callback(state, repository._write)


def _with_host_effect_lease(validated: dict, remote_name: str, callback):
    """Hold target effect ownership while releasing shared state after validation."""
    hosting.require_site_baseline_runtime(validated)
    repository = RecoveryRepository()
    key = hosting.state_key(remote_name, validated)
    with repository.target_mutation_port("sync").target_mutation_transaction(key):
        with repository.state_lock():
            state = hosting.load_host_state()
            _assert_no_active_host_operation(state, key)
        return callback(state)


@contextmanager
def _host_share_effects(targets):
    """Own sorted unique fanout targets; never hold state.lock during effects.

    One mutation port per target avoids the port's nested identity restriction.
    The caller already owns the original parent attempt lock.
    """
    from contextlib import ExitStack
    repository = RecoveryRepository()
    with ExitStack() as locks:
        keys = []
        for target in sorted(set(targets)):
            key = hosting.state_key(target.remote, {"project": target.project,
                                                   "environment": target.environment})
            keys.append(key)
            try:
                locks.enter_context(repository.target_mutation_port("sync").target_mutation_transaction(key))
            except TimeoutError:
                raise _target_busy("another host apply or recovery owns this target") from None
        with repository.state_lock():
            state = hosting.load_host_state()
            for key in keys:
                _assert_no_active_host_operation(state, key)
        yield state


def _refresh_hosting_operation(state: dict, key: str, *, classified: dict,
                               observation: dict, save_state=None) -> None:
    operation = (state["hosts"].get(key) or {}).get("hosting_operation")
    if not isinstance(operation, dict):
        return
    candidate_operation = json.loads(json.dumps(operation))
    evidence = candidate_operation.get("evidence")
    if not isinstance(evidence, dict):
        return
    save_state = save_state or hosting.save_host_state
    with personal_secrets.hosting_binding_broker_lock():
        # Another target's generated secrets rewrite the shared file mid-apply.
        binding_metadata = personal_secrets.read_hosting_binding_metadata(key, compare_values=True)
        if (binding_metadata.get("metadata_id") !=
                evidence.get("secret_binding_metadata_id") or
                binding_metadata.get("revision") != evidence.get("secret_binding_revision")):
            raise RuntimeError("hosting secret binding authority changed during apply")
        binding_key, key_version = personal_secrets.hosting_binding_key(create=False)
        if key_version != evidence.get("secret_binding_key_version"):
            raise RuntimeError("hosting secret binding key changed during apply")
        evidence["images"] = sorted(
            list(observation.get("images") or [])[:32],
            key=lambda item: str(item.get("name")) if isinstance(item, dict) else "",
        )
        evidence["config_file_digests"] = _opaque_recovery_config_digests(
            observation, candidate_operation.get("compose_file_count", 0), binding_key)
        evidence["phase_receipt_digest"] = next((
            item.get("digest") for item in evidence["config_file_digests"]
            if isinstance(item, dict) and item.get("name") ==
            str(candidate_operation.get("compose_file_count", 0) + 2)
        ), None)
        evidence["topology"] = sorted(
            str(item) for item in observation.get("configured_services", []) if item)
        from sandbox.hosting.recovery.models import deployed_source_revision
        deployed_revision = deployed_source_revision(candidate_operation.get('source') or {})
        candidate_operation["evidence"]["source_revision"] = (
            deployed_revision
            if (classified.get("source_revision", {}).get("state") == "ready" and
                observation.get("source_head") == deployed_revision and
                observation.get("source_branch") == evidence.get("source_branch") and
                observation.get("source_clean") is True) else None
        )
        candidate_operation["phases"] = list(
            classified.get("phases") or [])[:_HOST_OBSERVATION_MAX_PHASES]
        candidate_operation["digest"] = canonical_digest({
            name: value for name, value in candidate_operation.items() if name != "digest"})
        if len(json.dumps(candidate_operation, sort_keys=True, separators=(",", ":")).encode()) > MAX_RECEIPT_BYTES:
            raise RuntimeError("hosting operation exceeds its persistence bound")
        candidate_state = json.loads(json.dumps(state))
        candidate_state["hosts"][key]["hosting_operation"] = candidate_operation
        save_state(candidate_state)
        state.clear()
        state.update(candidate_state)


def _mark_hosting_init_complete(state: dict, key: str, *, entry: dict,
                                runtime_dir: str, save_state=None) -> None:
    operation = (state["hosts"].get(key) or {}).get("hosting_operation")
    if not isinstance(operation, dict):
        return
    candidate_operation = json.loads(json.dumps(operation))
    evidence = candidate_operation.get("evidence")
    phases = evidence.get("one_shot_phases") if isinstance(evidence, dict) else None
    if not isinstance(phases, list):
        return
    save_state = save_state or hosting.save_host_state
    evidence["one_shot_phases"] = [
        {"phase": item.get("phase"), "state": "complete"}
        for item in phases if isinstance(item, dict)
    ]
    candidate_operation["digest"] = canonical_digest({name: value for name, value in candidate_operation.items()
                                             if name != "digest"})
    if len(json.dumps(candidate_operation, sort_keys=True, separators=(",", ":")).encode()) > MAX_RECEIPT_BYTES:
        raise RuntimeError("hosting operation exceeds its persistence bound")
    _write_remote_text(
        entry, f"{runtime_dir}/recovery-phases.json",
        json.dumps({"schema_version": 1,
                    "phases": evidence["one_shot_phases"]},
                   sort_keys=True, separators=(",", ":")) + "\n",
        "0600",
    )
    candidate_state = json.loads(json.dumps(state))
    candidate_state["hosts"][key]["hosting_operation"] = candidate_operation
    save_state(candidate_state)
    state.clear()
    state.update(candidate_state)


def _source_revision_evidence_ready(validated: dict, classified: dict,
                                    revision: str) -> bool:
    # The same exemption as _classify_host_observation: a shared blue-green
    # service keeps its container, so it carries no revision check.
    from sandbox.hosting.blue_green import revision_exempt
    exempt = revision_exempt(validated)
    expected = {
        (service, key)
        for service in [validated["compose"]["service"],
                        *validated["compose"].get("background_services", [])]
        if service not in exempt
        for key, provider in validated["deploy"].get("derived_environment", {}).items()
        if provider == "pushed_commit_sha"
    }
    source = classified.get("source_revision") or {}
    checks = source.get("checks") if isinstance(source.get("checks"), list) else []
    actual = {(item.get("service"), item.get("key")) for item in checks
              if isinstance(item, dict)}
    return (
        bool(expected)
        and source.get("state") == "ready"
        and actual == expected
        and len(checks) == len(expected)
        and all(
            item.get("state") == "match"
            and item.get("expected") == revision
            for item in checks if isinstance(item, dict)
        )
    )


def _runtime_apply_decision(*, previous: dict, requested_revision: str,
                            config_digest: str, source_state_identity: str,
                            source_state_clean: bool,
                            exact_runtime_proven: bool) -> str:
    """Choose only full convergence, proven edge replay, or refusal."""
    recorded = previous.get("recorded_revision") or previous.get("commit")
    staged = previous.get("staged_revision")
    observed = previous.get("observed_runtime_revision")
    runtime_state = (previous.get("runtime") or {}).get("state")
    same_source_state = previous.get("source_state_identity") == source_state_identity
    recorded_identity = recorded == requested_revision and observed == requested_revision
    # A staged ready record is not proof by itself. The caller must freshly
    # observe the exact runtime before this identity can select edge-only.
    staged_identity = staged == requested_revision and runtime_state in {
        "pending", "unverified", "ready",
    }
    same_config = previous.get("config_digest") == config_digest
    if source_state_clean and same_source_state and same_config and exact_runtime_proven \
            and (recorded_identity or staged_identity):
        return "edge_only"
    if previous.get("retired_unproven_runtime"):
        # retire-delivery voided an unproven runtime; converge from scratch.
        return "full_recreate"
    if same_source_state and same_config and (recorded_identity or staged_identity):
        return "refuse"
    if same_config and staged_identity and previous.get("source_state_identity") is None:
        return "refuse"
    if same_source_state and same_config and recorded == requested_revision:
        return "refuse"
    return "full_recreate"


def _unproven_runtime_checks(classified: dict | None, revision: str,
                             previous: dict) -> list[dict]:
    """The checks that kept a running stack unproven, with what was expected and seen.

    Service names, states and commits only. Without an observation (``classified``
    is None) these are the recorded facts that did not allow one.
    """
    if classified is None:
        wanted = [("recorded.source_state_clean", True, previous.get("source_state_clean")),
                  ("recorded.observed_runtime_revision", revision,
                   previous.get("observed_runtime_revision")),
                  ("recorded.runtime_state", "pending, unverified or ready",
                   (previous.get("runtime") or {}).get("state"))]
        if wanted[2][2] in {"pending", "unverified", "ready"}:
            wanted.pop()
    else:
        topology, health = classified["topology"], classified["health"]
        missing = [f"{name} {text}" for field, text in (
                       ("missing_from_compose", "not in Compose"),
                       ("missing_from_runtime", "not running"))
                   for name in topology.get(field) or []]
        services = [f"{item['service']} {item['state']}/{item['health']}"
                    for item in classified.get("services") or []
                    if (item["state"], item["health"]) != ("running", "healthy")]
        source = (classified.get("source_revision") or {}).get("state")
        wanted = [("complete", True, classified.get("complete") is True),
                  ("topology", "ready", "ready" if topology["state"] == "ready"
                   else "; ".join(missing) or topology["state"]),
                  ("health", "ready", "ready" if health["state"] == "ready"
                   else "; ".join(services) or health["state"]),
                  ("source_revision", "ready", source),
                  ("observed_runtime_revision", revision,
                   classified.get("observed_runtime_revision"))]
    return [{"check": name, "expected": expected,
             "observed": observed[:300] if isinstance(observed, str) else observed}
            for name, expected, observed in wanted if observed != expected]


class HostRuntimeApplyRefused(RuntimeError):
    """A refused replay that carries the inputs behind the refusal."""

    def __init__(self, detail: dict):
        self.detail = detail
        self.code = detail.get("code") or "runtime_apply_refused"
        # Already redacted by the caller. Without it the refusal hides its cause.
        cause = detail.get("evidence_error")
        unproven = "; ".join(f"{item['check']}: expected {item['expected']}, got {item['observed']}"
                             for item in detail.get("unproven_checks") or [])
        super().__init__(
            f"{detail['code']}: existing runtime identity/topology is not fully "
            "proven; refusing Compose or initializer replay"
            + (f" (the check of the running stack failed: {cause})" if cause else "")
            + (f" ({unproven})" if unproven else "")
        )


def _runtime_apply_refusal_reason(*, previous: dict, requested_revision: str,
                                  config_digest: str, source_state_identity: str,
                                  source_state_clean: bool,
                                  exact_runtime_proven: bool) -> dict:
    """Name the unmet condition behind a runtime apply refusal.

    `_runtime_apply_decision` returns only the verdict, so an operator sees a
    refusal with nothing to act on: the same revision, the same config and an
    unprovable runtime all produce one indistinguishable message. Every field
    here is a revision, a digest, or a state name the operator already supplied
    or can read from `host status`, so naming them costs no confidentiality.
    """
    recorded = previous.get("recorded_revision") or previous.get("commit")
    staged = previous.get("staged_revision")
    runtime_state = (previous.get("runtime") or {}).get("state")
    staged_identity = staged == requested_revision and runtime_state in {
        "pending", "unverified", "ready",
    }
    if previous.get("source_state_identity") is None and staged_identity:
        # Nothing records what the source tree looked like, so a replay could
        # not be proven even if the runtime were observable.
        code = "unknown_source_state_identity"
    elif staged_identity:
        # The predecessor staged this revision and never proved it ran.
        code = "unproven_staged_revision"
    else:
        code = "unproven_recorded_revision"
    return {
        "code": code,
        "requested_revision": requested_revision,
        "recorded_revision": recorded,
        "staged_revision": staged,
        "observed_runtime_revision": previous.get("observed_runtime_revision"),
        "runtime_state": runtime_state,
        "config_digest_changed": previous.get("config_digest") != config_digest,
        "source_state_identity_changed": (
            previous.get("source_state_identity") != source_state_identity),
        "source_state_clean": source_state_clean,
        "exact_runtime_proven": exact_runtime_proven,
    }


_SOURCE_REPLAY_HISTORICAL_PROOF_UNAVAILABLE = (
    "historical_source_proof_unavailable"
)
_SOURCE_REPLAY_UNCHANGED_DIRTY = "unchanged_dirty_source"


def _source_replay_refusal_reason(
        previous: dict, requested_revision: str, config_digest: str,
        source_state_identity: str, source_state_clean: bool) -> str | None:
    """Return the finite reason for refusing a source replay, if any.

    A receipt may be replayed only when its source proof is current and the
    dirty artifact has changed. Keep the distinction here, before any target
    reset or runtime observation, so callers can explain a refusal without
    weakening the existing fail-closed policy.
    """
    recorded = previous.get("recorded_revision") or previous.get("commit")
    staged = previous.get("staged_revision")
    requested = previous.get("requested_revision")
    same_deployment = (
        previous.get("config_digest") == config_digest
        and requested_revision in {recorded, staged, requested}
    )
    if not same_deployment:
        return None
    previous_identity = previous.get("source_state_identity")
    known_current_identity = (
        previous.get("source_state_identity_version") == _SOURCE_STATE_IDENTITY_VERSION
        and isinstance(previous_identity, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", previous_identity) is not None
        and isinstance(previous.get("source_state_clean"), bool)
    )
    if not known_current_identity:
        return _SOURCE_REPLAY_HISTORICAL_PROOF_UNAVAILABLE
    if (
        previous.get("source_state_clean") is False
        and source_state_clean is False
        and previous_identity == source_state_identity
    ):
        return _SOURCE_REPLAY_UNCHANGED_DIRTY
    return None


def _source_replay_must_refuse(previous: dict, requested_revision: str,
                               config_digest: str, source_state_identity: str,
                               source_state_clean: bool) -> bool:
    """Refuse unprovable or unchanged dirty replay before runtime mutation.

    Keep this boolean helper's public behavior for existing callers. Use
    ``_source_replay_refusal_reason`` when a bounded diagnostic is needed.
    """
    return _source_replay_refusal_reason(
        previous, requested_revision, config_digest,
        source_state_identity, source_state_clean,
    ) is not None


def _safe_source_revision_receipt(source: dict | None) -> dict:
    source = source if isinstance(source, dict) else {}
    state = source.get("state")
    if state not in {"ready", "degraded", "not_declared", "unavailable"}:
        state = "unavailable"
    checks = []
    for raw in source.get("checks", []) if isinstance(source.get("checks"), list) else []:
        if not isinstance(raw, dict):
            continue
        item = {
            "service": str(raw.get("service") or "")[:128],
            "key": str(raw.get("key") or "")[:128],
            "provider": "pushed_commit_sha",
            "state": raw.get("state") if raw.get("state") in {
                "match", "missing", "mismatch",
            } else "mismatch",
        }
        expected = raw.get("expected")
        if isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{40}", expected):
            item["expected"] = expected
        observed = raw.get("observed")
        if (item["state"] == "mismatch" and isinstance(observed, str)
                and re.fullmatch(r"[0-9a-f]{7,40}", observed)):
            item["observed"] = observed
        checks.append(item)
        if len(checks) >= _HOST_OBSERVATION_MAX_SERVICES * _HOST_OBSERVATION_MAX_KEYS:
            break
    return {"state": state, "checks": checks}


def _persist_runtime_observation(state: dict, key: str, classified: dict,
                                 *, runtime_state: str, save_state=None,
                                 unproven_checks: list | None = None) -> None:
    record = state["hosts"][key]
    record["observed_runtime_revision"] = classified.get("observed_runtime_revision")
    record["runtime"] = {
        "state": runtime_state,
        "services": list(classified.get("services") or [])[:_HOST_OBSERVATION_MAX_SERVICES],
        "health": classified.get("health") or {"state": "unavailable"},
        "topology": classified.get("topology") or {"state": "unavailable"},
        "source_revision": _safe_source_revision_receipt(
            classified.get("source_revision"),
        ),
        "observation": list(classified.get("phases") or [])[:_HOST_OBSERVATION_MAX_PHASES],
        **({"unproven_checks": unproven_checks} if unproven_checks else {}),
    }
    record["edge"] = {"state": "pending"}
    (save_state or hosting.save_host_state)(state)


def _reconcile_exact_runtime_state(validated: dict, remote_name: str, state: dict,
                                   revision: str, config_digest: str, *,
                                   entry: dict | None = None,
                                   source_dir: str = "/unresolved/source",
                                   runtime_dir: str = "/unresolved/runtime",
                                   observation: dict | None = None,
                                   save_state=None) -> bool:
    """Repair only the local receipt when exact runtime evidence is complete."""
    key = hosting.state_key(remote_name, validated)
    record = state.setdefault("hosts", {}).get(key)
    if not isinstance(record, dict) or record.get("config_digest") != config_digest \
            or record.get("source_state_clean") is not True \
            or record.get("source_state_identity_version") != _SOURCE_STATE_IDENTITY_VERSION:
        return False
    if observation is None:
        observation = _observe_host_runtime(
            validated, entry or {}, source_dir, runtime_dir,
        )
    if "topology" in observation and "health" in observation:
        classified = observation
    else:
        classified = _classify_host_observation(validated, observation, revision)
    proven = (
        classified.get("complete") is True
        and (classified.get("topology") or {}).get("state") == "ready"
        and (classified.get("health") or {}).get("state") == "ready"
        and classified.get("observed_runtime_revision") == revision
        and _source_revision_evidence_ready(validated, classified, revision)
    )
    if not proven:
        return False
    record.update({
        "commit": revision,
        "recorded_revision": revision,
        "observed_runtime_revision": revision,
        "runtime": {
            "state": "ready",
            "services": list(classified.get("services") or [])[
                :_HOST_OBSERVATION_MAX_SERVICES
            ],
            "health": classified.get("health"),
            "topology": classified.get("topology"),
            "source_revision": _safe_source_revision_receipt(
                classified.get("source_revision"),
            ),
            "observation": list(classified.get("phases") or [])[
                :_HOST_OBSERVATION_MAX_PHASES
            ],
        },
    })
    record.setdefault("edge", {"state": "pending"})
    (save_state or hosting.save_host_state)(state)
    return True


def _login_service_status(validated: dict) -> dict | None:
    """Expose each declared entry and its expiry so a left-on service is visible."""
    declaration = validated.get("login_service")
    if not declaration:
        return None
    from sandbox.hosting import login_service as login
    return login.status_view(declaration, now=time.time())


def _host_runtime_status(validated: dict, entry: dict, remote_name: str,
                         state: dict) -> dict:
    """Read deployed revision and bounded Compose health without mutation."""
    key = hosting.state_key(remote_name, validated)
    recorded = dict((state.get("hosts") or {}).get(key) or {})
    recorded_runtime = dict(recorded.get("runtime") or {"state": "unknown"})
    if "source_revision" in recorded_runtime:
        recorded_runtime["source_revision"] = _safe_source_revision_receipt(
            recorded_runtime.get("source_revision"),
        )
    edge_cache_receipt = recorded.get("edge_cache_purge")
    if edge_cache_receipt is None:
        # v2 activation owns its receipt inside the shared host record's
        # additive image-activation envelope.  Project only the closed cache
        # receipt into status; never parse a second state file here.
        activation = recorded.get("image_activation")
        current = activation.get("current") if isinstance(activation, dict) else None
        edge_receipt = current.get("edge_receipt") if isinstance(current, dict) else None
        if isinstance(edge_receipt, dict):
            edge_cache_receipt = edge_receipt.get("cache_purge_receipt")
    services = [
        validated["compose"]["service"],
        *validated["compose"].get("background_services", []),
    ]
    result = {
        "project": validated["project"],
        "environment": validated["environment"],
        "remote": remote_name,
        "deployed_revision": recorded.get("commit"),
        "requested_revision": recorded.get("requested_revision"),
        "staged_revision": recorded.get("staged_revision"),
        "recorded_revision": recorded.get("recorded_revision") or recorded.get("commit"),
        "observed_runtime_revision": recorded.get("observed_runtime_revision"),
        "runtime": recorded_runtime,
        "edge": recorded.get("edge") or {"state": "unknown"},
        "edge_cache_purge": edge_cache_receipt,
        "generation": recorded.get("generation", 0),
        "latest_recovery": _latest_recovery_summary(recorded),
        "state_record": "present" if recorded else "missing",
        "login_service": _login_service_status(validated),
        "services": [],
        "topology": {
            "state": "unavailable",
            "declared_services": services,
            "compose_services": [],
            "running_services": [],
            "missing_from_compose": services,
            "missing_from_runtime": services,
        },
        "health": {"state": "unavailable", "reason": "remote status not observed"},
    }
    if not can_operate_host(entry):
        result["health"] = {"state": "unavailable", "reason": "remote is not provisioned"}
        return result
    try:
        home = remote.resolve_sandbox_home(entry)
        source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
        runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
        observation = _observe_host_runtime(validated, entry, source_dir, runtime_dir)
        classified = _classify_host_observation(
            validated, observation, recorded.get("commit") or recorded.get("staged_revision"),
        )
        for key in ("services", "topology", "health", "source_revision", "phases"):
            if key in classified:
                result[key] = classified[key]
        if classified.get("observed_runtime_revision") is not None:
            result["observed_runtime_revision"] = classified["observed_runtime_revision"]
    except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        result["health"] = {"state": "unavailable", "reason": remote.redact_text(str(exc))[:500]}
    return result


def _latest_recovery_summary(record: dict) -> dict | None:
    attempts = record.get("recovery_attempts")
    if not isinstance(attempts, list) or not attempts:
        return None
    latest = attempts[-1]
    if not isinstance(latest, dict):
        return None
    return {key: latest.get(key) for key in (
        "schema_version", "request_id", "action", "result_family",
        "result_class", "effect_scope", "generation",
    )}


def _recovery_job_lookup(job_id: str) -> dict:
    from sandbox.core._paths import RUNTIME_DIR
    from sandbox.jobs.registry import JobRepository

    repository = JobRepository(RUNTIME_DIR / "jobs" / "registry.sqlite3")
    try:
        value = repository.snapshot(job_id)
        value["submission"] = repository.submission_snapshot(job_id)
        return value
    finally:
        repository.close()


def _recovery_source_check(validated: dict, operation: dict) -> bool:
    source = operation.get("source") if isinstance(operation, dict) else None
    if not isinstance(source, dict) or source.get("clean") is not True:
        return False
    try:
        project_root = validated["project_root"]
        child_environment = {
            "PATH": os.defpath,
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        def probe(*arguments):
            return subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-c",
                 "core.untrackedCache=false", "-C", str(project_root), *arguments], check=True,
                capture_output=True, text=True, env=child_environment).stdout
        branch = probe("branch", "--show-current").strip()
        if not branch and not validated.get("stack"):
            # A retained server-CLI recover runs in a detached staged copy;
            # only the validated controller binding for this exact commit
            # stands in for Git. Stack provenance keeps its own handling.
            from sandbox.hosting.server_cli_dispatch import bound_source_branch
            branch = bound_source_branch(project_root) or ""
        if branch != (operation.get("evidence") or {}).get("source_branch"):
            return False
        commit = probe("rev-parse", "HEAD").strip()
        dirty = probe("status", "--porcelain=v1", "--untracked-files=all")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    return (not dirty and commit == source.get('commit')
            and ('artifact' not in source or
                 _host_source_artifact_matches(validated, commit, source['artifact'])))


def _recovery_observer(validated: dict, entry: dict, remote_name: str,
                       request: RecoveryRequest, operation: dict,
                       machine_identity: str | None = None,
                       edge_intent: dict | None = None) -> dict:
    target_key = hosting.state_key(remote_name, validated)
    expected_evidence = operation.get("evidence") or {}
    try:
        binding_metadata = personal_secrets.read_hosting_binding_metadata(target_key)
        binding_key, binding_key_version = personal_secrets.hosting_binding_key(
            create=False)
        if (binding_metadata.get("metadata_id") !=
                expected_evidence.get("secret_binding_metadata_id") or
                binding_metadata.get("revision") !=
                expected_evidence.get("secret_binding_revision") or
                binding_key_version !=
                expected_evidence.get("secret_binding_key_version")):
            raise ValueError("hosting secret binding metadata changed")
    except ValueError:
        # Validate broker authority before the first remote observation.
        raise RuntimeError("hosting secret binding metadata is unavailable or stale") from None
    home = remote.resolve_sandbox_home(entry)
    source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    raw = _observe_host_runtime(validated, entry, source_dir, runtime_dir)
    fresh_machine_identity = _authenticated_machine_identity(remote_name)
    if not machine_identity:
        raise RecoveryAuthorityError("stable machine identity is unavailable")
    from sandbox.hosting.recovery.models import deployed_source_revision
    revision = deployed_source_revision(operation.get('source') or {})
    classified = _classify_host_observation(validated, raw, revision)
    declared = [validated["compose"]["service"],
                *validated["compose"].get("background_services", []),
                *validated["compose"].get("init_services", [])]
    configured = sorted(str(item) for item in raw.get("configured_services", []))
    images = sorted(
        ({"name": str(item.get("name")), "id": str(item.get("id"))}
         for item in raw.get("images", []) if isinstance(item, dict)
         and item.get("name") and item.get("id")),
        key=lambda item: item["name"],
    )
    services = [{"service": item["service"],
                 "state": "ready" if item.get("state") == "running"
                 and item.get("health") == "healthy" else "unavailable"}
                for item in classified.get("services", [])]
    return {
        "schema_version": 1,
        "complete": bool(raw.get("complete")) and sorted(declared) == configured,
        "bounded": raw.get("bounded") is True,
        "epoch_start": raw.get("epoch_start"),
        "epoch_end": raw.get("epoch_end"),
        "host_identity": _registered_host_identity(entry, remote_name, home),
        "machine_identity": fresh_machine_identity,
        "edge_intent_digest": canonical_digest(edge_intent),
        "runtime_identity": canonical_digest({
            "project": validated["project"], "environment": validated["environment"],
            "compose_project": hosting.compose_project_name(validated),
        }),
        "source_revision": (raw.get("source_head") if
                            classified.get("source_revision", {}).get("state") == "ready"
                            and raw.get("source_head") == revision else None),
        "source_branch": (raw.get("source_branch") if branch_allowed(
                              raw.get("source_branch"), validated["deploy"]["allowed_branches"])
                          else None),
        "source_clean": raw.get("source_clean") is True,
        "topology": configured,
        "images": images,
        "config_file_digests": _opaque_recovery_config_digests(
            raw, len(validated["compose"]["files"]), binding_key),
        "phase_receipt_digest": next((
            item.get("digest") for item in raw.get("config_digests", [])
            if isinstance(item, dict) and item.get("name") ==
            str(len(validated["compose"]["files"]) + 2)
        ), None),
        "manifest_digest": _nonsecret_host_intent(validated),
        "secret_binding_key_version": binding_key_version,
        "secret_binding_metadata_id": binding_metadata["metadata_id"],
        "secret_binding_revision": binding_metadata["revision"],
        "pending_phases": ["edge"] if (
            ((hosting.load_host_state().get("hosts") or {}).get(
                hosting.state_key(remote_name, validated)) or {}).get("edge", {}).get("state")
            == "pending") else [],
        "one_shot_phases": list(
            (operation.get("evidence") or {}).get("one_shot_phases") or []),
        "services": services,
        "phases": [{"phase": str(item.get("phase")),
                    "state": "complete" if item.get("state") == "complete" else "unavailable"}
                   for item in raw.get("phases", []) if isinstance(item, dict)],
    }


class RetireCleanupPending(Exception):
    """The attempt was retired, but host state still fences the target.

    ``owned`` means that something this command may not clear holds the fence. Otherwise
    only the state lock was busy, and the same retire finishes the cleanup.
    """

    def __init__(self, summary: dict, *, owned: bool = False):
        super().__init__("host state cleanup pending")
        self.summary = summary
        self.owned = owned


def _retire_owned_fence(record: dict) -> bool:
    """A fence a recovery or an image activation set; the retired apply never sets one."""
    activation = record.get("image_activation")
    return (record.get("active_operation") is not None or record.get("recovery_uncertainty") is not None
            or (isinstance(activation, dict) and activation.get("active") is not None))


def _void_unproven_revision(record: dict) -> bool:
    """Drop the revision claims a retired attempt never proved; whether any changed."""
    changed = False
    # A staged revision the retired attempt never proved would fence
    # every retry with unproven_staged_revision; drop the claim so the
    # next apply does a full recreate.
    if record.get("staged_revision") and record.get("staged_revision") != record.get("recorded_revision"):
        record["staged_revision"] = None
        changed = True
    # The same holds when staged equals recorded but nothing observed
    # that revision running: an environment without a declared source
    # revision can never prove it, so the same commit refused forever.
    # Retire is the operator's consent to converge from scratch once.
    revision = record.get("recorded_revision") or record.get("commit")
    if revision and record.get("observed_runtime_revision") != revision \
            and record.get("retired_unproven_runtime") is not True:
        record["retired_unproven_runtime"] = True
        changed = True
    return changed


def _names_another_request(record, request_id: str) -> bool:
    """A newer apply owns this target, so its fences say nothing about ``request_id``."""
    named = (record.get("hosting_operation") or {}).get("request_id")
    return isinstance(named, str) and named != request_id


def _finish_retired_cleanup(target_key: str, summary: dict, original: str, *, lock_wait: int) -> dict:
    """What a repeated retire does with the fences the first one may have left.

    It finishes only the revision claims of this exact attempt, under the state lock.
    A fence of a recovery or an activation, or a record that does not name this exact
    attempt, is reported and never changed.
    """
    import copy
    from sandbox.core._hosting import HostingRefusal
    from sandbox.delivery.hosting import names_operation
    from sandbox.hosting.recovery.repository import RecoveryRepository

    def fenced(record) -> bool:
        return (isinstance(record, dict) and not _names_another_request(record, original)
                and (_retire_owned_fence(record) or _void_unproven_revision(copy.deepcopy(record))))

    # Read after the delivery record: a first retire still at work has either
    # finished its cleanup or left the fence visible here.
    if not fenced((hosting.load_host_state().get("hosts") or {}).get(target_key)):
        return summary
    try:
        with RecoveryRepository().state_lock(timeout_seconds=lock_wait):
            state = hosting.load_host_state()
            record = (state.get("hosts") or {}).get(target_key)
            if _destroy_owns(state, target_key):
                raise HostingRefusal("host_destroy_owns_target",
                                     "host destroy took this target during retirement; its fence was kept")
            if not fenced(record):
                return summary
            if _retire_owned_fence(record) or not names_operation(
                    record.get("hosting_operation"), summary["operation_id"]):
                raise RetireCleanupPending(summary, owned=True)
            _void_unproven_revision(record)
            hosting.save_host_state(state)
    except TimeoutError:
        raise RetireCleanupPending(summary) from None
    return {**summary, "host_state_cleanup": "completed"}


def retire_delivery(validated: dict, remote_name: str, original: str, *, lock_wait: int) -> dict:
    """Retire one interrupted delivery attempt and clear the fences it left in host state.

    Raises ``DeliveryError`` with nothing changed, ``HostingRefusal``
    (``host_destroy_owns_target``) when a destroy holds the target, and
    ``RetireCleanupPending`` when the attempt was retired but host state still has a fence.
    A repeated retire returns ``already_retired: True``. It finishes a cleanup the first
    one could not do and then adds ``host_state_cleanup: completed``.
    """
    from sandbox.delivery.hosting import retire_interrupted_operation
    from sandbox.core._hosting import HostingRefusal
    target_key = hosting.state_key(remote_name, validated)
    current = hosting.load_host_state()
    if _destroy_owns(current, target_key):
        raise HostingRefusal("host_destroy_owns_target",
                             "host destroy owns this target; finish or re-run it with --clear-fenced first; "
                             "no record was changed")
    summary = retire_interrupted_operation(
        validated, remote_name, original, job_lookup=_recovery_job_lookup,
        recorded_operation=lambda: ((hosting.load_host_state().get("hosts") or {}).get(
            target_key) or {}).get("hosting_operation"))
    if summary.get("already_retired"):
        return _finish_retired_cleanup(target_key, summary, original, lock_wait=lock_wait)
    try:
        from sandbox.hosting.recovery.repository import RecoveryRepository
        # Under the state lock, so a destroy fence written after this read
        # cannot be overwritten by this save.
        with RecoveryRepository().state_lock(timeout_seconds=lock_wait):
            state = hosting.load_host_state()
            record = (state.get("hosts") or {}).get(target_key)
            if record and _destroy_owns(state, target_key):
                raise HostingRefusal("host_destroy_owns_target",
                                     "host destroy took this target during retirement; its fence was kept")
            if record:
                record["active_operation"] = None
                record["recovery_uncertainty"] = None
                activation = record.get("image_activation")
                if isinstance(activation, dict) and activation.get("active") is not None:
                    activation["active"] = None
                _void_unproven_revision(record)
                hosting.save_host_state(state)
    except TimeoutError:
        raise RetireCleanupPending(summary) from None
    return summary


def _retire_next_command(validated: dict, remote_name: str, args, request_id: str, *, owned: bool) -> str:
    """The command that helps a pending cleanup: look at the fence's owner, or retire again."""
    if getattr(args, "name", None):
        selector = ["--name", args.name]
    elif getattr(args, "target", None):
        selector = ["--target", args.target]
    else:
        selector = ["--project-dir", str(getattr(args, "project_dir", None) or "."),
                    "--environment", validated["environment"]]
    if owned:
        return shlex.join(["sb", "delivery", "inspect", "--remote", remote_name, *selector,
                           "--request-id", request_id, "--json"])
    return shlex.join(["sb", "host", "retire-delivery", "--remote", remote_name, *selector,
                       "--original-request-id", request_id, "--confirm", "--json"])


def _differs_text(exc: BaseException) -> str:
    """`` (differs: a, b)`` for a delivery refusal that names its fields, else empty."""
    names = getattr(exc, "differs", None)
    return f" (differs: {', '.join(names)})" if names else ""


def _cmd_host_retire_delivery(validated: dict, remote_name: str, args) -> None:
    """Close an abandoned delivery attempt so the target can be applied again.

    This writes no runtime effect and observes nothing. It only records that a
    human closed an attempt whose owner never reported back, which is the one
    case `host recover` cannot resolve: recovery needs a complete runtime
    observation, and an interrupted owner leaves none.
    """
    from sandbox.delivery.models import DeliveryError
    from sandbox.core._hosting import HostingRefusal

    original = getattr(args, "original_request_id", None)
    if not isinstance(original, str) or not original.strip():
        die("host retire-delivery requires --original-request-id; no record was changed")
    if not getattr(args, "confirm", False):
        die("host retire-delivery is protected; review `./sb delivery inspect` "
            "then pass --confirm")
    try:
        summary = retire_delivery(validated, remote_name, original.strip(),
                                  lock_wait=_host_apply_lock_wait(args))
    except HostingRefusal as exc:
        die(str(exc.detail if getattr(exc, "detail", None) else exc))
    except DeliveryError as exc:
        payload = {"ok": False, "code": exc.code, "operation": "retire-delivery",
                   "original_request_id": original.strip()}
        if exc.detail:
            payload["detail"] = exc.detail
        if getattr(args, "json", False):
            print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
            raise SystemExit(1)
        die(exc.code + _differs_text(exc) + "; inspect the retained delivery record before retrying")
    except RetireCleanupPending as exc:
        guidance = ("delivery retirement was recorded, but host state cleanup is pending; "
                    "inspect the retained delivery record and host state before any further action")
        command = _retire_next_command(validated, remote_name, args, original.strip(), owned=exc.owned)
        repeated = exc.summary.pop("already_retired", False)
        payload = {"ok": False, "code": "operation_busy", "operation": "retire-delivery",
                   "original_request_id": original.strip(), "partial": True,
                   "retired": exc.summary, "host_state_cleanup": "pending", "guidance": guidance,
                   "next_command": command,
                   **({"already_retired": True} if repeated else {})}
        if getattr(args, "json", False):
            print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
            raise SystemExit(1)
        die(f"operation_busy; {guidance}; run: {command}")
    repeated = summary.pop("already_retired", False)
    cleanup = summary.pop("host_state_cleanup", None)
    payload = {"ok": True, "operation": "retire-delivery", "retired": summary,
               **({"already_retired": True} if repeated else {}),
               **({"host_state_cleanup": cleanup} if cleanup else {})}
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return
    if repeated:
        print(f"{summary['request_id']} was already retired at {summary['finished_at']}; "
              + ("its pending host state cleanup is now done" if cleanup else "nothing was changed"))
        return
    print(f"retired {summary['request_id']} as {summary['execution_state']} "
          f"(evidence {summary['evidence_completeness']})")


def _cmd_host_recover(validated: dict, entry: dict, remote_name: str, args) -> None:
    from sandbox.delivery.context import require_delivery_capabilities
    require_delivery_capabilities()
    required = {
        "--job-id": getattr(args, "job_id", None),
        "--original-request-id": getattr(args, "original_request_id", None),
        "--request-id": getattr(args, "request_id", None),
        "--expected-generation": getattr(args, "expected_generation", None),
    }
    missing = [name for name, value in required.items() if value is None or value == ""]
    if missing:
        _recovery_cli_refusal(validated, remote_name, args,
                              "host recover requires " + ", ".join(missing))
    action = (RecoveryAction.CONTINUE_EDGE if getattr(args, "continue_edge", False)
              else RecoveryAction.OBSERVE_RECONCILE)
    try:
        request = RecoveryRequest(
            action=action, request_id=args.request_id, job_id=args.job_id,
            original_request_id=args.original_request_id,
            target=TargetIdentity(remote_name, validated["project"], validated["environment"]),
            expected_generation=args.expected_generation,
            observation_request_id=getattr(args, "observation_request_id", None),
            evidence_id=getattr(args, "evidence_id", None),
            confirmed=bool(getattr(args, "confirm", False)),
        )
    except ValueError as exc:
        _recovery_cli_refusal(validated, remote_name, args, str(exc))
    authority = {}

    recovery_repository = RecoveryRepository()
    service = RecoveryService(
        repository=recovery_repository, job_lookup=_recovery_job_lookup,
        source_check=lambda operation: _recovery_source_check(validated, operation),
        observer=lambda recovery_request, operation: _recovery_observer(
            validated, authority["entry"], remote_name, recovery_request, operation,
            authority["machine_identity"], authority["edge_intent"]),
        # The authority guard holds the target lease for edge continuation.
        edge_adapter=lambda recovery_request, operation: _continue_host_edge_only_unleased(
            validated, authority["entry"], remote_name, recovery_request, operation),
        governance_check=lambda _request: _recovery_governance_authorized(
            validated, remote_name),
        broker_guard=lambda _request: personal_secrets.hosting_binding_broker_lock(),
        authority_guard=lambda _request, operation: _registered_recovery_authority(
            validated, remote_name, operation, authority,
            lease=_request.action is RecoveryAction.CONTINUE_EDGE),
    )
    result = service.recover(request)
    try:
        from sandbox.delivery.hosting import capture_recovery_result
        result = dict(result, recovery_delivery=capture_recovery_result(
            validated, remote_name, args.original_request_id, result))
    except (OSError, ValueError, RuntimeError):
        result = dict(result, delivery_error='delivery_record_incomplete')
    if args.json:
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    else:
        print(f"host recovery {result['result_class']} "
              f"(generation {result['generation']['resulting']}, "
              f"scope={result['effect_scope']})")
    if not result.get("ok"):
        raise SystemExit(1)


def _recovery_cli_refusal(validated: dict, remote_name: str, args,
                          message: str) -> None:
    if not getattr(args, "json", False):
        die(message)
    action = "continue_edge" if getattr(args, "continue_edge", False) else "observe_reconcile"
    expected = getattr(args, "expected_generation", None)
    payload = {
        "ok": False, "schema_version": 1, "action": action,
        "result_family": "refused", "result_class": "binding_mismatch",
        "request_id": getattr(args, "request_id", None),
        "original": {"job_id": getattr(args, "job_id", None),
                     "request_id": getattr(args, "original_request_id", None)},
        "target": {"remote": remote_name, "project": validated["project"],
                   "environment": validated["environment"]},
        "generation": {"expected": expected, "resulting": expected},
        "effect_scope": "edge_only" if action == "continue_edge" else "receipt_only",
        "evidence": {"id": None, "complete": False, "expires_at": None},
        "phases": [], "error": message[:500],
    }
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    raise SystemExit(1)


def _recovery_selector_refusal(args, missing: list[str]) -> None:
    """Emit one bounded refusal before a recovery target can be inferred."""
    action = ("continue_edge" if getattr(args, "continue_edge", False)
              else "observe_reconcile")
    expected = getattr(args, "expected_generation", None)
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        expected = 0
    payload = {
        "ok": False, "schema_version": 1, "action": action,
        "result_family": "refused", "result_class": "binding_mismatch",
        "request_id": "unresolved",
        "original": {"job_id": "unresolved", "request_id": "unresolved"},
        "target": {"remote": "unresolved", "project": "unresolved",
                   "environment": "unresolved"},
        "generation": {"expected": expected, "resulting": expected},
        "effect_scope": "edge_only" if action == "continue_edge" else "receipt_only",
        "evidence": {"id": None, "complete": False, "expires_at": None},
        "phases": [],
        "error": ("host recover requires explicit " + " and ".join(missing))[:500],
    }
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    raise SystemExit(1)


def _recovery_governance_authorized(validated: dict, remote_name: str) -> bool:
    # Reviewed Feature 047 publishes an operation-local immutable-image edge
    # journal, not a host-recovery governance projection. Never reinterpret
    # that journal, image state, or hand-edited hosting state as authority.
    # Keep this adapter seam inactive until a canonical verifier is supplied.
    del validated, remote_name
    return False


_APPLIED_FIELDS = ("name", "type", "content", "proxied", "ttl", "comment")


def _applied_record(record) -> dict:
    """What this apply wrote, so destroy can tell whether the record is still ours.

    An incomplete answer gives an empty snapshot, not a missing one: destroy leaves
    that record alone, while a missing snapshot means a row saved before this check.
    """
    if not isinstance(record, dict):
        return {}
    if not all(isinstance(record.get(key), str) and record[key] for key in ("name", "type", "content")):
        return {}
    return {key: record.get(key) for key in _APPLIED_FIELDS}


def _owned_record_ids(rows) -> set:
    """Record ids this target created itself (no record existed before it)."""
    return {row.get("created_id") for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and row.get("created_id") and not row.get("previous")}


def _wildcard_preflight(entry: dict, validated: dict, state_entry, client) -> dict:
    """``cloudflare.dns: wildcard``, read-only, before any source or runtime change.

    Returns the zone row. Refuses unless the front door is nginx, the zone is a
    Cloudflare zone apex, the issuer is configured for it, the ``*.<zone>`` record
    is absent or exactly right, and the wildcard can answer every host name: a name
    with any record this target did not create (RFC 4592: any type at the name
    stops the wildcard), or with names below it (an empty non-terminal), is refused.
    A ``cloudflare.external_dns`` name is skipped: its records, and any names below
    it, belong to another system, and the wildcard does not have to answer for it.
    """
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode, wildcard_cert
    zone = hosting.wildcard_zone(validated)
    if front_door_mode(entry) != "nginx":
        raise _wildcard_refusal("front_door_not_nginx",
                                "front_door_capability_unavailable: cloudflare.dns: wildcard "
                                "needs the nginx front door")
    try:
        zone_row = client.zone(zone)
    except cloudflare.CloudflareError as exc:
        if getattr(exc, "code", None) != "zone_not_found":
            # A transport, auth or rate-limit failure says nothing about the zone.
            raise
        raise _wildcard_refusal(
            "zone_not_found",
            f"cloudflare.dns: wildcard: {zone} is not a Cloudflare zone this token can "
            "manage; every host name must sit directly under the zone") from None
    if zone_row.get("name") != zone:
        raise _wildcard_refusal("zone_not_found", f"cloudflare.dns: wildcard: {zone} is not a zone apex")
    owned = _owned_record_ids((state_entry or {}).get("records")
                              if isinstance(state_entry, dict) else None)
    external = set(hosting.external_dns_hostnames(validated))
    for hostname in sorted({route["hostname"] for route in validated["routes"]} - external):
        for row in client.records(zone_row["id"], hostname):
            if not (row.get("type") in {"A", "AAAA"} and row.get("id") in owned):
                raise _wildcard_refusal(
                    "name_has_own_record",
                    f"{wildcard_cert.WILDCARD_NAME_INELIGIBLE}: {hostname} has its own "
                    f"{row.get('type')} record that this target did not create, so the "
                    "wildcard would not answer for it; remove it or use cloudflare.dns: exact")
        if client.records_under(zone_row["id"], hostname):
            raise _wildcard_refusal(
                "names_below_name",
                f"{wildcard_cert.WILDCARD_NAME_INELIGIBLE}: names exist below {hostname}, so "
                "the wildcard would not answer for it; use cloudflare.dns: exact")
    try:
        wildcard_cert.check_record(client, zone_row["id"], zone, entry)
        wildcard_cert.issuer_preflight(zone)
    except FrontDoorError as exc:
        raise _wildcard_refusal(_wildcard_front_door_cause(exc), str(exc)) from None
    return zone_row


def _wildcard_certificate(entry: dict, validated: dict, state_entry, client):
    """The remote's shared ``*.<zone>`` certificate (issued when due), then its record."""
    from sandbox.hosting.front_door import FrontDoorError, wildcard_cert
    zone = hosting.wildcard_zone(validated)
    zone_row = _wildcard_preflight(entry, validated, state_entry, client)
    try:
        shared = wildcard_cert.ensure(entry, zone, zone_row["id"], client)
    except FrontDoorError as exc:
        raise hosting.HostingError(str(exc)) from None
    certificate = {"id": None, "issuer": "wildcard-acme", "zone": zone,
                   "hostnames": sorted({route["hostname"] for route in validated["routes"]})}
    return shared["certificate"]["cert_path"], shared["certificate"]["key_path"], certificate


def _retire_wildcard_records(state: dict, key: str, client) -> list[dict]:
    """After a verified wildcard apply: delete the per-name records this target wrote
    before it switched to the shared wildcard. Only a record it created, still holding
    exactly what it wrote and not saved by another target, is deleted, and a name is
    retired only when every saved row at it can be: by RFC 4592 a name left with one
    AAAA would stop the wildcard answering its A queries. AAAA goes first. Every
    other row stays saved so destroy still sees it. A ``dns_external`` name is never
    touched (another system owns it), as destroy never touches it either."""
    from sandbox.hosting import destroy as host_destroy
    target = state.get("hosts", {}).get(key) or {}
    prior = target.get("records") or []
    external = {str(name).rstrip(".").lower() for name in (target.get("dns_external") or [])}
    held = host_destroy._records_held_elsewhere(state, key)

    def eligible(row) -> bool:
        return (isinstance(row, dict) and bool(row.get("created_id")) and not row.get("previous")
                and isinstance(row.get("applied"), dict)
                and not host_destroy._snapshot_untrusted(row)
                and not (host_destroy._record_identities(row) & held))

    def name_of(row) -> str | None:
        applied = row.get("applied") if isinstance(row, dict) else None
        name = applied.get("name") if isinstance(applied, dict) else None
        return str(name).rstrip(".").lower() if name else None

    by_name: dict = {}
    for row in prior:
        by_name.setdefault(name_of(row), []).append(row)
    keep = []
    for name, rows in by_name.items():
        if name is None or name in external or not all(eligible(row) for row in rows):
            keep.extend(rows)
            continue
        ordered = sorted(rows, key=lambda row: 0 if row["applied"].get("type") == "AAAA" else 1)
        for index, row in enumerate(ordered):
            try:
                outcome = host_destroy._remove_cloudflare({"_records": [row]}, client)[0]
            except cloudflare.CloudflareError as exc:
                print(f"warning: old DNS records for {name} were kept ({exc}); destroy "
                      "still removes them", file=sys.stderr)
                keep.extend(ordered[index:])
                break
            if outcome.get("state") not in {"removed", "already_absent"}:
                keep.extend(ordered[index:])
                break
    return keep


def _remove_moved_site_addresses(repository, key: str, left_over: dict, client,
                                 written_addresses=frozenset()) -> None:
    """After a verified apply: delete the A/AAAA records the site's old server left.

    ``left_over`` maps (zone id, record id) to (hostname, live record) for each address
    record of a type this apply does not write. One is deleted only when the saved state
    of the same project and environment on another remote proves Sandbox created it, no
    other target saved or reserved it, and it still holds exactly what Sandbox wrote.
    Only AAAA records are deleted. Everything stays when any target's saved state cannot
    be read, when the state lock is busy, or when the "old server" wrote an address this
    apply writes too (one machine under two names). Any other record stays, with a
    warning. Nothing here fails the finished apply.
    """
    try:
        # Decide and delete under the state lock, as host destroy does: another apply
        # may save or reserve these names at any moment.
        with repository.state_lock(timeout_seconds=30):
            state = repository.load()
            if getattr(state, "unreadable", None):
                print("warning: did not check for DNS records of an old server: the saved "
                      "state of another target cannot be read", file=sys.stderr)
                return
            _remove_proven_moved_site_addresses(state, key, left_over, client,
                                                written_addresses)
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(f"warning: did not check for DNS records of an old server: {exc}", file=sys.stderr)


def _remove_proven_moved_site_addresses(state, key, left_over, client, written_addresses):
    from sandbox.hosting import destroy as host_destroy
    from sandbox.hosting.recovery.repository import reserved_hostnames
    site = key.split("/", 1)[-1]
    reserved = reserved_hostnames(state, key)
    old_rows = {}
    for owner, record in (state.get("hosts") or {}).items():
        if owner == key or owner.split("/", 1)[-1] != site or not isinstance(record, dict):
            continue
        rows = [row for row in record.get("records") or [] if isinstance(row, dict)]
        if any(isinstance(row.get("applied"), dict)
               and row["applied"].get("content") in written_addresses for row in rows):
            continue  # The same machine under another name: its records are still in use.
        held = host_destroy._records_held_elsewhere(state, owner)
        for row in rows:
            if ("previous" in row and row["previous"] is None
                    and isinstance(row.get("applied"), dict)
                    and row["applied"].get("type") == "AAAA"
                    and not host_destroy._record_identities(row) & held):
                old_rows[(row.get("zone_id"), row.get("created_id"))] = row
    for identity, (hostname, live) in left_over.items():
        row = old_rows.get(identity)
        what = f"{live.get('type')} record of {hostname} to {live.get('content')}"
        if live.get("type") != "AAAA":
            reason = "only an old IPv6 record is removed"
        elif row is None:
            reason = "Sandbox has no saved proof that it created the record"
        elif hostname in reserved:
            reason = f"an unfinished apply of {reserved[hostname]} holds the hostname"
        else:
            try:
                outcome = host_destroy._remove_cloudflare({"_records": [row]}, client)[0]["state"]
            except (cloudflare.CloudflareError, OSError) as exc:
                reason = str(exc)
            else:
                if outcome in {"removed", "already_absent"}:
                    print(f"removed the old server's {what}", file=sys.stderr)
                    continue
                reason = "it changed after Sandbox wrote it"
        print(f"warning: kept the {what}: {reason}. This apply did not set it, so some "
              "visitors may reach another server; delete it in Cloudflare if it is old",
              file=sys.stderr)


def _first_adoption_records(prior, changes: list[dict]) -> list[dict]:
    """Records for host destroy: keep what the first apply found, per managed record.

    `changes` holds what this run replaced, which rollback needs. Once a record is
    ours, a later apply sees our own record as "previous", and destroy must not
    restore that. A record whose id changed was recreated, so it starts over.
    """
    known = {
        (item.get("zone_id"), item.get("created_id")): item
        for item in (prior if isinstance(prior, list) else [])
        if isinstance(item, dict) and item.get("zone_id") and item.get("created_id")
        and "previous" in item
    }
    saved = []
    for change in changes:
        first = known.get((change["zone_id"], change["created_id"]))
        saved.append(change if first is None else {**change, "previous": first["previous"]})
    return saved


def _continue_host_edge_only(validated: dict, entry: dict, remote_name: str,
                             _request: RecoveryRequest, operation: dict) -> dict:
    """Continue only the declared Caddy/Cloudflare edge for a proven runtime."""
    lease = _acquire_host_apply_lease(entry, validated)
    try:
        return _continue_host_edge_only_unleased(validated, entry, remote_name, _request, operation)
    finally:
        _release_host_apply_lease(entry, lease)


def _continue_host_edge_only_unleased(validated: dict, entry: dict, remote_name: str,
                                      _request: RecoveryRequest, operation: dict) -> dict:
    secret_values, missing = _secret_status(validated)
    if missing:
        raise hosting.HostingError("missing hosting secrets: " + ", ".join(missing))
    state = hosting.load_host_state()
    key = hosting.state_key(remote_name, validated)
    recorded = dict((state.get("hosts") or {}).get(key) or {})
    if (recorded.get("hosting_operation") or {}).get("digest") != operation.get("digest"):
        raise RuntimeError("hosting operation changed before edge continuation")
    port = recorded.get("loopback_port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise RuntimeError("edge continuation requires a proven existing loopback port")
    home = remote.resolve_sandbox_home(entry)
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    apply_log = f"{runtime_dir}/apply.log"
    try:
        edge_intent = validate_edge_intent(
            (operation.get("evidence") or {}).get("edge_intent"))
    except ValueError:
        raise RuntimeError("edge continuation intent is unavailable") from None
    if (
            canonical_digest(edge_intent) !=
            (operation.get("evidence") or {}).get("edge_intent_digest")):
        raise RuntimeError("edge continuation intent is unavailable")
    client = cloudflare.Client()
    caddy_name = f"sandbox-host-{validated['project']}-{validated['environment']}"
    edge = _host_edge(entry)
    edge.preflight(validated, caddy_name)
    previous_caddy = edge.read_previous(caddy_name)
    changes: list[dict] = []

    def rollback() -> None:
        failures = []
        for change in reversed(changes):
            try:
                client.restore_record(
                    change["zone_id"], change["previous"], change["created_id"])
            except Exception as exc:
                failures.append(f"DNS restore: {exc}")
        try:
            _restore_edge_fail_closed(
                edge, caddy_name, previous_caddy, validated=validated,
                new_edge_live=edge_live["new"], log_path=apply_log)
        except Exception as exc:
            failures.append(f"{'Caddy' if edge.mode == 'caddy' else 'nginx'} restore: {exc}")
        if failures:
            raise hosting.HostingError("; ".join(failures))

    result: dict = {}
    edge_live = {"new": False}

    def apply() -> None:
        proxied = edge_intent["proxied"]
        cert_path = key_path = certificate = None
        runtime = {"loopback_port": port, "records": edge_intent["records"],
                   "certificate_hostnames": edge_intent["certificate_hostnames"]}
        _refuse_proxied_records_for_private(client, validated, runtime)
        cert_path, key_path, certificate = edge.certificate(
            proxied, validated, runtime, recorded, client, home, caddy_name)
        route_tag = _route_tag(validated)
        render_validated = {**validated, "route_tag": route_tag} if route_tag else validated
        content = edge.render(render_validated, port, cert_path, key_path, secret_values)
        edge.configure(caddy_name, content, previous_caddy, log_path=apply_log)
        edge_live["new"] = True
        zones: dict[str, dict] = {}
        drift_rule = bool((edge_intent.get("dns_coverage") or {}).get("drift_rule"))
        for wanted in edge_intent["records"]:
            hostname = wanted["hostname"]
            zone = zones.setdefault(hostname, _zone_for_hostname(client, hostname))
            if proxied and client.current_ssl_mode(zone["id"]) != "strict":
                raise RuntimeError("edge recovery requires an already-strict zone policy")
            kind = "AAAA" if ":" in wanted["address"] else "A"
            records = client.records(zone["id"], hostname)
            _refuse_proxied_now(validated, hostname, records)
            cname = next((item for item in records if item.get("type") == "CNAME"), None)
            if cname:
                raise RuntimeError(
                    f"declared hostname {hostname} has a conflicting CNAME; edge recovery does not replace it")
            previous = next((item for item in records if item.get("type") == kind), None)
            if drift_rule:
                record_check = targets.check_exact_record(
                    wanted, records, recorded.get("records"),
                    allow_overwrite=False,
                )
                if record_check.get("action") == "adopt":
                    existing = record_check.get("existing") or previous
                    changes.append({"zone_id": zone["id"], "previous": previous,
                                    "created_id": (existing or {}).get("id"),
                                    "applied": _applied_record(existing)})
                    continue
            created = client.upsert_address(
                zone["id"], hostname, wanted["address"], proxied=proxied)
            changes.append({"zone_id": zone["id"], "previous": previous,
                            "created_id": created.get("id"),
                            "applied": _applied_record(created)})
        certificate = edge.after_dns(
            render_validated, port, secret_values, cert_path, certificate, caddy_name,
            log_path=apply_log)
        credentials = None
        if validated.get("basic_auth"):
            auth = validated["basic_auth"]
            credentials = (auth["username"], secret_values[auth["password_secret"]])
        kwargs = {"healthcheck_path": edge_intent["healthcheck_path"],
                  "basic_auth_enabled": edge_intent["basic_auth"]["enabled"],
                  **_privacy_verify_kwargs(validated)}
        if route_tag:
            kwargs["route_tag"] = route_tag
        if credentials is not None:
            kwargs["basic_auth_credentials"] = credentials
        evidence = None
        if "dns_coverage" in edge_intent and edge_intent["dns_coverage"].get("mode") == "shared":
            cov_zone = edge_intent["dns_coverage"]["zone"]
            evidence = targets.verify_shared(
                edge_intent["routes"],
                cov_zone,
                _verify_edge,
                **kwargs,
            )
        else:
            _verify_edge(edge_intent["routes"], **kwargs)
        edge_state = {"state": "ready"}
        if evidence is not None:
            edge_state["evidence"] = evidence
        result["record"] = {
            "certificate": certificate,
            # A wildcard target writes no rows here; keep the per-name rows it saved
            # so the next apply retires them and destroy still sees them.
            "records": (list(recorded.get("records") or [])
                        if hosting.wildcard_zone(validated)
                        else _first_adoption_records(recorded.get("records"), changes)),
            "caddy_name": caddy_name, "edge": edge_state,
            "front_door_declaration": front_door_refresh.declaration_digest(validated),
        }
        if edge_intent.get("external_dns"):
            result["record"]["dns_external"] = list(edge_intent["external_dns"])
        if edge.mode != "caddy":
            result["record"]["front_door"] = edge.mode

    hosting.apply_with_rollback(apply, rollback)
    return result


def _front_door_refresh_safe(text: object, secret_values: dict) -> str:
    """Error text fit for output and the record: secrets and private values redacted."""
    safe = str(text)
    for secret in (secret_values or {}).values():
        if secret:
            safe = safe.replace(secret, "[REDACTED]")
    return remote.redact_text(safe)[:800]


def _prepare_front_door_refresh(validated: dict, entry: dict, remote_name: str,
                                state: dict, secret_values: dict) -> dict:
    """Every check and the render of a refresh (spec 084); no remote change.

    Reads only: the target record, the installed route (strictly), the certificate
    files, the remote's nginx facts and, for a private target, its Cloudflare
    records. Raises ``FrontDoorRefreshRefused`` with a stable code.
    """
    from sandbox.hosting import login_service as login
    refused = front_door_refresh.FrontDoorRefreshRefused
    key = hosting.state_key(remote_name, validated)
    record = (state.get("hosts") or {}).get(key)
    if not isinstance(record, dict):
        raise refused(front_door_refresh.NO_ROUTE, "the target is not deployed on this controller")
    reason = front_door_refresh.fence_reason(record)
    if reason:
        raise refused(front_door_refresh.FENCED, reason)
    auth = validated.get("basic_auth") or {}
    if auth and not secret_values.get(auth["password_secret"]):
        raise refused(front_door_refresh.SECRETS_MISSING,
                      f"basic auth secret {auth['password_secret']} is unavailable")
    caddy_name = f"sandbox-host-{validated['project']}-{validated['environment']}"
    edge = _host_edge(entry)  # front_door.require_capability(HOST_ROUTES), before any effect
    intent = _desired_edge_intent(validated, entry)
    binding = front_door_refresh.check_recorded_binding(
        record, validated, desired_records=intent["records"], front_door=edge.mode,
        route_name=caddy_name)
    edge.preflight(validated, caddy_name)
    try:
        previous = edge.read_strict(caddy_name)
    except Exception as exc:
        raise refused(front_door_refresh.ROUTE_UNREADABLE,
                      _front_door_refresh_safe(exc, secret_values)) from None
    if previous is None:
        raise refused(front_door_refresh.NO_ROUTE, "the remote has no installed route for this target")
    if not edge.restorable(previous):
        raise refused(front_door_refresh.ROUTE_UNPROVABLE,
                      "the installed route has no marker, so a failed refresh could not prove it "
                      "was put back; run a full `sb host apply` instead")
    private = login.is_private(validated.get("login_service"))
    if private:
        _refuse_proxied_records_for_private(
            cloudflare.Client(), validated, {"records": intent["records"]})
    cert_path, key_path = edge.existing_certificate_for_refresh(
        intent["proxied"], validated, caddy_name)
    port = binding.loopback_port
    old_tag = front_door_refresh.route_tag_of(previous)
    gated = bool(login.gate_hostnames(validated.get("login_service")))
    rendered = route_tag = None
    unchanged = False
    if gated and old_tag:
        # Same route text with the installed tag means nothing to reload.
        candidate = edge.render({**validated, "route_tag": old_tag}, port, cert_path,
                                key_path, secret_values)
        if candidate == previous:
            rendered, route_tag, unchanged = candidate, old_tag, True
    if rendered is None:
        route_tag = _route_tag(validated)
        render_validated = {**validated, "route_tag": route_tag} if route_tag else validated
        rendered = edge.render(render_validated, port, cert_path, key_path, secret_values)
        unchanged = rendered == previous
    front_door_refresh.check_no_weakening(
        previous, rendered, private=private, marked_private=hosting.is_marked_private_route,
        https_before=_route_serves_https(previous), https_after=_route_serves_https(rendered))
    gates = sorted(login.gate_hostnames(validated.get("login_service")))
    return {"edge": edge, "key": key, "caddy_name": caddy_name, "previous": previous,
            "rendered": rendered, "route_tag": route_tag, "unchanged": unchanged,
            "binding": binding, "private": private, "intent": intent,
            "summary": {
                "target": f"{validated['project']}/{validated['environment']}",
                "front_door": edge.mode, "route_name": caddy_name, "loopback_port": port,
                "private": private, "gate_hostnames": gates,
                "hostnames": sorted(route["hostname"] for route in validated["routes"]),
                "route_before": front_door_refresh.digest_text(previous),
                "route_after": front_door_refresh.digest_text(rendered),
                "legacy_binding": binding.legacy, "would_reload": not unchanged}}


def _record_front_door_refresh(key: str, fields: dict, *, declaration: str | None = None) -> None:
    """Keep the refresh outcome on the target; nothing else in the record changes."""
    with RecoveryRepository().state_lock():
        state = hosting.load_host_state()
        record = (state.get("hosts") or {}).get(key)
        if not isinstance(record, dict):
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.NO_ROUTE, "the target record disappeared during the refresh")
        record["front_door_refresh"] = {"at": int(time.time()), **fields}
        if declaration is not None:
            record["front_door_declaration"] = declaration
        hosting.save_host_state(state)


def _restore_front_door_route(edge, name: str, previous: str, log_path: str) -> tuple[str, str | None]:
    """Put the installed route back and prove it (spec 084).

    The previous route is what the refresh replaced, and the prepare step already
    required it to be a marked private route for a private manifest, so it is the
    route the fail-closed rule allows back. It goes back through the forced
    re-install the spec 081 closure uses (validate, reload even when the file already
    matches, and on nginx the route's own marker answering), then is read back
    strictly. Anything less is ``restore_failed``.
    """
    try:
        edge.reconcile(name, previous, log_path=log_path)
        if edge.read_strict(name) != previous:
            return "restore_failed", "the route read back differs from the previous route"
        return "restored", None
    except Exception as exc:  # noqa: BLE001 -- reported, never hidden
        return "restore_failed", str(exc) or type(exc).__name__


def _verify_front_door_refresh(validated: dict, secret_values: dict, prepared: dict) -> None:
    """The same proof an apply's edge step gives, for the routes as they are now."""
    kwargs = {"healthcheck_path": (validated.get("healthcheck") or {}).get("path") or "/",
              "basic_auth_enabled": bool(validated.get("basic_auth")),
              **_privacy_verify_kwargs(validated)}
    if prepared["route_tag"]:
        kwargs["route_tag"] = prepared["route_tag"]
    if validated.get("basic_auth"):
        auth = validated["basic_auth"]
        kwargs["basic_auth_credentials"] = (auth["username"], secret_values[auth["password_secret"]])
    coverage = validated.get("dns_coverage") or {}
    if coverage.get("mode") == "shared":
        targets.verify_shared(validated["routes"], coverage["zone"], _verify_edge, **kwargs)
    else:
        _verify_edge(validated["routes"], **kwargs)


def _front_door_refresh_refusal(exc: BaseException, secret_values: dict):
    """One stable-code refusal for any failure before the route changed."""
    if isinstance(exc, front_door_refresh.FrontDoorRefreshRefused):
        return exc
    text = str(exc)
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9_]*", code) is None:
        match = re.match(r"^([a-z][a-z0-9_]+):", text)
        code = match.group(1) if match else front_door_refresh.UNAVAILABLE
    return front_door_refresh.FrontDoorRefreshRefused(
        code, _front_door_refresh_safe(text, secret_values) or type(exc).__name__)


def _refresh_host_front_door(validated: dict, entry: dict, remote_name: str, *,
                             confirm: bool) -> dict:
    """Re-render and reload only the target's front-door route (spec 084).

    Without ``confirm`` it answers the plan. With it, under the target's effect lock
    and remote lease, it re-checks everything, audits, reloads the route (unless it
    is unchanged), verifies it, and on any failure puts the previous route back
    through the apply's fail-closed restore. It never touches Compose, containers,
    initializers, the checkout, DNS records or certificates, and it records no
    delivery attempt. Every failure raises ``FrontDoorRefreshRefused``.
    """
    secret_values: dict = {}
    try:
        if validated["secrets"].get("provider_profiles"):
            auth = validated.get("basic_auth") or {}
            if auth:
                key = auth["password_secret"]
                value = personal_secrets.resolve_secret(key)
                if value:
                    secret_values[key] = value
        else:
            secret_values, _missing = _secret_status(validated)
        if not confirm:
            prepared = _prepare_front_door_refresh(
                validated, entry, remote_name, hosting.load_host_state(), secret_values)
            return {"ok": True, "action": "plan", **prepared["summary"]}
        _host_edge(entry)  # front_door.require_capability(HOST_ROUTES) before lock, lease or audit
        key = hosting.state_key(remote_name, validated)
        try:
            port = RecoveryRepository().target_mutation_port("sync")
            with port.target_mutation_transaction(key):
                lease = _acquire_host_apply_lease(entry, validated)
                try:
                    return _refresh_host_front_door_leased(
                        validated, entry, remote_name, secret_values)
                finally:
                    _release_host_apply_lease(entry, lease)
        except TimeoutError:
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.FENCED, "another host apply or recovery owns this target") from None
    except Exception as exc:  # noqa: BLE001 -- every failure leaves with a stable code
        raise _front_door_refresh_refusal(exc, secret_values) from None


def _refresh_host_front_door_leased(validated: dict, entry: dict, remote_name: str,
                                    secret_values: dict) -> dict:
    target = f"{validated['project']}/{validated['environment']}"
    audit_fields = {"controller": _controller_lease_owner(), "remote": remote_name,
                    "target": target}
    with front_door_refresh.AuditLog(front_door_refresh.audit_path(RUNTIME_DIR)) as audit:
        try:
            # Re-read under the lease: an apply that finished meanwhile changes the record.
            with RecoveryRepository().state_lock():
                state = hosting.load_host_state()
            prepared = _prepare_front_door_refresh(
                validated, entry, remote_name, state, secret_values)
        except Exception as exc:
            refusal = _front_door_refresh_refusal(exc, secret_values)
            audit.write(op="end", outcome="refused", code=refusal.code, **audit_fields)
            raise refusal from None
        summary = prepared["summary"]
        edge, name, previous = prepared["edge"], prepared["caddy_name"], prepared["previous"]
        home = remote.resolve_sandbox_home(entry)
        apply_log = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}/apply.log"
        audit_fields.update(front_door=summary["front_door"], route_before=summary["route_before"],
                            route_after=summary["route_after"])
        audit.write(op="start", outcome="started", **audit_fields)
        try:
            _record_front_door_refresh(prepared["key"], {
                "state": "started", "route_before": summary["route_before"],
                "route_after": summary["route_after"], "code": None, "restore": None})
        except Exception as exc:
            refusal = _front_door_refresh_refusal(exc, secret_values)
            audit.write(op="end", outcome="refused", code=refusal.code, **audit_fields)
            raise refusal from None
        reloaded = False
        action = "unchanged"
        try:
            if not prepared["unchanged"]:
                reloaded = True
                action = "refreshed"
                edge.configure(name, prepared["rendered"], previous, log_path=apply_log)
            _verify_front_door_refresh(validated, secret_values, prepared)
            # Reporting is inside the failure boundary: a refresh whose outcome cannot be
            # recorded and audited is rolled back like one that failed verification.
            _record_front_door_refresh(prepared["key"], {
                "state": action, "route_before": summary["route_before"],
                "route_after": summary["route_after"], "code": None, "restore": None},
                declaration=front_door_refresh.declaration_digest(validated))
            audit.write(op="end", outcome=action, **audit_fields)
        except Exception as exc:
            detail = _front_door_refresh_safe(exc, secret_values)
            restore = None
            if reloaded:
                restore, problem = _restore_front_door_route(edge, name, previous, apply_log)
                if problem:
                    detail += "; restore failed: " + _front_door_refresh_safe(problem, secret_values)
            # The outcome above is what the caller gets, whatever reporting does now.
            try:
                audit.write(op="end", outcome="failed", code=front_door_refresh.FAILED,
                            restore=restore, **audit_fields)
            except Exception as audit_exc:
                detail += "; outcome not audited: " + _front_door_refresh_safe(audit_exc, secret_values)
            try:
                _record_front_door_refresh(prepared["key"], {
                    "state": "failed", "route_before": summary["route_before"],
                    "route_after": summary["route_after"],
                    "code": front_door_refresh.FAILED, "restore": restore})
            except Exception as record_exc:
                detail += "; outcome not recorded: " + _front_door_refresh_safe(record_exc, secret_values)
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.FAILED, detail, restore=restore) from None
    return {"ok": True, "action": action, **summary}


def front_door_refresh_request(remote_name: str | None, *, target: str | None = None,
                               name: str | None = None, project_dir: str | None = None,
                               environment: str | None = None, confirm: bool = False) -> dict:
    """The MCP entry (spec 084): the CLI's JSON answer, never an exception."""
    try:
        if not remote_name:
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.UNAVAILABLE, "remote is required")
        if target or name:
            from sandbox.hosting import target_resolution
            resolved = target_resolution.resolve(
                remote_name, target=target, name=name, project_dir=project_dir,
                environment=environment)
            project_dir, environment = resolved.project_dir, resolved.environment
        validated = hosting.validate_manifest(project_dir or ".", environment)
        entry = host_target(remote_name)
        if not entry:
            raise front_door_refresh.FrontDoorRefreshRefused(
                front_door_refresh.UNAVAILABLE, f"no remote named '{remote_name}'")
        return _refresh_host_front_door(validated, entry, remote_name, confirm=bool(confirm))
    except Exception as exc:  # noqa: BLE001 -- a tool answers, it never raises
        return _front_door_refresh_refusal(exc, {}).payload()


def _cmd_host_refresh_front_door(validated: dict, entry: dict, remote_name: str, args) -> None:
    try:
        result = _refresh_host_front_door(
            validated, entry, remote_name, confirm=bool(getattr(args, "confirm", False)))
    except front_door_refresh.FrontDoorRefreshRefused as exc:
        if getattr(args, "json", False):
            print(json.dumps(exc.payload(), sort_keys=True))
            raise SystemExit(1)
        die(str(exc))
    if getattr(args, "json", False):
        print(json.dumps(result, sort_keys=True))
        return
    if result["action"] == "plan":
        print(f"front-door refresh plan for {result['target']} ({result['front_door']}): "
              f"{'would reload' if result['would_reload'] else 'route unchanged'}; "
              f"route {result['route_before']} -> {result['route_after']}"
              + ("; legacy binding (no recorded declaration yet)" if result["legacy_binding"] else "")
              + "; pass --confirm to refresh")
        return
    ok(f"front door {result['action']} for {result['target']} ({result['front_door']})")


def _host_runtime_diagnose(validated: dict, entry: dict, remote_name: str,
                           state: dict, *, initializer_service: str | None = None) -> dict:
    """Collect one read-only deployment explanation without exposing secrets."""
    init_services = list(validated["compose"].get("init_services", []))
    if initializer_service is not None and initializer_service not in init_services:
        raise hosting.HostingError(
            "--initializer must name a service declared in compose.init_services"
        )
    result = _host_runtime_status(validated, entry, remote_name, state)
    result["disk"] = {"state": "unavailable", "free_mb": None}
    result["images"] = []
    result["image_state"] = {"state": "unavailable", "reason": "image metadata not observed"}
    result.setdefault("source_revision", {"state": "not_declared", "checks": []})
    result["apply_log"] = None
    if initializer_service is not None:
        result["initializer_evidence"] = {
            "service": initializer_service,
            "status": "unavailable",
            "reason": "observation_unavailable",
        }
    if not can_operate_host(entry):
        result["disk"]["reason"] = "remote is not provisioned"
        result["image_state"] = {"state": "unavailable", "reason": "remote is not provisioned"}
        return result

    try:
        home = remote.resolve_sandbox_home(entry)
        runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
        result["apply_log"] = f"{runtime_dir}/apply.log"
        try:
            result["disk"] = {"state": "ready", "free_mb": _remote_disk_free_mb(entry, home)}
        except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            result["disk"] = {
                "state": "unavailable",
                "free_mb": None,
                "reason": remote.redact_text(str(exc))[:500],
            }

        source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
        prefix = _compose_prefix(
            validated, source_dir,
            f"{runtime_dir}/compose.override.yml",
            f"{runtime_dir}/environment.env",
        )
        if initializer_service is not None:
            try:
                evidence = _initializer_dependency_evidence(
                    entry, f"{prefix} --profile jobs", initializer_service,
                    marker_path=f"{runtime_dir}/.initializer-started-at",
                    wait_for_completion=False,
                )
                result["initializer_evidence"] = {
                    "service": initializer_service,
                    **evidence,
                }
            except (hosting.HostingError, RuntimeError, subprocess.SubprocessError,
                    OSError, ValueError):
                # Return only a finite reason code, never arbitrary remote output.
                result["initializer_evidence"] = {
                    "service": initializer_service,
                    "status": "unavailable",
                    "reason": "observation_unavailable",
                }
        try:
            raw_images = _remote_checked(entry, f"{prefix} images --format json", timeout=60)
            items = []
            try:
                parsed = json.loads(raw_images)
                if isinstance(parsed, list):
                    items = [x for x in parsed if isinstance(x, dict)]
                elif isinstance(parsed, dict):
                    items = [parsed]
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            if not items:
                for line in (raw_images or "").splitlines():
                    try:
                        item = json.loads(line)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if isinstance(item, dict):
                        items.append(item)
            for item in items:
                result["images"].append({
                    key: item.get(key)
                    for key in ("Service", "Name", "Image", "ID", "Created", "Size")
                    if item.get(key) is not None
                })
            result["image_state"] = {"state": "ready" if result["images"] else "unknown"}
            if not result["images"]:
                result["image_state"]["reason"] = "Compose returned no image rows"
        except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            result["image_state"] = {
                "state": "unavailable",
                "reason": remote.redact_text(str(exc))[:500],
            }

        # Source-revision and service-health evidence already came from the
        # single bounded status observer. Diagnose adds disk and image facts;
        # initializer evidence is queried only for an explicitly selected
        # service above, so a manifest cannot multiply SSH calls by service.
    except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        result["health"] = {
            "state": "unavailable",
            "reason": remote.redact_text(str(exc))[:500],
        }
    return result


REGISTER_MEMORY_LIMIT = "1024M"


def _issue_host_autologin(validated: dict, entry: dict | None, remote_name: str,
                          state: dict, ttl_seconds: int | None,
                          save_state=None, *, run=None, home: str | None = None,
                          token_hash: str | None = None,
                          permanent: bool = False) -> dict:
    """Install one hashed token and return its link; the token goes nowhere else.

    ``run(command, timeout)`` and ``home`` default to the remote over SSH. The
    installed owner passes a local runner and its own home (``--here``), plus
    the ``token_hash`` its controller made: the token then never exists here,
    and the result carries ``login_base`` (the link without ``#token``) for
    the controller to complete.
    """
    if run is None:
        def run(command, timeout):
            return _remote_checked(entry, command, timeout=timeout)
    config = validated.get("autologin")
    if not config:
        raise hosting.HostingError("this hosting environment does not declare autologin")
    if type(permanent) is not bool:
        raise hosting.HostingError("permanent must be an explicit boolean")
    if permanent and ttl_seconds is not None:
        raise hosting.HostingError("--permanent cannot be combined with --ttl-seconds")
    if permanent and token_hash is not None:
        raise hosting.HostingError("permanent autologin cannot accept an external token hash")
    ttl = config["ttl_seconds"] if ttl_seconds is None else ttl_seconds
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 60 <= ttl <= 3600:
        raise hosting.HostingError("--ttl-seconds must be between 60 and 3600")
    key = hosting.state_key(remote_name, validated)
    host_state = state.get("hosts", {}).get(key)
    if not isinstance(host_state, dict):
        raise hosting.HostingError("host is not deployed; run `./sb host apply` before issuing a login URL")
    if permanent:
        hostname = next(route["hostname"] for route in validated["routes"] if route.get("primary"))
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        expires_at = 0
        plugin = hosting.render_permanent_autologin_mu_plugin(
            token_hash, config["user"], f"https://{hostname}"
        )
    else:
        if token_hash is None:
            token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode()).hexdigest()
        else:
            token = None
            if not isinstance(token_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", token_hash):
                raise hosting.HostingError("autologin hash must be SHA-256 hex")
        # Built before any effect, so a manifest without a primary route installs nothing.
        login_base = hosting.autologin_base(validated)
        issued_at = int(time.time())
        expires_at = issued_at + ttl
        plugin = hosting.render_autologin_mu_plugin(token_hash, config["user"], expires_at)
    home = remote.resolve_sandbox_home(entry) if home is None else home
    source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    prefix = _compose_prefix(validated, source_dir, f"{runtime_dir}/compose.override.yml",
                             f"{runtime_dir}/environment.env")
    payload = base64.b64encode(plugin.encode()).decode()
    target = config["container_path"]
    install = (
        f"set -eu; mkdir -p {shlex.quote(str(__import__('posixpath').dirname(target)))}; "
        f"temporary=$(mktemp {shlex.quote(target + '.XXXXXX')}); "
        'trap \'rm -f "$temporary"\' EXIT; '
        f'cat > "$temporary"; chmod 0644 "$temporary"; mv "$temporary" {shlex.quote(target)}'
    )
    service = shlex.quote(config.get("service") or validated["compose"]["service"])
    run((
        f"printf %s {shlex.quote(payload)} | base64 -d | {prefix} exec -T {service} "
        f"sh -c {shlex.quote(install)}"
    ), 60)
    run(f"{prefix} exec -T {service} test -s {shlex.quote(target)}", 30)
    if not permanent:
        from sandbox.hosting.autologin import register_script
        registration = register_script(target, token_hash, config["user"], issued_at, expires_at)
        # The image's CLI memory_limit (256M in the official WordPress image) is too
        # small to boot a site with many heavy plugins; registration then dies in
        # wp-load.php before it runs.
        run(f"{prefix} exec -T {service} php -d memory_limit={REGISTER_MEMORY_LIMIT} "
            f"-r {shlex.quote(registration)}", 60)
    host_state["autologin"] = {"user": config["user"], "expires_at": expires_at}
    if permanent:
        host_state["autologin"]["one_time"] = False
    (save_state or hosting.save_host_state)(state)
    if permanent:
        return {"url": hosting.autologin_url(validated, token, expires_at, permanent=True),
                "expires_at": expires_at, "one_time": False, "user": config["user"]}
    link = {"url": f"{login_base}#{token}"} if token is not None else {"login_base": login_base}
    return {**link, "expires_at": expires_at, "one_time": True, "user": config["user"]}


def _issue_host_login_link(validated: dict, entry: dict, remote_name: str, state: dict,
                           name: str, ttl_seconds: int | None, email, save_state=None) -> dict:
    """Deliver one token record to the login service and return its link."""
    from sandbox.hosting import login_service as login
    config = validated["login_service"]["entries"][name]
    ttl = config["ttl_seconds"] if ttl_seconds is None else ttl_seconds
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 60 <= ttl <= 3600:
        raise hosting.HostingError("--ttl-seconds must be between 60 and 3600")
    key = hosting.state_key(remote_name, validated)
    host_state = state.get("hosts", {}).get(key)
    if not isinstance(host_state, dict):
        raise hosting.HostingError("host is not deployed; run `./sb host apply` before issuing a login URL")
    token = secrets.token_urlsafe(32)
    issued_at = int(time.time())
    expires_at = issued_at + ttl
    record = login.render_token_record(
        name, hashlib.sha256(token.encode()).hexdigest(), issued_at, expires_at,
        email.address if email is not None else None)
    home = remote.resolve_sandbox_home(entry)
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    prefix = _compose_prefix(validated, f"{home}/deploy-src/hosts/{validated['project']}",
                             f"{runtime_dir}/compose.override.yml", f"{runtime_dir}/environment.env")
    target = login.record_path(name)
    service = shlex.quote(login.SERVICE_NAME)
    # Over stdin: the record names a person and argv is visible to process listings.
    _remote_checked(entry, f"{prefix} exec -T {service} sh -c {shlex.quote(login.install_script(target))}",
                    timeout=60, input_data=record)
    _remote_checked(entry, f"{prefix} exec -T {service} test -s {shlex.quote(target)}", timeout=30)
    email_saved = False
    if (email is not None and email.source != "saved_default"
            and (email.replace_default or not host_state.get(login.STATE_KEY))):
        host_state[login.STATE_KEY] = email.address
        (save_state or hosting.save_host_state)(state)
        email_saved = True
    result = {"url": login.login_link(config, token), "expires_at": expires_at, "one_time": True,
              "service": name, "hostname": config["hostname"]}
    if email is not None:
        result.update(email=email.address, email_source=email.source, email_saved=email_saved)
    return result


def _operator_terminal():
    """The controlling terminal, for a value that must reach the operator's eyes only.

    No terminal (a job, an agent's shell, a pipe, MCP) means None, so the caller refuses
    before minting anything.
    """
    try:
        return open("/dev/tty", "w", encoding="utf-8")
    except OSError:
        return None


def _site_remote(validated: dict, entry: dict, name: str, verb: str, *extra: str,
                 input_data: str | None = None, on_completed=None) -> dict:
    """Run one site verb inside the running login service and read its one-line reply."""
    from sandbox.hosting import login_service as login
    home = remote.resolve_sandbox_home(entry)
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    prefix = _compose_prefix(validated, f"{home}/deploy-src/hosts/{validated['project']}",
                             f"{runtime_dir}/compose.override.yml", f"{runtime_dir}/environment.env")
    output = _remote_checked(entry, login.site_command(prefix, verb, name, *extra), timeout=60,
                             **({"input_data": input_data} if input_data is not None else {}))
    # Completion and acceptance differ: a malformed/negative reply can still
    # follow a completed invocation. Transport failures never reach this signal.
    if on_completed is not None:
        on_completed()
    return login.parse_site_reply(output)


def _mint_site_link(validated: dict, entry: dict, remote_name: str, state: dict, name: str,
                    ttl: int, uses: int) -> dict:
    """Store one whole-site share link (spec 081 record); the token goes nowhere but the result."""
    from sandbox.commands import host_share
    from sandbox.hosting import login_service as login
    from sandbox.hosting import share
    config = validated["login_service"]["entries"][name]
    if not isinstance(state.get("hosts", {}).get(hosting.state_key(remote_name, validated)), dict):
        raise hosting.HostingError("host is not deployed; run `./sb host apply` before issuing a login URL")
    request = share.LinkRequest(entry=name, kind="site", scope="/", ttl_seconds=ttl, uses=uses)
    try:
        # Over stdin, and the hash only: argv is visible to process listings.
        minted, _reply = host_share.mint_link(validated, entry, request)
    except share.ShareRefusal as exc:
        raise login.LoginServiceError(
            "login_link_failed" if exc.code == "share_failed" else exc.code, exc.message) from None
    return {"link": share.share_url(config["hostname"], minted.token),
            "link_id": minted.link_id, "expires_at": minted.expires_at,
            "uses": uses, "service": name, "hostname": config["hostname"]}


def _cmd_host_site_link(validated: dict, entry: dict, args, declaration: dict, refuse) -> None:
    """Mint, list or revoke share links of a site_gate entry.

    A minted link is written once to the controlling terminal and nowhere else: not to
    stdout, ``--json``, logs, host state or the remote command line.
    """
    from sandbox.hosting import login_service as login
    from sandbox.hosting.share import ShareRefusal
    name = args.service
    listing = bool(getattr(args, "list_links", False))
    revoke = getattr(args, "revoke", None)
    uses = getattr(args, "uses", None)
    ttl_seconds = getattr(args, "ttl_seconds", None)
    if getattr(args, "email", None) is not None or getattr(args, "save_email", False):
        raise login.LoginServiceError("site_options_conflict", "--email does not apply to a site_gate entry")
    if (listing and revoke is not None) or ((listing or revoke is not None)
                                            and (uses is not None or ttl_seconds is not None)):
        raise login.LoginServiceError("site_options_conflict", "choose one of: mint, --list, or --revoke")

    def emit(payload: dict, line: str) -> None:
        if args.json:
            print(json.dumps({"ok": True, "service": name, **payload}, sort_keys=True))
        else:
            print(line)

    from sandbox.commands import host_share
    found = host_share.ShareTarget(remote=args.remote, validated=validated, entry=entry, label=name,
                                   project_dir="")
    if listing:
        try:
            reply = host_share.located(found).manage("list", name)
        except ShareRefusal as exc:
            raise login.LoginServiceError(exc.code, exc.message) from None
        links, sessions = list(reply.get("links") or []), list(reply.get("sessions") or [])
        emit({"links": links, "sessions": sessions},
             "\n".join([f"{len(links)} live link(s), {len(sessions)} session(s) for {name}"]
                       + [f"  {item.get('id')} used {item.get('used')}/{item.get('uses')}, expires "
                          f"{_utc(item.get('expires_at'))}" for item in links]
                       + [f"  {item.get('id')} from {item.get('link')}, expires {_utc(item.get('expires_at'))}"
                          for item in sessions]))
        return
    if revoke is not None:
        if not login.valid_revoke_target(revoke):
            raise login.LoginServiceError("site_link_unknown", "pass a link id (l-...), a session id (s-...), or all")
        # The same revoke as `sb host share revoke`, so a stack link's WordPress key goes too.
        # It finds the gate by Compose labels and takes no writer lock: the gate's own store
        # serializes it, and a revoke must work while an apply runs.
        try:
            reply = host_share.revoke_on_gate(found, name, revoke, runtime=host_share.located(found))
        except ShareRefusal as exc:
            raise login.LoginServiceError(exc.code, exc.message) from None
        counts = {"revoked_links": reply.get("revoked_links"), "revoked_sessions": reply.get("revoked_sessions")}
        emit(counts, f"Revoked {counts['revoked_links']} link(s) and {counts['revoked_sessions']} session(s)")
        return
    uses = login.SITE_DEFAULT_USES if uses is None else uses
    if isinstance(uses, bool) or not isinstance(uses, int) or not 1 <= uses <= login.SITE_MAX_USES:
        raise login.LoginServiceError("uses_out_of_range", f"--uses must be from 1 to {login.SITE_MAX_USES}")
    ttl = declaration["entries"][name]["ttl_seconds"] if ttl_seconds is None else ttl_seconds
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 60 <= ttl <= 3600:
        raise login.LoginServiceError("login_link_failed", "--ttl-seconds must be between 60 and 3600")
    login.assert_applicable(declaration, now=time.time())
    terminal = _operator_terminal()
    if terminal is None:
        raise login.LoginServiceError(
            "terminal_required",
            "a share link is shown only on the operator's terminal; run this command in an interactive terminal")
    with terminal:
        result = _with_host_writer_lock(
            validated, args.remote,
            lambda current, _save: _mint_site_link(validated, entry, args.remote, current, name, ttl, uses))
        link = result.pop("link")
        try:
            terminal.write(f"{link}\n")
            terminal.flush()
        except OSError:
            refuse("login_link_failed",
                   f"the terminal could not be written; revoke {result['link_id']} and mint a new link")
        del link
    emit({**result, "link_shown_on": "terminal"},
         f"Share link {result['link_id']} for {result['hostname']}, {uses} use(s), expires "
         f"{_utc(result['expires_at'])}; shown on the terminal above")


def _utc(epoch: object) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(epoch)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown"


def _cmd_host_login_link(validated: dict, entry: dict, args) -> None:
    """Issue a link for a named login-service entry and report it."""
    from sandbox.hosting import login_service as login

    def refuse(code: str, message: str) -> None:
        if args.json:
            print(json.dumps({"ok": False, "code": code, "message": message}, sort_keys=True))
            raise SystemExit(1)
        die(f"{code}: {message}")

    declaration = validated.get("login_service")
    try:
        if not declaration:
            raise login.LoginServiceError(
                "login_service_not_declared", "this environment declares no autologin.login_service")
        if not args.service:
            raise login.LoginServiceError(
                "login_entry_required",
                "pass --service with one of: " + ", ".join(sorted(declaration["entries"])))
        config = declaration["entries"].get(args.service)
        if config is None:
            raise login.LoginServiceError(
                "login_entry_unknown",
                "declared entries are: " + ", ".join(sorted(declaration["entries"])))
        if config["mode"] == "site_gate":
            try:
                return _cmd_host_site_link(validated, entry, args, declaration, refuse)
            except TimeoutError:
                refuse("login_link_failed", "another host apply or recovery owns this target")
            except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
                refuse("login_link_failed", remote.redact_text(str(exc))[:500])
        if (getattr(args, "uses", None) is not None or getattr(args, "list_links", False)
                or getattr(args, "revoke", None) is not None):
            raise login.LoginServiceError(
                "site_gate_only", "--uses, --list and --revoke apply only to site_gate entries")
        login.assert_applicable(declaration, now=time.time())
        # Resolved before the writer lock, so a person typing an address never
        # holds up an apply. The lock re-reads the saved default before writing.
        recorded = hosting.load_host_state().get("hosts", {}).get(
            hosting.state_key(args.remote, validated)) or {}
        email = login.resolve_email(
            config, requested=args.email, replace_default=args.save_email,
            saved=recorded.get(login.STATE_KEY), stdin=sys.stdin, stderr=sys.stderr)
    except login.LoginServiceError as exc:
        refuse(exc.code, exc.message)
    except hosting.HostingError as exc:
        refuse("login_link_failed", remote.redact_text(str(exc))[:500])
    try:
        result = _with_host_writer_lock(
            validated, args.remote,
            lambda current, durable_save: _issue_host_login_link(
                validated, entry, args.remote, current, args.service,
                getattr(args, "ttl_seconds", None), email, save_state=durable_save))
    except TimeoutError:
        refuse("login_link_failed", "another host apply or recovery owns this target")
    except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        refuse("login_link_failed", remote.redact_text(str(exc))[:500])
    if args.json:
        print(json.dumps({"ok": True, **result}, sort_keys=True))
        return
    if email is not None:
        print(f"Login link for {result['email']} ({result['email_source']})")
    print(result["url"])


def _ensure_host_source(entry: dict, home: str, project: str) -> str:
    """Prepare the deployment checkout while holding its source lock."""
    from sandbox.hosting.target_lease import open_source_lock, source_lock_path

    target = f"{home}/deploy-src/hosts/{project}"
    # The deployment destination must satisfy the owner publication permissions.
    command = (
        f"set -e; umask 022; {open_source_lock(source_lock_path(home, project))} || exit 1; "
        f"flock -x -w 30 8; mkdir -p -- {shlex.quote(target)}; "
        f"cd {shlex.quote(target)}; "
        "if [ ! -d .git ]; then git init -q; git config receive.denyCurrentBranch updateInstead; fi"
    )
    _remote_checked(entry, command, timeout=60)
    return target


def _verify_remote_health(entry: dict, runtime: dict, progress=None) -> dict:
    port = runtime["loopback_port"]
    path = runtime["healthcheck"]["path"]
    minimum, maximum = min(runtime["healthcheck"]["statuses"]), max(runtime["healthcheck"]["statuses"])
    deadline = int(runtime.get("healthcheck", {}).get("deadline_seconds") or 60)
    payload = base64.b64encode(json.dumps({
        "url": f"http://127.0.0.1:{port}{path}",
        "minimum": minimum, "maximum": maximum, "deadline": deadline,
    }, separators=(",", ":")).encode()).decode()
    program = "\n".join((
        "import base64,json,subprocess,sys,time",
        "p=json.loads(base64.b64decode(sys.argv[1]));end=time.monotonic()+p['deadline'];attempt=0",
        "r={'schema_version':1,'complete':False,'status':None,'phases':[]}",
        "while time.monotonic()<end:",
        " remaining=end-time.monotonic()",
        " if remaining<=0:break",
        " attempt+=1",
        " try:q=subprocess.run(['curl','-fsS','--max-time',str(min(15,remaining)),'-o','/dev/null','-w','%{http_code}',p['url']],text=True,capture_output=True,timeout=remaining,check=False)",
        " except subprocess.TimeoutExpired:r['phases'].append({'phase':'health','state':'timeout','attempt':attempt});break",
        " try:code=int((q.stdout or '').strip())",
        " except ValueError:code=None",
        " if q.returncode==0 and code is not None and p['minimum']<=code<=p['maximum']:",
        "  r['complete']=True;r['status']=code;r['phases'].append({'phase':'health','state':'ready','attempt':attempt});break",
        " r['phases'].append({'phase':'health','state':'pending','attempt':attempt})",
        " remaining=end-time.monotonic()",
        " if remaining<=0:break",
        " time.sleep(min(2,remaining))",
        "print(json.dumps(r,separators=(',',':')))",
    ))
    result = remote.ssh_run(
        entry, shlex.join(["python3", "-c", program, payload]), timeout=deadline + 5,
    )
    try:
        receipt = json.loads((result.stdout or "").strip())
    except (TypeError, ValueError, json.JSONDecodeError):
        receipt = {"schema_version": 1, "complete": False, "status": None,
                   "phases": [{"phase": "health", "state": "unavailable"}]}
    if receipt.get("complete") is not True:
        raise RuntimeError(
            f"remote healthcheck did not return {minimum}-{maximum} within {deadline} seconds"
        )
    if progress is not None:
        progress("remote healthcheck passed")
    return receipt



class _EdgeAnswerMismatch(Exception):
    """A route answered, but not the way its privacy requires (spec 081)."""


# The gate marks every answer with this header; a front door's own 404 never carries it.
_GATE_HEADER = "X-Sandbox-Gate"
# A path no gate serves without a session: the gate answers it 404.
_GATE_CHECK_PATH = "/__sandbox/gate-check"


def _edge_failure_detail(error: BaseException) -> str:
    """Name the edge failure class without stringifying the exception."""
    if isinstance(error, _EdgeAnswerMismatch):
        return str(error)
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {getattr(error, 'code', 'error')}"
    reason = getattr(error, "reason", error)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return ("TLS certificate not trusted; if the origin uses a Cloudflare "
                "Origin CA certificate, this machine's DNS likely resolves the "
                "host to the origin instead of Cloudflare (flush the local DNS "
                "cache and retry)")
    if isinstance(reason, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(reason, socket.gaierror):
        return "DNS resolution failed"
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "connection timed out"
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    return "route unavailable"

# A recursive resolver that asks Cloudflare before a just-created record is
# served caches NXDOMAIN for the zone's negative TTL (often 30 minutes), which
# outlasts the whole verification loop. Wait once before the first lookup.
_NEW_DNS_RECORD_GRACE_SECONDS = 20


def _verify_edge(
    routes: list[dict],
    *,
    healthcheck_path: str = "/",
    basic_auth_enabled: bool = False,
    basic_auth_credentials: tuple[str, str] | None = None,
    fresh_hostnames: frozenset[str] = frozenset(),
    handlers: tuple = (),
    gate_hostnames: frozenset[str] = frozenset(),
    private_hostnames: frozenset[str] = frozenset(),
    route_tag: str | None = None,
    fresh_since: float | None = None,
) -> None:
    """Prove each route answers as declared.

    A public route answers 2xx/3xx (or 401 behind Basic Auth). A gate hostname
    (spec 081) answers a session-less request with the gate's own 404, marked by
    ``X-Sandbox-Gate``. A hostname of a ``share.private`` target other than the
    gate answers 404, so a route that serves the application fails verification.
    With ``route_tag``, those 404s must also carry the tag this apply rendered into
    its front-door route, so a stale route or a cached copy cannot pass for it.
    """
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """Treat a redirect response as a successful reachable route.

        The deploy verifier validates edge reachability, not an application's
        redirect destination. Following a WordPress network redirect can loop
        before content has been configured and would mask a healthy edge.
        """
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            return None

    from sandbox.hosting.edge_dns import OutsideDnsOpener
    opener = OutsideDnsOpener(
        urllib.request.build_opener(_NoRedirect, *handlers), _NoRedirect)
    if any(route["hostname"] in fresh_hostnames for route in routes):
        # ``fresh_since`` is when the apply wrote the records (time.monotonic());
        # the certificate and route work since then already counts as waiting.
        waited = 0.0 if fresh_since is None else max(0.0, time.monotonic() - fresh_since)
        if waited < _NEW_DNS_RECORD_GRACE_SECONDS:
            time.sleep(_NEW_DNS_RECORD_GRACE_SECONDS - waited)
    checks = [route for route in routes if not route["hostname"].startswith("*.")]

    stop = threading.Event()

    def check(route: dict) -> None:
        try:
            _verify_route(opener, route, healthcheck_path=healthcheck_path,
                          basic_auth_enabled=basic_auth_enabled,
                          basic_auth_credentials=basic_auth_credentials,
                          gate_hostnames=gate_hostnames, private_hostnames=private_hostnames,
                          route_tag=route_tag, stop=stop)
        except _EdgeVerifyStopped:
            raise
        except Exception:
            # One failed route fails the apply: the others stop at their next
            # retry, so rollback is not held back by a slow sibling (each can
            # otherwise retry for ~12 minutes).
            stop.set()
            raise

    if len(checks) <= 1 or _EDGE_VERIFY_WORKERS <= 1:
        for route in checks:
            check(route)
        return
    # Each route is an independent read-only probe; run them together and report
    # the first real failure in declaration order, as the serial loop did.
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=min(_EDGE_VERIFY_WORKERS, len(checks)),
                              thread_name_prefix="sandbox-edge-verify")
    try:
        futures = [pool.submit(check, route) for route in checks]
        errors = [future.exception() for future in futures]
    except BaseException:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    for error in errors:
        if error is not None and not isinstance(error, _EdgeVerifyStopped):
            raise error


class _EdgeVerifyStopped(Exception):
    """A sibling route failed first; this probe stopped without a verdict."""


def _edge_retry_pause(stop: "threading.Event | None") -> None:
    if stop is not None and stop.is_set():
        raise _EdgeVerifyStopped()
    time.sleep(10)
    if stop is not None and stop.is_set():
        raise _EdgeVerifyStopped()


# Routes verified at once by _verify_edge; 1 restores the serial order.
_EDGE_VERIFY_WORKERS = 8
_EDGE_VERIFY_ATTEMPTS = 30


def _wait_for_route_answer(opener, request, *, accepts,
                           stop: "threading.Event | None" = None,
                           settled_after: int = 0) -> BaseException | None:
    """Ask up to 30 times, 10 seconds apart. None once answered, else the last error.

    ``accepts`` names the HTTP error codes that count as an answer. Cloudflare can
    need several minutes to activate edge certificates after proxying a previously
    DNS-only alias for the first time.
    """
    last_error = None
    seen, same = None, 0
    for _ in range(_EDGE_VERIFY_ATTEMPTS):
        try:
            with opener.open(request, timeout=15) as response:
                if 200 <= response.status < 400:
                    return None
        except urllib.error.HTTPError as exc:
            if accepts(exc.code):
                return None
            last_error = exc
            # The site itself answered (not Cloudflare's 52x/530): the same answer three
            # times will not change, and the apply holds the remote's lock meanwhile.
            same = same + 1 if exc.code == seen else 1
            seen = exc.code
            if settled_after and same >= settled_after and not (exc.code == 530
                                                                or 520 <= exc.code <= 527):
                return last_error
        except Exception as exc:  # Edge propagation is external and transient.
            last_error = exc
            seen, same = None, 0
        _edge_retry_pause(stop)
    return last_error


def _verify_route(opener, route: dict, *, healthcheck_path: str, basic_auth_enabled: bool,
                  basic_auth_credentials: tuple[str, str] | None,
                  gate_hostnames: frozenset[str], private_hostnames: frozenset[str],
                  route_tag: str | None, stop: "threading.Event | None" = None) -> None:
    """Prove one route answers as declared (see ``_verify_edge``)."""
    if route["hostname"] in gate_hostnames:
        _verify_private_answer(opener, route["hostname"], _GATE_CHECK_PATH, gate=True,
                               route_tag=route_tag, basic_auth_enabled=basic_auth_enabled,
                               basic_auth_credentials=basic_auth_credentials, stop=stop)
        return
    if route["hostname"] in private_hostnames:
        _verify_private_answer(opener, route["hostname"], "/", gate=False, route_tag=route_tag,
                               stop=stop)
        return
    path = healthcheck_path if route.get("mode") == "serve" else "/"
    # Never the path itself: it is configured text and can hold a key.
    probe = "healthcheck path" if route.get("mode") == "serve" else "root path"
    endpoint = f"https://{route['hostname']}{path}"
    request_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; Sandbox hosting verification)",
    }
    request = urllib.request.Request(endpoint, method="GET", headers=request_headers)
    last_error = _wait_for_route_answer(
        opener, request, stop=stop,
        accepts=lambda code: 300 <= code < 400 or (
            basic_auth_enabled and route.get("mode") == "serve" and code == 401))
    if last_error:
        # Do not stringify an exception carrying a request object: some
        # urllib implementations include its headers in ``repr``.  The
        # public error is intentionally bounded and credential-free.
        detail = _edge_failure_detail(last_error)
        raise RuntimeError(
            f"edge verification failed for {route['hostname']}: {detail} ({probe})"
        )
    if basic_auth_credentials and route.get("mode") == "serve":
        username, password = basic_auth_credentials
        if not isinstance(username, str) or not isinstance(password, str):
            raise RuntimeError("Basic Auth verification credentials are unavailable")
        # The credential is obtained only through _secret_status() (the
        # registered personal secret broker) and exists in memory for this
        # request.  It is never part of a URL, subprocess argv, or log.
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        auth_request = urllib.request.Request(
            endpoint,
            method="GET",
            headers={**request_headers, "Authorization": f"Basic {encoded}"},
        )
        # The same wait as above: right after a new record, one edge address can
        # answer while the next one still returns 530.
        auth_error = _wait_for_route_answer(
            opener, auth_request, stop=stop, accepts=lambda code: False, settled_after=3)
        if auth_error:
            raise RuntimeError(
                f"authenticated edge verification failed for {route['hostname']}: "
                f"{_edge_failure_detail(auth_error)} ({probe})"
            )


def _header_values(headers, name: str) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if get_all is not None:
        return list(get_all(name) or [])
    value = headers.get(name)
    return [] if value is None else [value]


def _verify_private_answer(opener, hostname: str, path: str, *, gate: bool,
                           route_tag: str | None = None, basic_auth_enabled: bool = False,
                           basic_auth_credentials: tuple[str, str] | None = None,
                           stop: "threading.Event | None" = None) -> None:
    """Wait for ``hostname`` to answer ``path`` with 404 (from the gate when ``gate``).

    Any 2xx or 3xx answer means the application (or a redirect to it) is reachable
    where it must not be, so it never counts as reachable here. Each try asks a new
    URL (a random query) so no cache can answer for the route. The gate reserves
    ``_GATE_CHECK_PATH`` before any entry or upstream, so it answers it 404 itself.
    A gate behind the target's Basic Auth (a public target only: ``share.private``
    refuses Basic Auth) gets the credentials, or counts a tagged 401 without them.
    """
    headers = {"User-Agent": "Mozilla/5.0 (compatible; Sandbox hosting verification)",
               "Cache-Control": "no-cache"}
    if gate and basic_auth_credentials:
        username, password = basic_auth_credentials
        headers["Authorization"] = "Basic " + base64.b64encode(
            f"{username}:{password}".encode()).decode("ascii")
    last_error: BaseException | None = None
    for _ in range(30):
        request = urllib.request.Request(
            f"https://{hostname}{path}?sandbox-verify={secrets.token_hex(8)}",
            method="GET", headers=headers)
        try:
            with opener.open(request, timeout=15) as response:
                last_error = _EdgeAnswerMismatch(
                    f"HTTP {response.status} without a session; a private route must answer 404")
        except urllib.error.HTTPError as exc:
            tagged = route_tag is None or route_tag in _header_values(
                exc.headers, hosting.ROUTE_TAG_HEADER)
            from_gate = _header_values(exc.headers, _GATE_HEADER) == ["1"]
            if exc.code in (401, 404) and not tagged:
                last_error = _EdgeAnswerMismatch(
                    f"HTTP {exc.code} without this apply's route tag; an older route or a "
                    "cache answered")
            elif exc.code == 404 and (from_gate or not gate):
                return
            elif (exc.code == 401 and gate and basic_auth_enabled
                    and not basic_auth_credentials):
                return
            elif exc.code == 404:
                last_error = _EdgeAnswerMismatch("HTTP 404, but not from the gate")
            elif 300 <= exc.code < 400:
                last_error = _EdgeAnswerMismatch(
                    f"HTTP {exc.code} redirect; a private route must answer 404")
            else:
                last_error = exc
        except Exception as exc:  # Edge propagation is external and transient.
            last_error = exc
        _edge_retry_pause(stop)
    raise RuntimeError(
        f"edge verification failed for {hostname}: {_edge_failure_detail(last_error)}"
        f" ({'gate check path' if gate else 'root path'})")


def _privacy_verify_kwargs(validated: dict) -> dict:
    """The `_verify_edge` arguments that follow the manifest's gate and privacy."""
    from sandbox.hosting import login_service as login
    declaration = validated.get("login_service")
    gates = frozenset(login.gate_hostnames(declaration))
    kwargs: dict = {}
    if gates:
        kwargs["gate_hostnames"] = gates
    if login.is_private(declaration):
        kwargs["private_hostnames"] = frozenset(
            route["hostname"] for route in validated["routes"] if route["hostname"] not in gates)
    return kwargs


def _restore_edge_fail_closed(edge, name: str, previous: str | None, *, validated: dict,
                              new_edge_live: bool, log_path: str) -> str:
    """Roll the front door back without leaving a privacy-weaker pair live (spec 081).

    Compose has already recreated the containers from the new commit, and the
    rollback does not undo that. For a public manifest the previous route goes back,
    as before. For a ``share.private`` manifest the previous route could put the
    public name in front of that new runtime, so: a private route this apply already
    installed stays; otherwise the previous route goes back only when it is a route
    Sandbox rendered private, unmodified (``hosting.is_marked_private_route``), and
    anything else is removed. Returns ``restored``, ``kept_private`` or ``removed``.
    """
    from sandbox.hosting import login_service as login
    if not login.is_private(validated.get("login_service")):
        edge.restore(name, previous, log_path=log_path)
        return "restored"
    if new_edge_live:
        return "kept_private"
    if hosting.is_marked_private_route(previous):
        edge.restore(name, previous, log_path=log_path)
        return "restored"
    edge.restore(name, None, log_path=log_path)
    return "removed"


def _close_route_for_private_apply(edge, name: str, *, validated: dict, runtime: dict,
                                   before_change=lambda: None, log_path: str | None = None) -> dict | None:
    """Put a deny route in front of a ``share.private`` target before anything changes.

    Runs before the deployed checkout is updated: a public route left in place would
    put the public names in front of the changing application. The deny route (every
    name, gate included, answers 404) is installed with a forced validate and reload
    and, on nginx, proven loaded by its own marker; it owns the hostnames, so no
    default or catch-all server can answer for them. The current route is read
    strictly first (a failed read is not "no route"). ``before_change`` runs after that
    read, right before the deny route is installed, and may still refuse, with its own
    error. Returns ``baseline``, the route a failed apply may put back (the current
    route when it is a marked private route, otherwise the deny route), and the
    ``previous`` and ``deny`` routes. Returns None for a public manifest.
    Raises, before any change but the deny route, when the closure is not confirmed.
    """
    from sandbox.hosting import login_service as login
    if not login.is_private(validated.get("login_service")):
        return None
    unconfirmed = ("private_route_closure_failed: the deny route could not be confirmed before "
                   "the private apply; the deployment was not changed: ")
    try:
        current = edge.read_strict(name)
        deny = edge.deny_route(validated, runtime, name, current)
    except Exception as exc:
        raise hosting.HostingError(f"{unconfirmed}{exc}") from exc
    before_change()
    try:
        edge.reconcile(name, deny, log_path=log_path)
        installed = edge.read_strict(name)
    except Exception as exc:
        raise hosting.HostingError(f"{unconfirmed}{exc}") from exc
    if installed != deny:
        raise hosting.HostingError(
            "private_route_closure_failed: the front door route changed during closure; "
            "the deployment was not changed")
    return {"baseline": current if hosting.is_marked_private_route(current) else deny,
            "previous": current, "deny": deny}


def _reopen_route_before_reset(edge, name: str, closure: dict) -> bool:
    """Undo ``_close_route_for_private_apply`` while the deployed files are unchanged.

    The runtime behind the closed route is the one from before the apply, so a
    private route goes back, and a name that had no route has none again. A name
    that was public stays closed: its owner asked for a private site. Refuses when
    the installed route is no longer the deny route of this apply. Returns whether
    the front door is again exactly as before the apply.
    """
    if edge.read_strict(name) != closure["deny"]:
        raise hosting.HostingError("the front door route is no longer the one this apply installed")
    wanted = None if closure["previous"] is None else closure["baseline"]
    edge.restore(name, wanted, log_path=None)
    if edge.read_strict(name) != wanted:
        raise hosting.HostingError("the front door route is not the one that was put back")
    return wanted == closure["previous"]


def _undo_before_reset(entry: dict, attempt, edge, name: str, *, closure: dict | None,
                       reservation: str | None) -> tuple[bool, list[str]]:
    """Undo what an apply added on the server before it changed the deployed files.

    That is the closed route of a private target and the rollback reserve. Returns
    whether the site is as before the apply, and what could not be undone. The
    reserve is no part of the site: the next apply writes the same file again.
    """
    unchanged, failures = closure is None, []
    # The route goes first: the job may end before the second step.
    if closure is not None:
        step = "route restore"
        try:
            reopened = _reopen_route_before_reset(edge, name, closure)
            step = "route restore record"
            if reopened:
                attempt.checkpoint('source', 'edge_apply', state='removed')
            unchanged = reopened
        except Exception as cleanup_error:
            failures.append(f"{step}: {cleanup_error}")
    try:
        _release_host_apply_reservation(entry, reservation)
    except Exception as cleanup_error:
        failures.append(f"rollback-space cleanup: {cleanup_error}")
    return unchanged, failures


def _refuse_proxied_records_for_private(client, validated: dict, runtime: dict) -> None:
    """A private target's names must not be proxied by Cloudflare (spec 081).

    Checked before any effect, so a public, proxied deployment cannot become private
    while Cloudflare still caches its pages, and DNS rollback never puts proxying back.
    """
    from sandbox.hosting import login_service as login
    if not login.is_private(validated.get("login_service")):
        return
    names = {route["hostname"] for route in validated["routes"]}
    names.update(record["hostname"] for record in runtime.get("records") or [])
    coverage = validated.get("dns_coverage") or {}
    if coverage.get("mode") == "shared" and coverage.get("zone"):
        names.add(f"*.{coverage['zone']}")
    zones: dict[str, dict] = {}
    for hostname in sorted(names):
        lookup = hostname[2:] if hostname.startswith("*.") else hostname
        zone = zones.get(lookup) or _zone_for_hostname(client, lookup)
        zones[lookup] = zone
        for record in client.records(zone["id"], hostname):
            if record.get("proxied"):
                raise hosting.HostingError(
                    f"private_proxied_record: {hostname} is proxied by Cloudflare, which can keep "
                    "serving cached pages; make it DNS-only and purge the Cloudflare cache "
                    "before applying share.private")


def _refuse_proxied_now(validated: dict, hostname: str, records: list[dict]) -> None:
    """Re-check just before a DNS change, so rollback never restores a proxied record."""
    from sandbox.hosting import login_service as login
    if login.is_private(validated.get("login_service")) and any(
            record.get("proxied") for record in records):
        raise hosting.HostingError(
            f"private_proxied_record: {hostname} became proxied by Cloudflare during the apply")


def _route_serves_https(text: str | None) -> bool:
    """An nginx route with a TLS listener (Caddy routes serve HTTPS implicitly)."""
    if not text:
        return False
    if "server {" not in text:
        return True  # Caddy: site addresses serve HTTPS themselves.
    return re.search(r"^\s*listen\s+\S*443\b[^;]*\bssl\b", text, re.M) is not None


def _route_tag(validated: dict) -> str | None:
    """A fresh tag for this apply's front-door route when the target has a gate."""
    from sandbox.hosting import login_service as login
    return secrets.token_hex(16) if login.gate_hostnames(validated.get("login_service")) else None


def _validate_apply_source(validated: dict) -> str:
    """Reject an ineligible deployment entirely on the local machine."""
    stack = validated.get("stack")
    if stack:
        # `sb host stack up` checks the controller-resolved commit out detached;
        # the branch it was resolved from is recorded in the rendered manifest.
        # The source must still be exactly that commit, attached or not.
        if _resolve_host_source_commit(validated["project_root"]) != stack["commit"]:
            raise hosting.HostingRefusal(
                "stack_source_mismatch",
                "the stack source checkout is not at the rendered stack commit")
        branch = stack.get("ref_branch") or ""
    else:
        # Inside a retained server-CLI job the staged copy is detached; the
        # controller-bound branch for this exact commit stands in for Git.
        from sandbox.hosting.server_cli_dispatch import resolve_source_branch, SourceBranchBindingError
        try:
            branch = resolve_source_branch(validated["project_root"])
        except SourceBranchBindingError as exc:
            raise hosting.HostingRefusal(
                exc.code, "the bound deploy branch does not match this server job") from None
    policy = validated["deploy"]
    if not branch_allowed(branch, policy["allowed_branches"]):
        allowed = ", ".join(policy["allowed_branches"])
        shown = branch or "(detached commit)"
        raise hosting.HostingError(
            f"branch '{shown}' is not allowed for {validated['environment']} "
            f"(allowed: {allowed})"
        )
    if policy["require_clean"]:
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=validated["project_root"],
            env=remote.git_environment(), capture_output=True, text=True, check=False,
        )
        if status.returncode != 0:
            raise RuntimeError("could not inspect the deployment working tree")
        if status.stdout.strip():
            raise hosting.HostingError(
                f"{validated['environment']} requires a clean working tree"
                f"{remote.changed_files_text(status.stdout)}; an apply "
                "deploys the commit only, so commit these files, move them out of the checkout or "
                "add them to .gitignore"
            )
    return branch


def _resolve_host_source_commit(project_root: str) -> str:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=project_root,
        env=remote.git_environment(), capture_output=True, text=True, check=False,
    )
    commit = (head.stdout or "").strip().lower()
    if head.returncode != 0 or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise RuntimeError("could not resolve the hosting source commit")
    return commit



class _HostSourceArtifactError(hosting.HostingError):
    def __init__(self, code: str):
        if code not in {'source_artifact_unavailable', 'source_artifact_invalid',
                        'source_artifact_mismatch'}:
            raise ValueError('invalid source artifact refusal code')
        self.code = code
        super().__init__(code)


def _host_source_git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ['git', '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
         '-C', str(root), *arguments], env=remote.git_environment(overrides={
            'GIT_NO_LAZY_FETCH': '1', 'GIT_OPTIONAL_LOCKS': '0',
            'GIT_NO_REPLACE_OBJECTS': '1'}),
        capture_output=True, text=True, check=False, timeout=15)
    value = result.stdout or ''
    if result.returncode != 0 or len(value.encode('utf-8')) > 4096:
        raise _HostSourceArtifactError('source_artifact_unavailable')
    return value.strip()


def _host_source_artifact_matches(validated: dict, commit: str, artifact: dict) -> bool:
    from sandbox.hosting.recovery.models import validate_source_artifact
    try:
        artifact = validate_source_artifact(artifact, commit)
        selected = Path(validated.get('source_root') or validated['project_root']).resolve()
        if selected != Path(validated['project_root']).resolve():
            return False
        checkout = Path(_host_source_git(selected, 'rev-parse', '--show-toplevel')).resolve()
        prefix = selected.relative_to(checkout).as_posix()
        if prefix != artifact['root_relative'] or _host_source_git(selected, 'rev-parse', 'HEAD') != commit:
            return False
        if _host_source_git(checkout, 'cat-file', '-t', artifact['revision']) != 'commit':
            return False
        selected_tree = commit + ('^{tree}' if prefix == '.' else ':' + prefix)
        if _host_source_git(checkout, 'cat-file', '-t', selected_tree) != 'tree':
            return False
        return (_host_source_git(checkout, 'rev-parse', selected_tree)
                == _host_source_git(checkout, 'rev-parse', artifact['revision'] + '^{tree}'))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return False


def _prepare_host_source_artifact(validated: dict, commit: str) -> tuple[dict, Path]:
    from sandbox.hosting.recovery.models import validate_source_artifact
    selected = Path(validated.get('source_root') or validated['project_root']).resolve()
    checkout = Path(_host_source_git(selected, 'rev-parse', '--show-toplevel')).resolve()
    try:
        prefix = selected.relative_to(checkout).as_posix()
    except ValueError:
        raise _HostSourceArtifactError('source_artifact_invalid') from None
    revision = commit
    if prefix != '.':
        revision, split_checkout = remote._source_tree_commit(selected, selected, commit)
        if Path(split_checkout).resolve() != checkout:
            raise _HostSourceArtifactError('source_artifact_mismatch')
    artifact = validate_source_artifact({
        'schema_version': 1, 'kind': 'git_commit' if prefix == '.' else 'git_subtree',
        'root_relative': prefix, 'revision': revision}, commit)
    if not _host_source_artifact_matches(validated, commit, artifact):
        raise _HostSourceArtifactError('source_artifact_mismatch')
    # Revalidate the original retained child and clean submitted HEAD after the
    # local subtree object preparation. This does not grant a different job.
    _durable_host_context(validated['project_root'])
    return artifact, checkout

@contextmanager
def _hold_controller_awake():
    """Keep a macOS controller from idle or system sleep during one apply.

    A deploy controller frozen by sleep after the remote phases have finished
    leaves the runtime and the deploy record out of sync. ``caffeinate -w``
    also exits on its own if this process dies. Lid-close sleep on battery
    cannot be prevented; the post-Compose poll handles that case. Elsewhere,
    or when caffeinate is unavailable, this is a no-op.
    """
    holder = None
    if os.uname().sysname == "Darwin":
        try:
            holder = subprocess.Popen(
                ["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError:
            holder = None
    try:
        yield
    finally:
        if holder is not None:
            holder.terminate()
            try:
                holder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=5)


def _verify_remote_local_image_model(validated: dict, entry: dict, receipt: dict,
                                     source_dir: str, runtime: dict, *,
                                     manifest_binding_verified: bool = False,
                                     published_images: dict | None = None) -> None:
    """Prove the references Compose will use under the actual remote apply inputs."""
    from sandbox.hosting import local_images

    # Stage both candidate inputs for the lifetime of this probe. Compose
    # publishes the live inputs only after the network allocator accepts them.
    compose_args = ["-p", hosting.compose_project_name(validated)]
    for file_name in validated["compose"]["files"]:
        compose_args.extend(["-f", str(Path(source_dir) / file_name)])
    config_command = (
        'docker compose --env-file "$SANDBOX_HOST_ENV_FILE" '
        f'{shlex.join(compose_args)} -f "${{SANDBOX_HOST_ENV_FILE%/*}}/compose.override.yml" '
        "--profile '*' config --format json"
    )
    refs = sorted({ref for artifact in receipt["artifacts"].values()
                   for ref in artifact["refs"]} | set(local_images.pinned_refs(receipt)))
    command = local_images.probe_argv(
        config_command=config_command,
        services=local_images.declared_services(validated), refs=refs)
    stage = (
        "import json, os, pathlib, sys; "
        "inputs = json.load(sys.stdin); "
        "env = pathlib.Path(os.environ['SANDBOX_HOST_ENV_FILE']); "
        "env.write_bytes(inputs['environment'].encode()); "
        "env.with_name('compose.override.yml').write_bytes(inputs['override'].encode())"
    )
    observation = local_images.parse_probe_output(
        _remote_checked(
            entry,
            'set -eu; umask 077; '
            'probe_dir=$(mktemp -d "${TMPDIR:-/tmp}/sandbox-host-image-probe.XXXXXXXXXX"); '
            """trap 'rm -rf -- "$probe_dir"' EXIT; trap 'exit 1' HUP INT TERM; """
            'export SANDBOX_HOST_ENV_FILE="$probe_dir/environment.env"; '
            f"{shlex.join(['python3', '-c', stage])}; {shlex.join(command)}",
            timeout=120,
            input_data=json.dumps({
                "environment": runtime["environment"], "override": runtime["compose_override"],
            }),
        ))
    # The generated override can change build fields, so compare the actual
    # service references here; the source build definitions were checked above.
    mismatches = []
    if observation.get("config_error"):
        mismatches.append({"code": "remote_compose_config_unavailable"})
    for name, service in receipt["services"].items():
        item = (observation.get("services") or {}).get(name) or {}
        if item.get("present") is not True or item.get("image") != service["image"] \
                or item.get("pull_policy") == "build":
            mismatches.append({"code": "remote_compose_image_mismatch", "service": name})
    image_mismatches, verified = local_images.compare_images(
        receipt, observation, manifest_binding_verified=manifest_binding_verified)
    mismatches.extend(image_mismatches)
    if not image_mismatches and published_images is not None:
        for ref, item in sorted(verified.items()):
            if (published_images.get(ref) or {}).get("id") != item.get("id"):
                mismatches.append({"code": "remote_receipt_image_id_mismatch", "ref": ref})
    if mismatches:
        raise hosting.HostingError(
            "local image receipt remote Compose verification refused: "
            + local_images.mismatch_summary(mismatches))


def _verify_receipt_bound_local_images(validated: dict, entry: dict,
                                       remote_name: str, receipt_digest: str,
                                       source_commit: str, published_revision: str,
                                       machine_identity: str,
                                       secret_values: dict[str, str], *,
                                       source_dir: str, runtime: dict) -> dict:
    """Re-prove remote local-image evidence before the first Compose effect."""
    from sandbox.delivery.context import registered_host_digest
    from sandbox.hosting import local_images
    from sandbox.transports import remote_local_images

    if validated["compose"].get("build", True) is not False:
        raise hosting.HostingError(
            "--local-images requires compose.build: false; remote build fallback is forbidden")
    if validated.get("hostingImages") is not None:
        raise hosting.HostingError(
            "--local-images cannot satisfy the declared hostingImages authority")
    document = remote_local_images.read_receipt(remote_name, receipt_digest, entry=entry)
    receipt = document["local_receipt"]
    local_images.require_receipt_target(
        validated, receipt, hosting.compose_project_name(validated))
    if receipt["commit"] != source_commit:
        raise hosting.HostingError("local image receipt source revision does not match apply")
    if receipt["source_revision"] != published_revision:
        raise hosting.HostingError("local image receipt published revision does not match apply")
    with tempfile.TemporaryDirectory(prefix="sandbox-local-images-verify-") as temporary:
        env_path = Path(temporary) / "environment.env"
        env_path.write_text(hosting.render_env_file(
            validated, secret_values, pushed_commit_sha=published_revision))
        env_path.chmod(0o600)
        compose = ["docker", "compose", "--env-file", str(env_path),
                   "-p", hosting.compose_project_name(validated)]
        for file_name in validated["compose"]["files"]:
            compose.extend(["-f", str(Path(validated["source_root"]) / file_name)])
        child_env = local_images.local_environment({
            "DOCKER_DEFAULT_PLATFORM": local_images.DEFAULT_PLATFORM,
            "SANDBOX_HOST_ENV_FILE": str(env_path),
        })
        for destination, source in {
                **validated["secrets"]["required"],
                **validated["secrets"]["generated"]}.items():
            if source in secret_values:
                child_env[destination] = secret_values[source]
        derived = validated.get("deploy", {}).get("derived_environment", {})
        if derived:
            resolved = hosting.resolve_environment(validated, secret_values, published_revision)
            child_env.update({key: resolved[key] for key in derived})
        model = local_images.observe_local_model(
            config_command=shlex.join(
                [*compose, "--profile", "*", "config", "--format", "json"]),
            services=local_images.declared_services(validated),
            roots={"SOURCE": validated["source_root"], "RUNTIME": temporary},
            environment=child_env,
            symbolic_secrets=validated["secrets"]["required"].keys()
            | validated["secrets"]["generated"].keys())
    model_mismatches = local_images.compare_compose_model(receipt, model)
    if model_mismatches:
        raise hosting.HostingError(
            "local image receipt Compose model changed: "
            + local_images.mismatch_summary(model_mismatches))
    home = remote.resolve_sandbox_home(entry)
    if document.get("machine_identity") != machine_identity:
        raise hosting.HostingError("local image receipt target identity does not match apply")
    if not is_owner_target(entry) and document.get("registered_host_digest") != registered_host_digest(
            entry, remote_name, home):
        raise hosting.HostingError("local image receipt target identity does not match apply")
    observation = remote_local_images.observe(
        remote_name, receipt, remote_receipt_digest=receipt_digest, timeout=120, entry=entry)
    if document.get("daemon_identity") != _remote_checked(
            entry, "docker info --format '{{.ID}}'", timeout=30).strip():
        raise hosting.HostingError("local image receipt Docker daemon identity changed")
    mismatches = [*local_images.compare_engine(receipt, observation),
                  *local_images.compare_remote_receipt(receipt, observation)]
    manifest_binding_verified = (
        receipt.get("schema") == local_images.RECEIPT_SCHEMA_V2
        and not any(m["code"].startswith("remote_receipt_") for m in mismatches)
    )
    image_mismatches, verified = local_images.compare_images(
        receipt, observation, manifest_binding_verified=manifest_binding_verified)
    mismatches.extend(image_mismatches)
    published_images = (
        document.get("images")
        if receipt.get("schema") == local_images.RECEIPT_SCHEMA_V2
        else None
    )
    if not image_mismatches and published_images is not None:
        for ref, item in sorted(verified.items()):
            if (published_images.get(ref) or {}).get("id") != item.get("id"):
                mismatches.append({"code": "remote_receipt_image_id_mismatch", "ref": ref})
    if mismatches:
        raise hosting.HostingError(
            "local image receipt verification refused: "
            + local_images.mismatch_summary(mismatches))
    _verify_remote_local_image_model(
        validated, entry, receipt, source_dir, runtime,
        manifest_binding_verified=manifest_binding_verified,
        published_images=published_images)
    delivered_images = {
        ref: item["id"]
        for ref, item in sorted(verified.items())
        if item.get("artifact") is not None and isinstance(item.get("id"), str)
    }
    return {"remote_receipt_digest": receipt_digest,
            "local_receipt_digest": receipt["receipt_digest"],
            "delivered_images": delivered_images}


@contextmanager
def _local_image_apply_lease(validated: dict, remote_name: str,
                             receipt_digest: str | None, *,
                             entry: dict | None = None):
    """Serialize receipt verification/runtime convergence with image transfer."""
    if receipt_digest is None:
        yield None
        return
    from sandbox.transports.remote_local_images import target_image_lease
    with target_image_lease(
            remote_name, validated["project"], validated["environment"],
            receipt_digest, entry=entry) as lease:
        yield lease


def _controller_lease_owner() -> str:
    from sandbox.hosting import target_lease
    return target_lease.controller_owner(RUNTIME_DIR)


def _acquire_host_apply_lease(entry: dict, validated: dict) -> dict | None:
    """Spec 081 rollout: the remote target lease (sandbox/hosting/target_lease.py)."""
    from sandbox.hosting import target_lease
    if not entry or not (is_owner_target(entry) or entry.get("ssh") or remote.control_ready(entry)):
        return None
    path = target_lease.lease_path(remote.resolve_sandbox_home(entry),
                                   validated["project"], validated["environment"])
    run = lambda command: remote.ssh_run(entry, command, timeout=60)  # noqa: E731
    try:
        if is_owner_target(entry):
            from sandbox.application.server_cli_apply_lease import acquire_owner_lease
            return acquire_owner_lease(entry, path, validated["project"], validated["environment"], run)
        return target_lease.acquire(run, path, _controller_lease_owner())
    except target_lease.LeaseHeld as exc:
        raise hosting.HostingError(f"host_apply_lease_held: {exc}; see docs/remote-hosting.md") from None
    except target_lease.LeaseUnavailable as exc:
        raise hosting.HostingError(f"host_apply_lease_unavailable: {exc}") from None


def _release_host_apply_lease(entry: dict, lease: dict | None) -> None:
    from sandbox.hosting import target_lease
    run = lambda command: remote.ssh_run(entry, command, timeout=60)  # noqa: E731
    if lease is not None and lease.get("job_id"):
        from sandbox.application.server_cli_apply_lease import release_owner_lease
        release_owner_lease(lease, run)
        return
    target_lease.release(run, lease)


def _apply_host(validated: dict, entry: dict, remote_name: str, runtime: dict, *args, **kwargs) -> dict:
    hosting.require_site_baseline_runtime(validated)
    from sandbox.hosting.apply_output import owner_apply_output_scope
    provider_bound = bool((validated.get("secrets") or {}).get("provider_profiles"))
    with owner_apply_output_scope(entry, provider_bound=provider_bound):
        lease = _acquire_host_apply_lease(entry, validated)
        try:
            return _apply_host_unleased(validated, entry, remote_name, runtime, *args, **kwargs)
        finally:
            from sandbox.hosting.server_cli_target import owner_effect_unknown
            if not owner_effect_unknown(entry):
                _release_host_apply_lease(entry, lease)


# Of a job's time, for a private target: what stays to put its closed route back, the
# limits of one step between the closure and the push (the longer one: two reads of the
# free space, then the reservation), and the limits of the closure itself (nginx:
# staging, transaction and read; Caddy takes less).
_ROUTE_RESTORE_SECONDS = 60
_ROUTE_STEP_SECONDS = 100
_ROUTE_CLOSURE_SECONDS = 270


def _apply_host_unleased(validated: dict, entry: dict, remote_name: str, runtime: dict,
                state: dict, allow_zone_ssl_change: bool, branch: str,
                progress=None, recovery_repository=None,
                purge_edge_cache: bool = False, delivery_holder=None,
                local_images_digest: str | None = None,
                active_image_lease=None,
                allow_record_overwrite: bool = False,
                before_effects=None, summary_recorder=None, provider_values=None) -> dict:
    # Validate genuine retained child/source evidence before secret publication or effects.
    from sandbox.delivery.context import require_delivery_capabilities
    require_delivery_capabilities(['delivery_outcomes_v1',
        'ordinary_recovery_admission_v1', 'ordinary_source_artifact_v1'])
    from sandbox.hosting import login_service
    from sandbox.hosting.server_cli_target import owner_effect_unknown, require_push_time
    # A private target's route closes before the push, and may have to be opened again. So
    # the closure, and each step after it, starts only with time for itself and for that.
    private = login_service.is_private(validated.get("login_service"))
    keep_seconds = _ROUTE_RESTORE_SECONDS if private else 0
    closure_seconds = keep_seconds + _ROUTE_CLOSURE_SECONDS if private else 0
    require_push_time(entry, closure_seconds)
    from sandbox.hosting.phase_timing import PhaseClock
    # Phase names are fixed identifiers, so the unredacted progress is safe here.
    clock = PhaseClock(progress)
    if local_images_digest is not None:
        if active_image_lease is None:
            raise hosting.HostingError("local image engine lock is unavailable")
        active_image_lease.require()
    durable_context = _durable_host_context(validated["project_root"])
    machine_identity = _authenticated_machine_identity(remote_name)
    if recovery_repository is None:
        raise hosting.HostingError("recovery_receipt_unavailable")
    durable_save = (recovery_repository._write if recovery_repository is not None
                    else hosting.save_host_state)
    broker_guard = (personal_secrets.hosting_binding_broker_lock()
                    if recovery_repository is not None else nullcontext())
    with broker_guard:
        clock.lap("secrets")
        secret_values, missing = (_secret_status(validated, provider_values=provider_values)
                                  if provider_values is not None else _secret_status(validated))
        if missing:
            raise hosting.HostingError("missing hosting secrets: " + ", ".join(missing))
        from sandbox.hosting.apply_output import bind_owner_apply_output
        bind_owner_apply_output(entry, secret_values.values())
        if recovery_repository is not None:
            try:
                binding_key, key_version = personal_secrets.hosting_binding_key(
                    create=False)
                publish_binding_key = False
            except ValueError:
                binding_key, key_version = personal_secrets.prepare_hosting_binding_key()
                publish_binding_key = True
        else:
            # Internal unit seams never authorize recovery or touch broker state.
            binding_key, key_version = b"\0" * 32, "test-unavailable"
            publish_binding_key = False
        clock.lap("source_artifact")
        base_commit = _resolve_host_source_commit(validated["project_root"])
        source_artifact, source_checkout = _prepare_host_source_artifact(validated, base_commit)
        published_commit = source_artifact['revision']
        diff, untracked = remote.capture_uncommitted(validated["project_root"])
        require_clean = validated["deploy"]["require_clean"]
        if require_clean and (diff or untracked):
            raise hosting.HostingError(
                f"{validated['environment']} working tree changed before source staging"
                f"{remote.changed_files_text(diff_text=diff, untracked=untracked)}")
        source_snapshot = remote.snapshot_dirty_overlay(
            validated["project_root"], diff, untracked,
            max_files=_HOST_SOURCE_SNAPSHOT_MAX_FILES,
            max_bytes=_HOST_SOURCE_SNAPSHOT_MAX_BYTES)
        source_state_identity = source_snapshot["identity"]
        source_state_clean = not bool(diff or untracked)
        clock.lap("admission")
        home = remote.resolve_sandbox_home(entry)
        runtime["environment"] = hosting.render_env_file(
            validated, secret_values, pushed_commit_sha=published_commit)
        key = runtime["key"]
        _assert_no_active_host_operation(state, key)
        config_digest = _host_config_digest(
            validated, runtime, binding_key=binding_key)
        context = _durable_host_context(validated['project_root'])
        attempt = HostingAttempt(validated, remote_name, entry, kind='hosted_apply',
            request_id=context['request_id'], job_id=context['job_id'],
            application={'source_identity': context['source_identity'], 'commit': base_commit,
                         'dirty_digest': None, 'artifact_digest': local_images_digest,
                         'config_digest': config_digest,
                         'plan_digest': None, 'proof_digest': None,
                         'dirty_policy': 'clean_required',
                         'source_artifact': source_artifact},
            configuration_digest=config_digest, machine_identity=machine_identity,
            registered_host_digest=_registered_host_identity(entry, remote_name, home),
            requirements=[{'kind': name, 'applicability': 'required', 'source': 'hosting_owner'}
                          for name in ('workload', 'runtime_identity', 'runtime_health', 'initializer', 'edge_proof')])
        if delivery_holder is not None:
            delivery_holder['attempt'] = attempt
            delivery_holder['previous_operation'] = (state['hosts'].get(key) or {}).get('hosting_operation')
        attempt.require_previous_snapshot((state['hosts'].get(key) or {}).get('hosting_operation'))
        operation = _accept_hosting_operation(
            state, key, validated=validated, entry=entry, remote_name=remote_name,
            home=home, source_state_identity=source_state_identity,
            source_clean=source_state_clean, source_commit=base_commit,
            source_branch=branch, config_digest=config_digest,
            secret_values=secret_values, save_state=durable_save,
            binding_key=binding_key, key_version=key_version,
            machine_identity=machine_identity,
            edge_intent=_desired_edge_intent(validated, entry),
            broker_locked=True, publish_binding_key=publish_binding_key,
            source_artifact=source_artifact,
            local_images_digest=local_images_digest,
            port_allocation=runtime.get("port_allocation"))
        if operation is None:
            raise hosting.HostingError("recovery_receipt_unavailable")
        try:
            committed = recovery_repository.read_committed_admission(
                key, operation["digest"], operation["request_id"])
            if delivery_holder is not None:
                delivery_holder['admission_committed'] = True
            attempt.reserve(committed)
        except RetainedDelivery:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            # Retain original authority after an ambiguous commit. Never clear or retry it.
            raise hosting.HostingError("recovery_receipt_unavailable") from exc
    from sandbox.hosting import login_service as _bg_login
    if (_bg_login.is_private(validated.get("login_service"))
            and validated["deploy"]["blue_green_plan"]["strategy"] == "blue-green"):
        raise hosting.HostingError(
            "blue_green_ineligible: a private target closes its route first; "
            "use deploy.strategy auto or in-place")
    # Again after the admission.
    require_push_time(entry, closure_seconds)
    if before_effects is not None:
        before_effects()
    clock.lap("edge_preflight")
    client = cloudflare.Client()
    caddy_name = f"sandbox-host-{validated['project']}-{validated['environment']}"
    edge = _host_edge(entry)
    edge.preflight(validated, caddy_name)
    if hosting.wildcard_zone(validated):
        _wildcard_preflight(entry, validated, state["hosts"].get(runtime["key"]), client)
    # Spec 081: before any source reaches the remote, a private target's names are
    # DNS-only and answer 404 behind a confirmed deny route.
    _refuse_proxied_records_for_private(client, validated, runtime)
    def before_closure():
        # The checks above and the read of the route can take long. Without enough time
        # left, the route would close and nothing could open it again before the job ends.
        require_push_time(entry, closure_seconds)
        # The closure changes the front door: record that before it runs.
        attempt.checkpoint('source', 'edge_apply')
    private_closure = _close_route_for_private_apply(
        edge, caddy_name, validated=validated, runtime=runtime, before_change=before_closure)
    # The route a failed apply puts back, read (and verified byte for byte) before
    # any source, space or state effect, so a refused read changes nothing.
    previous_caddy = (private_closure["baseline"] if private_closure is not None
                      else edge.read_previous(caddy_name))
    clock.lap("source_push")
    reservation = None
    checkpointed = False

    def before_step():
        if private_closure is not None:
            require_push_time(entry, keep_seconds + _ROUTE_STEP_SECONDS)

    def undo():
        return _undo_before_reset(entry, attempt, edge, caddy_name, closure=private_closure,
                                  reservation=reservation)
    # Decision 0032: nothing in this block changes the deployed files. The upload adds
    # Git objects and one ref to the source repository, also when it lands late.
    try:
        attempt.checkpoint('source', 'source_publish')
        checkpointed = True
        before_step()
        reservation = _prepare_host_apply(entry, home, validated)
        before_step()
        # Publish only after the rollback reservation is visible to guarded source cleanup.
        target = _ensure_host_source(entry, home, validated["project"])
        if source_artifact['kind'] == 'git_subtree':
            sha = push_host_commits(entry, source_checkout, target, branch,
                source_ref=published_commit, resolved_sha=published_commit, keep_seconds=keep_seconds)
        else:
            # A stack publishes to the immutable sandbox-source-<sha> ref, so a
            # force-pushed PR branch never reads as a diverged deploy branch.
            stack_source = bool(validated.get("stack"))
            sha = push_host_commits(entry, validated['project_root'], target,
                None if stack_source else branch,
                resolved_sha=published_commit, source_root=None, allow_detached=stack_source,
                keep_seconds=keep_seconds)
        if sha != published_commit:
            raise _HostSourceArtifactError('source_artifact_mismatch')
    except Exception as exc:
        if owner_effect_unknown(entry):
            raise  # a child of this apply may still run, and the lease stays with it
        unchanged, failures = undo()
        if not isinstance(exc, _HOST_APPLY_FAILURES):
            # A defect, not a named failure: it stays itself, so the record stays open.
            if failures and exc.__cause__ is None:
                exc.__cause__ = hosting.HostingError("; ".join(failures))
            raise
        # The undo can lose a reply of its own child too.
        if (unchanged and checkpointed and delivery_holder is not None
                and not owner_effect_unknown(entry)):
            delivery_holder["site_unchanged"] = True
            if isinstance(exc, remote.RemotePushTimeout) and _failed_before_reset(delivery_holder):
                exc = exc.without_inspection()
        if failures:
            failed = hosting.HostingError(f"{exc}; " + "; ".join(failures))
            for name in ("code", "detail"):
                if getattr(exc, name, None) is not None:
                    setattr(failed, name, getattr(exc, name))
            raise failed from exc
        raise exc
    previous_entry = dict(state["hosts"].get(key) or {})
    legacy_clean = "sha256:" + hashlib.sha256(
        b"sandbox-dirty-overlay-v1\0"
    ).hexdigest()
    if (previous_entry.get("source_state_clean") is not True
            and previous_entry.get("source_state_identity") == legacy_clean
            and previous_entry.get("source_state_identity_version") is None
            and source_state_clean):
        # v1's empty-overlay digest is explicit historical clean proof.
        previous_entry["source_state_identity"] = source_state_identity
        previous_entry["source_state_clean"] = True
        previous_entry["source_state_identity_version"] = _SOURCE_STATE_IDENTITY_VERSION
    if _source_replay_must_refuse(
            previous_entry, sha, config_digest,
            source_state_identity, source_state_clean):
        refusal_reason = _source_replay_refusal_reason(
            previous_entry, sha, config_digest,
            source_state_identity, source_state_clean,
        )
        # The record stays open: only its retirement clears the unproven revision.
        _unchanged, failures = undo()
        if failures:
            raise hosting.HostingError(
                "source receipt is not safe to replay; " + "; ".join(failures))
        raise RuntimeError(
            f"{refusal_reason}: source identity cannot be safely replayed at the same "
            "revision/config; "
            "refusing before target reset, observation, Compose, or initializer mutation"
        )
    clock.lap("source_reset")
    remote.update_target_to(
        entry, target, sha,
        project_root=None if require_clean else validated["project_root"],
        diff_text=diff, untracked=untracked,
        overlay_snapshot=source_snapshot,
    )
    attempt.checkpoint('source', 'source_publish', state='configured')
    if summary_recorder is not None:
        # Spec 076: the panel on the remote reads this; best-effort, never fails the apply.
        summary_recorder.started(home, sha, (durable_context or {}).get("request_id"))
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    apply_log = f"{runtime_dir}/apply.log"
    state["hosts"][key] = {
        **previous_entry,
        "requested_revision": sha,
        "staged_revision": sha,
        "retired_unproven_runtime": None,
        "source_state_identity": source_state_identity,
        "source_state_clean": source_state_clean,
        "source_state_identity_version": _SOURCE_STATE_IDENTITY_VERSION,
        "config_digest": config_digest,
        "hostnames": sorted(route["hostname"] for route in validated["routes"]),
        "runtime": {"state": "pending"},
        "edge": {"state": "pending"},
    }
    # Recorded before any effect: host destroy reads it and never touches these
    # names' DNS records, even after a failed apply.
    external_dns = hosting.external_dns_hostnames(validated)
    if external_dns:
        state["hosts"][key]["dns_external"] = external_dns
    else:
        state["hosts"][key].pop("dns_external", None)
    durable_save(state)
    stream_progress = None
    if progress is not None:
        def stream_progress(message: str) -> None:
            progress(_without_values(str(message), secret_values.values()))
    changes: list[dict] = []
    left_over: dict[tuple, tuple] = {}
    share_links_dropped: dict = {}
    ssl_previous: dict[str, str | None] = {}
    ssl_zone_names: dict[str, str | None] = {}
    edge_cache_receipt = None
    # Set once this apply's own route is live, so a private rollback can keep it.
    edge_live = {"new": False}
    side_load = (_SideLoad(entry, validated, runtime, edge=edge, caddy_name=caddy_name,
                           previous_route=previous_caddy, previous_entry=previous_entry,
                           runtime_dir=runtime_dir, remote_home=home)
                 if private_closure is None else None)

    def rollback() -> None:
        nonlocal reservation
        from sandbox.hosting.server_cli_target import owner_effect_unknown
        if owner_effect_unknown(entry):
            # A timed-out child may still be mutating. Retain authority and
            # avoid racing it with provider or runtime rollback effects.
            from sandbox.application.server_cli import ServerCLIEffectUnknown
            raise ServerCLIEffectUnknown("owner apply completion is unknown; rollback withheld")
        failures: list[str] = []
        try:
            _release_host_apply_reservation(entry, reservation)
            reservation = None
        except Exception as exc:
            failures.append(f"rollback-space cleanup: {exc}")
        for change in reversed(changes):
            try:
                client.restore_record(change["zone_id"], change["previous"], change["created_id"])
            except Exception as exc:
                failures.append(f"DNS restore for {change['zone_id']}: {exc}")
        failures.extend(_restore_zone_ssl_modes(
            client, recovery_repository, key, ssl_previous, ssl_zone_names, stream_progress))
        # A serving side is the healthy new revision: keep the route on it.
        baseline = (side_load.route if side_load is not None and side_load.serving
                    else previous_caddy)
        try:
            outcome = _restore_edge_fail_closed(
                edge, caddy_name, baseline, validated=validated,
                new_edge_live=edge_live["new"], log_path=apply_log)
            if outcome != "restored" and stream_progress is not None:
                stream_progress(f"rollback kept the target private: front door route {outcome}")
        except Exception as exc:
            failures.append(f"{'Caddy' if edge.mode == 'caddy' else 'nginx'} restore: {exc}")
        if failures:
            raise hosting.HostingError("; ".join(failures))

    def apply() -> None:
        nonlocal reservation, edge_cache_receipt
        if stream_progress is not None:
            stream_progress(f"source reset to {sha}")
            stream_progress(f"apply log: {apply_log}")
        classified = None
        evidence_error = None
        recorded_before = previous_entry.get("recorded_revision") or previous_entry.get("commit")
        staged_before = previous_entry.get("staged_revision")
        previous_runtime_state = (previous_entry.get("runtime") or {}).get("state")
        previous_source_clean = previous_entry.get("source_state_clean") is True
        same_source_state = (
            previous_entry.get("source_state_identity") == source_state_identity
        )
        may_replay = (
            previous_entry.get("config_digest") == config_digest
            and same_source_state
            and previous_source_clean
            and (
                (recorded_before == sha
                 and previous_entry.get("observed_runtime_revision") == sha)
                or (staged_before == sha
                    and previous_runtime_state in {"pending", "unverified", "ready"}
                    and previous_source_clean)
            )
        )
        exact_runtime_proven = False
        clock.lap("runtime_evidence")
        if may_replay:
            try:
                observation = _observe_host_runtime(
                    validated, entry, target, runtime_dir,
                )
                classified = _classify_host_observation(validated, observation, sha)
                exact_runtime_proven = (
                    classified.get("complete") is True
                    and classified["topology"]["state"] == "ready"
                    and classified["health"]["state"] == "ready"
                    and classified.get("observed_runtime_revision") == sha
                    and _source_revision_evidence_ready(validated, classified, sha)
                )
            except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
                evidence_error = exc
        decision = _runtime_apply_decision(
            previous=previous_entry,
            requested_revision=sha,
            config_digest=config_digest,
            source_state_identity=source_state_identity,
            source_state_clean=source_state_clean,
            exact_runtime_proven=exact_runtime_proven,
        )
        if decision == "refuse":
            unproven_checks = ([] if evidence_error is not None else
                               _unproven_runtime_checks(classified, sha, previous_entry))
            if classified is not None:
                _persist_runtime_observation(
                    state, key, classified, runtime_state="unverified",
                    save_state=durable_save, unproven_checks=unproven_checks,
                )
            reason = _runtime_apply_refusal_reason(
                previous=previous_entry,
                requested_revision=sha,
                config_digest=config_digest,
                source_state_identity=source_state_identity,
                source_state_clean=source_state_clean,
                exact_runtime_proven=exact_runtime_proven,
            )
            if unproven_checks:
                reason["unproven_checks"] = unproven_checks
            if evidence_error is not None:
                # The observation attempt is often the real story. Keep it, but
                # redacted: it can carry a remote command line.
                reason["evidence_error"] = remote.redact_text(
                    str(evidence_error))[:500]
            raise HostRuntimeApplyRefused(reason)
        local_image_evidence = None
        local_images_delivered = None
        if local_images_digest is not None:
            local_image_evidence = _verify_receipt_bound_local_images(
                validated, entry, remote_name, local_images_digest,
                base_commit, sha, machine_identity, secret_values,
                source_dir=target, runtime=runtime)
            local_images_delivered = local_image_evidence.get("delivered_images") or None
            state["hosts"][key]["local_images"] = {
                field: local_image_evidence[field]
                for field in ("remote_receipt_digest", "local_receipt_digest")
                if field in local_image_evidence
            }
            durable_save(state)
            active_image_lease.require()
        else:
            state["hosts"][key].pop("local_images", None)
            durable_save(state)
        if decision == "edge_only":
            if not _reconcile_exact_runtime_state(
                    validated, remote_name, state, sha, config_digest,
                    observation=classified, save_state=durable_save):
                raise RuntimeError("exact runtime reconciliation evidence was rejected")
        else:
            # Compose writes its own phase markers to apply.log.
            clock.finish()
            attempt.checkpoint('initializer', 'runtime_apply')
            from sandbox.commands import host_share
            shares: dict = {}

            def list_shares() -> None:
                shares["before"] = host_share.before_apply(remote_name, validated, entry)
            try:
                _run_compose(
                    entry, validated, target, runtime_dir, runtime,
                    stream_progress, apply_log,
                    force_recreate=True,
                    local_images_verified=local_image_evidence is not None,
                    local_images_delivered=local_images_delivered,
                    side_load=side_load,
                    before_recreate=list_shares,
                    remote_home=home,
                )
            finally:
                # Also after a failed Compose run: it may have replaced the gate first.
                dropped = host_share.after_apply(shares.get("before"), remote_name, validated, entry)
                if dropped is not None:
                    share_links_dropped.update(dropped)
                    print("warning: " + dropped["message"], file=sys.stderr)
            if active_image_lease is not None:
                active_image_lease.require()
            _mark_hosting_init_complete(
                state, key, entry=entry, runtime_dir=runtime_dir,
                save_state=durable_save)
            clock.lap("runtime_health")
            health_receipt = _verify_remote_health(entry, runtime, stream_progress)
            clock.lap("runtime_observation")
            try:
                observation, classified = _poll_post_compose_host_observation(
                    validated, entry, target, runtime_dir, sha,
                )
            except _HostRuntimeObservationNotReady as exc:
                observation = exc.observation
                classified = exc.classified
                _persist_runtime_observation(
                    state, key, classified, runtime_state="unverified",
                    save_state=durable_save,
                )
                message = str(exc)
                # host recover reconciles against this receipt, so it needs the
                # last complete observation, not the pre-apply placeholders.
                # source_revision is only recorded when it was observed exactly.
                if observation.get("complete") is True:
                    try:
                        _refresh_hosting_operation(
                            state, key, classified=classified,
                            observation=observation, save_state=durable_save,
                        )
                    except RuntimeError as refresh_error:
                        message += f"; receipt evidence not refreshed: {refresh_error}"
                raise RuntimeError(message) from exc
            _persist_runtime_observation(
                state, key, classified, runtime_state="ready",
                save_state=durable_save)
            _refresh_hosting_operation(
                state, key, classified=classified, observation=observation,
                save_state=durable_save,
            )
            record = state["hosts"][key]
            record.update({"commit": sha, "recorded_revision": sha})
            record["runtime"]["loopback_health"] = health_receipt
            durable_save(state)
        attempt.checkpoint('runtime', 'runtime_apply', state='observed')
        attempt.checkpoint('edge', 'edge_apply')
        clock.lap("edge_certificate")
        proxied = validated["cloudflare"]["proxied"]
        cert_path, key_path, certificate = edge.certificate(
            proxied, validated, runtime, previous_entry, client, home, caddy_name)
        clock.lap("edge_route")
        route_tag = _route_tag(validated)
        render_validated = {**validated, "route_tag": route_tag} if route_tag else validated
        rendered = edge.render(
            render_validated, runtime["loopback_port"], cert_path, key_path, secret_values)
        if (private_closure is not None and _route_serves_https(previous_caddy)
                and not _route_serves_https(rendered)):
            # Spec 081: never trade the closure's HTTPS denial for an HTTP-only route.
            raise hosting.HostingError(
                "private_route_https_lost: the new private route would not listen on HTTPS")
        if edge.mode == "caddy":
            runtime["caddyfile"] = rendered
        edge.configure(caddy_name, rendered, previous_caddy, log_path=apply_log)
        edge_live["new"] = True
        clock.lap("edge_dns")
        zones: dict[str, dict] = {}
        zone_lookup = _ZoneLookup(client)
        fresh_hostnames: set[str] = set()
        written_types = {(wanted["hostname"], "AAAA" if ":" in wanted["address"] else "A")
                         for wanted in runtime["records"]}
        drift_rule = bool((validated.get("dns_coverage") or {}).get("drift_rule"))
        for wanted in runtime["records"]:
            hostname = wanted["hostname"]
            zone = zones.get(hostname)
            if zone is None:
                zone = _zone_for_hostname(zone_lookup, hostname)
                zones[hostname] = zone
            if proxied:
                _ensure_zone_strict(client, recovery_repository, zone, allow_zone_ssl_change,
                                    ssl_previous, ssl_zone_names)
            kind = "AAAA" if ":" in wanted["address"] else "A"
            all_records = client.records(zone["id"], hostname)
            _refuse_proxied_now(validated, hostname, all_records)
            cname = next((record for record in all_records if record.get("type") == "CNAME"), None)
            if cname and not proxied:
                raise RuntimeError(
                    f"declared hostname {hostname} has a conflicting CNAME; "
                    "DNS-only hosting requires an A or AAAA record at the Sandbox origin"
                )
            if cname and wanted.get("mode") == "redirect" and wanted.get("target"):
                target_host = hosting.normalize_hostname(urllib.parse.urlsplit(wanted["target"]).hostname or "", wildcard=False)
                cname_target = hosting.normalize_hostname(str(cname.get("content") or ""), wildcard=False)
                if cname_target == target_host:
                    if drift_rule:
                        cname_wanted = {"hostname": hostname, "record_type": "CNAME",
                                        "content": target_host, "proxied": proxied}
                        checked = targets.check_exact_record(
                            cname_wanted, [cname], state["hosts"][key].get("records"),
                            allow_overwrite=allow_record_overwrite,
                            previously_owned=targets._target_has_owned_record(
                                state["hosts"][key], {hostname}))
                        if checked.get("action") == "adopt":
                            changes.append({"zone_id": zone["id"], "previous": cname,
                                            "created_id": cname.get("id"),
                                            "applied": _applied_record(cname)})
                            continue
                    updated = client.update_record(zone["id"], cname, proxied=proxied)
                    changes.append({"zone_id": zone["id"], "previous": cname, "created_id": updated.get("id"),
                                    "applied": _applied_record(updated)})
                    continue
                raise RuntimeError(f"declared hostname {hostname} has a conflicting CNAME to {cname_target}")
            left_over.update({
                (zone["id"], record["id"]): (hostname, record) for record in all_records
                if record.get("id") and record.get("type") in {"A", "AAAA"}
                and (hostname, record["type"]) not in written_types})
            previous = next((record for record in all_records if record.get("type") == kind), None)
            if previous is None:
                fresh_hostnames.add(hostname)
            if drift_rule:
                record_check = targets.check_exact_record(
                    wanted, all_records, state["hosts"][key].get("records"),
                    allow_overwrite=allow_record_overwrite,
                    previously_owned=targets._target_has_owned_record(
                        state["hosts"][key], {hostname}),
                )
                if record_check.get("action") == "adopt":
                    existing = record_check.get("existing") or previous
                    changes.append({"zone_id": zone["id"], "previous": previous,
                                    "created_id": (existing or {}).get("id"),
                                    "applied": _applied_record(existing)})
                    continue
            if cloudflare.address_record_current(previous, wanted["address"], proxied=proxied):
                # Already exactly what upsert_address would write: no provider write,
                # and a rollback restores this same record.
                changes.append({"zone_id": zone["id"], "previous": previous,
                                "created_id": previous.get("id"),
                                "applied": _applied_record(previous)})
                continue
            created = client.upsert_address(zone["id"], hostname, wanted["address"], proxied=proxied)
            changes.append({"zone_id": zone["id"], "previous": previous, "created_id": created.get("id"),
                            "applied": _applied_record(created)})
        # The new-record DNS grace runs from the last write, not from verification.
        dns_written_at = time.monotonic()
        clock.lap("edge_after_dns")
        certificate = edge.after_dns(
            render_validated, runtime["loopback_port"], secret_values, cert_path, certificate,
            caddy_name, log_path=apply_log)
        basic_credentials = None
        if validated.get("basic_auth"):
            auth = validated["basic_auth"]
            basic_credentials = (auth["username"], secret_values[auth["password_secret"]])
        verify_kwargs = {
            "healthcheck_path": runtime["healthcheck"]["path"],
            "basic_auth_enabled": bool(validated.get("basic_auth")),
            **_privacy_verify_kwargs(validated),
        }
        if route_tag:
            verify_kwargs["route_tag"] = route_tag
        if fresh_hostnames:
            verify_kwargs["fresh_hostnames"] = frozenset(fresh_hostnames)
            verify_kwargs["fresh_since"] = dns_written_at
        if basic_credentials is not None:
            verify_kwargs["basic_auth_credentials"] = basic_credentials
        evidence = None
        clock.lap("edge_verify")
        dns_cov = validated.get("dns_coverage") or {}
        if dns_cov.get("mode") == "shared":
            evidence = targets.verify_shared(
                validated["routes"],
                dns_cov["zone"],
                _verify_edge,
                **verify_kwargs,
            )
        else:
            _verify_edge(validated["routes"], **verify_kwargs)
        clock.lap("edge_finalize")
        cache_policy = (validated.get("cloudflare") or {}).get("cache_purge") or {}
        if cache_policy.get("on_deploy") is True or purge_edge_cache:
            if cache_policy.get("enabled") is not True:
                raise RuntimeError("edge-cache purge requested without an approved cache policy")
            cache_request_id = (
                f"host-cache-{validated['project']}-{validated['environment']}-"
                f"{sha[:24]}"
            )
            purge = edge_cache.build_purge_plan(
                policy=cache_policy, project=validated["project"],
                environment=validated["environment"], request_id=cache_request_id,
                deployment_revision=sha,
            )
            retained = previous_entry.get("edge_cache_purge")
            if isinstance(retained, dict) and retained.get("request_digest") == purge["request_digest"] \
                    and retained.get("status") == "complete":
                edge_cache_receipt = retained
            else:
                prepared = {"schema_version": 1, "status": "prepared",
                             "request_id": purge["request_id"],
                             "request_digest": purge["request_digest"],
                             "policy_digest": purge["policy_digest"],
                             "scope": purge["scope"], "zones": [
                                 {"zone": zone, "state": "prepared"}
                                 for zone in purge["zones"]]}
                state["hosts"][key]["edge_cache_purge"] = prepared
                durable_save(state)
                def before_zone(zone):
                    current = state["hosts"][key]["edge_cache_purge"]
                    for item in current["zones"]:
                        if item.get("zone") == zone["name"]:
                            item["zone_id"] = zone["id"]
                            item["state"] = "effect_entered"
                    durable_save(state)
                def after_zone(item):
                    current = state["hosts"][key]["edge_cache_purge"]
                    for row in current["zones"]:
                        if row.get("zone") == item["zone"]:
                            row.update(item)
                    durable_save(state)
                try:
                    edge_cache_receipt = edge_cache.purge_plan(
                        client=client, plan=purge,
                        before_zone=before_zone, after_zone=after_zone,
                    )
                except edge_cache.EdgeCacheError as exc:
                    current = state["hosts"][key].get("edge_cache_purge") or {}
                    current["status"] = "acceptance_unknown" if exc.code == "acceptance_unknown" else "refused"
                    durable_save(state)
                    raise RuntimeError(f"edge-cache purge failed ({exc.code})") from None
                state["hosts"][key]["edge_cache_purge"] = edge_cache_receipt
                durable_save(state)
        if side_load is not None:
            # Step 8 (and any side an earlier failed apply left): the route is
            # back on the base and verified, so the side is no rollback target.
            side_load.finish(stream_progress)
        _release_host_apply_reservation(entry, reservation)
        reservation = None
        edge_state = {"state": "ready"}
        if evidence is not None:
            edge_state["evidence"] = evidence
        if hosting.wildcard_zone(validated) and edge.mode == "nginx":
            saved_records = _retire_wildcard_records(state, key, client)
        else:
            saved_records = _first_adoption_records(state["hosts"][key].get("records"), changes)
        state["hosts"][key].update({
            "loopback_port": runtime["loopback_port"],
            "compose_project": runtime["compose_project"],
            "certificate": certificate,
            "records": saved_records,
            "commit": sha,
            "recorded_revision": sha,
            "caddy_name": caddy_name,
            "edge": edge_state,
            "front_door_declaration": front_door_refresh.declaration_digest(validated),
        })
        if dns_cov.get("mode") == "shared":
            state["hosts"][key]["dns_coverage"] = {
                "mode": "shared",
                "zone": dns_cov["zone"],
                "hostname": validated["routes"][0]["hostname"],
            }
        else:
            state["hosts"][key].pop("dns_coverage", None)
        if edge.mode != "caddy":
            state["hosts"][key]["front_door"] = edge.mode
        if edge_cache_receipt is not None:
            state["hosts"][key]["edge_cache_purge"] = edge_cache_receipt
        durable_save(state)

    hosting.apply_with_rollback(apply, rollback)
    if left_over:
        _remove_moved_site_addresses(
            recovery_repository, key, left_over, client,
            frozenset(wanted["address"] for wanted in runtime["records"]))
    clock.lap("delivery_record")
    attempt.checkpoint('edge', 'edge_apply', state='observed')
    generation = (state['hosts'][key].get('hosting_operation') or {}).get('starting_generation')
    observed_revision = state['hosts'][key].get('observed_runtime_revision')
    edge_evidence = (state['hosts'][key].get('edge') or {}).get('evidence')
    public_edge_known = (not isinstance(edge_evidence, dict)
                         or (edge_evidence.get('public_edge') or {}).get('result') == 'passed')
    for kind in ('authority', 'runtime', 'edge'):
        attempt.block(kind, True, generation=generation,
                      initializer='passed' if kind == 'runtime' else None,
                      known=(observed_revision == sha if kind == 'runtime' else
                             public_edge_known if kind == 'edge' else True),
                      application_revision=observed_revision,
                      contract_digest=config_digest,
                      images=[local_images_digest]
                      if kind == 'runtime' and local_images_digest is not None else None)
    delivery = attempt.finish(True)
    result = {
        "commit": sha,
        "delivery": delivery,
        "requested_revision": sha,
        "staged_revision": sha,
        "recorded_revision": state["hosts"][key].get("recorded_revision"),
        "observed_runtime_revision": state["hosts"][key].get("observed_runtime_revision"),
        "runtime": state["hosts"][key].get("runtime"),
        "edge": state["hosts"][key].get("edge"),
        "edge_cache_purge": state["hosts"][key].get("edge_cache_purge"),
        "derived_environment": runtime.get("derived_environment", []),
    }
    if share_links_dropped:
        result["share_links_dropped"] = share_links_dropped
    if progress is not None:
        result["apply_log"] = apply_log
    if summary_recorder is not None:
        summary_recorder.finished((delivery or {}).get("delivery_succeeded") is not False)
    _record_stack_delivery(validated, remote_name, delivery)
    clock.lap("mail_name")
    mail_name = _ensure_stack_mail_name(validated, remote_name, delivery)
    clock.finish()
    if mail_name is not None:
        result["mail_name"] = mail_name
    return result


def _ensure_stack_mail_name(validated: dict, remote_name: str, delivery: dict | None) -> dict | None:
    """Keep a stack's ``stack.mail_hostname`` pointed at its Mailpit port.

    Runs where the apply completed (controller applies, this-server stacks and
    follow attempts all end here), through the ordinary tailnet-name ``add``:
    a rerun is a no-op and a changed port replaces the upstream. The apply has
    already succeeded, so a refusal is reported (``mail_name`` and stderr),
    never raised.
    """
    stack = validated.get("stack") or {}
    fqdn = stack.get("mail_hostname")
    port = (stack.get("ports") or {}).get("mailpit")
    if (not fqdn or not isinstance(port, int)
            or (delivery or {}).get("delivery_state") not in {"succeeded", "incomplete"}):
        return None
    from sandbox.hosting.tailnet_names import stack_mail
    report = stack_mail.ensure(remote_name, stack["slug"], fqdn, port)
    if report.get("status") not in ("ready", "unconfigured"):
        print(f"warning: inbox name {fqdn} not published ({report.get('code')}): "
              f"{remote.redact_text(str(report.get('error') or ''))[:200]}; the next apply retries it",
              file=sys.stderr)
    return report


def _record_stack_delivery(validated: dict, remote_name: str, delivery: dict | None) -> None:
    """Move the `sb host stack` record to this completed apply's commit.

    Called where the apply completes, the same point that makes its durable job
    (and so ``last_apply.status``) succeed. By then the runtime was freshly
    observed ready, a declared ``pushed_commit_sha`` revision matched (a
    mismatch raises before this point, and edge-only replay needs the exact
    revision observed), and the host recorded ``recorded_revision``. The
    delivery-outcome summary can still be ``incomplete`` (feedback 94bf4610:
    ``required_evidence_missing``) when no runtime revision is declared or the
    public edge was not observed, so only ``failed`` or ``unknown`` keeps the
    record back. Best effort: the delivery has already happened, so a registry
    problem only leaves the record at its earlier commit, reported on stderr.
    """
    stack = validated.get("stack")
    if not stack or (delivery or {}).get("delivery_state") not in {"succeeded", "incomplete"}:
        return
    from sandbox.hosting import stack_registry
    try:
        stack_registry.record_delivery(remote_name, stack["slug"], request_id=delivery.get("request_id"),
                                       commit=stack["commit"])
    except (stack_registry.StackRegistryError, OSError, KeyError, TypeError, AttributeError,
            ValueError) as exc:
        # A malformed record must not turn a delivered apply into a failure.
        print(f"warning: stack {stack.get('slug')} record not updated to the delivered commit: "
              f"{remote.redact_text(str(exc))[:200]}", file=sys.stderr)


def _record_target_apply(entry, validated: dict, result: object) -> None:
    """Keep a classified (non-stack) target's lifetime commit at this apply's commit.

    Called once the summary of a finished apply is written. The host store moves
    the commit only on an existing ``kind: "target"`` record and only when that
    summary records a succeeded apply of this commit. It never creates a record,
    so ``sb host classify`` stays required, and never changes lifetime or TTL.
    Best effort: the apply already happened, so a store problem only leaves the
    record at its earlier commit, reported on stderr.
    """
    commit = result.get("commit") if isinstance(result, dict) else None
    if validated.get("stack") or not isinstance(commit, str):
        return
    from sandbox.hosting.lifetime import client as lifetime_client
    try:
        lifetime_client.StoreClient(lifetime_client.ssh_runner(entry), None).call(
            "record_apply", project=validated["project"],
            environment=validated["environment"], commit=commit)
    except (hosting.HostingError, OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
        print(f"warning: lifetime record of {validated.get('project')}/{validated.get('environment')} "
              f"not moved to the applied commit: {remote.redact_text(str(exc))[:200]}", file=sys.stderr)


def _cmd_host_stage(args) -> None:
    """Static Feature 050 dispatch with no manifest/Compose/runtime preflight."""
    if getattr(args, "stage_status", False) and not getattr(args, "verified_plan", None):
        _cmd_host_stage_discover(args)
        return
    required = {
        "--project-dir": getattr(args, "project_dir", None),
        "--environment": getattr(args, "environment", None),
        "--remote": getattr(args, "remote", None),
        "--request-id": getattr(args, "request_id", None),
        "--verified-plan": getattr(args, "verified_plan", None),
    }
    missing = [name for name, value in required.items()
               if not isinstance(value, str) or not value.strip()]
    if missing or getattr(args, "expected_generation", None) is None:
        if getattr(args, "expected_generation", None) is None: missing.append("--expected-generation")
        die("host stage requires explicit " + ", ".join(missing) + "; no staging state was opened")
    status_only = getattr(args, "stage_status", False)
    reconcile = getattr(args, "reconcile", False)
    if status_only and reconcile:
        die("host stage --stage-status cannot be combined with --reconcile")
    if not status_only and not getattr(args, "confirm", False):
        die("host stage is protected; pass --confirm after reviewing the exact verified plan")
    response_schema = 0
    try:
        from sandbox.core._paths import RUNTIME_DIR
        from sandbox.hosting.images import validate_verified_image_plan
        from sandbox.hosting.images.plan_set import VerifiedImagePlanSet
        from sandbox.hosting.images.staging_models import StageRequest, StagingPolicy
        from sandbox.hosting.images.staging_v2 import StageRequestSet, StageResultSet, StagingPolicySet
        from sandbox.hosting.images.staging_v2_service import ImagePlanSetStagingService
        from sandbox.hosting.images.staging_repository import StageRepository, StageRepositoryError
        from sandbox.hosting.images.staging_service import ImageStagingService
        from sandbox.hosting.images.staging_worker import StageWorker, StageWorkerV2
        from sandbox.isolation.credential_binding import CredentialBinding
        from sandbox.isolation.credential_resolver import SecretReferenceResolver
        from sandbox.secrets.service import GHCRStagingCredentialAdapter
        from sandbox.secrets.sources import SourceRegistry
        from sandbox.secrets.writer import load_revision_key
        from sandbox.transports.remote_hosting_images import RegisteredRemoteImageTransport

        project_root = Path(args.project_dir).expanduser().resolve(strict=True)
        raw_plan = json.loads(Path(args.verified_plan).expanduser().read_text())
        response_schema = _immutable_image_artifact_schema(raw_plan)
        is_v2 = response_schema == 2
        plan = VerifiedImagePlanSet.from_mapping(raw_plan) if is_v2 \
            else validate_verified_image_plan(raw_plan)
        scope = plan.policy.target_scope if is_v2 \
            else plan.delivery_identity_projection.target_scope
        if (scope.remote, scope.environment) != (args.remote, args.environment):
            raise ValueError("verified plan target scope does not match explicit stage selectors")
        scope_id = hashlib.sha256(
            f"{args.remote}\0{scope.project}\0{args.environment}".encode()).hexdigest()
        policy_path = _host_image_staging_policy_path(
            scope_id, plan.plan_set_digest if is_v2 else None)
        private = json.loads(policy_path.read_text())
        if type(private) is not dict or set(private) != {"policy", "binding", "secret_sources"}:
            raise ValueError("machine staging policy is invalid")
        policy = StagingPolicySet.from_mapping(private["policy"]) if is_v2 \
            else StagingPolicy.from_mapping(private["policy"])
        request = (StageRequestSet.create(
            request_id=args.request_id, expected_generation=args.expected_generation,
            plan_set=plan, staging_policy_digest=policy.policy_digest, target=policy.target,
            confirmed=True) if is_v2 else StageRequest.create(
                request_id=args.request_id, expected_generation=args.expected_generation,
                plan=plan, staging_policy_digest=policy.policy_digest, target=policy.target,
                confirmed=True))
        repository = StageRepository()
        if status_only:
            service_type = ImagePlanSetStagingService if is_v2 else ImageStagingService
            result = service_type(repository=repository, broker=None, worker=None).status(request)
        elif reconcile:
            if not is_v2:
                raise ValueError("pre-credential reconciliation requires schema v2")
            transport = RegisteredRemoteImageTransport()
            service = ImagePlanSetStagingService(
                repository=repository, broker=None, worker=None)
            def observe_absence(supplied_request, record):
                from sandbox.hosting.images.staging_worker import unit_name
                unit = unit_name(supplied_request.request_id, supplied_request.request_digest)
                observed = transport.observe_precredential_absence(args.remote, unit)
                return {"schema_version": 1,
                    "request_id": supplied_request.request_id,
                    "request_digest": supplied_request.request_digest,
                    "generation": record["generation"],
                    "ledger_revision": record["ledger_revision"], **observed}
            def observe_cleanup(supplied_request, _record):
                from sandbox.hosting.images.staging_worker import unit_name
                unit = unit_name(supplied_request.request_id, supplied_request.request_digest)
                return transport.observe_posteffect_cleanup(args.remote, unit)
            recovery_repository = RecoveryRepository()
            with recovery_repository.target_mutation_port(
                    "image-stage").target_mutation_transaction(request.target.target_identity):
                result = service.reconcile_uncertain_failure(
                    request, policy, observe_absence, observe_cleanup)
        else:
            recovery_repository = RecoveryRepository()
            with recovery_repository.target_mutation_port(
                    "image-stage").target_mutation_transaction(request.target.target_identity):
                retained = None
                if is_v2:
                    try:
                        retained = repository.lookup_successful_replay(request)
                    except StageRepositoryError as exc:
                        code = exc.code if exc.code in {"request_conflict", "proof_expired"} \
                            else "proof_invalid"
                        generation = (repository.target_revision(request.target.target_identity)[0]
                                      if code != "proof_invalid" else request.expected_generation)
                        retained = (request, StageResultSet(2, False, "refused", code,
                                                          request.request_id, generation))
                if retained is not None:
                    original, result = retained
                    if result is None:
                        result = ImagePlanSetStagingService(
                            repository=repository, broker=None, worker=None).status(original)
                else:
                    binding = CredentialBinding.from_dict(private["binding"])
                    registry = SourceRegistry(
                        project_root, private["secret_sources"],
                        personal_path=personal_secrets.secret_file(),
                        project_scope=str(project_root),
                    )
                    resolver = SecretReferenceResolver(registry, owner=binding.owner)
                    revision_key = load_revision_key(RUNTIME_DIR / "secrets" / "revision.key")
                    broker = GHCRStagingCredentialAdapter(
                        resolver, binding, recipient=policy.broker_recipient,
                        credential_reference_revision=policy.credential_reference_revision,
                        revision_key=revision_key,
                    )
                    service_type = ImagePlanSetStagingService if is_v2 else ImageStagingService
                    worker = StageWorkerV2(RegisteredRemoteImageTransport()) if is_v2 \
                        else StageWorker(RegisteredRemoteImageTransport())
                    service = service_type(repository=repository, broker=broker, worker=worker)
                    result = service.stage(request, policy)
                    failed_step = getattr(service, "failed_step", None)
                    if failed_step:
                        # stderr: callers check the exact fields of the JSON result.
                        print(f"error: image staging failed at step: {failed_step}",
                              file=sys.stderr)
    except (OSError, json.JSONDecodeError, TypeError, ValueError, RuntimeError):
        # Private paths, remote diagnostics, helper output, and broker details
        # never cross the public stage envelope.
        payload = {"schema_version": response_schema, "ok": False,
                   "result_class": "refused",
                   "code": ("plan_invalid" if response_schema == 0 else "policy_mismatch"),
                   "request_id": str(args.request_id)[:256],
                   "generation": int(args.expected_generation)}
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        raise SystemExit(1)
    payload = result.as_mapping()
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if not result.ok and result.result_class != "in_progress" \
            and not (reconcile and result.code in {
                "precredential_bootstrap_failed", "cleanup_reconciled"}):
        raise SystemExit(1)


def _cmd_host_stage_discover(args) -> None:
    """Read one stage request's ledger status by ID when its plan is gone."""
    request_id = getattr(args, "request_id", None)
    if not isinstance(request_id, str) or not request_id.strip():
        die("host stage --stage-status requires --request-id; no staging state was opened")
    from sandbox.hosting.images.staging_repository import StageRepository, StageRepositoryError
    try:
        found = StageRepository().discover_request(request_id)
        payload = {"schema_version": 2, "ok": found["code"] == "request_found",
                   "result_class": "discovered", **found}
    except StageRepositoryError as exc:
        payload = {"schema_version": 2, "ok": False, "result_class": "refused",
                   "code": exc.code, "request_id": request_id[:256]}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if payload["ok"] is not True:
        raise SystemExit(1)


def _cmd_host_image_verify(args) -> None:
    """Verify the additive v2 release bundle before manifest or runtime access."""
    required = {
        "--machine-plan-set-policy": getattr(args, "machine_plan_set_policy", None),
        "--signed-receipt-directory": getattr(args, "signed_receipt_directory", None),
    }
    missing = [name for name, value in required.items()
               if not isinstance(value, str) or not value.strip()]
    if missing:
        die("host image verify requires explicit " + ", ".join(missing)
            + "; no receipt or machine policy was opened")
    try:
        from sandbox.hosting.images.plan_set import (
            CosignOfflineVerifier, MAX_V2_DOCUMENT_BYTES, PlanSetContractError,
            _load_json_bytes, read_stable_file, verify_release_bundle,
        )
        policy_path = Path(args.machine_plan_set_policy).expanduser()
        policy_bytes = read_stable_file(
            policy_path, MAX_V2_DOCUMENT_BYTES, owner_only=True)
        policy = _load_json_bytes(policy_bytes)
        plan_set = verify_release_bundle(
            policy, Path(args.signed_receipt_directory).expanduser(), CosignOfflineVerifier())
        payload = {"schema_version": 2, "ok": True, "result_class": "verified",
                   "plan_set": plan_set.as_mapping()}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, RuntimeError) as exc:
        code = getattr(exc, "code", "input_invalid")
        if code not in {"input_invalid", "input_too_large", "policy_mismatch",
                        "receipt_mismatch", "signature_invalid",
                        "signature_verifier_unavailable", "plan_set_invalid"}:
            code = "input_invalid"
        payload = {"schema_version": 2, "ok": False, "result_class": "refused", "code": code}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if payload["ok"] is not True:
        raise SystemExit(1)


def _assert_host_apply_names(state: dict, target_key: str, remote_name: str,
                             validated: dict, decision: dict) -> None:
    """Refuse a hostname another target holds, saved or reserved (decision 0001)."""
    owner = _coverage_owner_conflict(state, target_key, validated, decision)
    if owner:
        raise CoverageError(COVERAGE_NAME_INELIGIBLE, f"hostname is already managed by target {owner}")
    # Spec 071: refuse a hostname another project holds on this remote before
    # any effect (shared-coverage owners above keep their existing refusal).
    # Another target's unfinished apply holds its names through its reservation.
    from sandbox.hosting import hostname_ownership, stack_registry
    hostnames = [route["hostname"] for route in validated.get("routes") or []]
    hostname_ownership.assert_available(
        reservation_view(state, target_key), remote_name, validated["project"], hostnames,
        stack_registry.records_for_remote(stack_registry.read(), remote_name))
    in_flight = in_flight_hostname_owner(state, target_key, hostnames)
    if in_flight:
        raise hosting.HostingRefusal(
            "hostname_reserved",
            f"hostname is reserved by an unfinished apply of target {in_flight}")


def _apply_reservation_view(record) -> dict | None:
    """A pending apply reservation as ``host status`` shows it (decision 0001)."""
    from sandbox.hosting.recovery.repository import pending_reservation, superseded_reservations
    reservation = pending_reservation(record)
    if reservation is None:
        return None
    chain = superseded_reservations(reservation)
    ports = sorted({item.get("loopback_port") for item in [reservation, *chain]
                    if type(item.get("loopback_port")) is int})
    return {"state": reservation.get("state"), "operation_id": reservation.get("operation_id"),
            "loopback_port": reservation.get("loopback_port"),
            "hostnames": list(reservation.get("hostnames") or []),
            "reserved_at": reservation.get("reserved_at"),
            "superseded": len(chain), "held_ports": ports}


def _host_apply_release_proof(exc: BaseException, delivery_holder: dict) -> dict | None:
    """What a failed apply proves about acceptance and effects (spec 054).

    ``refused``: no delivery attempt was admitted (nothing reached the
    target). ``not_accepted`` with ``effects_started`` False: an attempt
    exists, holds no reservation and recorded no effect. Anything else, and
    any interruption, is unknown and keeps the reservation.
    """
    if not isinstance(exc, Exception) or not isinstance(delivery_holder, dict):
        return None
    if delivery_holder.get("admission_committed"):
        return {"admission": "accepted", "effects_started": None}
    attempt = delivery_holder.get("attempt")
    if attempt is None:
        return {"admission": "refused", "effects_started": False}
    operation = getattr(attempt, "operation", None)
    if (getattr(attempt, "reserved", None) is False and isinstance(operation, dict)
            and not operation.get("effects")):
        return {"admission": "not_accepted", "effects_started": False}
    return {"admission": "acceptance_unknown", "effects_started": None}


# The failures the apply reports as an envelope. Any other exception, and any
# interruption, leaves the delivery record open.
_HOST_APPLY_FAILURES = (hosting.HostingError, cloudflare.CloudflareError, RuntimeError, ValueError,
                        subprocess.SubprocessError, OSError)


def _refused_before_effects(delivery_holder: dict) -> bool:
    """Whether this admitted apply provably changed nothing on the server (decision 0029).

    Three facts are needed: the attempt recorded no checkpoint, no effect outside
    the record was entered (a shared zone claim), and no reply of the server
    owner's own child was lost.
    """
    from sandbox.hosting.server_cli_target import owner_effect_unknown
    return (getattr(delivery_holder["attempt"], "recorded_no_effect", False) is True
            and not delivery_holder.get("unrecorded_effect")
            and not owner_effect_unknown(delivery_holder.get("entry")))


def _failed_before_reset(delivery_holder: dict) -> bool:
    """Whether this apply provably left the hosted site as it was (decision 0032).

    ``site_unchanged`` is set by the apply itself, after it undid its own steps and
    before the first change to the deployed files.
    """
    from sandbox.hosting.server_cli_target import owner_effect_unknown
    return (delivery_holder.get("site_unchanged") is True
            and not delivery_holder.get("unrecorded_effect")
            and not owner_effect_unknown(delivery_holder.get("entry")))


def _close_failed_delivery(exc: BaseException, delivery_holder: dict) -> None:
    """Write a failed apply's outcome to its delivery record, once.

    Called while the target lock is held, so the next apply of this target reads
    the closed record. ``failed`` needs proof that nothing changed; everything
    else stays ``unknown`` and keeps the fence.
    """
    attempt = delivery_holder.get("attempt")
    if (delivery_holder.get("closing") or isinstance(exc, RetainedDelivery)
            or not isinstance(exc, _HOST_APPLY_FAILURES)
            or not delivery_holder.get("admission_committed") or attempt is None
            or not attempt.reserved or attempt.operation["finished_at"] is not None):
        return
    delivery_holder["closing"] = True
    refused = _refused_before_effects(delivery_holder)
    unchanged = not refused and _failed_before_reset(delivery_holder)
    built = isinstance(exc, HostRemoteCommandFailed) and exc.phase in _PRE_EFFECT_PHASES
    try:
        delivery_holder["summary"] = attempt.finish(
            False, uncertain=not (refused or unchanged or built),
            failure_stage="admission" if refused else attempt.operation["phase"],
            reason_message=("Refused after admission, before any change to the server." if refused else
                            "The source stage failed before any change to the hosted site." if unchanged else
                            f"Remote {exc.phase} exited {exc.exit_code}; no runtime change was made."
                            if built else None))
        delivery_holder["new_apply_allowed"] = refused or unchanged
    except (ValueError, OSError, RuntimeError):
        delivery_holder["record_incomplete"] = True


_ZONE_SSL_LOCK_WAIT_SECONDS = 120


def _zone_ssl_guard(repository, zone_id: str):
    """The per-zone SSL mode lock (decision 0001); taken outside ``state.lock``."""
    lock = getattr(repository, "zone_ssl_lock", None)
    if lock is None:
        raise hosting.HostingError("zone SSL lock is unavailable")
    return lock(zone_id, timeout_seconds=_ZONE_SSL_LOCK_WAIT_SECONDS)


def _ensure_zone_strict(client, repository, zone: dict, allow_change: bool,
                        ssl_previous: dict, ssl_zone_names: dict) -> None:
    """Switch a proxied target's zone to ``strict`` under its zone SSL lock.

    The zone's SSL mode is shared by every target in it, so the read, the
    decision and the change run under one lock; ``ssl_previous`` records what
    this apply changed for its rollback.
    """
    with _zone_ssl_guard(repository, zone["id"]):
        current = client.current_ssl_mode(zone["id"])
        if current != "strict":
            if not allow_change:
                raise RuntimeError(f"zone {zone['name']} is {current or 'unset'}; pass --allow-zone-ssl-change")
            ssl_previous[zone["id"]] = current
            ssl_zone_names[zone["id"]] = zone.get("name")
            client.ssl_mode(zone["id"], "strict")


def _restore_zone_ssl_modes(client, repository, target_key: str, ssl_previous: dict,
                            ssl_zone_names: dict, progress=None) -> list[str]:
    """Put back the SSL modes this apply changed, unless another target needs strict.

    Under the zone SSL lock, another target with a saved or reserved name in
    the zone (it may have seen the zone strict and skipped the switch) keeps
    the zone strict. Returns failure messages; never raises.
    """
    failures = []
    for zone_id, mode in ssl_previous.items():
        try:
            if not mode or mode == "strict":
                continue
            with _zone_ssl_guard(repository, zone_id):
                holders = _zone_strict_holders(repository, ssl_zone_names.get(zone_id), target_key)
                if holders:
                    if progress is not None:
                        progress(f"rollback kept zone {ssl_zone_names.get(zone_id) or zone_id} "
                                 f"strict: {len(holders)} other target(s) use it")
                    continue
                client.ssl_mode(zone_id, mode)
        except Exception as exc:
            failures.append(f"SSL mode restore for {zone_id}: {exc}")
    return failures


def _zone_strict_holders(repository, zone_name: str | None, target_key: str) -> list[str]:
    """Other targets that need the zone strict; unreadable state counts as one."""
    try:
        holders = repository.zone_strict_dependents(zone_name, target_key)
    except Exception:  # noqa: BLE001 -- unknown keeps the zone strict
        return ["<unreadable state>"]
    if not isinstance(holders, (list, tuple)):
        return ["<unreadable state>"]
    return list(holders)


def _finish_host_apply_reservation(repository, target_key: str, reservation: dict,
                                   proof: dict | None, lock_wait: float) -> str:
    """Drop a failed apply's reservation when proof allows; never mask the failure."""
    try:
        return repository.finish_reservation(target_key, reservation, succeeded=False,
                                             proof=proof, timeout_seconds=lock_wait)
    except Exception:  # noqa: BLE001 -- an unreadable outcome keeps the claim
        return "kept"


def _coverage_owner_conflict(state: dict, target_key: str, validated: dict, decision: dict) -> str | None:
    """Identify an exact record already held by a different target in this zone."""
    if not decision.get("zone"):
        return None
    hostnames = {hosting.normalize_hostname(route["hostname"])
                 for route in validated.get("routes") or []}
    for owner, record in (state.get("hosts") or {}).items():
        if owner == target_key or not isinstance(record, dict):
            continue
        for row in record.get("records") or []:
            applied = row.get("applied") if isinstance(row, dict) else None
            if isinstance(applied, dict) and applied.get("name") in hostnames:
                return owner
    return None


def _coverage_decision(validated, entry, target_record, *, report=False, image=False):
    """Supply observed fallback routes only for coverage-capable front doors."""
    from sandbox.hosting.front_door import ZONE_COVERAGE, declaration, front_door_mode
    from sandbox.hosting.front_door import nginx
    capabilities = entry.get("capabilities")
    supported = (ZONE_COVERAGE in declaration(front_door_mode(entry)).capabilities
                 and (not isinstance(capabilities, (list, set, tuple, frozenset))
                      or ZONE_COVERAGE in capabilities or "zone_coverage_v1" in capabilities))
    facts = None
    if supported:
        try:
            facts = nginx.probe(entry)
            if not isinstance(facts, dict) or not isinstance(facts.get("routes"), list):
                raise ValueError("invalid probe facts")
        except Exception:
            if report:
                return {"mode": "refused", "code": COVERAGE_STORE_UNAVAILABLE,
                        "reason": "zone coverage probe is unavailable on this remote"}
            raise CoverageError(COVERAGE_STORE_UNAVAILABLE, "zone coverage probe is unavailable on this remote") from None
    return targets.decide(validated, entry, target_record, facts=facts, report=report, image=image)


class _HostImageEdgeAdapter:
    """Immutable edge-readiness request over the existing public-route verifier."""

    def __init__(self, validated: dict, *, activation_repository=None,
                 target_identity: str | None = None) -> None:
        self.validated = validated
        self.activation_repository = activation_repository
        self.target_identity = target_identity
        self.results = {}
        self._generation_checkpoint = None

    def set_generation_checkpoint(self, callback) -> None:
        """Install the target-owner callback used around each provider POST."""
        self._generation_checkpoint = callback

    def clear_generation_checkpoint(self) -> None:
        self._generation_checkpoint = None

    def preflight(self, entry, remote_name):
        """Check known provider failures before runtime; origin proof follows it."""
        import copy
        if isinstance(self.validated, dict) and hosting.wildcard_zone(self.validated):
            raise hosting.HostingError("cloudflare.dns: wildcard does not support image "
                                       "activation yet; use host apply")
        val_copy = copy.deepcopy(self.validated)
        state = hosting.load_host_state()
        target_key = hosting.state_key(remote_name, self.validated) if (isinstance(self.validated, dict) and "project" in self.validated and "environment" in self.validated) else None
        target_rec = state.get("hosts", {}).get(target_key) if target_key else None
        _coverage_decision(val_copy, entry, target_rec, image=True)
        plan = _guarded_host_apply_plan(self.validated, entry, remote_name,
                                       allow_zone_ssl_change=False)
        provider = plan.get("cloudflare")
        if (type(provider) is not dict or provider.get("configured") is not True
                or provider.get("error") or type(provider.get("records")) is not list
                or len(provider["records"]) != len(plan["records"])
                or any(row.get("exists") is not True for row in provider["records"])):
            from sandbox.hosting.images.activation.models import ActivationContractError
            raise ActivationContractError("edge_incomplete")
        return self._route_plan()

    def observe_plan(self):
        from sandbox.hosting.images.activation.models import activation_digest
        # A first immutable activation may legitimately have no origin yet:
        # the runtime effect below is what creates the web listener behind the
        # already-declared edge. Retained terminal refusals at generation zero
        # do not establish an origin. Keep live proof for effect-bearing history
        # and for the post-effect
        # ``apply_generation_v2`` call, which invokes this method again.
        bootstrap = False
        if self.activation_repository is not None and self.target_identity is not None:
            snapshot = getattr(self.activation_repository, "snapshot", None)
            if callable(snapshot):
                state = snapshot(self.target_identity)
                results = state.get("results")
                only_refusals = type(results) is dict and all(
                    type(entry) is dict and type(entry.get("result")) is dict
                    and entry["result"].get("result_class") == "refused"
                    and entry["result"].get("ok") is False
                    and entry["result"].get("starting_generation") == 0
                    and entry["result"].get("resulting_generation") == 0
                    and entry["result"].get("generation_digest") is None
                    for entry in results.values())
                recoveries = state.get("recovery_results")
                only_effect_free_recoveries = type(recoveries) is dict and all(
                    type(result) is dict
                    and result.get("code") == "recovery_no_effect"
                    and result.get("ok") is False
                    and result.get("promoted") is False
                    and type(result.get("starting_generation")) is int
                    and result["starting_generation"] == 0
                    and type(result.get("resulting_generation")) is int
                    and result["resulting_generation"] == 0
                    and type(results) is dict
                    and type(result.get("activation_request_id")) is str
                    and result.get("activation_request_id") in results
                    and type(results[result["activation_request_id"]]) is dict
                    and type(results[result["activation_request_id"]].get("result")) is dict
                    and results[result["activation_request_id"]]["result"].get("code")
                        == "recovery_no_effect"
                    for result in recoveries.values())
                bootstrap = (
                    state.get("generation") == 0
                    and state.get("current") is None
                    and state.get("previous") is None
                    and state.get("active") is None
                    and only_refusals
                    and not state.get("tombstones")
                    and state.get("recovery_provisional") is None
                    and only_effect_free_recoveries
                )
        if not bootstrap:
            _verify_edge(self.validated["routes"],
                         healthcheck_path=self.validated["healthcheck"]["path"],
                         basic_auth_enabled=bool(self.validated.get("basic_auth")),
                         **_privacy_verify_kwargs(self.validated))
        return self._route_plan()

    def _route_plan(self):
        from sandbox.hosting.images.activation.models import activation_digest
        health_path = self.validated["healthcheck"]["path"]
        routes = sorted(({
            "hostname": item["hostname"], "mode": item["mode"],
            "target": item.get("target"), "primary": item.get("primary") is True,
            "healthcheck_path": health_path if item.get("mode") == "serve" else "/",
        } for item in self.validated["routes"] if not item["hostname"].startswith("*.")),
            key=lambda item: (item["hostname"], item["mode"], str(item["target"])))
        return {"routes": routes, "route_digest": activation_digest(
            "sandbox.hosting.images.activation-edge-routes.v1", routes)}

    def lookup(self, request_id: str, request_digest: str):
        if self.activation_repository is not None and self.target_identity is not None:
            state = self.activation_repository.snapshot(self.target_identity)
            active = state.get("active")
            durable = active.get("edge_result") if isinstance(active, dict) else None
            if isinstance(durable, dict):
                if durable.get("request_digest") != request_digest:
                    return "ambiguous"
                if durable.get("phase") == "prepared" and durable.get("terminal") is False:
                    return "not_entered"
                return durable
        current = self.results.get(request_id)
        if current is None: return "not_entered"
        return current if current.get("request_digest") == request_digest else "ambiguous"

    def apply(self, request_id: str, request_digest: str, **_evidence) -> dict:
        from sandbox.hosting.images.activation.models import ActivationContractError
        # The route verifier proves reachability only. It cannot identify the
        # activated runtime generation, so it is never activation authority.
        raise ActivationContractError("edge_incomplete")

    def _v2_receipt(self, **values) -> dict:
        from sandbox.hosting.images.activation.models import (
            ActivationContractError, activation_digest,
        )
        observed = self.observe_plan()
        if observed["route_digest"] != values.get("route_digest"):
            raise ActivationContractError("edge_incomplete")
        body = {"schema_version": 2, **values, "terminal": True}
        return {**body, "receipt_digest": activation_digest(
            "sandbox.hosting.images.generation-bound-edge-receipt.v2", body)}

    def apply_generation_v2(self, **values) -> dict:
        cache_purge_receipt = None
        cache_policy = (self.validated.get("cloudflare") or {}).get("cache_purge") or {}
        if cache_policy.get("on_deploy") is True:
            from sandbox.hosting.edge_cache import build_purge_plan, purge_plan, EdgeCacheError
            durable = None
            if self.activation_repository is not None and self.target_identity is not None:
                state = self.activation_repository.snapshot(self.target_identity)
                active = state.get("active") if isinstance(state, dict) else None
                durable = active.get("edge_result") if isinstance(active, dict) else None
                if isinstance(durable, dict):
                    if (durable.get("request_digest") != values.get("request_digest")
                            or durable.get("generation") != values.get("generation")
                            or durable.get("generation_subject_digest") !=
                            values.get("generation_subject_digest")):
                        raise RuntimeError("edge cache request conflict")
                    if durable.get("terminal") is True:
                        return durable
                    states = {row.get("state") for row in durable.get("zones", [])
                              if isinstance(row, dict)}
                    if states & {"effect_entered", "acknowledged", "acceptance_unknown"}:
                        raise EdgeCacheError("acceptance_unknown")
            request_id = (
                f"host-cache-{self.validated['project']}-{self.validated['environment']}-"
                f"{values['request_digest'].removeprefix('sha256:')[:24]}"
            )
            try:
                purge = build_purge_plan(
                    policy=cache_policy, project=self.validated["project"],
                    environment=self.validated["environment"], request_id=request_id,
                    generation_subject_digest=values.get("generation_subject_digest"),
                    activation_request_digest=values["request_digest"],
                )
                def before_zone(zone):
                    if self._generation_checkpoint is not None:
                        self._generation_checkpoint({
                            "zone": zone["name"], "zone_id": zone["id"],
                            "state": "effect_entered"})
                def after_zone(item):
                    if self._generation_checkpoint is not None:
                        self._generation_checkpoint(item)
                def prepare_zones(zones):
                    if self._generation_checkpoint is not None:
                        for zone in zones:
                            self._generation_checkpoint({
                                "zone": zone["name"], "zone_id": zone["id"],
                                "state": "prepared"})
                cache_purge_receipt = purge_plan(
                    client=cloudflare.Client(), plan=purge,
                    before_zone=before_zone, after_zone=after_zone,
                    prepare_zones=prepare_zones)
            except EdgeCacheError as exc:
                raise RuntimeError(f"edge-cache purge failed ({exc.code})") from None
        receipt = self._v2_receipt(**values, cache_purge_receipt=cache_purge_receipt)
        self.results[(values["request_digest"], values["generation"])] = receipt
        return receipt

    def observe_generation_v2(self, **values) -> dict:
        # Rerun the manifest-derived route observation.  Stored state is only a
        # comparison target; it is not evidence that the edge is ready now.
        retained = self.results.get((values["request_digest"], values["generation"]))
        current = self._v2_receipt(
            **values,
            cache_purge_receipt=(retained or {}).get("cache_purge_receipt")
            if isinstance(retained, dict) else None,
        )
        if (self.validated.get("cloudflare") or {}).get("cache_purge", {}).get("on_deploy") is True \
                and (not isinstance(retained, dict) or retained.get("cache_purge_receipt") is None):
            from sandbox.hosting.images.activation.models import ActivationContractError
            raise ActivationContractError("edge_incomplete")
        if retained is not None and retained != current:
            from sandbox.hosting.images.activation.models import ActivationContractError
            raise ActivationContractError("edge_uncertain")
        return current


def _host_image_machine_bundle(args, plan=None, *, project: str | None = None) -> dict:
    if plan is not None and getattr(getattr(plan, "policy", None),
                                    "schema_version", None) == 2:
        scope = plan.policy.target_scope
    elif plan is not None:
        scope = plan.delivery_identity_projection.target_scope
    else:
        scope = None
    project_name = scope.project if scope is not None else project
    if type(project_name) is not str or not project_name:
        raise ValueError("machine activation policy scope is invalid")
    identity = hashlib.sha256(
        f"{args.remote}\0{project_name}\0{args.environment}".encode()).hexdigest()
    policy_root = Path(RUNTIME_DIR)
    for component in ("hosting", "image-activation", "policies"):
        policy_root = policy_root / component
        directory = policy_root.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() \
                or stat.S_IMODE(directory.st_mode) & 0o077:
            raise ValueError("machine activation policy directory is unsafe")
    path = policy_root / f"{identity}.json"
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() \
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) & 0o077 \
                or before.st_size < 2 or before.st_size > 1024 * 1024:
            raise ValueError("machine activation policy is unsafe")
        data = bytearray()
        while len(data) <= 1024 * 1024:
            chunk = os.read(descriptor, min(65536, 1024 * 1024 + 1 - len(data)))
            if not chunk: break
            data.extend(chunk)
        after = os.fstat(descriptor)
        if len(data) > 1024 * 1024 or (before.st_dev, before.st_ino, before.st_size,
                before.st_mtime_ns, before.st_ctime_ns, before.st_mode, before.st_uid,
                before.st_nlink) != (after.st_dev, after.st_ino, after.st_size,
                after.st_mtime_ns, after.st_ctime_ns, after.st_mode, after.st_uid,
                after.st_nlink):
            raise ValueError("machine activation policy changed during read")
    finally:
        os.close(descriptor)
    from sandbox.hosting.images.plan_set import _load_json_bytes
    raw = _load_json_bytes(bytes(data))
    required_v1 = {"policy", "binding", "rollback_subject", "rollback_grant",
                "compose_files", "compose_project", "configuration_digest",
                "init_data_contract_digest", "edge_required",
                "rollback_grant_public_key"}
    required_v2 = {"schema_version", "compose_snapshot", "rollback_grant",
                   "rollback_grant_public_key", "stage_ledger"}
    if type(raw) is not dict or set(raw) not in {frozenset(required_v1),
                                                 frozenset(required_v2)}:
        raise ValueError("machine activation policy is invalid")
    if set(raw) == required_v2 and (type(raw["schema_version"]) is not int
            or raw["schema_version"] != 2):
        raise ValueError("machine activation policy is invalid")
    return raw


def _host_image_v2_runtime_selector(validated: dict, entry: dict, snapshot) -> dict:
    """Resolve private Compose inputs only from the registered host manifest."""
    home = remote.resolve_sandbox_home(entry)
    if (type(home) is not str or not home.startswith("/")
            or any(character in home for character in ("\0", "\n", "\r"))
            or type(snapshot.target) is not dict
            or set(snapshot.target) != {
                "machine_identity", "target_identity", "daemon_identity"}
            or any(type(value) is not str or not value
                   for value in snapshot.target.values())):
        raise ValueError("registered v2 runtime selector is invalid")
    source_dir = f"{home}/deploy-src/hosts/{validated['project']}"
    runtime_dir = f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}"
    names = validated["compose"]["files"]
    if (type(names) is not list or any(type(name) is not str or not name
            or name.startswith("/") or ".." in Path(name).parts
            or any(character in name for character in ("\0", "\n", "\r"))
            for name in names)):
        raise ValueError("registered Compose manifest files are invalid")
    input_contract = getattr(snapshot, "input_contract", None)
    if input_contract not in (None, "candidate-v1", "candidate-v2"):
        raise ValueError("registered Compose input contract is invalid")
    input_dir = runtime_dir
    if input_contract in ("candidate-v1", "candidate-v2"):
        candidate_id = hashlib.sha256(snapshot.snapshot_id.encode()).hexdigest()
        input_dir = f"{runtime_dir}/activation-inputs/{candidate_id}"
        compose_files = (f"{input_dir}/effective.json",)
    else:
        compose_files = tuple(f"{source_dir}/{name}" for name in names)
        compose_files += (f"{input_dir}/compose.override.yml",)
    if not compose_files:
        raise ValueError("registered Compose manifest has no files")
    return {**({"input_contract": input_contract} if input_contract is not None else {}),
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_digest": snapshot.snapshot_digest,
            "provider_revision": snapshot.provider_revision,
            "target": snapshot.target,
            "compose_files": compose_files,
            "project_name": hosting.compose_project_name(validated),
            "project_directory": input_dir if input_contract in ("candidate-v1", "candidate-v2") else source_dir,
            "environment_file": f"{input_dir}/environment.env",
            "render_digest": snapshot.configuration_digest}


def _host_image_v2_prepare_selector(validated: dict, entry: dict, target: dict,
        snapshot_id: str, provider_revision: str, *, input_contract: str | None = None) -> dict:
    """Resolve registered private inputs before their HMAC snapshot exists."""
    from types import SimpleNamespace
    placeholder = SimpleNamespace(
        snapshot_id=snapshot_id, snapshot_digest=None,
        provider_revision=provider_revision, target=target,
        configuration_digest=None, input_contract=input_contract)
    selector = _host_image_v2_runtime_selector(validated, entry, placeholder)
    selector.pop("snapshot_digest"); selector.pop("render_digest")
    return selector


def _host_image_prepare_candidate_inputs(validated: dict, entry: dict, plan, *,
        snapshot_id: str, activation_state: dict, host_state: dict, remote_name: str,
        configuration_key: bytes, input_contract: str = "candidate-v1") -> None:
    """Prepare private input under the caller's existing image-provision owner."""
    from sandbox.hosting.images.activation.private_inputs import (
        candidate_program, capture_source,
    )

    if input_contract not in ("candidate-v1", "candidate-v2"):
        raise ValueError("candidate input contract is invalid")
    if type(activation_state) is not dict or activation_state.get("active") is not None:
        raise ValueError("active activation forbids candidate preparation")
    revision = plan.policy.source_revision
    if type(revision) is not str or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("signed application revision is invalid")
    if type(snapshot_id) is not str or not snapshot_id.startswith("compose-snapshot/"):
        raise ValueError("candidate snapshot identity is invalid")
    if type(configuration_key) is not bytes or len(configuration_key) != 32:
        raise ValueError("candidate configuration authority is unavailable")
    target_key = hosting.state_key(remote_name, validated)
    recorded = (host_state.get("hosts") or {}).get(target_key) or {}
    port = recorded.get("loopback_port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("candidate preparation requires the registered loopback port")
    home = remote.resolve_sandbox_home(entry)
    if type(home) is not str or not home.startswith("/"):
        raise ValueError("registered runtime directory is invalid")
    source_root = Path(validated["source_root"])
    try:
        manifest = str(Path(validated["manifest_path"]).relative_to(source_root))
    except ValueError:
        raise ValueError("candidate manifest is outside signed source") from None
    # The target owner is held by the caller. Capture registered input under
    # the canonical broker guard; no stage-ledger lock is nested in this guard.
    with personal_secrets.hosting_binding_broker_lock():
        source_files = capture_source(source_root, revision,
                                      tuple(validated["compose"]["files"]), manifest)
        if hosting.validate_manifest(Path(validated["manifest_path"]).parent,
                                     validated["environment"]) != validated:
            raise ValueError("candidate manifest changed before capture")
        values, missing = _secret_status(validated)
        if missing:
            raise ValueError("required candidate secrets are unavailable")
        environment = hosting.render_env_file(validated, values, pushed_commit_sha=revision)
        if capture_source(source_root, revision, tuple(validated["compose"]["files"]), manifest) != source_files:
            raise ValueError("candidate source changed during capture")
    frame = json.dumps({
        "schema_version": 2, "source_files": source_files, "manifest": manifest,
        "source_revision": revision,
        "runtime_directory": f"{home}/runtime/hosts/{validated['project']}/{validated['environment']}",
        "candidate_id": hashlib.sha256(snapshot_id.encode()).hexdigest(),
        "compose_files": validated["compose"]["files"], "environment": environment,
        "compose_override": hosting.compose_override(validated, port),
        "render_contract": {
            "input_contract": input_contract,
            "project_name": hosting.compose_project_name(validated),
            "image_environment": {variable: next(image.image_ref for image in plan.receipt.images
                if image.name == name) for name, variable in plan.policy.activation_environment_bindings},
            "captured_environment": dict(item.split("=", 1) for item in shlex.split(environment)),
            "configuration_key": base64.b64encode(configuration_key).decode("ascii"),
            "expected_services": sorted((*plan.policy.persistent_services, *plan.policy.one_shot_services))}},
        sort_keys=True, separators=(",", ":"))
    if len(frame.encode()) > 16 * 1024 * 1024:
        raise ValueError("candidate private input exceeds bound")
    result = remote.ssh_run(entry, shlex.join(("python3", "-c", candidate_program())),
                            timeout=60, input_data=frame)
    if (getattr(result, "returncode", 1) != 0 or getattr(result, "stderr", "")
            or len(str(getattr(result, "stdout", "")).encode()) > 128):
        raise ValueError("candidate private input preparation refused")
    try:
        response = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise ValueError("candidate private input preparation refused") from None
    if response not in ({"ok": True, "result": "prepared"}, {"ok": True, "result": "replayed"}):
        raise ValueError("candidate private input preparation refused")


def _host_image_target_configuration_key(
        master_key: bytes, machine_identity: str, target_identity: str) -> bytes:
    if type(master_key) is not bytes or len(master_key) != 32 \
            or type(machine_identity) is not str or not machine_identity \
            or type(target_identity) is not str or not target_identity:
        raise ValueError("activation configuration binding key is invalid")
    scope = json.dumps({"machine_identity": machine_identity,
                        "target_identity": target_identity},
                       sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(master_key,
                    b"sandbox-feature-051-target-configuration-key-v1\0" + scope,
                    hashlib.sha256).digest()


def _provision_pairs(values, label: str) -> dict[str, str]:
    result = {}
    for value in values or ():
        if type(value) is not str or value.count("=") != 1:
            raise ValueError(f"{label} is invalid")
        key, item = value.split("=", 1)
        if not key or not item or key in result:
            raise ValueError(f"{label} is invalid")
        result[key] = item
    return result


def _host_image_staging_policy_path(scope_id: str, plan_set_digest: str | None = None) -> Path:
    """Return the owner-only staging policy path for one immutable plan.

    Legacy v1 staging keeps its original target-scoped filename.  V2 plans are
    immutable and may legitimately advance while an earlier failed attempt is
    still retained, so key their local policy by the exact plan digest.  This
    preserves replay for the same plan without letting a stale plan block a
    new one or requiring deletion of retained authority evidence.
    """
    if type(scope_id) is not str or not scope_id:
        raise ValueError("staging policy selector is invalid")
    if plan_set_digest is None:
        name = f"{scope_id}.json"
    else:
        if (type(plan_set_digest) is not str
                or re.fullmatch(r"sha256:[0-9a-f]{64}", plan_set_digest) is None):
            raise ValueError("staging plan digest is invalid")
        name = f"{scope_id}-{plan_set_digest.removeprefix('sha256:')}.json"
    # Resolve at call time so the host-stage command and its isolated tests can
    # honor the same runtime root as the rest of Sandbox's path layer.
    from sandbox.core import _paths
    return _paths.RUNTIME_DIR / "hosting" / "image-staging" / "policies" / name


def _cmd_host_image_forward_review(validated: dict, args) -> None:
    """Read the exact native successor subject without minting any approval."""
    from sandbox.hosting.images.activation.repository import ActivationRepository
    from sandbox.hosting.images.activation.settlement_forward import required_predecessor
    from sandbox.hosting.images.activation.settlement_store import SettlementApprovalStore
    from sandbox.hosting.images.provisioning import (
        _read_owner_only_json, _validate_activation_bundle, target_policy_selector,
    )
    from sandbox.hosting.images.plan_set import VerifiedImagePlanSet, _load_json_bytes, read_stable_file, MAX_V2_DOCUMENT_BYTES
    from sandbox.hosting.images.staging_v2 import StagedImageProofSet
    try:
        target = hosting.state_key(args.remote, validated)
        recovery = RecoveryRepository()
        repository = ActivationRepository(host_state_port=recovery.activation_host_state_port(),
            stage_repository=None, target_mutation_port=recovery.target_mutation_port("image-recover"))
        with repository.operation_transaction(target):
            state = repository.snapshot(target)
            if state["active"] is not None or state["generation"] != args.expected_generation:
                raise ValueError("generation mismatch")
            predecessor = required_predecessor(state)
            if predecessor is None:
                result = {"schema_version": 1, "ok": True, "code": "not_required"}
            else:
                plan = VerifiedImagePlanSet.from_mapping(_load_json_bytes(read_stable_file(
                    Path(args.verified_plan), MAX_V2_DOCUMENT_BYTES)))
                proof = StagedImageProofSet.from_mapping(_load_json_bytes(read_stable_file(
                    Path(args.staged_proof), MAX_V2_DOCUMENT_BYTES)))
                selector = target_policy_selector(args.remote, validated["project"], args.environment)
                bundle = _read_owner_only_json(RUNTIME_DIR / "hosting" / "image-activation" / "policies" / f"{selector}.json")
                snapshot, grant = _validate_activation_bundle(bundle)
                if (snapshot.target != proof.target.as_mapping() or proof.target.target_identity != target
                        or snapshot.plan_set_digest != plan.plan_set_digest
                        or grant.candidate_proof_set_digest != proof.proof_digest
                        or grant.expected_generation != args.expected_generation
                        or snapshot.expires_at <= int(time.time()) or grant.expires_at <= int(time.time())
                        or plan.policy.target_scope.as_mapping() != {"remote": args.remote,
                            "project": validated["project"], "environment": args.environment}):
                    raise ValueError("prepared subject mismatch")
                subject = {"operation": "activate", "target": proof.target.as_mapping(),
                    "request_id": args.request_id, "expected_generation": args.expected_generation,
                    "predecessor_digest": predecessor["terminal_receipt"]["terminal_digest"],
                    "transaction_digest": predecessor["transaction_digest"],
                    "application_revision": plan.receipt.source_sha,
                    "plan_set_digest": plan.plan_set_digest, "proof_set_digest": proof.proof_digest,
                    "compose_snapshot_digest": snapshot.snapshot_digest,
                    "policy_digest": plan.policy.policy_digest, "rollback_grant_digest": grant.grant_digest}
                store = SettlementApprovalStore(RUNTIME_DIR / "hosting" / "image-activation" / "settlements")
                approval = store.find_forward(subject, now=int(time.time()))
                result = {"schema_version": 1, "ok": True,
                    "code": "approved" if approval is not None else "approval_required", "subject": subject,
                    "approval_digest": None if approval is None else approval.approval_digest}
    except (OSError, TypeError, ValueError, RuntimeError):
        result = {"schema_version": 1, "ok": False, "code": "authority_unavailable"}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    if not result["ok"]:
        raise SystemExit(1)


def _cmd_host_image_authority(validated: dict, args) -> None:
    from sandbox.hosting.images.provisioning import (
        read_installed_authority, public_authority_projection, target_policy_selector,
    )
    try:
        selector = target_policy_selector(args.remote, validated["project"], args.environment)
        authority = read_installed_authority(RUNTIME_DIR / "hosting" / "image-activation"
            / "authorities" / f"{selector}.json")
        result = public_authority_projection(authority)
    except (OSError, ValueError, RuntimeError):
        result = {"schema_version": 2, "ok": False, "code": "authority_unavailable"}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    if not result["ok"]:
        raise SystemExit(1)


def _cmd_host_image_provision(cfg: dict, validated: dict, args) -> None:
    """Prepare one dependency-ordered, target-locked v2 machine artifact."""
    from sandbox.transports.remote_hosting_activation import RemoteActivationError

    phase = getattr(args, "provision_phase", None)
    if phase not in {"machine-policy", "stage-bundle", "activation-bundle"}:
        die("host image provision requires --provision-phase; no authority was opened")
    input_contract = getattr(args, "candidate_input_contract", "candidate-v1")
    if input_contract not in ("candidate-v1", "candidate-v2") or (
            input_contract != "candidate-v1" and phase != "activation-bundle"):
        die("candidate input contract applies only to activation-bundle provisioning")
    # Without --confirm, machine-policy provisioning is a read-only plan: it
    # validates the receipt and target and reports what would be installed.
    plan_only = not getattr(args, "confirm", False)
    if plan_only and phase != "machine-policy":
        die("host image provision is protected; pass --confirm after reviewing the exact target")
    selector = hashlib.sha256(
        f"{args.remote}\0{validated['project']}\0{args.environment}".encode()).hexdigest()
    response = {"schema_version": 2, "ok": False, "result_class": "refused",
                "phase": phase, "target_id": hosting.state_key(args.remote, validated),
                "code": "artifact_invalid"}
    try:
        from sandbox.hosting.images.activation.repository import ActivationRepository
        from sandbox.hosting.images.plan_set import (
            MAX_V2_DOCUMENT_BYTES, VerifiedImagePlanSet, _load_json_bytes,
            read_stable_file,
        )
        from sandbox.hosting.images.provisioning import (
            ProvisioningError, SshAgentRollbackSigner, install_owner_only_json,
            read_installed_authority,
            install_owner_only_json_pair,
            prepare_activation_bundle, prepare_machine_policy, prepare_stage_binding,
            prepare_stage_bundle, reuse_owner_only_stage_bundle,
            replace_expired_stage_bundle, install_activation_bundle, reuse_activation_bundle,
        )
        from sandbox.hosting.images.staging_models import HelperIdentity, StagingTarget
        from sandbox.hosting.images.staging_repository import StageRepository
        from sandbox.hosting.images.staging_v2 import StagedImageProofSet
        from sandbox.transports.remote_hosting_activation import RegisteredRemoteActivationTransport
        from sandbox.transports.remote_hosting_images import RegisteredRemoteImageTransport

        target_id = hosting.state_key(args.remote, validated)
        root = RUNTIME_DIR / "hosting"
        if phase == "machine-policy" and not all((args.signed_receipt_directory,
                args.policy_authority_id, args.policy_revision, args.service_image_binding,
                args.activation_environment_binding)):
            raise ValueError("machine policy authority is incomplete")
        if phase == "stage-bundle" and (not all((args.verified_plan,
                args.credential_source_reference, args.credential_expires_at))
                or args.expected_generation is None):
            raise ValueError("broker authority is incomplete")
        if phase == "activation-bundle" and (not all((args.verified_plan,
                args.staged_proof)) or args.expected_generation is None
                or args.snapshot_expires_at is None):
            raise ValueError("activation authority is incomplete")
        use_installed = getattr(args, "use_installed_authority", False)
        explicit_authority = tuple(getattr(args, name, None) for name in (
            "rollback_public_key", "rollback_authority_id",
            "rollback_authority_revision", "compose_provider_revision"))
        if use_installed and (phase != "machine-policy" or any(explicit_authority)):
            raise ValueError("installed authority selection conflicts with explicit authority")
        if phase == "machine-policy" and not use_installed and not all(explicit_authority):
            raise ValueError("machine policy authority is incomplete")
        recovery = RecoveryRepository()
        from contextlib import nullcontext
        with (nullcontext() if plan_only else
              recovery.target_mutation_port("image-provision").target_mutation_transaction(target_id)):
            if phase == "machine-policy":
                receipt_path = Path(args.signed_receipt_directory).expanduser() / "receipt.json"
                receipt = read_stable_file(receipt_path, MAX_V2_DOCUMENT_BYTES)
                checksum = read_stable_file(receipt_path.with_name("receipt.sha256"), 256)
                if checksum != (hashlib.sha256(receipt).hexdigest()
                        + "  receipt.json\n").encode():
                    raise ValueError("release receipt checksum mismatch")
                compose = validated["compose"]
                persistent = tuple(sorted((compose["service"],
                                           *compose.get("background_services", ()))))
                one_shot = tuple(sorted(compose.get("init_services", ())))
                policy = prepare_machine_policy(
                    receipt_bytes=receipt, authority_id=args.policy_authority_id,
                    policy_revision=args.policy_revision,
                    target_scope={"remote": args.remote, "project": validated["project"],
                                  "environment": args.environment},
                    persistent_services=persistent, one_shot_services=one_shot,
                    service_image_bindings=_provision_pairs(
                        args.service_image_binding, "service image binding"),
                    activation_environment_bindings=_provision_pairs(
                        args.activation_environment_binding,
                        "activation environment binding"))
                authority_path = root / "image-activation" / "authorities" / f"{selector}.json"
                if plan_only:
                    policy_identity = policy.policy_digest.removeprefix("sha256:")
                    path = (root / "image-verification" / "policies"
                            / f"{selector}-{policy_identity}.json")
                    response.update(ok=True, result_class="planned", code="planned",
                        receipt_digest=policy.approved_receipt_digest,
                        policy_digest=policy.policy_digest, installed_path=str(path),
                        policy_installed=path.is_file(), authority_path=str(authority_path),
                        authority_source="installed" if use_installed else "explicit",
                        authority_installed=authority_path.is_file())
                elif use_installed:
                    authority = read_installed_authority(authority_path)
                else:
                    signer = SshAgentRollbackSigner(
                        Path(args.rollback_public_key).expanduser(), args.rollback_authority_id)
                    authority = {"schema_version": 2,
                        "rollback_authority_id": args.rollback_authority_id,
                        "rollback_authority_revision": args.rollback_authority_revision,
                        "rollback_public_key_path": str(signer.path),
                        "rollback_public_key": signer.public_key,
                        "compose_provider_revision": args.compose_provider_revision}
                if not plan_only:
                    policy_identity = policy.policy_digest.removeprefix("sha256:")
                    path = (root / "image-verification" / "policies"
                            / f"{selector}-{policy_identity}.json")
                    authority_disposition, disposition = install_owner_only_json_pair((
                        (authority_path, authority), (path, policy.as_mapping())))
                    response.update(ok=True, result_class=disposition, code="prepared",
                        receipt_digest=policy.approved_receipt_digest,
                        policy_digest=policy.policy_digest, installed_path=str(path),
                        authority_path=str(authority_path),
                        authority_result_class=authority_disposition)
            else:
                if not args.verified_plan:
                    raise ValueError("verified plan is required")
                plan = VerifiedImagePlanSet.from_mapping(_load_json_bytes(read_stable_file(
                    Path(args.verified_plan).expanduser(), MAX_V2_DOCUMENT_BYTES)))
                scope = plan.policy.target_scope
                if (scope.remote, scope.project, scope.environment) != (
                        args.remote, validated["project"], args.environment):
                    raise ValueError("verified plan target changed")
                helper_path = Path(__file__).parents[1] / "hosting" / "images" / "staging_helper.py"
                helper_digest = "sha256:" + hashlib.sha256(helper_path.read_bytes()).hexdigest()
                # Bind the remote helper to the revision that actually owns
                # its source file. Controller-only changes must not make an
                # unchanged installed staging helper look like a new runtime.
                revision = subprocess.run(("git", "log", "-1", "--format=%H", "--",
                    str(helper_path.relative_to(Path(__file__).parents[2]))),
                    cwd=Path(__file__).parents[2],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=True,
                    env={"PATH": "/usr/bin:/bin:/usr/local/bin", "LANG": "C"}).stdout.strip()
                helper = HelperIdentity(helper_digest, "sandbox-image-stage-helper-v2", revision,
                    "systemd-cgroup-v2-batch-stage-v2")
                machine = _authenticated_machine_identity(args.remote, allow_partial=True)
                observed = RegisteredRemoteImageTransport().observe_authority(args.remote, helper)
                target = StagingTarget(machine, target_id, observed["daemon_identity"])
                response["target"] = target.as_mapping()
                if phase == "stage-bundle":
                    stage = StageRepository()
                    activation = ActivationRepository(
                        host_state_port=recovery.activation_host_state_port(),
                        stage_repository=stage,
                        target_mutation_port=recovery.target_mutation_port("activate"))
                    activation_generation = activation.snapshot_under_target_mutation(
                        target_id)["generation"]
                    if args.expected_generation != activation_generation:
                        raise ProvisioningError("generation_mismatch")
                    from sandbox.isolation.credential_resolver import SecretReferenceResolver
                    from sandbox.config.secrets import normalize_secret_config
                    from sandbox.secrets.sources import SourceRegistry
                    from sandbox.secrets.writer import load_revision_key
                    secrets = normalize_secret_config({"root": validated["project_root"],
                        "secrets": cfg.get("secrets", {})})["sources"]
                    registry = SourceRegistry(
                        validated["project_root"], secrets,
                        personal_path=personal_secrets.secret_file(),
                        project_scope=validated["project_root"],
                    )
                    source_alias = args.credential_source_reference.split("/", 1)[0]
                    source_descriptor = secrets.get(source_alias)
                    owner = (source_descriptor.get("owner")
                        if isinstance(source_descriptor, dict)
                        and isinstance(source_descriptor.get("owner"), str)
                        else registry.policy(source_alias).scope)
                    resolver = SecretReferenceResolver(registry, owner=owner)
                    revision_key = load_revision_key(RUNTIME_DIR / "secrets" / "revision.key")
                    path = _host_image_staging_policy_path(
                        selector, plan.plan_set_digest)
                    with stage.policy_provisioning_snapshot(target_id) as (
                            stage_generation, stage_ledger_revision):
                        binding = prepare_stage_binding(
                            plan=plan, target=target, machine_identity=machine,
                            source_reference=args.credential_source_reference,
                            expires_at=args.credential_expires_at, owner=owner)
                        credential_revision = resolver.observe_reference_revision(
                            binding, revision_key=revision_key)
                        bundle = reuse_owner_only_stage_bundle(
                            path, plan=plan, target=target, helper=helper,
                            machine_identity=machine,
                            source_reference=args.credential_source_reference, owner=owner,
                            credential_reference_revision=credential_revision,
                            secret_sources=secrets)
                        if bundle is None:
                            bundle = prepare_stage_bundle(
                                plan=plan, target=target, helper=helper, binding=binding,
                                credential_reference_revision=credential_revision,
                                secret_sources=secrets)
                            try:
                                disposition = install_owner_only_json(path, bundle)
                            except ProvisioningError as exc:
                                if exc.code != "conflict":
                                    raise
                                disposition = replace_expired_stage_bundle(path, bundle)
                        else:
                            disposition = "replayed"
                    response.update(ok=True, result_class=disposition, code="prepared",
                        plan_set_digest=plan.plan_set_digest,
                        staging_policy_digest=bundle["policy"]["policy_digest"],
                        stage_generation=stage_generation,
                        stage_ledger_revision=stage_ledger_revision,
                        activation_generation=activation_generation,
                        installed_path=str(path))
                else:
                    proof = StagedImageProofSet.from_mapping(_load_json_bytes(read_stable_file(
                        Path(args.staged_proof).expanduser(), MAX_V2_DOCUMENT_BYTES)))
                    if proof.target != target:
                        raise ValueError("staged target changed")
                    stage = StageRepository(); record = stage.record_status(target_id, proof.request_id)
                    if type(record) is not dict:
                        raise ValueError("stage ledger evidence is unavailable")
                    retained = stage.lookup(target_id, proof.request_id)
                    if (getattr(retained, "ok", None) is not True
                            or getattr(retained, "proof", None) != proof):
                        raise ValueError("retained stage proof changed")
                    activation = ActivationRepository(
                        host_state_port=recovery.activation_host_state_port(),
                        stage_repository=stage,
                        target_mutation_port=recovery.target_mutation_port("activate"))
                    # The provisioning command already owns the target through
                    # the image-provision capability.  Reacquiring the
                    # activation lock here uses a separate file descriptor and
                    # deadlocks until the bounded lock timeout, surfacing as
                    # the opaque artifact_invalid refusal.  Read the nested
                    # activation state through the under-lock port instead.
                    state = activation.snapshot_under_target_mutation(target_id)
                    generation = state["generation"]
                    if args.expected_generation != generation:
                        raise ValueError("activation generation changed")
                    if state.get("active") is not None:
                        raise ValueError("active activation forbids candidate preparation")
                    current = state.get("current")
                    current_digest = (current.get("generation_digest")
                                      if type(current) is dict else "sha256:" + "0" * 64)
                    authority_path = root / "image-activation" / "authorities" / f"{selector}.json"
                    signer_config = read_installed_authority(authority_path)
                    snapshot_subject = f"{target_id}\0{plan.plan_set_digest}\0{proof.proof_digest}\0{generation}"
                    if input_contract == "candidate-v2":
                        snapshot_subject = "candidate-v2\0" + snapshot_subject
                    snapshot_id = "compose-snapshot/" + hashlib.sha256(snapshot_subject.encode()).hexdigest()
                    provider_revision = signer_config["compose_provider_revision"]
                    path = root / "image-activation" / "policies" / f"{selector}.json"
                    bundle = reuse_activation_bundle(path, plan=plan, proof=proof,
                        current_generation=generation, current_generation_digest=current_digest,
                        stage_ledger_revision=record["ledger_revision"], snapshot_id=snapshot_id,
                        provider_revision=provider_revision,
                        authority_id=signer_config["rollback_authority_id"],
                        authority_revision=signer_config["rollback_authority_revision"],
                        public_key=signer_config["rollback_public_key"], input_contract=input_contract)
                    if bundle is not None:
                        from sandbox.hosting.images.activation.private_inputs import capture_source
                        source_root = Path(validated["source_root"])
                        capture_source(source_root, plan.policy.source_revision,
                            tuple(validated["compose"]["files"]),
                            str(Path(validated["manifest_path"]).relative_to(source_root)))
                        disposition = "replayed"
                    else:
                        registered_entry = host_target(args.remote)
                        key, _version = personal_secrets.hosting_binding_key(create=False)
                        scoped_key = _host_image_target_configuration_key(key, machine, target_id)
                        _host_image_prepare_candidate_inputs(validated, registered_entry, plan,
                            snapshot_id=snapshot_id, activation_state=state,
                            host_state=recovery.load(), remote_name=args.remote, configuration_key=scoped_key,
                            input_contract=input_contract)
                        prepare_selector = _host_image_v2_prepare_selector(
                            validated, registered_entry, target.as_mapping(),
                            snapshot_id, provider_revision, input_contract=input_contract)
                        transport = RegisteredRemoteActivationTransport(
                            argv_runner=_host_image_argv_runner(
                                host_target(args.remote),
                                compose_snapshot_provider=prepare_selector),
                            target_identity_observer=lambda: {
                                "machine_identity": machine, "target_identity": target_id},
                            configuration_binding_key=scoped_key)
                        images = {row["service"]: row["image_ref"]
                                  for row in plan.as_mapping()["service_image_bindings"]
                                  if row["kind"] == "persistent"}
                        by_image = {row["image"]: row["environment_variable"]
                                    for row in plan.as_mapping()["activation_environment_bindings"]}
                        env_bindings = {by_image[row["image"]]: row["image_ref"]
                            for row in plan.as_mapping()["service_image_bindings"]
                            if row["kind"] == "persistent"}
                        configuration_digest = transport.prepare_compose_snapshot_v2(
                            compose_files=prepare_selector["compose_files"],
                            project_name=prepare_selector["project_name"],
                            selected_services=plan.policy.persistent_services,
                            allowed_services=(plan.policy.persistent_services
                                              + plan.policy.one_shot_services),
                            service_image_bindings=images, environment_bindings=env_bindings,
                            target=target.as_mapping(), snapshot_id=snapshot_id,
                            provider_revision=provider_revision, input_contract=input_contract)
                        init_contract = transport.prepared_init_contract_v2(plan=plan,
                            initializer_order=tuple(validated["compose"]["init_services"]))
                        signer = SshAgentRollbackSigner(
                            Path(signer_config["rollback_public_key_path"]).expanduser(),
                            signer_config["rollback_authority_id"])
                        if signer.public_key != signer_config["rollback_public_key"]:
                            raise ValueError("rollback public key changed")
                        bundle = prepare_activation_bundle(plan=plan, proof=proof,
                            stage_record=record, stage_ledger_revision=record["ledger_revision"],
                            current_generation=generation,
                            current_generation_digest=current_digest, target=target.as_mapping(),
                            configuration_digest=configuration_digest, snapshot_id=snapshot_id,
                            provider_revision=provider_revision,
                            snapshot_expires_at=args.snapshot_expires_at,
                            authority_revision=signer_config["rollback_authority_revision"],
                            signer=signer, grant_ttl_seconds=args.grant_ttl_seconds,
                            input_contract=input_contract, init_contract=init_contract)
                        disposition = install_activation_bundle(path, bundle)
                    response.update(ok=True, result_class=disposition, code="prepared",
                        plan_set_digest=plan.plan_set_digest,
                        proof_set_digest=proof.proof_digest,
                        compose_snapshot_digest=bundle["compose_snapshot"]["snapshot_digest"],
                        rollback_grant_digest=bundle["rollback_grant"]["grant_digest"],
                        stage_generation=proof.staging_generation,
                        stage_ledger_revision=record["ledger_revision"],
                        activation_generation=generation, installed_path=str(path),
                        snapshot_expires_at=bundle["compose_snapshot"]["expires_at"],
                        grant_expires_at=bundle["rollback_grant"]["expires_at"])
    except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        response["code"] = getattr(exc, "code", "artifact_invalid")
        response["phase"] = getattr(args, "provision_phase", None)
        detail = getattr(exc, "detail", None)
        if isinstance(detail, str) and detail:
            response["detail"] = detail
        elif not hasattr(exc, "code"):
            response["detail"] = f"unclassified:{type(exc).__name__}"
        # Preserve the public refusal code while exposing only fixed adapter
        # reasons. Never forward arbitrary exception messages or remote output.
        if isinstance(exc, RemoteActivationError) and str(exc) in {
                "topology_mismatch", "runtime_mismatch", "local_image_mismatch",
                "init_mismatch", "effect_unknown"}:
            response["reason"] = str(exc)
    print(json.dumps(response, sort_keys=True, separators=(",", ":")))
    if response["ok"] is not True: raise SystemExit(1)


def _host_image_v2_recovery_observation(state: dict, transport, intent: dict):
    """Take one fresh v2 read and classify it against retained state only."""
    from sandbox.hosting.images.activation.v2_repository import (
        activation_recovery_projection,
    )
    from sandbox.hosting.recovery.policy import classify_activation_transition

    snapshot = intent["compose_snapshot"]
    services = tuple(snapshot["selected_services"])
    config_hashes = {row["service"]: row["compose_config_hash"]
                     for row in intent["compose_projection"]}
    images = {row["name"]: row for row in intent["images"]}
    image_identities = {
        row["service"]: {
            "image_ref": images[row["image"]]["image_ref"],
            "config_digest": images[row["image"]]["config_digest"],
            "local_image_id": images[row["image"]]["local_image_id"],
        }
        for row in intent["service_image_bindings"]
    }
    active = state.get("active") or {}
    allow_empty_genesis = (state.get("generation") == 0
        and state.get("current") is None and state.get("previous") is None
        and active.get("starting_generation") == 0
        and active.get("operation") == "activate"
        and active.get("effect_entered") is True)
    observed = transport.observe_running_v2(
        target=intent["target"], services=services,
        compose_project=intent["compose_project"],
        topology_digest=intent["topology_digest"],
        compose_config_hashes=config_hashes,
        snapshot_digest=snapshot["snapshot_digest"], image_identities=image_identities,
        allow_empty_genesis=allow_empty_genesis)
    rows = observed["services"]
    projection = activation_recovery_projection(
        state, observed_services=rows)
    probe = {"target_epoch_start": observed["target_epoch_start"],
        "target_epoch_end": observed["target_epoch_end"],
        "target_identity_start": observed["target_identity_start"],
        "target_identity_end": observed["target_identity_end"],
        "runtime_epoch_start": observed["runtime_epoch_start"],
        "runtime_epoch_end": observed["runtime_epoch_end"],
        "generation_digest": projection.new_generation_digest,
        "services": rows}
    if classify_activation_transition(projection, probe).classification != "exact_new":
        probe["generation_digest"] = projection.prior_generation_digest
        if classify_activation_transition(projection, probe).classification != "exact_prior":
            probe["generation_digest"] = None
    return classify_activation_transition(projection, probe)


def _host_image_argv_runner(entry, *, compose_snapshot_provider: dict | None = None):
    def invoke(*, argv, environment, private_environment, private_environment_source,
               redact_environment_keys, timeout_seconds, max_output_bytes):
        allowed = {"PATH", "LANG", "LC_ALL"}
        allowed.update(name for name in environment if name.startswith("SANDBOX_ACTIVATION_IMAGE_"))
        allowed.update(name for name in environment
                       if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name))
        if set(environment) - allowed:
            raise ValueError("activation subprocess environment is not closed")
        if type(private_environment) is not dict or any(
                re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key) is None
                or type(value) is not str for key, value in private_environment.items()):
            raise ValueError("activation private input is invalid")
        if type(private_environment_source) is not dict \
                or (redact_environment_keys is not None and type(redact_environment_keys) is not tuple):
            raise ValueError("activation private source is invalid")
        if private_environment_source:
            init_fields = {"compose_files", "project_name", "project_directory", "environment",
                           "render_digest", "runtime_epoch", "service", "keys"}
            effect_fields = {"kind", "compose_files", "project_name", "project_directory",
                             "environment", "render_digest", "runtime_epoch", "services"}
            v2_common = {"kind", "snapshot_id", "snapshot_digest",
                         "provider_revision", "target"}
            if "input_contract" in private_environment_source:
                if private_environment_source["input_contract"] not in ("candidate-v1", "candidate-v2"):
                    raise ValueError("activation private source is invalid")
                v2_common.add("input_contract")
            v2_prepare = v2_common - {"snapshot_digest"}
            v2_effect = v2_common | {"services", "render_digest", "topology_digest"}
            v2_observe = v2_effect | {"compose_config_hashes", "image_identities"}
            v2_graph = v2_common | {"action", "subject", "container_identity", "execution_contract", "render_digest", "image_identities"}
            source_fields = set(private_environment_source)
            is_v2 = frozenset(source_fields) in {
                frozenset(v2_prepare), frozenset(v2_common),
                frozenset(v2_effect), frozenset(v2_observe), frozenset(v2_graph)}
            if is_v2:
                kind = private_environment_source.get("kind")
                expected_fields = ({"compose_prepare_v2": v2_prepare,
                                    "compose_snapshot_v2": v2_common,
                                    "compose_replace_v2": v2_effect,
                                    "compose_observe_v2": v2_observe, "compose_graph_v2": v2_graph}).get(kind)
                provider = compose_snapshot_provider
                if expected_fields != source_fields or type(provider) is not dict \
                        or any(private_environment_source.get(name) != provider.get(name)
                               for name in ("snapshot_id", "snapshot_digest",
                                            "provider_revision", "target", "input_contract")):
                    raise ValueError("activation private source is invalid")
                if (type(private_environment_source["snapshot_id"]) is not str
                        or not private_environment_source["snapshot_id"].startswith(
                            "compose-snapshot/")
                        or type(private_environment_source["provider_revision"]) is not str
                        or (kind != "compose_prepare_v2" and re.fullmatch(
                            r"sha256:[0-9a-f]{64}",
                            private_environment_source["snapshot_digest"] or "") is None)
                        or type(private_environment_source["target"]) is not dict
                        or set(private_environment_source["target"]) != {
                            "machine_identity", "target_identity", "daemon_identity"}):
                    raise ValueError("activation private source is invalid")
                if kind in {"compose_replace_v2", "compose_observe_v2"} and (
                        type(private_environment_source["services"]) not in {list, tuple}
                        or not private_environment_source["services"]
                        or re.fullmatch(r"sha256:[0-9a-f]{64}",
                                        private_environment_source["render_digest"] or "") is None
                        or re.fullmatch(r"sha256:[0-9a-f]{64}",
                                        private_environment_source["topology_digest"] or "") is None):
                    raise ValueError("activation private source is invalid")
                if kind == "compose_replace_v2" and private_environment_source.get("input_contract") == "candidate-v2":
                    raise ValueError("candidate-v2 requires graph-owned private file preparation")
                if kind == "compose_graph_v2":
                    from sandbox.hosting.images.activation.v2_models import InitExecutionContractV2
                    from sandbox.hosting.images.activation.execution_state import ExecutionProgressV2
                    from sandbox.hosting.images.activation.execution_runner import execution_step_subject
                    contract = InitExecutionContractV2.from_mapping(private_environment_source["execution_contract"])
                    subject = private_environment_source["subject"]
                    if (contract.graph is None or type(subject) is not dict
                            or private_environment_source.get("input_contract") not in ("candidate-v1", "candidate-v2")
                            or tuple(argv) != ("sandbox-activation-execute-graph-v2",)):
                        raise ValueError("activation private source is invalid")
                    progress = ExecutionProgressV2.create(graph=contract.graph,
                        request_digest=subject.get("request_digest"),
                        snapshot_digest=private_environment_source["snapshot_digest"])
                    expected = execution_step_subject(progress=progress, contract=contract, index=subject.get("step_index"))
                    if subject != expected:
                        raise ValueError("activation private source is invalid")
                    action = private_environment_source["action"]
                    identity = private_environment_source["container_identity"]
                    if subject["kind"] == "initializer":
                        declaration = next(row for row in contract.declarations if row.service == subject["services"][0])
                        allowed_actions = {"create", "inspect", "start", "wait", "cleanup"}
                        expected_timeout = declaration.timeout_seconds
                        if (declaration.target != private_environment_source["target"]
                                or declaration.snapshot_id != private_environment_source["snapshot_id"]
                                or declaration.configuration_digest != provider.get("render_digest")
                                or (action == "create" and identity is not None)
                                or (action != "create" and (type(identity) is not str
                                    or re.fullmatch(r"[0-9a-f]{64}", identity) is None))):
                            raise ValueError("activation private source is invalid")
                    else:
                        allowed_actions = {"replace", "ready"}
                        expected_timeout = contract.graph.readiness_timeout_seconds
                        if identity is not None:
                            raise ValueError("activation private source is invalid")
                    if (type(action) is not str or action not in allowed_actions
                            or type(timeout_seconds) is not int or timeout_seconds != expected_timeout
                            or private_environment_source["render_digest"] != provider.get("render_digest")):
                        raise ValueError("activation private source is invalid")
                if kind in {"compose_observe_v2", "compose_graph_v2"}:
                    identities = private_environment_source["image_identities"]
                    services = (private_environment_source["services"] if kind == "compose_observe_v2"
                        else tuple(name for group in (*contract.graph.prerequisite_groups, *contract.graph.consumer_groups)
                                   for name in group))
                    if type(identities) is not dict or set(identities) != set(services):
                        raise ValueError("activation private source is invalid")
                    for identity in identities.values():
                        if (type(identity) is not dict
                                or set(identity) != {"image_ref", "config_digest", "local_image_id"}
                                or type(identity["image_ref"]) is not str
                                or re.fullmatch(r"[a-z0-9.]+/[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}", identity["image_ref"]) is None
                                or type(identity["config_digest"]) is not str
                                or re.fullmatch(r"sha256:[0-9a-f]{64}", identity["config_digest"]) is None
                                or type(identity["local_image_id"]) is not str
                                or (identity["local_image_id"] != identity["image_ref"]
                                    and re.fullmatch(r"sha256:[0-9a-f]{64}", identity["local_image_id"]) is None)
                                or identity["local_image_id"] not in {
                                    identity["config_digest"], identity["image_ref"],
                                    identity["image_ref"].rsplit("@", 1)[-1]}):
                            raise ValueError("activation private source is invalid")
                trusted = {"compose_files", "project_name", "project_directory",
                           "environment_file", "render_digest"}
                provider_fields = ((v2_prepare - {"kind"}) | (trusted - {"render_digest"})
                    if kind == "compose_prepare_v2" else (v2_common - {"kind"}) | trusted)
                if set(provider) != provider_fields \
                        or type(provider["compose_files"]) is not tuple \
                        or not provider["compose_files"] \
                        or any(type(path) is not str or not path.startswith("/")
                               or any(character in path for character in ("\0", "\n", "\r"))
                               for path in provider["compose_files"]) \
                        or type(provider["project_directory"]) is not str \
                        or not provider["project_directory"].startswith("/") \
                        or type(provider["environment_file"]) is not str \
                        or not provider["environment_file"].startswith("/") \
                        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",
                                        provider["project_name"] or "") is None \
                        or (kind != "compose_prepare_v2" and re.fullmatch(
                            r"sha256:[0-9a-f]{64}",
                            provider["render_digest"] or "") is None):
                    raise ValueError("activation private source is invalid")
                selected_trusted = (trusted - {"render_digest"}
                                    if kind == "compose_prepare_v2" else trusted)
                private_environment_source = {**private_environment_source,
                    **{name: provider[name] for name in selected_trusted},
                    "environment": dict(environment)}
            elif set(private_environment_source) not in {frozenset(init_fields), frozenset(effect_fields)} \
                    or type(private_environment_source["compose_files"]) not in {list, tuple} \
                    or type(private_environment_source["project_name"]) is not str \
                    or type(private_environment_source["project_directory"]) is not str \
                    or type(private_environment_source["environment"]) is not dict \
                    or re.fullmatch(r"sha256:[0-9a-f]{64}",
                                    private_environment_source["render_digest"]) is None:
                raise ValueError("activation private source is invalid")
            if not is_v2 and (type(private_environment_source["runtime_epoch"]) is not str \
                    or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}",
                                    private_environment_source["runtime_epoch"]) is None):
                raise ValueError("activation private source is invalid")
            if is_v2:
                pass
            elif set(private_environment_source) == effect_fields:
                private_source_type = private_environment_source["kind"]
                if private_source_type != "compose_replace_v1" \
                        or type(private_environment_source["services"]) not in {list, tuple} \
                        or not private_environment_source["services"]:
                    raise ValueError("activation private source is invalid")
            elif type(private_environment_source["service"]) is not str \
                    or type(private_environment_source["keys"]) not in {list, tuple}:
                raise ValueError("activation private source is invalid")
        frame = json.dumps({"environment": {**environment, **private_environment},
                            "redact": list(private_environment.values()),
                            "source": private_environment_source,
                            "timeout_seconds": timeout_seconds,
                            "redact_keys": (None if redact_environment_keys is None
                                            else list(redact_environment_keys))},
                           sort_keys=True, separators=(",", ":"))
        if len(frame.encode()) > 1024 * 1024:
            raise ValueError("activation private input exceeds bound")
        from sandbox.hosting.images.activation.private_inputs import retained_secret_program
        from sandbox.hosting.images.activation.private_graph import private_graph_program
        program = "\n".join((
            "import base64,hashlib,hmac,json,os,re,stat,subprocess,sys",
            retained_secret_program(),
            private_graph_program(),
            "def public_projection(c):",
            " out={'services':{}};services=c.get('services',{})",
            " if not isinstance(services,dict):services={}",
            " for name,svc in services.items():",
            "  if not isinstance(svc,dict):out['services'][name]={'invalid':True};continue",
            "  env=svc.get('environment');deps=svc.get('depends_on');labels=svc.get('labels')",
            "  if deps is None:deps={}",
            "  image=svc.get('image');image=image if isinstance(image,str) and re.fullmatch(r'[a-z0-9.]+/[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}',image) else None",
            "  pull=svc.get('pull_policy');pull=pull if pull in ('never','missing-refused') else None",
            "  platform=svc.get('platform');platform=platform if isinstance(platform,str) and re.fullmatch(r'[a-z0-9]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?',platform) else None",
            "  topology=labels.get('org.sandbox.application-topology.v1') if isinstance(labels,dict) else None;topology=topology if isinstance(topology,str) and re.fullmatch(r'sha256:[0-9a-f]{64}',topology) else None",
            "  out['services'][name]={'image':image,'build':None if svc.get('build') is None else {'present':True},'pull_policy':pull,'platform':platform,'depends_on':{key:{} for key in deps} if isinstance(deps,dict) else {'__invalid__':{}},'labels':{'org.sandbox.application-topology.v1':topology},'x-sandbox-environment-keys':sorted(env) if isinstance(env,dict) else []}",
            "  if s and s.get('input_contract') in ('candidate-v1','candidate-v2') and isinstance(deps,dict):",
            "   out['services'][name]['depends_on']={key:{'condition':(value.get('condition','service_started') if isinstance(value,dict) and value.get('required',True) is True and value.get('condition','service_started') in ('service_started','service_healthy','service_completed_successfully') else None)} for key,value in deps.items()}",
            " out['x-sandbox-has-configs']=bool(c.get('configs'))",
            " out['x-sandbox-has-secrets']=bool(c.get('secrets'))",
            " networks=c.get('networks',{})",
            " out['x-sandbox-has-external-networks']=not isinstance(networks,dict) or any(not isinstance(item,dict) or item.get('external') not in (None,False) for item in networks.values())",
            " return out",
            "def strings(v):",
            " if isinstance(v,str):return [v]",
            " if isinstance(v,dict):return [item for key,value in v.items() for item in (([key] if isinstance(key,str) else [])+strings(value))]",
            " if isinstance(v,list):return [item for value in v for item in strings(value)]",
            " return []",
            "p=json.load(sys.stdin);e=p['environment'];s=p['source'];command_timeout=max(1,min(int(p['timeout_seconds']),3600 if s.get('kind')=='compose_graph_v2' else 300))",
            "encoded_key=e.pop('SANDBOX_ACTIVATION_CONFIGURATION_HMAC_KEY',None)",
            "try:configuration_key=base64.b64decode(encoded_key,validate=True) if encoded_key else None",
            "except Exception:configuration_key=None",
            "if configuration_key is not None and len(configuration_key)!=32:configuration_key=None",
            "def configuration_identity(raw,v2=False):",
            " material=b''",
            " if v2 and s.get('input_contract') in ('candidate-v1','candidate-v2') and not list_profiles:",
            "  material=b'\\0'+json.dumps(retained_secret_material(json.loads(raw),s['project_directory']),sort_keys=True,separators=(',',':')).encode()",
            " domain=(b'sandbox-hosting-private-compose-render.candidate-v2\\0' if v2 and s.get('input_contract')=='candidate-v2' else b'sandbox-hosting-private-compose-render.v2\\0' if v2 else b'sandbox-feature-051-compose-v1\\0')",
            " return 'sha256:'+hmac.new(configuration_key,domain+raw+material,hashlib.sha256).hexdigest()",
            "def config_hash_identity(name,value):",
            " if not isinstance(name,str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name) is None or not isinstance(value,str) or re.fullmatch(r'[0-9a-f]{64}',value) is None:raise ValueError('compose_config_hash_unavailable')",
            " return 'sha256:'+hmac.new(configuration_key,b'sandbox-feature-051-compose-config-hash-v1\\0'+name.encode()+b'\\0'+value.encode(),hashlib.sha256).hexdigest()",
            "def compose_hashes(raw,c):",
            " a=sys.argv[2:];directory=a[a.index('--project-directory')+1];project=a[a.index('--project-name')+1]",
            " base=['docker','compose','--file','-','--project-directory',directory,'--project-name',project]",
            " out={}",
            " for name in sorted(c.get('services',{})):",
            "  h=subprocess.run(base+['config','--hash',name],env=e,input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  parts=h.stdout.decode().strip().split()",
            "  if h.returncode!=0 or h.stderr or len(parts)!=2 or parts[0]!=name or re.fullmatch(r'[0-9a-f]{64}',parts[1]) is None:raise ValueError('compose_config_hash_unavailable')",
            "  out[name]=config_hash_identity(name,parts[1])",
            " return out",
            "def observe_running(project,names):",
            " if configuration_key is None:raise ValueError('configuration_binding_unavailable')",
            " identities=s.get('image_identities')",
            " if identities is not None and (not isinstance(identities,dict) or set(identities)!=set(names)):raise ValueError('runtime_mismatch')",
            " p=subprocess.run(['docker','ps','--filter','label=com.docker.compose.project='+project,'--format','{{.ID}}'],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            " if p.returncode!=0 or p.stderr:raise ValueError('runtime_mismatch')",
            " out=[]",
            " container_ids=p.stdout.decode().split()",
            " if len(container_ids)>len(names):raise ValueError('runtime_mismatch')",
            " for container_id in container_ids:",
            "  x=subprocess.run(['docker','inspect',container_id],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  try:raw=json.loads(x.stdout)[0]",
            "  except Exception:raise ValueError('runtime_mismatch')",
            "  cfg=raw.get('Config') or {};labels=cfg.get('Labels') or {};name=labels.get('com.docker.compose.service')",
            "  if x.returncode!=0 or x.stderr or labels.get('com.docker.compose.project')!=project or name not in names:raise ValueError('runtime_mismatch')",
            "  if s.get('input_contract')=='candidate-v2':",
            "   secret_command,_=graph_command_port(e,min(command_timeout,60))",
            "   def secret_inspect(identity):",
            "    rows=json.loads(secret_command(['docker','inspect',identity]))",
            "    if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict):raise ValueError('runtime_mismatch')",
            "    return rows[0]",
            "   mounts=secret_file_mounts(c,name,retained_secret_material(c,s['project_directory']))",
            "   verify_container_secret_files(container_id,mounts,secret_command,secret_inspect)",
            "  image_id=raw.get('Image');expected_identity=identities.get(name) if isinstance(identities,dict) else None",
            "  if not isinstance(image_id,str) or (expected_identity is not None and cfg.get('Image')!=expected_identity.get('image_ref')):raise ValueError('runtime_mismatch')",
            "  ii=subprocess.run(['docker','image','inspect',image_id],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  try:ir=json.loads(ii.stdout)[0]",
            "  except Exception:raise ValueError('runtime_mismatch')",
            "  if ii.returncode!=0 or ii.stderr or ir.get('Id')!=image_id:raise ValueError('runtime_mismatch')",
            "  repo_digests=ir.get('RepoDigests')",
            "  manifest_digest=expected_identity['image_ref'].rsplit('@',1)[-1] if expected_identity is not None else None",
            "  if expected_identity is not None and (not isinstance(repo_digests,list) or repo_digests.count(expected_identity['image_ref'])!=1 or image_id not in (expected_identity['config_digest'],expected_identity['image_ref'],manifest_digest)):raise ValueError('runtime_mismatch')",
            "  config_digest=expected_identity['config_digest'] if expected_identity is not None else image_id",
            "  platform={'os':ir.get('Os'),'architecture':ir.get('Architecture')}",
            "  if ir.get('Variant'):platform['variant']=ir['Variant']",
            "  out.append({'service':name,'runtime_identity':raw.get('Id'),'compose_project':project,'declared_image':cfg.get('Image'),'repository_digest':cfg.get('Image'),'local_image_id':image_id,'config_digest':config_digest,'platform':platform,'topology_identity':labels.get('org.sandbox.application-topology.v1'),'compose_config_hash':config_hash_identity(name,labels.get('com.docker.compose.config-hash')),'healthy':(raw.get('State') or {}).get('Health',{}).get('Status')=='healthy'})",
            " return out",
            "vals=[];render=None;environment_fd=None;environment_before=None;list_profiles=False",
            "if s:",
            " if configuration_key is None:sys.stderr.write('configuration_binding_unavailable');sys.exit(91)",
            " e.update(s['environment'])",
            " v2=s.get('kind') in ('compose_prepare_v2','compose_snapshot_v2','compose_replace_v2','compose_observe_v2','compose_graph_v2')",
            " if s.get('input_contract')=='candidate-v2':",
            "  try:secret_environment=retained_candidate_secret_environment(s['project_directory'])",
            "  except Exception:sys.stderr.write('compose_secret_unavailable');sys.exit(91)",
            "  if set(secret_environment)&set(e):sys.stderr.write('compose_secret_environment_conflict');sys.exit(91)",
            "  e.update(secret_environment);vals.extend(secret_environment.values())",
            " if v2:",
            "  flags=os.O_RDONLY|getattr(os,'O_CLOEXEC',0)|getattr(os,'O_NOFOLLOW',0)",
            "  try:environment_fd=os.open(s['environment_file'],flags)",
            "  except Exception:sys.stderr.write('compose_environment_unavailable');sys.exit(91)",
            "  environment_before=os.fstat(environment_fd)",
            "  if not stat.S_ISREG(environment_before.st_mode) or environment_before.st_uid!=os.geteuid() or environment_before.st_nlink!=1 or stat.S_IMODE(environment_before.st_mode)&0o077 or environment_before.st_size>1048576:sys.stderr.write('compose_environment_unsafe');sys.exit(91)",
            "  private_raw=os.read(environment_fd,environment_before.st_size+1)",
            "  if len(private_raw)!=environment_before.st_size:sys.stderr.write('compose_environment_changed');sys.exit(91)",
            "  os.lseek(environment_fd,0,os.SEEK_SET)",
            "  for line in private_raw.decode('utf-8','strict').splitlines():",
            "   item=line.strip()",
            "   if item and not item.startswith('#') and '=' in item:vals.append(item.split('=',1)[1].strip().strip(chr(34)).strip(chr(39)))",
            "  runtime_epoch=s['target'].get('daemon_identity')",
            " else:runtime_epoch=s['runtime_epoch']",
            " before=subprocess.run(['docker','info','--format','{{.ID}}'],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            " if before.returncode!=0 or before.stderr or before.stdout.decode().strip()!=runtime_epoch:sys.stderr.write('compose_daemon_mismatch');sys.exit(91)",
            " raw_args=sys.argv[2:];profiles=[];i=0",
            " while i<len(raw_args):",
            "  if raw_args[i]=='--profile':",
            "   if i+1>=len(raw_args) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}',raw_args[i+1]) is None or raw_args[i+1] in profiles:sys.stderr.write('compose_profile_invalid');sys.exit(91)",
            "   profiles.append(raw_args[i+1]);i+=2",
            "  else:i+=1",
            " list_profiles='--profiles' in raw_args and 'config' in raw_args",
            " a=['docker','compose']",
            " for profile in profiles:a+=['--profile',profile]",
            " if v2:a+=['--env-file','/proc/self/fd/'+str(environment_fd)]",
            " for f in s['compose_files']:a+=['--file',f]",
            " a+=['--project-directory',s['project_directory'],'--project-name',s['project_name'],'config']",
            " if list_profiles:a+=['--profiles']",
            " else:a+=['--format','json']",
            " q=subprocess.run(a,env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,pass_fds=((environment_fd,) if environment_fd is not None else ()),timeout=min(command_timeout,60))",
            " if s.get('kind') in ('compose_observe_v2','compose_replace_v2'):",
            "  def matches(candidate):",
            "   if candidate.returncode!=0 or candidate.stderr or len(candidate.stdout)>1048576:return False",
            "   try:document=json.loads(candidate.stdout);services=document.get('services')",
            "   except Exception:return False",
            "   return isinstance(services,dict) and set(s['services'])<=set(services) and configuration_identity(candidate.stdout,True)==s['render_digest']",
            "  if not matches(q):",
            "   listing=subprocess.run(a[:-2]+['--profiles'],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,pass_fds=(environment_fd,),timeout=min(command_timeout,30))",
            "   if listing.returncode!=0 or listing.stderr or len(listing.stdout)>8192:sys.stderr.write('compose_profile_unavailable');sys.exit(91)",
            "   candidates=listing.stdout.decode().split()",
            "   if not candidates or len(candidates)>16 or len(candidates)!=len(set(candidates)) or any(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}',name) is None for name in candidates):sys.stderr.write('compose_profile_invalid');sys.exit(91)",
            "   matches_found=[]",
            "   for profile in candidates:",
            "    candidate=subprocess.run(a[:2]+['--profile',profile]+a[2:],env={**e,'COMPOSE_PROFILES':profile},stdout=subprocess.PIPE,stderr=subprocess.PIPE,pass_fds=(environment_fd,),timeout=min(command_timeout,30))",
            "    if matches(candidate):matches_found.append(candidate)",
            "   if len(matches_found)!=1:sys.stderr.write('compose_source_mismatch');sys.exit(91)",
            "   q=matches_found[0]",
            " if q.returncode!=0 or q.stderr:sys.stderr.write('compose_source_refused');sys.exit(91)",
            " if len(q.stdout)>1048576:sys.stderr.write('compose_source_oversized');sys.exit(91)",
            " if list_profiles:c={}",
            " else:",
            "  try:c=json.loads(q.stdout)",
            "  except Exception:sys.stderr.write('compose_source_malformed');sys.exit(91)",
            "  if not v2:vals.extend(strings(c))",
            "  else:",
            "   for svc in c.get('services',{}).values():",
            "    if isinstance(svc,dict):vals.extend(str(value) for value in (svc.get('environment') or {}).values() if isinstance(value,(str,int,float,bool)))",
            " try:got=configuration_identity(q.stdout,v2)",
            " except Exception:sys.stderr.write('compose_source_refused');sys.exit(91)",
            " if s.get('kind') not in ('compose_prepare_v2','compose_snapshot_v2') and got!=s['render_digest']:sys.stderr.write('compose_source_mismatch');sys.exit(91)",
            " if s.get('kind') in ('compose_replace_v1','compose_replace_v2'):",
            "  for svc in c.get('services',{}).values():vals.extend((svc.get('environment') or {}).values())",
            "  render=q.stdout",
            " elif not v2:",
            "  env=(c['services'][s['service']].get('environment') or {})",
            "  selected={k:env[k] for k in s['keys']};e.update(selected);vals.extend(selected.values())",
            "if sys.argv[2:3]==['sandbox-activation-observe-running']:",
            " try:r=subprocess.CompletedProcess([],0,json.dumps(observe_running(sys.argv[3],set(sys.argv[4:])),separators=(',',':')).encode(),b'')",
            " except Exception:r=subprocess.CompletedProcess([],91,b'',b'runtime_projection_failed')",
            "elif sys.argv[2:3]==['sandbox-activation-observe-running-v2']:",
            " try:",
            "  rows=observe_running(sys.argv[3],set(sys.argv[4:]))",
            "  for row in rows:row.pop('topology_identity',None);row.pop('compose_config_hash',None)",
            "  r=subprocess.CompletedProcess([],0,json.dumps(rows,separators=(',',':')).encode(),b'')",
            " except Exception:r=subprocess.CompletedProcess([],91,b'',b'runtime_projection_failed')",
            "elif s and s.get('kind')=='compose_graph_v2':",
            " try:r=subprocess.CompletedProcess([],0,json.dumps(execute_private_graph(source=s,document=c,environment=e,configuration_key=configuration_key,timeout_seconds=command_timeout),sort_keys=True,separators=(',',':')).encode(),b'')",
            " except Exception:r=subprocess.CompletedProcess([],91,b'',b'graph_execution_unproven')",
            "elif s and s.get('kind') in ('compose_prepare_v2','compose_snapshot_v2'):r=q",
            "else:r=subprocess.run(sys.argv[2:],env=e,input=render,stdout=subprocess.PIPE,stderr=subprocess.PIPE,pass_fds=((environment_fd,) if environment_fd is not None else ()),timeout=command_timeout)",
            "if s and s.get('kind') in ('compose_replace_v1','compose_replace_v2') and r.returncode==0:",
            " base=['docker','compose','--file','-','--project-directory',s['project_directory'],'--project-name',s['project_name']]",
            " for svc in s['services']:",
            "  h=subprocess.run(base+['config','--hash',svc],env=e,input=q.stdout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  ids=subprocess.run(base+['ps','--quiet',svc],env=e,input=q.stdout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  rows=ids.stdout.split()",
            "  if h.returncode!=0 or ids.returncode!=0 or len(rows)!=1:r=subprocess.CompletedProcess([],92,b'',b'compose_runtime_config_unproven');break",
            "  actual=subprocess.run(['docker','inspect','--format','{{index .Config.Labels \"com.docker.compose.config-hash\"}}',rows[0]],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            "  expected=h.stdout.strip().split()[-1:]",
            "  if actual.returncode!=0 or len(expected)!=1 or actual.stdout.strip()!=expected[0]:r=subprocess.CompletedProcess([],92,b'',b'compose_runtime_config_mismatch');break",
            "if s and r.returncode==0:",
            " after=subprocess.run(['docker','info','--format','{{.ID}}'],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=min(command_timeout,30))",
            " if after.returncode!=0 or after.stderr or after.stdout.decode().strip()!=runtime_epoch:r=subprocess.CompletedProcess([],92,b'',b'compose_daemon_changed')",
            " if s.get('input_contract') in ('candidate-v1','candidate-v2') and not list_profiles:",
            "  try:unchanged=configuration_identity(q.stdout,True)==got",
            "  except Exception:unchanged=False",
            "  if not unchanged:r=subprocess.CompletedProcess([],92,b'',b'compose_secret_changed')",
            "if environment_fd is not None:",
            " environment_after=os.fstat(environment_fd)",
            " if tuple(getattr(environment_before,n) for n in ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns','st_mode','st_uid','st_nlink'))!=tuple(getattr(environment_after,n) for n in ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns','st_mode','st_uid','st_nlink')):r=subprocess.CompletedProcess([],92,b'',b'compose_environment_changed')",
            " os.close(environment_fd)",
            "o=r.stdout;d=r.stderr",
            "if 'compose' in sys.argv[2:] and 'config' in sys.argv[2:] and r.returncode==0 and not list_profiles:",
            " raw=o",
            " if configuration_key is None:r=subprocess.CompletedProcess([],91,b'',b'configuration_binding_unavailable');o=b'';d=r.stderr",
            " else:",
            "  try:parsed=json.loads(raw);hashes=compose_hashes(raw,parsed);c=public_projection(parsed);identity=configuration_identity(raw,bool(s and s.get('kind') in ('compose_prepare_v2','compose_snapshot_v2','compose_replace_v2','compose_observe_v2')))",
            "  except Exception:r=subprocess.CompletedProcess([],91,b'',b'compose_config_hash_unavailable');o=b'';d=r.stderr",
            "  else:",
            "   c['x-sandbox-configuration-digest']=identity;c['x-sandbox-compose-config-hashes']=hashes",
            "   if s and s.get('input_contract') in ('candidate-v1','candidate-v2'):c['x-sandbox-private-secrets']=bool(parsed.get('secrets'))",
            "   o=json.dumps(c,separators=(',',':')).encode()",
            "if 'compose' in sys.argv[2:] and 'config' in sys.argv[2:] and r.returncode!=0:o=b'';d=b'compose_config_failed'",
            "if p['redact_keys'] is not None and r.returncode==0:",
            " z=json.loads(o);z=[z] if isinstance(z,dict) else z",
            " for x in z:",
            "  m={i.split('=',1)[0]:i.split('=',1)[1] for i in (x.get('Config',{}).get('Env') or []) if '=' in i}",
            "  x['DeclaredEnvironmentKeys']=sorted(p['redact_keys']);x['DeclaredEnvironmentMatch']=all(m.get(k)==e.get(k) for k in p['redact_keys'])",
            "  x.get('Config',{}).pop('Env',None)",
            " o=json.dumps(z[0] if len(z)==1 else z,separators=(',',':')).encode()",
            "if p['redact_keys'] is not None and r.returncode!=0:o=b'';d=b'inspect_failed'",
            "public_v2=bool(s and s.get('kind') in ('compose_prepare_v2','compose_snapshot_v2','compose_observe_v2','compose_graph_v2') and r.returncode==0 and not list_profiles)",
            "for x in sorted({str(v).encode() for v in list(p['redact'])+vals if v not in (None,'')},key=len,reverse=True):",
            " if not public_v2:o=o.replace(x,b'[redacted]')",
            " d=d.replace(x,b'[redacted]')",
            "sys.stdout.buffer.write(o);sys.stderr.buffer.write(d);sys.exit(r.returncode)",
        ))
        command = ["python3", "-c", program, "--", *argv]
        result = remote.ssh_run(entry, shlex.join(command), timeout=timeout_seconds,
                                input_data=frame)
        stdout = str(getattr(result, "stdout", "")); stderr = str(getattr(result, "stderr", ""))
        if len(stdout.encode()) + len(stderr.encode()) > max_output_bytes:
            raise RuntimeError("activation remote output exceeded bound")
        return {"returncode": int(getattr(result, "returncode", 1)),
                "stdout": stdout, "stderr": stderr, "terminated": True}
    return invoke


def _host_image_retained_delivery(validated, remote_name, result, owner_state):
    """Reconcile only an existing exact diagnostic; replay never accepts new work."""
    from sandbox.delivery.context import target_for_project
    from sandbox.delivery.models import request_scope
    from sandbox.delivery.repository import DeliveryRepository
    payload = dict(result)
    try:
        target = target_for_project(validated.get('manifest_root') or validated['project_root'], remote_name,
                                    environment=validated['environment'])
        found = DeliveryRepository(RUNTIME_DIR.parent).lookup_request(
            request_scope(target), result['request_id'])
        operation = found['operation']
        if operation is None:
            return dict(payload, delivery_error='required_evidence_missing')
        references = operation.get('references') or []
        if {'kind': 'activation_request', 'digest': result['request_digest']} not in references:
            return dict(payload, delivery_error='binding_mismatch')
        attempt = HostingAttempt.retained(operation)
        if operation['finished_at'] is None:
            # The request and transaction must agree with the original journal.
            attempt.finish_activation(result, owner_state.get('current'))
        payload['delivery'] = operation_summary(attempt.operation)
    except (OSError, ValueError, RuntimeError):
        payload['delivery_error'] = 'delivery_record_incomplete'
    return payload


def _cmd_host_image(validated: dict, args) -> None:
    action = getattr(args, "image_action", None)
    response_schema = 0
    delivery_attempt = None
    owner_result = None
    common = {"--project-dir": getattr(args, "project_dir", None),
              "--environment": getattr(args, "environment", None),
              "--remote": getattr(args, "remote", None),
              "--request-id": getattr(args, "request_id", None)}
    missing = [name for name, value in common.items()
               if not isinstance(value, str) or not value.strip()]
    if action not in {"activate", "adopt", "rollback", "recover"}:
        missing.append("image action")
    if getattr(args, "expected_generation", None) is None:
        missing.append("--expected-generation")
    if missing:
        die("host image requires explicit " + ", ".join(missing) + "; no state was opened")
    if not getattr(args, "confirm", False):
        die("host image is protected; pass --confirm after reviewing the exact request")
    try:
        from sandbox.delivery.context import require_delivery_capabilities
        require_delivery_capabilities()
        from sandbox.hosting.images.activation.models import (
            ActivationAuthorityBinding, ActivationPolicy, ActivationRequest,
            ForwardRollbackSubject, RollbackCompatibilityGrant,
        )
        from sandbox.hosting.images.activation.repository import ActivationRepository
        from sandbox.hosting.images.activation.runtime_observer import RuntimeObserver
        from sandbox.hosting.images.activation.service import ActivationService
        from sandbox.hosting.images.activation.policy import SshRollbackGrantVerifier
        from sandbox.hosting.images.activation.v2_models import (
            ActivationRequestV2, PrivateComposeInputSnapshotV2,
            RollbackCompatibilityGrantV2,
        )
        from sandbox.hosting.images.activation.v2_service import ActivationServiceV2
        from sandbox.hosting.images.staging_models import validate_staged_image_proof
        from sandbox.hosting.images.staging_repository import StageRepository
        from sandbox.hosting.recovery.models import ActivationTransitionProjection
        from sandbox.hosting.recovery.service import ActivationTransitionObserver
        from sandbox.transports.remote_hosting_activation import RegisteredRemoteActivationTransport

        recovery_repository = RecoveryRepository()
        host_port = recovery_repository.activation_host_state_port()
        mutation_port = recovery_repository.target_mutation_port(
            "image-recover" if action == "recover" else action)
        activation_repository = ActivationRepository(
            host_state_port=host_port, stage_repository=StageRepository(),
            target_mutation_port=mutation_port)
        if action == "recover":
            transaction_digest = getattr(args, "activation_transaction", None)
            if not isinstance(transaction_digest, str) or not re.fullmatch(
                    r"sha256:[0-9a-f]{64}", transaction_digest):
                raise ValueError("activation transaction digest is required")
            target_key = hosting.state_key(args.remote, validated)
            with activation_repository.operation_transaction(target_key), \
                    remote.registered_remote_lock(remote.registration_lock_name(args.remote)):
                entry = host_target(args.remote)
                if not entry:
                    raise ValueError("registered remote is unavailable")
                if target_key != hosting.state_key(args.remote, validated):
                    raise ValueError("registered target identity changed")
                state = activation_repository.snapshot(target_key)
                replay = state.get("recovery_results", {}).get(args.request_id)
                active = state.get("active")
                stored_schema = ((replay or {}).get("schema_version")
                                 if isinstance(replay, dict) else None)
                active_schema = (active.get("schema_version", 1)
                                 if isinstance(active, dict) else stored_schema)
                if type(active_schema) is not int or active_schema not in {1, 2}:
                    raise ValueError("activation transaction schema is unavailable")
                response_schema = active_schema
                request_digest = canonical_digest({"schema_version": active_schema,
                    "action": "image_recover", "request_id": args.request_id,
                    "transaction_digest": transaction_digest,
                    "expected_generation": args.expected_generation, "confirmed": True})
                if isinstance(replay, dict):
                    if replay.get("request_digest") != request_digest:
                        raise ValueError("recovery request conflicts with stored result")
                    try:
                        from sandbox.delivery.hosting import capture_recovery_result
                        replay = dict(replay, recovery_delivery=capture_recovery_result(
                            validated, args.remote, replay['activation_request_id'], replay))
                    except (OSError, ValueError, RuntimeError):
                        replay = dict(replay, delivery_error='delivery_record_incomplete')
                    print(json.dumps(replay, sort_keys=True, separators=(",", ":")))
                    if replay.get("ok") is not True:
                        raise SystemExit(1)
                    return
                if not isinstance(active, dict) or active.get("transaction_digest") != transaction_digest:
                    raise ValueError("activation transaction is unavailable")
                candidate = active.get("candidate_generation") or {}
                prior = state.get("current") or {}
                context = active.get("recovery_context") or {}
                authority_target = context.get("target")
                compose_project = context.get("compose_project")
                selected_services = context.get("selected_services")
                if not isinstance(authority_target, dict) \
                        or authority_target.get("target_identity") != target_key \
                        or not isinstance(compose_project, str) or not compose_project \
                        or not isinstance(selected_services, list) or not selected_services \
                        or (candidate and (candidate.get("target") != authority_target \
                            or candidate.get("compose_project") != compose_project)) \
                        or (prior and (prior.get("target") != authority_target \
                            or prior.get("compose_project") != compose_project)):
                    raise ValueError("activation generation authority is unavailable")
                # Retained v2 intents build their projection after observation.
                # The legacy candidate-only projection cannot represent an
                # uncertain replacement that has not minted a generation yet.
                projection = None if (active_schema == 2 and
                    active.get("replacement_intent") is not None) else ActivationTransitionProjection(
                    transaction_digest=transaction_digest,
                    request_digest=active["request_digest"], operation=active["operation"],
                    phase=active["phase"], effect_entered=active["effect_entered"],
                    expected_generation=args.expected_generation,
                    new_generation_digest=candidate.get("generation_digest"),
                    prior_generation_digest=prior.get("generation_digest"),
                    target=authority_target,
                    new_services=tuple(candidate.get("service_projection") or ()),
                    prior_services=tuple(prior.get("service_projection") or ()))
                configuration_binding_master, _configuration_binding_key_version = \
                    personal_secrets.hosting_binding_key(create=False)
                configuration_binding_key = _host_image_target_configuration_key(
                    configuration_binding_master, authority_target["machine_identity"],
                    authority_target["target_identity"])
                v2_intent = None
                v2_selector = None
                if active_schema == 2 and active.get("replacement_intent") is not None:
                    from sandbox.hosting.images.activation.v2_models import (
                        PrivateComposeInputSnapshotV2,
                    )
                    from sandbox.hosting.images.activation.v2_repository import (
                        activation_recovery_intent_v2,
                    )
                    v2_intent = activation_recovery_intent_v2(state)
                    retained_snapshot = PrivateComposeInputSnapshotV2.from_mapping(
                        v2_intent["compose_snapshot"])
                    v2_selector = _host_image_v2_runtime_selector(
                        validated, entry, retained_snapshot)
                    if v2_selector["project_name"] != v2_intent["compose_project"]:
                        raise ValueError("retained v2 Compose project no longer matches manifest")
                transport = RegisteredRemoteActivationTransport(
                    argv_runner=_host_image_argv_runner(
                        entry, compose_snapshot_provider=v2_selector),
                    target_identity_observer=lambda: {
                        "machine_identity": _authenticated_machine_identity(
                            args.remote, allow_partial=active_schema == 2),
                        "target_identity": target_key},
                    configuration_binding_key=configuration_binding_key)
                services = tuple(selected_services)
                target = authority_target
                if v2_intent is not None:
                    service_images = {row["service"]: row["image_ref"]
                                      for row in v2_intent["service_image_bindings"]}
                    environment_bindings = {row["environment_variable"]: row["image_ref"]
                                            for row in v2_intent["service_image_bindings"]}
                    config_hashes = {row["service"]: row["compose_config_hash"]
                                     for row in v2_intent["compose_projection"]}
                    rendered = transport.render_topology_v2(
                        compose_files=v2_selector["compose_files"],
                        project_name=v2_selector["project_name"],
                        selected_services=services,
                        allowed_services=tuple(sorted((validated["compose"]["service"],
                            *validated["compose"].get("background_services", ()))))
                            + tuple(sorted(validated["compose"].get("init_services", ()))),
                        service_image_bindings=service_images,
                        environment_bindings=environment_bindings,
                        topology_digest=v2_intent["topology_digest"],
                        private_compose_snapshot=v2_intent["compose_snapshot"])
                    retained_projection = tuple(v2_intent["compose_projection"])
                    observed_projection = tuple(
                        {"service": name, **rendered["services"][name]}
                        for name in sorted(rendered["services"]))
                    if observed_projection != retained_projection:
                        raise ValueError("retained v2 Compose projection no longer matches manifest")

                def reader(_projection):
                    if v2_intent is None:
                        observed = transport.observe_running(
                            target=target, services=services,
                            compose_project=compose_project)
                        recovery_projection = projection
                    else:
                        # The v2 path is observed by the closed helper below.
                        raise ValueError("v2 recovery requires retained-state observer")
                    rows = observed.get("services") or []
                    def exact(generation):
                        expected = tuple((generation or {}).get("service_projection") or ())
                        return bool(generation) and tuple(sorted(rows, key=lambda item: item.get("service", ""))) == \
                            tuple(sorted(expected, key=lambda item: item.get("service", "")))
                    if v2_intent is None:
                        candidate_exact = exact(candidate) if candidate else False
                        prior_exact = exact(prior) if prior else not rows
                        generation_digest = (candidate.get("generation_digest")
                                             if candidate_exact and not prior_exact
                                             else prior.get("generation_digest")
                                             if prior_exact and not candidate_exact else None)
                    return {"target_epoch_start": observed["target_epoch_start"],
                            "target_epoch_end": observed["target_epoch_end"],
                            "target_identity_start": observed["target_identity_start"],
                            "target_identity_end": observed["target_identity_end"],
                            "runtime_epoch_start": observed["runtime_epoch_start"],
                            "runtime_epoch_end": observed["runtime_epoch_end"],
                            "generation_digest": generation_digest, "services": rows}
                if v2_intent is None:
                    observer_call = lambda: ActivationTransitionObserver(
                        reader).observe(projection)
                else:
                    def observer_call():
                        return _host_image_v2_recovery_observation(
                            state, transport, v2_intent)
                recovery = (activation_repository.recover_v2
                            if active_schema == 2 else activation_repository.recover)
                payload = recovery(target_key, request_id=args.request_id,
                    request_digest=request_digest,
                    expected_generation=args.expected_generation,
                    observer=observer_call, ownership_held=True)
                try:
                    from sandbox.delivery.hosting import capture_recovery_result
                    payload = dict(payload, recovery_delivery=capture_recovery_result(
                        validated, args.remote, payload['activation_request_id'], payload))
                    original_terminal = (activation_repository.snapshot(target_key)['results']
                                         .get(payload['activation_request_id']) or {}).get('result')
                    if original_terminal is not None:
                        reconciled = _host_image_retained_delivery(validated, args.remote,
                            original_terminal, activation_repository.snapshot(target_key))
                        if reconciled.get('delivery_error'):
                            payload['delivery_error'] = reconciled['delivery_error']
                except (OSError, ValueError, RuntimeError):
                    payload = dict(payload, delivery_error='delivery_record_incomplete')
        else:
            for name in ("verified_plan", "staged_proof", "admission_deadline"):
                if not isinstance(getattr(args, name, None), str) or not getattr(args, name).strip():
                    raise ValueError(f"--{name.replace('_', '-')} is required")
            from sandbox.hosting.images import validate_verified_image_plan
            from sandbox.hosting.images.plan_set import (
                MAX_V2_DOCUMENT_BYTES, VerifiedImagePlanSet, _load_json_bytes,
                read_stable_file,
            )
            plan_raw = _load_json_bytes(read_stable_file(
                Path(args.verified_plan).expanduser(), MAX_V2_DOCUMENT_BYTES))
            response_schema = _immutable_image_artifact_schema(plan_raw)
            is_v2 = response_schema == 2
            plan = VerifiedImagePlanSet.from_mapping(plan_raw) if is_v2 \
                else validate_verified_image_plan(plan_raw)
            proof_raw = _load_json_bytes(read_stable_file(
                Path(args.staged_proof).expanduser(), MAX_V2_DOCUMENT_BYTES))
            try:
                proof_schema = _immutable_image_artifact_schema(proof_raw)
            except ValueError:
                response_schema = 0
                raise
            if proof_schema != response_schema:
                response_schema = 0
                raise ValueError("verified plan and staged proof schemas do not match")
            if is_v2:
                from sandbox.hosting.images.staging_v2 import StagedImageProofSet
                proof = StagedImageProofSet.from_mapping(proof_raw)
            else:
                proof = validate_staged_image_proof(proof_raw)
            bundle = _host_image_machine_bundle(args, plan)
            if is_v2:
                if action == "adopt" or bundle.get("schema_version") != 2:
                    raise ValueError("v2 activation action or machine bundle is invalid")
                snapshot = PrivateComposeInputSnapshotV2.from_mapping(
                    bundle["compose_snapshot"])
                grant = RollbackCompatibilityGrantV2.from_mapping(
                    bundle["rollback_grant"])
                ledger = bundle["stage_ledger"]
                if (type(ledger) is not dict or set(ledger) != {"authority", "revision"}
                        or type(ledger["authority"]) is not str or not ledger["authority"]
                        or type(ledger["revision"]) is not int
                        or isinstance(ledger["revision"], bool) or ledger["revision"] < 1):
                    raise ValueError("v2 stage ledger authority is invalid")
                from sandbox.hosting.images.activation.settlement_store import SettlementApprovalStore
                settlement_store = SettlementApprovalStore(
                    Path(RUNTIME_DIR) / "hosting" / "image-activation" / "settlements")
                forward_digest = getattr(args, "settlement_forward_approval", None)
                predecessor = getattr(args, "settlement_predecessor", None)
                forward = None
                if forward_digest is not None or predecessor is not None:
                    if not forward_digest or not predecessor or action != "activate":
                        raise ValueError("authority_mismatch")
                    forward = settlement_store.read_forward_claim(
                        proof.target.as_mapping(), forward_digest)
                    if forward.predecessor_digest != predecessor:
                        raise ValueError("authority_mismatch")
                request = ActivationRequestV2.create(
                    request_id=args.request_id, operation=action,
                    expected_generation=args.expected_generation,
                    policy_digest=plan.policy.policy_digest, plan_set=plan,
                    proof_set=proof, compose_snapshot=snapshot,
                    rollback_grant_digest=grant.grant_digest, confirmed=True,
                    settlement_forward=None if forward is None else forward.as_mapping())
                terminal = activation_repository.lookup_terminal_v2(
                    proof.target.target_identity, request_id=request.request_id,
                    request_digest=request.request_digest)
                if terminal is not None:
                    terminal = _host_image_retained_delivery(validated, args.remote, terminal,
                        activation_repository.snapshot(proof.target.target_identity))
                    print(json.dumps(terminal, sort_keys=True, separators=(",", ":")))
                    if terminal.get("ok") is not True:
                        raise SystemExit(1)
                    return
            else:
                if (getattr(args, "settlement_forward_approval", None) is not None
                        or getattr(args, "settlement_predecessor", None) is not None):
                    raise ValueError("authority_mismatch")
                if "schema_version" in bundle:
                    raise ValueError("v1 plan cannot use a v2 machine bundle")
                policy = ActivationPolicy.from_mapping(bundle["policy"])
                binding = ActivationAuthorityBinding.from_mapping(bundle["binding"])
                subject = ForwardRollbackSubject(**bundle["rollback_subject"])
                grant_raw = dict(bundle["rollback_grant"])
                grant_raw["subject"] = ForwardRollbackSubject(**grant_raw["subject"])
                grant = RollbackCompatibilityGrant(**grant_raw)
                request = ActivationRequest.create(
                    request_id=args.request_id, operation=action,
                    expected_generation=args.expected_generation,
                    policy_digest=policy.policy_digest, plan=plan, proof=proof,
                    authority_binding_digest=binding.binding_digest,
                    rollback_subject_digest=subject.subject_digest,
                    rollback_grant_digest=grant.grant_digest,
                    confirmed=True)
                terminal = activation_repository.lookup_terminal(
                    proof.target.target_identity, request_id=request.request_id,
                    request_digest=request.request_digest)
                if terminal is not None:
                    terminal = _host_image_retained_delivery(validated, args.remote, terminal,
                        activation_repository.snapshot(proof.target.target_identity))
                    print(json.dumps(terminal, sort_keys=True, separators=(",", ":")))
                    if terminal.get('ok') is not True:
                        raise SystemExit(1)
                    return
            proof_target = proof.target.as_mapping() if not is_v2 else proof.target.as_mapping()
            with activation_repository.operation_transaction(proof_target["target_identity"]), \
                    remote.registered_remote_lock(remote.registration_lock_name(args.remote)):
                entry = host_target(args.remote)
                if not entry or proof_target["target_identity"] != hosting.state_key(args.remote, validated) \
                        or proof_target["machine_identity"] != _authenticated_machine_identity(
                            args.remote, allow_partial=is_v2):
                    raise ValueError("registered target identity changed")
                configuration_binding_master, _configuration_binding_key_version = \
                    personal_secrets.hosting_binding_key(create=False)
                configuration_binding_key = _host_image_target_configuration_key(
                    configuration_binding_master, proof_target["machine_identity"],
                    proof_target["target_identity"])
                delivery_config = snapshot.configuration_digest if is_v2 else bundle['configuration_digest']
                delivery_plan_digest = plan.plan_set_digest if is_v2 else plan.plan_digest
                delivery_source = plan.receipt.source_sha if is_v2 else plan.source_revision
                delivery_artifact = None if is_v2 else plan.image.manifest_digest
                owner_state = activation_repository.snapshot(proof_target['target_identity'])
                selected = owner_state.get('previous') if action == 'rollback' else None
                if action == 'rollback':
                    # Rollback selects retained owner state, not the candidate plan.
                    delivery_source = None
                    delivery_config = (selected or {}).get('configuration_digest')
                    delivery_plan_digest = ((selected or {}).get('plan_set_digest')
                                            or (selected or {}).get('plan_digest'))
                    selected_image = (selected or {}).get('image') or {}
                    delivery_artifact = selected_image.get('manifest_digest') if isinstance(selected_image, dict) else None
                delivery_attempt = HostingAttempt(validated, args.remote, entry,
                    kind='immutable_activation', request_id=args.request_id, job_id=None,
                    application={'source_identity': None, 'commit': delivery_source,
                        'dirty_digest': None, 'artifact_digest': delivery_artifact,
                        'config_digest': delivery_config, 'plan_digest': delivery_plan_digest,
                        'proof_digest': (((selected or {}).get('proof_set_digest') or (selected or {}).get('proof_digest'))
                                         if action == 'rollback' else proof.proof_digest),
                        'dirty_policy': 'not_applicable'},
                    configuration_digest=delivery_config,
                    machine_identity=proof_target['machine_identity'],
                    registered_host_digest=_registered_host_identity(entry, args.remote, remote.resolve_sandbox_home(entry)),
                    requirements=[{'kind': name, 'applicability': 'required', 'source': 'activation_owner'}
                                  for name in ('workload', 'runtime_identity', 'runtime_health', 'initializer')]
                                 + ([{'kind': 'edge_proof', 'applicability': 'required', 'source': 'activation_owner'}]
                                    if is_v2 or bundle['edge_required'] else []))
                if delivery_attempt.repository.has_open_operation(delivery_attempt.scope):
                    raise DeliveryError('authority_pending')
                for retained_generation in (owner_state.get('current'), owner_state.get('previous')):
                    delivery_attempt.require_generation_snapshot(retained_generation, owner_state['results'])
                delivery_attempt.operation['references'].append(
                    {'kind': 'activation_request', 'digest': request.request_digest})
                delivery_attempt.reserve()
                delivery_attempt.checkpoint('runtime', 'activation')
                selector = (_host_image_v2_runtime_selector(validated, entry, snapshot)
                            if is_v2 else None)
                transport = RegisteredRemoteActivationTransport(
                    argv_runner=_host_image_argv_runner(
                        entry, compose_snapshot_provider=selector),
                    target_identity_observer=lambda: {
                        "machine_identity": _authenticated_machine_identity(
                            args.remote, allow_partial=is_v2),
                        "target_identity": hosting.state_key(args.remote, validated)},
                    configuration_binding_key=configuration_binding_key)
                edge = _HostImageEdgeAdapter(
                    validated, activation_repository=activation_repository,
                    target_identity=proof_target["target_identity"])
                if is_v2:
                    service = ActivationServiceV2(
                        repository=activation_repository, runtime_adapter=transport,
                        edge_adapter=edge, settlement_approval_verifier=settlement_store,
                        rollback_grant_verifier=SshRollbackGrantVerifier(
                            bundle["rollback_grant_public_key"], grant.authority_id))
                    route_digest = edge.preflight(entry, args.remote)["route_digest"]
                    payload = service.execute(
                        request, rollback_grant=grant,
                        compose_files=selector["compose_files"],
                        compose_project=selector["project_name"],
                        edge_route_digest=route_digest,
                        admission_deadline=args.admission_deadline,
                        stage_ledger_authority=ledger["authority"],
                        stage_ledger_revision=ledger["revision"],
                        ownership_held=True)
                else:
                    service = ActivationService(
                        repository=activation_repository, runtime_adapter=transport,
                        runtime_observer=RuntimeObserver(transport),
                        edge_adapter=edge,
                        rollback_grant_verifier=SshRollbackGrantVerifier(
                            bundle["rollback_grant_public_key"],
                            binding.rollback_grant_authority_id))
                    payload = service.execute(
                        request, policy, binding, rollback_subject=subject,
                        rollback_grant=grant, admission_deadline=args.admission_deadline,
                        compose_files=tuple(bundle["compose_files"]),
                        compose_project=bundle["compose_project"],
                        configuration_digest=bundle["configuration_digest"],
                        init_data_contract_digest=bundle["init_data_contract_digest"],
                        edge_required=bundle["edge_required"], ownership_held=True)
                # Only the owner-validated terminal result can finish this snapshot.
                if is_v2:
                    from sandbox.hosting.images.activation.v2_repository import validate_result_v2
                    validated_result = validate_result_v2(payload)
                else:
                    from sandbox.hosting.images.activation.models import ActivationResult
                    validated_result = ActivationResult.from_mapping(payload).as_mapping()
                if validated_result['request_id'] != request.request_id or validated_result['request_digest'] != request.request_digest:
                    raise DeliveryError('binding_mismatch')
                owner_result = validated_result
                delivery_attempt.finish_activation(owner_result,
                    activation_repository.snapshot(proof_target['target_identity']).get('current'))
    except RetainedDelivery as exc:
        retained_state = activation_repository.snapshot(proof_target['target_identity'])
        retained_result = (retained_state['results'].get(request.request_id) or {}).get('result')
        if (exc.status == 'existing' and retained_result
                and retained_result.get('request_digest') == request.request_digest):
            retained_payload = _host_image_retained_delivery(validated, args.remote,
                                                            retained_result, retained_state)
        else:
            retained_payload = {'schema_version': response_schema, 'ok': False,
                'result_class': 'refused', 'code': exc.status,
                'operation': action, 'request_id': request.request_id,
                'request_digest': request.request_digest,
                'starting_generation': args.expected_generation,
                'resulting_generation': retained_state['generation'],
                'lookup_only': True, 'operation_id': exc.operation_id,
                'delivery': operation_summary(exc.operation) if exc.operation else None}
        print(json.dumps(retained_payload, sort_keys=True))
        if not retained_payload['ok']:
            raise SystemExit(1)
        return
    except (OSError, json.JSONDecodeError, TypeError, ValueError, RuntimeError) as exc:
        if delivery_attempt is not None and delivery_attempt.reserved:
            try:
                if delivery_attempt.operation['finished_at'] is None:
                    delivery_attempt.finish(False, uncertain=True, failure_stage=delivery_attempt.operation['phase'])
            except (ValueError, RuntimeError, OSError):
                pass
        from sandbox.hosting.images.activation.models import RESULT_CODES
        from sandbox.transports.remote_hosting_activation import PUBLIC_ACTIVATION_DETAILS
        # Only the closed public vocabulary may escape. Never print dependency
        # exception text: private Compose/broker failures can carry input bytes.
        diagnostic = str(exc)
        public_code = diagnostic if diagnostic in RESULT_CODES else "policy_mismatch"
        payload = (dict(owner_result, delivery_error='delivery_record_incomplete')
                   if owner_result is not None else
                   {"schema_version": response_schema, "ok": False, "result_class": "refused",
                   "code": ("artifact_invalid" if response_schema == 0 else public_code),
                   "operation": action,
                   "request_id": str(getattr(args, "request_id", ""))[:256],
                   "starting_generation": int(args.expected_generation),
                   "resulting_generation": int(args.expected_generation)})
        detail_code = getattr(exc, "detail_code", None)
        if type(detail_code) is str and detail_code in PUBLIC_ACTIVATION_DETAILS:
            payload["detail_code"] = detail_code
    if delivery_attempt is not None:
        payload = dict(payload, delivery=operation_summary(delivery_attempt.operation))
        if payload.get('ok') and not delivery_attempt.operation['delivery_succeeded']:
            payload['delivery_error'] = 'delivery_record_incomplete'
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if payload.get("ok") is not True: raise SystemExit(1)


def _cmd_host_image_status(validated: dict, args) -> None:
    from sandbox.hosting.images.activation.repository import ActivationRepository
    from sandbox.hosting.images.activation.status import activation_status

    try:
        with remote.registered_remote_lock(remote.registration_lock_name(args.remote)):
            if not host_target(args.remote):
                raise ValueError("registered remote unavailable")
            target = hosting.state_key(args.remote, validated)
        recovery = RecoveryRepository()
        repository = ActivationRepository(
            host_state_port=recovery.activation_host_state_port(),
            stage_repository=None,
            target_mutation_port=recovery.target_mutation_port("image-recover"))
        payload = activation_status(repository.snapshot(target), getattr(args, "request_id", None))
    except Exception:
        payload = {"schema_version": 1, "ok": False, "code": "state_unavailable"}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if not payload["ok"]:
        raise SystemExit(1)


def _cmd_host_image_settle(validated: dict, args) -> None:
    from sandbox.hosting.images.activation.repository import ActivationRepository
    from sandbox.hosting.images.activation.settlement_cli import run_settlement
    from sandbox.hosting.images.activation.settlement_observer import SettlementObserver
    from sandbox.hosting.images.activation.settlement_store import SettlementApprovalStore
    from sandbox.hosting.images.staging_repository import StageRepository

    try:
        target = hosting.state_key(args.remote, validated)
        recovery = RecoveryRepository()
        repository = ActivationRepository(host_state_port=recovery.activation_host_state_port(),
            stage_repository=StageRepository(), target_mutation_port=recovery.target_mutation_port("image-settle"))
        store = SettlementApprovalStore(Path(RUNTIME_DIR) / "hosting" / "image-activation" / "settlements")
        class Observer:
            def observe(self, *, transaction, generation):
                return self._invoke(transaction=transaction, generation=generation)
            def containment(self, *, transaction, generation, containers=None):
                return self._invoke(transaction=transaction, generation=generation, containment=True, containers=containers)
            def _invoke(self, *, transaction, generation, containment=False, containers=None):
                # Durable apply replay never enters this closure, the broker,
                # registered transport, or the runtime observation helper.
                authority = transaction["recovery_context"]["target"]
                with remote.registered_remote_lock(remote.registration_lock_name(args.remote)):
                    entry = host_target(args.remote)
                    if entry is None or authority["target_identity"] != target:
                        raise ValueError("evidence_changed")
                    binding, _version = personal_secrets.hosting_binding_key(create=False)
                    key = _host_image_target_configuration_key(binding, authority["machine_identity"], target)
                    def runner(*, program, input_data, timeout_seconds, max_output_bytes):
                        result = remote.ssh_run(entry, shlex.join(["sudo", "-n", "python3", "-c", program]),
                            timeout=timeout_seconds, input_data=input_data)
                        stdout = getattr(result, "stdout", "")
                        stderr = getattr(result, "stderr", "")
                        if (getattr(result, "returncode", 1) != 0 or stderr
                                or type(stdout) is not str or len(stdout.encode()) > max_output_bytes):
                            try:
                                _authenticated_machine_identity(args.remote, allow_partial=True)
                            except RecoveryAuthorityError as exc:
                                cause = exc.__cause__
                                if getattr(cause, "code", None) == "remote_runtime_revision_mismatch":
                                    raise ValueError("remote_runtime_revision_mismatch") from None
                            raise ValueError("observation_unavailable")
                        return json.loads(stdout)
                    def identity():
                        try:
                            machine = _authenticated_machine_identity(args.remote, allow_partial=True)
                        except RecoveryAuthorityError as exc:
                            cause = exc.__cause__
                            if getattr(cause, "code", None) == "remote_runtime_revision_mismatch":
                                raise ValueError("remote_runtime_revision_mismatch") from None
                            raise
                        return {"machine_identity": machine,
                                "target_identity": hosting.state_key(args.remote, validated)}
                    observer = SettlementObserver(runner=runner,
                        identity_observer=identity, binding_key=key)
                    if containment:
                        return observer.containment(transaction=transaction, generation=generation, containers=containers)
                    return observer.observe(transaction=transaction, generation=generation)
        signer = None
        if getattr(args, "settlement_phase", None) in {"sign-approval", "sign-forward-approval"}:
            if not getattr(args, "confirm", False): raise ValueError("confirmation required")
            from sandbox.hosting.images.activation.settlement_signer import SettlementSshSigner
            from sandbox.hosting.images.provisioning import read_installed_authority, target_policy_selector
            selector = target_policy_selector(args.remote, validated["project"], args.environment)
            authority = read_installed_authority(RUNTIME_DIR / "hosting" / "image-activation" / "authorities" / f"{selector}.json")
            signer = SettlementSshSigner(authority["rollback_public_key_path"],
                authority["rollback_authority_id"], authority["rollback_authority_revision"])
        payload = run_settlement(args, target=target, repository=repository,
            approval_store=store, observer=Observer(), signer=signer)
    except Exception:
        payload = {"schema_version": 1, "ok": False, "code": "artifact_invalid", "operation": "settle"}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    if not payload["ok"]:
        raise SystemExit(1)


def _host_apply_lock_wait(args) -> int:
    """Seconds apply waits for the host state lock another apply may hold.

    Applies for unrelated projects share one host state lock, so a bounded
    wait queues them instead of failing operation_busy after 30 seconds.
    """
    value = getattr(args, "lock_wait", 600)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3600:
        die("--lock-wait must be between 1 and 3600 seconds")
    return value


def _cmd_host_forget(args) -> None:
    """Drop the local state entry of a target whose server is gone; dry run without --confirm."""
    from sandbox.hosting import destroy
    from sandbox.commands.host_stack import forget_unreachable_target_stacks

    def fail(code: str, message: str):
        if args.json:
            print(json.dumps({"ok": False, "code": code, "error": message}, sort_keys=True))
            raise SystemExit(1)
        die(message)

    if not getattr(args, "remote", None):
        fail("invalid_target", "host forget requires --remote and --target <project>/<environment>")
    try:
        project, environment = destroy.parse_target(getattr(args, "target", None) or "")
        result = destroy.forget(
            args.remote, project, environment, confirm=bool(args.confirm),
            stacks=lambda confirm: forget_unreachable_target_stacks(args.remote, project, environment, confirm))
    except TimeoutError:
        fail("operation_busy", "another host operation holds this target or the local state lock")
    except hosting.HostingError as exc:
        fail(getattr(exc, "code", "host_forget_failed"), str(exc))
    ok = result["complete"]
    if args.json:
        print(json.dumps({"ok": ok, "confirmed": bool(args.confirm), **result}, sort_keys=True))
    else:
        print(destroy.render_forget(result, confirmed=bool(args.confirm)))
    if not ok:
        raise SystemExit(1)


def _refuse_destroy(args, exc: Exception) -> None:
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "code": getattr(exc, "code", "host_destroy_failed"),
                          "error": str(exc)}, sort_keys=True))
        raise SystemExit(1)
    die(str(exc))


def destroy_target(args) -> tuple[str, str]:
    """The project and environment of ``host destroy --target``, or its refusal."""
    from sandbox.hosting import destroy
    try:
        return destroy.parse_target(getattr(args, "target", None) or "")
    except destroy.DestroyError as exc:
        _refuse_destroy(args, exc)


def _cmd_host_destroy(args) -> None:
    """Remove one hosted target from recorded state; dry run without --confirm."""
    from sandbox.hosting import destroy
    if not getattr(args, "remote", None):
        die("host destroy requires --remote and --target <project>/<environment>")
    project, environment = destroy_target(args)
    try:
        entry = host_target(args.remote)
        if not entry:
            die(f"no remote named '{args.remote}'")
        if args.confirm:
            from sandbox.commands.host_stack import forget_destroyed_target
            # Like `host stack down`: no lifetime record or stack record outlives it.
            # Released while destroy still holds the target lease, so a new apply's
            # claim on the same target can never be the record that is released.
            result = destroy.execute(entry, args.remote, project, environment,
                                     clear_fenced=bool(getattr(args, "clear_fenced", False)),
                                     lock_wait=_host_apply_lock_wait(args),
                                     after_removal=lambda _found: forget_destroyed_target(
                                         entry, args.remote, project, environment))
        else:
            result = destroy.plan(hosting.load_host_state(), entry, args.remote, project, environment)
    except TimeoutError:
        die("another host operation owns this target")
    except (hosting.HostingError, cloudflare.CloudflareError) as exc:
        _refuse_destroy(args, exc)
    if args.json:
        print(json.dumps({"ok": True, "confirmed": bool(args.confirm), **result}, sort_keys=True))
    else:
        print(destroy.render(result, confirmed=bool(args.confirm)))


def _cmd_host_heal(args) -> None:
    """Spec 066: list, and with --confirm start, restart-exhausted hosted services."""
    from sandbox.hosting import heal
    if not getattr(args, "remote", None):
        die("host heal requires --remote")
    entry = host_target(args.remote)
    if not entry:
        die(f"no remote named '{args.remote}'")
    project = getattr(args, "project", None)
    environment = getattr(args, "environment", None)
    if getattr(args, "target", None):
        from sandbox.hosting import destroy
        try:
            project, environment = destroy.parse_target(args.target)
        except hosting.HostingError as exc:
            die(str(exc))
    result = heal.run(entry, project=project, environment=environment,
                      confirm=bool(args.confirm))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(heal.render(result))
    if not result.get("ok"):
        raise SystemExit(1)


def _login_url_for_controller_stack(args, entry) -> bool:
    """``login-url`` for a stack this controller applied: magic_login over SSH (decision 0011).

    It reads the stack record and the autologin block of its rendered manifest,
    then finds the WordPress container by its Compose labels on the remote. No
    host state, target lock, manifest validation or Compose inputs, so an apply,
    a re-lay or a changed template elsewhere cannot block it. Returns False,
    leaving the command to the target path, for a target that is not a recorded
    stack or declares no WordPress autologin, for ``--project-dir``,
    ``--permanent`` and the login-service options. A stack behind a private
    share gate is refused: its primary hostname answers only gate sessions.
    """
    from sandbox.hosting import magic_login, server_login_url
    if (getattr(args, "here", False) or getattr(args, "project_dir", None)
            or not (getattr(args, "name", None) or getattr(args, "target", None))
            or server_login_url._unsupported_options(args)):
        return False
    try:
        site = magic_login.resolve(args.remote, name=getattr(args, "name", None),
                                   target=getattr(args, "target", None),
                                   environment=getattr(args, "environment", None))
    except magic_login.SignInError as exc:
        if exc.code in {magic_login.STACK_UNKNOWN, magic_login.NOT_DECLARED}:
            return False
        site, refusal = None, exc
    else:
        refusal = magic_login.private_refusal(site)
    try:
        server_login_url._check_request(args)
        if refusal is not None:
            raise refusal
        if entry is None:
            raise hosting.HostingRefusal("host_remote_unavailable", f"no remote named '{args.remote}'")
        if not can_operate_host(entry):
            raise hosting.HostingRefusal("host_remote_unavailable", f"remote '{args.remote}' is not provisioned")
        result = magic_login.controller_sign_in(site, entry, ttl_seconds=getattr(args, "ttl_seconds", None))
    except hosting.HostingError as exc:
        payload = server_login_url._refusal(exc)
        if getattr(args, "json", False):
            print(json.dumps(payload, sort_keys=True))
        else:
            print(f"error: {payload['code']}: {payload['error']}", file=sys.stderr)
        raise SystemExit(1)
    result.update(target=f"{site.project}/{site.environment}", name=site.slug)
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **result}, sort_keys=True))
    else:
        print(result["url"])
    return True


def cmd_host(cfg, args) -> None:
    # One $SANDBOX_HOME lookup per remote for the whole host action (apply,
    # plan, status, destroy, heal, stack ...); the cache ends with this command.
    from sandbox.hosting.secret_resolution import HostingSecretRefusal, KeyStorePythonRequired

    try:
        with remote.remote_home_cache():
            _cmd_host(cfg, args)
    except KeyStorePythonRequired:
        _restart_in_cli_venv()
    except HostingSecretRefusal as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "code": exc.code, "error": exc.detail}, sort_keys=True))
            raise SystemExit(1) from None
        die(str(exc))


def _restart_in_cli_venv() -> None:
    """Run the same command again in the CLI venv; its set-up must not reach a caller's stdout."""
    from contextlib import redirect_stdout
    from sandbox.core._config import bootstrap_cli_dependencies
    sys.stdout.flush()
    with redirect_stdout(sys.stderr):
        bootstrap_cli_dependencies()
    die("the CLI venv could not be entered; remove .cli-venv/ and retry")


def refuse_missing_selectors(args, missing: list[str]) -> None:
    """Refuse ``recover`` or ``retire-delivery`` without an explicit target."""
    if args.action == "retire-delivery":
        die("host retire-delivery requires explicit " + " and ".join(missing) +
            "; no delivery record was opened")
    if getattr(args, "json", False):
        _recovery_selector_refusal(args, missing)
    die("host recover requires explicit " + " and ".join(missing) +
        "; no manifest, target, or writer was opened")


def _cmd_host(cfg, args) -> None:
    from sandbox.hosting.command_options import (
        action_option, all_option, follow_only_option, misplaced_option, misplaced_subaction, missing_selectors)
    from sandbox.hosting.secret_resolution import require_key_store_python
    if refusal := misplaced_option(args):
        die(refusal)
    if getattr(args, "permanent", False) and os.environ.get("SANDBOX_DURABLE_JOB_ID"):
        die("a durable job stores its output, and a permanent login link must not land there")
    if args.action == "exec":
        from sandbox.commands.host_exec import cmd_host_exec
        cmd_host_exec(args)
        return
    if args.action == "busy":
        from sandbox.commands.host_busy import cmd_host_busy
        cmd_host_busy(args)
        return
    if args.action == "tailnet-name":
        from sandbox.commands.host_tailnet_name import cmd_host_tailnet_name
        cmd_host_tailnet_name(args)
        return
    if args.action == "share":
        from sandbox.commands.host_share import cmd_host_share
        cmd_host_share(args)
        return
    if args.action == "follow":
        from sandbox.commands.host_follow import cmd_host_follow
        cmd_host_follow(args)
        return
    if refusal := follow_only_option(args):
        die(refusal)
    if args.action == "login-url" and getattr(args, "remote", None):
        # A joined remote records its targets on the server: mint there.
        from sandbox.hosting import server_login_url
        joined_entry = remote.get_remote(args.remote)
        if server_login_url.selected(args, joined_entry):
            server_login_url.run_from_controller(args, joined_entry)
            return
        if _login_url_for_controller_stack(args, joined_entry):
            return
    if refusal := action_option(args):
        die(refusal)
    image_action = getattr(args, "image_action", None)
    if getattr(args, "timeout", None) is not None \
            and image_action not in {"build-local", "push-local"}:
        die("--timeout is only available with `host image build-local` or `push-local`")
    if refusal := misplaced_subaction(args):
        die(refusal)
    if image_action == "storage-admission":
        _cmd_host_image_storage_admission(args)
        return
    if image_action == "build-local":
        _cmd_host_image_build_local(args)
        return
    if image_action == "push-local":
        _cmd_host_image_push_local(args)
        return
    if args.action == "image" and getattr(args, "image_action", None) == "verify":
        _cmd_host_image_verify(args)
        return
    if args.action == "stack":
        from sandbox.commands.host_stack import cmd_host_stack
        args.stack_action = image_action
        cmd_host_stack(args)
        return
    if args.action == "classify":
        from sandbox.commands.host_classify import cmd_host_classify
        cmd_host_classify(args)
        return
    if args.action == "stage":
        _cmd_host_stage(args)
        return
    if args.action == "destroy":
        _cmd_host_destroy(args)
        return
    if args.action == "forget":
        _cmd_host_forget(args)
        return
    if args.action == "heal":
        _cmd_host_heal(args)
        return
    if args.action == "image":
        required = {
            "--project-dir": getattr(args, "project_dir", None),
            "--environment": getattr(args, "environment", None),
            "--remote": getattr(args, "remote", None),
        }
        if getattr(args, "image_action", None) not in {"authority", "provision", "status"}:
            required["--request-id"] = getattr(args, "request_id", None)
        missing = [name for name, value in required.items()
                   if not isinstance(value, str) or not value.strip()]
        if getattr(args, "image_action", None) not in {
                "authority", "forward-review", "provision", "status", "activate", "adopt", "rollback", "recover", "settle"}:
            missing.append("image action")
        if getattr(args, "image_action", None) not in {"authority", "provision", "status"} \
                and getattr(args, "expected_generation", None) is None:
            missing.append("--expected-generation")
        if missing:
            die("host image requires explicit " + ", ".join(missing) +
                "; no manifest or state was opened")
    if missing := missing_selectors(args):
        refuse_missing_selectors(args, missing)
    if getattr(args, "all", False) and args.action == "status":
        _cmd_host_status_all(args)
        return
    if refusal := all_option(args):
        die(refusal)
    if getattr(args, "all", False):
        if getattr(args, "environment", None):
            die("--all cannot be combined with --environment; no command was executed")
        try:
            results = _validate_all_environments(args.project_dir or ".")
        except hosting.HostingError as exc:
            die(str(exc))
        all_ok = all(result.get("ok") is True for result in results)
        payload = {"ok": all_ok, "action": "validate", "environments": results}
        if args.json:
            print(json.dumps(payload, sort_keys=True))
        else:
            print(f"validated {len(results)} hosting environments")
            for result in results:
                name = result.get("environment", "<unknown>")
                if result.get("ok"):
                    print(f"  {name}: ok")
                    for warning in result.get("warnings", []):
                        print(f"    warning: {warning}")
                else:
                    print(f"  {name}: invalid ({result.get('error', 'validation failed')})")
        if not all_ok:
            raise SystemExit(1)
        return
    # Refuse a missing --remote before reading the manifest, so a plain usage
    # error never depends on (or races with) manifest or Compose generation.
    if (args.action not in {"validate", "secrets", "image"}
            and not getattr(args, "remote", None)):
        die("--remote is required for host plan, status, diagnose, apply, recover, retire-delivery, refresh-front-door, logs, sync, and login-url")
    resolved = None
    server_records_only = False
    recorded_state = None
    if args.action in {"plan", "logs", "status", "diagnose", "refresh-front-door", "retire-delivery", "login-url"} and (
            getattr(args, "target", None) or getattr(args, "name", None)):
        # Spec 074: a recorded stack resolves to its rendered manifest, never
        # the template in the current directory (feedback da5d522e).
        from sandbox.hosting import target_resolution
        try:
            if args.action in {"status", "diagnose"}:
                from sandbox.application.server_cli import server_cli_context_if_selected
                context = server_cli_context_if_selected()
                if context is not None:
                    server_records_only = context.source_commit is None
                    if context.origin_remote_name != args.remote:
                        raise target_resolution.TargetRefusal(
                            target_resolution.TARGET_INVALID, "the retained job belongs to a different remote")
                    if server_records_only:
                        recorded_state = hosting.load_host_state()
            resolved = target_resolution.resolve(
                args.remote, target=getattr(args, "target", None),
                name=getattr(args, "name", None), project_dir=args.project_dir,
                environment=args.environment, state=recorded_state, server_records_only=server_records_only)
        except hosting.HostingError as exc:
            if args.action == "logs" and getattr(exc, "code", None) == target_resolution.TARGET_UNKNOWN:
                try:
                    found = _server_recorded_logs(args)
                except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as error:
                    _host_logs_unavailable(args, error)
                if found is not None:
                    _print_host_logs(args, found)
                    return
            if getattr(args, "json", False) or server_records_only:
                print(json.dumps({"ok": False, "code": getattr(exc, "code", None) or "host_target_invalid",
                                  "error": getattr(exc, "detail", None) or str(exc)}, sort_keys=True))
                raise SystemExit(1)
            die(str(exc))
        args.project_dir, args.environment = resolved.project_dir, resolved.environment
    try:
        validated = hosting.validate_manifest(args.project_dir or ".", args.environment)
        if args.action in {"apply", "recover", "refresh-front-door", "retire-delivery", "sync", "login-url", "image"}:
            hosting.require_site_baseline_runtime(validated)
        if (args.action == "login-url" and resolved is not None
                and (validated["project"], validated["environment"]) != (resolved.project, resolved.environment)):
            raise hosting.HostingError("recorded stack manifest no longer matches the selected target")
        # Preserve command provenance separately from the manifest's source root.
        validated['_invocation_root'] = str(Path(args.project_dir or '.').resolve())
    except (hosting.HostingError, OSError) as exc:
        if server_records_only:
            plan = shlex.join(["sb", "host", "stack", "repair-source", "--remote", args.remote,
                               "--name", resolved.slug, "--repair-source", "deployed", "--plan", "--json"])
            print(json.dumps({"ok": False, "code": "host_target_manifest_unavailable",
                              "error": f"The server could not validate the rendered manifest or source for "
                                       f"{resolved.label}. If its worktree is missing, check `{plan}`."}, sort_keys=True))
            raise SystemExit(1) from None
        if not isinstance(exc, hosting.HostingError):
            raise
        if getattr(exc, "code", None) and getattr(args, "json", False):
            print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}, sort_keys=True))
            raise SystemExit(1)
        die(str(exc))
    if server_records_only and (
            (validated["project"], validated["environment"]) != (resolved.project, resolved.environment)
            or (validated.get("stack") or {}).get("slug") != resolved.slug):
        print(json.dumps({"ok": False, "code": "host_target_invalid",
                          "error": "the server's rendered manifest does not match its recorded stack"}, sort_keys=True))
        raise SystemExit(1)
    if args.action in {"apply", "plan", "secrets"}:
        require_key_store_python(validated)
    if args.action == "secrets":
        _cmd_host_secrets(validated, args)
        return
    if args.action == "image":
        if not args.remote:
            die("--remote is required for host image actions")
        if getattr(args, "image_action", None) == "forward-review":
            _cmd_host_image_forward_review(validated, args)
            return
        if getattr(args, "image_action", None) == "authority":
            _cmd_host_image_authority(validated, args)
            return
        if getattr(args, "image_action", None) == "provision":
            if validated["secrets"].get("provider_profiles"):
                from sandbox.hosting.secret_resolution import HostingSecretRefusal
                raise HostingSecretRefusal("hosting_secret_profile_denied",
                                           "hosting use profiles require the ordinary Compose apply path")
            _cmd_host_image_provision(cfg, validated, args)
            return
        if getattr(args, "image_action", None) == "status":
            _cmd_host_image_status(validated, args)
            return
        if getattr(args, "image_action", None) == "settle":
            _cmd_host_image_settle(validated, args)
            return
        _cmd_host_image(validated, args)
        return
    if args.action == "validate":
        _emit({"ok": True, **validated}, args.json)
        return
    if not args.remote:
        die("--remote is required for host plan, status, diagnose, apply, recover, retire-delivery, refresh-front-door, logs, sync, and login-url")
    branch = None
    provider_values = None
    if args.action == "apply":
        if not args.confirm:
            die("host apply is protected; review `./sb host plan` then pass --confirm")
        try:
            _assert_login_service_applicable(validated)
        except hosting.HostingError as exc:
            die(str(exc))
        local_images_digest = getattr(args, "local_images", None)
        if local_images_digest is not None and re.fullmatch(
                r"sha256:[0-9a-f]{64}", local_images_digest) is None:
            die("--local-images must be an immutable sha256 receipt digest")
        if local_images_digest is not None and isinstance(cfg, dict) \
                and cfg.get("hostingImages") is not None:
            die("--local-images cannot satisfy the declared hostingImages authority")
        if validated.get("secrets", {}).get("provider_profiles"):
            from sandbox.hosting.secret_resolution import (
                require_protected_apply, require_redactable_environment, resolve_provider_values,
            )
            target = host_target(args.remote)
            if not target:
                die(f"no remote named '{args.remote}'")
            require_protected_apply(validated, target, local_images=local_images_digest is not None)
            provider_values = resolve_provider_values(validated)
            require_redactable_environment(
                validated, *_secret_status(validated, provider_values=provider_values))
        if _submit_existing_owner_apply(validated, args):
            return
        try:
            branch = _validate_apply_source(validated)
        except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            die(str(exc))
        eligibility = _host_recovery_eligibility(validated, args.remote, apply_args=args)
        if eligibility.get("code") == "remote_runtime_revision_mismatch":
            eligibility["message"], eligibility["remedies"] = _runtime_mismatch_details(args.remote)
        if not eligibility["eligible"]:
            if args.json:
                print(json.dumps({"ok": False, **eligibility}, sort_keys=True))
                raise SystemExit(1)
            if eligibility["code"] == "remote_runtime_revision_mismatch":
                die(eligibility["code"] + "; " + eligibility["message"])
            if eligibility["code"] in {"control_dns_record_missing", "recovery_target_identity_unavailable"}:
                die(eligibility["code"] + "; " + eligibility["target_identity_error"])
            if eligibility["code"] == "recovery_job_evidence_unavailable":
                die(eligibility["code"] + "; this durable job's own record could not be read from "
                    "the host's job registry before the admission deadline, so nothing was applied. "
                    "Retry the job; if it repeats, file `sb feedback` with the job id")
            die(eligibility["code"] + "; prepare with: " + shlex.join(eligibility["prepare_argv"]))
        if getattr(args, "generate_secrets", False):
            # Only in the job that applies: a guided or nested submission passed the flag on.
            _, missing = (_secret_status(validated, provider_values=provider_values)
                          if provider_values is not None else _secret_status(validated))
            created = _generate_missing_secrets(validated, missing)
            if created and not args.json:
                info("host apply: created generated secrets: " + ", ".join(created))
    entry = host_target(args.remote)
    if not entry:
        die(f"no remote named '{args.remote}'")
    state = recorded_state if recorded_state is not None else hosting.load_host_state()
    if args.action == "retire-delivery":
        _cmd_host_retire_delivery(validated, args.remote, args)
        return
    if args.action == "refresh-front-door":
        _cmd_host_refresh_front_door(validated, entry, args.remote, args)
        return
    if args.action == "recover":
        _cmd_host_recover(validated, entry, args.remote, args)
        return
    if args.action == "sync":
        try:
            _with_host_effect_lease(
                validated, args.remote,
                lambda _state: _cmd_host_sync(validated, entry, args.remote, args))
        except TimeoutError:
            die("another host apply or recovery owns this target")
        except hosting.HostingError as exc:
            die(str(exc))
        return
    if args.action == "status":
        result = _host_runtime_status(validated, entry, args.remote, state)
        pending = _apply_reservation_view(
            (state.get("hosts") or {}).get(hosting.state_key(args.remote, validated)))
        if pending is not None:
            result["apply_reservation"] = pending
            if (result.get("generation") == 0 and not result.get("deployed_revision")
                    and not result.get("observed_runtime_revision")):
                pending["guidance"] = (
                    "No deployment is confirmed. Check the original apply job and active users. "
                    "Use host recover only if the exact runtime is ready and the failed job has a receipt. "
                    "Otherwise keep the reservation until ownership is proven. Recreating a disposable "
                    "stack requires its owner's approval and can discard data.")
                if getattr(args, "name", None):
                    pending["next_command"] = shlex.join(
                        ["sb", "host", "stack", "list", "--remote", args.remote, "--json"])
                else:
                    pending["next_command"] = shlex.join([
                        "sb", "host", "diagnose", "--remote", args.remote, "--target",
                        f"{validated['project']}/{validated['environment']}", "--json"])
        if args.json:
            print(json.dumps({"ok": True, **result}, sort_keys=True))
        else:
            print(f"{result['project']} / {result['environment']} ({result['remote']})")
            print(f"  deployed revision: {result['deployed_revision'] or 'unknown'}")
            observed_rev = result.get("observed_runtime_revision")
            if observed_rev:
                print(f"  observed runtime revision: {observed_rev}")
                if result.get("deployed_revision") and observed_rev != result["deployed_revision"]:
                    print(f"  warning: deployed revision does not match observed runtime revision ({result['deployed_revision']} vs {observed_rev})")
            print(f"  health: {result['health']['state']}")
            edge_evidence = (result.get("edge") or {}).get("evidence")
            if isinstance(edge_evidence, dict):
                for key, label in (("origin", "origin"), ("public_edge", "public edge"), ("resolver", "resolver")):
                    item = edge_evidence.get(key)
                    if isinstance(item, dict):
                        print(f"  {label}: {item.get('result', 'unknown')}")
            print(f"  generation: {result['generation']}")
            login_view = result.get("login_service")
            if login_view:
                print(f"  login service: {login_view['state']} until {login_view['enabled_until']}")
                for row in login_view["entries"]:
                    print(f"    {row['name']}: {row['mode']} on {row['hostname']}")
            cache = result.get("edge_cache_purge")
            if isinstance(cache, dict):
                print(f"  edge cache purge: {cache.get('status', 'unknown')}")
            if result.get("latest_recovery"):
                print(f"  latest recovery: {result['latest_recovery']['result_class']}")
            if pending is not None:
                print(f"  apply reservation: {pending['state']} ({pending['operation_id']}, "
                      f"port {pending['loopback_port']}, {pending['superseded']} unresolved predecessor(s))")
                if pending.get("guidance"):
                    print(f"  {pending['guidance']}")
                    print(f"  {pending['next_command']}")
            for service in result["services"]:
                print(f"  {service['service']}: {service['state']} ({service['health']})")
            if result["health"].get("reason"):
                print(f"  reason: {result['health']['reason']}")
        return
    if args.action == "diagnose":
        try:
            result = _host_runtime_diagnose(
                validated, entry, args.remote, state,
                initializer_service=getattr(args, "initializer", None),
            )
        except hosting.HostingError as exc:
            if not server_records_only:
                raise
            print(json.dumps({"ok": False, "code": "host_diagnose_invalid", "error": str(exc)}, sort_keys=True))
            raise SystemExit(1) from None
        if args.json:
            print(json.dumps({"ok": True, **result}, sort_keys=True))
        else:
            print(f"{result['project']} / {result['environment']} ({result['remote']})")
            print(f"  deployed revision: {result['deployed_revision'] or 'unknown'}")
            observed_rev = result.get("observed_runtime_revision")
            if observed_rev:
                print(f"  observed runtime revision: {observed_rev}")
                if result.get("deployed_revision") and observed_rev != result["deployed_revision"]:
                    print(f"  warning: deployed revision does not match observed runtime revision ({result['deployed_revision']} vs {observed_rev})")
            print(f"  health: {result['health']['state']}")
            print(f"  disk: {result['disk']['free_mb']} MiB free ({result['disk']['state']})")
            print(f"  images: {len(result['images'])} ({result['image_state']['state']})")
            source = result["source_revision"]
            print(f"  source revision: {source['state']}")
            for check in source.get("checks", []):
                if check.get("observed") and check.get("state") == "mismatch":
                    print(f"    {check['key']}: {check['state']} (expected {check.get('expected') or 'unknown'}, observed {check['observed']})")
                else:
                    print(f"    {check['key']}: {check['state']}")
            for service in result["services"]:
                print(f"  {service['service']}: {service['state']} ({service['health']})")
            if result["health"].get("reason"):
                print(f"  reason: {result['health']['reason']}")
            initializer = result.get("initializer_evidence")
            if initializer is not None:
                detail = f" ({initializer['reason']})" if initializer.get("reason") else ""
                print(f"  initializer {initializer['service']}: {initializer['status']}{detail}")
            if result["apply_log"]:
                print(f"  apply log: {result['apply_log']}")
        return
    if args.action == "logs":
        if not can_operate_host(entry):
            die(f"remote '{args.remote}' is not provisioned")
        try:
            if getattr(args, "apply_log", False):
                output = _read_apply_log(entry, validated["project"], validated["environment"], args.lines)
            else:
                output = _read_host_logs(validated, entry, lines=args.lines,
                                         service=getattr(args, "service", None))
        except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            _host_logs_unavailable(args, exc)
        _print_host_logs(args, {"ok": True, "project": validated["project"],
                                "environment": validated["environment"], "output": output})
        return
    if args.action == "login-url":
        permanent = getattr(args, "permanent", False)
        if permanent:
            if not args.confirm:
                die("host login-url is protected; pass --confirm to issue a permanent login link")
            if getattr(args, "ttl_seconds", None) is not None:
                die("--permanent cannot be combined with --ttl-seconds")
            if (validated.get("login_service")
                    or any(getattr(args, name, None) for name in (
                        "service", "email", "save_email", "list_links", "revoke"))
                    or getattr(args, "uses", None) is not None):
                die("--permanent is only supported by native hosted WordPress autologin")
        # Listing share links is read-only; minting and revoking stay protected.
        if not args.confirm and not getattr(args, "list_links", False):
            die("host login-url is protected; pass --confirm to issue a one-time admin link")
        # A revoke or a list prints no link; every other request here may.
        if (os.environ.get("SANDBOX_DURABLE_JOB_ID") and not getattr(args, "list_links", False)
                and getattr(args, "revoke", None) is None):
            die("a durable job stores its output, and a login link must not land there")
        if not can_operate_host(entry):
            die(f"remote '{args.remote}' is not provisioned")
        if (validated.get("login_service") or getattr(args, "service", None)
                or getattr(args, "email", None) or getattr(args, "save_email", False)):
            _cmd_host_login_link(validated, entry, args)
            return
        try:
            result = _with_host_writer_lock(
                validated, args.remote,
                lambda current, durable_save: _issue_host_autologin(
                    validated, entry, args.remote, current,
                    getattr(args, "ttl_seconds", None),
                    save_state=durable_save,
                    **({"permanent": True} if permanent else {})))
        except TimeoutError:
            die("another host apply or recovery owns this target")
        except (hosting.HostingError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            die(str(exc))
        if args.json:
            print(json.dumps({"ok": True, **result}))
        else:
            print(result["url"])
        return
    if args.action == "plan":
        target_key = hosting.state_key(args.remote, validated)
        target_rec = state.get("hosts", {}).get(target_key)
        coverage_decision = _coverage_decision(validated, entry, target_rec, report=True)
        owner = _coverage_owner_conflict(state, target_key, validated, coverage_decision)
        if owner:
            coverage_decision = {"mode": "refused", "code": COVERAGE_NAME_INELIGIBLE,
                                 "reason": f"hostname is already managed by target {owner}"}
        if coverage_decision.get("mode") == "refused" or coverage_decision.get("zone"):
            validated["dns_coverage"] = coverage_decision

        plan = hosting.desired_plan(
            validated, entry.get("origin_ipv4"), entry.get("origin_ipv6"))
        # Planning is read-only. Apply separately rebuilds this entire shape
        # from the entry resolved under registration ownership.
        plan["remote"] = args.remote
        plan["remote_selection"] = "explicit"
        plan["recovery_eligibility"] = _host_recovery_eligibility(validated, args.remote)
        plan["runtime"] = hosting.desired_runtime(validated, args.remote, state)
        plan["runtime"]["records"] = plan["records"]
        _, missing = _secret_status(validated)
        plan["secrets"] = {
            "missing": missing,
            "required": sorted(_declared_secret_sources(validated)),
        }
        plan["basic_auth"] = {
            "enabled": bool(validated.get("basic_auth")),
            "username": (validated.get("basic_auth") or {}).get("username"),
        }
        plan["cloudflare"] = _cloudflare_drift(plan)
        plan["edge_cache_purge"] = (validated.get("cloudflare") or {}).get("cache_purge")
        _add_front_door_plan(plan, validated, entry)
        if coverage_decision.get("mode") == "refused" or coverage_decision.get("zone"):
            plan["dns_coverage"] = coverage_decision
        blockers = _host_plan_blockers(validated, entry, args.remote, target_rec)
        if blockers:
            plan["blockers"] = blockers
        _emit({"ok": not blockers, **plan}, args.json)
        if blockers:
            raise SystemExit(1)
        return
    progress = (lambda _message: None) if args.json else (
        lambda message: info(f"host apply: {message}")
    )
    delivery_holder = {}
    lock_wait = _host_apply_lock_wait(args)
    try:
        recovery_repository = RecoveryRepository()
        target_key = hosting.state_key(args.remote, validated)
        # Decision 0001: the target lock is held for the whole apply, the
        # global state lock only briefly: Phase A reserves the port and names,
        # Phase B runs the effects, Phase C commits or drops the reservation.
        # Lock order everywhere: target lock, registration lock, broker lock,
        # zone SSL lock, then state.lock innermost and never held while
        # taking any of the others.
        with recovery_repository.target_mutation_port(
                "apply").target_mutation_transaction(target_key):
            # Every apply on this remote holds its registration lock to the
            # end, so applies started together (a follow tick) queue here for
            # as long as one may wait for the compose-publish lock.
            with remote.registered_remote_lock(
                    remote.registration_lock_name(args.remote),
                    timeout_seconds=min(lock_wait, _COMPOSE_PUBLISH_MAX_WAIT_SECONDS)):
                # Resolve registration only after target ownership. Supported
                # re-registration cannot repoint it before durable authority
                # and effects finish.
                current_entry = host_target(args.remote)
                if not isinstance(current_entry, dict) and not is_owner_target(current_entry):
                    raise hosting.HostingError("registered remote changed before host apply")
                # A snapshot for the remote probes below; Phase A repeats every
                # check under the state lock before anything is claimed.
                with recovery_repository.state_lock(timeout_seconds=lock_wait):
                    state = hosting.load_host_state()
                target_rec = state.get("hosts", {}).get(target_key) or {}
                from sandbox.hosting.zone_coverage.claims import shared_claims, set_pending
                claims = shared_claims(target_rec)
                decision = _coverage_decision(validated, current_entry, target_rec, report=False)
                _assert_host_apply_names(state, target_key, args.remote, validated, decision)
                if decision.get("mode") == "shared" or decision.get("zone"):
                    validated["dns_coverage"] = decision

                current_plan = _guarded_host_apply_plan(
                    validated, current_entry, args.remote,
                    allow_zone_ssl_change=bool(getattr(
                        args, "allow_zone_ssl_change", False)))
                _host_edge_preflight(validated, current_entry)
                current_zone = decision.get("zone") if decision.get("mode") == "shared" else None
                if current_zone and not any(claim["zone"] == current_zone for claim in claims):
                    claims.append({"mode": "shared", "zone": current_zone})
                observation = _host_port_observation(
                    current_entry, args.remote, hosting.compose_project_name(validated))

                # Phase A (reserve): reload, re-check names and allocate the
                # port against every other target's record and reservation,
                # then persist this target's pending reservation.
                with recovery_repository.state_lock(timeout_seconds=lock_wait):
                    state = hosting.load_host_state()
                    target_rec = state.get("hosts", {}).get(target_key) or {}
                    _assert_host_apply_names(state, target_key, args.remote, validated, decision)
                    allocation_state, reallocation = _port_reallocation(
                        args, validated, current_entry, state, observation)
                    replay = bool(reallocation and "new_port" in reallocation)
                    runtime = hosting.desired_runtime(
                        validated, args.remote,
                        reservation_view(allocation_state, target_key),
                        observation=observation, require_observation=True,
                        same_target_keys=_port_alias_keys(state, target_key,
                            hosting.compose_project_name(validated), observation["identity"]),
                        allow_reallocate=bool(reallocation and not replay),
                        expected_old=reallocation["old_port"] if reallocation and not replay else None)
                    if reallocation:
                        reallocation["new_port"] = runtime["loopback_port"]
                        runtime["port_allocation"] = reallocation
                    else:
                        retained_allocation = ((target_rec.get("hosting_operation") or {}).get("evidence") or {}).get("port_allocation")
                        if retained_allocation and retained_allocation.get("new_port") == runtime["loopback_port"]:
                            runtime["port_allocation"] = retained_allocation
                    runtime["port_identity"] = observation["identity"]
                    runtime["port_engine_id"] = observation["engine_id"]
                    runtime["records"] = current_plan["records"]
                    reservation = new_reservation(
                        state.get("hosts", {}).get(target_key),
                        operation_id="apply-" + uuid.uuid4().hex,
                        loopback_port=runtime.get("loopback_port"),
                        hostnames=[route["hostname"] for route in validated.get("routes") or []],
                        machine_identity=(observation.get("identity") or {}).get("target"))
                    state.setdefault("hosts", {}).setdefault(target_key, {})[
                        RESERVATION_FIELD] = reservation
                    recovery_repository._write(state)
                delivery_holder["reservation"] = reservation
                delivery_holder["entry"] = current_entry

                # Phase B (effects): the state lock is free. Every checkpoint
                # commits only this target's record, read fresh and checked
                # against the last commit.
                scoped_repository = recovery_repository.target_scoped(
                    target_key, state["hosts"][target_key], timeout_seconds=lock_wait)
                store_client = ZoneCoverageClient(current_entry) if current_zone else None
                def prepare_coverage():
                    if claims:
                        set_pending(state.setdefault("hosts", {}).setdefault(target_key, {}), claims)
                        # Persist every claim before a new bind or target effects.
                        scoped_repository._write(state)
                    if current_zone:
                        # A server write that no checkpoint records.
                        delivery_holder["unrecorded_effect"] = True
                        targets.bind_pending(
                            store_client, current_zone, target_key,
                            validated["routes"][0]["hostname"],
                            generation=decision.get("generation"),
                        )

                try:
                    with _hold_controller_awake(), _local_image_apply_lease(
                            validated, args.remote,
                            getattr(args, "local_images", None),
                            entry=current_entry) as active_image_lease:
                        from sandbox.hosting.panel_records import SummaryRecorder, stack_record_for
                        summary_recorder = SummaryRecorder(
                            validated, args.remote, runtime,
                            run_remote=lambda command: _remote_checked(current_entry, command, timeout=30),
                            stack_record=stack_record_for(validated, args.remote))
                        result = summary_recorder.run(lambda: _apply_host(
                            validated, current_entry, args.remote, runtime, state,
                            bool(getattr(args, "allow_zone_ssl_change", False)), branch, progress,
                            recovery_repository=scoped_repository,
                            purge_edge_cache=bool(getattr(args, "purge_edge_cache", False)),
                            delivery_holder=delivery_holder,
                            local_images_digest=getattr(args, "local_images", None),
                            active_image_lease=active_image_lease,
                            allow_record_overwrite=bool(getattr(args, "allow_record_overwrite", False)),
                            before_effects=prepare_coverage,
                            summary_recorder=summary_recorder,
                            **({"provider_values": provider_values} if provider_values is not None else {}),
                        ))
                        # The deferred summary write has run; its succeeded commit is now on the host.
                        _record_target_apply(current_entry, validated, result)

                    binding_known = True
                    if current_zone:
                        try:
                            targets.bind_bound(
                                store_client,
                                current_zone,
                                target_key,
                                validated["routes"][0]["hostname"],
                                generation=decision.get("generation"),
                            )
                        except Exception:
                            binding_known = False
                            result["coverage_binding"] = "unknown"
                    if binding_known and claims:
                        # The current shared zone stays bound; all other claims are
                        # independently retryable until their release is persisted.
                        pending = [claim for claim in claims if claim["zone"] != current_zone]
                        if pending and result.get("delivery", {}).get("delivery_succeeded") is not True:
                            # Runtime readiness does not prove delivery when the public
                            # edge was unobserved. Keep all claims for a later retry.
                            binding_known = False
                            result["coverage_binding"] = "unknown"
                        else:
                            try:
                                set_pending(state["hosts"][target_key], pending)
                                scoped_repository._write(state)
                            except Exception:
                                binding_known = False
                                result["coverage_binding"] = "unknown"
                        if binding_known:
                            for claim in list(pending):
                                try:
                                    store_client = store_client or ZoneCoverageClient(current_entry)
                                    targets.release(store_client, claim["zone"], target_key)
                                    remaining = [item for item in pending if item["zone"] != claim["zone"]]
                                    set_pending(state["hosts"][target_key], remaining)
                                    scoped_repository._write(state)
                                    pending = remaining
                                except Exception:
                                    set_pending(state["hosts"][target_key], pending)
                                    result["coverage_binding"] = "unknown"
                except BaseException as exc:
                    # Phase C (drop): only authoritative pre-effect proof frees
                    # the claim; anything else stays fenced for recovery.
                    _finish_host_apply_reservation(
                        recovery_repository, target_key, reservation,
                        _host_apply_release_proof(exc, delivery_holder), lock_wait)
                    _close_failed_delivery(exc, delivery_holder)
                    raise
                # Phase C (commit): the record now holds the port and names.
                try:
                    recovery_repository.finish_reservation(
                        target_key, reservation, succeeded=True, timeout_seconds=lock_wait)
                except (OSError, ValueError):
                    # The delivery succeeded; a pending reservation left here
                    # only holds what the record already holds, and the next
                    # apply of this target replaces it.
                    pass
    except RetainedDelivery as exc:
        retained = outcome_summary(exc.operation, **exc.selector) if exc.operation else None
        payload = {'ok': bool(exc.status == 'existing' and retained and retained['delivery_succeeded']),
                   'code': exc.status, 'operation_id': exc.operation_id, 'delivery': retained,
                   'effects_started': False, 'lookup_only': True}
        print(json.dumps(payload, sort_keys=True) if args.json else
              '\n'.join(['Original delivery ' + exc.operation_id + ': ' + exc.status, *outcome_lines(retained)]))
        if not payload['ok']:
            raise SystemExit(1)
        return
    except _HOST_APPLY_FAILURES as exc:
        attempt = delivery_holder.get('attempt')
        admitted = delivery_holder.get('admission_committed', False)
        # Normally closed under the target lock already; this covers a failure
        # that only appeared while the locks were released.
        _close_failed_delivery(exc, delivery_holder)
        summary = delivery_holder.get('summary')
        record_incomplete = bool(delivery_holder.get('record_incomplete')
                                 or (admitted and attempt is not None and not attempt.reserved))
        payload = {'ok': False, 'code': 'delivery_record_incomplete' if record_incomplete else
                   (getattr(exc, 'code', None) or
                    (str(exc) if str(exc) in {'source_artifact_unavailable',
                     'source_artifact_invalid', 'source_artifact_mismatch'}
                     else 'hosting_delivery_failed')),
                   'admission_state': 'committed' if admitted else 'unknown' if attempt is not None else 'not_admitted',
                   'operation_id': attempt.operation['operation_id'] if attempt else None,
                   'delivery': summary, 'effects': attempt.operation['effects'] if attempt else []}
        # Without these the operator gets a verdict and no cause: the envelope
        # named the delivery as failed but discarded the one sentence that says
        # why. The text is redacted because a subprocess error can quote a
        # remote command line.
        # Keep the tail: build and migrate errors end with their cause.
        if provider_values:
            from sandbox.services.redaction import redact_text
            message = redact_text(str(exc) + _differs_text(exc), exact_values=provider_values.values())
            differences = ""
        else:
            message = remote.redact_text(str(exc))
            differences = _differs_text(exc)
        payload['message'] = (message if len(message) <= 2000 else '... ' + message[-1996:]) \
            + differences
        settled = delivery_holder.get('new_apply_allowed') is True
        if settled:
            payload['message'] += ('; nothing changed on the site; a new apply is allowed '
                                   '(retire-delivery is not needed)')
        if isinstance(exc, HostRemoteCommandFailed):
            payload['failed_phase'] = exc.phase
            payload['exit_code'] = exc.exit_code
            payload['log_hint'] = 'sb host logs --apply-log --lines 1000 shows the full phase output'
        detail = getattr(exc, 'detail', None)
        if isinstance(detail, dict):
            payload['detail'] = detail
        # A busy publish lock is a named refusal with its own exit status, so a
        # follow (which sees only the apply job's exit) retries on its next poll.
        status = 1
        if isinstance(exc, HostComposePublishBusy) and not record_incomplete:
            from sandbox.hosting import ports
            status = ports.LOCK_BUSY_EXIT
        elif isinstance(exc, remote.RemoteRegistrationBusy) and attempt is None:
            # Another apply held the remote's registration lock for the whole
            # wait, before admission: nothing ran, so this is busy, not failed.
            from sandbox.hosting import ports
            status = ports.LOCK_BUSY_EXIT
            payload['code'] = 'remote_registration_busy'
            payload['message'] = ('another apply on this remote held its registration lock for the '
                                  'whole wait; nothing ran, retry the apply')
            if isinstance(getattr(exc, 'holder', None), dict):
                payload['holder'] = exc.holder
        if provider_values:
            from sandbox.services.redaction import redact_structure
            for field in ('detail', 'holder'):
                if field in payload:
                    payload[field] = redact_structure(payload[field], exact_values=provider_values.values())
        if args.json:
            print(json.dumps(payload, sort_keys=True))
            raise SystemExit(status)
        if status != 1:
            die(payload['code'] + ': ' + payload['message'], code=status)
        msg = payload['code'] + ': ' + payload['message'] + (
            '' if settled else '; inspect the original delivery and recovery evidence')
        if payload['code'] in {'required_evidence_missing', 'delivery_record_incomplete'} or 'required_evidence_missing' in payload['message']:
            prev_req_id = "<id>"
            if isinstance(delivery_holder, dict):
                prev_op = delivery_holder.get('previous_operation')
                if isinstance(prev_op, dict) and prev_op.get('request_id'):
                    prev_req_id = prev_op['request_id']
            if prev_req_id == "<id>":
                try:
                    prior_state = hosting.load_host_state()
                    prior_key = hosting.state_key(args.remote, validated)
                    prior_op = (prior_state.get('hosts', {}).get(prior_key) or {}).get('hosting_operation')
                    if isinstance(prior_op, dict) and prior_op.get('request_id'):
                        prev_req_id = prior_op['request_id']
                except Exception:
                    pass
            # A stack's checkout lives only on the server; a controller that
            # copies a server path gets server_cli_execution_unavailable. Name
            # the stack instead, which resolves from any controller checkout.
            stack_slug = (validated.get('stack') or {}).get('slug')
            selector = (f"--name {shlex.quote(stack_slug)}" if isinstance(stack_slug, str) and stack_slug else
                        f"--project-dir {shlex.quote(validated.get('manifest_root') or validated['project_root'])}")
            msg += (
                f"; if a previous delivery attempt failed or was interrupted, retire it with: "
                f"./sb host retire-delivery {selector} "
                f"--remote {shlex.quote(args.remote)} --environment {shlex.quote(validated['environment'])} "
                f"--original-request-id {shlex.quote(prev_req_id)} --confirm"
            )
        die('\n'.join([msg, *outcome_lines(summary)]))
    evidence = {
        "ok": True,
        "project": validated["project"],
        "environment": validated["environment"],
        "remote": args.remote,
        "remote_selection": "explicit",
        "commit": result["commit"],
        "derived_environment": result["derived_environment"],
        "delivery": result.get("delivery"),
    }
    if isinstance(result.get("edge"), dict) and isinstance(result["edge"].get("evidence"), dict):
        evidence["edge"] = result["edge"]
    if result.get("apply_log"):
        evidence["apply_log"] = result["apply_log"]
    if result.get("edge_cache_purge") is not None:
        evidence["edge_cache_purge"] = result["edge_cache_purge"]
    if result.get("coverage_binding") is not None:
        evidence["coverage_binding"] = result["coverage_binding"]
    external_dns = hosting.external_dns_hostnames(validated)
    if external_dns:
        evidence["external_dns"] = external_dns
    if args.json:
        print(json.dumps(evidence))
    else:
        ok(
            f"applied {validated['project']} / {validated['environment']} to {args.remote} "
            f"at {result['commit']} (remote_selection=explicit)"
        )
        for line in outcome_lines(result.get("delivery")):
            info(line)
        if external_dns:
            info("DNS managed outside Sandbox (left untouched): " + ", ".join(external_dns))


def _host_predispatch_policy(args) -> bool:
    """Keep observation recovery ahead of compatibility state writers."""
    action = getattr(args, "action", None)
    return (action in {"recover", "stage", "image", "plan", "apply", "stack", "follow"}
            or (action == "status" and bool(getattr(args, "all", False)))
            or (action in {"status", "diagnose"} and bool(getattr(args, "name", None) or getattr(args, "target", None))))


def _runtime_mismatch_details(remote_name: str) -> tuple[str, list[str]]:
    """The refusal text and the shared spec 061 remedies for this remote's live
    verdict, never a blind ``remote up``: that would overwrite a shared server's
    code line."""
    from sandbox.resources.runtime_mismatch import mismatch_message
    from sandbox.remote_runtime.refusal import remedies_for, remote_name_or_none
    from sandbox.remote_runtime.verdict import UNKNOWN, Verdict, admitted
    name = remote_name_or_none(remote_name)
    if name is None:
        return mismatch_message(None), []
    try:
        status = remote.remote_runtime_status_for_operation(remote.get_remote(name))
    except Exception:  # noqa: BLE001 -- an unreadable state is the unknown verdict
        status = None
    _, state = admitted(status)
    if status is None:
        state = UNKNOWN
    return (mismatch_message(status, name, state=state),
            remedies_for(Verdict(state, False, "host_apply_refused", None, None, None, None), name))


def _cmd_host_status_all(args) -> None:
    """``host status --remote R --all``: every recorded stack and target on R.

    Source independent: it needs no ``sandbox.hosting.yml`` and reads the
    same bounded owner projection as ``host stack list``.
    """
    from sandbox.commands import host_stack
    if not getattr(args, "remote", None):
        die("host status --all needs --remote; no command was executed")
    if getattr(args, "environment", None) or getattr(args, "target", None):
        die("host status --all cannot be combined with --environment or --target; "
            "use --name or --query to filter")
    try:
        payload = host_stack._list(args)
    except (hosting.HostingError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        host_stack._refuse(args, exc)
        return
    payload.update({"action": "status-all",
                    "see": shlex.join(["sb", "host", "stack", "list", "--remote", args.remote, "--json"])})
    if args.json:
        print(json.dumps(payload, sort_keys=True))
        return
    print(host_stack._render_text({**payload, "action": "stack-list"}))


register_specs((CommandSpec(
    "host", cmd_host, owner=__name__, scope="global", legacy_id="host",
    predispatch_policy=_host_predispatch_policy,
    preconfiguration_dispatch=dispatch_host_if_selected,
),))
