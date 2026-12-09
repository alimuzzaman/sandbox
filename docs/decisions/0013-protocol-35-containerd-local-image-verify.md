---
id: 0013
title: Protocol 35 verifies containerd-store remote images by verified v2 manifest digest
status: accepted
updated: 2026-12-09
paths:
  - sandbox/hosting/local_images.py
  - sandbox/transports/remote_local_images.py
  - sandbox/commands/hosting.py
  - sandbox/remote_runtime/protocol.py
  - sandbox/remote_runtime/control_shapes.json
  - docs/remote-hosting.md
  - tests/test_hosting_local_images.py
  - tests/test_remote_local_images.py
  - tests/test_hosting.py
---

# 0013: Protocol 35 verifies containerd-store remote images by verified v2 manifest digest

## Scope & Non-Goals

Extends remote local-image identity verification in `push-local` and `host apply --local-images` so Docker hosts using the containerd image store (`io.containerd.snapshotter.v1`) can verify and deploy `sandbox.host.local-images.v2` bundles whose loaded `.Id` is the OCI `manifest_digest` rather than `config_digest`.

Non-goals:
- No change to `v1` receipts (`config_digest`-only everywhere).
- No acceptance of `builder_image_id`, unverified aliases, or image tags as identity substitutes.
- No acceptance of `manifest_digest` on classic graphdriver remotes or when `image_store` cannot be proven from `docker info`.

## Hard Constraints

- `CONTROL_PROTOCOL_SPOKEN` bumps `34 -> 35` with `control_shapes.json` regenerated via `python -m sandbox.remote_runtime.shapes --write`; `CONTROL_PROTOCOL_OLDEST_SERVED` stays `1`.
- Classic-store (`image_store == "classic"`) and unproven (`image_store is None` / other) remotes keep strict `config_digest`-only matching in `compare_images`, `compare_remote_receipt`, `push_receipt`, `_verify_receipt_bound_local_images`, and `_verify_remote_local_image_model`.
- On proven containerd remotes (`image_store == "containerd"`), `manifest_digest` is accepted ONLY for `RECEIPT_SCHEMA_V2` AND ONLY after independent cryptographic binding verification (`bundle_identities` + `file_sha256` on an owner-only regular non-symlink local `bundle-1.tar` during `push-local`, or verified published remote `v2` receipt continuity + per-ref published `id` matching during `host apply`).
- `builder_image_id` is never accepted anywhere.

## Decisions & Rejected Alternatives

- **Chosen (probe `DriverStatus` + cryptographically bound v2 `manifest_digest` only when proven):**
  - `_PROBE_PROGRAM` adds `"image_store"` (`"containerd"` if `["driver-type", "io.containerd.snapshotter.v1"]` is in `docker info --format '{{json .DriverStatus}}'`, `"classic"` for any other non-empty valid `DriverStatus`, else `None`) only when `engine` or `refs` is requested so `observe_local_model` (which needs no daemon) does not run `docker info`.
  - Because `bundle_identities()` already verifies that `manifest_digest` in `index.json` hashes identically and binds the exact `config_digest`, layer diff IDs, layer digests/sizes, platform, and `RepoTags`, `manifest_digest` uniquely and cryptographically identifies the exact image loaded onto a containerd remote.
  - `read_receipt()` performs structural validation before live observation (`allow_verified_manifest=True`) and warns callers in its docstring that they MUST enforce `image_store == "containerd"` via `compare_remote_receipt()` and `compare_images()` before trusting image identities. `host apply` enforces this on both the initial observation and the remote Compose-model observation, and additionally enforces per-ref `published_images[ref]["id"] == verified[ref]["id"]` continuity for all `v2` remote receipts (including classic stores and pinned refs), tightening continuity without weakening classic `config_digest`-only matching.
- **Rejected (unconditionally adding `manifest_digest` to `accepted_ids` or `docker image inspect` workarounds on the remote):**
  - Unconditionally accepting `manifest_digest` weakens classic-store verification where `.Id` is always `config_digest` and violates the documented destination policy.
  - Inspecting raw OCI blobs from a remote daemon store adds engine-specific assumptions instead of using Docker's standard `DriverStatus` plus the controller-verified `v2` bundle proof.

## Invariants / Traps

- Do not skip local archive verification on a containerd warm skip: `push_receipt()` must verify owner-only non-symlink regular file permissions (`_require_safe_archive_file`), `bundle_identities()`, and `file_sha256()` for every bundle before setting `manifest_binding_verified=True` even when `loaded` is empty.
- Do not let `observe_local_model` (`engine=False, refs=[]`) shell out to `docker info`; tests and offline environments rely on `config_command`-only local probes not needing a Docker daemon.
- Always check `not any(m["code"].startswith("remote_receipt_") ...)` and `observation.get("image_store") == "containerd"` before setting `manifest_binding_verified=True` during apply, and check `published_images[ref]["id"] == verified[ref]["id"]` in both `_verify_receipt_bound_local_images` and `_verify_remote_local_image_model`.
- Local archive `lstat`/`bundle_identities`/`file_sha256` checks rely on controller runtime-directory trust (matching `docs/remote-hosting.md`), and remote post-load identity comparison still refuses any mismatch against the loaded engine image.

## Pointers

- Probe, `accepted_ids`, `validate_remote_v2`, `compare_images`, `compare_remote_receipt`: `sandbox/hosting/local_images.py`
- `push_receipt`, `read_receipt`, `_require_safe_archive_file`: `sandbox/transports/remote_local_images.py`
- `_verify_remote_local_image_model`, `_verify_receipt_bound_local_images`: `sandbox/commands/hosting.py`
- Protocol & shapes: `sandbox/remote_runtime/protocol.py`, `sandbox/remote_runtime/control_shapes.json`
- Docs & tests: `docs/remote-hosting.md`, `tests/test_hosting_local_images.py`, `tests/test_remote_local_images.py`, `tests/test_hosting.py`

## Decision Log

- 2026-12-09: Accepted. Added protocol `35` containerd-store remote verification bound to proven `io.containerd.snapshotter.v1` `DriverStatus` and verified `v2` `manifest_digest` binding.
- 2026-12-09: Independent Office Opus 5.5 review returned no blocking findings (0 High, 0 Medium); clarified `read_receipt()` docstring contract, classic `v2` continuity check scope, local runtime-directory trust assumption, and protocol `< 35` controller refusal message.
