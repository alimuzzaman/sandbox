"""Whether a remote alias still names the machine a command authenticated."""
from __future__ import annotations


def pinned_machine(record):
    """The machine identity pinned in a remote's registration, or None."""
    return (record.get('control_identity') or {}).get('target_identity') if isinstance(record, dict) else None


def same_registration(first, second):
    """Whether two reads of one alias name the same endpoint and pinned machine.

    A command may record a newer runtime revision or capability while it runs.
    It may not start talking to another machine: an identity proven for the
    first one says nothing about the second.
    """
    def binding(record):
        marker = (record.get('mcp_service') or {}).get('ownership_marker')
        return (pinned_machine(record), marker, *(record.get(field) for field in (
            'joined', 'control_transport', 'control_url', 'tailscale_host', 'ssh')))
    if not pinned_machine(first) or not pinned_machine(second):
        return False
    return binding(first) == binding(second)
