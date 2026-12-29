---
id: 0022
title: Tauri desktop shell for the existing Sandbox dashboard
status: proposed
updated: 2026-12-29
paths:
  - src/desktop-rust/**
  - sandbox/commands/ui_dash.py
  - sandbox/cli.py
  - docs/desktop-rust.md
  - .github/workflows/desktop-rust.yml
---

# 0022 Tauri desktop shell for the existing Sandbox dashboard

The Tauri 2 app uses the operating system's webview and the existing local
`sb web` backend. It has its own bundle identifier and build workflow so
it can be evaluated alongside the Electron client.

The Rust process owns the loopback listener, browser session cookie,
bounded proxy I/O, and dashboard CSP. The readiness handshake checks the
shape of `/api/instances` before admitting the dashboard into the webview.
Proxy requests use the validated literal upstream address and never follow
upstream redirects. In managed mode, a separately provisioned executable
binds a kernel-assigned loopback port and reports it over a private pipe.
The pipe transfers a per-launch key and keeps the app-owned backend alive.
The proxy adds that key only on the managed upstream hop.
The backend requires exactly one matching header before dispatching any
request. Existing origin and host checks still apply. The child reports its
bound address and port as a single protocol 1 JSON line. On EOF it stops
accepting requests, joins admitted handlers and drains accepted dashboard
jobs before exiting. Startup skips automatic migration and Compose rewrites.
The backend runs in its own Unix process group. Interrupt, hangup and
termination signals request the same drain as pipe closure. An exclusive
advisory lock on the state directory's `.desktop-managed.lock` file covers
the full managed lifetime, including drain. A concurrent launch gets
`state_busy` on the readiness pipe and can retry after the owner exits.

The recovery asset receives one local Tauri permission. The folder picker
and appearance settings each receive a permission scoped to the exact proxy
origin. The desktop saves only validated layout and color choices in local
app data because the private webview changes origin on each launch. All
commands require a per-window key delivered by top-frame initialization
and validate the webview's current URL. Linux resolves project paths within
the app's own filesystem. The Windows build returns Linux paths only for
UNC selections in the explicitly configured WSL distribution.

See [desktop setup and security](../desktop-rust.md) for the platform
contracts and build commands.

## Decision log

- 2026-12-29. Proposed a parallel Tauri desktop client and unsigned package evidence before any default change.
