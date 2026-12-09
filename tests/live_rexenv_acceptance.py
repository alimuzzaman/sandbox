"""Live acceptance suite for Sandbox's own RexEnv instance (slice 6).

docs/research/rexenv-runtime.md section 8, slice 6. It runs only on a Linux
host where the slice 0 installer brought up ``sandbox-rexenv`` (user, netns,
service, slice, helper), as a durable job with a finite timeout:

    SANDBOX_LIVE_REXENV=1 python3 -m unittest tests.live_rexenv_acceptance

Without ``SANDBOX_LIVE_REXENV=1`` every test skips, so Mac and CI runs report
no failures. The suite drives the public ``./sb`` surface for WordPress work
and reads host state (systemd, cgroups, loopback HTTP) read-only. It creates
disposable projects named ``sb-acc-*`` under a scratch root and deletes their
instances afterwards.

Optional settings:
- ``SANDBOX_LIVE_REXENV_ROOT``: scratch root for the disposable projects
  (default ``$HOME/sandbox-live-rexenv``; it must be inside the helper's
  allowed roots);
- ``SANDBOX_REXENV_DATA_ROOT``: the instance data root
  (default ``/var/lib/sandbox-rexenv``);
- ``SANDBOX_LIVE_REXENV_NO_DOCKER=1``: the job runs under
  ``InaccessiblePaths=/usr/bin/docker /run/docker.sock``; the no-Docker check
  then asserts the denial, and the cross-runtime migration skips;
- ``SANDBOX_LIVE_COTENANT_SLICE``: the systemd slice of another tenant on the
  host; its state and memory events must not change during the suite;
- ``SANDBOX_LIVE_COTENANT_DB_PORT``: a database port on the host loopback that
  must stay unreachable from the instance's namespace;
- ``SANDBOX_LIVE_COTENANT_URL``: one of that tenant's site URLs whose status
  must not change.

Each co-tenant check skips when its setting is unset.
"""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import time
import unittest
from urllib.parse import urlsplit

from tests.subprocess_support import run_test_process

LIVE = os.environ.get("SANDBOX_LIVE_REXENV") == "1"
LIVE_REASON = "requires installed sandbox-rexenv instance on Linux (Slice 0)"
NO_DOCKER = os.environ.get("SANDBOX_LIVE_REXENV_NO_DOCKER") == "1"

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SB = REPOSITORY_ROOT / "sb"
DATA_ROOT = os.environ.get("SANDBOX_REXENV_DATA_ROOT") or "/var/lib/sandbox-rexenv"
SCRATCH_ROOT = Path(os.environ.get("SANDBOX_LIVE_REXENV_ROOT")
                    or Path.home() / "sandbox-live-rexenv")
HELPER = "/usr/local/libexec/sandbox-rexenv-helper"
FORWARD_PORT = 28088
SLICE = "sandbox-rexenv.slice"
NETNS = "sandbox-rexenv"
MEMORY_MAX = 4 * 1024 ** 3
MEMORY_HIGH = 3 * 1024 ** 3
COTENANT_SLICE = os.environ.get("SANDBOX_LIVE_COTENANT_SLICE") or None
_DB_PORT = os.environ.get("SANDBOX_LIVE_COTENANT_DB_PORT") or ""
COTENANT_DB_PORT = int(_DB_PORT) if _DB_PORT.isdigit() and 0 < int(_DB_PORT) < 65536 else None
COTENANT_URL = os.environ.get("SANDBOX_LIVE_COTENANT_URL") or None
SITES = ("sb-acc-a", "sb-acc-b")
DOCKER_PATHS = ("/usr/bin/docker", "/run/docker.sock")
REXENV_CONFIG = {"plugins": {}, "wordpressRuntime": {"mode": "owned-native", "adapter": "rexenv"}}
COMPOSE_CONFIG = {"plugins": {}, "wordpressRuntime": {"mode": "compose"}}
CREATE_TIMEOUT = 1200
COMMAND_TIMEOUT = 300
MAX_DETAIL = 2000


def _child_env() -> dict[str, str]:
    """Explicit settings only; never a copy of the parent environment."""
    env = {"SANDBOX_AUTO_UPDATE": "0", "NO_COLOR": "1"}
    home = os.environ.get("SANDBOX_HOME")
    if home:
        env["SANDBOX_HOME"] = home
    return env


def _detail(result: subprocess.CompletedProcess) -> str:
    text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return text[-MAX_DETAIL:]


def run(argv, *, cwd=None, timeout: float = COMMAND_TIMEOUT) -> subprocess.CompletedProcess:
    return run_test_process([str(item) for item in argv], env=_child_env(), timeout=timeout,
                            cwd=cwd, capture_output=True, text=True, check=False)


def sb(project: Path, *argv, timeout: float = COMMAND_TIMEOUT) -> subprocess.CompletedProcess:
    return run([SB, *argv], cwd=project, timeout=timeout)


def sb_ok(test: unittest.TestCase | None, project: Path, *argv,
          timeout: float = COMMAND_TIMEOUT) -> str:
    result = sb(project, *argv, timeout=timeout)
    message = f"./sb {' '.join(map(str, argv))} in {project.name} exited {result.returncode}: {_detail(result)}"
    if test is not None:
        test.assertEqual(result.returncode, 0, message)
    elif result.returncode != 0:
        raise AssertionError(message)
    return (result.stdout or "").strip()


def wp(test, project: Path, *argv, timeout: float = COMMAND_TIMEOUT) -> str:
    return sb_ok(test, project, "wp", "--project-dir", project, *argv, timeout=timeout)


def systemctl_show(unit: str, *properties: str) -> dict[str, str]:
    result = run(["systemctl", "show", unit, *(f"--property={item}" for item in properties)],
                 timeout=30)
    values = {}
    for line in (result.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value
    return values


def http_status(host: str, *, port: int = FORWARD_PORT, path: str = "/") -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", path, headers={"Host": host, "User-Agent": "sandbox-live-rexenv"})
        return connection.getresponse().status
    finally:
        connection.close()


def write_project(name: str, config: dict, run_root: Path) -> Path:
    project = run_root / name
    project.mkdir(parents=True)
    (project / "sandbox.config.json").write_text(json.dumps(config, indent=2) + "\n")
    return project


def instance_names(project: Path) -> list[str]:
    result = sb(project, "instance", "list", "--project-dir", project, "--json", timeout=60)
    try:
        rows = json.loads((result.stdout or "").strip().splitlines()[-1]).get("instances") or []
    except (ValueError, IndexError, AttributeError):
        return []
    return [row["name"] for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)]


def delete_instances(project: Path) -> list[str]:
    failures = []
    for name in instance_names(project):
        result = sb(project, "instance", "delete", name, "--yes", timeout=COMMAND_TIMEOUT)
        if result.returncode != 0:
            failures.append(f"{name}: {_detail(result)[-300:]}")
    return failures


def rex_client():
    from sandbox.runtimes.rexenv.client import RexClient

    def runner(argv, **kwargs):
        timeout = kwargs.pop("timeout", COMMAND_TIMEOUT)
        return run_test_process(argv, env=_child_env(), timeout=timeout, **kwargs)
    return RexClient(helper=HELPER, runner=runner)


def memory_events(slice_name: str) -> dict[str, int] | None:
    path = Path("/sys/fs/cgroup") / slice_name / "memory.events"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    events = {}
    for line in lines:
        key, _, value = line.partition(" ")
        if value.strip().isdigit():
            events[key] = int(value)
    return events


def _require_host() -> None:
    if platform.system() != "Linux":
        raise unittest.SkipTest("the RexEnv instance runs on Linux only")
    if not os.path.exists(HELPER):
        raise AssertionError(f"{HELPER} is missing: run the slice 0 installer first")
    state = systemctl_show(SLICE, "LoadState").get("LoadState")
    if state != "loaded":
        raise AssertionError(f"{SLICE} is not loaded (LoadState={state!r})")


_COTENANT_BASELINE: dict = {}


def setUpModule():  # noqa: N802 - unittest hook
    if not LIVE:
        return
    _require_host()
    if COTENANT_SLICE:
        _COTENANT_BASELINE["slice"] = systemctl_show(COTENANT_SLICE, "LoadState", "ActiveState",
                                                     "MemoryHigh", "MemoryMax")
        _COTENANT_BASELINE["events"] = memory_events(COTENANT_SLICE)
    if COTENANT_URL:
        _COTENANT_BASELINE["site"] = _url_status(COTENANT_URL)


def _url_status(url: str) -> int | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    factory = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = factory(parts.hostname, parts.port, timeout=15)
    try:
        connection.request("GET", parts.path or "/", headers={"User-Agent": "sandbox-live-rexenv"})
        return connection.getresponse().status
    except OSError:
        return None
    finally:
        connection.close()


@unittest.skipUnless(LIVE, LIVE_REASON)
class TwoSiteIsolationTest(unittest.TestCase):
    """Two concurrent RexEnv sites; every command on one leaves the other intact."""

    run_root: Path
    projects: dict

    @classmethod
    def setUpClass(cls):
        cls.run_root = SCRATCH_ROOT / ("run-" + time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3))
        cls.projects = {name: write_project(name, REXENV_CONFIG, cls.run_root) for name in SITES}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(SITES)) as pool:
            futures = {name: pool.submit(sb, project, "up", "--json", timeout=CREATE_TIMEOUT)
                       for name, project in cls.projects.items()}
            results = {name: future.result() for name, future in futures.items()}
        failed = {name: _detail(result) for name, result in results.items() if result.returncode != 0}
        if failed:
            try:
                cls.tearDownClass()
            finally:
                raise AssertionError(f"concurrent create failed: {failed}")
        cls.homes = {name: wp(None, project, "option", "get", "home")
                     for name, project in cls.projects.items()}

    @classmethod
    def tearDownClass(cls):
        failures = []
        for project in getattr(cls, "projects", {}).values():
            failures += delete_instances(project)
        shutil.rmtree(cls.run_root, ignore_errors=True)
        if failures:
            raise AssertionError(f"instance cleanup failed: {failures}")

    def project(self, name: str) -> Path:
        return self.projects[name]

    def host_of(self, name: str) -> str:
        host = urlsplit(self.homes[name]).hostname
        self.assertTrue(host, f"{name} has no canonical host: {self.homes[name]!r}")
        return host

    def test_01_both_sites_run_with_distinct_canonical_urls(self):
        for name in SITES:
            sb_ok(self, self.project(name), "status", "--project-dir", self.project(name), "--json")
        self.assertNotEqual(self.homes[SITES[0]], self.homes[SITES[1]])
        for name in SITES:
            self.assertLess(http_status(self.host_of(name)), 500, name)

    def test_02_wp_state_is_per_site(self):
        for name in SITES:
            wp(self, self.project(name), "option", "update", "sb_acc_marker", name)
        for name in SITES:
            self.assertEqual(wp(self, self.project(name), "option", "get", "sb_acc_marker"), name)

    def test_03_exec_runs_php_for_each_site(self):
        for name in SITES:
            out = sb_ok(self, self.project(name), "exec", "--", "php", "-r", "echo PHP_VERSION;")
            self.assertRegex(out.splitlines()[-1] if out else "", r"^[78]\.[0-9]+\.[0-9]+")

    def test_04_snapshot_restore_touches_one_site(self):
        a, b = (self.project(name) for name in SITES)
        wp(self, a, "option", "update", "sb_acc_marker", SITES[0])
        wp(self, b, "option", "update", "sb_acc_marker", SITES[1])
        sb_ok(self, a, "snapshot", "sb-acc-snap", "--force")
        wp(self, a, "option", "update", "sb_acc_marker", "changed")
        sb_ok(self, a, "restore", "sb-acc-snap", "--yes")
        self.assertEqual(wp(self, a, "option", "get", "sb_acc_marker"), SITES[0])
        self.assertEqual(wp(self, b, "option", "get", "sb_acc_marker"), SITES[1])

    def test_05_stop_and_start_one_site_leaves_the_other_serving(self):
        a = self.project(SITES[0])
        sb_ok(self, a, "down")
        try:
            self.assertLess(http_status(self.host_of(SITES[1])), 500)
        finally:
            sb_ok(self, a, "up", "--json", timeout=CREATE_TIMEOUT)
        self.assertLess(http_status(self.host_of(SITES[0])), 500)

    def test_06_unknown_host_gets_421(self):
        host = "sb-acc-unknown-" + secrets.token_hex(4) + ".invalid"
        self.assertEqual(http_status(host), 421)

    def test_07_database_is_the_instance_own(self):
        for name in SITES:
            datadir = wp(self, self.project(name), "db", "query", "SELECT @@datadir",
                         "--skip-column-names").splitlines()[-1].strip()
            self.assertTrue(datadir.startswith(DATA_ROOT.rstrip("/") + "/"),
                            f"{name} reached a database outside {DATA_ROOT}: {datadir!r}")

    def test_08_delete_one_site_leaves_the_other(self):
        a, b = (self.project(name) for name in SITES)
        self.assertEqual(delete_instances(a), [])
        self.assertEqual(instance_names(a), [])
        self.assertEqual(wp(self, b, "option", "get", "sb_acc_marker"), SITES[1])
        self.assertLess(http_status(self.host_of(SITES[1])), 500)


@unittest.skipUnless(LIVE, LIVE_REASON)
class RunUnitTimeoutTest(unittest.TestCase):
    def test_timed_out_run_leaves_no_transient_unit(self):
        client = rex_client()
        key = "sb-acc-timeout-" + secrets.token_hex(4)
        started = time.monotonic()
        result = client.run(key, ["sleep", "120"], cwd=DATA_ROOT, timeout=3)
        self.assertNotEqual(result.returncode, 0, "RuntimeMaxSec did not stop the run")
        self.assertLess(time.monotonic() - started, 60)
        deadline = time.monotonic() + 30
        while True:
            listed = run(["systemctl", "list-units", "--all", "--plain", "--no-legend",
                          f"{result.unit}.service"], timeout=30)
            if not (listed.stdout or "").strip() or time.monotonic() > deadline:
                break
            time.sleep(1)
        self.assertEqual((listed.stdout or "").strip(), "", f"{result.unit} lingers")
        state = run(["systemctl", "is-active", f"{result.unit}.service"], timeout=30)
        self.assertNotEqual((state.stdout or "").strip(), "active")


@unittest.skipUnless(LIVE, LIVE_REASON)
class SliceLimitsTest(unittest.TestCase):
    def test_memory_max_and_high_are_set_and_hold(self):
        values = systemctl_show(SLICE, "MemoryMax", "MemoryHigh", "ActiveState")
        self.assertEqual(values.get("MemoryMax"), str(MEMORY_MAX))
        self.assertEqual(values.get("MemoryHigh"), str(MEMORY_HIGH))
        cgroup = Path("/sys/fs/cgroup") / SLICE
        self.assertEqual((cgroup / "memory.max").read_text().strip(), str(MEMORY_MAX))
        peak = cgroup / "memory.peak"
        current = int((cgroup / "memory.current").read_text())
        self.assertLessEqual(current, MEMORY_MAX)
        if peak.exists():
            self.assertLessEqual(int(peak.read_text()), MEMORY_MAX)


_NAMESPACE_PROBE = r"""
import json, socket
gateway = None
with open("/proc/net/route") as handle:
    for line in handle.readlines()[1:]:
        fields = line.split()
        if len(fields) > 2 and fields[1] == "00000000":
            gateway = socket.inet_ntoa(bytes.fromhex(fields[2])[::-1])
            break
result = {"gateway": gateway, "reached": []}
for host in [h for h in (gateway,) if h]:
    try:
        with socket.create_connection((host, %d), timeout=3):
            result["reached"].append(host)
    except OSError:
        pass
print(json.dumps(result))
"""


@unittest.skipUnless(LIVE, LIVE_REASON)
class ZCotenantUnaffectedTest(unittest.TestCase):
    """Runs last (unittest orders classes by name): the co-tenant before and after the suite."""

    def test_cotenant_database_port_unreachable_from_the_namespace(self):
        if not COTENANT_DB_PORT:
            self.skipTest("set SANDBOX_LIVE_COTENANT_DB_PORT to probe a co-tenant database port")
        client = rex_client()
        result = client.run("sb-acc-cotenant-" + secrets.token_hex(4),
                            ["python3", "-c", _NAMESPACE_PROBE % COTENANT_DB_PORT],
                            cwd=DATA_ROOT, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-MAX_DETAIL:])
        probe = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(probe["reached"], [],
                         f"the host loopback's {COTENANT_DB_PORT} is reachable from {NETNS}: {probe}")

    def test_cotenant_slice_unchanged(self):
        if not COTENANT_SLICE:
            self.skipTest("set SANDBOX_LIVE_COTENANT_SLICE to compare a co-tenant slice")
        before = _COTENANT_BASELINE.get("slice") or {}
        if before.get("LoadState") != "loaded":
            self.skipTest(f"{COTENANT_SLICE} is not loaded on this host")
        after = systemctl_show(COTENANT_SLICE, "LoadState", "ActiveState", "MemoryHigh", "MemoryMax")
        self.assertEqual(after, before)
        events_before, events_after = _COTENANT_BASELINE.get("events"), memory_events(COTENANT_SLICE)
        if events_before is not None and events_after is not None:
            for key in ("oom_kill", "oom", "max"):
                self.assertEqual(events_after.get(key, 0), events_before.get(key, 0),
                                 f"{COTENANT_SLICE} memory.events {key} changed during the suite")

    def test_cotenant_site_status_unchanged(self):
        if "site" not in _COTENANT_BASELINE:
            self.skipTest("set SANDBOX_LIVE_COTENANT_URL to compare one co-tenant site")
        self.assertEqual(_url_status(COTENANT_URL), _COTENANT_BASELINE["site"])


@unittest.skipUnless(LIVE, LIVE_REASON)
class NoDockerTest(unittest.TestCase):
    def test_docker_is_denied_to_this_job(self):
        if not NO_DOCKER:
            self.skipTest("run the job under InaccessiblePaths=/usr/bin/docker /run/docker.sock "
                          "with SANDBOX_LIVE_REXENV_NO_DOCKER=1")
        for path in DOCKER_PATHS:
            self.assertFalse(os.access(path, os.R_OK) or os.access(path, os.X_OK),
                             f"{path} is reachable from this job")
        found = shutil.which("docker")
        self.assertTrue(found is None or not os.access(found, os.X_OK),
                        f"docker is executable at {found}")


@unittest.skipUnless(LIVE, LIVE_REASON)
class CrossRuntimeMigrationTest(unittest.TestCase):
    """Section 4: export from a Docker instance, import into a RexEnv one."""

    def setUp(self):
        if NO_DOCKER:
            self.skipTest("Docker is denied to this job; run the migration in a separate job")
        if shutil.which("docker") is None or not os.access("/run/docker.sock", os.W_OK):
            self.skipTest("Docker is not available to this job")
        self.run_root = SCRATCH_ROOT / ("mig-" + time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3))
        self.source = write_project("sb-acc-mig-docker", COMPOSE_CONFIG, self.run_root)
        self.target = write_project("sb-acc-mig-rex", REXENV_CONFIG, self.run_root)

    def tearDown(self):
        failures = delete_instances(self.source) + delete_instances(self.target)
        shutil.rmtree(self.run_root, ignore_errors=True)
        self.assertEqual(failures, [])

    def test_docker_site_moves_to_rexenv_under_a_new_project(self):
        marker = "sb-acc-mig-" + secrets.token_hex(4)
        sb_ok(self, self.source, "up", "--json", timeout=CREATE_TIMEOUT)
        sb_ok(self, self.target, "up", "--json", timeout=CREATE_TIMEOUT)
        wp(self, self.source, "option", "update", "sb_acc_migration", marker)
        post_id = wp(self, self.source, "post", "create", "--post_status=publish",
                     f"--post_title={marker}", "--porcelain").splitlines()[-1].strip()
        old_home = wp(self, self.source, "option", "get", "home")
        new_home = wp(self, self.target, "option", "get", "home")
        dump = wp(self, self.source, "db", "export", "-", timeout=CREATE_TIMEOUT)
        self.assertIn("CREATE TABLE", dump)
        export = self.target / "sb-acc-migration.sql"
        export.write_text(dump + "\n")
        try:
            wp(self, self.target, "db", "import", str(export), timeout=CREATE_TIMEOUT)
        finally:
            export.unlink(missing_ok=True)
        wp(self, self.target, "search-replace", old_home, new_home, "--all-tables", "--precise",
           timeout=CREATE_TIMEOUT)
        self.assertEqual(wp(self, self.target, "option", "get", "sb_acc_migration"), marker)
        self.assertEqual(wp(self, self.target, "post", "get", post_id, "--field=post_title"), marker)
        self.assertEqual(wp(self, self.target, "option", "get", "home"), new_home)
        self.assertEqual(delete_instances(self.source), [])
        self.assertEqual(wp(self, self.target, "option", "get", "sb_acc_migration"), marker)


if __name__ == "__main__":
    unittest.main()
