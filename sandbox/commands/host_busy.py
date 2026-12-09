"""`sb host busy --here`: is Sandbox applying, recreating or reclaiming on this host now?

A read-only snapshot for another tenant of the server that should not start
heavy work during a Sandbox change. It takes no lock and holds nothing, so the
answer can change at once; it is not a lease.
"""
from __future__ import annotations

import json

from sandbox.core import die


def cmd_host_busy(args) -> None:
    if not getattr(args, "here", False):
        die("host busy reads this host's own state: run it on the host with --here")
    from sandbox.resources.host_guard import host_activity
    payload = {"ok": True, "action": "host-busy", **host_activity()}
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
        return
    running = [label for key, label in (("apply_in_progress", "apply"),
                                        ("recreate_in_progress", "recreate"),
                                        ("reclaim_in_progress", "reclaim")) if payload[key]]
    print("busy: " + ", ".join(running) + " in progress" if running else "idle")
