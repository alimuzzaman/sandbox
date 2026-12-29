"""The server side of `sb run` (docs/quick-run.md, docs/decisions/0018-quick-run.md).

`client.py` sends this file over SSH with every call; nothing is installed.
Standard library of Python 3.8 only, no import of the sandbox package.

    ~/.sandbox-run/
      trees/<key>/    the last sent files of one local folder, and its installed packages
      runs/<id>/      one run: its state, logs, requested files, and its own view of the files
      cache/, locks/

A sent file is never written again: a change replaces it. So a run can use hard
links as the read-only layer of an overlay, and what a container writes goes to
that step's own upper layer.
"""
import fcntl
import gzip
import hashlib
import json
import os
import random
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")
ROOT = os.path.join(HOME, ".sandbox-run")
QUEUE = os.path.join(HOME, "testq")  # Shared with ~/bin/testq: two slots for the whole host.
SLOTS = (1, 2)
MARKER = ".sandbox-run"
KEEP_SECONDS = 3 * 86400
QUEUE_SECONDS = 2 * 3600
QUEUE_STEP = 10  # As ~/bin/testq, so neither gets a free slot first more often.
INSTALL_SECONDS = 1800
IDLE_SECONDS = 120  # An upload that stops this long is given up.
TREE_WAIT_SECONDS = 600
PROGRESS_SECONDS = 10
MIN_FREE_BYTES = 3 * 1024 ** 3
LOG_HEAD, LOG_TAIL = 40 * 1024 ** 2, 1024 ** 2
FILES_BYTES = 500 * 1024 ** 2
RUN_ID = re.compile(r"[0-9]{4}-[0-9]{6}-[0-9a-f]{6}")
STEP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
COMPOSER_IMAGE = "composer:2"
NODE_IMAGE = "node:22-bookworm"
CONTAINER_HOME = "/sb-run-home"
# The same way of starting a command in every image, with bash where it exists.
SHELL = 'if command -v bash >/dev/null 2>&1; then exec bash -c "$1"; fi; exec sh -c "$1"'


class Refused(Exception):
    """A message for the user; nothing ran."""


class Stopped(BaseException):
    pass


# -- small helpers ------------------------------------------------------------

def emit(event, **fields):
    sys.stdout.buffer.write(json.dumps(dict(fields, event=event)).encode() + b"\n")
    sys.stdout.buffer.flush()


def write_json(path, value):
    temporary = "%s.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(temporary, "w") as stream:
            json.dump(value, stream)
        os.replace(temporary, path)
    except OSError:
        wipe(temporary)
        raise


def read_json(path, default=None):
    try:
        with open(path) as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return default


def run_dir(run_id):
    if not RUN_ID.fullmatch(run_id):
        raise Refused("not a run id: %r" % run_id)
    return os.path.join(ROOT, "runs", run_id)


def lock(path, flags):
    """An open handle that holds the lock, or None when LOCK_NB finds it taken."""
    handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(handle, flags)
    except BlockingIOError:
        os.close(handle)
        return None
    return handle


def alive(run):
    """Whether the process of this run still holds its lock."""
    try:
        handle = os.open(os.path.join(run, "alive.lock"), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(handle)


def prepare_root():
    if os.getuid() == 0:
        raise Refused("this remote logs in as root; sb run needs an ordinary user in the docker group")
    if not re.fullmatch(r"[A-Za-z0-9/._-]+", ROOT):
        raise Refused("the home folder on the remote has a name that cannot be used for a mount")
    marker = os.path.join(ROOT, MARKER)
    if not os.path.exists(marker):
        # A peer may have initialized the root since our first lookup.
        # Check ownership after observing contents, before refusing them.
        if os.path.isdir(ROOT) and os.listdir(ROOT) and not os.path.exists(marker):
            raise Refused("%s exists and was not made by sb run" % ROOT)
        os.makedirs(ROOT, 0o700, exist_ok=True)
        try:
            open(marker, "x").close()
        except FileExistsError:
            if not os.path.isfile(marker):
                raise Refused("%s has an invalid sb run marker" % ROOT)
    os.chmod(ROOT, 0o700)  # Logs are kept here as they were printed.
    for name in ("trees", "runs", "cache", "locks"):
        os.makedirs(os.path.join(ROOT, name), exist_ok=True)
        os.chmod(os.path.join(ROOT, name), 0o700)
    os.makedirs(QUEUE, exist_ok=True)


def wipe(path):
    """Remove a folder of this tool, also where a package made it read-only. Never follows a link."""
    try:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(path)
            return
        if info.st_mode & 0o700 != 0o700 and info.st_uid == os.getuid():
            os.chmod(path, 0o700)
        for name in os.listdir(path):
            wipe(os.path.join(path, name))
    except OSError:
        pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def docker(*args, stderr=subprocess.DEVNULL, **options):
    return subprocess.run(["docker"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=stderr, universal_newlines=True, **options)


def containers_gone(run_id, tries=None):
    """Remove the containers of a run. True when Docker says that none is left.

    Without ``tries`` it does not give up."""
    attempt = 0
    while True:
        try:
            found = docker("ps", "--all", "--quiet", "--filter", "label=sb-run.id=" + run_id, timeout=60)
            if found.returncode == 0:
                if not found.stdout.split():
                    return True
                docker("rm", "--force", "--volumes", *found.stdout.split(), timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass
        attempt += 1
        if attempt == tries:
            return False
        time.sleep(min(.2 * attempt, 30))


# -- the files ----------------------------------------------------------------

def own_path(root, relative):
    """The path below ``root``, or None when it leaves ``root`` or goes through a link."""
    relative = os.path.normpath(relative)
    if relative.startswith("/") or relative.split("/")[0] == "..":
        return None
    place = root
    for part in relative.split("/"):
        place = os.path.join(place, part)
        if os.path.islink(place):
            return None
    return place


def is_file(path):
    """A file itself, not a link to one."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def check_request(request):
    """What the client has checked too: names that become paths here stay below the sent folders."""
    names = [tree["name"] for tree in request["trees"]]
    if len(set(names)) != len(names) or len(set(tree["key"] for tree in request["trees"])) != len(names):
        raise Refused("the same folder is given twice")
    for tree in request["trees"]:
        tree_dir(tree)
        for folder in tree["install"]:
            if "\0" in folder or os.path.normpath(folder).split("/")[0] in ("", ".."):
                raise Refused("--install %r is outside the sent folder" % folder)
    for path in request["get"]:
        if "\0" in path or os.path.normpath(os.path.join(names[0], path)).split("/")[0] not in names:
            raise Refused("--get %r is outside the sent folders" % path)
    for step in request["steps"]:
        if not STEP_NAME.fullmatch(step["name"]):
            raise Refused("unsafe step name %r" % step["name"])


def safe_path(path):
    if not isinstance(path, str) or not path or path.startswith("/") or "\0" in path \
            or any(part in ("", ".", "..") for part in path.split("/")):
        raise Refused("unsafe file name %r" % path)
    return path


def checked(files):
    """{path: [kind, executable, size, mtime, link target, ctime, inode]} with names that stay in their folder."""
    for path in files:
        safe_path(path)
        parent = os.path.dirname(path)
        while parent:
            if parent in files:
                raise Refused("%r is a file and a folder" % parent)
            parent = os.path.dirname(parent)
    return files


def read_exact(stream, size, target=None):
    chunks = []
    while size:
        chunk = stream.read(min(size, 1 << 20))
        if not chunk:
            raise EOFError("the connection ended during the upload")
        size -= len(chunk)
        if target is None:
            chunks.append(chunk)
        else:
            target.write(chunk)
    return b"".join(chunks)


class Upload:
    """stdin that gives up when nothing arrives, so a dead connection frees the folder."""

    def read(self, size=-1):
        if not select.select([0], [], [], IDLE_SECONDS)[0]:
            raise EOFError("the upload stopped")
        return os.read(0, 1 << 20 if size < 0 else size)


def tree_dir(tree):
    if not re.fullmatch(r"[0-9a-f]{32}", tree["key"]) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
                                                                         tree["name"]):
        raise Refused("unsafe folder name")
    return os.path.join(ROOT, "trees", tree["key"])


def receive(trees, incoming, wanted):
    """Read the wanted files into ``incoming``; a file that is gone by now leaves the list."""
    os.makedirs(incoming)
    pending = [set(paths) for paths in wanted]
    with gzip.GzipFile(fileobj=Upload(), mode="rb") as stream:
        while True:
            head = json.loads(stream.readline() or b"null")
            if head is None:
                raise EOFError("the connection ended during the upload")
            if head.get("end"):
                # Force gzip to validate the trailer, and wait for the client's write-side EOF.
                if any(pending) or stream.read(1):
                    raise Refused("the upload did not match the requested files")
                return
            number, path = head["tree"], head["path"]
            if type(number) is not int or not 0 <= number < len(trees) or path not in pending[number]:
                raise Refused("the upload did not match the requested files")
            pending[number].remove(path)
            files = trees[number]["files"]
            entry = files[path]
            if head.get("gone"):
                del files[path]
                continue
            if type(head["size"]) is not int or head["size"] < 0:
                raise Refused("the upload gave an invalid file size")
            entry[1], entry[2], entry[3] = head["executable"], head["size"], head["mtime"]
            entry[5], entry[6] = head["ctime"], head["inode"]
            name = os.path.join(incoming, "%d-%s" % (number, digest(path)))
            with open(name, "wb") as target:
                read_exact(stream, head["size"], target)
            os.chmod(name, 0o755 if entry[1] else 0o644)
            os.utime(name, ns=(entry[3], entry[3]))


def digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()


def update(directory, number, tree, old, incoming):
    """Make ``files/`` equal to the sent list. The list goes first and comes back last, so an
    interrupted update is sent again as a whole."""
    base, listing, new = os.path.join(directory, "files"), os.path.join(directory, "files.json"), tree["files"]
    if old == new:
        return
    if os.path.exists(listing):
        os.unlink(listing)
    if not old:
        wipe(base)
    for path in old:
        if new.get(path) != old[path]:
            target = os.path.join(base, path)
            if os.path.lexists(target):
                os.unlink(target)
            parent = os.path.dirname(path)
            while parent:
                try:
                    os.rmdir(os.path.join(base, parent))
                except OSError:
                    break
                parent = os.path.dirname(parent)
    os.makedirs(base, exist_ok=True)
    for path, entry in new.items():
        if old.get(path) == entry:
            continue
        target = os.path.join(base, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if entry[0] == "link":
            os.symlink(entry[4], target)
        else:
            os.rename(os.path.join(incoming, "%d-%s" % (number, digest(path))), target)
    write_json(listing, new)


def link_copy(directory, files, target):
    base, made = os.path.join(directory, "files"), set()
    os.makedirs(target)
    for path, entry in files.items():
        parent = os.path.dirname(path)
        if parent not in made:
            os.makedirs(os.path.join(target, parent), exist_ok=True)
            made.add(parent)
        if entry[0] == "link":
            os.symlink(entry[4], os.path.join(target, path))
        else:
            os.link(os.path.join(base, path), os.path.join(target, path))


# -- start, wait, stop, list --------------------------------------------------

def take_tree_lock(tree, deadline):
    path = os.path.join(ROOT, "locks", tree["key"])
    next_report = 0
    while True:
        turn = lock(path, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if turn is not None:
            return turn
        now = time.monotonic()
        if now >= deadline:
            raise Refused("timed out waiting for the source lock for %s" % tree["name"])
        if now >= next_report:
            emit("tree_lock", tree=tree["name"])
            next_report = now + PROGRESS_SECONDS
        if select.select([0], [], [], min(.2, deadline - now))[0]:
            raise EOFError("the connection ended while waiting for the source lock")


def submission_failed(state, message):
    return dict(state, status="done", result="not_submitted", exit_code=125, ended=time.time(),
                notes=state["notes"] + [message], waiting_for=None)


def start(request):
    prepare_root()
    if shutil.disk_usage(ROOT).free < MIN_FREE_BYTES:
        raise Refused("the remote has less than 3 GB of free disk space")
    check_request(request)
    trees, run = request["trees"], run_dir(request["id"])
    try:
        os.mkdir(run, 0o700)
    except FileExistsError:
        raise Refused("run %s already has a submission record; use --wait %s" % (request["id"], request["id"]))
    lease = lock(os.path.join(run, "alive.lock"), fcntl.LOCK_EX)
    incoming = os.path.join(run, "incoming")
    held = []
    asked_for_files = False
    launched = False
    state_path = os.path.join(run, "state.json")
    state = {
        "id": request["id"], "status": "submitting", "owner": trees[0]["key"], "project": trees[0]["name"],
        "created": time.time(), "steps": [{"name": step["name"], "image": step["image"], "status": "waiting"}
                                          for step in request["steps"]], "notes": []}
    try:
        open(os.path.join(run, MARKER), "w").close()
        write_json(state_path, state)
        old = {}
        deadline = time.monotonic() + TREE_WAIT_SECONDS
        for tree in sorted(trees, key=lambda item: item["key"]):  # One order, so two runs cannot block each other.
            directory = tree_dir(tree)
            held.append(take_tree_lock(tree, deadline))
            os.makedirs(directory, exist_ok=True)
            open(os.path.join(directory, MARKER), "w").close()  # Its time says when the folder was last used.
            old[tree["key"]] = read_json(os.path.join(directory, "files.json"), {})
        wanted = [[path for path, entry in checked(tree["files"]).items()
                   if entry[0] == "file" and old[tree["key"]].get(path) != entry] for tree in trees]
        emit("want", files=wanted)
        asked_for_files = True
        receive(trees, incoming, wanted)
        for number, tree in enumerate(trees):
            update(tree_dir(tree), number, tree, old[tree["key"]], incoming)
            link_copy(tree_dir(tree), tree["files"], os.path.join(run, "src", tree["name"]))
        wipe(incoming)
        for tree in trees:
            tree["patches"] = digest(json.dumps(sorted(
                [path, entry] for path, entry in tree.pop("files").items() if "patches/" in path)))
        write_json(os.path.join(run, "request.json"), request)
        with open(os.path.join(run, "runner.py"), "w") as stream:
            stream.write(SOURCE)  # noqa: F821 - given by the bootstrap in client.py
        with open(os.path.join(run, "runner.log"), "wb") as log:
            subprocess.Popen([sys.executable, "-I", os.path.join(run, "runner.py"), "supervise", request["id"],
                              str(lease)], cwd=run, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             pass_fds=[lease], start_new_session=True)
            launched = True
    except Exception as error:  # Keep the outcome and the ID even if the client has disconnected.
        if launched:
            raise
        wipe(incoming)
        wipe(os.path.join(run, "src"))
        message = str(error) if isinstance(error, (Refused, EOFError)) else "%s: %s" % (type(error).__name__, error)
        write_json(state_path, submission_failed(state, "submission failed before running: " + message))
        if not asked_for_files:
            if isinstance(error, BrokenPipeError):
                raise
            raise Refused(message) from None
    finally:
        for handle in held:
            os.close(handle)
        os.close(lease)
    watch(request)


def observed_state(run, living):
    state = read_json(os.path.join(run, "state.json"))
    if state is not None and state["status"] == "submitting" and not living:
        return submission_failed(state, "the upload ended before the supervisor accepted it")
    return state


def watch(request, seconds=None):
    """Send each change of the state, then the logs and files. Ends when the client is gone."""
    run, last, began = run_dir(request["id"]), None, time.time()
    said = began
    holders, next_check = None, 0
    while True:
        living = alive(run)
        state = observed_state(run, living)
        if state is None and living:  # The submission is registering its ID.
            time.sleep(.1)
            if time.time() - said > 10:
                emit("tick")
                said = time.time()
            continue
        if state is None:
            emit("unknown")
            return
        if state["status"] != "done" and not living:
            containers_gone(request["id"], tries=5)
            state.update(status="done", result="lost", exit_code=125, waiting_for=None)
            state["notes"].append("the run ended without a result; the server may have restarted")
        if state["status"] == "queued" and state.get("waiting_for"):
            now = time.monotonic()
            if now >= next_check:
                holders, next_check = Run.holders(), now + QUEUE_STEP
            state["waiting_for"] = holders
        if state != last:
            emit("state", state=state)
            last, said = state, time.time()
        elif time.time() - said > 10:
            emit("tick")
            said = time.time()
        if state["status"] == "done":
            send_output(run, state)
            return
        if seconds is not None and time.time() - began > seconds:
            return
        time.sleep(.1)


def send_output(run, state):
    """The logs and the requested files, after one line that announces them."""
    emit("output", state=state)
    with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", compresslevel=3) as stream:
        def send(kind, name, path, executable=False):
            with open(path, "rb") as source:
                size = os.fstat(source.fileno()).st_size
                stream.write(json.dumps({"kind": kind, "name": name, "size": size,
                                         "executable": executable}).encode() + b"\n")
                while size:
                    chunk = source.read(min(size, 1 << 20))
                    if not chunk:
                        raise EOFError("a log became shorter")
                    stream.write(chunk)
                    size -= len(chunk)
        logs = os.path.join(run, "logs")
        for name in sorted(os.listdir(logs)) if os.path.isdir(logs) else ():
            send("log", name, os.path.join(logs, name))
        wanted = os.path.join(run, "get")
        for parent, _folders, names in os.walk(wanted):
            for name in names:
                path = os.path.join(parent, name)
                send("file", os.path.relpath(path, wanted), path, os.access(path, os.X_OK))
        stream.write(b'{"kind": "end"}\n')
    sys.stdout.buffer.flush()


def show_log(request):
    run = run_dir(request["id"])
    state = observed_state(run, alive(run))
    if state is None:
        emit("unknown")
    else:
        send_output(run, state)


def stop(request):
    run = run_dir(request["id"])
    state = observed_state(run, alive(run))
    if state is None:
        emit("unknown")
        return
    if state["owner"] != request["owner"]:
        raise Refused("run %s belongs to another folder (%s); stop it from there" % (request["id"], state["project"]))
    if state["status"] == "submitting":
        raise Refused("run %s is still receiving files; wait for acceptance before stopping it" % request["id"])
    if alive(run) and state["status"] != "done":
        for _ in range(20):  # The process writes its number a moment after the start.
            state = read_json(os.path.join(run, "state.json"))
            if state.get("pid"):
                os.kill(state["pid"], signal.SIGTERM)
                break
            time.sleep(.1)
    watch(request, seconds=45)  # Also removes the containers of a run that lost its process.


def show_list(request):
    rows, holders = [], None
    parent = os.path.join(ROOT, "runs")
    for name in sorted(os.listdir(parent)) if os.path.isdir(parent) else ():
        run = os.path.join(parent, name)
        living = alive(run)
        state = observed_state(run, living)
        if state is None:
            continue
        if state["status"] != "done" and not living:
            state.update(status="done", result="lost", exit_code=125, waiting_for=None)
        if state["status"] == "queued" and state.get("waiting_for"):
            if holders is None:
                holders = Run.holders()
            state["waiting_for"] = holders
        state["yours"] = state.pop("owner") == request["owner"]
        rows.append(state)
    emit("list", runs=rows)


# -- the run itself, in a process of its own ----------------------------------

def add_passwd_entry(path, uid, gid):
    """Keep the image's accounts and add a login for the assigned UID if it is absent."""
    present = os.path.lexists(path)
    if present:
        if not is_file(path) or os.stat(path).st_size > 1024 ** 2:
            raise Refused("the image's /etc/passwd is not a small regular file")
        with open(path, "rb") as stream:
            original = stream.read()
    else:
        original = b""
    rows = [line.split(b":") for line in original.splitlines()]
    uid_bytes = str(uid).encode()
    if any(len(row) == 7 and row[2] == uid_bytes for row in rows):
        return False
    used = {row[0] for row in rows}
    name = b"sb-run"
    while name in used:
        name += b"-"
    entry = b"%s:x:%d:%d:Sandbox run:%s:/bin/sh\n" % (name, uid, gid, CONTAINER_HOME.encode())
    if present:
        os.chmod(path, 0o600)  # The Docker copy can retain a read-only mode.
    with open(path, "wb") as stream:
        stream.write(original)
        if original and not original.endswith(b"\n"):
            stream.write(b"\n")
        stream.write(entry)
    os.chmod(path, 0o644)
    return True


def oldest_waiter():
    """Choose from runs whose queued state is published and whose lease is still held."""
    parent = os.path.join(ROOT, "runs")
    first = None
    for name in os.listdir(parent) if os.path.isdir(parent) else ():
        if not RUN_ID.fullmatch(name):
            continue
        run = os.path.join(parent, name)
        state = read_json(os.path.join(run, "state.json"))
        if not isinstance(state, dict) or state.get("status") != "queued" or state.get("waiting_for", ()) is None:
            continue  # A queued run with waiting_for=None already has a slot and is preparing packages.
        created = state.get("created")
        if type(created) not in (float, int):
            continue
        order = (created, name)
        if (first is None or order < first) and alive(run):
            first = order
    return first[1] if first is not None else None


class Run:
    def __init__(self, run_id):
        self.id, self.dir = run_id, run_dir(run_id)
        self.request = read_json(os.path.join(self.dir, "request.json"))
        self.state = read_json(os.path.join(self.dir, "state.json"))
        self.guard = threading.Lock()
        self.containers, self.stopping, self.serial, self.slot = {}, False, 0, None
        self.identity_processes = set()
        self.used = []  # Locks on the packages this run uses, held to its end.
        self.got = set()  # The --get paths where a step made something.
        self.workers = []

    def save(self, target=None, **fields):
        with self.guard:
            (self.state if target is None else target).update(fields)
            write_json(os.path.join(self.dir, "state.json"), self.state)

    def note(self, text):
        self.save(notes=self.state["notes"] + [text])

    # The queue

    def queue_log(self, text):
        with open(os.path.join(QUEUE, "log"), "a") as stream:
            stream.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), text))

    @staticmethod
    def holders():
        """What the queue's log says about each slot; the lock itself does not name its holder."""
        last = {}
        try:
            with open(os.path.join(QUEUE, "log"), "rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
                for line in stream.read().decode("utf-8", "replace").splitlines():
                    match = re.match(r"(\S+) (slot\d+) pid=(\d+) (.*)", line)
                    if match:
                        last[match[2]] = match
        except OSError:
            pass
        found = []
        for number in SLOTS:
            match = last.get("slot%d" % number)
            known = match and not match[4].startswith("done rc=")
            found.append("slot %d: %s since %s" % (number, match[4][:120], match[1]) if known
                         else "slot %d: unknown" % number)
        return found

    def take_slot(self):
        deadline, told = time.monotonic() + QUEUE_SECONDS, False
        turn = None
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise Refused("no free slot in %d minutes" % (QUEUE_SECONDS // 60))
                if turn is None:
                    first = oldest_waiter()
                    if first is None or first == self.id:
                        turn = lock(os.path.join(ROOT, "locks", "queue"), fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Only the oldest waiter probes the shared slots, at testq's pace.
                for number in SLOTS if turn is not None else ():
                    handle = lock(os.path.join(QUEUE, "slot%d.lock" % number), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if handle is not None:
                        self.slot = (number, handle)
                        self.queue_log("slot%d pid=%d sb-run %s %s" % (number, os.getpid(), self.id,
                                                                       self.state["project"]))
                        self.save(waiting_for=None)  # Leave the queue before handing off the polling lock.
                        return
                if not told:
                    self.save(waiting_for=self.holders())
                    told = True
                time.sleep(QUEUE_STEP + random.random() if turn is not None else .5)
        finally:
            if turn is not None:
                os.close(turn)

    def free_slot(self, code):
        if self.slot is not None:
            number, handle = self.slot
            self.slot = None
            self.queue_log("slot%d pid=%d done rc=%s" % (number, os.getpid(), code))
            os.close(handle)

    # Containers

    def layers(self):
        """The options of one overlay mount: its upper layer is new and only this container writes to it."""
        with self.guard:
            self.serial += 1
            own = os.path.join(self.dir, "layers", str(self.serial))
        os.makedirs(os.path.join(own, "upper"))
        os.makedirs(os.path.join(own, "work"))
        return own

    def identity_docker(self, *args, timeout):
        command = ["docker", *args]
        with self.guard:
            if self.stopping:
                raise Refused("stopped")
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, universal_newlines=True)
            self.identity_processes.add(process)
        try:
            with process:
                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                except BaseException:
                    process.kill()
                    raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            with self.guard:
                self.identity_processes.remove(process)

    def container_identity(self, title, image, own, remaining):
        """Read the image's passwd from a container that is never started."""
        uid, gid = os.getuid(), os.getgid()
        probe = title + "-identity"
        passwd = os.path.join(own, "passwd")
        try:
            created = self.identity_docker(
                "create", "--name", probe, "--label", "sb-run.id=" + self.id,
                "--user", "%d:%d" % (uid, gid), "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--entrypoint", "", image, "/unused",
                timeout=remaining())
            if created.returncode:
                raise Refused("Docker could not prepare the image: " + created.stderr.strip()[-500:])
            copied = self.identity_docker("cp", "-L", probe + ":/etc/passwd", passwd, timeout=remaining())
            if copied.returncode and "could not find the file /etc/passwd" not in copied.stderr.lower():
                raise Refused("Docker could not read the image's /etc/passwd: " + copied.stderr.strip()[-500:])
        finally:
            try:
                docker("rm", "--volumes", probe, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass  # The run's label-based cleanup still owns the probe.
        return ["--mount", "type=bind,src=%s,dst=/etc/passwd,readonly" % passwd] \
            if add_passwd_entry(passwd, uid, gid) else []

    def container(self, name, step, image, argv, folder, own, lower, seconds, extra=()):
        """Run one container to its end; returns (exit code, note)."""
        title = "sb-run-%s-%s" % (self.id, os.path.basename(own))
        mount = ('type=volume,dst=/work,volume-driver=local,volume-opt=type=overlay,volume-opt=device=overlay,'
                 '"volume-opt=o=lowerdir=%s,upperdir=%s,workdir=%s"'
                 % (":".join(lower), os.path.join(own, "upper"), os.path.join(own, "work")))
        limits = self.request["limits"]
        os.makedirs(os.path.join(self.dir, "logs"), exist_ok=True)
        began, ended = time.time(), {}
        deadline = time.monotonic() + seconds
        self.save(step, status="running", started=began)

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(image, seconds)
            return left

        timed_out = "stopped after %d s (--timeout)" % seconds
        home = os.path.join(own, "home")
        os.mkdir(home, 0o700)
        try:
            identity = self.container_identity(title, image, own, remaining)
            time_left = remaining()
        except subprocess.TimeoutExpired:
            return (143, "stopped") if self.stopping else (124, timed_out)
        except (Refused, OSError) as error:
            return (143, "stopped") if self.stopping else (125, str(error))
        command = ["docker", "run", "--rm", "--init", "--name", title, "--label", "sb-run.id=" + self.id,
                   "--user", "%d:%d" % (os.getuid(), os.getgid()), "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges",
                   "--cpus", str(min(float(limits["cpus"]), os.cpu_count() or 1)),
                   "--memory", limits["memory"], "--memory-swap", limits["memory"], "--pids-limit", "4096",
                   "--shm-size", "1g",
                   "--cpu-shares", "256", "--oom-score-adj", "500", "--log-driver", "none", "--mount", mount,
                   "--mount", "type=bind,src=%s,dst=%s" % (home, CONTAINER_HOME),
                   "--workdir", os.path.join("/work", folder), "--env", "HOME=" + CONTAINER_HOME,
                   "--env", "NO_COLOR=1", *identity, *extra, "--entrypoint", "", image, *argv]
        with self.guard:
            if self.stopping:
                return 143, "stopped"
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            self.containers[title] = process

        def expire():
            ended["note"] = timed_out
            self.kill(title, process)
        timer = threading.Timer(time_left, expire)
        timer.daemon = True
        timer.start()
        try:
            self.copy_log(process.stdout, os.path.join(self.dir, "logs", name + ".log"), step)
            code = process.wait()
            if code < 0:  # The docker command was killed, not its container.
                self.kill(title, process)
                code = 128 - code
        except BaseException:  # A full disk, for one: nobody would read the output or the time any more.
            self.kill(title, process)
            raise
        finally:
            timer.cancel()
            with self.guard:
                self.containers.pop(title, None)
        if self.stopping:
            return 143, "stopped"
        if ended:
            return 124, ended["note"]
        if code == 137:
            return code, "killed from outside; the memory limit is %s" % limits["memory"]
        return code, "docker could not start it" if code == 125 else None

    def copy_log(self, source, path, step):
        """All of the output up to a limit, then only its newest part."""
        size, tail = 0, b""
        with open(path, "wb") as log:
            while True:
                chunk = source.read1(1 << 16)
                if not chunk:
                    break
                if not size:
                    self.save(step, first_output=time.time())
                size += len(chunk)
                room = max(0, LOG_HEAD - log.tell())
                log.write(chunk[:room])
                log.flush()
                tail = (tail + chunk[room:])[-LOG_TAIL:]
            if size > LOG_HEAD:
                cut = size - LOG_HEAD - len(tail)
                if cut:
                    log.write(b"\n[sb run: %d bytes left out here]\n" % cut)
                    self.save(step, log_cut=True)
                log.write(tail)

    def kill(self, title, process):
        for args in (("kill", title), ("rm", "--force", title)):
            try:
                docker(*args, timeout=30)
                process.wait(5)
                return
            except (OSError, subprocess.TimeoutExpired):
                continue
        process.kill()  # It was still fetching the image or creating the container. The end of the run looks again.

    def stop(self):
        with self.guard:
            self.stopping, found = True, list(self.containers.items())
            probes = tuple(self.identity_processes)
        # A create can still be pulling an image with no container to remove.
        # Cancel and reap these clients before the label sweep in finish().
        for process in probes:
            process.kill()
        for title, process in found:
            threading.Thread(target=self.kill, args=(title, process), daemon=True).start()
        for process in probes:
            process.wait()

    def side_by_side(self, tasks, parallel):
        waiting, failed = list(tasks), []

        def work():
            while True:
                with self.guard:
                    if self.stopping or not waiting:
                        return
                    task = waiting.pop(0)
                try:
                    task()
                except Exception as error:  # noqa: BLE001 - raised again below, in the main thread
                    failed.append(error)
        threads = [threading.Thread(target=work, daemon=True) for _ in range(min(parallel, len(waiting)))]
        self.workers += threads
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(1)
        if failed:
            raise failed[0]

    # Installed packages

    def package_sets(self):
        """(tree, folder, kind, image, key) of every lock file whose packages this run can use."""
        images = [step["image"].split("/")[-1] for step in self.request["steps"]]
        php = all(image.startswith(("php", "composer")) for image in images)
        node = all(image.startswith("node") for image in images)
        node_image = next((step["image"] for step in self.request["steps"]
                           if step["image"].split("/")[-1].startswith("node:")), NODE_IMAGE)
        for tree in self.request["trees"]:
            asked = set(tree["install"])
            known = os.path.join(tree_dir(tree), "packages")
            folders = asked | {meta["folder"] for meta in (
                read_json(os.path.join(known, name, "about.json"), {"folder": "."})
                for name in (os.listdir(known) if os.path.isdir(known) else ()))} | {"."}
            for folder in sorted(folders):
                source = os.path.join(self.dir, "src")
                base = own_path(source, os.path.join(tree["name"], folder))
                if base is None:
                    if folder in asked:
                        raise Refused("--install %s is a link; name the folder itself" % folder)
                    continue
                for kind, image, wanted in (("composer", COMPOSER_IMAGE, not node), ("npm", node_image, not php)):
                    if not wanted or os.path.isdir(os.path.join(base, MADE[kind])):
                        continue
                    if not is_file(os.path.join(base, LOCKS[kind])):
                        if folder in asked and is_file(os.path.join(base, MANIFESTS[kind])):
                            place = os.path.normpath(os.path.join(tree["name"], folder))
                            raise Refused("--install needs %s/%s or %s/%s/ in the sent files. "
                                          "Check that Git does not ignore the lock file."
                                          % (place, LOCKS[kind], place, MADE[kind]))
                        continue
                    key = digest(json.dumps([kind, image, tree["name"], folder, tree["patches"],
                                             package_identity(source, base, kind)]))[:32]
                    yield tree, folder, kind, image, key, folder in asked

    def packages(self):
        """The layers with installed packages; installs what is asked for and not there yet."""
        layers, missing = [], []
        # Shared by all runs that use these packages; clean_up removes none while one holds it.
        self.used += [lock(os.path.join(ROOT, "locks", key + "-packages"), fcntl.LOCK_SH)
                      for key in sorted(tree["key"] for tree in self.request["trees"])]
        for tree, folder, kind, image, key, asked in self.package_sets():
            layer = os.path.join(tree_dir(tree), "packages", key)
            if asked and not os.path.isdir(layer):
                missing.append((tree, folder, kind, image, key, layer))
            elif os.path.isdir(layer):
                layers.append(layer)
            else:
                self.save(hints=self.state.get("hints", []) + [
                    "%s/%s is not installed on the remote; add --install if the command needs it"
                    % (os.path.normpath(os.path.join(tree["name"], folder)), MADE[kind])])
        if missing:
            self.save(status="installing")
            self.used.append(lock(os.path.join(ROOT, "locks", "cache"), fcntl.LOCK_SH))
            turns = [lock(os.path.join(ROOT, "locks", key + "-install"), fcntl.LOCK_EX)
                     for key in sorted({item[0]["key"] for item in missing})]
            results = []
            self.side_by_side([lambda item=item: results.append(self.install(*item)) for item in missing], 2)
            for handle in turns:
                os.close(handle)
            if self.stopping:
                raise Stopped()
            if not all(results):
                raise Refused("the packages could not be installed; the steps did not run")
            layers += [item[5] for item in missing]
        for layer in layers:
            os.utime(layer)
        return [os.path.join(layer, "files") for layer in layers]

    def install(self, tree, folder, kind, image, _key, layer):
        if os.path.isdir(layer):  # Another run of this folder installed it while this one waited.
            return True
        place = os.path.normpath(os.path.join(tree["name"], folder))
        name = ("install-%s-%s" % (kind, place)).replace("/", "-")
        step = {"name": name, "image": image, "status": "waiting", "install": True}
        with self.guard:
            self.state["steps"].append(step)
        own = self.layers()
        upper = os.path.join(own, "upper")
        extra = ["--volume", "%s:/cache" % self.cache(kind)]
        if kind == "composer":
            extra += ["--env", "COMPOSER_HOME=/tmp/composer", "--env", "COMPOSER_CACHE_DIR=/cache"]
            left_out = without_private(os.path.join(self.dir, "src", place), os.path.join(upper, place))
            if left_out:
                self.note("composer left out %s: private, and sb run has no key for it" % ", ".join(left_out))
            argv = ["composer", "install", "--prefer-dist", "--no-interaction", "--no-progress", "--no-scripts",
                    "--ignore-platform-reqs"]
        else:
            extra += ["--env", "npm_config_cache=/cache"]
            argv = ["npm", "ci", "--no-audit", "--no-fund"]
        code, note = self.container(name, step, image, argv, place, own, [os.path.join(self.dir, "src")],
                                    INSTALL_SECONDS, extra)
        self.save(step, status="done", exit_code=code, seconds=round(time.time() - step["started"], 1),
                  **({"note": note} if note else {}))
        if code:
            return False
        new = layer + ".new"
        wipe(new)
        os.makedirs(os.path.join(new, "files"))
        made = own_path(upper, place)  # The packages' own scripts ran there, and may have left links.
        for parent, folders, _names in os.walk(made) if made else ():
            if MADE[kind] in folders:
                source = os.path.join(parent, MADE[kind])
                target = os.path.join(new, "files", os.path.relpath(source, upper))
                if not os.path.islink(source):
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.rename(source, target)
                folders.remove(MADE[kind])
        write_json(os.path.join(new, "about.json"), {"folder": folder, "kind": kind})
        if self.stopping:  # The end of the run may have removed a part of it.
            return False
        os.rename(new, layer)
        return True

    def cache(self, kind):
        path = os.path.join(ROOT, "cache", kind)
        os.makedirs(path, exist_ok=True)
        os.utime(path)
        return path

    # The whole run

    def step(self, number, layers):
        step, asked = self.state["steps"][number], self.request["steps"][number]
        own = self.layers()
        argv = asked["argv"] if "argv" in asked else ["sh", "-c", SHELL, "sh", asked["shell"]]
        code, note = self.container(asked["name"], step, asked["image"], argv, self.request["trees"][0]["name"],
                                    own, [os.path.join(self.dir, "src")] + layers, self.request["timeout"])
        problems = []
        for path in self.request["get"]:
            problems += self.collect(os.path.join(own, "upper"), path, asked["name"])
        note = "; ".join(([note] if note else []) + problems)
        self.save(step, status="done", exit_code=code, seconds=round(time.time() - step["started"], 1),
                  **({"note": note} if note else {}))

    def collect(self, upper, path, step_name):
        """Hard-link what the step made or changed below ``path`` into ``get/``; links are not followed."""
        project = self.request["trees"][0]["name"]
        inside = os.path.normpath(os.path.join(project, path))
        shown = os.path.relpath(inside, project) if inside == project or inside.startswith(project + "/") else inside
        target = os.path.join(self.dir, "get", *([step_name] if len(self.request["steps"]) > 1 else []))
        place = own_path(upper, inside)
        if place is None or not os.path.lexists(place):
            return []
        found, total, skipped, clash = [], 0, 0, 0
        for parent, folders, names in os.walk(place) if os.path.isdir(place) else [
                (os.path.dirname(place), [], [os.path.basename(place)])]:
            for name in names:
                source = os.path.join(parent, name)
                info = os.lstat(source)
                if not stat.S_ISREG(info.st_mode):
                    skipped += 0 if stat.S_ISCHR(info.st_mode) else 1  # A character device marks a deleted file.
                    continue
                total += info.st_size
                found.append(source)
        if found:
            self.got.add(path)
        if total > FILES_BYTES:
            return ["--get %s: more than 500 MB, not copied" % path]
        for source in found:
            copy = os.path.normpath(os.path.join(target, shown, os.path.relpath(source, place)))
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            if not os.path.lexists(copy):
                os.link(source, copy)
            elif not os.path.samefile(source, copy):
                clash += 1
        return (["--get %s: %d links left out" % (path, skipped)] if skipped else []) + (
            ["--get %s: %d files left out, another --get has files with the same names" % (path, clash)]
            if clash else [])

    def work(self):
        result, code, message = "finished", 125, None
        try:
            self.save(status="queued", created=time.time(), pid=os.getpid())
            self.take_slot()
            layers = self.packages()
            self.save(status="running")
            count = len(self.request["steps"])
            self.side_by_side([lambda number=number: self.step(number, layers) for number in range(count)],
                              self.request["limits"]["parallel"])
            code = worst(self.state["steps"])
            for path in self.request["get"]:
                if path not in self.got:
                    self.note("--get %s: nothing was made or changed there" % path)
        except Stopped:
            self.stop()
            result, code = "stopped", 143
        except Refused as error:
            result, message = "refused", str(error)
        except Exception as error:  # noqa: BLE001 - the waiting client must get an answer
            result, code = "error", 125
            message = "sb run failed on the remote: %s: %s" % (type(error).__name__, error)
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            self.finish(result, code, message)

    def finish(self, result, code, message):
        """The slot is free only after the containers are gone and their files are removed."""
        if self.serial and not containers_gone(self.id, tries=5):  # Without a layer no container was started.
            try:
                self.save(status="ending")
            except OSError:
                pass
            containers_gone(self.id)
        for worker in self.workers:  # After a stop they may still copy logs and files.
            worker.join(120)
        end = dict(status="done", result=result, exit_code=code, ended=time.time(), waiting_for=None,
                   notes=self.state["notes"] + ([message] if message else []))
        try:
            self.save(**end)
            saved = True
        except OSError:
            saved = False
        try:
            remove_work(self.dir, self.id, [step["image"] for step in self.request["steps"]])
            if self.serial:
                containers_gone(self.id)
        finally:
            self.free_slot(code)
        if not saved:  # The disk was full, and has room now.
            self.save(**end)


def worst(steps):
    """The exit code of the run: 0 only when every step has a recorded 0."""
    codes = [step.get("exit_code") for step in steps]
    known = [code for code in codes if type(code) is int and 0 <= code <= 255]
    return max(known + ([] if known and len(known) == len(codes) else [125]))


LOCKS = {"composer": "composer.lock", "npm": "package-lock.json"}
MANIFESTS = {"composer": "composer.json", "npm": "package.json"}
MADE = {"composer": "vendor", "npm": "node_modules"}


def read_own(path):
    """A JSON file of the sent folder; a link could lead anywhere on this host."""
    return read_json(path, {}) if is_file(path) else {}


def package_identity(source, base, kind):
    """What the installed packages depend on; an edit elsewhere in the package file installs nothing."""
    with open(os.path.join(base, LOCKS[kind]), "rb") as stream:
        parts = [hashlib.sha256(stream.read()).hexdigest()]
    about = read_own(os.path.join(base, MANIFESTS[kind]))
    if kind == "npm":
        parts += [about.get(name) for name in ("dependencies", "devDependencies", "optionalDependencies",
                                               "peerDependencies", "overrides", "workspaces")]
        parts += [(about.get("scripts") or {}).get(name)
                  for name in ("preinstall", "install", "postinstall", "prepare")]
        return parts
    parts += [about.get(name) for name in ("require", "require-dev", "autoload", "autoload-dev", "config")]
    for section in ("autoload", "autoload-dev"):  # Composer writes the names of these classes into vendor/.
        for place in (about.get(section) or {}).get("classmap") or ():
            place = own_path(source, os.path.relpath(os.path.join(base, place), source))
            found = [place] if place and is_file(place) else [
                os.path.join(parent, name) for parent, _folders, names in os.walk(place or "")
                for name in names if name.endswith((".php", ".inc"))]
            for path in sorted(filter(is_file, found)):
                with open(path, "rb") as stream:
                    parts.append([os.path.relpath(path, base), hashlib.sha256(stream.read()).hexdigest()])
    return parts


def without_private(source, target):
    """Put composer files without the packages that need an SSH key into the install layer; their names."""
    lock_file = read_own(os.path.join(source, "composer.lock"))
    about = read_own(os.path.join(source, "composer.json"))
    private = {package["name"]: package["source"]["url"]
               for part in ("packages", "packages-dev") for package in lock_file.get(part) or ()
               if re.match(r"git@|ssh://", (package.get("source") or {}).get("url") or "")}
    if not private:
        return []
    for part in ("packages", "packages-dev"):
        lock_file[part] = [package for package in lock_file.get(part) or () if package["name"] not in private]
    for part in (lock_file.get("stability-flags"), about.get("require"), about.get("require-dev")):
        for name in private if isinstance(part, dict) else ():
            part.pop(name, None)
    repositories = about.get("repositories") or []
    if isinstance(repositories, dict):
        about["repositories"] = {name: item for name, item in repositories.items()
                                 if not (isinstance(item, dict) and item.get("url") in private.values())}
    else:
        about["repositories"] = [item for item in repositories if item.get("url") not in private.values()]
    os.makedirs(target, exist_ok=True)
    write_json(os.path.join(target, "composer.lock"), lock_file)
    write_json(os.path.join(target, "composer.json"), about)
    return sorted(private)


def remove_work(run, run_id, images):
    """Remove the files of an ended run; its state, logs and requested files stay."""
    layers = os.path.join(run, "layers")
    wipe(os.path.join(run, "src"))
    wipe(layers)
    # Overlay leaves folders of root in its work folder. Only root in a container can remove them.
    for image in dict.fromkeys(images):
        if not os.path.isdir(layers) or os.path.islink(layers):
            return
        try:
            docker("run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL",
                   "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--security-opt", "no-new-privileges",
                   "--read-only", "--label", "sb-run.id=" + run_id, "--log-driver", "none",
                   "--volume", layers + ":/layers", "--entrypoint", "sh", image, "-c", "rm -rf /layers/*", timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            pass
        wipe(layers)


def clean_up(own_id):
    """Remove folders of this tool that nobody used for three days, and what a killed run left."""
    turn = lock(os.path.join(ROOT, "locks", "clean-up"), fcntl.LOCK_EX | fcntl.LOCK_NB)
    if turn is None:  # Another run is doing it.
        return
    try:
        _clean_up(own_id)
    finally:
        os.close(turn)


def _clean_up(own_id):
    now, busy = time.time(), False
    parent = os.path.join(ROOT, "runs")
    for name in os.listdir(parent):
        run = os.path.join(parent, name)
        if name == own_id or not RUN_ID.fullmatch(name) or os.path.islink(run) \
                or not os.path.isfile(os.path.join(run, MARKER)) or alive(run):
            continue
        age = now - os.stat(run).st_mtime
        wipe(os.path.join(run, "incoming"))
        left = [part for part in ("layers", "src") if os.path.isdir(os.path.join(run, part))]
        if not left and age <= KEEP_SECONDS:
            continue
        # A process that was killed leaves its containers running; without its record nobody would find them.
        if not containers_gone(name, tries=5):
            busy = True
            continue
        if left and (age > 600 or os.path.isfile(os.path.join(run, "state.json"))):
            request = read_json(os.path.join(run, "request.json"), {})
            remove_work(run, name, [step["image"] for step in request.get("steps", ())] or [NODE_IMAGE])
            if not containers_gone(name, tries=5):
                busy = True
                continue
        if age > KEEP_SECONDS:
            wipe(run)
    if busy:  # A container that is still there may use the packages.
        return
    parent = os.path.join(ROOT, "trees")
    for name in os.listdir(parent):
        tree = os.path.join(parent, name)
        marker = os.path.join(tree, MARKER)
        if not re.fullmatch(r"[0-9a-f]{32}", name) or os.path.islink(tree) or not os.path.isfile(marker):
            continue
        handle = lock(os.path.join(ROOT, "locks", name), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if handle is None:
            continue
        unused = lock(os.path.join(ROOT, "locks", name + "-packages"), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if unused is None:
                continue
            if now - os.stat(marker).st_mtime > KEEP_SECONDS:
                wipe(tree)
                continue
            known = os.path.join(tree, "packages")
            for key in os.listdir(known) if os.path.isdir(known) else ():
                if key.endswith(".new") or now - os.stat(os.path.join(known, key)).st_mtime > KEEP_SECONDS:
                    wipe(os.path.join(known, key))
        finally:
            for held in (handle, unused):
                if held is not None:
                    os.close(held)
    unused = lock(os.path.join(ROOT, "locks", "cache"), fcntl.LOCK_EX | fcntl.LOCK_NB)
    if unused is not None:
        for name in os.listdir(os.path.join(ROOT, "cache")):
            path = os.path.join(ROOT, "cache", name)
            if now - os.stat(path).st_mtime > KEEP_SECONDS:
                wipe(path)
        os.close(unused)


def supervise(run_id, lease):
    run = Run(run_id)

    def terminate(_signal, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Stopped()
    os.set_inheritable(lease, False)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def tidy():
        try:
            clean_up(run_id)
        except (OSError, subprocess.SubprocessError) as error:
            print("clean-up: %s" % error, flush=True)
    tidying = threading.Thread(target=tidy, daemon=True)
    tidying.start()
    run.work()
    tidying.join(300)


def main():
    if sys.argv[1:2] == ["supervise"]:
        supervise(sys.argv[2], int(sys.argv[3]))
        return
    size = int(sys.stdin.buffer.readline())
    request = json.loads(gzip.decompress(read_exact(sys.stdin.buffer, size)))
    # SSH can hang up after the complete upload but before the supervisor is launched.
    if request["op"] == "start":
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    emit("hello")
    try:
        {"start": start, "wait": watch, "log": show_log, "stop": stop, "list": show_list}[request["op"]](request)
    except (Refused, EOFError) as error:
        emit("refused", message=str(error))
    except BrokenPipeError:
        os._exit(0)  # The client is gone; the run goes on.


if __name__ == "__main__":
    main()
