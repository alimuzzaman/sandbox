"""Gated registered-profile credential broker foundation; disabled by default.

Public dispatch and remote/MCP capability advertisement remain explicitly
disabled (``BROKER_PUBLIC_DISPATCH_ENABLED = False``) until the sibling
installation-binding and owner-runtime stacks are wired and runtime acceptance
is complete.

Authentication receipts prove current ControlGate or kernel owner-peer
admission only. Models validate nonsecret declarations, not registered
references or actual source/artifact bytes. The retained ledger and service
own committed credential admission and effect checkpoints separately.
"""
from __future__ import annotations

BROKER_PUBLIC_DISPATCH_ENABLED = False

__all__ = ["BROKER_PUBLIC_DISPATCH_ENABLED"]
