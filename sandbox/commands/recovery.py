"""Profile-driven recovery CLI surface."""
from __future__ import annotations

import json
import os
from pathlib import Path

from sandbox.recovery.context import recovery_service
from sandbox.registry import CommandSpec, register_specs


ROOT = Path(__file__).resolve().parents[2]


def configure_recovery(parser) -> None:
    parser.description = "Plan and operate scoped encrypted recovery profiles"
    parser.add_argument(
        "action", choices=("profiles", "plan", "create", "capture", "status", "promote",
                           "list", "verify", "restore", "retention", "schedule", "postgres", "data"))
    parser.add_argument("--postgres-operation", choices=("register", "rebind", "observe", "status", "capture", "restore-plan", "restore", "inspect-restore", "verify-restore", "reopen-restore", "readiness"))
    parser.add_argument("--resume-capture", action="store_true", help="resume only an inspected incomplete local development capture under its original identity")
    parser.add_argument("--source-binding", default=None, help="owner-only non-secret PostgreSQL source descriptor")
    parser.add_argument("--target-volume", default=None, help="explicit reviewed empty production transfer volume")
    parser.add_argument("--restore-plan", default=None, help="exact reviewed isolated PostgreSQL restore plan")
    parser.add_argument("--reopen-plan", default=None, help="exact stopped-target reopen plan returned by development restore inspection")
    parser.add_argument("--request-id", default=None, help="immutable replay-safe PostgreSQL operation identity")
    parser.add_argument("--project-dir", default=None, help="project scope for an approved legacy credential reference")
    parser.add_argument("--remote", default=None)
    parser.add_argument("--destination", default=None,
                        help="validated rclone destination (non-secret; defaults to RECOVERY_RCLONE_DESTINATION)")
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--backup-id", default=None)
    parser.add_argument("--artifact", action="append", default=[],
                        help="materialized artifact as NAME=PATH; repeat for each artifact")
    parser.add_argument("--keep-count", type=int, default=1)
    parser.add_argument("--minimum-age-days", type=int, default=0)
    parser.add_argument("--prune", action="store_true",
                        help="retention: plan (or with --plan-id --confirm apply) deleting one "
                             "profile's verified sets beyond --keep-count")
    parser.add_argument("--plan-id", help="retention --prune: the reviewed plan to apply")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--scheduled", action="store_true", help="reserved for an enabled reviewed timer")
    parser.add_argument("--json", action="store_true")


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    print(f"recovery {payload['action']}: {payload.get('status') or 'failed'}")
    if payload.get("error"):
        print(f"  {payload['error']['code']}: {payload['error']['message']}")
    elif payload["action"] == "profiles":
        for profile in payload["data"]["profiles"]:
            print(f"  {profile}")
    elif payload["action"] == "plan":
        for artifact in payload["data"]["artifacts"]:
            print(f"  {artifact['profile_id']}: {artifact['capture_mode']} ({artifact['rationale']})")
    elif payload["action"] == "list":
        data = payload.get("data") or {}
        for label, key in (("complete", "complete_manifests"), ("incomplete", "incomplete"),
                           ("legacy", "legacy"), ("unverifiable", "unverifiable"),
                           ("locally pending", "locally_pending")):
            entries = tuple(data.get(key) or ())
            print(f"  {label}: {len(entries)}")
            for item in entries:
                if isinstance(item, dict):
                    print(f"    {item.get('Path', '(unknown)')}")
        captures = tuple(data.get("server_captures") or ())
        print(f"  server captures: {len(captures)}")
        for item in captures:
            print("    {backup_id}: {state}; age={age}; archive_size={size}; promoted={promoted}; "
                  "retention_exceeded={exceeded}; retirable={retirable}".format(
                      backup_id=item.get("backup_id", "(unknown)"),
                      state=item.get("state", "unknown"), age=item.get("age_seconds"),
                      size=item.get("archive_size"), promoted=item.get("promoted", False),
                      exceeded=item.get("retention_exceeded", False),
                      retirable=item.get("retirable", False)))
        legacy_captures = tuple(data.get("legacy_server_archives") or ())
        print(f"  legacy server archives: {len(legacy_captures)}")
        for item in legacy_captures:
            print(f"    {item.get('name', '(unknown)')}: {item.get('size')} bytes")
    elif payload["action"] == "capture":
        data = payload.get("data") or {}
        for field in ("backup_id", "request_id", "state", "phase", "accepted_at", "existing"):
            if field in data:
                print(f"  {field}: {data[field]}")
    elif payload["action"] == "status":
        data = payload.get("data") or {}
        for field in ("backup_id", "request_id", "state", "phase", "reason",
                      "accepted_at", "started_at", "ended_at", "archive",
                      "members", "inventory_summary", "promoted", "promoted_set_id",
                      "retention_days", "retention_exceeded", "residue_bytes",
                      "local_transfer_bytes"):
            if field in data:
                print(f"  {field}: {data[field]}")
        detail = data.get("detail")
        if isinstance(detail, dict):
            for field in ("need_bytes", "available_bytes", "shortfall_bytes"):
                value = detail.get(field)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    print(f"  {field}: {value}")
            for field in ("missing_from_dump", "not_in_inventory"):
                values = detail.get(field)
                if isinstance(values, list):
                    safe_values = [value[:256] for value in values[:200]
                                   if isinstance(value, str)]
                    print(f"  {field}: {safe_values}")
    elif payload["action"] == "promote":
        data = payload.get("data") or {}
        for field in ("set_id", "request_id", "archive_sha256", "resumed_from_bytes"):
            if field in data:
                print(f"  {field}: {data[field]}")
    elif payload["action"] == "verify":
        data = payload.get("data") or {}
        manifest = data.get("manifest") if isinstance(data.get("manifest"), dict) else {}
        print(f"  id: {data.get('id', '(unknown)')}")
        for field in ("ciphertext_object", "ciphertext_sha256", "ciphertext_size"):
            if field in manifest:
                print(f"  {field}: {manifest[field]}")
    elif payload["action"] == "restore":
        data = payload.get("data") or {}
        print(f"  set_id: {data.get('set_id', '(unknown)')}")
        for label in ("profiles", "actions", "checkpoints", "rollback"):
            values = tuple(data.get(label) or ())
            print(f"  {label}: {', '.join(str(value) for value in values) or '(none)'}")
    elif payload["action"] == "schedule":
        data = payload.get("data") or {}
        units = data.get("units") if isinstance(data.get("units"), dict) else {}
        print(f"  enabled: {units.get('enabled', 'false')}")
        for name in ("service", "timer"):
            unit = units.get(name)
            if isinstance(unit, str):
                print(f"  {name}:")
                for line in unit.splitlines():
                    print(f"    {line}")
    elif payload["action"] == "retention":
        data = payload.get("data") or {}
        if "backup_id" in data:
            for field in ("backup_id", "retired_at", "removed_bytes", "previous_state"):
                if field in data:
                    print(f"  {field}: {data[field]}")
        server_captures = tuple(data.get("server_captures") or ())
        if "server_captures" in data:
            print(f"  server captures: {len(server_captures)}")
            for item in server_captures:
                print("    {backup_id}: {state}; age={age}; archive_size={size}; promoted={promoted}; "
                      "retention_exceeded={exceeded}; retirable={retirable}".format(
                          backup_id=item.get("backup_id", "(unknown)"),
                          state=item.get("state", "unknown"), age=item.get("age_seconds"),
                          size=item.get("archive_size"), promoted=item.get("promoted", False),
                          exceeded=item.get("retention_exceeded", False),
                          retirable=item.get("retirable", False)))
            print(f"  legacy server archives: {len(data.get('legacy_server_archives') or ())}")
            for item in data.get("legacy_server_archives") or ():
                print(f"    {item.get('name', '(unknown)')}: {item.get('size')} bytes")
        for field in ("profile", "keep_count", "plan_id", "plan_expires_at"):
            if field in data:
                print(f"  {field}: {data[field]}")
        if "deleted" in data:
            print(f"  deleted: {', '.join(data['deleted']) or '(none)'}")
            print(f"  kept: {', '.join(data.get('kept') or ()) or '(none)'}")
        protected = tuple(data.get("protected_sets") or ())
        candidates = tuple(data.get("candidates") or ())
        print(f"  protected: {', '.join(protected) or '(none)'}")
        print(f"  candidates: {', '.join(candidates) or '(none)'}")
        legacy = tuple(data.get("legacy_candidates") or ())
        print(f"  legacy candidates: {', '.join(legacy) or '(blocked/none)'}")
        if data.get("legacy_candidate_status"):
            print(f"  legacy status: {data['legacy_candidate_status']}")
        for item in data.get("unclassified") or ():
            if isinstance(item, dict):
                print(f"  unclassified: {item.get('id', '(unknown)')} ({item.get('reason', 'unknown')})")


def _parse_artifacts(values: list[str]) -> dict[str, Path]:
    artifacts = {}
    for value in values:
        if "=" not in value:
            raise ValueError("artifacts must use NAME=PATH")
        name, source = value.split("=", 1)
        if not name or not source or name in artifacts:
            raise ValueError("artifact names must be unique and non-empty")
        artifacts[name] = Path(source)
    return artifacts


def _postgres(cfg, args, service):
    from sandbox.recovery.errors import RecoveryError, result
    from sandbox.recovery.postgres import PostgresRecovery
    from sandbox.transports.remote_postgres_recovery import RegisteredPostgresRecoveryTransport
    from sandbox.hosting.images.plan_set import read_stable_file, _load_json_bytes
    root = Path(os.environ.get("SANDBOX_HOME", Path.home() / "sandbox")) / "recovery"
    try:
        operation = args.postgres_operation
        if args.reopen_plan is not None and operation != 'reopen-restore':
            raise RecoveryError('reopen plan applies only to reopen-restore', 'request_invalid')
        if operation == 'reopen-restore' and (not args.reopen_plan or not args.restore_plan):
            raise RecoveryError('reopen requires both original restore and stopped-target plans', 'request_invalid')
        if operation == 'reopen-restore' and not args.confirm:
            raise RecoveryError('reopen requires confirmation', 'confirmation_required')
        transport = RegisteredPostgresRecoveryTransport(cfg=cfg, project_root=args.project_dir or ROOT, state_root=root)
        postgres = PostgresRecovery(root / "postgres", transport, service.capture, service.catalog)
        if args.resume_capture and operation != 'capture':
            raise RecoveryError('resume applies only to capture', 'request_invalid')
        if args.source_binding and operation not in {"register", "rebind", "observe"}:
            raise RecoveryError("source binding is only for registration or observation", "source_binding_invalid")
        if operation == "register":
            source = _load_json_bytes(read_stable_file(Path(args.source_binding), 16384, owner_only=True))
            if source.get("remote") != args.remote or args.profile != [source.get("profile")]:
                raise RecoveryError("source selectors differ", "source_binding_invalid")
            data = postgres.register(source, confirm=args.confirm)
        elif operation == "rebind":
            if not args.source_binding:
                raise RecoveryError("rebind requires the new source binding", "source_binding_invalid")
            source = _load_json_bytes(read_stable_file(Path(args.source_binding), 16384, owner_only=True))
            if source.get("remote") != args.remote or args.profile != [source.get("profile")]:
                raise RecoveryError("source selectors differ", "source_binding_invalid")
            if args.confirm and not args.request_id:
                raise RecoveryError("confirmed rebind requires an observation request ID", "request_invalid")
            data = postgres.rebind(source, args.request_id, confirm=args.confirm)
        elif operation in {"restore", "inspect-restore", "verify-restore", "reopen-restore"}:
            plan = _load_json_bytes(read_stable_file(Path(args.restore_plan), 16384, owner_only=True))
            if plan.get("remote") != args.remote or args.profile != [plan.get("profile")]:
                raise RecoveryError("restore selectors differ", "restore_plan_changed")
            arguments = {'confirm': args.confirm, 'inspect': operation == 'inspect-restore', 'verify': operation == 'verify-restore'}
            if operation == 'reopen-restore':
                arguments.update(reopen=True, reopen_plan=_load_json_bytes(read_stable_file(Path(args.reopen_plan), 16384, owner_only=True)))
            data = postgres.restore(plan, **arguments)
        else:
            if len(args.profile) != 1:
                raise RecoveryError("one PostgreSQL profile is required", "source_binding_invalid")
            profile = args.profile[0]
            if operation == "readiness": data = postgres.readiness(args.remote, profile, args.target_volume)
            elif operation == "status": data = postgres.status(args.remote, profile, args.request_id)
            elif operation == "observe":
                binding = None if not args.source_binding else _load_json_bytes(read_stable_file(Path(args.source_binding), 16384, owner_only=True))
                data = postgres.observe(args.remote, profile, args.request_id, binding=binding)
            elif operation == "capture": data = postgres.create(args.remote, profile, args.request_id, args.backup_id, confirm=args.confirm, resume=args.resume_capture)
            elif operation == "restore-plan": data = postgres.restore_plan(args.remote, profile, args.request_id, args.backup_id, args.target_volume)
            else: raise RecoveryError("PostgreSQL operation is required", "request_invalid")
        return result(True, "postgres", remote=args.remote, status=data.get("code", "planned"), data=data)
    except Exception as exc:
        code = exc.code if isinstance(exc, RecoveryError) else "postgres_recovery_failed"
        # Messages stay fixed: only the transport's closed helper diagnostic,
        # built from validated step and reason labels, is shown as-is.
        detail = getattr(exc, "detail", None) if isinstance(exc, RecoveryError) else None
        message = ("no PostgreSQL source is registered for this profile; register its source binding before retrying"
                   if code == "source_binding_missing" else
                   str(exc) if isinstance(detail, dict) and "step" in detail else
                   "PostgreSQL recovery requires inspection; retained requests are preserved")
        error = RecoveryError(message, code)
        error.detail = detail if isinstance(detail, dict) else None
        return result(False, "postgres", remote=args.remote, error=error)


def cmd_recovery(_cfg, args) -> None:
    service = recovery_service(ROOT, destination=getattr(args, "destination", None))
    if args.action in {"postgres", "data"}:
        payload = _postgres(_cfg, args, service)
    elif args.action == "profiles":
        payload = service.profiles(args.remote)
    elif args.action == "plan":
        payload = service.plan(tuple(args.profile), args.remote)
    elif args.action == "list":
        payload = service.list(args.remote)
    elif args.action == "verify":
        from sandbox.recovery.errors import RecoveryError, result
        payload = service.verify(args.backup_id, args.remote) if args.backup_id else result(
            False, "verify", remote=args.remote,
            error=RecoveryError("--backup-id is required", "missing_backup_id"))
    elif args.action == "create":
        from sandbox.recovery.errors import RecoveryError, result
        if not args.confirm:
            payload = result(False, "create", remote=args.remote,
                             error=RecoveryError("recovery create requires --confirm", "confirmation_required"))
        elif not os.environ.get("RECOVERY_PASSPHRASE"):
            payload = result(False, "create", remote=args.remote,
                             error=RecoveryError("RECOVERY_PASSPHRASE is not available", "missing_passphrase"))
        elif not args.backup_id and not args.scheduled:
            payload = result(False, "create", remote=args.remote,
                             error=RecoveryError("--backup-id is required", "missing_backup_id"))
        elif not args.profile:
            payload = result(False, "create", remote=args.remote,
                             error=RecoveryError("at least one --profile is required", "missing_profiles"))
        else:
            if args.scheduled:
                payload = result(False, "create", remote=args.remote, error=RecoveryError(
                    "scheduled capture requires configured owned materialization", "capture_not_ready"))
                _emit(payload, args.json)
                raise SystemExit(1)
            try:
                artifacts = _parse_artifacts(getattr(args, "artifact", []))
                if artifacts:
                    payload = service.create(args.backup_id, artifacts, tuple(args.profile),
                                             confirm=True, remote=args.remote)
                else:
                    # Symbolic host declarations must be materialized by an
                    # authenticated controller adapter.  Do not turn an empty
                    # artifact map into a local capture or infer host paths.
                    payload = service.create_materialized(
                        args.backup_id, tuple(args.profile),
                        confirm=True, remote=args.remote,
                    )
            except ValueError as exc:
                payload = result(False, "create", remote=args.remote,
                                 error=RecoveryError(str(exc), "invalid_artifact"))
    elif args.action == "capture":
        payload = service.server_capture_start(
            args.remote, args.backup_id, tuple(args.profile), confirm=args.confirm)
    elif args.action == "status":
        payload = service.server_capture_status(args.remote, args.backup_id)
    elif args.action == "promote":
        payload = service.server_capture_promote(
            args.remote, args.backup_id, confirm=args.confirm)
    elif args.action == "restore":
        from sandbox.recovery.errors import RecoveryError, result
        if not args.backup_id:
            payload = result(False, "restore", remote=args.remote,
                             error=RecoveryError("--backup-id is required", "missing_backup_id"))
        elif args.confirm:
            payload = result(False, "restore", remote=args.remote, error=RecoveryError(
                "restore apply requires disposable target adapters", "recovery_not_configured"))
        else:
            payload = service.restore_plan(args.backup_id, tuple(args.profile), remote=args.remote)
    elif args.action == "schedule":
        from sandbox.recovery.errors import RecoveryError, result
        if args.confirm:
            payload = result(False, "schedule", remote=args.remote, error=RecoveryError(
                "schedule activation requires a verified real recovery set", "protected_operation"))
        else:
            from sandbox.recovery.scheduler import build_schedule_policy, render_systemd_units
            profiles = tuple(args.profile) or tuple(profile.profile_id for profile in service.catalog.profiles)
            policy = build_schedule_policy("recovery-daily", profiles, "daily", remote=args.remote)
            try:
                payload = result(True, "schedule", remote=args.remote, status="planned",
                                 data={"units": render_systemd_units(policy)})
            except RecoveryError as exc:
                payload = result(False, "schedule", remote=args.remote, error=exc)
    elif args.action == "retention":
        from sandbox.recovery.errors import RecoveryError, result
        if getattr(args, "prune", False):
            state_root = Path(os.environ.get("SANDBOX_HOME", Path.home() / "sandbox")) / "recovery"
            if len(args.profile) != 1 or args.remote:
                payload = result(False, "retention", remote=args.remote, error=RecoveryError(
                    "prune takes exactly one --profile and the --destination, not --remote",
                    "invalid_retention_policy"))
            else:
                payload = service.retention_prune(
                    args.profile[0], keep_count=args.keep_count, state_root=state_root,
                    plan_id=args.plan_id, confirm=args.confirm)
        elif args.remote:
            payload = service.server_capture_retention(
                args.remote, args.backup_id, confirm=args.confirm)
        elif args.confirm:
            payload = result(False, "retention", remote=args.remote, error=RecoveryError(
                "retention deletion requires a verified real recovery set", "protected_operation"))
        else:
            payload = service.retention_plan(
                args.remote, keep_count=getattr(args, "keep_count", 1),
                minimum_age_days=getattr(args, "minimum_age_days", 0),
            )
    else:
        from sandbox.recovery.errors import RecoveryError, result
        payload = result(False, args.action, remote=args.remote, error=RecoveryError(
            f"recovery {args.action} is not available until its verified implementation phase",
            "not_implemented",
        ))
    _emit(payload, args.json)
    if not payload["ok"]:
        raise SystemExit(1)


register_specs((CommandSpec(
    name="recovery", handler=cmd_recovery, owner=__name__, order=200,
    configure=configure_recovery, scope="global", destructive=False,
),))
