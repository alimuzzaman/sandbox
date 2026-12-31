"""Private exact-item resolution for explicitly bound hosted Compose inputs."""
from __future__ import annotations

import re
from pathlib import Path

from sandbox.core._hosting import HostingRefusal
from sandbox.secrets.models import SecretBrokerError, SecretOutcomeCode


class HostingSecretRefusal(HostingRefusal):
    """A bounded provider resolution refusal for the hosting command surfaces."""


class KeyStorePythonRequired(BaseException):
    """Ends a host command that has changed nothing yet, so that it can start in the CLI venv.

    Like ``SystemExit`` it passes every ``except Exception``: a lock or a temporary
    folder is given back on the way, and no command reports it as its own failure.
    """


def require_key_store_python(validated: dict) -> None:
    """Leave a Python that cannot open the key store; call this before the first effect.

    An operating system's Python can have PyYAML and lack the key store library. ``sb``
    then runs there, and no Infisical item could be read.
    """
    if not validated.get("secrets", {}).get("provider_profiles") or validated.get("environment_unnamed"):
        return
    from sandbox.core._config import can_restart_in_cli_venv
    if not can_restart_in_cli_venv():
        return
    from sandbox.secrets.credentials.base import CredentialStoreError
    from sandbox.secrets.credentials.manifest import create_credential_store
    try:
        store = create_credential_store(bootstrap_dependencies=False)
    except RuntimeError:  # No key store on this platform: the read itself says so.
        return
    try:
        store.prepare()
    except CredentialStoreError:
        raise KeyStorePythonRequired from None


def owner_scoped(validated: dict) -> bool:
    """Whether the use profiles come from the config of the Sandbox home itself."""
    return validated["secrets"].get("provider_scope") == "owner"


def _require_named_environment(validated: dict) -> None:
    """A branch can rename its only environment, so the owner's items need the caller's word."""
    if validated.get("environment_unnamed"):
        raise HostingSecretRefusal("hosting_secret_profile_denied",
                                   "--environment is required with secrets.provider_scope: owner")


def require_protected_apply(validated: dict, entry, *, local_images: bool = False) -> None:
    """Refuse an apply of Infisical items whose output or images Sandbox cannot protect.

    A server owner applies either scope with protected logging. Direct SSH and
    ``--local-images`` need the owner scope: a project-scoped credential is bound
    to one checkout folder, and those deploys use a new one each time.
    """
    from sandbox.hosting.server_cli_target import is_owner_target

    if not validated["secrets"].get("provider_profiles"):
        return
    _require_named_environment(validated)
    if not owner_scoped(validated):
        if local_images:
            raise HostingSecretRefusal("hosting_secret_profile_denied",
                                       "--local-images needs hosting use profiles with secrets.provider_scope: owner")
        if not is_owner_target(entry):
            raise HostingSecretRefusal(
                "hosting_secret_profile_denied",
                "hosting use profiles need a server-owner apply, or secrets.provider_scope: owner")
    if not is_owner_target(entry):
        _require_direct_receiver(entry)


def _require_direct_receiver(entry) -> None:
    """Prove before any effect that the server can scrub the apply output itself."""
    import subprocess
    from sandbox.core import _remote as remote
    from sandbox.hosting.apply_output import direct_command

    try:
        result = remote.ssh_run(entry, direct_command("direct_ready"), timeout=30)
        answer = (result.stdout or "").strip() if result.returncode == 0 else ""
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise HostingSecretRefusal("hosting_secret_output_unavailable",
                                   "the server did not answer the check for protected apply output") from None
    if answer == "unsafe_home":
        raise HostingSecretRefusal("hosting_secret_output_unavailable",
                                   "the server's Sandbox home is reached through a symbolic link")
    if answer != "ready":
        raise HostingSecretRefusal(
            "hosting_secret_output_unavailable",
            "the server's Sandbox cannot protect the apply output; update it to this revision "
            "(it needs Python 3.12 or newer) first")


def _too_large() -> HostingSecretRefusal:
    from sandbox.hosting.apply_output import MAX_FILTER_BYTES, MAX_FILTER_VALUE_BYTES, MAX_FILTER_VALUES

    return HostingSecretRefusal(
        "hosting_secret_values_too_large",
        f"the secrets of an environment with Infisical items may hold at most {MAX_FILTER_VALUES} values, "
        f"{MAX_FILTER_VALUE_BYTES // 1024} KiB in one value and {MAX_FILTER_BYTES // 1024} KiB in total, "
        "so that apply can redact them")


def require_redactable_environment(validated: dict, values: dict[str, str], missing) -> None:
    """Refuse a set the apply output filter cannot hold, before any reservation.

    Missing generated secrets count too, because ``--generate`` creates them
    after this check.
    """
    from sandbox.core._secrets import generate_secret
    from sandbox.hosting.apply_output import filter_accepts

    if not validated["secrets"].get("provider_profiles"):
        return
    planned = [generate_secret() for _ in set(missing) & set(validated["secrets"]["generated"].values())]
    if not filter_accepts([*values.values(), *planned]):
        raise _too_large()


# One plain server address, `scheme://[user@]host[:port]/path` or `[user@]host:path`.
# Git contacts `one` for `https://one#@two/app` and for `ssh://[one]@two/app`, so each
# part lists what it accepts, and any other address is no match. A path is made of the
# segments that a profile's `repository` can name, so `..` and `//` are no match either.
# `~` only starts a segment: Git asks for `~team/app` when it gets `host:x~team/app`.
_SSH_USER = r"(?:[a-z0-9_][a-z0-9._-]*@)?"
_ORIGIN_URL = re.compile(
    r"(?:(?:https?://(?:[a-z0-9._~%!$&'()*+,;=:-]*@)?|git://|(?:ssh|git\+ssh|ssh\+git)://" + _SSH_USER + ")"
    r"(?P<host>[a-z0-9][a-z0-9.-]*)(?::[0-9]+)?/"
    r"|" + _SSH_USER + r"(?P<scp_host>[a-z0-9][a-z0-9.-]*):/?)"
    r"(?P<path>~?[a-z0-9_][a-z0-9._-]*(?:/~?[a-z0-9_][a-z0-9._-]*)*)/?")


def _origin_repository(url: str) -> str:
    """``host/path`` in lower case and without ``.git``, or empty for any other origin.

    `normalize_repo` labels a stack for people. This decides who gets a value, so it
    is stricter.
    """
    # Lowercasing turns a few other letters into ASCII ones, so check that first.
    match = _ORIGIN_URL.fullmatch(url.lower()) if url.isascii() else None
    return f"{match['host'] or match['scp_host']}/{match['path'].removesuffix('.git')}" if match else ""


def _source_repository(validated: dict) -> str:
    """``host/path`` of the Git origin of the checkout that holds the manifest.

    A branch cannot change it: Git never takes ``.git/config`` from a commit, and
    an include of a tracked file does not count here. Empty without one such origin,
    or when Git does not track the manifest that would use it.
    """
    import subprocess
    from sandbox.core import _remote as remote

    def git(*arguments):
        return subprocess.run(["git", *arguments], cwd=str(folder), env=remote.git_environment(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              check=False, timeout=15)

    stack = validated.get("stack")
    # `build-local` validates a copy of the commit, whose origin is the checkout itself.
    folder = validated.get("checkout_root")
    # Those two take the manifest from a commit. A plain one is read from the disk, and a
    # folder that Git ignores has the origin of the checkout around it.
    on_disk = folder is None and not stack
    if folder is None and stack:
        folder = Path(stack["template"]).parent if Path(stack.get("template") or "").is_absolute() else None
    elif folder is None:
        folder = validated["manifest_root"]
    if folder is None:
        return ""
    try:
        if on_disk and git("ls-files", "--error-unmatch", "--", "sandbox.hosting.yml").returncode != 0:
            return ""
        found = git("config", "--local", "--no-includes", "--null", "--get-all", "remote.origin.url")
    except (OSError, subprocess.SubprocessError):
        return ""
    # Git fetches from the first URL and pushes to all of them, so they must agree.
    origins = {_origin_repository(url) for url in found.stdout.split("\0")[:-1]} if found.returncode == 0 else ()
    return next(iter(origins)) if len(origins) == 1 else ""


def _service(validated: dict):
    from sandbox.config.secrets import owner_secret_descriptor
    from sandbox.core._paths import BASE, RUNTIME_DIR
    from sandbox.core._secrets import secret_file
    from sandbox.secrets.context import build_secret_service
    from sandbox.secrets.service import load_secret_project_descriptor

    stack = validated.get("stack")
    if owner_scoped(validated):
        # Only this machine's owner writes the Sandbox home's config. The manifest
        # names a profile; it can neither define one nor move its source.
        root = Path(BASE).resolve()
        try:
            config = owner_secret_descriptor(root)
        except Exception:  # A parser error can quote the file.
            raise HostingSecretRefusal(
                "hosting_secret_profile_denied",
                "the config of the Sandbox home, which holds the owner's hosting use profiles, "
                "is missing or invalid") from None
    elif stack:
        template = stack.get("template")
        if not template or not Path(template).is_absolute():
            raise HostingSecretRefusal("hosting_secret_profile_denied",
                                       "stack template context is unavailable")
        root = Path(template).parent.resolve()
        config = load_secret_project_descriptor(root)
    else:
        root = Path(validated["manifest_root"]).resolve()
        config = load_secret_project_descriptor(root)
    return build_secret_service(
        project_root=root, config=config,
        personal_path=secret_file(), runtime_root=RUNTIME_DIR, bootstrap_dependencies=False,
    )


def resolve_provider_values(validated: dict) -> dict[str, str]:
    """Resolve every explicit profile before any personal fallback or hosting write."""
    declarations = validated["secrets"].get("provider_profiles", {})
    if not declarations:
        return {}
    _require_named_environment(validated)
    selections = [
        (source, declarations[source], destination)
        for destination, source in sorted(validated["secrets"]["required"].items())
        if source in declarations
    ]
    from sandbox.hosting.apply_output import MAX_FILTER_VALUES
    if len(selections) > MAX_FILTER_VALUES:
        raise _too_large()
    repository = _source_repository(validated)
    try:
        return _service(validated).resolve_hosting_items(
            selections, project=validated["project"], environment=validated["environment"],
            repository=repository, repository_required=owner_scoped(validated),
        )
    except HostingSecretRefusal:
        raise
    except SecretBrokerError as exc:
        code = exc.code
    except Exception:
        code = "operation_failed"
    if code == "hosting_repository_denied":
        raise HostingSecretRefusal(
            "hosting_secret_profile_denied",
            "the hosting use profile does not name the Git origin of this checkout as its repository "
            f"({repository or 'it has no such origin, or Git does not track the manifest'})")
    if code in {"hosting_profile_denied", "source_invalid", "source_unknown", "project_root_not_allowed"}:
        raise HostingSecretRefusal("hosting_secret_profile_denied",
                                   "registered hosting profile or source does not match its binding")
    reason = code if code in {outcome.value for outcome in SecretOutcomeCode} else "operation_failed"
    raise HostingSecretRefusal("hosting_secret_unavailable",
                               f"registered hosting item could not be resolved ({reason})")
