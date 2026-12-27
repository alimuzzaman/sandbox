from __future__ import annotations
import re

from app import SANDBOX_ROOT, _run_sandbox_json, mcp

try:
    from app import _require_project_capability, _require_project_deployment_capability
except ImportError:
    _require_project_capability = None
    _require_project_deployment_capability = None


def _capability_error(project_dir: str, capability: str):
    """Keep the legacy module-import test harness compatible with old app fakes."""
    if _require_project_capability is None:
        return None
    return _require_project_capability(project_dir, None, capability)


_SSH_CONNECTION_RE = re.compile(
    r"(?:ssh://)?[^\s/@:]+@(?:\[[^\]\s]+\]|[^\s/:]+)(?::\d+)?"
)


def _redact_ssh_connection(value: str) -> str:
    return _SSH_CONNECTION_RE.sub("[redacted SSH target]", value or "")


@mcp.tool()
def remote_deploy(project_dir: str, remote: str, ensure: bool = True,
                  expose: bool = True, domain: str | None = None,
                  plugin_slug: str | None = None,
                  pro_plugins: bool = True,
                  aliases: list[str] | None = None,
                  prune_routes: bool = False,
                  request_id: str | None = None,
                  verify_timeout: int | None = None) -> dict:
    """Deploy the local project's current state (committed HEAD + uncommitted
    changes, including untracked files) to a registered, provisioned remote VPS
    target on demand. One-way, on-demand only — never a continuous sync; the
    remote reflects exactly the working tree as of THIS call. See
    docs/remote-hosting.md, specs/014-remote-vps-hosting/.

    Every deploy REPLACES the remote's uncommitted layer rather than stacking
    on a previous one — a stale diff from an earlier deploy never silently
    survives underneath a new one.

    project_dir: the project to deploy.
    remote: which registered, provisioned remote to deploy to (see `./sb remote
      list`) — required, no default is inferred.

    ensure: when true, boot/refresh the remote project instance after deploy.
    expose: when true, add/update the public HTTPS route. WordPress additionally
      updates home/siteurl; generic Compose projects retain their own URL policy.
    domain: optional public hostname, e.g.
      default-templately-ai-builder.sandbox.asb.bd. If omitted with expose=true,
      CLI defaults to default-<project-slug>.sandbox.asb.bd.
    plugin_slug: optional WordPress-only slug to activate after ensure. Defaults to
      project slug; generic projects reject this argument.
    pro_plugins: when true (default), also mirror this machine's Pro plugin store to
      the remote host so every instance there offers those slugs on demand. Unchanged
      stores are a no-op; a failure never fails the deploy.
    aliases: optional extra hostnames the exposed instance also answers on, e.g.
      a CDN pull-zone origin. Omit to use the project's sandbox.config.json
      `aliases`; pass [] to expose the primary domain only. DNS for each must
      already point at the VPS.
    prune_routes: when true, delete remote routes that proxy to this instance's
      port but are neither the current domain nor a declared alias. Off by
      default — the inventory covers the whole host, so a route may belong to a
      checkout this project's config cannot see. Stale routes are reported as
      instance.stale_routes either way.
    request_id: stable delivery request identity; repeated requests are lookup-only.
    verify_timeout: shared public-route verification budget, 10 to 300 seconds.

    Returns {ok, remote, pushed_commit, uncommitted_files_applied, instance, url,
    pro_plugins, error}.
    """
    if _require_project_deployment_capability is None:
        # Command-forwarding unit harnesses do not compose the full app.
        capability_error = _capability_error(project_dir, "wordpress.remote-deploy")
    else:
        capability_error = _require_project_deployment_capability(project_dir)
    if capability_error:
        return capability_error
    sb = SANDBOX_ROOT / "sb"
    cmd = [str(sb), "deploy", "--project-dir", project_dir, "--remote", remote, "--json"]
    if request_id is not None:
        cmd.extend(["--request-id", request_id])
    if verify_timeout is not None:
        cmd.extend(["--verify-timeout", str(verify_timeout)])
    if ensure:
        cmd.append("--ensure")
    if expose:
        cmd.append("--expose")
    if domain:
        cmd.extend(["--domain", domain])
    if plugin_slug:
        cmd.extend(["--plugin-slug", plugin_slug])
    if aliases is not None:
        # An explicit [] must still override the project declaration, so send a
        # sentinel the CLI reads as "declared, and empty".
        for alias in aliases:
            cmd.extend(["--alias", str(alias)])
        if not aliases:
            cmd.extend(["--alias", ""])
    if prune_routes:
        cmd.append("--prune-routes")
    if not pro_plugins:
        cmd.append("--no-pro-plugins")
    res = _run_sandbox_json(cmd, 1200)
    if res["timed_out"]:
        return {
            "ok": False,
            "remote": remote,
            "pushed_commit": None,
            "uncommitted_files_applied": 0,
            "instance": None,
            "url": None,
            "error": "remote_deploy timed out after 1200s",
        }
    result = res["payload"]
    if isinstance(result, dict) and "remote" in result:
        if isinstance(result.get("error"), str):
            result["error"] = _redact_ssh_connection(result["error"])
        return result
    return {
        "ok": False,
        "remote": remote,
        "pushed_commit": None,
        "uncommitted_files_applied": 0,
        "instance": None,
        "url": None,
        "error": _redact_ssh_connection(
            (res["stderr"] or res["stdout"] or "deploy failed").strip()[:2000]
        ),
    }


@mcp.tool()
def remote_readiness(project_dir: str, remote: str | None = None) -> dict:
    """Can this project run on a remote now? Read-only, one row per aspect
    (registration, reachability, runtime_compatibility, capacity,
    ownership_repair, jobs, handoff), each ready / not_ready / unknown /
    not_applicable, with a CLI remedy for every not_ready or unknown row.

    project_dir: the project whose remote target is checked.
    remote: a registered remote name; omit to use the project's declared
      remote (a project with no remote reports every row not_applicable).

    Only not_ready refuses a later remote submission. Rows that do not finish
    within 60 s are unknown. Same envelope as
    `./sb remote readiness [NAME] --project-dir DIR --json`:
    {ok, action: "readiness", data: {remote, remote_selection, rows,
    disk_safeguards, installed_runtime_revision, taken_at, reusable_until}, error}.
    Disk safeguards report the hosted stack minimum, job scheduler minimum,
    and configured remote reservation floor. An unreadable value is null.
    """
    sb = SANDBOX_ROOT / "sb"
    cmd = [str(sb), "remote", "readiness"]
    if remote:
        cmd.append(remote)
    cmd.extend(["--project-dir", project_dir, "--json"])
    res = _run_sandbox_json(cmd, 120)
    if res["timed_out"]:
        return {"ok": False, "action": "readiness", "data": None,
                "error": {"code": "readiness_timeout",
                          "message": "remote readiness timed out after 120s"}}
    result = res["payload"]
    if isinstance(result, dict) and result.get("action") == "readiness":
        return result
    return {"ok": False, "action": "readiness", "data": None,
            "error": {"code": "readiness_failed", "message": _redact_ssh_connection(
                (res["stderr"] or res["stdout"] or "readiness failed").strip()[:2000])}}
