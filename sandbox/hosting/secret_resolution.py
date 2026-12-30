"""Private exact-item resolution for explicitly bound hosted Compose inputs."""
from __future__ import annotations

from pathlib import Path

from sandbox.core._hosting import HostingRefusal
from sandbox.secrets.models import SecretBrokerError, SecretOutcomeCode


class HostingSecretRefusal(HostingRefusal):
    """A bounded provider resolution refusal for the hosting command surfaces."""


def require_provider_apply_owner(validated: dict, entry) -> None:
    from sandbox.hosting.server_cli_target import is_owner_target

    if validated["secrets"].get("provider_profiles") and not is_owner_target(entry):
        raise HostingSecretRefusal("hosting_secret_profile_denied",
                                   "hosting use profiles require server-owner apply with protected logging")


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
    after this check. Only a server-owner apply filters its output this way.
    """
    from sandbox.core._secrets import generate_secret
    from sandbox.hosting.apply_output import filter_accepts

    if not validated["secrets"].get("provider_profiles"):
        return
    planned = [generate_secret() for _ in set(missing) & set(validated["secrets"]["generated"].values())]
    if not filter_accepts([*values.values(), *planned]):
        raise _too_large()


def _service(validated: dict):
    from sandbox.core._paths import RUNTIME_DIR
    from sandbox.core._secrets import secret_file
    from sandbox.secrets.context import build_secret_service
    from sandbox.secrets.service import load_secret_project_descriptor

    stack = validated.get("stack")
    if stack:
        template = stack.get("template")
        if not template or not Path(template).is_absolute():
            raise HostingSecretRefusal("hosting_secret_profile_denied",
                                       "stack template context is unavailable")
        root = Path(template).parent.resolve()
    else:
        root = Path(validated["manifest_root"]).resolve()
    return build_secret_service(
        project_root=root, config=load_secret_project_descriptor(root),
        personal_path=secret_file(), runtime_root=RUNTIME_DIR, bootstrap_dependencies=False,
    )


def resolve_provider_values(validated: dict) -> dict[str, str]:
    """Resolve every explicit profile before any personal fallback or hosting write."""
    declarations = validated["secrets"].get("provider_profiles", {})
    if not declarations:
        return {}
    selections = [
        (source, declarations[source], destination)
        for destination, source in sorted(validated["secrets"]["required"].items())
        if source in declarations
    ]
    from sandbox.hosting.apply_output import MAX_FILTER_VALUES
    if len(selections) > MAX_FILTER_VALUES:
        raise _too_large()
    try:
        return _service(validated).resolve_hosting_items(
            selections, project=validated["project"], environment=validated["environment"],
        )
    except HostingSecretRefusal:
        raise
    except SecretBrokerError as exc:
        code = exc.code
    except Exception:
        code = "operation_failed"
    if code in {"hosting_profile_denied", "source_invalid", "source_unknown", "project_root_not_allowed"}:
        raise HostingSecretRefusal("hosting_secret_profile_denied",
                                   "registered hosting profile or source does not match its binding")
    reason = code if code in {outcome.value for outcome in SecretOutcomeCode} else "operation_failed"
    raise HostingSecretRefusal("hosting_secret_unavailable",
                               f"registered hosting item could not be resolved ({reason})")
