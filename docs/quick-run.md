# Quick runs: `sb run`

`sb run` runs a command on a registered remote with the files you have now,
committed or not. It waits for the end and prints a short result.

```sh
sb run --remote my-remote --php 8.3 --install -- vendor/bin/phpunit --testsuite unit
```

```
FAILED: exit 1, run 1223-163014-91ea5e
run: exit 1, 34.2 s
  failed tests:
    1) PurgeTest::test_purges_home
       Failed asserting that false is true.
  Tests: 812, Assertions: 2410, Failures: 1.
logs: /Users/me/sandbox/runtime/runs/1223-163014-91ea5e/run.log
```

Concurrent first runs can initialize the same remote run directory. A nonempty
directory without the Sandbox ownership marker is still refused.

## Several steps

```sh
sb run --remote my-remote --node 22 --install \
  --step types='npm run type-check' --step unit='npm test -- --run' --get coverage
```

Up to three steps run side by side. Each has its own copy of the files, its own
log and its own exit code. A step may name its image: `--step lint@php7.4='php -l a.php'`.

`--php 8.3` is short for `--image php:8.3-cli`, and `--node 22` for
`--image node:22-bookworm`. These images have no extra PHP extensions; give
`--image` when the tests need some.

## What is sent

- The worktree you are in, or `--project-dir`: tracked files and new files. The
  next run sends only what changed, and deletes what you deleted.
- Not sent: files Git ignores, `.env*` files (unless the name says example or
  sample), new files that look like credentials (such as `.npmrc`, `auth.json`,
  `.netrc` or `.pypirc`), and other repositories inside the folder. The command
  names the last three.
- A file that Git tracks is sent even if its name looks like a credential, as
  with `sb job-start`. Only `.env*` files are always held back.
- `.git` is not sent. A tool that asks Git for the current commit fails there.
- A link is sent as a link. What lies behind it is not sent.
- `--with ../xspeed` sends a second folder and puts it beside the first one, as
  `../xspeed`. `--with PATH=NAME` gives it another name.
- A folder without Git works too. `node_modules` is left out there.

A command that seems to hold a password or token is refused, also inside a
`--step` line.

## Packages

`--install` runs `composer install` and `npm ci` where a lock file is, and only
when that file changed. `--install app` does it for a folder. Downloads are kept
in a cache on the server. Composer packages that need an SSH key are left out,
and the result says so.

If the sent folder has a package manifest for the run's package manager,
`--install` requires its lock file or a dependency directory already in the
sent files. The run stops before its steps start if both are missing. Check
`.gitignore` if the lock file exists locally but did not reach the runner.

## Files back

**A run does not keep the files it makes.** The next run starts from your files again,
without them. Name what you need with `--get`, before you start.

`--get PATH` (repeatable) copies what a run made or changed there. The path must
be in a folder that was sent; `../xspeed/x` works with `--with ../xspeed`. Links
are left out. Whole logs always come back. The result prints the folder; it is
deleted after 3 days.

## Waiting

A run goes on when the connection drops after submission. The CLI prints its run
ID before transferring files and reports when it is waiting for a source lock,
uploading files, or waiting for the remote to accept the upload. A complete local
upload can still be awaiting acceptance. The remote verifies the transfer and keeps
the submission record under the same ID. When the last bytes may have reached the
remote, the CLI reconnects to that ID without resending the command.

| | |
|---|---|
| `--max-wait 480` | limit the time spent sending, waiting, and fetching; exit 125 before submission or 75 once the run may have been submitted |
| `sb run --wait ID` | wait again and print the result |
| `sb run --log ID` | fetch the logs so far and print the end |
| `sb run --stop ID` | stop a run of this folder |
| `sb run --list` | the runs of the last 3 days |
| `--timeout 1800` | stop a step after this long (1800 s if not given) |

Ctrl-C ends the local call. A submitted run continues. An incomplete upload
cannot start the command. A refusal before acceptance includes the failed phase
or reason and can be retried as a new run. If acceptance is unconfirmed, the CLI
prints `--wait ID` and reports `result: acceptance_unknown` with `--json`.
Use that command to check the original ID before starting another run.

`sb run --stop ID` also cancels Docker's image identity probe if a cold image
is still being pulled. The supervisor reaps that Docker process before it
sweeps containers by run label.

A server takes two runs at a time. `sb run` uses the two slots of `~/bin/testq`
(`~/testq/slot1.lock` and `slot2.lock`), so runs by hand count too. A run waits
up to two hours. The oldest queued `sb run` checks for a free slot about every
10 seconds, matching `testq`'s polling pace. `sb run --wait ID` and
`sb run --list --json` show the latest holders reported by the queue log.
While waiting, the terminal prints the holders again when they change.

## Exit codes

| code | meaning |
|---|---|
| 0–255 | the highest exit code of the steps |
| 2 | wrong use of `sb run` |
| 75 | submission or result pending: use the printed command to check the original ID |
| 124 | a step reached its time limit |
| 125 | nothing ran, the server lost the run, or a step has no known result |
| 130 | you stopped waiting |
| 143 | the run was stopped |

## Containers

A step runs with your server user's numeric UID and GID, with all capabilities
dropped, a CPU and memory limit and a low share of a busy host. Each step and
package installer has its own writable home at `/sb-run-home`. When the image has
no passwd entry for that UID, the runner adds one to a read-only copy of the image's
passwd file. Programs such as `initdb` can resolve the UID and find its home.
The step has the network and can write within its isolated copy of the project.

## Not a durable job

`sb run` does not use the job registry of `sb job-start`. It needs no commit, no
workspace and no Sandbox service on the server, only Docker and Python 3.8, and its
runs are gone after 3 days. For a WordPress site, a database, a host command, or a
result that must be kept, use `sb test`, `sb job-start` or `sb ci run`.

On the server everything is in `~/.sandbox-run/`, which only your server user can
open. A finished run's containers and copies go at once, and its state and logs
after 3 days. So do sent files that no run used for 3 days.

The logs there are kept as the commands printed them. Secrets are blanked out only
in what comes back to you, so do not print any.
