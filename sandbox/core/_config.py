from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
import types as _types
from contextlib import contextmanager
import io
import threading
from contextlib import redirect_stdout, redirect_stderr


def ensure_pyyaml() -> None:
    """Ensure PyYAML is importable.

    PEP 668 ("externally-managed-environment") prevents pip --user installs
    against system/homebrew Pythons, so we keep the CLI's deps in its own
    venv at .cli-venv/ and re-exec ourselves through it on first run.
    """
    try:
        import yaml  # noqa: F401
        return
    except ImportError:
        pass

    if bootstrap_cli_dependencies():
        import yaml  # noqa: F401
        return
    # A foreign caller (unittest discovery, an embedded interpreter, another
    # tool importing this package) cannot be replaced by an argv replay it
    # never expressed.
    if not _is_cli_process():
        die("PyYAML is required but unavailable outside the Sandbox CLI venv; "
            "run commands through ./sb (or .cli-venv/bin/python), or install "
            "pyyaml into the current interpreter.")


def _is_cli_process() -> bool:
    """Return true only for a process actually executing the ``sb`` entry.

    ``sys.argv`` alone is insufficient: embedded callers and tests commonly
    present CLI-shaped arguments while their real ``__main__`` remains a test
    runner or host application. Re-executing those processes would replace the
    caller and lose its result stream.
    """
    main_module = sys.modules.get("__main__")
    main_file = getattr(main_module, "__file__", "")
    try:
        return (Path(sys.argv[0] or "").resolve() == ENTRY.resolve()
                and Path(main_file or "").resolve() == ENTRY.resolve())
    except OSError:
        return False


# Set-up output goes here as a file descriptor: a --json caller's stdout is one answer.
_STDERR = 2
_RESTARTED = "SANDBOX_CLI_VENV_RESTART"


def bootstrap_cli_dependencies() -> bool:
    """Converge and enter the CLI venv only for the real ``sb`` process.

    Callers use this lazily when a required import is unavailable. Keeping the
    bootstrap off the unconditional startup path lets dependency-free commands
    keep working when an OS Python already provides their imports.
    """
    if not _is_cli_process():
        return False
    cli_py = CLI_VENV / "bin" / "python"
    # Fast path: a converged venv needs no lock, so a normal call never opens
    # (or creates) .cli-venv.lock at all.
    if not _cli_venv_ready(cli_py):
        with _cli_venv_lock(cli_py):
            # Decide under the lock: a concurrent first call may have created the
            # venv, or be halfway through creating it, since this process looked.
            if not cli_py.exists():
                _create_cli_venv()
            _ensure_cli_requirements(cli_py)
            if not cli_py.exists():
                die("CLI venv interpreter is missing after bootstrap; remove .cli-venv/ and retry")
    # The lock descriptor is closed before exec, so the replayed process and
    # any waiting invocation never wait on this one.
    if Path(sys.prefix).resolve() != CLI_VENV.resolve():
        os.execv(str(cli_py), [str(cli_py), str(ENTRY), *sys.argv[1:]])
    return True


def can_restart_in_cli_venv() -> bool:
    """Whether this is an ``sb`` process on another Python, which has not restarted yet.

    A damaged venv can start the same Python again. The process keeps its number across
    the restart, so its own mark ends that; a child process has another number.
    """
    return (_is_cli_process() and Path(sys.prefix).resolve() != CLI_VENV.resolve()
            and os.environ.get(_RESTARTED) != str(os.getpid()))


def restart_in_cli_venv() -> None:
    """Run the same command again in the CLI venv. It must not have changed anything yet."""
    os.environ[_RESTARTED] = str(os.getpid())
    sys.stdout.flush()
    bootstrap_cli_dependencies()
    die("the CLI venv could not be entered; remove .cli-venv/ and retry")


def _requirements_digest() -> str | None:
    try:
        return hashlib.sha256((ROOT / "requirements-cli.txt").read_bytes()).hexdigest()
    except OSError:
        return None


def _cli_venv_ready(cli_py: Path) -> bool:
    """True when the venv interpreter exists and its stamp matches the manifest."""
    try:
        if not cli_py.exists():
            return False
        installed = (CLI_VENV / ".requirements-cli.sha256").read_text(encoding="ascii").strip()
    except OSError:
        return False
    digest = _requirements_digest()
    return digest is not None and installed == digest


@contextmanager
def _cli_venv_lock(cli_py: Path | None = None):
    """Hold the exclusive bootstrap lock for ``.cli-venv``.

    Concurrent first ``sb`` calls otherwise race: one removes a venv another
    is still creating, ``venv`` fails on an existing path, or two ``pip``
    runs write the same site-packages. The lock is a sibling file so that
    recreating the venv directory never replaces the locked inode.

    A lock file left root-owned by an earlier ``sudo ./sb`` cannot be opened
    for writing; flock works on a read-only descriptor, so that is the
    fallback. When even that fails, a venv that is already converged needs no
    lock and the call proceeds.
    """
    import fcntl
    lock_path = CLI_VENV.with_name(CLI_VENV.name + ".lock")
    flags = os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | flags, 0o644)
    except PermissionError:
        try:
            fd = os.open(lock_path, os.O_RDONLY | flags)
        except OSError:
            fd = None
    except OSError:
        fd = None
    if fd is None:
        if cli_py is not None and _cli_venv_ready(cli_py):
            yield
            return
        die("CLI venv bootstrap lock could not be opened; check that the "
            f"checkout directory and {lock_path.name} are writable by this user "
            "(an earlier sudo ./sb may have left it root-owned) and retry")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # stderr: a --json caller's stdout must stay one envelope.
            print("• Another sb is preparing .cli-venv/; waiting…", file=sys.stderr)
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _create_cli_venv() -> None:
    if CLI_VENV.is_symlink() or (CLI_VENV.exists() and not CLI_VENV.is_dir()):
        die("CLI venv path exists but is not a directory; remove it and retry")
    if CLI_VENV.is_dir():
        print("• Incomplete CLI venv found; recreating .cli-venv/…", file=sys.stderr)
        shutil.rmtree(CLI_VENV)
    print("• Creating CLI venv at .cli-venv/ (one-time)…", file=sys.stderr)
    try:
        subprocess.check_call([sys.executable, "-m", "venv", str(CLI_VENV)], stdout=_STDERR)
    except (OSError, subprocess.CalledProcessError):
        # ``venv`` can fail after creating an interpreter and pyvenv.cfg. Do
        # not leave that partial directory available to a later invocation.
        if CLI_VENV.is_dir() and not CLI_VENV.is_symlink():
            shutil.rmtree(CLI_VENV)
        die("CLI venv could not be created; install the operating system's "
            "python3-venv package and retry")


def _ensure_cli_requirements(cli_py: Path) -> None:
    requirements = ROOT / "requirements-cli.txt"
    stamp = CLI_VENV / ".requirements-cli.sha256"
    try:
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        installed_digest = stamp.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        installed_digest = ""
        try:
            digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        except OSError:
            die("CLI dependency manifest is unavailable")
    except OSError:
        die("CLI dependency manifest or revision marker is unavailable")
    if installed_digest == digest:
        return

    pip_check = subprocess.run(
        [str(cli_py), "-m", "pip", "--version"], capture_output=True, text=True,
    )
    if pip_check.returncode != 0:
        try:
            subprocess.check_call([str(cli_py), "-m", "ensurepip", "--upgrade"], stdout=_STDERR)
        except (OSError, subprocess.CalledProcessError):
            die("CLI dependencies could not be bootstrapped; install the operating "
                "system's python3-venv package and retry")
    try:
        subprocess.check_call([
            str(cli_py), "-m", "pip", "install", "--quiet",
            "--disable-pip-version-check", "-r", str(requirements),
        ], stdout=_STDERR)
    except (OSError, subprocess.CalledProcessError):
        die("CLI dependencies could not be installed from requirements-cli.txt")
    temporary = stamp.with_name(f"{stamp.name}.{os.getpid()}.tmp")
    temporary.write_text(digest + "\n", encoding="ascii")
    os.replace(temporary, stamp)


def expand(value, vars_: dict) -> object:
    """Recursively expand ${var} references using vars_."""
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: str(vars_.get(m.group(1), m.group(0))), value)
    if isinstance(value, list):
        return [expand(v, vars_) for v in value]
    if isinstance(value, dict):
        return {k: expand(v, vars_) for k, v in value.items()}
    return value


class ConfigParseError(ValueError):
    """A safe, source-free parse diagnostic for Sandbox YAML configuration."""

    code = "config_parse_error"

    def __init__(self, path: Path, line: int | None, column: int | None,
                 backup_path: Path | None = None):
        self.path = Path(path)
        self.line = line
        self.column = column
        self.backup_path = Path(backup_path) if backup_path else None
        message = f"{self.path} contains invalid YAML"
        if line is not None:
            message += f" at line {line}"
            if column is not None:
                message += f", column {column}"
        if self.backup_path is not None:
            message += f"; inspect the last-good backup at {self.backup_path}"
        super().__init__(message)

    def to_payload(self) -> dict:
        error = {"code": self.code, "message": str(self), "file": str(self.path)}
        if self.line is not None:
            error["line"] = self.line
        if self.column is not None:
            error["column"] = self.column
        if self.backup_path is not None:
            error["backup"] = str(self.backup_path)
        return {"schema_version": 1, "ok": False, "error": error}


class ConfigWriteError(RuntimeError):
    """A safe diagnostic for a refused or failed local-config replacement."""

    code = "config_write_error"

    def to_payload(self) -> dict:
        return {"schema_version": 1, "ok": False,
                "error": {"code": self.code, "message": str(self)}}


class _LocalYamlDocument(dict):
    """Mutable local config plus the exact mapping this edit started from."""

    def __init__(self, value, *, baseline=None):
        super().__init__(value)
        self._baseline = copy.deepcopy(dict(value) if baseline is None else baseline)

    def __deepcopy__(self, memo):
        copied = type(self)(
            copy.deepcopy(dict(self), memo),
            baseline=copy.deepcopy(self._baseline, memo),
        )
        memo[id(self)] = copied
        return copied


_MISSING_LOCAL_VALUE = object()


def _same_local_value(left, right) -> bool:
    if left is _MISSING_LOCAL_VALUE or right is _MISSING_LOCAL_VALUE:
        return left is right
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        return (left.keys() == right.keys()
                and all(_same_local_value(left[key], right[key]) for key in left))
    if isinstance(left, (list, tuple)):
        return (len(left) == len(right)
                and all(_same_local_value(a, b) for a, b in zip(left, right)))
    return left == right


def _merge_local_yaml_edits(base: Mapping, desired: Mapping,
                            current: Mapping) -> dict:
    """Merge independent stale read-modify-writes; refuse same-key conflicts."""
    merged = copy.deepcopy(dict(current))
    keys = dict.fromkeys((*base.keys(), *desired.keys()))
    for key in keys:
        before = base.get(key, _MISSING_LOCAL_VALUE)
        wanted = desired.get(key, _MISSING_LOCAL_VALUE)
        latest = current.get(key, _MISSING_LOCAL_VALUE)
        if _same_local_value(wanted, before):
            continue
        if (_same_local_value(latest, before)
                or _same_local_value(latest, wanted)):
            if wanted is _MISSING_LOCAL_VALUE:
                merged.pop(key, None)
            else:
                merged[key] = copy.deepcopy(wanted)
            continue
        if (wanted is not _MISSING_LOCAL_VALUE
                and latest is not _MISSING_LOCAL_VALUE
                and isinstance(wanted, Mapping)
                and isinstance(latest, Mapping)
                and (before is _MISSING_LOCAL_VALUE or isinstance(before, Mapping))):
            merged[key] = _merge_local_yaml_edits(
                {} if before is _MISSING_LOCAL_VALUE else before,
                wanted, latest,
            )
            continue
        raise ConfigWriteError(
            "Local Sandbox config changed concurrently; reload it and retry safely"
        )
    return merged


def _set_owner_only(descriptor: int, path: Path) -> None:
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        else:
            os.chmod(path, 0o600)
    except OSError as exc:
        raise ConfigWriteError(
            f"Could not secure local config file {path}: {exc.strerror or 'I/O error'}"
        ) from None


def _parse_yaml_mapping(text: str, path: Path,
                        backup_path: Path | None = None) -> dict:
    import yaml
    from sandbox.yaml_text import safe_load
    try:
        value = safe_load(text)
    except yaml.YAMLError as exc:
        mark = (getattr(exc, "problem_mark", None)
                or getattr(exc, "context_mark", None))
        raise ConfigParseError(
            path,
            mark.line + 1 if mark is not None else None,
            mark.column + 1 if mark is not None else None,
            backup_path,
        ) from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigParseError(path, None, None, backup_path)
    return value


def _load_yaml_mapping(path: Path, *, backup_path: Path | None = None) -> dict:
    ensure_pyyaml()
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return _parse_yaml_mapping(text, path, backup_path)


_LOCAL_CONFIG_THREAD_LOCK = threading.RLock()


@contextmanager
def _local_config_write_lock():
    """Serialize local YAML replacements across threads and Sandbox processes."""
    path = Path(CONFIG_LOCAL)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigWriteError(
            f"Could not access local config directory {path.parent}: {exc.strerror or 'I/O error'}"
        ) from None
    lock_path = path.with_name(path.name + ".lock")
    if lock_path.is_symlink():
        raise ConfigWriteError(f"Refusing symlinked config lock: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    with _LOCAL_CONFIG_THREAD_LOCK:
        try:
            descriptor = os.open(str(lock_path), flags, 0o600)
        except OSError as exc:
            raise ConfigWriteError(
                f"Could not open local config lock {lock_path}: {exc.strerror or 'I/O error'}"
            ) from None
        locked = False
        try:
            _set_owner_only(descriptor, lock_path)
            if os.name == "nt":
                import msvcrt
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                locked = True
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _atomic_replace_owner_only(path: Path, content: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent),
    )
    temporary_path = Path(temporary)
    open_descriptor = descriptor
    try:
        _set_owner_only(descriptor, temporary_path)
        with os.fdopen(descriptor, "wb") as stream:
            open_descriptor = None
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        try:
            directory_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        except OSError:
            pass
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise ConfigWriteError(
            f"Could not safely replace {path}: {exc.strerror or 'I/O error'}"
        ) from None
    finally:
        if open_descriptor is not None:
            os.close(open_descriptor)
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


def _local_config_backup_path() -> Path:
    path = Path(CONFIG_LOCAL)
    return path.with_name(path.name + ".bak")


def load_config() -> dict:
    ensure_pyyaml()
    if not CONFIG.exists():
        die(f"missing {CONFIG} — run from the sandbox/ directory")
    cfg = _load_yaml_mapping(Path(CONFIG))
    if CONFIG_LOCAL.exists():
        local = _load_yaml_mapping(
            Path(CONFIG_LOCAL), backup_path=_local_config_backup_path(),
        )
        cfg = deep_merge(cfg, local)
    vars_ = cfg.get("defaults", {}) or {}
    return expand(cfg, vars_)


def deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _plugins_home(cfg: dict) -> Path:
    """Resolve `defaults.plugins_home` to an absolute path, creating it."""
    defaults = cfg.get("defaults", {}) or {}
    raw = defaults.get("plugins_home", "") or "./plugins"
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _venv_paths_match(venv: Path) -> bool:
    """True if the venv's recorded home/prefix still points inside `venv` — i.e.
    it has not been moved. A relocated venv has a stale absolute path baked into
    pyvenv.cfg and must be recreated, not reused."""
    cfg = venv / "pyvenv.cfg"
    if not cfg.exists():
        return False
    try:
        text = cfg.read_text()
    except OSError:
        return False
    target = str(venv.resolve())
    # pyvenv.cfg's `home` and `executable` values identify the *base
    # interpreter*, not the venv directory.  In particular, a valid Python
    # 3.14 venv normally has an `executable = /opt/homebrew/.../python3.14`
    # line which can never contain `target`.  Treating that line as a path
    # attestation made every `visit` invocation delete and rebuild a healthy
    # venv after a workspace relocation.
    vpy = venv / "bin" / "python"
    if not vpy.exists():
        return False
    for line in text.splitlines():
        low = line.strip().lower()
        if not low.startswith("command") or "=" not in line:
            continue
        # Newer Python versions record the command used to create the venv.
        # When it includes an absolute destination, that is useful relocation
        # evidence; when it is absent (older Python), the working interpreter
        # above is the only portable signal and we keep the venv.
        try:
            tokens = shlex.split(line.split("=", 1)[1].strip())
        except ValueError:
            continue
        try:
            venv_at = tokens.index("venv")
        except ValueError:
            continue
        destination = next(
            (item for item in reversed(tokens[venv_at + 1:])
             if not item.startswith("-")),
            None,
        )
        if not destination or not Path(destination).is_absolute():
            continue
        try:
            if Path(destination).resolve() != Path(target).resolve():
                return False
        except OSError:
            return False
    return True


def _install_chromium(py: Path) -> None:
    # Progress goes to the process's stderr: `sb visit` keeps stdout for its JSON
    # report. Fd 2 works even when sys.stderr was replaced by an object with no fd.
    try:
        subprocess.check_call([str(py), "-m", "playwright", "install", "chromium"], stdout=2)
    except (OSError, subprocess.CalledProcessError):
        die("could not install headless Chromium; check the network and retry")


def ensure_tools_venv() -> Path:
    """Build the headless-browser venv on first use and return its python path.

    Lives under runtime/.venv-tools/ so it sits next to other auto-managed
    state and is wiped by `./sb clean`. Chromium lands in Playwright's shared
    cache outside the venv, so it can disappear while the venv stays intact.
    """
    py = TOOLS_VENV / "bin" / "python"
    req = TOOLS_DIR / "visit" / "requirements.txt"
    stamp = TOOLS_VENV / ".installed"

    # A venv bakes its absolute path into bin/python (shebangs) and pyvenv.cfg.
    # If it was moved (e.g. relocating the base, spec 009), those point at the
    # old location and `python` is broken — recreate rather than move (FR-009).
    cfg = TOOLS_VENV / "pyvenv.cfg"
    if TOOLS_VENV.exists() and not _venv_paths_match(TOOLS_VENV):
        info("Tools venv path changed (base moved); recreating runtime/.venv-tools/…")
        shutil.rmtree(TOOLS_VENV, ignore_errors=True)

    if py.exists() and stamp.exists() and stamp.read_text().strip() == req.read_text().strip():
        # The stamp proves the packages, not the browser. This install is a
        # no-op when Chromium is present and repairs a cleared cache when not.
        _install_chromium(py)
        return py

    if not py.exists():
        info("Creating tools venv at runtime/.venv-tools/ (one-time)…")
        TOOLS_VENV.parent.mkdir(parents=True, exist_ok=True)
        _make_venv(find_modern_python(), TOOLS_VENV)

    # `ensurepip` is allowed to expose only versioned entry points (`pip3`,
    # `pip3.14`) on some Homebrew Python builds.  Calling the module through
    # the venv interpreter works with all of those layouts and avoids a
    # false FileNotFoundError for the unversioned `bin/pip` shim.
    pip = [str(py), "-m", "pip"]
    pip_check = subprocess.run(
        [*pip, "--version"], capture_output=True, text=True,
    )
    if pip_check.returncode != 0:
        subprocess.check_call([str(py), "-m", "ensurepip", "--upgrade"])
    info("Installing Playwright (one-time)…")
    subprocess.check_call([*pip, "install", "--quiet",
                           "--disable-pip-version-check", "-r", str(req)])
    info("Downloading headless Chromium (one-time, ~150 MB)…")
    # Pin to chromium only — we don't need firefox/webkit and don't want
    # to wait for 3x the download on first run.
    _install_chromium(py)
    stamp.write_text(req.read_text())
    ok("Tools venv ready.")
    return py


def find_modern_python() -> str:
    """Pick a Python >= 3.10 that can actually build a working venv. We've seen
    a Homebrew python3.13 with a broken pyexpat (libexpat symbol mismatch) that
    passes a version check but fails ensurepip — so each candidate is validated
    by importing the stdlib modules venv/ensurepip need, not just its version.
    Prefers the highest usable version; includes python3/3.14 in the list."""
    candidates = [
        "python3.14", "python3.13", "python3.12", "python3.11", "python3.10",
        "python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
    ]
    fallback = None
    for c in candidates:
        if not shutil.which(c) and not Path(c).exists():
            continue
        try:
            v = subprocess.check_output(
                [c, "-c", "import sys;print(sys.version_info[:2])"], text=True
            ).strip()
            if eval(v) < (3, 10):
                continue
            fallback = fallback or c
            # Validate the interpreter is actually usable for a venv: the
            # modules ensurepip pulls in (pyexpat via xml, ssl, ensurepip) must
            # import cleanly. A broken pyexpat here is what fails `-m venv`.
            chk = subprocess.run(
                [c, "-c", "import ensurepip, ssl, pyexpat, xml.parsers.expat"],
                capture_output=True, text=True)
            if chk.returncode == 0:
                return c
        except Exception:
            continue
    # No fully-validated interpreter — return the best version-only match (the
    # venv builder has its own --without-pip + get-pip fallback) or python3.
    return fallback or "python3"


def _make_venv(py: str, path: Path) -> None:
    """Create a venv robustly. Some interpreters (e.g. Homebrew python3.13) fail
    `python -m venv` at the internal ensurepip step. Fall back to building the
    venv WITHOUT pip, then bootstrap pip via ensurepip → get-pip."""
    r = subprocess.run([py, "-m", "venv", str(path)],
                       capture_output=True, text=True)
    vpy = path / "bin" / "python"
    if r.returncode == 0 and vpy.exists():
        return
    # Fallback: pip-less venv + bootstrap pip.
    info("venv+pip failed; retrying without pip, then bootstrapping pip…")
    shutil.rmtree(path, ignore_errors=True)
    run([py, "-m", "venv", "--without-pip", str(path)])
    # 1) try ensurepip inside the venv
    if subprocess.run([str(vpy), "-m", "ensurepip", "--upgrade"],
                      capture_output=True, text=True).returncode == 0:
        return
    # 2) last resort: get-pip.py
    import urllib.request, tempfile
    info("ensurepip unavailable; fetching get-pip.py…")
    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as f:
        urllib.request.urlretrieve("https://bootstrap.pypa.io/get-pip.py", f.name)
        gp = f.name
    run([str(vpy), gp])
    Path(gp).unlink(missing_ok=True)


def _local_yaml() -> dict:
    value = _load_yaml_mapping(
        Path(CONFIG_LOCAL), backup_path=_local_config_backup_path(),
    )
    return _LocalYamlDocument(value)


def _write_local_yaml(local: dict) -> None:
    ensure_pyyaml()
    import yaml
    if not isinstance(local, dict):
        raise ConfigWriteError("Local Sandbox config must be a YAML mapping")
    desired = copy.deepcopy(dict(local))
    config_path = Path(CONFIG_LOCAL)
    backup_path = _local_config_backup_path()
    with _local_config_write_lock():
        if config_path.is_symlink():
            raise ConfigWriteError(f"Refusing symlinked local config: {config_path}")
        if backup_path.is_symlink() or (backup_path.exists() and not backup_path.is_file()):
            raise ConfigWriteError(f"Refusing unsafe local config backup path: {backup_path}")
        try:
            existing = None
            current = {}
            if config_path.exists():
                existing = config_path.read_bytes()
                try:
                    current = _parse_yaml_mapping(
                        existing.decode("utf-8"), config_path, backup_path,
                    )
                except UnicodeDecodeError:
                    raise ConfigWriteError(
                        f"Refusing to replace unreadable local config: {config_path}"
                    ) from None
            baseline = (local._baseline if isinstance(local, _LocalYamlDocument)
                        else current)
            merged = _merge_local_yaml_edits(baseline, desired, current)

            output = io.StringIO()
            try:
                yaml.safe_dump(merged, output, default_flow_style=False,
                               sort_keys=False)
                serialized = output.getvalue()
                parsed = _parse_yaml_mapping(
                    serialized, config_path, backup_path,
                )
            except ConfigParseError:
                raise
            except Exception:
                # PyYAML errors can include a repr of an unsupported value.
                # Keep that detail out of terminal output because this file
                # contains secrets.
                raise ConfigWriteError(
                    "Could not serialize local Sandbox config"
                ) from None
            if parsed != merged:
                raise ConfigWriteError(
                    "Serialized local Sandbox config did not validate"
                )

            if not _same_local_value(current, merged):
                if existing is not None:
                    _atomic_replace_owner_only(backup_path, existing)
                _atomic_replace_owner_only(config_path, serialized.encode("utf-8"))
            if isinstance(local, _LocalYamlDocument):
                local._baseline = copy.deepcopy(merged)
        except OSError as exc:
            raise ConfigWriteError(
                f"Could not safely read local Sandbox config: {exc.strerror or 'I/O error'}"
            ) from None


def _write_env_local(values: dict) -> None:
    """Write/merge KEY=VAL pairs into .env.local. Existing keys are replaced;
    others preserved. Empty values are skipped."""
    existing: dict[str, str] = {}
    if SECRETS_ENV.exists():
        for ln in SECRETS_ENV.read_text().splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                existing[k.strip()] = v
    for k, v in values.items():
        if v:
            existing[k] = v
    lines = ["# Personal secrets for the sandbox — gitignored, never commit.",
             "# Source from your shell or let skills read directly.", ""]
    for k, v in existing.items():
        lines.append(f"{k}={v}")
    SECRETS_ENV.write_text("\n".join(lines) + "\n")
    try:
        SECRETS_ENV.chmod(0o600)
    except OSError:
        pass


def _refresh_env_local() -> None:
    """Mirror current sandbox.local.yml secrets into .env.local."""
    local = _local_yaml()
    fb = local.get("fluentboards", {}) or {}
    _write_env_local({
        "GITHUB_ORG": (local.get("defaults", {}) or {}).get("github_org", ""),
        "FLUENTBOARDS_URL": fb.get("url", ""),
        "FLUENTBOARDS_EMAIL": fb.get("email", ""),
        "FLUENTBOARDS_APP_PASSWORD": fb.get("app_password", ""),
    })
