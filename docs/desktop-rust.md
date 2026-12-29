# Sandbox Desktop with Tauri

Sandbox Desktop uses the system webview to display the existing `sb web`
dashboard. The Tauri app builds alongside the [Electron app](desktop-app.md)
and uses a separate bundle identifier. Packages are build evidence. The macOS app uses a local ad-hoc signature.

## Run on macOS or Linux

Start the dashboard from the Sandbox checkout in one terminal.

```sh
./sb web --port 8765
```

Open the installed Sandbox Desktop app, or build and run it from a second
terminal. The Rust source and recovery assets do not need a Node build.

```sh
cd src/desktop-rust
cargo run --locked
```

The app uses `http://127.0.0.1:8765` by default. Set
`SANDBOX_DESKTOP_URL` in the process environment for another port, for example
`SANDBOX_DESKTOP_URL=http://127.0.0.1:8876 cargo run --locked`.
`SANDBOX_DESKTOP_DEV_URL` takes precedence when set. `localhost` resolves to
`127.0.0.1`. Use `http://[::1]:PORT` for an IPv6-only listener. A stopped,
incompatible, or misconfigured backend opens a bundled recovery page. Start
the backend, then choose **Reconnect**. The 15-second readiness deadline
allows the dashboard's first inventory response to finish.

## Opt in to a managed backend

On macOS, Linux, or WSLg, set `SANDBOX_DESKTOP_SB` to an administrator- or
operator-provisioned absolute path to a trusted Sandbox installation's
executable. The installed CLI must support `sb web --desktop-managed`.
Launch the app from the same shell. Set `SANDBOX_DESKTOP_MANAGED_HOME`
to an absolute Sandbox state directory if you want the managed backend to
use that state. The default is the app's own state directory, with an
initially empty inventory. Clear the two dashboard URL settings before
selecting managed mode.

```sh
SANDBOX_DESKTOP_SB=/absolute/path/to/sandbox/sb cargo run --locked
```

The app and the managed backend each use a kernel-assigned loopback port.
The backend sends its address over a private pipe and must complete the
same dashboard API handshake within the desktop's 15-second readiness
deadline. A fresh per-launch key authenticates the Rust proxy to the child.
The app owns this process through a pipe that closes when the app exits.
The backend runs in a separate process group. Closing the pipe, interrupting
the launcher or sending a shutdown signal to the backend lets accepted work
finish. A second managed backend cannot start with the same state directory
until the first exits. Wait for that work to finish and choose **Reconnect**.
An independently started dashboard can continue serving its own port.

The managed process starts from its installation directory with a reduced
environment and the chosen Sandbox state directory. The installation
controls how its launcher, Python, and runtime dependencies are provisioned.
Native Windows uses the external mode described below.

## Windows with WSL2

Run `./sb web --port 8765` inside the WSL2 distribution that owns the
Sandbox projects. Open the native Windows build with the distro name set in
the same PowerShell session. Windows must be able to reach the WSL loopback
listener through its localhost forwarding.

```powershell
$env:SANDBOX_DESKTOP_WSL_DISTRO = 'Ubuntu'
& '.\sandbox-desktop-rust.exe'
```

Choose folders inside `\\wsl.localhost\Ubuntu\`. The picker returns the
corresponding absolute Linux path for the dashboard. To select a Windows
disk mounted by WSL, navigate to it through the distro's `mnt` folder. This
keeps the selected path tied to the same distribution as the backend. On a
WSLg-enabled installation, the Linux build can run directly in the distro
and uses the normal Linux picker and paths.

## Build an unsigned package

Use Rust 1.101.0, the version pinned in the desktop workflow, plus the
platform's [Tauri prerequisites](https://v2.tauri.app/start/prerequisites/).
macOS uses Xcode command-line tools and WKWebView. Linux uses WebKitGTK
4.1. Windows uses the MSVC toolchain and Edge WebView2. The optional
packaging CLI below uses Node to run the pinned Tauri CLI.

```sh
cd src/desktop-rust
cargo fmt --check
cargo test --locked
npx --yes @tauri-apps/cli@2.13.1 build --ci --no-sign --bundles app -- --locked
```

Use `--bundles deb` on Linux or `--bundles nsis` on Windows. The builds
appear under `target/release/bundle`, or under the configured
`CARGO_TARGET_DIR`. On macOS, apply a local signature before opening the app.

```sh
codesign --force --sign - 'target/release/bundle/macos/Sandbox Desktop.app'
codesign --verify --deep --strict 'target/release/bundle/macos/Sandbox Desktop.app'
```

To run the app from a shell with a custom backend setting, invoke its binary in
`Contents/MacOS` directly. The CI matrix builds packages without distribution signatures
for universal macOS (Intel and Apple Silicon), Linux x64 (Debian and AppImage),
and Windows x64 (NSIS). The macOS job checks both architectures and launches
the packaged executable with an unavailable upstream to exercise recovery.
Linux launches the extracted AppImage on a virtual display. Windows installs
the NSIS artifact on the disposable runner and launches its executable.
These checks confirm that the process survives startup. They do not verify
interactive sign-in, WSL path selection or a signed distribution.

## Security and compatibility

- The proxy binds IPv4 loopback on a random port and authenticates each
  request with an ephemeral HttpOnly, SameSite=Strict cookie. A separate
  single-use cookie admits the private webview to the session landing page
  when it reconnects from the recovery page. The proxy checks request
  authority and origin and pins
  upstream connections to the configured loopback address.
- Requests are capped at 4 MiB. The proxy reads and discards an oversized
  body up to 16 MiB so the client receives the 413 response; it closes the
  connection on anything larger. Responses are capped at 32 MiB, with a 4 MiB
  cap for HTML parsed for CSP. Connections and I/O have finite deadlines.
  The proxy drops cookies and hop-by-hop headers in both directions.
- Dashboard CSP uses hashes for inline scripts, styles, and event
  attributes present in delivered HTML. Like the Electron proxy, it
  blocks dynamically generated inline handlers whose hashes are absent
  from that HTML. The webview denies frames, new windows, downloads, and
  permission requests. Credential-free HTTP(S) links that leave the
  dashboard open in the system browser.
- Native IPC permits recovery retry on the packaged recovery page. The
  authenticated dashboard can select a folder and save its layout and
  color mode. Desktop keeps these two choices in `appearance.json` in the
  app's local data directory so they survive a change of loopback port.
  The bridge
  installs in the top frame with a per-window key. The Rust handlers also
  check the window label and current page. No renderer capabilities are
  granted for file access, the shell, HTTP clients, or general Tauri APIs.
- External mode authenticates the webview-to-proxy connection. The
  externally managed upstream server retains its loopback trust boundary.
  Managed mode also authenticates every upstream request using the private
  per-launch key. The key travels over the child stdin pipe and upstream
  HTTP header only. The proxy strips browser-supplied copies of the header.

The Electron [release checklist](desktop-app.md#release-operator-checklist)
describes the current distribution requirements. The Tauri workflow
produces evidence for evaluation before a default change or release.
