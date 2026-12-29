"""Say why WordPress could not put a declared plugin in its configured state.

WP-CLI output can hold URLs, tokens and unrelated host paths, so it is only
matched, never quoted. A result carries a fixed code plus facts that are safe
to print: version numbers, plugin slugs, PHP symbol names, paths inside the
plugin, and the source path the project itself declared.
"""
from __future__ import annotations

import html
import re
import shlex
import stat
from pathlib import Path

_HEADER_BYTES = 8192
_VERSION = r"(\d+(?:\.\d+){0,3})"
_FATAL = re.compile(r"(?:Fatal|Parse) error|critical error on th(?:is|e) (?:web)?site|"
                    r"triggered a fatal error|\bUncaught\b", re.IGNORECASE)
_EXISTS = re.compile(r"destination folder already exists", re.IGNORECASE)
_NOT_IN_DIRECTORY = re.compile(
    r"couldn['’]t find .{0,200} in the wordpress\.org|plugin not found\.",
    re.IGNORECASE)
_AUTOLOAD = re.compile(r"vendor/(?:composer/)?autoload")
MAX_DESCRIBED = 3


def output_text(result: object) -> str:
    """Return the bounded, matchable output of one captured WP-CLI command."""
    parts = []
    for name in ("stderr", "stdout"):
        value = getattr(result, name, "")
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str):
            parts.append(value[-32768:])
    return html.unescape("\n".join(parts))


def _entry_headers(plugin: Path) -> list[str] | None:
    """Heads of the PHP files WordPress scans for a header; None if unreadable."""
    try:
        files = sorted(p for p in plugin.iterdir() if p.suffix == ".php")
        heads = []
        for path in files:
            with path.open("rb") as handle:
                heads.append(handle.read(_HEADER_BYTES).decode("utf-8", errors="replace"))
        return heads
    except OSError:
        return None


def required_plugins(plugin: Path) -> list[str]:
    """Slugs from the plugin's ``Requires Plugins`` header."""
    for head in _entry_headers(plugin) or []:
        match = re.search(r"^[ \t/*#@]*Requires Plugins[ \t]*:[ \t]*(.*?)[ \t\r]*$", head,
                          re.IGNORECASE | re.MULTILINE)
        if match:
            return [slug for slug in (part.strip() for part in match[1].split(","))
                    if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug)]
    return []


def _blocked_directory(source: Path, mounts: list[Path]) -> tuple[Path, str] | None:
    """First mounted directory on the way to ``source`` the web user cannot pass.

    Docker creates the folders above a bind mount itself, so the host modes of
    those (often a private home directory) say nothing about the container.
    """
    try:
        resolved = source.resolve(strict=True)
        for directory in [*reversed(resolved.parents), resolved]:
            if not any(directory.is_relative_to(mount) for mount in mounts):
                continue
            mode = directory.stat().st_mode
            if directory == resolved and stat.S_ISDIR(mode):
                if mode & 0o005 != 0o005:
                    return directory, "o+rx"
            elif stat.S_ISDIR(mode) and not mode & 0o001:
                return directory, "o+x"
    except OSError:
        return None
    return None


def _missing_autoloader(plugin: Path, output: str) -> bool:
    try:
        if (plugin / "vendor" / "autoload.php").exists():
            return False
        if _AUTOLOAD.search(output):
            return True
        if not (plugin / "composer.json").is_file():
            return False
    except OSError:
        return False
    return bool(re.search(r"Class \"?[\w\\]+\"? not found", output)
                or any(_AUTOLOAD.search(head) for head in _entry_headers(plugin) or []))


def _inside(path: str, slug: str, plugin: Path) -> str:
    """Path relative to the plugin, or empty when it lies elsewhere."""
    roots = [f"/wp-content/plugins/{slug}/"]
    try:
        roots.append(f"{plugin.resolve()}/")
    except (OSError, RuntimeError):
        pass
    for root in roots:
        _before, found, relative = path.partition(root)
        if found and re.fullmatch(r"[\w./-]{1,160}", relative):
            return relative
    return ""


def _fatal_reason(output: str, slug: str, plugin: Path) -> str:
    detail = "it stops with a PHP fatal error"
    for pattern, text in (
        (r"Class \"?([\w\\]{1,120})\"? not found", "class {} not found"),
        (r"Call to undefined (?:function|method) ([\w\\:]{1,120})\(\)", "{}() is undefined"),
        (r"Uncaught ([\w\\]{1,80})", "uncaught {}"),
    ):
        match = re.search(pattern, output)
        if match:
            detail += f" ({text.format(match[1])})"
            break
    required = re.search(r"Failed opening required '([^'\n]+)'", output)
    missing = _inside(required[1], slug, plugin) if required else ""
    if missing:
        return f"{detail}: required file {missing} is missing"
    for match in re.finditer(r"\bin (/[^\s:]+\.php)(?::| on line )(\d+)", output):
        where = _inside(match[1], slug, plugin)
        if where:
            return f"{detail} at {where}:{match[2]}"
    return detail


def describe(slug: str, *, wanted: str, status: str | None, states_known: bool,
             plugin: Path, kind: str, declared: Path | None, output: str,
             installed: bool, inactive_requirements: list[str],
             declared_active: set[str], mounts: list[Path], instance: str,
             project_dir: str) -> dict[str, str]:
    """Return ``{plugin, code, reason, fix}`` for one unresolved plugin.

    ``output`` is the output of the last command run for this plugin alone and
    ``installed`` is whether its own install command, if any, succeeded.
    """
    key = f"plugins.{slug}"
    wp = f"./sb wp --instance {shlex.quote(instance)}"
    apply = f"./sb apply --project-dir {shlex.quote(str(project_dir))}"
    shown = declared if declared is not None else f"wp-content/plugins/{slug}"

    def result(code: str, reason: str, fix: str) -> dict[str, str]:
        return {"plugin": slug, "code": code, "reason": reason, "fix": fix}

    if not states_known:
        return result("wordpress_unavailable",
                      "`wp plugin list` failed, so WordPress itself does not answer WP-CLI",
                      f"run `{wp} plugin list --skip-plugins` to see its error")
    if status is None:
        if kind != "path" and not plugin.exists():
            if installed or _EXISTS.search(output):
                return result(
                    "folder_name_mismatch",
                    f"the package installed, but not as wp-content/plugins/{slug}",
                    f"rename {key} in the project config to the folder name inside the package")
            if kind == "org" and _NOT_IN_DIRECTORY.search(output):
                return result(
                    "not_on_wordpress_org", f"WordPress.org has no plugin with the slug {slug}",
                    f"correct the slug, or give {key} a `path` or `zip` in the project config")
            origin = ("the zip URL configured for it" if kind == "zip" else "WordPress.org")
            return result(
                "download_failed", f"it could not be downloaded or unpacked from {origin}",
                (f"check the `zip` URL of {key} in the project config, then rerun" if kind == "zip"
                 else f"run `{wp} plugin install {slug}` to see the error, then rerun"))
        heads = _entry_headers(plugin)
        if heads is not None and not any(
                re.search(r"^[ \t/*#@]*Plugin Name[ \t]*:", head, re.IGNORECASE | re.MULTILINE)
                for head in heads):
            return result("no_plugin_file",
                          f"no PHP file directly in {shown} has a `Plugin Name:` header",
                          f"point {key} in the project config at the folder that holds "
                          "the main plugin file")
        blocked = _blocked_directory(plugin, mounts)
        if blocked:
            return result(
                "source_not_readable",
                f"the web user in the container cannot open {blocked[0]} (on the way to {shown})",
                f"run `chmod {blocked[1]} {shlex.quote(str(blocked[0]))}`, then rerun")
        return result("not_visible_in_container",
                      f"{shown} exists on the host, but WordPress in the container does not list it",
                      f"run `{apply}` to recreate the web container with current mounts")
    if wanted != "active":
        return result("still_active", "WordPress still reports it active after deactivation",
                      f"run `{wp} plugin deactivate {slug} --skip-plugins` to see the error")

    both = re.search(rf"requires WordPress {_VERSION} and PHP {_VERSION}", output)
    php = both or re.search(rf"requires PHP {_VERSION}", output)
    core = both or re.search(rf"requires WordPress {_VERSION}", output)
    if php:
        needs = php[php.lastindex]
        also = f" and WordPress {both[1]}" if both else ""
        return result("requires_php", f"it needs PHP {needs}{also} or newer",
                      f"set `phpVersion` to \"{needs}\" or newer in the project config"
                      + (" and update `wpVersion`" if both else "") + f", then run `{apply}`")
    if core:
        return result("requires_wp", f"it needs WordPress {core[1]} or newer",
                      f"remove `wpVersion` or raise it in the project config, then run `{apply}`")
    fatal = bool(_FATAL.search(output))
    if inactive_requirements and (
            not fatal or re.search(r"requires \d+ plugins? to be installed", output)):
        names = ", ".join(inactive_requirements)
        undeclared = [name for name in inactive_requirements if name not in declared_active]
        return result("missing_dependency", f"it requires {names}, which is not active",
                      ("set " + ", ".join(f'"{name}": true' for name in undeclared)
                       + " in `plugins` in the project config, then rerun") if undeclared
                      else f"repair {names} first; it is declared but failed too")
    if _missing_autoloader(plugin, output):
        if declared is None:
            return result("vendor_missing", "its package has no vendor/autoload.php",
                          f"point {key} at a built zip or a built checkout")
        return result(
            "vendor_missing", f"vendor/autoload.php is missing in {shown}",
            f"run `composer install -d {shlex.quote(str(declared))}`, then rerun; for a remote "
            "commit vendor/ or use `./sb deploy --ensure --include vendor/`")
    see = f"run `{wp} plugin activate {slug} --skip-plugins` to see the full error"
    if fatal:
        return result("fatal_on_load", _fatal_reason(output, slug, plugin), see)
    return result("unknown", "it is installed but stays inactive, with no recognised cause", see)


def source_missing(slug: str, declared: Path) -> dict[str, str]:
    return {"plugin": slug, "code": "source_missing",
            "reason": f"its configured folder {declared} does not exist",
            "fix": f"create that folder or correct plugins.{slug} in the project config, "
                   "then rerun"}


def render(failures: list[dict[str, str]]) -> str:
    """One bounded line for the error text; the JSON output has every plugin."""
    parts = [f"{item['plugin']}: {item['code']}: {item['reason']}. Fix: {item['fix']}"
             for item in failures[:MAX_DESCRIBED]]
    if len(failures) > MAX_DESCRIBED:
        parts.append(f"{len(failures) - MAX_DESCRIBED} more in error.plugins with --json")
    return " | ".join(parts)
