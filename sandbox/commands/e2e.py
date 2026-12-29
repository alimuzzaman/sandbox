from __future__ import annotations
import json
import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path



from sandbox.application.clean_url_provider import DEFAULT_PROVIDER
from sandbox.core import *  # noqa: F401,F403
from sandbox.core._domains import clean_url_mode
from sandbox.core._instances import _wait_reachable
from sandbox.e2e_toolchain import ManagedPlaywright

from sandbox.registry import register


# Reserved ephemeral label prefix for e2e worker instances — never collides
# with a user's durable labels (default/qa/php81/...) and lets `./sb
# instances` hide these by default (docs/ci-e2e-runner-spec.md §2.2).
_E2E_LABEL_PREFIX = "e2e-w"


_PLAYWRIGHT_CONFIG_NAMES = ("playwright.config.ts", "playwright.config.js",
                           "playwright.config.mjs", "playwright.config.cjs")
_PLAYWRIGHT_CONFIG_DIRS = (".", "tests", "test", "e2e", "tests/e2e")
_PLAYWRIGHT_PREFLIGHT_TIMEOUT = 15

# The descriptor filename + shape a real observed convention writes/reads
# (Templately's scripts/lib/sandbox.js + tests/e2e/utils/wp-env-url.js): a
# SINGLE shared file at the project root, read once when Playwright's config
# module loads. Detected (not assumed) — see _detect_wp_env_port_convention.
_WP_ENV_PORT_FILE = ".wp-env-port"


def _playwright_browser_preflight(
    root: Path, timeout: int = _PLAYWRIGHT_PREFLIGHT_TIMEOUT,
) -> dict | None:
    """Check the project's Playwright Chromium path without installing anything."""
    script = (
        "const names=['playwright','@playwright/test'];"
        "for (const name of names) {"
        " try { const mod=require(name); const browser=mod && mod.chromium;"
        "  if (browser && typeof browser.executablePath === 'function') {"
        "   process.stdout.write(browser.executablePath()); process.exit(0);"
        "  }"
        " } catch (_) {}"
        "}"
        "process.exit(2);"
    )
    try:
        result = subprocess.run(
            ["node", "-e", script], cwd=str(root), capture_output=True,
            text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError:
        return {
            "code": "playwright_node_missing",
            "message": (
                "Node.js is required for the Playwright browser preflight; "
                "install Node or run sb e2e from the project's toolchain."
            ),
        }
    except subprocess.TimeoutExpired:
        return {
            "code": "playwright_preflight_timeout",
            "message": (
                f"Playwright browser preflight timed out after {timeout}s; "
                "no WordPress worker was provisioned."
            ),
        }
    if result.returncode != 0:
        return {
            "code": "playwright_dependency_missing",
            "message": (
                "The project's Playwright dependency could not be resolved; "
                "install project dependencies before running sb e2e."
            ),
        }
    output = (result.stdout or "").strip()
    executable = Path(output.splitlines()[-1]) if output else None
    if executable is None or not executable.is_file():
        return {
            "code": "playwright_browser_missing",
            "message": (
                "Chromium executable for the project's Playwright dependency is "
                "missing; run `pnpm exec playwright install chromium` (or "
                "`npx playwright install chromium`) before rerunning sb e2e. "
                "No WordPress worker was provisioned."
            ),
        }
    return None


def _durable_e2e_job(args) -> str | None:
    """Managed tools may write only into a durable E2E shard's own checkout."""
    from sandbox.jobs.models import validate_job_id
    if (os.environ.get("SANDBOX_DURABLE_EXECUTION_KIND") != "e2e"
            or getattr(args, "shard_index", None) is None):
        return None
    try:
        return validate_job_id(os.environ.get("SANDBOX_DURABLE_JOB_ID"))
    except ValueError:
        return None


def _find_playwright_config(root: Path, explicit: str | None = None) -> Path | None:
    if explicit:
        cand = (root / explicit) if not Path(explicit).is_absolute() else Path(explicit)
        return cand if cand.is_file() else None
    for d in _PLAYWRIGHT_CONFIG_DIRS:
        for name in _PLAYWRIGHT_CONFIG_NAMES:
            cand = root / d / name
            if cand.is_file():
                return cand
    return None


def _detect_wp_env_port_convention(config_path: Path) -> bool:
    """True if the project's OWN playwright config appears to read a single
    shared `.wp-env-port` descriptor for baseURL (observed convention: a
    `scripts/lib/sandbox.js` + `tests/e2e/utils/wp-env-url.js` pair that reads
    `{baseUrl, loginUrl, runtime, instance}` from a repo-root file written by
    `sb ensure --json`). Such a config is NOT worker-aware — every worker
    would share and race the same file — so this gates the workers>1 warning
    in cmd_e2e. Detected by grepping the config for the literal marker
    strings, never assumed."""
    try:
        text = config_path.read_text(errors="replace")
    except OSError:
        return False
    return "wp-env-port" in text or "wp-env-url" in text


def _write_wp_env_port(root: Path, entry: dict) -> None:
    """Write the `.wp-env-port` descriptor a detected project convention
    reads, in its exact observed shape, so `./sb e2e` works against such a
    project without editing the project's own test harness."""
    (root / _WP_ENV_PORT_FILE).write_text(json.dumps({
        "baseUrl": entry.get("url") or f"http://localhost:{entry.get('wordpress_port')}",
        "loginUrl": entry.get("login_url") or "",
        "runtime": "sandbox",
        "instance": entry.get("instance"),
    }, indent=2) + "\n")


def _run_shard(entry: dict, spec: dict, root: Path, config_path: Path | None,
              grep: str | None, extra_args: list[str], timeout: int,
              write_wp_env_port: bool, managed: ManagedPlaywright | None = None) -> dict:
    """Run one Playwright shard against ITS OWN fresh instance.

    Sets the conventional baseURL env vars a project's playwright.config MAY
    read (docs/ci-e2e-runner-spec.md §2.3) — there is no single universal
    Playwright env var for this, so we set several common names. If this
    project's config was detected reading the `.wp-env-port` descriptor
    convention instead, that file is ALSO written (see
    _write_wp_env_port) — belt-and-suspenders, since we can't know in
    advance which mechanism a given project's config actually uses."""
    idx = spec["index"]
    total = spec["total"]
    url = entry.get("url") or f"http://localhost:{entry.get('wordpress_port')}"
    # Provisioning proves that the WordPress container and its local port are
    # up, but Playwright may use the canonical secured/proxied URL instead.
    # Gate the browser process on that exact URL so a proxy/DNS race becomes a
    # bounded, attributable provisioning failure rather than an opaque test
    # navigation timeout. The helper never mutates the instance and treats
    # 2xx--4xx responses as reachable, matching the lifecycle readiness gate.
    if not _wait_reachable(entry, timeout=30):
        return {
            "status": "failed",
            "error": "canonical instance URL did not become reachable before Playwright",
            "url": url,
        }
    if write_wp_env_port:
        _write_wp_env_port(root, entry)
    urls = {
        "SANDBOX_E2E_BASE_URL": url,
        "WP_BASE_URL": url,
        "BASE_URL": url,
        "PLAYWRIGHT_TEST_BASE_URL": url,
    }
    cmd = ["npx", "playwright", "test", f"--shard={idx + 1}/{total}"]
    if config_path is not None:
        if managed is not None:
            config_path = config_path.resolve().relative_to(root.resolve())
        cmd.append(f"--config={config_path}")
    if grep:
        cmd += ["--grep", grep]
    cmd += extra_args
    try:
        if managed is None:
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 cwd=str(root), env={**os.environ, **urls}, timeout=timeout)
        else:
            res = managed.run(cmd, urls, instance=entry)
            if res is None or res.termination_reason:
                reason = res.termination_reason if res is not None else "runner or time budget unavailable"
                return {"status": "failed", "error": f"managed Playwright runner: {reason}", "url": url}
    except subprocess.TimeoutExpired:
        return {"status": "failed", "error": f"timed out after {timeout}s",
                "url": url, "cmd": " ".join(cmd)}
    except FileNotFoundError:
        return {"status": "failed",
                "error": "`npx` not found — Node/npm must be available to run "
                         "Playwright (install Node, or run this from within "
                         "the project's own toolchain).",
                "url": url}
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    return {
        "status": "passed" if res.returncode == 0 else "failed",
        "exit_code": res.returncode,
        "url": url,
        "cmd": " ".join(cmd),
        "output": out[-4000:],
    }


def _shard_specs(workers: int, shard_index: int | None = None,
                 shard_total: int | None = None) -> list[dict]:
    """Return the Playwright shards this coordinator owns.

    A normal invocation owns every shard. Remote durable matrix leaves invoke
    this coordinator with exactly one shard so the controller, rather than an
    opaque nested process, owns each worker's lifecycle and output.
    """
    workers = max(1, int(workers))
    if shard_index is None and shard_total is None:
        return [{"label": f"{_E2E_LABEL_PREFIX}{i}", "index": i, "total": workers}
                for i in range(workers)]
    if shard_index is None or shard_total is None:
        raise ValueError("--shard-index and --shard-total must be supplied together")
    if shard_total <= 0 or shard_index < 0 or shard_index >= shard_total:
        raise ValueError("E2E shard index must be within the positive shard total")
    return [{"label": f"{_E2E_LABEL_PREFIX}{shard_index}",
             "index": shard_index, "total": shard_total}]


def _aggregate_result(result: dict, workers: int) -> dict:
    """Keep each worker's bounded diagnostic output in the durable report."""
    by_worker = []
    passed = failed = 0
    for unit in result["units"]:
        status = unit["status"]
        if status == "passed":
            passed += 1
        else:
            failed += 1
        worker_result = unit.get("result") or {}
        by_worker.append({
            "label": unit["label"],
            "url": (unit.get("provision") or {}).get("url"),
            "status": status,
            "error": unit.get("error") or worker_result.get("error"),
            "exit_code": worker_result.get("exit_code"),
            "output": worker_result.get("output"),
        })
    return {"ok": result["ok"], "workers": workers,
            "concurrency": result["concurrency"],
            "passed": passed, "failed": failed, "by_worker": by_worker}


def _refuse(problem: dict | None, as_json: bool) -> None:
    if problem is None:
        return
    if as_json:
        print(json.dumps({"ok": False, "error": problem}, sort_keys=True))
        raise SystemExit(1)
    die(problem["message"])


def _remote_shard_submissions(*, target, config_path: Path, root_path: Path,
                              workers: int, timeout: int | None, args) -> list:
    """Build one isolated durable job per requested Playwright shard."""
    from sandbox.jobs.models import JobSubmission
    from sandbox.commands.jobs_runtime import (_resolved_execution_policy,
                                               _resolved_project_identity, _source_identity)

    relative_config = config_path.resolve().relative_to(root_path.resolve())
    identity = _resolved_project_identity(target)
    source = _source_identity(target.project_root)
    # These labels become remote workspace paths. A unique run key prevents
    # concurrent E2E submissions from sharing a staged checkout.
    run_key = uuid.uuid4().hex[:10]
    namespace_key = hashlib.sha256(str(target.workspace_label).encode()).hexdigest()[:4]
    policy = _resolved_execution_policy(target, type("PolicyArgs", (), {
        "execution_policy_json": None, "profile": None, "timeout": timeout,
        "stall_seconds": None, "cancel_grace_seconds": None,
        "cancel_on_stall": None, "cleanup_policy": None,
    })())
    submissions = []
    for shard in _shard_specs(workers):
        command = ["sb", "e2e", "--local", "--project-dir", ".", "--workers", "1",
                   "--shard-index", str(shard["index"]), "--shard-total", str(shard["total"]),
                   "--timeout", str(policy.deadline_seconds), "--json"]
        command += ["--playwright-config", str(relative_config)]
        if getattr(args, "concurrency", None):
            command += ["--concurrency", str(args.concurrency)]
        if getattr(args, "grep", None):
            command += ["--grep", args.grep]
        if getattr(args, "keep_on_fail", False):
            command.append("--keep-on-fail")
        if getattr(args, "strict_provision", False):
            command.append("--strict-provision")
        passthrough = [item for item in (getattr(args, "passthrough", None) or ()) if item != "--"]
        if passthrough:
            command += ["--", *passthrough]
        submissions.append(JobSubmission(
            "e2e", target.project_root, identity, "remote",
            f"e2e-{namespace_key}-{run_key}-w{shard['index']}", tuple(command), policy.deadline_seconds,
            source, remote_name=target.remote_name,
            workspace_mode="isolated", output_profile="smart",
            execution_profile=policy.execution_profile, deadline_source=policy.deadline_source,
            deadline_reminder=policy.deadline_reminder, stall_seconds=policy.stall_seconds,
            cancel_grace_seconds=policy.cancel_grace_seconds,
            cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
            execution_policy_provenance=policy.provenance,
        ))
    return submissions


def cmd_e2e(cfg, args) -> None:
    """`./sb e2e --project-dir DIR [--workers N] [--concurrency N] [--grep P]
    [--playwright-config PATH] [--keep-on-fail] [--strict-provision] [--json]
    [-- <playwright args>]` — run Playwright e2e tests with N workers, EACH
    AGAINST ITS OWN FRESH WordPress instance (multi-instance-per-root),
    instead of N workers sharing one site's state. See
    docs/ci-e2e-runner-spec.md §2.

    Each worker is Playwright's own `--shard=i/N` process, run concurrently
    (capped — see --concurrency), targeting a dedicated ephemeral instance
    labelled `e2e-w<i>`. Instances are torn down after the run unless
    --keep-on-fail is passed AND that shard failed.

    Requires the target project to have a Playwright config — searched at the
    project root and common subdirs (tests/, test/, e2e/, tests/e2e/), or pass
    --playwright-config for a nonstandard location. Its `use.baseURL` should
    read one of SANDBOX_E2E_BASE_URL / WP_BASE_URL / BASE_URL /
    PLAYWRIGHT_TEST_BASE_URL from the environment (all four are set per
    shard). If the config is instead detected reading a shared `.wp-env-port`
    descriptor file (an observed convention — see
    _detect_wp_env_port_convention), that file is ALSO written; since that
    convention is a SINGLE shared file (not worker-aware), workers>1 against
    such a project is clamped to 1 with a clear message rather than racing.
    """
    sc = _core()
    pd = getattr(args, "project_dir", None) or os.getcwd()
    try:
        pconf = sc.load_project_config(pd)
    except sc.ConfigError as e:
        die(str(e))
    root = pconf["root"]
    root_path = Path(root)
    as_json = bool(getattr(args, "json", False))

    config_path = _find_playwright_config(root_path,
                                          getattr(args, "playwright_config", None))
    if config_path is None:
        die(f"no playwright config found under {root} (checked root, tests/, "
            f"test/, e2e/, tests/e2e/) — pass --playwright-config, or e2e "
            f"requires an existing Playwright setup in the project.")

    from sandbox.application.context import durable_job_dependencies
    from sandbox.application.target_service import TargetResolutionError
    from sandbox.jobs.models import TargetRequest
    try:
        target = durable_job_dependencies()["target_service"].resolve(TargetRequest(
            project_dir=root, local=bool(getattr(args, "local", False)),
            remote=getattr(args, "remote", None), workspace=getattr(args, "workspace", None),
            required_capability="job.exec" if not getattr(args, "local", False) else None,
            allow_inferred_remote=False,
        ))
    except TargetResolutionError as exc:
        from sandbox.readiness.errors import raise_registration_refusal
        raise_registration_refusal(exc)
        die(f"{exc.code}: {exc}")
    if target.kind == "remote":
        if not config_path.resolve().is_relative_to(root_path.resolve()):
            _refuse({"code": "playwright_config_outside_project",
                     "message": "Remote E2E requires a Playwright config inside --project-dir."}, as_json)
        timeout = getattr(args, "timeout", None)
        workers = max(1, int(getattr(args, "workers", None) or 2))
        submissions = _remote_shard_submissions(
            target=target, config_path=config_path, root_path=root_path,
            workers=workers, timeout=timeout, args=args,
        )
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobAdmissionError, RemoteJobTransport
        try:
            from sandbox.readiness.gate import require_ready
            accepted = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree,
                ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote,
                remote_sb_path=_remote.remote_sb_path, readiness=require_ready).submit_many(submissions)
        except RemoteJobAdmissionError:
            raise
        except Exception as exc:
            die(f"remote E2E acceptance failed: {exc}")
        accepted["workers"] = workers
        accepted.update(_selection(root, args, target))
        from sandbox.application.job_wait import print_wait_command, with_wait_command
        accepted = with_wait_command(accepted, target.remote_name)
        if getattr(args, "json", False): print(json.dumps(accepted, sort_keys=True))
        else:
            print(accepted["parent_job_id"])
            print_wait_command(accepted, target.remote_name)
        return

    preflight = _playwright_browser_preflight(root_path)
    managed_job = _durable_e2e_job(args)
    if managed_job is not None:
        missing_tool = (shutil.which("npx") is None if preflight is None else preflight["code"] in {
            "playwright_node_missing", "playwright_dependency_missing", "playwright_browser_missing",
        })
        if not missing_tool:
            managed_job = None
    if managed_job is None:
        _refuse(preflight, as_json)

    workers = max(1, int(getattr(args, "workers", None) or 2))
    write_wp_env_port = _detect_wp_env_port_convention(config_path)

    if getattr(args, "run_async", False):
        # Detached run (sandbox/core/_asyncjobs.py) — NOT the same model as
        # commands/jobs.py's wp_cli_async (one command in one container); e2e
        # mints multiple instances itself. Re-invoke ourselves without
        # --async so the actual work happens in the detached process.
        # The coordinator keeps this resolved local target: without --local
        # it would select the project's declared remote again.
        argv = [str(ROOT / "sb"), "e2e", "--local", "--project-dir", root,
               "--workers", str(workers), "--json"]
        if getattr(args, "concurrency", None):
            argv += ["--concurrency", str(args.concurrency)]
        if getattr(args, "playwright_config", None):
            argv += ["--playwright-config", args.playwright_config]
        if getattr(args, "grep", None):
            argv += ["--grep", args.grep]
        if getattr(args, "keep_on_fail", False):
            argv.append("--keep-on-fail")
        if getattr(args, "strict_provision", False):
            argv.append("--strict-provision")
        argv += ["--timeout", str(getattr(args, "timeout", None) or 900)]
        passthrough = [a for a in (getattr(args, "passthrough", None) or []) if a != "--"]
        if passthrough:
            argv += ["--"] + passthrough
        jid = launch_background_job(argv, cwd=ROOT)
        print(json.dumps({"ok": True, "job_id": jid, **_selection(root, args, target)}))
        return

    if write_wp_env_port and workers > 1:
        msg = (f"{config_path.name} reads a single shared .wp-env-port "
               f"descriptor (not worker-aware) — {workers} concurrent "
               f"workers would race that one file. Clamping to --workers 1 "
               f"(still gets a genuinely fresh, isolated instance). For true "
               f"N-way parallelism, that project's baseURL resolver needs to "
               f"become worker-index-aware.")
        if not as_json:
            info(msg)
        workers = 1

    concurrency = getattr(args, "concurrency", None)
    keep_on_fail = bool(getattr(args, "keep_on_fail", False))
    strict_provision = bool(getattr(args, "strict_provision", False))
    grep = getattr(args, "grep", None)
    extra_args = [a for a in (getattr(args, "passthrough", None) or []) if a != "--"]
    timeout = int(getattr(args, "timeout", 900) or 900)

    try:
        specs = _shard_specs(workers, getattr(args, "shard_index", None),
                             getattr(args, "shard_total", None))
    except ValueError as exc:
        die(str(exc))
    workers = len(specs)

    if not as_json:
        info(f"e2e: {workers} worker(s), concurrency cap "
             f"{concurrency or '(auto)'}, each on its own fresh instance…")

    def _progress(event):
        if as_json:
            return
        phase, label = event.get("phase"), event.get("label")
        if phase == "provision":
            info(f"  [{label}] provisioning fresh instance…")
        elif phase == "provision_failed":
            info(f"  [{label}] provision FAILED: {event.get('error')}")
        elif phase == "run":
            info(f"  [{label}] running playwright shard…")
        elif phase == "done":
            ok(f"  [{label}] {event.get('status')}")

    with ExitStack() as stack:
        managed = None
        if managed_job is not None:
            scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix=".sandbox-e2e-", dir=root))
            managed = ManagedPlaywright(root_path, Path(scratch), managed_job, timeout,
                                        sandbox_caddy=clean_url_mode(cfg) == DEFAULT_PROVIDER)
            _refuse(managed.prepare(), as_json)
        result = run_across_instances(
            cfg, root, specs,
            worker_fn=lambda entry, spec: _run_shard(entry, spec, root_path,
                                                     config_path, grep, extra_args,
                                                     timeout, write_wp_env_port, managed),
            concurrency=concurrency, keep_on_fail=keep_on_fail,
            strict_provision=strict_provision, on_progress=_progress)

    report = _aggregate_result(result, workers)
    by_worker = report["by_worker"]
    passed = report["passed"]
    failed = report["failed"]

    if as_json:
        report.update(_selection(root, args, target))
        print(json.dumps(report))
        if not report["ok"]:
            import sys as _sys
            _sys.exit(1)
    else:
        print()
        for w in by_worker:
            mark = "✓" if w["status"] == "passed" else "✗"
            print(f"  {mark} {w['label']:<10} {w['status']:<16} {w.get('url') or ''}")
        print()
        if report["ok"]:
            ok(f"e2e: {passed}/{workers} worker(s) passed")
        else:
            die(f"e2e: {failed}/{workers} worker(s) failed")


register({'e2e': cmd_e2e})


def _selection(root: str, args, target) -> dict:
    """``remote_selection`` (and the local notice) for this run's JSON (spec 063)."""
    from sandbox.readiness.notice import run_selection
    return run_selection(root, local=bool(getattr(args, "local", False)), target=target,
                         config_file=getattr(args, "config_file", None))
