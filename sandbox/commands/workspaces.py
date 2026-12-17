"""Feature-owned CLI adapters for explicit workspace lifecycle."""

from __future__ import annotations

import json
import re

from sandbox.application.context import durable_job_dependencies
from sandbox.jobs.models import TargetRequest
from sandbox.registry import CommandSpec, register_specs


def configure_parser(parser) -> None:
    parser.add_argument("action", choices=(
        "create", "list", "status", "migrate", "retire", "reset", "destroy",
        "release", "ttl", "reap", "publish-sync", "reconcile-sync",
    ))
    parser.add_argument("name", nargs="?", default=None,
                        help="on-disk checkout name for release and ttl, as workspace list shows it")
    parser.add_argument("--project-dir", default=".")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true")
    target.add_argument("--remote")
    parser.add_argument("--workspace", "--workspace-label", dest="workspace", default="default")
    parser.add_argument("--project-identity")
    parser.add_argument("--workspace-id")
    parser.add_argument("--plan-id")
    parser.add_argument("--legacy-workspace-id", action="append", default=None,
                        dest="legacy_workspace_ids",
                        help="retire: exact unattributed legacy record id (repeatable)")
    parser.add_argument("--expected-legacy-namespace", help="scope a migration plan to one exact legacy namespace")
    parser.add_argument("--deployment-receipt", help=__import__("argparse").SUPPRESS)
    # Reclaim only: destroy refuses unless this is the workspace's own checkout and is gone.
    parser.add_argument("--removed-checkout", help=__import__("argparse").SUPPRESS)
    parser.add_argument("--generation-id", help=__import__("argparse").SUPPRESS)
    parser.add_argument("--manifest-digest", help=__import__("argparse").SUPPRESS)
    parser.add_argument("--archive-manifest-digest", help=__import__("argparse").SUPPRESS)
    parser.add_argument("--file-count", type=int, help=__import__("argparse").SUPPRESS)
    parser.add_argument("--byte-count", type=int, help=__import__("argparse").SUPPRESS)
    parser.add_argument("--expected-index-generation", type=int,
                        help=__import__("argparse").SUPPRESS)
    parser.add_argument("--inventory-digest")
    parser.add_argument("--index-generation", type=int)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--active-only", action="store_true")
    parser.add_argument("--measure-sizes", action="store_true",
                        help="measure on-disk workspace sizes under a bounded walk "
                             "(default reports null sizes with a reason)")
    parser.add_argument("--mode", default="persistent")
    parser.add_argument("--confirm", "--yes", dest="confirm", action="store_true",
                        help="required before reset or destroy changes a workspace; "
                             "destroy keeps a deploy-src checkout the workspace only "
                             "referenced (checkout_retained): remove it with "
                             "'workspace release <checkout-name>' then "
                             "'workspace reap --checkout <checkout-name> --confirm'")
    # Creation is already idempotent; keep the documented spelling as an
    # explicit acknowledgement without creating a second behavior branch.
    parser.add_argument("--ensure", action="store_true",
                        help="accept idempotent workspace creation")
    parser.add_argument("--ttl", default=None,
                        help="retention duration such as 2h or 14d "
                             "(default 7d for workspaces and one-shot bases); "
                             "ttl: 'default' removes a release or ttl")
    parser.add_argument("--dry-run", action="store_true",
                        help="reap: report what would be reclaimed, change nothing")
    parser.add_argument("--tier", choices=("safe", "tmp", "all"), default="all",
                        help="reap: highest reclaim tier to include (default all)")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="reap: keep candidates whose name matches GLOB (repeatable); "
                             "added to resources.reclaim_exclude from config")
    parser.add_argument("--checkout", "--include", action="append", default=[],
                        dest="checkouts", metavar="GLOB",
                        help="reap: restrict candidates to deploy-src checkouts whose name "
                             "matches GLOB (repeatable); preserves all safety protections "
                             "and leaves every other checkout untouched")
    parser.add_argument("--budget", type=float, default=None)
    parser.add_argument("--json", action="store_true")


_RETENTION_ACTIONS = frozenset({"release", "ttl", "reap"})
_REMOTE_WORKSPACE_RECOVERY = "./sb remote service migrate <name> --confirm --json"
_LOCAL_WORKSPACE_RECOVERY = "./sb workspace migrate --local --json"
_REMOTE_REVISION_STATES = frozenset({"match", "mismatch", "unavailable", "unknown"})
_REMOTE_OWNERSHIP_STATES = frozenset({"proven", "missing", "ambiguous", "unknown"})
# Spec 061: the preflight names the remote in its remedy and reports the
# finite compatibility verdict state.
_REMOTE_NAMED_RECOVERY = re.compile(
    r"\./sb remote service migrate [a-z0-9][a-z0-9_-]* --confirm --json")


def _safe_recovery_command(value) -> bool:
    return isinstance(value, str) and (
        value in {_REMOTE_WORKSPACE_RECOVERY, _LOCAL_WORKSPACE_RECOVERY}
        or _REMOTE_NAMED_RECOVERY.fullmatch(value) is not None)


def _reclaim_excludes(cfg, args) -> tuple[str, ...]:
    configured = ((cfg or {}).get("resources") or {}).get("reclaim_exclude") or ()
    if isinstance(configured, str):
        configured = (configured,)
    patterns = [*configured, *(getattr(args, "exclude", None) or ())]
    return tuple(item for item in patterns if isinstance(item, str) and item)


def _reclaim_includes(args) -> tuple[str, ...]:
    patterns = getattr(args, "checkouts", None) or ()
    return tuple(item for item in patterns if isinstance(item, str) and item)


def cmd_retention(args, cfg=None) -> None:
    """Agent-facing retention: declare done, extend, or reap what expired."""
    from sandbox.resources.context import reclaim_service
    from sandbox.resources.models import redact

    service = reclaim_service(getattr(args, "remote", None))
    if args.action == "reap":
        payload = service.reap(
            dry_run=bool(args.dry_run) or not args.confirm,
            ttl=args.ttl, confirm=bool(args.confirm),
            budget_seconds=args.budget if args.budget is not None else 900,
            tier=getattr(args, "tier", "all") or "all",
            exclude_names=_reclaim_excludes(cfg, args),
            include_names=_reclaim_includes(args),
        )
    elif not args.name:
        from sandbox.core import die
        die(f"workspace {args.action} requires a workspace name")
        return
    elif args.action == "release":
        payload = service.release(args.name)
    else:
        if not args.ttl:
            from sandbox.core import die
            die("workspace ttl requires --ttl (for example --ttl 14d)")
            return
        payload = service.set_ttl(args.name, args.ttl)
    payload = redact(payload)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        error = payload.get("error") or {}
        print(f"workspace {args.action}: {payload.get('status')}"
              + (f" — {error.get('code')}: {error.get('message')}"
                 if error else ""))
        data = payload.get("data") or {}
        if args.action == "ttl" and data.get("expires_at"):
            print(f"  expires: {data['expires_at']}")
        if args.action == "reap":
            from sandbox.workspaces.guidance import (
                reap_empty_selection_lines, reap_filter_header_lines,
            )
            print(f"  dry-run: {bool(data.get('dry_run'))}")
            for line in reap_filter_header_lines(data):
                print(line)
            for item in (data.get("candidates") or ())[:200]:
                print(f"    {item.get('kind')} {item.get('display_name')} "
                      f"[{item.get('reason')}]")
            for item in (data.get("skipped") or ())[:200]:
                print(f"    skipped {item.get('kind')} {item.get('display_name')} "
                      f"[{item.get('reason')}]")
                for command in ((item.get("remedy") or {}).get("commands") or ())[:8]:
                    print(f"      {command}")
            for item in (data.get("outcomes") or ())[:200]:
                print(f"    {item.get('status')} {item.get('resource_id')} "
                      f"[{item.get('reason')}]")
            for line in reap_empty_selection_lines(data):
                print(line)
            if data.get("manifest_path"):
                print(f"  manifest: {data['manifest_path']}")
    if not payload.get("ok"):
        raise SystemExit(1)


def cmd_workspace(_cfg, args) -> None:
    if args.action in _RETENTION_ACTIONS:
        cmd_retention(args, _cfg)
        return
    if (args.action in {"reset", "destroy"} or
            args.action in {"migrate", "retire"} and args.plan_id) and not args.confirm:
        from sandbox.core import die
        die(f"workspace {args.action} requires --confirm")
    service = durable_job_dependencies()["workspace_service"]
    try:
        if args.action in {"publish-sync", "reconcile-sync"}:
            from sandbox.application.workspace_service import (
                SyncPublishRequest, SyncReconcileRequest,
            )
            common = dict(
                workspace_id=args.workspace_id,
                project_identity=args.project_identity,
                generation_id=args.generation_id,
                manifest_digest=args.manifest_digest,
                file_count=args.file_count,
                byte_count=args.byte_count,
                expected_index_generation=args.expected_index_generation,
            )
            request = (
                SyncPublishRequest(
                    **common,
                    archive_manifest_digest=args.archive_manifest_digest,
                    archive_bytes=__import__("sys").stdin.buffer.read(
                        min(max(args.byte_count or 0, 0), 512 * 1024 * 1024)
                        + 16 * 1024 * 1024 + 1),
                ) if args.action == "publish-sync"
                else SyncReconcileRequest(**common)
            )
        else:
            request = TargetRequest(
                args.project_dir, local=args.local, remote=args.remote,
                workspace=args.workspace,
                project_identity=getattr(args, "project_identity", None),
                workspace_id=getattr(args, "workspace_id", None),
                migration_plan_id=getattr(args, "plan_id", None),
                confirm=args.confirm,
                expected_legacy_namespace=getattr(args, "expected_legacy_namespace", None),
                checkout_locator=getattr(args, "checkout_locator", None),
                removed_checkout=getattr(args, "removed_checkout", None),
                deployment_receipt=getattr(args, "deployment_receipt", None),
                inventory_digest=getattr(args, "inventory_digest", None),
                index_generation=getattr(args, "index_generation", None),
                limit=getattr(args, "limit", 50),
                active_only=getattr(args, "active_only", False),
                measure_sizes=getattr(args, "measure_sizes", False),
                mode=getattr(args, "mode", "persistent"),
                legacy_workspace_ids=tuple(getattr(args, "legacy_workspace_ids", None) or ()),
            )
        method = ("publish_sync" if args.action == "publish-sync"
                  else "reconcile_sync" if args.action == "reconcile-sync"
                  else "migration_apply" if args.action == "migrate" and args.plan_id
                  else "migration_plan" if args.action == "migrate"
                  else "retire_apply" if args.action == "retire" and args.plan_id
                  else "retire_plan" if args.action == "retire"
                  else args.action)
        result = getattr(service, method)(request)
    except Exception as exc:
        if args.json:
            code = getattr(exc, "code", "workspace_operation_failed")
            error = {"code": code, "message": str(exc)}
            if code == "workspace_remote_timeout":
                # Protocol 29: a local SSH timeout also names, as fields, that
                # it may be retried, the budget it ran out of and what to do.
                retryable = getattr(exc, "retryable", None)
                timeout_seconds = getattr(exc, "timeout_seconds", None)
                hint = getattr(exc, "hint", None)
                if isinstance(retryable, bool):
                    error["retryable"] = retryable
                if (isinstance(timeout_seconds, int) and not isinstance(timeout_seconds, bool)
                        and timeout_seconds > 0):
                    error["timeout_seconds"] = timeout_seconds
                if isinstance(hint, str) and hint:
                    error["hint"] = hint
            details = getattr(exc, "details", None)
            # Workspace preflight details are finite, adapter-owned values.
            # Preserve only those fields so JSON callers receive the observed
            # state and supported recovery command without leaking arbitrary
            # exception detail from a remote boundary.
            if isinstance(details, dict):
                observed = details.get("observed")
                from sandbox.remote_runtime.verdict import STATES as _COMPATIBILITY_STATES
                if (isinstance(observed, dict) and
                        set(observed) - {"compatibility"} == {"ownership", "runtime_revision_state"} and
                        isinstance(observed.get("ownership"), str) and
                        isinstance(observed.get("runtime_revision_state"), str) and
                        observed.get("ownership") in _REMOTE_OWNERSHIP_STATES and
                        observed.get("runtime_revision_state") in _REMOTE_REVISION_STATES and
                        observed.get("compatibility", "unknown") in _COMPATIBILITY_STATES):
                    error["observed"] = {
                        "ownership": observed["ownership"],
                        "runtime_revision_state": observed["runtime_revision_state"],
                    }
                    if "compatibility" in observed:
                        error["observed"]["compatibility"] = observed["compatibility"]
                if _safe_recovery_command(details.get("recovery_command")):
                    error["recovery_command"] = details["recovery_command"]
            print(json.dumps({
                "ok": False,
                "error": error,
            }, sort_keys=True))
            raise SystemExit(1)
        from sandbox.core import die
        message = str(exc)
        details = getattr(exc, "details", None)
        if (isinstance(details, dict) and
                _safe_recovery_command(details.get("recovery_command"))
                and details.get("recovery_command") not in message):
            message += f"; recovery: {details['recovery_command']}"
        die(f"{getattr(exc, 'code', 'workspace_operation_failed')}: {message}")
    if args.json:
        print(json.dumps(result, sort_keys=True))
    elif args.action == "list":
        index = result.get("index") or {}
        if index.get("complete") is False:
            print("WARNING: " + (result.get("warning") or "workspace index is incomplete") +
                  f" [{index.get('code', 'workspace_index_incomplete')}]")
            if result.get("recovery_command"):
                print(f"  recovery: {result['recovery_command']}")
        for item in result.get("workspaces", []): print(item["label"])
        on_disk = result.get("on_disk") or {}
        if on_disk.get("available") is False:
            print(f"on-disk: unavailable ({on_disk.get('reason')})")
        for entry in on_disk.get("entries", []):
            size = (entry.get("size_bytes") if entry.get("size_bytes") is not None
                    else entry.get("size_reason"))
            print(f"on-disk {'indexed' if entry.get('indexed') else 'UNINDEXED'} "
                  f"{entry.get('path')} size={size} age={entry.get('age_seconds')}s")
        if on_disk.get("truncated"):
            print(f"on-disk: {len(on_disk.get('entries', []))} of "
                  f"{on_disk.get('total')} entries shown")
    elif args.action == "migrate":
        print(result.get("plan_id", "migration") + ": " +
              ("ok" if result.get("ok") else result.get("code", "failed")))
        if result.get("index_complete") is False:
            print("WARNING: " + str(result.get("message") or "workspace index stays incomplete")
                  + f" [{result.get('code', 'workspace_index_incomplete')}]")
            if result.get("next_step"):
                print(f"  next: {result['next_step']}")
    elif args.action == "retire":
        print(result.get("plan_id", "retire") + ": " +
              ("ok" if result.get("ok") else result.get("code", "failed")))
        for item in result.get("records") or result.get("retired") or ():
            print(f"  {'retired' if 'retired' in result else 'planned'} "
                  f"{item.get('workspace_id')} {item.get('namespace')}/{item.get('label')}")
        if result.get("next_step"):
            print(f"  next: {result['next_step']}")
    else:
        from sandbox.workspaces.guidance import lifecycle_lines
        for line in lifecycle_lines(args.action, args.workspace, result,
                                    remote_name=args.remote):
            print(line)
    if result.get("ok") is False:
        raise SystemExit(1)


register_specs((CommandSpec("workspace", cmd_workspace, configure=configure_parser, owner=__name__, scope="global"),))
