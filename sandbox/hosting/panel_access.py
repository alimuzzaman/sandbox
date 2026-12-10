"""Stack-page metadata and explicit sign-in actions for recorded controller targets."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from sandbox.hosting import panel_view
from sandbox.hosting.stack_facts import Fact, url_hostname
from sandbox.hosting.tailnet_names.models import TailnetNameError
from sandbox.hosting.tailnet_names.state import StateStore, default_root

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class SignInUnavailable(Exception):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message
        super().__init__(message)


def _controller_site(remote_name: str, slug: str, registry: dict | None = None):
    """The stack's WordPress from this controller's record and rendered manifest (decision 0011).

    Like the server panel, nothing from applies: no host state, target lock,
    manifest validation or Compose inputs. The panel keeps its old rule that a
    stack behind a private share gate is refused.
    """
    from sandbox.hosting import magic_login
    site = magic_login.resolve(remote_name, name=slug, registry=registry)
    if site.private:
        raise magic_login.SignInError(magic_login.PRIVATE,
                                      "WordPress is behind a private gate; use the stack's share link")
    return site


def sign_in_availability(stack, stack_data, host_state, *, server_records=None) -> panel_view.SignInAvailability:
    if stack['source'] == 'this-server':
        # The same read the button runs (decision 0011): record and manifest only.
        from sandbox.hosting import magic_login
        try:
            site = magic_login.resolve(stack['remote'], name=stack['slug'], registry=stack_data)
        except magic_login.SignInError as exc:
            return {'available': False, 'code': exc.code, 'message': exc.detail}
        refusal = magic_login.panel_refusal(site)
        if refusal is not None:
            return {'available': False, 'code': refusal.code, 'message': refusal.detail}
        return {'available': True, 'code': 'sign_in_available', 'message': 'Sign in to WordPress admin'}
    if stack['source'] != 'controller':
        return {'available': False, 'code': 'sign_in_controller_required',
                'message': 'Sign in from the panel of the server that runs this stack.'}
    from sandbox.hosting import magic_login
    try:
        _controller_site(stack['remote'], stack['slug'], registry=stack_data)
    except magic_login.SignInError as exc:
        return {'available': False, 'code': exc.code, 'message': exc.detail}
    return {'available': True, 'code': 'sign_in_available', 'message': 'Sign in to WordPress admin'}


def sign_in(remote_name: str, slug: str) -> dict:
    """Mint once for a stack this controller applied: magic_login's execs, over SSH."""
    import sandbox.core._remote as remote
    from sandbox.hosting import magic_login
    site = _controller_site(remote_name, slug)
    entry = remote.get_remote(remote_name)
    if not entry or not entry.get('provisioned'):
        raise SignInUnavailable('sign_in_remote_unavailable',
            'The recorded remote is unavailable. Restore its controller registration before signing in.')
    return magic_login.controller_sign_in(site, entry, ttl_seconds=magic_login.PANEL_TTL_SECONDS)


def inbox_names(remote: str) -> dict[int, str]:
    """Recorded active loopback names by port, without remote probes or credentials."""
    names: dict[int, str] = {}
    for name, record in sorted(StateStore(default_root(), remote).load().items()):
        upstream = urlsplit("http://" + record.upstream)
        if record.state == "published" and upstream.hostname in {"127.0.0.1", "localhost", "::1"}:
            if upstream.port is not None:
                names.setdefault(upstream.port, name)
    return names


def fact_views(facts: list[Fact], stack_key: str,
               served: dict[str, list[tuple[str, str]]]) -> list[panel_view.StackFactView]:
    out: list[panel_view.StackFactView] = []
    for fact in facts:
        page = None
        if fact["kind"] == "url":
            owners = {path for key, path in served.get(url_hostname(fact["value"]) or "", [])
                      if key != stack_key}
            page = owners.pop() if len(owners) == 1 else None
        out.append({**fact, "page_path": page})
    return out


def enrich(view: panel_view.HostingView, stack_data: dict, host_state: dict, *, server_records=None) -> None:
    """Add bounded direct relationships and safe access metadata to the polling view."""
    records = stack_data.get("stacks") or {}
    hosts = host_state.get("hosts") or {}
    names_by_remote: dict[str, dict[int, str]] = {}
    served: dict[str, list[tuple[str, str]]] = {}
    for stack in view["stacks"]:
        for row in stack["servers"]:
            hostname = row["hostname"].lower().removesuffix(".")
            served.setdefault(hostname, []).append((stack["key"], stack["page_path"]))
    for stack in view["stacks"]:
        remote, slug = stack["remote"], stack["slug"]
        record = (records.get(f"{remote}/{slug}") or {}) if stack["source"] == "controller" else {}
        if stack["source"] == "this-server":
            for summary in (server_records or {}).get("targets", []):
                if (summary["project"], summary["environment"]) == (stack["project"], stack["environment"]):
                    record = summary.get("owner_share") or {}
                    break
        uses = record.get("uses") or []
        uses = [name for name in uses[:4] if isinstance(name, str) and _SLUG.fullmatch(name)] \
            if isinstance(uses, list) else []
        port = stack["mailpit_port"]
        inbox = None
        reason = None
        if stack["source"] == "this-server":
            # Reuse the bounded, verified server inventory. Controller ACME
            # state is not present on a hosted panel and must not be recreated.
            access = stack["mail_access"]
            if access["status"] == "ready":
                inbox = {"hostname": urlsplit(access["url"]).hostname, "url": access["url"]}
            else:
                reason = "Managed inbox access is unavailable: " + access["reason"]
        else:
            if remote not in names_by_remote:
                try:
                    names_by_remote[remote] = inbox_names(remote)
                except (TailnetNameError, OSError, ValueError):
                    names_by_remote[remote] = {}
                    view["partial_reasons"].append(f"inbox_names_unavailable:{remote}")
            name = names_by_remote[remote].get(port) if port else None
            if name:
                inbox = {"hostname": name, "url": f"https://{name}"}
            else:
                reason = (f"No inbox address recorded. Run sb host tailnet-name add --remote {remote} "
                          f"<inbox-name> --upstream 127.0.0.1:{port}."
                          if port else "This stack declares no mailpit port.")
        evidence = "verified" if stack["last_apply"]["status"] == "succeeded" else "unverified"
        if stack["source"] == "controller":
            entry = hosts.get(f"{remote}/{stack['project']}/{stack['environment']}") or {}
            evidence = "verified" if entry.get("observed_runtime_revision") == stack["commit"] else "unverified"
        if not stack["commit"]:
            evidence = "not_delivered"
        facts = fact_views(stack.pop("facts", []), stack["key"], served)
        stack["page_access"] = {"uses": uses, "facts": facts, "inbox": inbox,
                                "inbox_reason": reason, "revision_status": evidence,
                                "sign_in": sign_in_availability(stack, stack_data, host_state,
                                                                server_records=server_records)}
