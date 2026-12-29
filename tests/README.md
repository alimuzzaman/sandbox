# Sandbox tooling tests

Unit + integration tests for the `sb` CLI / `sandbox` package and the MCP server
(specs 001 per-project-modular + 002 dashboard-snapshots). Stdlib `unittest`
only — no extra deps (the `.cli-venv` already has PyYAML).

## Run

```sh
./sb selftest                                      # the friendly wrapper
.cli-venv/bin/python -m unittest discover -s tests -v # the full Python suite
```

The same full suite runs automatically in GitHub Actions for every pull request
and every push to `latest` (`.github/workflows/python.yml`). The workflow prints
the exact checked-out revision before running `./sb selftest`.

Passing this suite is source-level evidence. It does not prove that WordPress
starts, a clean URL serves requests, or a signed image deploys. Tests which mock
Docker, HTTP, the controller or readiness cover the caller's contract only.

Use the affected tests during development. Run broad checks after the relevant
changes and reviews are complete; do not repeat the whole suite after each
fixture correction. Report the observed behavior and its limits, not the test
count as a measure of product readiness.

Runtime acceptance is separate:

| Path | Required evidence |
|------|-------------------|
| Local WordPress | Real CLI startup with captured output, canonical URL and REST response, repeated ensure, and stop/start with retained data. `./sb smoke` owns a disposable fixture. |
| PostgreSQL recovery | `integration/recovery_reopen_canary.py --image sha256:...` uses real capture/restore, interrupts only the receipt write, then reopens and verifies the retained database. No Docker or SQL response is fabricated. Run explicitly through a finite Sandbox job on a Docker host. |
| Hosted image deployment | Terminal deployment result, exact signed image/revision, required services and data checks, and public health. Python mocks and the recovery canary cannot supply this proof. |

The separate smoke workflow runs manually and on pull requests that touch
the paths listed in [smoke.yml](../.github/workflows/smoke.yml).

For a focused Python run, target a module, class, method, or filename pattern.

```sh
.cli-venv/bin/python -m unittest tests.test_cli.TestResolutionGate -v
.cli-venv/bin/python -m unittest tests.test_cli.TestResolutionGate.test_test_command_lists_explicit_modes -v
.cli-venv/bin/python -m unittest discover -s tests -p 'test_feedback.py' -v
.cli-venv/bin/python -m unittest discover -s tests -p 'test_hosting_image_activation*.py' -v
.cli-venv/bin/python -m unittest tests.test_architecture_boundaries tests.test_owned_storage_architecture -v
```

The module and class forms are useful while iterating on one area; `discover -p`
selects test files by their filename pattern. These commands run Sandbox's stdlib
`unittest` suite from this checkout and do not provision a WordPress instance.

Any interpreter may run the suite, but it must have PyYAML (the `.cli-venv`
already does). A bare interpreter without PyYAML fails fast with guidance; the
CLI never re-execs a foreign process to bootstrap it.

Tests must not copy, unpack, enumerate, print, or pass through the parent
`os.environ`. Use `tests.subprocess_support.synthetic_environment` for explicit
synthetic overrides, including for every new or changed captured child process.
Prefer `run_test_process` as the default: it always supplies that explicit
environment, a finite timeout, an argument list, and `shell=False`. A direct
captured call is allowed only with `synthetic_environment`; fixed uncaptured
setup commands may remain direct when they do not inspect or serialize their
environment.

A test must never end or replace the runner process. Importing the `tests`
package (any `tests.*` import does it) installs `tests/runner_guard.py`, which
makes `os._exit`, `os.execv` and `os.execve` raise `RunnerExitError` in the
runner process, so the test fails instead of stopping discovery partway with
exit 0. Forked children keep the real calls. Program sources that exit, such as
the remote bootstrap strings in `sandbox/transports/`, run in a child through
`run_test_process`, never through in-process `exec`.

`sb test` is a different command. Its `auto` plugin mode resolves to `unit` or
`integration`; `integration` provisions and runs the external WordPress/PHPUnit
harness, while `unit` runs plugin unit PHPUnit with the runner tools. Declared Compose modes and `matrix` are separate
execution paths; none run the Sandbox Python package tests.

## Measure suite time

With Node 24 or newer, the Python suite also picks up every dashboard
`src/web/tests/*.test.ts` file. The share recovery tests have their own
runner that also supports Node 22.13 and newer.

To compare serial execution with two worker processes, choose a private scratch
directory outside the checkout. Each command creates a new output directory.
Use a finite local job for each long run. Run one experiment at a time on the
same revision and interpreter.

```sh
.cli-venv/bin/python scripts/profile_selftest.py ../.scratch/serial
.cli-venv/bin/python scripts/profile_selftest.py ../.scratch/pair --workers 2 --baseline ../.scratch/serial/summary.json
```

The workers have separate processes, home directories, temporary files and
Sandbox state. They share the source tree and host network. Do not run against
a changing checkout or assume that fixed ports are isolated. Each worker uses
the same unittest discovery as the gate, including nested packages and
`load_tests`. Modules stay together and retain discovery order within a worker.
The baseline supplies seconds per module. With no timing, balancing uses case
counts. A missing result, different discovery, incomplete run or test failure
fails the experiment. Keep logs private.

Compare elapsed time and skipped IDs in `summary.json`. Module timings measure
individual cases including setup and teardown. Class and module fixtures also
contribute to worker wall time. A faster pair may consume more CPU. Continue
to run `./sb selftest` as the required serial check.

To reuse fixtures, import their module or factor helpers into a base class
without test methods. Module-level TestCase bindings and subclasses of concrete
test classes can silently run another suite's cases again.

## Layout

| File | Covers |
|------|--------|
| `test_sandbox.py` | package structure (40+ commands registered, no `DEFAULT_INSTANCE`, thin `sb`), pure helpers (`deep_merge`, `expand`, image/TLD/domain/site-url resolution, naming, `_php_literal`, wp-config + multisite rendering, server-runtime/herd/extra-mount), snapshot-name traversal guard, registry-sourced resolution + overlay |
| `test_bridge.py` | spec-002 `_bridge_handle` — token auth (403/404/409), routing, **path-traversal rejection** (incl. an "outside dir survives" escape check); registry port overlay |
| `test_cli.py` | CLI resolution via the real `sb` subprocess — instance-scoped commands error outside a project (never `main`), registry-wide run anywhere, unknown instance rejected; no live startup proof |
| `test_compose.py` | `render_compose` for apache/nginx/litespeed — ports, image, per-instance dir, services, `host.docker.internal` extra_hosts |
| `test_mcp.py` | MCP server split — imports the thin `server.py` in its venv and asserts ≥26 tools + ≥8 prompts register (guards the decorator-drop class of bug) |

`test_cli.py` and `test_mcp.py` are subprocess/integration tests; `test_mcp.py`
skips cleanly if the MCP venv isn't built (`./sb mcp-install`). Registry tests
isolate state via the `SANDBOX_RUNTIME` env var.

The remote MCP transport argument tests use a temporary executable placeholder,
so they cover command construction without requiring the optional MCP venv.

## Plugin tests ("from the instance")

For its `auto` and `integration` modes, `sb test --project-dir <plugin>`
resolves a plugin test mode; `integration` provisions the external WP phpunit harness and runs a plugin's suite inside the
instance — covered by the harness code, not this suite. `unit` runs plugin unit
PHPUnit with the runner tools; declared Compose modes and `matrix` do not use this
PHP harness. Two real harness bugs were fixed while exercising it: composer couldn't
fetch git-sourced deps (the `wordpress:cli` image is non-root + has no git), and the
project root wasn't mounted in the test container for projects outside `plugins_home`.
## WordPress lifecycle acceptance

`./sb smoke` creates an owned disposable WordPress project through captured CLI
calls, checks its advertised clean URL and REST response, repeats ensure, and
checks the same data after `sb down` followed by ensure. It removes only its own
fixture through normal instance deletion. Run this on a host with the default
clean URL provider configured; localhost fallback fails this acceptance check.
Successful `sb down` records the instance as stopped so ensure can resume its
retained data. Failed stops do not change the registry status.
Failed Docker teardown preserves local files and registry identity. Smoke retains
its project directory when cleanup or ownership cannot be proved.
