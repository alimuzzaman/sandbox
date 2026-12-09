"""Move a Docker WordPress instance to a new RexEnv instance (section 4).

docs/research/rexenv-runtime.md, section 4 and grilling finding 13:
``instance delete`` removes ``snapshots_dir(name)``, so the export goes to an
explicit directory outside every source instance state root, and the RexEnv
copy is created under a new label. The recipe never deletes, stops or
rewrites the source Docker instance; deleting it stays a separate, confirmed
step that the report names.

Steps:
  1. validate the export directory and the target label;
  2. export the database and uploads, with SHA-256 checksums;
  3. create the RexEnv instance under the new label;
  4. import, pin WP_HOME/WP_SITEURL, ``wp search-replace`` the URL;
  5. verify plugins, users, uploads and HTTP.

Steps 2, 3 and 5 are callbacks so the CLI can bind them to the Docker and
RexEnv backends; concrete helpers for each live here.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Iterable, Mapping

from sandbox.runtimes.rexenv import data
from sandbox.runtimes.rexenv.client import RexClient, RexError, allowed_roots
from sandbox.runtimes.rexenv.data import DataError

EXPORT_MANIFEST = "export.json"
EXPORT_FORMAT = 1
DB_FILE = data.DB_FILE
UPLOADS_FILE = data.UPLOADS_FILE
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
STAGES = ("validate", "export", "create", "import", "verify")


class MigrationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- step 1


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _require_reachable(export_dir: Path | str) -> None:
    """Refuse an export the run units cannot see (outside the helper's allowed roots).

    The import reads the dump inside the namespace; outside those roots it
    would fail only after ``wp db reset``.
    """
    roots = allowed_roots()
    resolved = os.path.realpath(str(export_dir))
    if roots is not None and not any(_inside(resolved, os.path.realpath(root)) for root in roots):
        raise MigrationError("export_dir_unreachable",
                             f"{export_dir} is outside the RexEnv allowed roots "
                             f"({', '.join(roots) or 'none'}); export under one of them")


def validate_export_dir(export_dir: Path | str, forbidden_roots: Iterable[Path | str]) -> Path:
    """The export directory, if it is strictly outside every instance state root.

    Refuses when it is inside a root, equal to one, or contains one, or when
    it already holds files. ``forbidden_roots`` must name the source's state
    (instance dir, wp_dir, snapshots_dir); an empty list refuses.
    """
    path = Path(export_dir)
    if not path.is_absolute():
        raise MigrationError("export_dir_not_absolute", "the export directory must be absolute")
    roots = [os.path.realpath(str(root)) for root in forbidden_roots if str(root)]
    if not roots:
        raise MigrationError("export_roots_missing",
                             "name the source instance state roots so the export can avoid them")
    resolved = os.path.realpath(str(path))
    for root in roots:
        if _inside(resolved, root) or _inside(root, resolved):
            raise MigrationError(
                "export_inside_instance_state",
                "the export directory overlaps instance state that instance delete removes; "
                "choose a directory outside it")
    if os.path.lexists(path):
        if os.path.islink(path) or not path.is_dir():
            raise MigrationError("export_dir_unsafe", "the export path is not a plain directory")
        if any(path.iterdir()):
            raise MigrationError("export_dir_not_empty", "the export directory is not empty")
    _require_reachable(path)
    return path


def validate_target_label(source_label: str | None, target_label: str,
                          existing_labels: Iterable[str | None] = ()) -> str:
    """A new label for the RexEnv copy: valid, not the source, not in use."""
    if not isinstance(target_label, str) or not LABEL_RE.fullmatch(target_label):
        raise MigrationError("target_label_invalid",
                             "the target label is 1-63 lowercase letters, digits or '-'")
    if target_label == (source_label or ""):
        raise MigrationError("target_is_source",
                             "the RexEnv copy needs a new label; the source is never replaced")
    if target_label in {label or "" for label in existing_labels}:
        raise MigrationError("target_label_in_use", f"label {target_label} already has an instance")
    return target_label


# ---------------------------------------------------------------- step 2


def export_docker_source(source_wp_dir: Path, export_dir: Path, *,
                         dump_db: Callable[[Path], None], source_url: str,
                         source_label: str | None = None,
                         facts: Mapping[str, Any] | None = None) -> dict:
    """Export the source database and uploads into a validated export_dir.

    ``dump_db(path)`` writes the source's SQL dump to ``path`` (the caller
    runs ``wp db export`` in the Docker instance). ``facts`` carries what
    verification compares against later: ``active_plugins`` and ``users``.
    Reads the source only.
    """
    if not isinstance(source_url, str) or not source_url.startswith(("http://", "https://")):
        raise MigrationError("source_url_invalid", "the source URL must be http or https")
    os.makedirs(export_dir, mode=0o2750, exist_ok=True)
    # The import runs as the instance user: it reads this folder through the
    # instance group. Files made here inherit that group (setgid).
    data._share_with_instance(Path(export_dir), 0o2750)
    db_path = export_dir / DB_FILE
    dump_db(db_path)
    if db_path.is_symlink() or not db_path.is_file() or db_path.stat().st_size == 0:
        raise MigrationError("export_db_failed", "the source database dump is missing or empty")
    os.chmod(db_path, 0o640)
    uploads = data.archive_uploads(Path(source_wp_dir) / "wp-content" / "uploads",
                                   export_dir / UPLOADS_FILE)
    manifest = {
        "format": EXPORT_FORMAT,
        "kind": "docker-to-rexenv",
        "source_label": source_label or "",
        "source_url": source_url.rstrip("/"),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "db_sha256": data.sha256_file(db_path),
        "db_bytes": db_path.stat().st_size,
        "uploads_sha256": uploads["sha256"],
        "uploads_files": uploads["files"],
        "uploads_skipped": uploads["skipped"],
        "facts": dict(facts or {}),
    }
    data._write_json(export_dir / EXPORT_MANIFEST, manifest)
    return manifest


def load_export(export_dir: Path) -> dict:
    """Read the export manifest and check both checksums."""
    path = Path(export_dir) / EXPORT_MANIFEST
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise MigrationError("export_manifest_missing", "the export has no readable manifest") from exc
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(data.MANIFEST_MAX_BYTES + 1)
    try:
        manifest = json.loads(raw) if len(raw) <= data.MANIFEST_MAX_BYTES else None
    except ValueError:
        manifest = None
    if not isinstance(manifest, dict) or manifest.get("format") != EXPORT_FORMAT \
            or manifest.get("kind") != "docker-to-rexenv":
        raise MigrationError("export_manifest_invalid", "the export manifest is not a migration export")
    for name, key in ((DB_FILE, "db_sha256"), (UPLOADS_FILE, "uploads_sha256")):
        file = Path(export_dir) / name
        if file.is_symlink() or not file.is_file():
            raise MigrationError("export_incomplete", f"the export has no {name}")
        if data.sha256_file(file) != manifest.get(key):
            raise MigrationError("export_checksum_mismatch", f"{name} does not match its checksum")
    return manifest


# ---------------------------------------------------------------- step 4


def import_into_rexenv(client: RexClient, binding: Mapping[str, Any], wp_dir: Path,
                       export_dir: Path, *, old_url: str, new_url: str | None = None,
                       key: str | None = None, timeout: int = 1800) -> dict:
    """Import an export into the RexEnv target and move it to the target URL.

    Checks the export and the target binding first, stages the uploads,
    then resets and imports the database, pins WP_HOME and WP_SITEURL, and
    rewrites the old URL everywhere, serialised PHP data included.
    """
    wp_dir = Path(wp_dir)
    new_url = (new_url or str(binding.get("canonical_url") or "")).rstrip("/")
    old_url = (old_url or "").rstrip("/")
    for url in (old_url, new_url):
        if not url.startswith(("http://", "https://")):
            raise MigrationError("url_invalid", "both URLs must be http or https")
    _require_reachable(export_dir)
    manifest = load_export(export_dir)
    data.check_archive(Path(export_dir) / UPLOADS_FILE)
    content = wp_dir / "wp-content"
    uploads = content / "uploads"
    if not data._real_dir(content, "uploads_unsafe", "wp-content"):
        raise MigrationError("target_incomplete", "the target has no wp-content")
    data._real_dir(uploads, "uploads_unsafe", "wp-content/uploads")
    data.verify_site(client, binding, wp_dir)
    run_key = data._run_key(binding, "migrate", key)
    staged = content / f".sandbox-uploads-migrate-{uuid.uuid4().hex[:8]}"
    try:
        files = data.extract_archive(Path(export_dir) / UPLOADS_FILE, staged)
        data.import_database(client, wp_dir, Path(export_dir) / DB_FILE, key=run_key,
                             timeout=timeout, paths=data.site_php(binding))
        data._swap_uploads(uploads, staged)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    data.apply_wp_constants(client, binding, wp_dir, {"WP_HOME": new_url, "WP_SITEURL": new_url},
                            key=f"{run_key}-pin", timeout=120)
    replaced = None
    if old_url != new_url:
        result = data._wp(client, wp_dir, f"{run_key}-replace",
                          ["search-replace", old_url, new_url, "--all-tables", "--precise",
                           "--format=count"],
                          timeout=timeout, code="migrate_search_replace_failed",
                          action="wp search-replace", paths=data.site_php(binding))
        replaced = result.stdout.strip()
    return {"ok": True, "db_sha256": manifest["db_sha256"], "uploads_files": files,
            "old_url": old_url, "new_url": new_url, "replacements": replaced}


# ---------------------------------------------------------------- step 5


def _http_status(url: str, timeout: float = 15) -> int:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
            return getattr(response, "status", None) or response.getcode()
    except urllib.error.HTTPError as exc:
        return exc.code


def _json_lines(text: str) -> Any:
    try:
        return json.loads(text or "null")
    except ValueError:
        return None


def verify_rexenv_target(client: RexClient, binding: Mapping[str, Any], wp_dir: Path,
                         export: Mapping[str, Any], *, key: str | None = None,
                         http_probe: Callable[[str], int] | None = None,
                         timeout: int = 120) -> dict:
    """Compare the target with the export: home URL, plugins, users, uploads, HTTP."""
    wp_dir = Path(wp_dir)
    new_url = str(binding.get("canonical_url") or "").rstrip("/")
    facts = export.get("facts") or {}
    run_key = data._run_key(binding, "verify", key)
    checks: list[dict] = []
    paths = data.site_php(binding)

    def wp(suffix: str, *args: str):
        return client.run(f"{run_key}-{suffix}", data.wp_command(wp_dir, *args),
                          cwd=str(wp_dir), timeout=timeout, paths=paths)

    home = wp("home", "option", "get", "home")
    got = home.stdout.strip().rstrip("/")
    checks.append({"name": "home_url", "ok": home.returncode == 0 and got == new_url,
                   "expected": new_url, "actual": got})

    plugins = wp("plugins", "plugin", "list", "--status=active", "--fields=name", "--format=json")
    active = _json_lines(plugins.stdout) if plugins.returncode == 0 else None
    if isinstance(active, list):
        active = [row.get("name") if isinstance(row, dict) else row for row in active]
    expected_plugins = facts.get("active_plugins")
    if not isinstance(active, list):
        checks.append({"name": "plugins", "ok": False, "detail": "wp plugin list failed"})
    elif isinstance(expected_plugins, list):
        missing = sorted(set(map(str, expected_plugins)) - set(map(str, active)))
        checks.append({"name": "plugins", "ok": not missing, "missing": missing})
    else:
        checks.append({"name": "plugins", "ok": True, "active": len(active),
                       "detail": "no source plugin list to compare"})

    users = wp("users", "user", "list", "--format=count")
    count = users.stdout.strip()
    expected_users = facts.get("users")
    if users.returncode != 0 or not count.isdigit():
        checks.append({"name": "users", "ok": False, "detail": "wp user list failed"})
    elif isinstance(expected_users, int) and not isinstance(expected_users, bool):
        checks.append({"name": "users", "ok": int(count) == expected_users,
                       "expected": expected_users, "actual": int(count)})
    else:
        checks.append({"name": "users", "ok": int(count) > 0, "actual": int(count)})

    uploaded = data.count_files(wp_dir / "wp-content" / "uploads")
    expected_files = export.get("uploads_files")
    checks.append({"name": "uploads", "ok": uploaded == expected_files,
                   "expected": expected_files, "actual": uploaded})

    probe = http_probe or _http_status
    for name, url in (("http_home", f"{new_url}/"), ("http_login", f"{new_url}/wp-login.php")):
        try:
            status = int(probe(url))
        except (OSError, urllib.error.URLError, ValueError) as exc:
            checks.append({"name": name, "ok": False, "url": url,
                           "detail": type(exc).__name__})
            continue
        checks.append({"name": name, "ok": status == 200, "url": url, "status": status})
    return {"ok": all(check["ok"] for check in checks), "checks": checks}


# ---------------------------------------------------------------- orchestration


def _source_report(source_label: str | None) -> dict:
    return {"label": source_label or "", "runtime": "docker", "modified": False,
            "deleted": False}


def migrate_docker_to_rexenv(*, source_label: str | None, target_label: str,
                             export_dir: Path | str,
                             forbidden_roots: Iterable[Path | str],
                             existing_labels: Iterable[str | None] = (),
                             export_source_fn: Callable[[Path], Mapping[str, Any]],
                             create_target_fn: Callable[[str], Mapping[str, Any]],
                             import_target_fn: Callable[[Mapping[str, Any], Path, Mapping[str, Any]],
                                                        Mapping[str, Any]] | None = None,
                             verify_target_fn: Callable[[Mapping[str, Any], Mapping[str, Any]],
                                                        Mapping[str, Any]] | None = None) -> dict:
    """Run the five steps and return a report; never deletes the source.

    ``export_source_fn(export_dir)`` returns the export manifest (see
    ``export_docker_source``). ``create_target_fn(label)`` creates the RexEnv
    instance and returns ``{"client", "binding", "wp_dir"}``. The import and
    verify callbacks default to ``import_into_rexenv`` and
    ``verify_rexenv_target``. A failure stops at its stage; the source is
    left as it was and a created target is left for inspection.
    """
    roots = [Path(root) for root in forbidden_roots]
    report: dict[str, Any] = {
        "ok": False, "stage": "validate", "completed": [],
        "source": _source_report(source_label),
        "target": {"label": target_label, "runtime": "rexenv", "created": False},
        "export": {"dir": str(export_dir)},
    }
    try:
        path = validate_export_dir(export_dir, roots)
        validate_target_label(source_label, target_label, existing_labels)
        report["completed"].append("validate")

        report["stage"] = "export"
        exported = dict(export_source_fn(path))
        load_export(path)
        report["export"].update({"db_sha256": exported.get("db_sha256"),
                                 "uploads_sha256": exported.get("uploads_sha256"),
                                 "uploads_files": exported.get("uploads_files")})
        report["completed"].append("export")

        report["stage"] = "create"
        target = create_target_fn(target_label)
        report["target"]["created"] = True
        binding = target.get("binding") if isinstance(target, Mapping) else None
        if not isinstance(binding, Mapping):
            raise MigrationError("target_binding_missing", "the created target has no binding")
        data.site_id(binding)
        data.native_name(binding)
        target_dir = os.path.realpath(str(target.get("wp_dir") or ""))
        if not os.path.isabs(target_dir) or any(
                _inside(target_dir, os.path.realpath(str(root))) for root in roots):
            raise MigrationError("target_is_source", "the created target sits in the source's state")
        report["target"].update({"native_name": binding.get("native_name"),
                                 "site_id": str(binding.get("site_id")),
                                 "url": binding.get("canonical_url")})
        report["completed"].append("create")

        report["stage"] = "import"
        if import_target_fn is None:
            imported = import_into_rexenv(target["client"], binding, Path(target["wp_dir"]), path,
                                          old_url=str(exported.get("source_url") or ""))
        else:
            imported = import_target_fn(target, path, exported)
        report["import"] = dict(imported)
        report["completed"].append("import")

        report["stage"] = "verify"
        if verify_target_fn is None:
            verified = verify_rexenv_target(target["client"], binding, Path(target["wp_dir"]),
                                            exported)
        else:
            verified = verify_target_fn(target, exported)
        report["verification"] = dict(verified)
        if not verified.get("ok"):
            raise MigrationError("verification_failed",
                                 "the RexEnv copy did not pass verification; the source is unchanged")
        report["completed"].append("verify")
        report["ok"] = True
        report["stage"] = "done"
    except (MigrationError, DataError, RexError, OSError) as exc:
        code = getattr(exc, "code", None)
        report["error"] = {"code": code if isinstance(code, str) else "migration_failed",
                           "message": str(exc) if not isinstance(exc, OSError)
                           else f"{type(exc).__name__} during {report['stage']}"}
    label = source_label or "(default)"
    if report["ok"]:
        report["next_step"] = (f"Check the RexEnv copy {target_label}, then delete the Docker "
                               f"instance {label} as a separate, confirmed step. The export in "
                               f"{export_dir} stays until you remove it.")
    else:
        report["next_step"] = (f"The Docker instance {label} is unchanged. "
                               + ("The RexEnv copy is left for inspection; delete it when done. "
                                  if report["target"]["created"] else "")
                               + f"The export in {export_dir} stays until you remove it.")
    return report


__all__ = [
    "MigrationError", "STAGES", "export_docker_source", "import_into_rexenv", "load_export",
    "migrate_docker_to_rexenv", "validate_export_dir", "validate_target_label",
    "verify_rexenv_target",
]
