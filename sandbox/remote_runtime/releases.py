"""Side-by-side runtime releases on a remote (versioned install layout).

Every runtime revision is installed into its own directory,
``$SANDBOX_HOME/releases/<runtime-revision>/``, with its own virtual
environments, and is built and verified completely while the old service keeps
serving and no install lock is held. Activation then only flips the
``current`` symlink (a rename over it) and restarts the service, so the job
admission lock covers seconds, not a venv build.

``sb-src`` stays as a compatibility symlink to ``current``: routines, hosted
helpers and SSH submissions keep running ``sb-src/sb``. Everything below them
resolves its own path (``Path(__file__).resolve()``), so a running job keeps
the release it was admitted with even after ``current`` moves on.

``PROGRAM`` is fixed text the controller sends and the remote ``python3`` runs
directly (stdlib only, like ``pins.PROGRAM``); the installed runtime never
imports it. Actions:

``prepare HOME STAGE RECEIPT RUNTIME_REV SOURCE_REV``
    Verify the staged tree, its receipt and that its files hash to
    ``RUNTIME_REV`` (``runtime_revision.seal``), move it to ``releases/<rev>`` and
    build it there (venvs bake their absolute path, so a release is built in
    place and marked complete last). An already complete release is reused,
    with the source revision it was built from; a shipped file changed in it
    since is put back first.
``activate HOME RUNTIME_REV UNIT_PATH ORIGIN_PATH``
    Point ``current`` at the release and ``previous`` at the old target. On a
    host still in the old layout (a plain ``sb-src`` directory) this is the
    one-time conversion: the old tree becomes ``releases/<old-rev>`` and
    ``sb-src`` becomes the symlink, with no moment where ``sb-src`` is
    missing. Prints the state ``revert`` needs.
``revert HOME STATE_JSON``
    Undo one ``activate`` (failure rollback), including the conversion.
``source HOME RUNTIME_REV SOURCE_RECEIPT``
    Write the receipt naming the source the release was built from.
``record HOME RUNTIME_REV UNIT_PATH SOURCE_RECEIPT ORIGIN_PATH``
    Keep the installed unit, source receipt and owner origin record beside
    the release, so a later rollback restores exactly what it ran with.
``rollback-target HOME``
    Print the release ``previous`` points at, when it is complete.
``restore HOME RUNTIME_REV UNIT_PATH SOURCE_RECEIPT ORIGIN_PATH``
    Put a release's recorded unit, source receipt and owner origin back.
``panels HOME``
    Restart each active Sandbox panel user unit (``PANEL_UNITS``) so it
    leaves the release ``current`` pointed at when it started. An inactive or
    absent unit is skipped. A failed restart holds the releases its old
    process ran from (``.panel-hold.json``) until a later restart succeeds or
    the unit is removed. Prints one ``sandbox-panels:`` JSON line; never fails.
``gc HOME``
    Keep ``current``, ``previous``, the last ``KEEP`` activated releases and
    any release a failed panel restart holds; remove older ones that no live
    process references. A process started through ``current`` or ``sb-src``
    (its argv names the alias, not the release) is matched to the release
    that was active when it started, from the activation log
    (``.activations.json``) and marker stamps; when that cannot be told,
    every release is kept. Also remove upload
    staging directories (``.sb-src-stage-*``) older than three hours that no
    live process uses: prepare renames a stage it builds, so these are left
    by interrupted or pre-release installs.
``list HOME``
    Read-only listing.
"""
from __future__ import annotations

import json
import os
import shlex
import stat
from pathlib import Path

KEEP_RELEASES = 3

PROGRAM = r'''
import ctypes, fcntl, json, os, re, shutil, stat, subprocess, sys, time
home = os.path.abspath(sys.argv[1]); action = sys.argv[2]; argv = sys.argv[3:]
REL = os.path.join(home, "releases")
CURRENT = os.path.join(home, "current")
PREVIOUS = os.path.join(home, "previous")
LEGACY = os.path.join(home, "sb-src")
MARKER = ".release.json"
KEEP = 3
NAME = re.compile(r"[0-9a-f]{24}|legacy-[0-9]{10,12}")
STAGE = re.compile(r"\.sb-src-stage-(?:[0-9a-f]{12}-[0-9a-f]{32}|tmp\.[A-Za-z0-9]{6,})")
STAGE_AGE = 3 * 3600  # above the longest upload (remote._RUNTIME_SOURCE_UPLOAD_TIMEOUT_MAX)
PROC = "/proc"
ACTIVATIONS = ".activations.json"
ACTIVATIONS_KEPT = 64
PANEL_HOLD = ".panel-hold.json"
PANEL_UNITS = ("sandbox-web.service",)
PANEL_PREFIX = "sandbox-panels: "
SKEW = 2.0  # seconds: process start time (tick and btime rounding) against activation stamps
uid = os.geteuid()

def fail(code, message):
    sys.stderr.write("sandbox-releases: " + message + "\n")
    raise SystemExit(code)

def owner_dir(path, mode=None):
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
        fail(1, "unsafe directory " + os.path.basename(path))
    if mode is not None and stat.S_IMODE(info.st_mode) != mode:
        fail(1, "unsafe directory mode " + os.path.basename(path))

def owner_file(path, mode):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != mode:
        fail(1, "unsafe file " + os.path.basename(path))

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def put(path, text, mode=0o600):
    tmp = path + ".tmp-%d" % os.getpid()
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)

def link(path, target):
    """Point the symlink ``path`` at ``target`` atomically (rename over it)."""
    tmp = path + ".tmp-%d" % os.getpid()
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, path)

def exchange(a, b):
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2)
    else:
        result = libc.renamex_np(os.fsencode(a), os.fsencode(b), 2)
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), b)

def releases_dir():
    if not os.path.lexists(REL):
        os.mkdir(REL, 0o700)
    owner_dir(REL)
    os.chmod(REL, 0o700)
    return REL

def lock(blocking=True):
    handle = os.open(os.path.join(releases_dir(), ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(handle)
        return None
    return handle

def marker(name):
    path = os.path.join(REL, name, MARKER)
    try:
        owner_file(path, 0o600)
        with open(path) as handle:
            value = json.load(handle)
    except (OSError, ValueError, SystemExit):
        return None
    if not isinstance(value, dict) or value.get("state") != "complete" \
            or value.get("name") != name:
        return None
    return value

def target_name(path):
    """The release name a symlink in ``home`` points at, else None."""
    try:
        value = os.readlink(path)
    except OSError:
        return None
    parts = value.split("/")
    if len(parts) == 2 and parts[0] == "releases" and NAME.fullmatch(parts[1]):
        return parts[1]
    return None

def unit_revision(unit_path):
    try:
        lines = open(unit_path).read().splitlines()
    except OSError:
        return None
    prefix = "Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION="
    found = [line[len(prefix):] for line in lines if line.startswith(prefix)]
    return found[0] if len(found) == 1 and re.fullmatch(r"[0-9a-f]{24}", found[0]) else None

def run(args, cwd):
    subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)


def _heal_routine_unit():
    """Repoint an older routine unit from ``releases/<rev>/sb`` to ``sb-src/sb``.

    Units written before ``stable_sb_path`` broke with 203/EXEC once release GC
    deleted their pinned revision. Updating the ExecStart line on activation
    keeps the nightly cleanup timer healthy across upgrades.
    """
    unit = os.path.join(os.path.expanduser("~"), ".config", "systemd", "user",
                        "sandbox-cleanup-routine.service")
    try:
        info = os.lstat(unit)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            return
        text = open(unit, encoding="utf-8", errors="replace").read()
    except OSError:
        return
    pattern = re.compile(
        r"^(ExecStart=)" + re.escape(REL) + r"/[0-9a-f]{24}/sb(\s+.*)$",
        re.MULTILINE,
    )
    updated, count = pattern.subn(r"\1" + os.path.join(LEGACY, "sb") + r"\2", text)
    if not count or updated == text:
        return
    try:
        put(unit, updated, 0o644)
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15, check=False,
        )
        subprocess.run(
            ["systemctl", "--user", "reset-failed", "sandbox-cleanup-routine.service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass

def revision(tree, action, *paths):
    """Run ``tree``'s own revision program, which names what it ships."""
    result = subprocess.run(
        ["python3", "-I", os.path.join(tree, "sandbox", "services", "runtime_revision.py"),
         action, *paths],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        fail(1, "release revision is unavailable: " + result.stderr.strip()[-300:])
    return result.stdout.strip()

def prepare(stage_name, receipt, rev, source):
    if not re.fullmatch(r"\.sb-src-stage-[0-9a-f]{12}-[0-9a-f]{32}", stage_name) \
            or not re.fullmatch(r"[0-9a-f]{24}", rev) or not re.fullmatch(r"[0-9a-f]{40}", source):
        fail(2, "invalid prepare request")
    stage = os.path.join(home, stage_name); tree = os.path.join(stage, "tree")
    owner_dir(stage, 0o700); owner_dir(tree, 0o700)
    # Fresh again for gc_stages, which may hold the lock this waits on.
    os.utime(stage)
    for relative in ("sb", "scripts/provision_image_stage_helper.py"):
        info = os.lstat(os.path.join(tree, relative))
        if not stat.S_ISREG(info.st_mode):
            fail(1, "staged tree is incomplete")
    owner_file(os.path.join(stage, "receipt.json"), 0o600)
    with open(os.path.join(stage, "receipt.json")) as handle:
        if handle.read() != receipt:
            fail(1, "staged receipt does not match")
    found = revision(tree, "seal", tree)
    if found != rev:
        fail(1, "staged files are revision %s, not %s; the checkout differs from its commit "
                "(file modes, line endings or a sparse checkout)" % (found[:24], rev))
    held = lock()
    target = os.path.join(REL, rev)
    state = "reused"
    if marker(rev) is not None and revision(tree, "repair", target, tree) != rev:
        fail(1, "the installed release was changed and could not be restored")
    if marker(rev) is None:
        state = "built"
        if os.path.lexists(target):
            if target_name(CURRENT) == rev or target_name(PREVIOUS) == rev:
                fail(1, "an incomplete release is active")
            shutil.rmtree(target)
        os.rename(tree, target)
        fsync_dir(REL)
        venv = os.path.join(target, ".cli-venv")
        run(["python3", "-m", "venv", venv], target)
        run([os.path.join(venv, "bin", "python"), "-m", "pip", "install", "--quiet",
             "--disable-pip-version-check", "pyyaml"], target)
    # Content-addressed per source revision: refreshed even on reuse.
    run(["python3", os.path.join(target, "scripts", "provision_image_stage_helper.py"),
         "--sandbox-home", home, "--runtime-revision", source, "--source-root", target], target)
    if state == "built":
        run(["./sb", "mcp-install"], target)
        run([os.path.join(target, ".cli-venv", "bin", "python"), "-c",
             "from sandbox.core._config import ensure_tools_venv; ensure_tools_venv()"], target)
        for relative in ("sb", "sandbox/hermes/cron-catalog.json"):
            if not os.path.isfile(os.path.join(target, relative)):
                fail(1, "built release is incomplete")
        if revision(target, "show", target) != rev:
            fail(1, "building the release changed its files")
        put(os.path.join(target, MARKER), json.dumps({
            "schema_version": 1, "name": rev, "state": "complete", "runtime_revision": rev,
            "source_revision": source, "receipt": receipt, "built_at": int(time.time())},
            sort_keys=True))
        fsync_dir(target)
    shutil.rmtree(stage, ignore_errors=True)
    os.close(held)
    print(json.dumps({"release": rev, "state": state}, sort_keys=True), flush=True)

def activate(rev, unit_path, origin_path):
    # Exit 3: refused, or failed and fully undone; nothing to revert.
    releases_dir()
    if marker(rev) is None:
        fail(3, "release is not complete")
    state = {"release": rev, "steps": [],
             "had_current": os.path.lexists(CURRENT), "current": None,
             "had_previous": os.path.lexists(PREVIOUS), "previous": None}
    if os.path.lexists(CURRENT):
        state["current"] = os.readlink(CURRENT)
    if os.path.lexists(PREVIOUS):
        state["previous"] = os.readlink(PREVIOUS)
    legacy = os.lstat(LEGACY) if os.path.lexists(LEGACY) else None
    converting = legacy is not None and stat.S_ISDIR(legacy.st_mode)
    if converting:
        if legacy.st_uid != uid:
            fail(3, "unsafe legacy runtime")
        old = unit_revision(unit_path)
        name = old if old and old != rev and not os.path.lexists(os.path.join(REL, old)) \
            else "legacy-%d" % int(time.time())
        if os.path.lexists(os.path.join(REL, name)):
            fail(3, "legacy release name is taken")
        state.update(legacy=name, hold=os.path.join(home, ".sb-src-legacy-%d" % os.getpid()))
    elif legacy is not None and not (stat.S_ISLNK(legacy.st_mode) and os.readlink(LEGACY) == "current"):
        fail(3, "sb-src is neither the old runtime nor the compatibility link")
    steps = state["steps"]
    try:
        if converting:
            # current first, so sb-src never dangles: current -> new release,
            # then exchange a symlink with the old directory, then file the
            # directory under releases/.
            name, hold = state["legacy"], state["hold"]
            link(CURRENT, "releases/" + rev); steps.append("current")
            os.symlink("current", hold); steps.append("hold")
            exchange(hold, LEGACY); steps.append("exchanged")
            os.rename(hold, os.path.join(REL, name)); steps.append("filed")
            put(os.path.join(REL, name, MARKER), json.dumps({
                "schema_version": 1, "name": name, "state": "complete", "runtime_revision": old,
                "legacy": True, "built_at": int(time.time())}, sort_keys=True))
            for source, kept in ((unit_path, ".service-unit"),
                                 (os.path.join(home, "runtime", "source-revision.json"), ".source-revision.json"),
                                 (origin_path, ".owner-origin.json")):
                if os.path.isfile(source) and not os.path.islink(source):
                    shutil.copyfile(source, os.path.join(REL, name, kept))
                    os.chmod(os.path.join(REL, name, kept), 0o600)
            link(PREVIOUS, "releases/" + name); steps.append("previous")
        else:
            old = target_name(CURRENT)
            link(CURRENT, "releases/" + rev); steps.append("current")
            if old is not None and old != rev:
                link(PREVIOUS, "releases/" + old); steps.append("previous")
            if legacy is None:
                os.symlink("current", LEGACY); steps.append("legacy_link")
        os.utime(os.path.join(REL, rev, MARKER))
        fsync_dir(home)
        note_activation(rev)
        _heal_routine_unit()
    except Exception as exc:
        try:
            revert(state)
        except Exception:
            fail(1, "activation failed and could not be undone: %s" % exc)
        fail(3, "activation failed and was undone: %s" % exc)
    print(json.dumps(state, sort_keys=True), flush=True)

def restore_link(path, had, value):
    if had:
        link(path, value)
    elif os.path.lexists(path):
        os.unlink(path)

def revert(state):
    """Undo exactly the steps one ``activate`` recorded, newest first."""
    steps = state.get("steps") or []
    if "exchanged" in steps:
        moved = os.path.join(REL, state["legacy"]) if "filed" in steps else state["hold"]
        exchange(moved, LEGACY)
        os.unlink(moved)
        for kept in (MARKER, ".service-unit", ".source-revision.json", ".owner-origin.json"):
            try:
                os.unlink(os.path.join(LEGACY, kept))
            except FileNotFoundError:
                pass
    elif "hold" in steps and os.path.islink(state["hold"]):
        os.unlink(state["hold"])
    if "legacy_link" in steps and os.path.islink(LEGACY):
        os.unlink(LEGACY)
    if "previous" in steps:
        restore_link(PREVIOUS, state.get("had_previous"), state.get("previous"))
    if "current" in steps:
        restore_link(CURRENT, state.get("had_current"), state.get("current"))
    fsync_dir(home)
    restored = target_name(CURRENT)
    if restored is not None:
        note_activation(restored)

def copy_private(source, target):
    if os.path.isfile(source) and not os.path.islink(source):
        tmp = target + ".tmp-%d" % os.getpid()
        shutil.copyfile(source, tmp); os.chmod(tmp, 0o600); os.replace(tmp, target)
    elif os.path.lexists(target):
        os.unlink(target)

def write_source(rev, receipt_path):
    """Name the source this release was built from, which a reuse keeps."""
    source = (marker(rev) or {}).get("source_revision")
    if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}", source):
        return False
    put(receipt_path, json.dumps({"schema_version": 1, "source_revision": source},
                                 separators=(",", ":")) + "\n")
    return True

def record(rev, unit_path, receipt_path, origin_path):
    if marker(rev) is None:
        fail(1, "release is not complete")
    for source, kept in ((unit_path, ".service-unit"), (receipt_path, ".source-revision.json"),
                         (origin_path, ".owner-origin.json")):
        copy_private(source, os.path.join(REL, rev, kept))

def restore(rev, unit_path, receipt_path, origin_path):
    if marker(rev) is None or not os.path.isfile(os.path.join(REL, rev, ".service-unit")):
        fail(1, "release has no recorded service unit")
    for target, kept in ((unit_path, ".service-unit"), (receipt_path, ".source-revision.json"),
                         (origin_path, ".owner-origin.json")):
        copy_private(os.path.join(REL, rev, kept), target)
    write_source(rev, receipt_path)

def read_json(path, default):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default

def note_activation(name):
    """Append ``[time, name]`` to the bounded activation log (best effort)."""
    log = read_json(os.path.join(REL, ACTIVATIONS), [])
    log = [item for item in log if isinstance(item, list) and len(item) == 2
           and isinstance(item[0], (int, float)) and isinstance(item[1], str)] \
        if isinstance(log, list) else []
    log.append([time.time(), name])
    try:
        put(os.path.join(REL, ACTIVATIONS), json.dumps(log[-ACTIVATIONS_KEPT:]))
    except (OSError, SystemExit):
        pass

def activation_stamps():
    """``(time, name)`` for every known activation: the log, then marker mtimes."""
    stamps = set()
    for item in read_json(os.path.join(REL, ACTIVATIONS), []) or ():
        if isinstance(item, list) and len(item) == 2 and isinstance(item[0], (int, float)) \
                and isinstance(item[1], str) and NAME.fullmatch(item[1]):
            stamps.add((float(item[0]), item[1]))
    for stamp, name, ok, _rev in listing():
        if ok:
            stamps.add((stamp, name))
    return sorted(stamps)

def boot_time():
    try:
        with open(os.path.join(PROC, "stat")) as handle:
            for line in handle:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None

def started(pid, boot):
    """Wall-clock start time of ``pid``, else None."""
    if boot is None:
        return None
    try:
        with open(os.path.join(PROC, pid, "stat")) as handle:
            text = handle.read()
        ticks = float(text[text.rindex(")") + 2:].split()[19])
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None

def ran_from(start, stamps):
    """Releases active when a process started at ``start``; None when unknown."""
    if start is None:
        return None
    before = [name for stamp, name in stamps if stamp <= start + SKEW]
    if not before:
        return None
    # Within the stamp rounding window either neighbour may be the one.
    near = {name for stamp, name in stamps if abs(stamp - start) <= SKEW}
    return {before[-1]} | near

def pid_texts(pid):
    """Paths a process names: cwd, exe, argv (resolved) and mapped files."""
    texts, aliased = [], False
    aliases = tuple(os.path.abspath(path) for path in (CURRENT, LEGACY))
    for link_name in ("cwd", "exe"):
        try:
            texts.append(os.readlink(os.path.join(PROC, pid, link_name)))
        except OSError:
            pass
    try:
        with open(os.path.join(PROC, pid, "cmdline"), "rb") as handle:
            for part in handle.read().decode("utf-8", "replace").split("\0"):
                if not part.startswith("/"):
                    texts.append(part)
                    continue
                # Through current or sb-src, argv names whichever release the
                # alias pointed at when the process started, not now.
                # Resolving it now would name the new release instead.
                normal = os.path.normpath(part)
                if any(normal == alias or normal.startswith(alias + "/") for alias in aliases):
                    aliased = True
                    continue
                texts.append(os.path.realpath(part))
    except OSError:
        pass
    try:
        # Mapped files (a venv's extension modules) name the release a
        # process imports from even when its cwd and argv do not.
        with open(os.path.join(PROC, pid, "maps")) as handle:
            texts.extend(line.split(None, 5)[5].strip() for line in handle
                         if len(line.split(None, 5)) == 6)
    except OSError:
        pass
    return texts, aliased

def pid_releases(pid, prefix, alias_context=None):
    """Entries under ``prefix`` that ``pid`` runs from; ``alias_context`` is
    ``(boot, stamps, every)`` to resolve an argv that goes through an alias."""
    texts, aliased = pid_texts(pid)
    found = {text[len(prefix):].split("/", 1)[0] for text in texts if text.startswith(prefix)}
    if aliased and alias_context is not None:
        boot, stamps, every = alias_context
        names = ran_from(started(pid, boot), stamps)
        found |= every if names is None else names
    return found

def referenced(base=None):
    """Entries of ``base`` (default: releases) a live process runs from or maps."""
    prefix = os.path.realpath(base or REL) + "/"; found = set()
    if not os.path.isdir(PROC):
        return found
    context = None
    if base is None:
        stamps = activation_stamps()
        context = (boot_time(), stamps, {name for _stamp, name in stamps})
    for pid in os.listdir(PROC):
        if pid.isdigit():
            found |= pid_releases(pid, prefix, context)
    return found

def panel_holds():
    value = read_json(os.path.join(REL, PANEL_HOLD), {})
    if not isinstance(value, dict):
        return {}
    return {unit: [n for n in names if isinstance(n, str) and NAME.fullmatch(n)]
            for unit, names in value.items() if unit in PANEL_UNITS and isinstance(names, list)}

def systemctl(*args, timeout=15):
    try:
        return subprocess.run(["systemctl", "--user", *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, check=False, text=True)
    except (OSError, subprocess.SubprocessError):
        return None

def panels():
    releases_dir()
    holds = panel_holds(); report = []
    for unit in PANEL_UNITS:
        load = systemctl("show", "-p", "LoadState", "--value", unit)
        if load is None or load.returncode != 0:
            report.append({"unit": unit, "state": "unavailable"})
            continue
        if load.stdout.strip() == "not-found":
            holds.pop(unit, None)
            report.append({"unit": unit, "state": "absent"})
            continue
        active = systemctl("is-active", "--quiet", unit)
        if active is None or active.returncode != 0:
            report.append({"unit": unit, "state": "inactive"})
            continue
        before = set()
        main = systemctl("show", "-p", "MainPID", "--value", unit)
        pid = (main.stdout or "").strip() if main is not None else ""
        if pid.isdigit() and pid != "0" and os.path.isdir(PROC):
            stamps = activation_stamps()
            before = pid_releases(pid, os.path.realpath(REL) + "/",
                                  (boot_time(), stamps, {n for _s, n in stamps}))
        restart = systemctl("restart", unit, timeout=60)
        check = systemctl("is-active", "--quiet", unit) if restart is not None \
            and restart.returncode == 0 else None
        if check is not None and check.returncode == 0:
            holds.pop(unit, None)
            report.append({"unit": unit, "state": "restarted"})
            continue
        held = sorted(set(holds.get(unit, [])) | {n for n in before if NAME.fullmatch(n)})
        holds[unit] = held
        report.append({"unit": unit, "state": "restart_failed", "held": held})
    try:
        if holds:
            put(os.path.join(REL, PANEL_HOLD), json.dumps(holds, sort_keys=True))
        elif os.path.lexists(os.path.join(REL, PANEL_HOLD)):
            os.unlink(os.path.join(REL, PANEL_HOLD))
    except (OSError, SystemExit):
        pass
    print(PANEL_PREFIX + json.dumps({"panels": report}, sort_keys=True), flush=True)

TERMINAL = ("succeeded", "failed", "timed_out", "cancelled", "interrupted")

def admitted():
    """Releases named by an unfinished job's release.json (written at admission).

    A queued job has no process yet, so referenced() cannot see the release it
    must start from. With the registry unreadable, every named release is kept.
    """
    jobs = os.path.join(home, "runtime", "jobs")
    prefix = os.path.realpath(REL) + "/"
    named = {}
    try:
        entries = os.listdir(jobs)
    except OSError:
        return set()
    for job in entries:
        if not re.fullmatch(r"[0-9a-f]{32}", job):
            continue
        try:
            with open(os.path.join(jobs, job, "release.json")) as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(value, str) and value.startswith(prefix):
            named[job] = value[len(prefix):].split("/", 1)[0]
    if not named:
        return set()
    try:
        import sqlite3, urllib.parse
        db = sqlite3.connect("file:" + urllib.parse.quote(os.path.join(jobs, "registry.sqlite3"))
                             + "?mode=ro", uri=True, timeout=10)
        try:
            open_jobs = {row[0] for row in db.execute(
                "SELECT job_id FROM jobs WHERE lifecycle NOT IN (?,?,?,?,?)", TERMINAL)}
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - unreadable registry: keep them all
        return set(named.values())
    return {name for job, name in named.items() if job in open_jobs}

def listing():
    names = []
    if os.path.isdir(REL):
        for name in os.listdir(REL):
            if NAME.fullmatch(name) and not os.path.islink(os.path.join(REL, name)):
                value = marker(name)
                stamp = os.path.getmtime(os.path.join(REL, name, MARKER)) if value else 0
                names.append((stamp, name, value is not None, (value or {}).get("runtime_revision")))
    names.sort(reverse=True)
    return names

def gc():
    held = lock(blocking=False)
    if held is None:
        print(json.dumps({"removed": [], "skipped": "build_in_progress"}), flush=True)
        return
    keep = {target_name(CURRENT), target_name(PREVIOUS)}
    complete = [name for _stamp, name, ok, _rev in listing() if ok]
    keep.update(complete[:KEEP])
    for names in panel_holds().values():
        keep.update(names)
    live = referenced() | admitted()
    for name in os.listdir(REL):
        if name.startswith(".gc-"):
            # A tombstone an interrupted earlier cleanup left behind.
            shutil.rmtree(os.path.join(REL, name), ignore_errors=True)
    removed = []
    for _stamp, name, ok, _rev in listing():
        if name in keep or name in live:
            continue
        # Rename first: a job starting now never sees a half-deleted tree,
        # only a missing release (admitted_release requires the marker).
        tomb = os.path.join(REL, ".gc-" + name)
        try:
            os.rename(os.path.join(REL, name), tomb)
        except OSError:
            continue
        fsync_dir(REL)
        shutil.rmtree(tomb, ignore_errors=True)
        removed.append(name)
    stages = gc_stages()
    os.close(held)
    print(json.dumps({"removed": sorted(removed), "kept": sorted(n for n in keep if n),
                      "stages_removed": stages}), flush=True)

def gc_stages():
    """Upload staging directories left by interrupted or pre-release installs.

    A stage is renamed into releases/ by prepare, so one still here is
    leftover once it is older than STAGE_AGE (an upload in flight is
    younger) and no live process uses it.
    """
    live = referenced(home)
    removed = []
    for name in sorted(os.listdir(home)):
        if not STAGE.fullmatch(name) or name in live:
            continue
        path = os.path.join(home, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != uid
                or time.time() - info.st_mtime < STAGE_AGE):
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.lexists(path):
            removed.append(name)
    return removed

if action == "prepare":
    prepare(*argv)
elif action == "activate":
    activate(*argv)
elif action == "check":
    # The checks activate makes before its first change, alone: an install
    # runs it before it arms its rollback.
    releases_dir()
    if marker(argv[0]) is None:
        fail(3, "release is not complete")
    if os.path.lexists(LEGACY):
        info = os.lstat(LEGACY)
        if stat.S_ISDIR(info.st_mode):
            if info.st_uid != uid:
                fail(3, "unsafe legacy runtime")
        elif not (stat.S_ISLNK(info.st_mode) and os.readlink(LEGACY) == "current"):
            fail(3, "sb-src is neither the old runtime nor the compatibility link")
elif action == "revert":
    revert(json.loads(argv[0]))
elif action == "source":
    if not write_source(*argv):
        fail(1, "release has no recorded source")
elif action == "record":
    record(*argv)
elif action == "restore":
    restore(*argv)
elif action == "rollback-target":
    name = target_name(PREVIOUS)
    if name is None or marker(name) is None or name == target_name(CURRENT):
        fail(3, "no complete previous release to roll back to")
    print(name, flush=True)
elif action == "gc":
    gc()
elif action == "panels":
    panels()
elif action == "list":
    print(json.dumps({"layout": "releases" if os.path.islink(LEGACY) else
                      ("legacy" if os.path.isdir(LEGACY) else "absent"),
                      "current": target_name(CURRENT), "previous": target_name(PREVIOUS),
                      "releases": [{"name": n, "complete": ok, "runtime_revision": r}
                                   for _s, n, ok, r in listing()]},
                     sort_keys=True), flush=True)
else:
    raise SystemExit(2)
'''


FUNCTION = "sb_releases"
PANEL_PREFIX = "sandbox-panels: "
PANEL_STATES = frozenset({"restarted", "inactive", "absent", "unavailable", "restart_failed"})


def parse_panels(stdout) -> list[dict]:
    """The ``panels`` report from a command's stdout; [] when there is none."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    report: list[dict] = []
    for line in (stdout or "").splitlines():
        if not line.startswith(PANEL_PREFIX):
            continue
        try:
            value = json.loads(line[len(PANEL_PREFIX):])
        except ValueError:
            continue
        rows = value.get("panels") if isinstance(value, dict) else None
        report = []
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or not isinstance(row.get("unit"), str) \
                    or row.get("state") not in PANEL_STATES:
                continue
            item = {"unit": row["unit"][:64], "state": row["state"]}
            if row["state"] == "restart_failed":
                item["held"] = [n for n in row.get("held") or () if isinstance(n, str)][:8]
            report.append(item)
    return report


def panel_warnings(report: list[dict]) -> list[str]:
    """Operator guidance for each panel unit that did not restart."""
    return [f"{row['unit']} did not restart onto the new release; its old release is kept. "
            f"Run `systemctl --user restart {row['unit']}` on the remote."
            for row in report if row.get("state") == "restart_failed"]


def define() -> str:
    """Shell defining ``sb_releases``, so one command carries PROGRAM once."""
    return (f"{FUNCTION}() {{ python3 -c {shlex.quote(PROGRAM)} \"$HOME/sandbox\" \"$@\"; }}; ")


def call(action: str, *args: str) -> str:
    """One action through ``define()``'s function; ``$``-arguments expand remotely."""
    quoted = [f'"{arg}"' if arg.startswith("$") else shlex.quote(arg) for arg in args]
    return " ".join([FUNCTION, shlex.quote(action), *quoted])


def shell(action: str, *args: str) -> str:
    """Shell text running one ``PROGRAM`` action against ``$HOME/sandbox``.

    Arguments are quoted; one that starts with ``$`` is a shell variable
    reference and is double-quoted instead, so it expands remotely.
    """
    quoted = [f'"{arg}"' if arg.startswith("$") else shlex.quote(arg) for arg in args]
    return " ".join(["python3", "-c", shlex.quote(PROGRAM), '"$HOME/sandbox"',
                     shlex.quote(action), *quoted])


def _private_file(path: Path) -> bool:
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077)


def retained_revision(home: Path, executable: Path, marker: str, revision: str) -> bool:
    """Whether ``executable`` is the ``sb`` of a retained release ``revision``.

    Retained: a complete release under ``<home>/sandbox/releases`` that
    ``current`` has moved past, and that an install actually activated for
    this service: the unit it recorded (``.service-unit``) names ``marker``
    and the release's own ``revision``. A prepared but never activated
    release, or the current one, is not retained.
    """
    release = executable.parent
    try:
        releases = (home / "sandbox" / "releases").resolve(strict=True)
        current = (home / "sandbox" / "current").resolve(strict=True)
    except OSError:
        return False
    if executable.name != "sb" or release.parent != releases or current == release \
            or release.name != revision:
        return False
    try:
        if not (_private_file(release / MARKER_NAME) and _private_file(release / UNIT_NAME)):
            return False
        value = json.loads((release / MARKER_NAME).read_text())
        unit = (release / UNIT_NAME).read_text().splitlines()
    except (OSError, ValueError, UnicodeError):
        return False
    if (not isinstance(value, dict) or value.get("state") != "complete"
            or value.get("name") != revision or value.get("runtime_revision") != revision):
        return False
    return (f"Environment=SANDBOX_REMOTE_MCP_MARKER={marker}" in unit
            and f"Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION={revision}" in unit)


MARKER_NAME = ".release.json"
UNIT_NAME = ".service-unit"
