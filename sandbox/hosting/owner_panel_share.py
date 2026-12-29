"""Fixed create/list/revoke for an admitted Tailnet panel on the installed owner.

The controller path remains separate. No failure here falls back to a remote,
SSH, an invented original job or the paused URL/network sharing authority.

Only create binds the full applied snapshot (owner_panel_gate.bind) and holds
the target apply lease. List and revoke find the stack's running gate by its
Compose labels (owner_panel_gate.locate) and read no apply evidence, so a
migrate, restart or re-lay cannot block them. The gate keeps links and
sessions on a tmpfs: a link whose gate is not running, or is another container
than the one it was minted into, is already gone, and is recorded as revoked.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import io
import time
import uuid
from pathlib import Path

from sandbox.hosting import login_service as login
from sandbox.hosting import panel_records
from sandbox.hosting import share
from sandbox.hosting import owner_panel_gate as gate
from sandbox.hosting.owner_share_record import digest
from sandbox.hosting.owner_share_store import Store, apply_lease, release_retained
from sandbox.hosting.share import ShareRefusal, stack_page


def _context(grant):
    summary, facts = grant.summary, grant.summary["owner_share"]
    slug = summary["stack"]["slug"]
    links = panel_records.read_server_records(Path(grant.owner.sandbox_home) / "runtime")["links"]
    linked = tuple(row for row in links if row["slug"] == slug and row["remote"] == summary["remote"])
    record = {**summary["stack"], "uses": facts["uses"],
              "hostnames": [route["hostname"] for route in summary["routes"]]}
    return stack_page.TargetContext(grant.request.remote, slug, grant.validated,
        grant.validated["login_service"], record, linked, summary["commit"], "serving")


def _binding(grant):
    return {"stack": grant.summary["stack"]["slug"], "snapshot": grant.snapshot,
            "applied_digest": digest(grant.summary["owner_share"]),
            "gate_id": grant.gate_id, "wordpress_id": grant.wordpress_id,
            "docker_daemon": grant.docker_daemon}


def _same_original(grant, original):
    if _binding(grant) != original:
        raise gate._refuse("owner_share_original_target_changed")


def _audit(store, request, op, *, outcome, link_id=None, expires_at=None, code=None, kind=None):
    # The approved policy admits a panel peer, not a named operator.
    share.append_audit(share.audit_record(op, remote=request.remote, target=f"stack:{request.stack}",
        entry=share.SHARE_ENTRY, kind=kind, outcome=outcome, code=code, link_id=link_id, expires_at=expires_at,
        controller="owner-panel", owner="tailnet-panel"), store.root / "audit.jsonl")


@contextmanager
def _held(grants, row):
    from sandbox.hosting.recovery.repository import RecoveryRepository
    owner = grants[0].owner
    repository = RecoveryRepository(Path(owner.sandbox_home) / "runtime" / "hosts.json",
                                    Path(owner.sandbox_home) / "runtime" / "hosting" / "locks")
    leases = []
    with ExitStack() as held:
        try:
            for grant in sorted(grants, key=lambda g: (g.snapshot["project"], g.snapshot["environment"])):
                leases.append(held.enter_context(apply_lease(owner.sandbox_home,
                    grant.snapshot["project"], grant.snapshot["environment"], row["id"],
                    resume=(row.get("operation") or {}).get("state") == "settled")))
            for key in sorted({key for grant in grants for key in grant.snapshot["native_keys"]}):
                # Separate port instances permit multiple targets in stable order.
                held.enter_context(repository.target_mutation_port("login-url", timeout_seconds=5)
                                   .target_mutation_transaction(key))
        except (BlockingIOError, TimeoutError) as exc:
            raise gate._refuse("host_target_busy") from exc
        except ValueError as exc:
            if str(exc) != "another operation holds the target apply lease":
                raise
            raise gate._refuse("host_target_busy") from exc
        # No re-check here: every effect under these locks re-checks in _execute.
        try:
            yield
        finally:
            if (row.get("operation") or {}).get("state") == "unknown":
                for lease in leases:
                    lease["unknown"] = True


def _public(row):
    return {"attempt_id": row["id"], "phase": row["phase"], "link_id": row["grants"][0]["id"],
        "expires_at": row["expires_at"], "stack": row["stack"],
        "target": row["grants"][0]["target"],
        "still_live": [{"id": item["id"], "entry": "share", "expires_at": item["expires_at"],
            "target": item["target"], "status": item["status"],
            **({"reason_code": item["reason"]} if item.get("reason") else {})} for item in row["grants"]
            if item["status"] not in ("revoked", "planned")]}


def _pending(row):
    if not row.get("grants"):
        return {"ok": False, "code": "share_cleanup_pending", "phase": "cleanup_pending",
                "attempt_id": row["id"], "still_live": []}
    return {"ok": False, "code": "share_cleanup_pending", **_public(row)}


_PENDING = ("prepared", "minting", "revoking", "cleanup_pending")


def _settled(store, row) -> bool:
    """True once nothing of the row's last operation can still run.

    Then the target leases it retained after an unknown effect are released, so
    an apply is never held by a finished panel request.
    """
    gate.observe_original(row, store)
    if (row.get("operation") or {}).get("state") in ("accepted", "unknown"):
        return False
    release_retained(store.home, row)
    return True


def _finish_non_grant(store, row):
    """Close a settled list, session-revoke or WordPress admin row."""
    row["phase"] = "admin-unreported" if row.get("kind") == "wordpress-admin" else "observed"
    store.save(row)
    if row["phase"] == "observed":
        store.finish_observation(row)


def _locate(request, binding, cache):
    snapshot = binding.get("snapshot") or {}
    project, environment = snapshot.get("project"), snapshot.get("environment")
    if not project or not environment or not binding.get("stack"):
        raise gate._refuse("owner_share_original_unavailable")
    key = (binding["stack"], project, environment)
    if key not in cache:
        cache[key] = gate.locate(request, binding["stack"], project=project, environment=environment)
    return cache[key]


def _reconcile(store, request, row, *, effects, cache=None):
    """Bring a settled grant row up to date with the containers the stack runs now.

    A link minted into a gate container Docker reports gone or stopped lost its
    tmpfs state, and a link past its expiry admits no one and keeps no session
    alive, and its WordPress key signs no one in: past expiry the whole grant is
    done, before any Docker read. With
    ``effects`` (revoke, create's cleanup) a link on its own gate is revoked
    there (an unknown id is absence) and its WordPress key is removed from the
    stack's current WordPress container. Without ``effects`` (list) only
    those two facts are recorded.

    A binding that records the Docker daemon id (rows written since it was
    added) settles nothing while the owner's Docker CLI reaches another daemon:
    the grant stays pending with reason ``docker_daemon_changed`` until the
    daemon matches again or the link expires. Older rows keep the old checks.
    """
    cache = {} if cache is None else cache
    counts = {"revoked_links": 0, "revoked_sessions": 0, "revoked_keys": 0}
    for binding, item in zip(row["bindings"], row["grants"]):
        if item["status"] == "revoked":
            continue
        if item["status"] == "planned":
            # Never reached a gate or WordPress: its effects start at "unknown".
            item["status"] = "revoked"
            store.save(row)
            continue
        if type(item.get("expires_at")) is int and item["expires_at"] <= time.time():
            # Settled before any Docker read, so an unreadable gate never holds the row.
            item["gate_revoked"] = True
            item["wordpress_revoked"] = bool(item.get("wordpress"))
            store.save(row)
        if not item.get("gate_revoked") or (item.get("wordpress") and not item.get("wordpress_revoked")):
            recorded = binding.get("docker_daemon")
            if recorded is not None:
                if "docker_daemon" not in cache:
                    cache["docker_daemon"] = gate.docker_daemon(gate.current_owner())
                if cache["docker_daemon"] != recorded:
                    if item.get("reason") != "docker_daemon_changed":
                        item["reason"] = "docker_daemon_changed"
                        store.save(row)
                    continue
                if item.pop("reason", None) is not None:
                    store.save(row)
            current = _locate(request, binding, cache)
        if not item.get("gate_revoked"):
            if gate.original_gate_stopped(current, binding.get("gate_id")):
                item["gate_revoked"] = item["gate_replaced"] = True
                store.save(row)
            elif effects:
                reply = gate._execute(current, "revoke", row, store, grant_id=item["id"],
                                      **({"mail_only": True} if row.get("kind") == "mail" else {}))
                item["gate_revoked"] = True
                counts["revoked_links"] += reply.get("revoked_links", 0)
                counts["revoked_sessions"] += reply.get("revoked_sessions", 0)
                store.save(row)
        if item.get("gate_revoked") and item.get("wordpress") and not item.get("wordpress_revoked"):
            if effects and current.wordpress_id:
                gate._execute(current, "wp_remove", row, store, grant_id=item["id"])
                item["wordpress_revoked"] = True
                counts["revoked_keys"] += 1
                store.save(row)
        if item.get("gate_revoked") and (not item.get("wordpress") or item.get("wordpress_revoked")):
            item["status"] = "revoked"
            store.save(row)
            _audit(store, request, "revoke", outcome="ok", link_id=item["id"], expires_at=item["expires_at"],
                   kind=row.get("kind"),
                   code="gate_replaced" if item.get("gate_replaced") else (
                       "expired" if item["expires_at"] <= time.time() else None))
    if all(item["status"] == "revoked" for item in row["grants"]):
        row["phase"] = "revoked"
        store.save(row)
    return counts


def _cleanup(store, request, row, cache=None):
    if not _settled(store, row):
        # No pid-based reconstruction, kill or re-launch after loss/timeout.
        # The retained original may still be writing inside the Docker daemon.
        return _pending(row)
    if row["phase"] != "revoked":
        row["phase"] = "revoking"
        store.save(row)
    counts = _reconcile(store, request, row, effects=True, cache=cache)
    if row["phase"] != "revoked":
        # A WordPress key still waits for a running WordPress container or its expiry.
        return _pending(row)
    return {"ok": True, **_public(row), **counts}


def _settle_journal(store, request, rows, cache):
    """Settle every row that can be settled now; return the rows still pending."""
    for row in rows:
        if row["phase"] not in (*_PENDING, "active"):
            continue
        if not _settled(store, row):
            continue
        if row.get("grants"):
            _reconcile(store, request, row, effects=False, cache=cache)
        elif row["phase"] in _PENDING and row.get("kind") in ("observation", "session-revoke", "wordpress-admin"):
            _finish_non_grant(store, row)
    return [row for row in rows if row["phase"] in _PENDING]


def _saved_email(grant):
    """Read only the admitted target's existing owner-local login default."""
    from sandbox.hosting.recovery.repository import RecoveryRepository
    grant.require_current()
    state = RecoveryRepository(Path(grant.owner.sandbox_home) / "runtime" / "hosts.json").load()
    addresses = set()
    for key in grant.snapshot["native_keys"]:
        record = state["hosts"].get(key)
        if not isinstance(record, dict):
            raise gate._refuse("owner_share_target_changed")
        saved = record.get(login.STATE_KEY)
        if saved:
            addresses.add(login.validate_email(saved))
    if len(addresses) > 1:
        raise gate._refuse("owner_share_email_ambiguous")
    return next(iter(addresses), None)


def _create(store, request, parent, rows):
    cache = {}
    for previous in _settle_journal(store, request, rows, cache):
        if not previous.get("grants"):
            return _pending(previous)
        result = _cleanup(store, request, previous, cache)
        if not result["ok"]:
            return result
    from sandbox.hosting.share.fanout import CoverageRefusal
    members, gaps = [parent], []
    for slug in parent.summary["owner_share"]["uses"]:
        try:
            members.append(gate.bind(request, slug))
        except Exception:
            gaps.append({"stack": slug, "target": request.remote, "piece": "target",
                "code": "companion_unavailable", "fix": "restore the direct stack's applied owner-sharing evidence"})
    contexts = [_context(member) for member in members]
    for gap in stack_page.coverage_all(contexts[0], contexts[1:]):
        gaps.append({"stack": gap.slug, "target": gap.remote, "hostname": gap.hostname,
                     "piece": "access", "code": gap.code, "fix": gap.guidance})
    if gaps:
        raise CoverageRefusal(gaps)
    row = {"id": "a-" + uuid.uuid4().hex, "remote": request.remote, "stack": request.stack,
        "phase": "prepared", "bindings": [_binding(member) for member in members], "grants": []}
    with _held(members, row):
        # Resolve identity before grant allocation. Keep final page validation
        # under the same target/alias locks and before the first journal save.
        actions = {}
        for member, context in zip(members, contexts):
            rows = []
            names = context.declaration["share"].get("stack_sign_in", [])
            try:
                saved = (_saved_email(member) if any(context.declaration["entries"][name]["mode"] == "magic_link"
                                                   for name in names) else None)
            except Exception:
                gaps.append({"stack": context.slug, "target": context.remote, "piece": "access",
                    "code": "share_email_unavailable", "fix": "restore one allowed saved email for this exact target"})
                saved = None
            for name in names:
                entry = context.declaration["entries"][name]
                action = {"entry": name}
                if entry["mode"] == "magic_link":
                    try:
                        action["email"] = login.resolve_email(entry, requested=None, replace_default=False,
                            saved=saved, stdin=stack_page._NoPrompt(), stderr=io.StringIO()).address
                    except Exception:
                        gaps.append({"stack": context.slug, "target": context.remote, "piece": "access",
                            "code": "share_email_unavailable", "fix": "save an allowed login email for this exact target"})
                rows.append(action)
            actions[(context.remote, context.slug)] = rows
        if gaps:
            raise CoverageRefusal(gaps)
        base_pages = stack_page.prepare_pages(contexts[0], contexts[1:], sign_ins=actions)
        until = min(login.enabled_until_epoch(member.validated["login_service"]) for member in members)
        requests = [share.LinkRequest("share", "stack", share.STACK_PAGE_PATH,
                    share.DEFAULT_TTL_SECONDS, None) for _ in members]
        issued = time.time()
        minted = [share.mint(item, now=issued, ends_at=until) for item in requests]
        row.update({"expires_at": min(item.expires_at for item in minted), "grants": [
            {"id": item.link_id, "expires_at": item.expires_at, "status": "planned",
             "target": f"{request.remote}/{member.snapshot['project']}/{member.snapshot['environment']}",
             "wordpress": bool(member.validated.get("autologin"))} for member, item in zip(members, minted)]})
        # Final pages are bounded before the journal or any gate/key effect.
        pages = []
        for index, context in enumerate(contexts):
            companions = [{"slug": child.slug,
                "target": f"{child.remote}/{member.snapshot['project']}/{member.snapshot['environment']}",
                "hostname": child.declaration["share"]["hostname"], "link_id": child_link.link_id,
                "expires_at": child_link.expires_at, "token": child_link.token,
                "title": prepared["title"], "hosts": prepared["hosts"], "notes": prepared["notes"]}
                for child, child_link, member, prepared in zip(contexts[1:], minted[1:], members[1:], base_pages[1:])] if index == 0 else []
            page = stack_page.build_v2(context, sign_in=actions[(context.remote, context.slug)], companions=companions)
            pages.append(stack_page.with_key(page, minted[index].link_id))
        for page, item in zip(pages, minted):
            stack_page.gate_record(page, "share", item.link_id)
        store.save(row)
        for index in [*range(1, len(members)), 0]:
            member, item, page = members[index], minted[index], pages[index]
            _same_original(member, row["bindings"][index])
            row["phase"] = "minting"
            row["grants"][index]["status"] = "unknown"
            store.save(row)
            _audit(store, request, "create", outcome="started", link_id=item.link_id, expires_at=item.expires_at)
            if page.get("wordpress"):
                gate._execute(member, "wp_install", row, store, grant_id=item.link_id,
                    wordpress={**page["wordpress"], "expires_at": item.expires_at})
            gate._execute(member, "mint", row, store, grant_id=item.link_id, payload={
                "link": share.link_record(requests[index], item), "stack": stack_page.gate_record(page, "share", item.link_id)})
            row["grants"][index]["status"] = "live"
            store.save(row)
            _audit(store, request, "create", outcome="ok", link_id=item.link_id, expires_at=item.expires_at)
        for member in members:
            member.require_current()
        row["phase"] = "active"
        store.save(row)
        result = {"ok": True, "link": share.share_url(parent.validated["login_service"]["share"]["hostname"], minted[0].token),
            "link_id": minted[0].link_id, "target": f"{parent.snapshot['project']}/{parent.snapshot['environment']}",
            "entry": "share", "kind": "stack", "scope": share.STACK_PAGE_PATH,
            "hostname": parent.validated["login_service"]["share"]["hostname"],
            "expires_at": row["expires_at"], "expires_clamped": minted[0].clamped, "uses": None}
        parent.require_current()
        return result


def _create_mail(store, request, parent):
    declaration = parent.validated["login_service"]
    if not login.mail_upstream(declaration):
        raise ShareRefusal("mail_share_unavailable", "this share gate does not serve Mailpit")
    spec = share.mail_request()
    minted = share.mint(spec, now=time.time(), ends_at=login.enabled_until_epoch(declaration))
    target = f"{parent.snapshot['project']}/{parent.snapshot['environment']}"
    row = {"id": "a-" + uuid.uuid4().hex, "remote": request.remote, "stack": request.stack,
           "phase": "prepared", "kind": spec.kind, "expires_at": minted.expires_at,
           "bindings": [_binding(parent)], "grants": [
               {"id": minted.link_id, "expires_at": minted.expires_at, "status": "planned",
                "target": f"{request.remote}/{target}", "wordpress": False}]}
    item = row["grants"][0]
    with _held([parent], row):
        store.save(row)
        _same_original(parent, row["bindings"][0])
        row["phase"], item["status"] = "minting", "unknown"
        store.save(row)
        audit = {"kind": spec.kind, "link_id": minted.link_id, "expires_at": minted.expires_at}
        _audit(store, request, "create", outcome="started", **audit)
        gate._execute(parent, "mint", row, store, grant_id=minted.link_id,
                      payload={"link": share.link_record(spec, minted), "stack": None,
                               "config_digest": parent.summary["owner_share"]["gate_config_digest"]})
        item["status"] = "live"
        store.save(row)
        _audit(store, request, "create", outcome="ok", **audit)
        parent.require_current()
        row["phase"] = "active"
        store.save(row)
        parent.require_current()
    hostname = declaration["entries"][spec.entry]["hostname"]
    return {"ok": True, "link": share.share_url(hostname, minted.token), "link_id": minted.link_id,
            "target": target, "entry": spec.entry, "kind": spec.kind, "scope": spec.scope, "hostname": hostname,
            "expires_at": minted.expires_at, "expires_clamped": minted.clamped, "uses": spec.uses}


def execute(request: gate.PanelRequest):
    if type(request) is not gate.PanelRequest or request._seal is not gate._SEAL:
        raise gate._refuse("panel_request_refused")
    parent = gate.bind(request) if request.action == "create" else None
    owner = parent.owner if parent else gate.current_owner()
    with Store(owner.sandbox_home) as store:
        rows = store.rows(request.remote, request.stack)
        _audit(store, request, request.action, outcome="admitted")
        try:
            if request.action == "create":
                if request.entry == share.MAIL_ENTRY:
                    pending = _settle_journal(store, request, rows, {})
                    return _pending(pending[0]) if pending else _create_mail(store, request, parent)
                return _create(store, request, parent, rows)
            cache = {}
            if request.action == "list":
                pending = _settle_journal(store, request, rows, cache)
                current = gate.locate(request)
                result = {}
                if current.gate_id:
                    observation = {"id": "a-" + uuid.uuid4().hex, "remote": request.remote,
                        "stack": request.stack, "phase": "observed", "grants": [],
                        "kind": "observation", "bindings": [current.binding()]}
                    result = gate._execute(current, "list", observation, store)
                    store.finish_observation(observation)
                # A stopped gate holds no links or sessions: its tmpfs is gone. Finding
                # no gate container at all proves nothing, so that list is partial.
                reasons = (["cleanup_pending"] if pending else []) + (
                    ["gate_unavailable"] if current.gate_id is None and not current.gate_stopped else []) + (
                    ["docker_daemon_changed"] if _daemon_changed(rows, cache) else [])
                return {"ok": not reasons, "links": result.get("links", []),
                    "sessions": result.get("sessions", []),
                    "attempts": [_public(row) for row in rows if row.get("grants")],
                    **({"partial_reasons": reasons} if reasons else {})}
            if request.link_id.startswith("s-"):
                return _revoke_session(store, request, rows, cache)
            originals = [row for row in rows if row.get("grants") and row["grants"][0]["id"] == request.link_id]
            if not originals:
                return _revoke_session(store, request, rows, cache, external_mail_link=True)
            if len(originals) != 1:
                raise gate._refuse("owner_share_original_unavailable")
            return _cleanup(store, request, originals[0], cache)
        except ShareRefusal:
            _audit(store, request, request.action, outcome="refused")
            pending = [row for row in store.rows(request.remote, request.stack) if row["phase"] in _PENDING]
            if pending:
                return _pending(pending[-1])
            raise


def _daemon_changed(rows, cache) -> bool:
    """A grant of this stack was minted on another Docker daemon than the CLI reaches now.

    Rows from before the daemon id was recorded name none and never count.
    """
    recorded = {binding.get("docker_daemon") for row in rows if row.get("grants")
                for binding in row.get("bindings") or []} - {None}
    if not recorded:
        return False
    if "docker_daemon" not in cache:
        cache["docker_daemon"] = gate.docker_daemon(gate.current_owner())
    return any(value != cache["docker_daemon"] for value in recorded)


def _revoke_session(store, request, rows, cache, *, external_mail_link=False):
    # A pending link row does not block a session revoke: no lease is shared.
    _settle_journal(store, request, rows, cache)
    current = gate.locate(request)
    if current.gate_id is None:
        if external_mail_link:
            raise gate._refuse("owner_share_original_unavailable")
        if not current.gate_stopped or _daemon_changed(rows, cache):
            # No gate container found by its labels is not proof the session is gone,
            # and neither is a stopped gate on another daemon than the links were made on.
            raise gate._refuse("owner_share_gate_unavailable")
        # A stopped gate holds no session: its tmpfs is gone.
        return {"ok": True, "revoked_links": 0, "revoked_sessions": 0, "revoked_keys": 0}
    row = {"id": "a-" + uuid.uuid4().hex, "remote": request.remote, "stack": request.stack,
        "phase": "observed", "grants": [], "kind": "session-revoke",
        "session_id": request.link_id, "bindings": [current.binding()]}
    # A settled preliminary list proves observation completed, not that this
    # session belongs to an owner-panel parent grant.
    listing = gate._execute(current, "list", row, store)
    if external_mail_link:
        link = request.link_id
    else:
        matches = [item for item in listing.get("sessions", []) if item.get("id") == request.link_id]
        if len(matches) != 1:
            store.finish_observation(row)
            raise gate._refuse("owner_share_original_unavailable")
        link = matches[0]["link"]
    inbox = any(item.get("id") == link and item.get("kind") == "mail"
                and item.get("scope") == share.MAIL_PATH_PREFIX for item in listing.get("links", []))
    owners = [original for original in rows if original.get("grants") and original["grants"][0]["id"] == link]
    if (external_mail_link and not inbox) or (not inbox and len(owners) != 1):
        store.finish_observation(row)
        raise gate._refuse("owner_share_original_unavailable")
    row["original_parent_link"] = link
    store.save(row)
    reply = gate._execute(current, "revoke", row, store, grant_id=request.link_id,
                          **({"mail_only": True} if inbox else {}))
    store.save(row)
    _audit(store, request, "revoke", outcome="ok", link_id=request.link_id)
    store.finish_observation(row)
    return {"ok": True, "revoked_links": reply.get("revoked_links", 0),
            "revoked_sessions": reply.get("revoked_sessions", 0), "revoked_keys": 0}
