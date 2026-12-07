"""Compatibility import for the shared runtime-neutral held writer authority.

Existing WP consumers keep the exact proof classes/registry. Generic hosted
writers compose through hosting.canonical_held_writer without a WP worker.
"""
from sandbox.hosting.canonical_held_writer import (
    HeldWriterBinding, HeldWriterProof, WriterSupervisor, require_held_writer,
    _compose_current_writer,
    time,
)
