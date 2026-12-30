"""`sb run`: run commands on the server with the current files and wait for the result."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from functools import partial
from pathlib import Path

from sandbox.registry import CommandSpec, register_specs

PENDING, FAILED, USAGE, INTERRUPTED = 75, 125, 2, 130
MARKER = ".sandbox-run"
KEEP_SECONDS = 3 * 86400
_IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._/:@-]{0,254}")
_STEP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")
_MEMORY = re.compile(r"[1-9][0-9]*[mg]")


class Usage(ValueError):
    pass


def configure(parser) -> None:
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.description = ("Run commands in throwaway containers on a server with your current files, committed or "
                          "not,\nand wait for the short result. Nothing to commit, copy or poll.")
    parser.epilog = """examples:
  sb run --php 8.3 --install -- vendor/bin/phpunit --testsuite unit
  sb run --node 22 --install --step types='npm run type-check' --step unit='npm test -- --run' --get coverage
  sb run --php 8.3 --install --with ../xspeed --step lint@php7.4='php -l xspeed-pro.php' --step unit=vendor/bin/phpunit

exit code: the highest of the steps; 124 step time limit, 125 failed or unknown result,
75 submission or result pending (run the printed command)."""
    where = parser.add_argument_group("what to run, and where")
    where.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND",
                       help="one command; a single quoted argument runs in a shell")
    where.add_argument("--step", action="append", default=[], metavar="NAME[@IMAGE]=COMMAND",
                       help="a shell command with its own copy of the files, log and exit code; repeat it to run "
                            "several side by side")
    where.add_argument("--image", help="container image, for example wordpress:cli-php8.3")
    where.add_argument("--php", metavar="VERSION", help="short for --image php:VERSION-cli")
    where.add_argument("--node", metavar="VERSION", help="short for --image node:VERSION-bookworm")
    where.add_argument("--remote", help="the server (default: the project's, or the only one)")
    where.add_argument("--project-dir", help="the folder to send (default: this Git worktree)")
    where.add_argument("--with", dest="beside", action="append", default=[], metavar="PATH[=NAME]",
                       help="send a second folder and put it beside the first one, as ../NAME")
    where.add_argument("--install", action="append", nargs="?", const=".", default=[], metavar="FOLDER",
                       help="composer install / npm ci first, only when a lock file changed")
    where.add_argument("--get", action="append", default=[], metavar="PATH",
                       help="return changes here (other files it makes are not kept)")
    limits = parser.add_argument_group("limits")
    limits.add_argument("--timeout", type=int, default=1800, metavar="SECONDS",
                        help="stop a step after this long (default 1800)")
    limits.add_argument("--max-wait", type=int, metavar="SECONDS",
                        help="limit submission and result waiting; exit 75 if there may already be a run")
    limits.add_argument("--cpus", type=float, help="CPUs for each step (default: 4 shared by the steps)")
    limits.add_argument("--memory", help="memory for each step, for example 4g (default: 6g, 4g or 3g by steps)")
    later = parser.add_argument_group("a run that was started before").add_mutually_exclusive_group()
    later.add_argument("--wait", metavar="ID", help="wait for it and print its result")
    later.add_argument("--log", metavar="ID", help="fetch its logs so far and print the end")
    later.add_argument("--stop", metavar="ID", help="stop it; only a run of this folder")
    later.add_argument("--list", action="store_true", help="the runs of the last 3 days")
    parser.add_argument("--json", action="store_true", help="print one JSON object")


# -- what was asked ------------------------------------------------------------

def image_name(value: str) -> str:
    short = re.fullmatch(r"(php|node)-?([0-9]+(?:\.[0-9]+)*)", value)
    if short:
        return f"php:{short[2]}-cli" if short[1] == "php" else f"node:{short[2]}-bookworm"
    if not _IMAGE.fullmatch(value):
        raise Usage(f"{value!r} is not an image name")
    return value


def default_image(args) -> str | None:
    given = [(name, value) for name in ("image", "php", "node") if (value := getattr(args, name))]
    if len(given) > 1:
        raise Usage("give one of --image, --php and --node; a step can name its own: --step lint@php7.4='...'")
    if not given:
        return None
    name, value = given[0]
    if name != "image" and not _VERSION.fullmatch(value):
        raise Usage(f"--{name} takes a version number, not {value!r}")
    return image_name(value if name == "image" else name + value)


def shell_words(line: str) -> list[str]:
    """The words of a shell line, so that ``--password x`` is seen in it as in an argv."""
    try:
        return shlex.split(line)
    except ValueError:  # A quote that is not closed; the shell says so.
        return line.split()


def parse_steps(args) -> list[dict]:
    from sandbox.services.redaction import argv_credential_classes
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.command[:1] != ["--"] and command and command[0].startswith("-"):
        raise Usage(f"unknown option {command[0]!r}; the command comes after --")
    if bool(command) == bool(args.step):
        raise Usage("give a command after --, or one or more --step NAME=COMMAND")
    image, steps = default_image(args), []
    if command:
        shell = len(command) == 1 and re.search(r"[\s;&|<>$`(]", command[0])
        steps.append({"name": "run", "image": image, **({"shell": command[0]} if shell else {"argv": command})})
    for value in args.step:
        head, equals, line = value.partition("=")
        name, at, own = head.partition("@")
        if not equals or not line.strip() or not _STEP.fullmatch(name) or name.startswith("install-"):
            raise Usage(f"--step takes NAME=COMMAND or NAME@IMAGE=COMMAND, not {value!r}")
        steps.append({"name": name, "image": image_name(own) if at else image, "shell": line})
    if len({step["name"].lower() for step in steps}) != len(steps):
        raise Usage("two steps have the same name")
    for step in steps:
        if not step["image"]:
            raise Usage("say where to run it: --php 8.3, --node 22 or --image IMAGE")
        argv = step.get("argv") or [step["shell"]]
        found = {name: None for words in [argv, *map(shell_words, argv)] for name in argv_credential_classes(words)}
        if found:
            raise Usage(f"the command of step {step['name']!r} seems to hold a secret ({', '.join(found)}); "
                        "sb run does not send secrets")
    return steps


def parse_limits(args, count: int) -> dict:
    parallel = min(count, 3)
    if not 1 <= args.timeout <= 86400:
        raise Usage("--timeout takes 1 to 86400 seconds")
    if args.max_wait is not None and args.max_wait < 1:
        raise Usage("--max-wait takes at least 1 second")
    if args.memory and not _MEMORY.fullmatch(args.memory):
        raise Usage("--memory takes a number with m or g, for example 4g")
    cpus = args.cpus if args.cpus is not None else round(4 / parallel, 2)
    if not 0.1 <= cpus <= 64:
        raise Usage("--cpus takes 0.1 to 64")
    return {"parallel": parallel, "cpus": str(cpus), "memory": args.memory or {1: "6g", 2: "4g", 3: "3g"}[parallel]}


def inner_paths(values: list[str], option: str) -> list[str]:
    for value in values:
        if not value or value.startswith("/") or "\0" in value:
            raise Usage(f"{option} takes a path relative to the project, not {value!r}")
    return [os.path.normpath(value) for value in values]


def check_inside(paths: list[str], names: list[str]) -> None:
    """Each --get path, from the first folder, must end in one of the folders that are sent."""
    for path in paths:
        if os.path.normpath(os.path.join(names[0], path)).split("/")[0] not in names:
            raise Usage(f"--get {path} is outside the folders that are sent")


def beside(value: str) -> tuple[Path, str | None]:
    path, equals, name = value.rpartition("=")
    if equals and not Path(value).expanduser().is_dir():
        return Path(path).expanduser(), name
    return Path(value).expanduser(), None


def choose_remote(args) -> tuple[str, dict]:
    import sandbox.core._remote as remote
    known = sorted(remote.list_remotes())
    name = args.remote
    if not name:
        from sandbox.application.context import load_project_descriptor
        from sandbox.config.runtime import normalize_runtime_policy
        try:
            found = load_project_descriptor(args.project_dir or os.getcwd()) or {}
            name = normalize_runtime_policy(found.get("runtime")).get("remote")
        except (Exception, SystemExit):  # noqa: BLE001 - a folder without a readable config has no choice of its own
            name = None
        name = name or (known[0] if len(known) == 1 else None)
    if not name:
        raise Usage(f"which server? --remote {' | '.join(known)}" if known
                    else "no remote is registered (sb remote add)")
    entry = remote.get_remote(name)
    if not isinstance(entry, dict):
        raise Usage(f"no remote named {name!r}; known: {', '.join(known) or 'none'}")
    return name, entry


# -- this machine's own folders ------------------------------------------------

def runs_folder() -> Path:
    from sandbox.core._paths import RUNTIME_DIR
    folder = Path(RUNTIME_DIR) / "runs"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def folder_key(root: Path) -> str:
    """Names one folder of this machine on the server, without its path."""
    file = runs_folder() / ".machine"
    try:
        with open(file, "x") as stream:
            stream.write(secrets.token_hex(16))
    except FileExistsError:
        pass
    machine = file.read_text()
    if not machine:  # Another first call is writing it just now.
        time.sleep(.2)
        machine = file.read_text()
    return hashlib.sha256(f"{machine}\0{root}".encode("utf-8", "surrogateescape")).hexdigest()[:32]


def local_folder(run_id: str) -> Path:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{6}-[0-9a-f]{6}", run_id):
        raise Usage(f"{run_id!r} is not the id of a run; sb run --list shows them")
    folder = runs_folder() / run_id
    if folder.is_symlink():
        raise Usage(f"{folder} is a link; sb run writes nothing through it")
    folder.mkdir(exist_ok=True, mode=0o700)
    (folder / MARKER).touch()
    return folder


def clean_up() -> None:
    for folder in runs_folder().iterdir():
        marker = folder / MARKER
        if not folder.is_symlink() and marker.is_file() and time.time() - marker.stat().st_mtime > KEEP_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)


# -- the actions ----------------------------------------------------------------

def say(text: str) -> None:
    from sandbox.services.redaction import redact_text
    print("sb run: " + redact_text(text), file=sys.stderr, flush=True)


class Progress:
    """Report slot holder changes and run transitions on stderr."""

    def __init__(self) -> None:
        self.waiting_for = ()
        self.accepted = self.running = self.ending = False
        self.receipt = None

    def __call__(self, state: dict) -> None:
        if state["status"] == "submitting":
            return
        if not self.accepted:
            self.accepted = True
            if self.receipt and state.get("result") != "not_submitted":
                say(self.receipt)
        holders = tuple(state.get("waiting_for") or ())
        if holders and holders != self.waiting_for:
            say("waiting for a free slot; " + "; ".join(holders))
        self.waiting_for = holders
        if state["status"] == "running" and not self.running:
            self.running = True
            say("running")
        if state["status"] == "ending" and not self.ending:
            self.ending = True
            say("Docker on the remote does not answer; the run ends when its containers are gone")


def again(name: str, run_id: str, action: str = "--wait") -> str:
    return shlex.join(["sb", "run", "--remote", name, action, run_id])


def finish(args, name: str, state: dict, folder: Path) -> int:
    from sandbox.quick_run import report
    from sandbox.services.redaction import redact_structure, redact_text
    code = report.exit_code(state)
    rows = report.steps(state, folder)
    files = sorted(str(path) for path in (folder / "files").rglob("*") if path.is_file())
    # Only a digest is the text of a log. Everything around it follows the strict rules.
    digests = [redact_text(row.pop("digest"), shown_log=True) if "digest" in row else None for row in rows]
    shown = redact_structure({
        "ok": code == 0, "id": state["id"], "remote": name, "result": state.get("result"), "exit_code": code,
        "steps": rows, "notes": report.notes_of(state), "folder": str(folder), "files": files})
    for row, digest in zip(shown["steps"], digests):
        if digest is not None:
            row["digest"] = digest
    if args.json:
        print(json.dumps(shown, sort_keys=True))
    else:
        print(report.text(state, shown["steps"], shown["notes"], shown["folder"], len(files)))
    return code


def pending(args, name: str, run_id: str, reason: str, code: int, ended: bool = False,
            acceptance_unknown: bool = False) -> int:
    command = again(name, run_id)
    result = "acceptance_unknown" if acceptance_unknown else "ended" if ended else "running"
    if args.json:
        print(json.dumps({"ok": False, "id": run_id, "remote": name, "reason": reason,
                          "result": result,
                          "exit_code": code, "wait_cmd": command, "stop_cmd": again(name, run_id, "--stop")},
                         sort_keys=True))
    else:
        status = "has no acceptance confirmation" if acceptance_unknown else "has ended" if ended else "goes on"
        print(f"{reason}; run {run_id} {status}.\nwait for it: {command}\n"
              f"stop it:     {again(name, run_id, '--stop')}")
    return code


def wait_limit(args) -> float | None:
    return None if args.max_wait is None else time.monotonic() + args.max_wait


def watch(args, name: str, target: dict, run_id: str, folder: Path, until: float | None, *,
          channel=None, progress: Progress | None = None, started: bool = False) -> int:
    from sandbox.quick_run import client
    progress = progress if progress is not None else Progress()
    try:
        state = client.follow(target, run_id, channel, started=started, until=until, folder=folder, on_state=progress)
    except client.WaitOver as over:
        return pending(args, name, run_id, f"no result after {args.max_wait} s", PENDING, over.ended,
                       acceptance_unknown=not progress.accepted and not over.ended)
    except client.ConnectionLost as error:
        return pending(args, name, run_id, str(error), PENDING, acceptance_unknown=not progress.accepted)
    except client.Interrupted:
        return pending(args, name, run_id, "stopped waiting", INTERRUPTED, acceptance_unknown=not progress.accepted)
    return finish(args, name, state, folder)


def start(args) -> int:
    from sandbox.quick_run import client, source
    steps = parse_steps(args)
    folders = [(Path(args.project_dir or "."), None), *map(beside, args.beside)]
    request = {"steps": steps, "limits": parse_limits(args, len(steps)), "timeout": args.timeout,
               "get": inner_paths(args.get, "--get"),
               "id": time.strftime("%m%d-%H%M%S-") + secrets.token_hex(3)}
    install = inner_paths(args.install, "--install")
    if any(path.split("/")[0] == ".." for path in install):
        raise Usage("--install takes a folder of the project; the folders of --with are installed too")
    until = wait_limit(args)
    name, target = choose_remote(args)
    run_id = request["id"]
    folder = local_folder(run_id)
    progress = Progress()
    limit = partial(client.remaining, until)

    def trees():
        found = []
        for number, (path, given) in enumerate(folders):
            tree = source.collect(path, given, limit=limit)
            # The other folders are there to be used by the first one: only their top is installed.
            asked = install if number == 0 else ["."] if install else []
            found.append((tree, {"key": folder_key(tree.root), "install": asked}))
        if len({tree.name for tree, _ in found}) != len(found):
            raise Usage("two folders have the same name; name one: --with PATH=NAME")
        check_inside(request["get"], [tree.name for tree, _ in found])
        return found

    def told(count: int, size: int, sent: list) -> None:
        names = ", ".join(tree.name for tree in sent)
        say("upload complete locally; waiting for the remote to confirm acceptance")
        progress.receipt = (f"{run_id} on {name}: sent {count} changed files of {names} "
                            f"({max(1, size // 1024)} KB); run accepted")
        left_out = [path for tree in sent for path in tree.left_out]
        if left_out:
            say("not sent (secrets or other repositories): " + ", ".join(left_out[:8])
                + (f" and {len(left_out) - 8} more" if len(left_out) > 8 else ""))

    clean_up()
    say(f"{run_id} on {name}. If this call is cut off: {again(name, run_id)}")
    try:
        channel = client.start(target, request, trees, told, until, say)
    except client.SubmissionFailed as error:
        return _fail(args, str(error), FAILED, id=run_id, remote=name, result="not_submitted")
    except client.Interrupted as error:
        if error.may_start:
            return pending(args, name, run_id, "stopped waiting", INTERRUPTED, acceptance_unknown=True)
        return _fail(args, "stopped while sending the files; nothing ran", INTERRUPTED,
                     id=run_id, remote=name, result="not_submitted")
    return watch(args, name, target, run_id, folder, until, channel=channel, progress=progress, started=True)


def show_log(args, name: str, target: dict) -> int:
    from sandbox.quick_run import client
    folder = local_folder(args.log)
    with client.Channel(target, {"op": "log", "id": args.log}) as channel:
        while (message := channel.event())["event"] != "output":
            if message["event"] == "unknown":
                raise client.RunError(f"there is no submission record for run {args.log} on {name}")
        client.receive(channel, folder)
    logs = {path.stem: str(path) for path in sorted(folder.glob("*.log"))}
    if args.json:
        print(json.dumps({"ok": True, "id": args.log, "status": message["state"]["status"], "logs": logs}))
        return 0
    print(f"run {args.log}: {message['state']['status']}")
    for path in logs.values():
        lines = Path(path).read_text(errors="replace").splitlines()
        print("\n".join([f"{path} ({len(lines)} lines), the end:", *lines[-max(5, 36 // len(logs)):]]))
    return 0


def stop(args, name: str, target: dict) -> int:
    from sandbox.quick_run import client, source
    owner = folder_key(source.top(Path(args.project_dir or ".")))
    with client.Channel(target, {"op": "stop", "id": args.stop, "owner": owner}) as channel:
        while (message := channel.event())["event"] != "output":
            if message["event"] == "unknown":
                raise client.RunError(f"there is no run {args.stop} on {name}")
        client.receive(channel, local_folder(args.stop))
    state = message["state"]
    said = "stopped" if state.get("result") == "stopped" else f"had already ended (exit {state.get('exit_code')})"
    print(json.dumps({"ok": True, "id": args.stop, "result": state.get("result")}) if args.json
          else f"run {args.stop} {said}")
    return 0


def show_list(args, name: str, target: dict) -> int:
    from sandbox.quick_run import client, source
    owner = folder_key(source.top(Path(args.project_dir or ".")))
    with client.Channel(target, {"op": "list", "owner": owner}) as channel:
        while (message := channel.event())["event"] != "list":
            pass
    if args.json:
        print(json.dumps({"ok": True, "remote": name, "runs": message["runs"]}, sort_keys=True))
        return 0
    for run in message["runs"]:
        end = f"exit {run['exit_code']}" if run["status"] == "done" else run["status"]
        print(f"{run['id']}  {end:<11} {run['project']}: {', '.join(step['name'] for step in run['steps'])}"
              + ("  (this folder)" if run["yours"] else ""))
    if not message["runs"]:
        print("no runs in the last 3 days")
    return 0


def cmd_run(_cfg, args) -> None:
    """Run commands on the server with the current files, committed or not, and print a short result."""
    from sandbox.quick_run import client, source
    client.catch_termination()
    try:
        if args.wait or args.log or args.stop or args.list:
            if args.command or args.step:
                raise Usage("--wait, --log, --stop and --list take no command")
            name, target = choose_remote(args)
            code = (watch(args, name, target, args.wait, local_folder(args.wait), wait_limit(args)) if args.wait else
                    show_log(args, name, target) if args.log else
                    stop(args, name, target) if args.stop else show_list(args, name, target))
        else:
            code = start(args)
    except (Usage, source.SourceError) as error:
        code = _fail(args, str(error), USAGE)
    except (client.RunError, OSError, EOFError) as error:
        code = _fail(args, str(error) or type(error).__name__, FAILED)
    except client.Interrupted:
        code = _fail(args, "stopped while sending the files; sb run --list shows whether it began", INTERRUPTED)
    raise SystemExit(code)


def _fail(args, message: str, code: int, **fields) -> int:
    from sandbox.services.redaction import redact_text
    message = redact_text(message)
    print(json.dumps({"ok": False, "exit_code": code, "error": message, **fields}) if args.json
          else f"sb run: {message}", file=sys.stdout if args.json else sys.stderr)
    return code


def _dispatch(args) -> bool:
    cmd_run({}, args)
    return True


register_specs((
    CommandSpec("run", cmd_run, configure=configure, owner=__name__, scope="global",
                preconfiguration_dispatch=_dispatch, predispatch_policy=lambda _args: True,
                help="run commands on a server with your current files and wait for the short result"),
))
