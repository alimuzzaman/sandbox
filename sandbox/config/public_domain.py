"""``hosting.public_base_domain``: the domain public remote hostnames go under.

`sb deploy --expose` without `--domain` and `sb preview create` build names
below it (``<label>-<slug>.<base>``). There is no built-in value: a machine
that publishes sites names its own Cloudflare-managed domain in
``$SANDBOX_HOME/sandbox.local.yml``.
"""
from __future__ import annotations

from collections.abc import Mapping
import re

KEY = "hosting.public_base_domain"
_DOMAIN = re.compile(r"(?=.{1,200}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")


class PublicDomainConfigError(ValueError):
    """The base domain is unset or invalid."""

    code = "public_base_domain_unconfigured"


def normalize_base_domain(value: object) -> str:
    text = value.strip().strip(".").lower() if isinstance(value, str) else ""
    if not _DOMAIN.fullmatch(text):
        raise PublicDomainConfigError(f"{KEY} must be a domain name such as sandbox.example.com")
    return text


def machine_public_base_domain(config: Mapping | None) -> str | None:
    """The configured value, normalized; None when unset."""
    hosting = (config or {}).get("hosting")
    if hosting is None:
        return None
    if not isinstance(hosting, Mapping):
        raise PublicDomainConfigError("hosting must be a mapping")
    value = hosting.get("public_base_domain")
    return None if value is None else normalize_base_domain(value)


def configured_public_base_domain() -> str:
    """This machine's base domain, or a refusal that names the setting."""
    from sandbox.config.local_file import LocalConfigError, read_local_config
    try:
        value = machine_public_base_domain(read_local_config())
    except LocalConfigError as exc:
        raise PublicDomainConfigError(str(exc)) from None
    if value is None:
        raise PublicDomainConfigError(
            f"set {KEY} in $SANDBOX_HOME/sandbox.local.yml, or pass the hostname explicitly")
    return value
