"""Keep-set-first host cleanup (spec 090).

``policy`` is pure: host cleanup policy, ownership verdicts, keep reasons,
candidate selection, build-cache trimming and attribution reconciliation.
``evidence`` collects host-local facts (Docker objects, git state, process
paths, ``/tmp`` items, pins, optional privileged attribution) with bounded
timeouts and completeness flags. ``apply`` revalidates and removes the new
item kinds (anonymous volumes, image tags, build cache, ``/tmp`` items) and
appends every outcome to the run's deletion manifest. Checkouts and workspace
package volumes stay on the existing probe executor.
"""

from __future__ import annotations

from .policy import (  # noqa: F401
    DEFAULT_BUILD_CACHE_CAP,
    DEFAULT_IDLE_WINDOW_SECONDS,
    HostCleanupPolicy,
    KeepSetContext,
    parse_policy,
)
