from __future__ import annotations
import json
import os
import subprocess
import sys
from pathlib import Path

from sandbox.core import *  # noqa: F401,F403
from sandbox.registry import register
from sandbox.application.context import preflight_project_capability
import sandbox.core._remote as sr
import sandbox.core._proplugins as pro
from sandbox.delivery.exposure import ExposureAttempt, ExposureReplay
from sandbox.delivery.context import source_commit
from sandbox.delivery.routes import prepare_route_verification, observe_routes


_REMOTE_DEPLOY_CAPABILITIES = {
    "wordpress": "wordpress.remote-deploy",
    "compose": "compose.remote-deploy",
}


# See docs/remote-hosting.md and specs/014-remote-vps-hosting/ for the full design
# this module implements. `./sb deploy` is a ONE-WAY, ON-DEMAND push of local
# project state (committed + uncommitted) to a provisioned remote -- never a
# continuous sync daemon. Every deploy REPLACES the remote's uncommitted layer
# rather than stacking (spec FR-007): reset to the just-pushed commit first,
# then apply the CURRENT local diff fresh.

def _fail(remote_name: str | None, message: str, as_json: bool,
          *, source_ref: str | None = None, error_code: str | None = None) -> None:
    if as_json:
        print(json.dumps({
            "ok": False,
            "remote": remote_name,
            "remote_selection": "explicit" if remote_name else None,
            "source_ref": source_ref,
            "resolved_commit": None,
            "error_code": error_code or ("source_not_immutable" if source_ref else "deploy_failed"),
            "pushed_commit": None,
            "uncommitted_files_applied": 0,
            "instance": None,
            "url": None,
            "error": sr.redact_ssh_connection(message),
        }))
        import sys as _sys
        _sys.exit(1)
    die(sr.redact_ssh_connection(message))


def _stack_slug(args) -> str | None:
    # Adapters that build their own args object may carry a non-string; only a
    # real `--stack` value counts.
    slug = getattr(args, "stack", None)
    return slug if isinstance(slug, str) else None


def _stack_link_refusal(args, remote_name: str) -> tuple[str, str] | None:
    """Why `--stack` cannot be honoured, checked before any remote effect (spec 076)."""
    slug = _stack_slug(args)
    if slug is None:
        return None
    from sandbox.hosting import panel_records, stack_registry
    if not getattr(args, "expose", False):
        return ("deploy_stack_requires_expose",
                "--stack records an exposed site; pass --expose (and --domain) with it")
    if not panel_records.SLUG_RE.fullmatch(slug):
        return ("deploy_stack_invalid", "--stack must be a stack slug (lowercase letters, numbers, hyphens)")
    try:
        record = stack_registry.read()["stacks"].get(stack_registry.record_key(remote_name, slug))
    except stack_registry.StackRegistryError as exc:
        return ("deploy_stack_unknown", f"--stack {slug}: {exc.detail}")
    if not isinstance(record, dict):
        return ("deploy_stack_unknown",
                f"--stack {slug}: no stack {slug!r} on remote {remote_name!r}; "
                f"see `sb host stack list --remote {remote_name}`")
    return None


def _record_stack_link(entry: dict, remote_name: str, slug: str, instance: dict,
                       hostname: str, commit: str | None) -> dict:
    """Record a deployed site under its stack, on the remote and in the controller record.

    Best-effort: the deploy already succeeded, so a failure here is reported,
    never raised.
    """
    import time as _time
    from sandbox.hosting import panel_records, stack_registry
    outcome = {"slug": slug, "hostname": hostname, "recorded": False}
    try:
        link = panel_records.build_site_link(
            remote=remote_name, slug=slug, hostname=hostname,
            instance=str(instance.get("instance") or ""), label=str(instance.get("label") or "default"),
            commit=commit, recorded_at=int(_time.time()))
        home = sr.resolve_sandbox_home(entry)
        command = panel_records.remote_write_command(
            panel_records.site_link_path(home, slug, link["hostname"]), panel_records.encode_record(link))
        result = sr.ssh_run(entry, command, timeout=30)
        if result.returncode != 0:
            raise RuntimeError("remote write failed")
        with stack_registry.locked() as registry:
            record = registry.get(remote_name, slug)
            if record is None:
                raise LookupError("stack record disappeared")
            sites = [site for site in record.get("sites") or [] if site.get("hostname") != link["hostname"]]
            sites.append({key: link[key] for key in ("hostname", "instance", "label", "commit", "recorded_at")})
            record["sites"] = sorted(sites, key=lambda site: site["hostname"])
            registry.put(record)
        outcome["recorded"] = True
    except Exception as exc:  # the deploy is done; only the panel link is missing
        outcome["error_code"] = f"stack_link_{type(exc).__name__}"
    return outcome


def _deploy_error_code(error: BaseException, source_ref: str | None) -> str:
    """Map known safe deploy failures to stable machine-readable codes."""
    if isinstance(error, sr.RemoteBranchDiverged):
        return sr.RemoteBranchDiverged.error_code
    if isinstance(error, sr.RemoteHomeResolutionTimeout):
        return sr.RemoteHomeResolutionTimeout.error_code
    if isinstance(error, (sr.RemotePushTimeout, sr.RemotePushNoTime)):
        return error.error_code
    from sandbox.config.public_domain import PublicDomainConfigError
    if isinstance(error, PublicDomainConfigError):
        return PublicDomainConfigError.code
    return "source_not_immutable" if source_ref else "deploy_failed"


def _require_instance_field(instance: dict, field: str):
    value = instance.get(field)
    if value in (None, ""):
        raise RuntimeError(
            f"remote ensure returned no {field!r}; re-run remote provision so "
            "the VPS has the current sandbox runtime"
        )
    return value


def _failed_ensure_cleanup(
    entry: dict,
    target: str,
    baseline: list[dict],
    *,
    label: str = "default",
) -> str:
    """Observe partial creation without treating inventory drift as ownership.

    Another caller can create the only new row while this ensure loses its
    response. Neither the row's name nor its label proves creation authority
    or that the original child has stopped. Retain it for reconciliation.
    """
    try:
        current = sr.list_remote_instances(entry, target)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError):
        return "remote instance cleanup is unverified: could not read post-failure inventory"
    baseline_names = {
        row.get("name") for row in baseline
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    candidates = [
        row.get("name") for row in current
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row.get("name") not in baseline_names
        and (row.get("label") or "default") == label
    ]
    if not candidates:
        return "remote instance cleanup found no new instance"
    return (
        "remote instance state retained: creation ownership and terminal ensure "
        "completion are unverified; inspect this project's remote instances "
        "before resuming the same target"
    )


def _ensure_remote_instance_transactional(entry: dict, target: str, *, label='default',
                                           attempt) -> dict:
    return attempt.ensure(entry, target, label=label, transport=sr)


def _cmd_deploy(cfg, args) -> None:
    """`./sb deploy --project-dir DIR --remote NAME [--json]` -- push the local
    project's current state (committed HEAD + uncommitted changes, including
    untracked files) to a provisioned remote. See docs/remote-hosting.md."""
    sc = _core()
    pd = getattr(args, "project_dir", None) or os.getcwd()
    remote_name = getattr(args, "remote", None)
    source_ref = getattr(args, "source_ref", None)
    if not isinstance(source_ref, str):
        source_ref = None
    # Keep compatibility with direct command adapters that historically called
    # this selector ``ref`` while the documented CLI name is ``--source-ref``.
    if source_ref is None:
        source_ref = getattr(args, "ref", None)
        if not isinstance(source_ref, str):
            source_ref = None
    as_json = bool(getattr(args, "json", False))
    raw_deploy_timeout = getattr(args, "deploy_timeout", None)
    # Hand-built adapters/tests may omit the argparse field; only an explicit
    # integer changes the default instead of treating a mock attribute as input.
    if isinstance(raw_deploy_timeout, bool) or not isinstance(raw_deploy_timeout, int):
        raw_deploy_timeout = None
    try:
        deploy_timeout = sr.normalize_remote_push_timeout(
            (sr.remote_push_timeout_for_current_job() or sr.REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS)
            if raw_deploy_timeout is None else raw_deploy_timeout
        )
        # Time left in a job is for the push, and the steps before it use some:
        # read it again when the push starts. Only an explicit option may let the
        # home lookup, which a hung server can hold, take longer than the default.
        home_timeout = (min(deploy_timeout, sr.REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS)
                        if raw_deploy_timeout is None else deploy_timeout)
    except ValueError as exc:
        _fail(remote_name, str(exc), as_json, source_ref=source_ref)
    except sr.RemotePushNoTime as exc:
        _fail(remote_name, str(exc), as_json, source_ref=source_ref, error_code=exc.error_code)
    explicit_instance = getattr(args, "instance", None)
    if isinstance(explicit_instance, str) and explicit_instance.strip():
        # ``--instance`` is a global selector for observation/control commands,
        # but deploy is project-scoped. Silently ignoring it can push the
        # current checkout while the operator believes another instance was
        # selected, so refuse before remote lookup or staging.
        _fail(
            remote_name,
            "deploy is project-scoped and cannot target --instance NAME; use "
            "--project-dir DIR for the intended checkout (or omit --instance)",
            as_json,
            source_ref=source_ref,
        )
    try:
        pconf = sc.load_project_config(pd)
    except sc.ConfigError as e:
        _fail(remote_name, str(e), as_json, source_ref=source_ref)
    try:
        sr.reject_herd_projects(pconf)
    except ValueError as e:
        _fail(remote_name, str(e), as_json, source_ref=source_ref)
    root = Path(pconf["root"])
    try:
        # The slug derives the remote path and default domain later; an invalid
        # worktree name must be a typed refusal here, before any remote work.
        sr.deploy_target_slug(root)
    except (sc.ConfigError, ValueError) as e:
        _fail(remote_name, f"{e}; set deploySlug in sandbox.config.json to select "
              "the remote deploy path", as_json, source_ref=source_ref)
    project_kind = pconf.get("kind", "wordpress")
    capability = _REMOTE_DEPLOY_CAPABILITIES.get(project_kind)
    if capability is None:
        _fail(remote_name, f"project kind {project_kind!r} does not support remote deployment", as_json,
              source_ref=source_ref)
    is_wordpress = capability == "wordpress.remote-deploy"
    capability_error = preflight_project_capability(cfg, str(root), capability)
    if capability_error is not None:
        _fail(remote_name, capability_error.message, as_json, source_ref=source_ref)
    if not is_wordpress and getattr(args, "plugin_slug", None):
        _fail(remote_name, "--plugin-slug is only supported for WordPress projects", as_json,
              source_ref=source_ref)

    include_paths = getattr(args, "include", None)
    if not isinstance(include_paths, (list, tuple)):
        include_paths = []
    try:
        include_paths = sr.validate_deploy_include_paths(root, include_paths)
    except (ValueError, OSError) as exc:
        _fail(remote_name, str(exc), as_json, source_ref=source_ref)
    advisories = []
    if is_wordpress:
        advisories = _warn_unstaged_composer_vendor(root, include_paths, as_json=as_json)

    if not remote_name:
        _fail(
            remote_name,
            "--remote NAME is required -- which registered remote should this deploy to?",
            as_json, source_ref=source_ref,
        )

    entry = sr.get_remote(remote_name)
    if not entry:
        _fail(remote_name, f"no remote named '{remote_name}' — register it first with "
              f"`./sb remote add {remote_name} <ssh-connection>`", as_json,
              source_ref=source_ref)
    if not entry.get("provisioned"):
        _fail(remote_name, f"remote '{remote_name}' is not provisioned yet — run "
              f"`./sb remote provision {remote_name}` first", as_json,
              source_ref=source_ref)
    if getattr(args, "expose", False):
        from sandbox.hosting.front_door import FrontDoorError, require_capability
        try:
            require_capability(entry, "instance_routes")
        except FrontDoorError as exc:
            _fail(remote_name, str(exc), as_json, source_ref=source_ref)
    stack_refusal = _stack_link_refusal(args, remote_name)
    if stack_refusal is not None:
        _fail(remote_name, stack_refusal[1], as_json, source_ref=source_ref, error_code=stack_refusal[0])

    attempt = None
    instance = None
    public_url = None
    prepared_routes = None
    delivery_summary = None
    pushed_sha = None
    applied = 0
    label = getattr(args, 'label', None) or 'default'
    try:
        # Resolve and validate an immutable source before creating a remote
        # deploy repository.  A bad ref or dirty-tree combination therefore
        # cannot leave any remote-side mutation behind.
        resolved_source = (
            sr.resolve_source_ref(root, source_ref)
            if source_ref is not None else None
        )
        descriptor_files = sr.deploy_project_descriptor_files(root)
        if resolved_source is None:
            diff_text, untracked = sr.capture_uncommitted(root)
        else:
            diff_text, untracked = "", []
        untracked = list(dict.fromkeys([
            *untracked, *descriptor_files, *include_paths,
        ]))
        overlay_snapshot = sr.snapshot_dirty_overlay(
            root, diff_text, untracked,
            max_files=sr.DEPLOY_SNAPSHOT_MAX_FILES,
            max_bytes=sr.DEPLOY_SNAPSHOT_MAX_BYTES,
        )
        covered = bool(getattr(args, 'ensure', False) or getattr(args, 'expose', False))
        if covered:
            capability_result = sr.remote_creation_capability(
                entry, '.', label, kind=project_kind, runtime_mode='compose')
            if capability_result.get('ok') is not True:
                raise ValueError('unsupported_creation_capability')
            commit = resolved_source or source_commit(root)
            # Resolved before any remote write, so an unset base domain refuses first.
            domain = getattr(args, 'domain', None) or (
                sr.default_instance_domain(label, sr.deploy_target_slug(root))
                if getattr(args, 'expose', False) else None)
            declared = getattr(args, 'alias', None)
            aliases = normalize_aliases(declared if isinstance(declared, (list, tuple)) else pconf.get('aliases'), primary=domain, strict=True)
            if getattr(args, 'expose', False):
                prepared_routes = prepare_route_verification(pconf.get('delivery'),
                    runtime_kind=project_kind, primary_hostname=domain, aliases=aliases,
                    application_commit=commit, verify_timeout=getattr(args, 'verify_timeout', None))
            attempt = ExposureAttempt(pconf, remote_name, entry, label=label,
                kind='deploy_exposure', commit=commit, dirty_digest=overlay_snapshot['identity'],
                prepared=prepared_routes, request_id=getattr(args, 'request_id', None))
            attempt.save(phase='source')
            attempt.effect('source_publish', {'commit': commit}, 'unknown')
        target = sr.ensure_deploy_repo(
            entry, root, home_timeout=home_timeout
        )
        branch = (
            sr.current_branch(root, allow_detached=True)
            if resolved_source is None else None
        )
        pushed_sha = sr.push_commits(
            entry, root, target, branch,
            source_ref=source_ref, resolved_sha=commit if covered else resolved_source,
            push_timeout=deploy_timeout if raw_deploy_timeout is not None else (
                sr.remote_push_timeout_for_current_job() or sr.REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS),
            allow_detached=resolved_source is None and branch is None,
        )
        if resolved_source is None:
            # The canonical project descriptor is runtime intent, not a
            # machine override. Carry it even when a checkout keeps it out of
            # Git; without it a ready remote fast-path cannot reconstruct the
            # deployed plugin bind mount.
            applied = sr.update_target_to(
                entry, target, pushed_sha, project_root=root,
                diff_text=diff_text, untracked=untracked,
                overlay_snapshot=overlay_snapshot,
            )
        else:
            # The commit remains immutable; the primary Sandbox descriptor is
            # a separately declared runtime-intent layer. Projects commonly
            # keep it gitignored, but the remote still needs it to reconstruct
            # the exact bind mounts before activation.
            applied = sr.update_target_to(
                entry, target, pushed_sha,
                project_root=root if descriptor_files or include_paths else None,
                untracked=[*descriptor_files, *include_paths],
                overlay_snapshot=overlay_snapshot,
            )
        if attempt is not None:
            attempt.effect('source_publish', {'commit': commit})
        # Pro plugins are a HOST-level catalog, not project state: mirror them
        # before the instance boots so its On-Demand page lists the same slugs
        # the local machine offers. Fail-soft — a project deploy stays valid
        # even when the shared store cannot be pushed.
        pro_plugins = None
        if getattr(args, "pro_plugins", True):
            try:
                pro_plugins = pro.sync(entry, remote_name, cfg=cfg)
            except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
                pro_plugins = {"ok": False,
                               "error": sr.redact_ssh_connection(str(exc), entry)}
        instance = None
        public_url = None
        if getattr(args, "ensure", False) or getattr(args, "expose", False):
            instance = _ensure_remote_instance_transactional(entry, target, label=label, attempt=attempt)
            instance_name = _require_instance_field(instance, "instance")
            if is_wordpress:
                reconciled = sr.reconcile_remote_instance(entry, target, label,
                    creation_context=attempt.context,
                    expected_incarnation=attempt.receipt['instance_incarnation_id'])
                reconciled_name = _require_instance_field(reconciled, "instance")
                if reconciled_name != instance_name:
                    raise RuntimeError(
                        "remote apply selected a different instance than ensure"
                    )
                instance.update(reconciled)
                plugin_slug = (
                    getattr(args, "plugin_slug", None)
                    or pconf.get("slug")
                    or sr.deploy_target_slug(root)
                )
                if plugin_slug not in (pconf.get("plugins_resolved") or {}):
                    sr.activate_remote_plugin(entry, target, instance_name, plugin_slug)
            attempt.evidence('runtime')
        if getattr(args, "expose", False):
            label = instance.get("label") or "default"
            domain = (
                getattr(args, "domain", None)
                or sr.default_instance_domain(label, sr.deploy_target_slug(root))
            )
            public_url = f"https://{domain}"
            port_field = "wordpress_port" if is_wordpress else "http_port"
            port = int(_require_instance_field(instance, port_field))
            if not 1 <= port <= 65535:
                raise RuntimeError(f"remote ensure returned invalid {port_field!r}")
            # Aliases are declared per project so they travel with it; --alias
            # overrides for a one-off. The primary domain is configured first
            # so a failing alias never leaves the instance unreachable on its
            # own hostname.
            declared = getattr(args, "alias", None)
            # argparse gives a list or None; adapters that build their own args
            # object may give neither, and a project declaration is the default.
            if not isinstance(declared, (list, tuple)):
                declared = pconf.get("aliases")
            aliases = normalize_aliases(declared, primary=domain, strict=True)
            attempt.effect('route_primary', {'hostname': domain, 'incarnation': attempt.receipt['instance_incarnation_id']}, 'unknown')
            sr.configure_instance_https_route(entry, domain, port)
            attempt.effect('route_primary', {'hostname': domain, 'incarnation': attempt.receipt['instance_incarnation_id']})
            for index, alias in enumerate(aliases):
                attempt.effect('route_alias_' + str(index), {'hostname': alias, 'incarnation': attempt.receipt['instance_incarnation_id']}, 'unknown')
                sr.configure_instance_https_route(entry, alias, port)
                attempt.effect('route_alias_' + str(index), {'hostname': alias, 'incarnation': attempt.receipt['instance_incarnation_id']})
            # Routes are per-hostname files, so a renamed domain leaves the old
            # one serving. Report it always; only delete when asked, because
            # this reads the whole host and another checkout may own a route
            # this project cannot see in its own config.
            prune = getattr(args, "prune_routes", False) is True
            stale, pruned = [], []
            try:
                stale = [h for h in sr.instance_route_hosts(entry, port)
                         if h != domain and h not in aliases]
            except (RuntimeError, ValueError, subprocess.SubprocessError, OSError):
                # The instance is already exposed and serving at this point.
                # An unreadable route inventory is a reporting gap, not a
                # deploy failure -- unless the caller asked us to act on it.
                if prune:
                    raise
                stale = []
            if stale and prune:
                for host in stale:
                    sr.remove_instance_https_route(entry, host)
                    pruned.append(host)
            if is_wordpress:
                url_result = sr.set_remote_instance_url(entry, target, instance['instance'], public_url,
                    label=label, creation_context=attempt.context,
                    expected_incarnation=attempt.receipt['instance_incarnation_id'])
                for option, status in url_result['writes'].items():
                    attempt.effect('wordpress_url_' + option, {'incarnation': attempt.receipt['instance_incarnation_id']},
                                   'configured' if status == 'succeeded' else 'unknown')
                if url_result['result_code'] != 'remote_instance_url_verified':
                    raise ValueError('remote_instance_url_incomplete')
            instance["url"] = public_url
            instance["aliases"] = aliases
            instance["alias_urls"] = [f"https://{a}" for a in aliases]
            instance["stale_routes"] = [h for h in stale if h not in pruned]
            instance["pruned_routes"] = pruned
            if is_wordpress:
                instance["login_url"] = sr.rewrite_instance_url(
                    instance.get("login_url"), public_url
                ) if instance.get("login_url") else ""
                instance["admin_url"] = f"{public_url}/wp-admin/"
            route_result = observe_routes(prepared_routes)
            attempt.evidence('routes', result='passed' if route_result['result'] == 'verified' else 'failed',
                             state='partial' if route_result['result'] == 'incomplete' else 'known',
                             route_observation=route_result)
            if route_result['result'] != 'verified':
                raise ValueError('delivery_exposure_unverified')
        if attempt is not None:
            delivery_summary = attempt.finish(True)
            if not delivery_summary['delivery_succeeded']:
                raise ValueError('delivery_evidence_incomplete')
    except ExposureReplay as replay:
        payload = replay.response()
        print(json.dumps(payload, sort_keys=True) if as_json else
              'Original delivery ' + replay.operation_id + ': ' + replay.status)
        if not payload['ok']:
            raise SystemExit(1)
        return
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
        if isinstance(e, sr.RemotePushTimeout):
            e = e.advised("sb deploy --deploy-timeout SECONDS")
        if attempt is not None and attempt.operation['finished_at'] is None:
            try:
                delivery_summary = attempt.finish(False, phase=attempt.operation['phase'])
            except (RuntimeError, ValueError, OSError):
                delivery_summary = {'operation_id': attempt.operation['operation_id'],
                                    'reason': 'delivery_record_incomplete', 'delivery_succeeded': False}
        result = {"ok": False, "remote": remote_name,
                 "remote_selection": "explicit",
                 "source_ref": source_ref, "resolved_commit": None,
                 "source_mode": "immutable" if source_ref else None,
                 "error_code": _deploy_error_code(e, source_ref),
                 "pushed_commit": pushed_sha, "uncommitted_files_applied": applied,
                 "instance": {'instance': instance.get('instance')} if instance else None,
                 "url": public_url, "delivery": delivery_summary,
                 "effects": attempt.operation['effects'] if attempt else [],
            "error": sr.redact_ssh_connection(str(e), entry)}
        if as_json:
            print(json.dumps(result))
            import sys as _sys
            _sys.exit(1)
        die(str(e))
        return

    stack_link = None
    if _stack_slug(args) and instance and public_url:
        stack_link = _record_stack_link(entry, remote_name, _stack_slug(args), instance,
                                        public_url.removeprefix("https://"), pushed_sha)
    result = {"ok": True, "remote": remote_name,
             "remote_selection": "explicit",
             "source_ref": source_ref, "resolved_commit": pushed_sha,
             "source_mode": (
                 "immutable" if resolved_source is not None
                 else "detached" if branch is None else "branch"
             ),
             "pushed_commit": pushed_sha,
             "source_immutable": resolved_source is not None,
             "uncommitted_files_applied": applied, "instance": instance,
             "included_paths": include_paths,
             "pro_plugins": pro_plugins,
             "url": public_url, "error": None, "delivery": delivery_summary,
             "advisories": advisories}
    if stack_link is not None:
        result["stack_link"] = stack_link
    if as_json:
        print(json.dumps(result))
    else:
        print(f"Deploying to '{remote_name}'...")
        if source_ref is not None:
            print(f"  pushed source-ref {source_ref!r} ({pushed_sha[:12]}) -> {remote_name}")
        else:
            source_label = "detached HEAD" if branch is None else "HEAD"
            print(f"  pushed {source_label} ({pushed_sha[:7]}) -> {remote_name}")
            print(f"  applied {applied} uncommitted file(s)")
        for advisory in advisories:
            print(f"  advisory: {advisory} (see the warning above)")
        if stack_link is not None:
            print(f"  stack {stack_link['slug']}: " + (
                "site recorded for the web panel" if stack_link["recorded"]
                else f"site not recorded ({stack_link.get('error_code')}); the panel may match it by name"))
        if include_paths:
            print(f"  explicitly included {len(include_paths)} ignored artifact file(s)")
        if pro_plugins and not pro_plugins.get("ok"):
            print(f"  pro plugins: NOT mirrored — {pro_plugins.get('error')}")
        elif pro_plugins and pro_plugins.get("skipped") in (None, "unchanged"):
            state = "already current" if pro_plugins.get("skipped") else "mirrored"
            print(f"  pro plugins: {state} "
                  f"({len(pro_plugins.get('slugs') or [])} on-demand slug(s))")
        if instance:
            print(f"  remote instance: {instance.get('instance')}")
        if public_url:
            print(f"  public URL: {public_url}")
        for alias_url in (instance or {}).get("alias_urls") or []:
            print(f"  alias URL: {alias_url}")
        stale_routes = (instance or {}).get("stale_routes") or []
        if stale_routes:
            print(f"  stale routes still serving this instance: "
                  f"{', '.join(stale_routes)} (remove with --prune-routes)")
        for host in (instance or {}).get("pruned_routes") or []:
            print(f"  removed stale route: {host}")
        source_label = (
            f"immutable source {source_ref!r} ({pushed_sha[:12]})"
            if source_ref is not None else "working tree"
        )
        ok(f"Deployed. {remote_name} now reflects {source_label} as of this command.")


def _warn_unstaged_composer_vendor(root, include_paths, *, as_json: bool) -> list[str]:
    """Warn when a Composer plugin's vendor/ is git-ignored and not included.

    Deploy stages tracked and untracked-but-not-ignored files only, so an
    ignored vendor/ never reaches the remote and the plugin fatals on its
    autoloader while deploy still reports success.
    """
    root_p = Path(root)
    if not (root_p / "composer.json").is_file():
        return []
    if any(str(path).split("/", 1)[0] == "vendor" for path in include_paths or ()):
        return []
    ignored = subprocess.run(["git", "-C", str(root_p), "check-ignore", "-q", "vendor/"],
                             capture_output=True, check=False)
    if ignored.returncode != 0:
        return []
    message = ("warning: composer.json is present but vendor/ is git-ignored and not "
               "staged, so the deployed plugin may fail to load its autoloader. Commit "
               "vendor/, build it on the remote, or pass --include vendor.")
    print(message, file=sys.stderr)
    return ["composer_vendor_not_staged"]

def cmd_deploy(cfg, args):
    # One $SANDBOX_HOME lookup per remote for the whole deploy (push, ensure,
    # expose, stack link); the cache ends with this command.
    with sr.remote_home_cache():
        if getattr(args, 'ensure', False) or getattr(args, 'expose', False):
            with sr.registered_remote_lock(sr.registration_lock_name(getattr(args, 'remote', None))):
                return _cmd_deploy(cfg, args)
        return _cmd_deploy(cfg, args)


register({'deploy': cmd_deploy})
