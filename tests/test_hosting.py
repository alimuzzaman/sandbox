"""Offline coverage for managed Compose hosting and Cloudflare intent."""
import base64
import contextlib
import json
import hashlib
import io
import os
import subprocess
import shlex
import socket
import sys
import tarfile
import tempfile
import time
import types
import unittest
import urllib.error
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.core._cloudflare as cloudflare  # noqa: E402
import sandbox.core._hosting as hosting  # noqa: E402
import sandbox.core._remote as remote  # noqa: E402
import sandbox.core._secrets as personal_secrets  # noqa: E402
import sandbox.commands.preview as preview  # noqa: E402
import sandbox.commands.hosting as hosting_cmd  # noqa: E402
from tests.subprocess_support import run_test_process  # noqa: E402


class _HostingOwnerFixture:
    """Real local source/job/journal owners, with only external effects replaced.

    The test process supplies its observed PID/start/boot/group identity to a
    temporary retained job. Admission still reads that job, its original
    submission, and the actual clean Git HEAD. No acceptance helper is stubbed.
    """
    def __init__(self, test, manifest=None, *, remote_name="myvps", binding_key=True, nested=False):
        from sandbox.config.facade import project_identity
        from sandbox.delivery import admission
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.process import capture_process_identity
        from sandbox.jobs.registry import JobRepository
        from sandbox.hosting.recovery.repository import RecoveryRepository

        temporary = tempfile.TemporaryDirectory()
        test.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.checkout = self.home / "application"
        self.checkout.mkdir()
        self.root = self.checkout / "site" if nested else self.checkout
        self.root.mkdir(exist_ok=True)
        self.manifest_root = self.checkout / "config" if nested else self.root
        self.manifest_root.mkdir(exist_ok=True)
        manifest = manifest or _public_acme_manifest()
        if nested:
            manifest = manifest.replace("version: 1\n", "version: 1\nsource_root: ../site\n", 1)
            (self.checkout / "outside.txt").write_text("Outside selected source\n")
        (self.manifest_root / "sandbox.hosting.yml").write_text(manifest)
        (self.root / "compose.yml").write_text("services: {}\n")
        git_env = {
            "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test",
        }
        for arguments in (("init", "--initial-branch=main"), ("add", "."),
                          ("commit", "-m", "Synthetic hosting source")):
            run_test_process(("git", "-C", str(self.checkout), *arguments),
                env=git_env, capture_output=True, text=True, check=True, timeout=10)
        self.commit = run_test_process(
            ("git", "-C", str(self.root), "rev-parse", "HEAD"), env=git_env,
            capture_output=True, text=True, check=True, timeout=10).stdout.strip()
        self.deployed_commit = self.commit
        if nested:
            self.deployed_commit = run_test_process(
                ("git", "-C", str(self.checkout), "subtree", "split", "--prefix=site", self.commit),
                env=git_env, capture_output=True, text=True, check=True, timeout=30).stdout.strip()
        self.validated = hosting.validate_manifest(str(self.manifest_root))
        self.remote_name = remote_name
        self.entry = {"ssh": "fixture@example.test", "provisioned": True,
                      "origin_ipv4": "203.0.113.10", "origin_ipv6": None,
                      "mcp_service": {"runtime_revision": "c" * 24}}
        self.runtime = hosting.desired_runtime(self.validated, remote_name)
        self.runtime["records"] = hosting.desired_plan(
            self.validated, self.entry["origin_ipv4"])["records"]
        self.state = {"version": 1, "hosts": {}}
        self.key = hosting.state_key(remote_name, self.validated)
        runtime_dir = self.home / "runtime"
        self.repository = RecoveryRepository(runtime_dir / "hosts.json", runtime_dir / "locks")
        self.stack = ExitStack()
        test.addCleanup(self.stack.close)
        self.patch("sandbox.core._paths.RUNTIME_DIR", runtime_dir)
        self.patch("sandbox.delivery.hosting.RUNTIME_DIR", runtime_dir)
        self.patch("sandbox.delivery.context.RUNTIME_DIR", runtime_dir)
        self.patch("sandbox.commands.hosting.RUNTIME_DIR", runtime_dir)
        self.patch("sandbox.hosting.recovery.repository.RUNTIME_DIR", runtime_dir)
        self.patch.object(hosting_cmd.remote, "RUNTIME_DIR", runtime_dir)
        self.patch("sandbox.commands.hosting.RecoveryRepository", return_value=self.repository)
        secret = self.home / "synthetic-secrets"
        secret.write_text("# fixture only\n")
        secret.chmod(0o600)
        self.patch("sandbox.core._secrets.secret_file", return_value=secret)
        self.binding_key = b"\0" * 32
        if binding_key:
            personal_secrets.hosting_binding_key(prepared=(
                self.binding_key, personal_secrets._hosting_binding_key_version(self.binding_key)))
        self.jobs = JobRepository(runtime_dir / "jobs" / "registry.sqlite3")
        self.stack.callback(self.jobs.close)
        root_digest = "sha256:" + hashlib.sha256(str(self.root).encode()).hexdigest()
        identity = project_identity({"root": self.root})["identity"]
        row, _ = self.jobs.accept(JobSubmission(
            "exec", str(self.root), identity, "local", "default", ("fixture",), 300,
            SourceIdentity(root_digest, self.commit), request_id="hosting-fixture"))
        self.jobs.transition(row["job_id"], "running")
        process = capture_process_identity(os.getpid())
        if process is None:
            raise AssertionError("test process identity is unavailable")
        self.jobs.put_process_identity(row["job_id"], host_boot_id=process.host_boot_id,
            supervisor_pid=process.pid, supervisor_start_identity=process.start_identity,
            supervisor_nonce_hash=process.nonce_hash, child_pid=process.pid,
            child_pgid=os.getpgrp(), child_start_identity=process.start_identity)
        self.context = {"job_id": row["job_id"], "request_id": row["request_id"],
            "project_identity": identity, "project_root_digest": root_digest,
            "source_identity": root_digest, "source_commit": self.commit,
            "source_dirty_digest": None}
        environment = {"SANDBOX_DURABLE_" + key.upper(): value
                       for key, value in self.context.items() if value is not None}
        self.patch.object(admission, "os", types.SimpleNamespace(
            environ=environment, defpath=os.defpath, getpgid=os.getpgid, getpgrp=os.getpgrp))
        # This is the authenticated remote identity port, independent of the
        # optional memory telemetry. It cannot mutate a target in these tests.
        self.patch("sandbox.resources.context.authenticated_target_identity",
                   return_value={"target_identity": "a" * 24})
        self.patch.object(hosting_cmd.remote, "get_remote", return_value=self.entry)
        self.patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox")
        # The host port probe is an SSH read; give apply a fresh, empty,
        # schema-valid observation of the physical target instead.
        self.patch.object(hosting_cmd, "_host_port_observation",
                          side_effect=lambda *_args: _empty_port_observation())
        self.patch.object(hosting_cmd.remote, "_remote_mcp_runtime_revision", return_value="c" * 24)
        self.patch.object(hosting_cmd, "_secret_status", return_value=({}, []))
        self.prepare = self.patch.object(hosting_cmd, "_prepare_host_apply", return_value=None)
        self.patch.object(hosting_cmd, "_release_host_apply_reservation", return_value=None)
        # The remote target lease (spec 081 rollout) has its own tests in test_share_private_rollout.
        self.lease = self.patch.object(hosting_cmd, "_acquire_host_apply_lease", return_value=None)
        self.patch.object(hosting_cmd, "_release_host_apply_lease")
        self.source = self.patch.object(hosting_cmd, "_ensure_host_source", return_value="/srv/source")
        self.push = self.patch.object(hosting_cmd.remote, "push_commits", return_value=self.deployed_commit)
        self.update = self.patch.object(hosting_cmd.remote, "update_target_to")
        self.compose = self.patch.object(hosting_cmd, "_run_compose")
        self.patch.object(hosting_cmd, "_write_remote_text")
        self.health = self.patch.object(hosting_cmd, "_verify_remote_health", return_value={"complete": True})
        self.observe = self.patch.object(hosting_cmd, "_observe_host_runtime",
            return_value=_ready_observation(self.deployed_commit, services=(
                self.validated["compose"]["service"], *self.validated["compose"].get("background_services", []))))
        self.patch.object(hosting_cmd, "_read_remote_optional", return_value=None)
        self.configure_edge = self.patch.object(hosting_cmd, "_configure_host_caddy")
        self.restore_edge = self.patch.object(hosting_cmd, "_restore_host_caddy")
        self.edge = self.patch.object(hosting_cmd, "_verify_edge")
        self.client = MagicMock()
        self.client.zone.return_value = {"id": "zone-1", "name": "example.test"}
        self.client.records.return_value = []
        self.client.upsert_address.return_value = {"id": "record-1"}
        self.patch.object(hosting_cmd.cloudflare, "Client", return_value=self.client)
        self.save = self.patch.object(self.repository, "_write", wraps=self.repository._write)

    @property
    def patch(self):
        class Patcher:
            def __call__(_self, *args, **kwargs):
                return self.stack.enter_context(patch(*args, **kwargs))
            def object(_self, *args, **kwargs):
                return self.stack.enter_context(patch.object(*args, **kwargs))
        return Patcher()

    def apply(self, **kwargs):
        return hosting_cmd._apply_host(self.validated, self.entry, self.remote_name,
            self.runtime, self.state, False, "main", recovery_repository=self.repository,
            **kwargs)

    def config_digest(self):
        runtime = dict(self.runtime, environment=hosting.render_env_file(
            self.validated, {}, pushed_commit_sha=self.deployed_commit))
        return hosting_cmd._host_config_digest(self.validated, runtime, binding_key=self.binding_key)

    def delivery(self):
        from sandbox.delivery.context import target_for_project
        from sandbox.delivery.models import request_scope
        from sandbox.delivery.repository import DeliveryRepository
        target = target_for_project(self.manifest_root, self.remote_name,
            environment=self.validated["environment"])
        return DeliveryRepository(self.home).lookup_request(
            request_scope(target), self.context["request_id"])


def _empty_port_observation():
    from sandbox.hosting import ports
    return ports.validate_snapshot({
        "version": 1, "complete": True,
        "identity": {"target": "machine-1", "uid": 1000, "home": "/srv/sandbox"},
        "engine_id": "engine-1", "observed_at": time.time(),
        "listeners": [], "publications": [], "reservations": [],
        "end": "sandbox.ports.v1.complete"})


def _observed_runtime(**extra):
    """A runtime as cmd_host builds it after the host port observation."""
    runtime = {
        "compose_override": "services: {}\n", "environment": "EXAMPLE=value\n",
        "compose_project": "example-site-production", "loopback_port": 18000,
        "port_identity": {"target": "machine-1", "uid": 1000, "home": "/home/sandbox"},
        "port_engine_id": "engine-1",
    }
    runtime.update(extra)
    return runtime


def _manifest(aliases=None):
    return """version: 1
project: example-site
environments:
  production:
    compose:
      files: [compose.yml]
      service: web
      container_port: 8080
    healthcheck:
      path: /
      statuses: [200, 399]
    deploy:
      allowed_branches: [main]
      require_clean: true
    host:
      primary: আমারসোনার.বাংলা
      aliases:
%s
    cloudflare:
      proxied: true
      tls: origin-ca
      ssl_mode: strict
""" % (aliases if aliases is not None else "        - hostname: '*.আমারসোনার.বাংলা'\n          mode: serve\n        - hostname: asb.bd\n          mode: redirect\n          target: https://আমারসোনার.বাংলা")


def _public_acme_manifest(aliases=None):
    if aliases is None:
        aliases = "        - hostname: www.example.test\n          mode: serve"
    return _manifest(aliases).replace(
        "      proxied: true\n      tls: origin-ca\n      ssl_mode: strict\n",
        "      proxied: false\n      tls: acme\n",
    )


def _manifest_with_environments(names):
    source = _manifest()
    prefix, block = source.split("  production:\n", 1)
    return prefix + "".join(f"  {name}:\n{block}" for name in names)


def _manifest_with_derived_revision():
    return _manifest().replace(
        "      require_clean: true\n",
        "      require_clean: true\n"
        "      derived_environment:\n"
        "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n",
    )


def _ready_observation(revision=None, services=("web",)):
    keys = ["LENZORA_SOURCE_REVISION"] if revision else []
    return {
        "schema_version": 1,
        "complete": True,
        "configured_services": list(services),
        "rows": [{"Service": service, "State": "running", "Health": "healthy"}
                 for service in services],
        "revision_checks": [
            {"service": service, "key": key, "observed": revision}
            for service in services for key in keys
        ],
        "phases": [{"phase": "observation", "state": "complete"}],
    }


def _clean_source_identity():
    digest = hashlib.sha256(b"sandbox-dirty-overlay-v2\0")
    digest.update(hashlib.sha256(b"").digest())
    return "sha256:" + digest.hexdigest()


def _run_host_observer_fixture(services, rows, inspections, *, deadline=10,
                               inspect_delay=0, hang_guard=3):
    """Run the generated observer against bounded fake Compose/Docker CLIs."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fixture = root / "fixture.json"
        counter = root / "inspect-count"
        fixture.write_text(json.dumps({
            "services": services, "rows": rows, "inspections": inspections,
            "inspect_delay": inspect_delay, "counter": str(counter),
        }))
        compose = root / "compose.py"
        compose.write_text(
            "import json,sys\n"
            "data=json.load(open(sys.argv[1]))\n"
            "args=sys.argv[2:]\n"
            "if 'config' in args and '--services' in args:\n"
            " print('\\n'.join(data['services']))\n"
            "elif 'ps' in args:\n"
            " print(json.dumps(data['rows'],separators=(',',':')))\n"
            "elif 'images' not in args:\n"
            " raise SystemExit(2)\n"
        )
        docker = root / "docker"
        docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json,pathlib,sys,time\n"
            f"data=json.load(open({str(fixture)!r}))\n"
            "if sys.argv[1]=='info': print('test-engine');raise SystemExit\n"
            "if sys.argv[1]!='inspect': raise SystemExit(2)\n"
            "counter=pathlib.Path(data['counter'])\n"
            "counter.write_text(str(int(counter.read_text() or '0')+1) "
            "if counter.exists() else '1')\n"
            "time.sleep(data['inspect_delay'])\n"
            "for ident in sys.argv[4:]:\n"
            " item=data['inspections'].get(ident)\n"
            " if isinstance(item,str): print(item)\n"
            " elif isinstance(item,dict):\n"
            "  selected=[value for value in item.get('environment',[]) "
            "if isinstance(value,str) and value.partition('=')[0] "
            "== 'LENZORA_SOURCE_REVISION']\n"
            "  print(json.dumps(ident)+'\\t'+json.dumps(item.get('service'))+"
            "''.join('\\t'+json.dumps(value) "
            "for value in selected))\n"
            " else: print('null')\n"
        )
        docker.chmod(0o755)
        source = root / "source"
        source.mkdir()
        (source / "file").write_text("fixture")
        for args in (("init", "-q"), ("add", "file"),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                      "commit", "-qm", "fixture")):
            run_test_process(["git", *args], cwd=source, capture_output=True, check=True)
        prefix = shlex.join([sys.executable, str(compose), str(fixture)])
        command = hosting_cmd._host_observation_command(
            prefix, services, ["LENZORA_SOURCE_REVISION"], deadline,
            source_dir=str(source),
        )
        from tests.subprocess_support import synthetic_environment

        environment = synthetic_environment({"PATH": str(root) + os.pathsep + os.defpath})
        started = time.monotonic()
        result = subprocess.run(
            shlex.split(command), capture_output=True, text=True,
            check=False, env=environment, timeout=deadline + hang_guard,
        )
        elapsed = time.monotonic() - started
        return json.loads(result.stdout), (
            int(counter.read_text()) if counter.exists() else 0), elapsed


class TestHostingManifest(unittest.TestCase):
    def _write(self, content):
        directory = tempfile.TemporaryDirectory()
        Path(directory.name, "sandbox.hosting.yml").write_text(content)
        Path(directory.name, "compose.yml").write_text("services: {}\n")
        return directory

    def test_normalizes_idn_and_wildcard_routes(self):
        with self._write(_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        hosts = [route["hostname"] for route in result["routes"]]
        self.assertEqual(hosts[0], "xn--94b2eraib0c0bd9i.xn--54b7fta0cc")
        self.assertIn("*.xn--94b2eraib0c0bd9i.xn--54b7fta0cc", hosts)

    def test_single_environment_can_omit_environment_choice(self):
        with self._write(_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(result["environment"], "production")

    def test_environment_names_are_deterministic_for_all_validation(self):
        with self._write(_manifest_with_environments(["production", "development"])) as directory:
            self.assertEqual(
                hosting.environment_names(directory),
                ("development", "production"),
            )

    def test_validates_deploy_derived_environment(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(
            result["deploy"]["derived_environment"],
            {"LENZORA_SOURCE_REVISION": "pushed_commit_sha"},
        )
        self.assertEqual(result["deploy"]["min_free_disk_mb"], 1024)

    def test_validates_compose_build_timeout(self):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      build_timeout_seconds: 2400\n",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(result["compose"]["build_timeout_seconds"], 2400)

        for value in (True, 59, 7201, "2400"):
            token = (
                str(value).lower() if isinstance(value, bool)
                else f'"{value}"' if isinstance(value, str)
                else str(value)
            )
            invalid = _manifest().replace(
                "      service: web\n",
                f"      service: web\n      build_timeout_seconds: {token}\n",
            )
            with self.subTest(value=value), self._write(invalid) as directory:
                with self.assertRaisesRegex(hosting.HostingError, "build_timeout_seconds"):
                    hosting.validate_manifest(directory)

    def test_validates_host_apply_disk_floor(self):
        invalid = (
            _manifest().replace(
                "      require_clean: true\n",
                "      require_clean: true\n      min_free_disk_mb: VALUE\n",
            )
        )
        cases = [(0, "0"), (True, "true"), ("1024", '"1024"'), (1_048_577, "1048577")]
        for value, token in cases:
            with self.subTest(value=value), self._write(invalid.replace("VALUE", token)) as directory:
                with self.assertRaisesRegex(hosting.HostingError, "min_free_disk_mb"):
                    hosting.validate_manifest(directory)

    def test_rejects_invalid_deploy_derived_environment(self):
        cases = {
            "mapping": _manifest().replace(
                "      require_clean: true\n",
                "      require_clean: true\n      derived_environment: value\n",
            ),
            "environment key": _manifest().replace(
                "      require_clean: true\n",
                "      require_clean: true\n"
                "      derived_environment:\n        bad-key: pushed_commit_sha\n",
            ),
            "providers": _manifest().replace(
                "      require_clean: true\n",
                "      require_clean: true\n"
                "      derived_environment:\n        SOURCE_REVISION: local_head\n",
            ),
            "require_clean": _manifest_with_derived_revision().replace(
                "      require_clean: true\n", "      require_clean: false\n",
            ),
        }
        for message, manifest in cases.items():
            with self.subTest(message=message), self._write(manifest) as directory:
                with self.assertRaisesRegex(hosting.HostingError, message):
                    hosting.validate_manifest(directory)

    def test_rejects_derived_environment_secret_collisions(self):
        secret_blocks = (
            "      values:\n        LENZORA_SOURCE_REVISION: static\n",
            "      required:\n        LENZORA_SOURCE_REVISION: REVISION_SECRET\n",
            "      generated:\n        LENZORA_SOURCE_REVISION: REVISION_SECRET\n",
        )
        for secret_block in secret_blocks:
            manifest = _manifest_with_derived_revision().replace(
                "    cloudflare:\n", f"    secrets:\n{secret_block}    cloudflare:\n",
            )
            with self.subTest(secret_block=secret_block), self._write(manifest) as directory:
                with self.assertRaisesRegex(hosting.HostingError, "must not overlap"):
                    hosting.validate_manifest(directory)

    def test_missing_environment_lists_sorted_escaped_choices(self):
        manifest = _manifest_with_environments([
            '"zeta"', '"a\\nb"', '"alpha"',
        ])
        with self._write(manifest) as directory:
            with self.assertRaises(hosting.HostingError) as caught:
                hosting.validate_manifest(directory)
        self.assertEqual(
            str(caught.exception),
            "--environment is required when a manifest has multiple environments; "
            "available: 'a\\nb', 'alpha', 'zeta'",
        )

    def test_unknown_environment_lists_sorted_escaped_choices(self):
        manifest = _manifest_with_environments([
            '"zeta"', '"a\\nb"', '"alpha"',
        ])
        with self._write(manifest) as directory:
            with self.assertRaises(hosting.HostingError) as caught:
                hosting.validate_manifest(directory, "bad\x1b[31m")
        self.assertEqual(
            str(caught.exception),
            "unknown hosting environment 'bad\\x1b[31m'; "
            "available: 'a\\nb', 'alpha', 'zeta'",
        )

    def test_environment_choice_list_is_bounded(self):
        names = [f'"environment-{index:02d}"' for index in range(20)]
        manifest = _manifest_with_environments(names)
        with self._write(manifest) as directory:
            with self.assertRaises(hosting.HostingError) as caught:
                hosting.validate_manifest(directory)
        self.assertEqual(
            str(caught.exception),
            "--environment is required when a manifest has multiple environments; "
            "available: " + ", ".join(
                [*(f"'environment-{index:02d}'" for index in range(16)), "... (4 more)"]
            ),
        )

    def test_rejects_duplicate_alias(self):
        aliases = "        - hostname: আমারসোনার.বাংলা\n          mode: serve"
        with self._write(_manifest(aliases)) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "duplicate"):
                hosting.validate_manifest(directory)

    def test_requires_https_redirect_target(self):
        aliases = "        - hostname: asb.bd\n          mode: redirect\n          target: http://example.test"
        with self._write(_manifest(aliases)) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "https target"):
                hosting.validate_manifest(directory)

    def test_rejects_missing_compose_file(self):
        with self._write(_manifest()) as directory:
            Path(directory, "compose.yml").unlink()
            with self.assertRaisesRegex(hosting.HostingError, "does not exist"):
                hosting.validate_manifest(directory)

    def test_nested_manifest_uses_its_parent_as_source_root(self):
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory)
            nested = outer / "site"
            nested.mkdir()
            (nested / "sandbox.hosting.yml").write_text(_manifest())
            (nested / "compose.yml").write_text("services: {}\n")
            # An outer checkout may contain unrelated Compose files.  Passing
            # the nested project path must never select that outer source.
            (outer / "compose.yml").write_text("services: outer\n")
            result = hosting.validate_manifest(nested)
        self.assertEqual(Path(result["manifest_path"]), (nested / "sandbox.hosting.yml").resolve())
        self.assertEqual(Path(result["source_root"]), nested.resolve())
        self.assertEqual(Path(result["project_root"]), nested.resolve())
        self.assertEqual(result["compose"]["files"], ["compose.yml"])

    def test_nested_manifest_rejects_source_root_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            nested = Path(directory) / "site"
            nested.mkdir()
            # Make the fixture's checkout boundary explicit even when TMPDIR
            # itself is inside the Sandbox checkout.
            run_test_process(("git", "-C", str(nested), "init", "--quiet"),
                env={"HOME": directory, "GIT_CONFIG_NOSYSTEM": "1",
                     "GIT_CONFIG_GLOBAL": os.devnull},
                capture_output=True, text=True, check=True, timeout=10)
            manifest = _manifest().replace("project: example-site", "project: example-site\nsource_root: ..")
            (nested / "sandbox.hosting.yml").write_text(manifest)
            (nested / "compose.yml").write_text("services: {}\n")
            with self.assertRaisesRegex(hosting.HostingError, "source_root"):
                hosting.validate_manifest(nested)

    def test_git_root_boundary_ignores_hostile_repository_selectors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            intended = root / "intended"
            foreign = root / "foreign"
            intended.mkdir()
            foreign.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=intended, check=True)
            subprocess.run(["git", "init", "-q"], cwd=foreign, check=True)
            hostile = {
                "GIT_DIR": str(foreign / ".git"),
                "GIT_WORK_TREE": str(foreign),
            }
            with patch.dict(os.environ, hostile, clear=False):
                resolved = hosting._git_root(intended)

        self.assertEqual(resolved, intended.resolve())

    def test_nested_manifest_declared_source_root_is_the_transfer_root(self):
        """A nested manifest's declared root drives validation and dirty apply.

        This is intentionally a local, live-ish transfer regression: it uses a
        real nested Git checkout and tar archive, while recording the one SSH
        extraction call.  The archive and Compose command must both be rooted
        at ``site``; an outer checkout file must never be included.
        """
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory)
            config = outer / "config"
            source = outer / "site"
            config.mkdir()
            source.mkdir()
            (config / "sandbox.hosting.yml").write_text(
                _manifest().replace("project: example-site", "project: example-site\nsource_root: ../site")
            )
            (source / "compose.yml").write_text("services: {}\n")
            subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
            subprocess.run(["git", "add", "config/sandbox.hosting.yml", "site/compose.yml"],
                           cwd=outer, check=True)
            subprocess.run([
                "git", "-c", "user.email=sandbox@example.test", "-c", "user.name=Sandbox",
                "commit", "-qm", "initial",
            ], cwd=outer, check=True)

            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=outer,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            committed_sha, _ = remote._source_tree_commit(source, source, head)
            committed = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", committed_sha],
                cwd=outer, capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            self.assertEqual(committed, ["compose.yml"])
            self.assertNotIn("unrelated-outer.txt", committed)

            (source / "compose.yml").write_text("services:\n  web: {}\n")
            (source / "local.yml").write_text("services: {}\n")
            (outer / "unrelated-outer.txt").write_text("must not deploy\n")
            validated = hosting.validate_manifest(config)
            self.assertEqual(Path(validated["source_root"]), source.resolve())
            self.assertTrue(validated["source_root_nested"])

            diff_text, untracked = remote.capture_uncommitted(source)
            self.assertIn("a/compose.yml b/compose.yml", diff_text)
            self.assertEqual(untracked, ["local.yml"])
            self.assertNotIn("unrelated-outer.txt", diff_text)
            self.assertNotIn("unrelated-outer.txt", untracked)

            from tests.test_remote import materialization_lease_stub
            with materialization_lease_stub(), patch.object(
                    remote, "ssh_run", return_value=subprocess.CompletedProcess(
                        args=[], returncode=0, stdout="", stderr="")) as ssh:
                applied = remote.apply_uncommitted(
                    {"ssh": "ubuntu@example.test"}, "/srv/deploy/example-site", source,
                    diff_text, untracked,
                )
            self.assertEqual(applied, 2)
            transfer_call = next(
                call for call in ssh.call_args_list
                if call.kwargs.get("input_data") is not None
            )
            command = transfer_call.args[1]
            self.assertIn("tar -xf - -C /srv/deploy/example-site", command)
            self.assertNotIn("/srv/deploy/example-site/site", command)
            archive = tarfile.open(fileobj=io.BytesIO(transfer_call.kwargs["input_data"]), mode="r:")
            names = {name for name in archive.getnames() if not name.startswith("._")}
            self.assertEqual(names, {"compose.yml", "local.yml"})

            compose_command = hosting_cmd._compose_prefix(
                validated, "/srv/deploy/example-site", "/runtime/override.yml", "/runtime/env"
            )
            self.assertIn("-f /srv/deploy/example-site/compose.yml", compose_command)
            self.assertNotIn("/srv/deploy/example-site/site/compose.yml", compose_command)

    def test_renders_caddy_serve_and_redirect_routes(self):
        with self._write(_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem")
        self.assertIn("reverse_proxy 127.0.0.1:18001", rendered)
        self.assertIn("redir https://xn--94b2eraib0c0bd9i.xn--54b7fta0cc{uri} 308", rendered)
        self.assertIn("tls /cert.pem /key.pem", rendered)

    def test_served_routes_remove_cloudflare_client_header_from_untrusted_peers(self):
        for robots in ("allow", "deny"):
            with self.subTest(robots=robots):
                # Spec 081: robots: allow needs indexing: public.
                extra = "    indexing: public\n" if robots == "allow" else ""
                manifest = _manifest().replace(
                    "    cloudflare:\n", f"    robots: {robots}\n{extra}    cloudflare:\n")
                with self._write(manifest) as directory:
                    result = hosting.validate_manifest(directory)
                rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem")
                served, separator, redirect = rendered.partition("asb.bd {")
                self.assertTrue(separator)
                self.assertIn(
                    "@sandbox_untrusted_cloudflare_peer not remote_ip 173.245.48.0/20",
                    served)
                self.assertIn(
                    "request_header @sandbox_untrusted_cloudflare_peer -CF-Connecting-IP",
                    served)
                self.assertLess(served.index("request_header @sandbox_untrusted_cloudflare_peer"),
                                served.index("reverse_proxy 127.0.0.1:18001"))
                self.assertNotIn("request_header", redirect)

    def test_normalizes_an_idn_redirect_target_before_rendering_or_planning(self):
        aliases = "        - hostname: asb.bd\n          mode: redirect\n          target: https://আমারসোনার.বাংলা"
        with self._write(_manifest(aliases)) as directory:
            result = hosting.validate_manifest(directory)
        redirect = next(route for route in result["routes"] if route["mode"] == "redirect")
        self.assertEqual(redirect["target"], "https://xn--94b2eraib0c0bd9i.xn--54b7fta0cc")
        self.assertIn("xn--94b2eraib0c0bd9i.xn--54b7fta0cc{uri}", hosting.caddyfile(result, 18001))

    def test_rejects_redirect_alias_cycles(self):
        aliases = """        - hostname: one.example.test
          mode: redirect
          target: https://two.example.test
        - hostname: two.example.test
          mode: redirect
          target: https://one.example.test"""
        with self._write(_manifest(aliases)) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "cycle"):
                hosting.validate_manifest(directory)

    def test_rejects_redirect_target_path_that_cannot_preserve_request_uri(self):
        aliases = "        - hostname: asb.bd\n          mode: redirect\n          target: https://example.test/fixed"
        with self._write(_manifest(aliases)) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "path, query, or fragment"):
                hosting.validate_manifest(directory)

    def test_robots_defaults_to_deny_unless_indexing_is_public(self):
        # Spec 081: nothing hosted is indexed unless the environment says so.
        with self._write(_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual((result["robots"], result["indexing"]), ("deny", "noindex"))
        self.assertIn("handle /robots.txt", hosting.caddyfile(result, 18001, "/c.pem", "/k.pem"))
        public = _manifest().replace("    cloudflare:\n", "    indexing: public\n    cloudflare:\n")
        with self._write(public) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(result["robots"], "allow")
        rendered = hosting.caddyfile(result, 18001, "/c.pem", "/k.pem")
        self.assertNotIn("robots.txt", rendered)
        self.assertNotIn("X-Robots-Tag", rendered)

    def test_robots_deny_answers_robots_txt_ahead_of_the_proxy(self):
        manifest = _manifest().replace("    cloudflare:\n", "    robots: deny\n    cloudflare:\n")
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem")
        self.assertIn("handle /robots.txt {", rendered)
        self.assertIn("Disallow: /", rendered)
        # The proxy must sit in its own handle, or /robots.txt has two
        # candidate routes and can fall through to the origin.
        self.assertLess(rendered.index("handle /robots.txt"),
                        rendered.index("reverse_proxy 127.0.0.1:18001"))
        self.assertIn("    handle {\n        reverse_proxy 127.0.0.1:18001", rendered)
        # Redirect-only aliases stay plain redirects.
        self.assertIn("redir https://xn--94b2eraib0c0bd9i.xn--54b7fta0cc{uri} 308", rendered)

    def test_declared_ports_are_validated_and_sorted(self):
        with self._write(_manifest()) as directory:
            self.assertEqual(hosting.validate_manifest(directory)["ports"], {})
        manifest = _manifest().replace("    cloudflare:\n", "    ports:\n      mailpit: 8026\n      adminer: 8081\n    cloudflare:\n")
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(list(result["ports"].items()), [("adminer", 8081), ("mailpit", 8026)])

    def test_rejects_invalid_declared_ports(self):
        cases = {
            "{}": "ports must map 1 to 32",
            "[mailpit]": "ports must map 1 to 32",
            "{Mailpit: 8026}": "ports names must start",
            "{mailpit: '8026'}": "ports.mailpit must be an integer",
            "{mailpit: true}": "ports.mailpit must be an integer",
            "{mailpit: 70000}": "ports.mailpit must be an integer",
            "{mailpit: 18000}": "managed range 18000-18999",
            "{mailpit: 18142}": "managed range 18000-18999",
            "{mailpit: 19000}": "managed range 19000-19999",
            "{mailpit: 19999}": "managed range 19000-19999",
            "{mailpit: 21005}": "managed range 21000-21999",
            "{mailpit: 8026, smtp: 8026}": "same port",
        }
        for value, message in cases.items():
            manifest = _manifest().replace("    cloudflare:\n", f"    ports: {value}\n    cloudflare:\n")
            with self.subTest(value=value), self._write(manifest) as directory:
                with self.assertRaisesRegex(hosting.HostingError, message):
                    hosting.validate_manifest(directory)

    def test_declared_ports_are_refused_on_a_stack(self):
        with self.assertRaisesRegex(hosting.HostingError, "stack.ports"):
            hosting.validate_declared_ports({"mailpit": 8026}, stack=True)
        self.assertEqual(hosting.validate_declared_ports(None, stack=True), {})
        self.assertEqual(hosting.validate_declared_ports({"mailpit": 18999 + 1001}, stack=False),
                         {"mailpit": 20000})

    def test_rejects_an_unknown_robots_mode(self):
        manifest = _manifest().replace("    cloudflare:\n", "    robots: sometimes\n    cloudflare:\n")
        with self._write(manifest) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "robots must be allow or deny"):
                hosting.validate_manifest(directory)

    def test_renders_declared_basic_auth_without_plaintext_password(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem", "$2a$hash")
        self.assertIn("basicauth {", rendered)
        self.assertIn("lnzr_dev $2a$hash", rendered)
        self.assertNotIn("BASIC_AUTH_PASSWORD", rendered)
        self.assertNotIn("plain-password", rendered)
        # The gate credential must not reach the upstream application.
        self.assertIn("    request_header -Authorization\n", rendered)
        self.assertLess(rendered.index("basicauth {"),
                        rendered.index("request_header -Authorization"))

    def test_requires_hash_when_rendering_declared_basic_auth(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        with self.assertRaisesRegex(hosting.HostingError, "requires a generated Caddy password hash"):
            hosting.caddyfile(result, 18001)

    def test_validates_basic_auth_secret_reference(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        self.assertEqual(result["basic_auth"]["password_secret"], "BASIC_AUTH_PASSWORD")

    def test_renders_basic_auth_bypasses_for_public_paths_and_cloudflare_client_ips(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n      bypass_ips: [103.95.98.15, 2001:4860:4860::8888]\n      bypass_paths: [/auth.md, /.well-known/oauth-protected-resource]\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem", "$2a$hash")
        self.assertEqual(result["basic_auth"]["bypass_ips"], ["103.95.98.15", "2001:4860:4860::8888"])
        self.assertIn("remote_ip 173.245.48.0/20", rendered)
        self.assertIn("header CF-Connecting-IP 103.95.98.15", rendered)
        self.assertIn("header CF-Connecting-IP 2001:4860:4860::8888", rendered)
        self.assertIn("handle @basic_auth_bypass_0", rendered)
        self.assertIn("handle @basic_auth_bypass_1", rendered)
        self.assertIn("method GET", rendered)
        self.assertIn("path /auth.md /.well-known/oauth-protected-resource", rendered)
        self.assertIn("handle @basic_auth_public_paths", rendered)
        self.assertIn("handle {", rendered)
        self.assertIn("lnzr_dev $2a$hash", rendered)

    def test_renders_method_scoped_exact_and_templated_basic_auth_bypass_routes(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            """    basic_auth:
      username: lnzr_dev
      password_secret: BASIC_AUTH_PASSWORD
      bypass_routes:
        - path: /api/oauth2/token
          methods: [POST]
        - path_template: /api/v1/orgs/{orgId}/projects/{projectId}/snapshots
          methods: [GET, POST]
    cloudflare:
""",
        )
        with self._write(manifest) as directory:
            result = hosting.validate_manifest(directory)
        rendered = hosting.caddyfile(result, 18001, "/cert.pem", "/key.pem", "$2a$hash")
        self.assertEqual(
            result["basic_auth"]["bypass_routes"],
            [
                {"path": "/api/oauth2/token", "methods": ["POST"]},
                {
                    "path_template": "/api/v1/orgs/{orgId}/projects/{projectId}/snapshots",
                    "methods": ["GET", "POST"],
                },
            ],
        )
        self.assertIn("@basic_auth_public_route_0 {", rendered)
        self.assertIn("method POST", rendered)
        self.assertIn("path /api/oauth2/token", rendered)
        self.assertIn("@basic_auth_public_route_1 {", rendered)
        self.assertIn("method GET POST", rendered)
        self.assertIn(
            "path_regexp basic_auth_public_route_1 ^/api/v1/orgs/[^/]+/projects/[^/]+/snapshots$",
            rendered,
        )

    def test_rejects_non_public_basic_auth_bypass_ip(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n      bypass_ips: [127.0.0.1]\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "bypass_ips must contain public"):
                hosting.validate_manifest(directory)

    def test_rejects_unsafe_basic_auth_bypass_path(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n      bypass_paths: [/]\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "bypass_paths"):
                hosting.validate_manifest(directory)

    def test_rejects_unsafe_basic_auth_bypass_routes(self):
        invalid_routes = (
            "- path: /\n          methods: [POST]",
            "- path: /api/*\n          methods: [POST]",
            "- path: /api/../admin\n          methods: [POST]",
            "- path_template: /api/{bad-name}\n          methods: [GET]",
            "- path_template: /api/static\n          methods: [GET]",
            "- path: /api/oauth2/token\n          methods: []",
            "- path: /api/oauth2/token\n          methods: [TRACE]",
            "- path: /api/oauth2/token\n          path_template: /api/{resource}\n          methods: [POST]",
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                manifest = _manifest().replace(
                    "    cloudflare:\n",
                    "    basic_auth:\n"
                    "      username: lnzr_dev\n"
                    "      password_secret: BASIC_AUTH_PASSWORD\n"
                    "      bypass_routes:\n"
                    f"        {route}\n"
                    "    cloudflare:\n",
                )
                with self._write(manifest) as directory:
                    with self.assertRaisesRegex(hosting.HostingError, "bypass_routes"):
                        hosting.validate_manifest(directory)

    def test_rejects_basic_auth_username_with_shell_syntax(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: 'bad user'\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "basic_auth.username"):
                hosting.validate_manifest(directory)

    def test_plan_never_adds_undeclared_hosts(self):
        with self._write(_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        plan = hosting.desired_plan(result, "203.0.113.10")
        self.assertEqual(len(plan["records"]), len(result["routes"]))
        self.assertTrue(all(r["address"] == "203.0.113.10" for r in plan["records"]))

    def test_public_acme_plan_uses_dns_only_records_and_automatic_caddy_tls(self):
        with self._write(_public_acme_manifest()) as directory:
            result = hosting.validate_manifest(directory)
        plan = hosting.desired_plan(result, "203.0.113.10")
        rendered = hosting.caddyfile(result, 18001)

        self.assertTrue(all(record["proxied"] is False for record in plan["records"]))
        self.assertIsNone(plan["ssl_mode"])
        self.assertNotIn("    tls ", rendered)
        self.assertIn("reverse_proxy 127.0.0.1:18001", rendered)

    def test_rejects_mixed_cloudflare_tls_policies(self):
        invalid_blocks = (
            "      proxied: false\n      tls: origin-ca\n      ssl_mode: strict\n",
            "      proxied: true\n      tls: acme\n",
            "      proxied: false\n      tls: acme\n      ssl_mode: strict\n",
        )
        for block in invalid_blocks:
            with self.subTest(block=block):
                manifest = _manifest().replace(
                    "      proxied: true\n      tls: origin-ca\n      ssl_mode: strict\n",
                    block,
                )
                with self._write(manifest) as directory:
                    with self.assertRaisesRegex(hosting.HostingError, "Cloudflare"):
                        hosting.validate_manifest(directory)

    def test_public_acme_rejects_cloudflare_header_ip_bypass(self):
        manifest = _public_acme_manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n"
            "      username: lnzr_dev\n"
            "      password_secret: BASIC_AUTH_PASSWORD\n"
            "      bypass_ips: [103.95.98.15]\n"
            "    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "bypass_ips.*proxied"):
                hosting.validate_manifest(directory)

    def test_public_acme_rejects_wildcard_routes_without_dns_challenge_support(self):
        aliases = "        - hostname: '*.example.test'\n          mode: serve"
        with self._write(_public_acme_manifest(aliases)) as directory:
            with self.assertRaisesRegex(hosting.HostingError, "public ACME.*wildcard"):
                hosting.validate_manifest(directory)

    def test_runtime_is_namespaced_and_uses_loopback_only(self):
        manifest = _manifest().replace(
            "      container_port: 8080\n",
            "      container_port: 8080\n"
            "      init_services: [migrate]\n"
            "      background_services: [worker, scheduler]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = hosting.desired_runtime(validated, "myvps")
        self.assertEqual(runtime["compose_project"], "sandbox-host-example-site-production")
        self.assertIn('127.0.0.1:', runtime["compose_override"])
        self.assertIn(f"reverse_proxy 127.0.0.1:{runtime['loopback_port']}", runtime["caddyfile"])
        self.assertEqual(runtime["services"], [
            {"name": "web", "role": "primary"},
            {"name": "migrate", "role": "init"},
            {"name": "worker", "role": "background"},
            {"name": "scheduler", "role": "background"},
        ])
        self.assertNotIn("derived_environment", runtime)

    def test_host_sync_dispatches_before_host_plan_or_apply(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
            args = types.SimpleNamespace(
                action="sync", project_dir=directory, environment=None,
                remote="myvps", confirm=False, json=True,
                allow_zone_ssl_change=False, request_id="sync-request",
                include=None, watch=False, watch_seconds=1,
                interval=0.1, debounce=0.1,
            )
            entry = {"provisioned": True}
            with patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
                 patch.object(hosting_cmd.remote, "get_remote", return_value=entry), \
                 patch.object(hosting_cmd, "_cmd_host_sync") as sync, \
                 patch.object(hosting_cmd, "_with_host_effect_lease", side_effect=lambda v, r, cb: cb(None)), \
                 patch.object(hosting_cmd.hosting, "desired_plan") as plan:
                hosting_cmd.cmd_host(None, args)

        sync.assert_called_once_with(validated, entry, "myvps", args)
        plan.assert_not_called()

    def test_runtime_plan_defers_derived_environment_resolution_to_apply(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = hosting.desired_runtime(validated, "myvps")
        self.assertEqual(runtime["derived_environment"], [{
            "key": "LENZORA_SOURCE_REVISION",
            "provider": "pushed_commit_sha",
            "resolved_at_apply": True,
        }])
        self.assertNotIn("environment", runtime)

    def test_runtime_plan_reports_basic_auth_without_a_hash(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = hosting.desired_runtime(validated, "myvps")
        self.assertTrue(runtime["basic_auth_enabled"])
        self.assertNotIn("BASIC_AUTH_PASSWORD", runtime["caddyfile"])
        self.assertNotIn("basicauth", runtime["caddyfile"])

    def test_accepts_opt_in_hosted_wordpress_autologin(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "    cloudflare:\n", "    autologin:\n      user: admin\n      service: wordpress\n      request_path: /wp-login.php\n      container_path: /var/www/html/wp-content/mu-plugins/99-autologin.php\n      ttl_seconds: 600\n    cloudflare:\n"
            ))
            validated = hosting.validate_manifest(directory)
        self.assertEqual(validated["autologin"]["user"], "admin")
        self.assertEqual(validated["autologin"]["service"], "wordpress")
        self.assertEqual(validated["autologin"]["request_path"], "/wp-login.php")
        self.assertEqual(validated["autologin"]["ttl_seconds"], 600)

    def test_rejects_unsafe_autologin_service(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "    cloudflare:\n", "    autologin:\n      user: admin\n      service: ../wordpress\n      container_path: /var/www/html/wp-content/mu-plugins/99-autologin.php\n    cloudflare:\n"
            ))
            with self.assertRaisesRegex(hosting.HostingError, "autologin.service"):
                hosting.validate_manifest(directory)

    def test_rejects_autologin_request_path_with_query(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "    cloudflare:\n", "    autologin:\n      user: admin\n      request_path: /wp-login.php?unsafe=1\n      container_path: /var/www/html/wp-content/mu-plugins/99-autologin.php\n    cloudflare:\n"
            ))
            with self.assertRaisesRegex(hosting.HostingError, "autologin.request_path"):
                hosting.validate_manifest(directory)

    def test_host_autologin_installs_plugin_in_declared_service(self):
        validated = {
            "project": "example-site", "environment": "production",
            "compose": {"service": "gateway", "files": ["compose.yml"]},
            "routes": [{"hostname": "example.test", "primary": True}],
            "autologin": {
                "user": "admin", "service": "wordpress", "request_path": "/wp-login.php", "ttl_seconds": 600,
                "container_path": "/var/www/html/wp-content/mu-plugins/99-autologin.php",
            },
        }
        state = {"hosts": {"remote/example-site/production": {}}}
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_compose_prefix", return_value="docker compose"), \
             patch.object(hosting_cmd, "_remote_checked") as checked, \
             patch.object(hosting, "save_host_state"):
            hosting_cmd._issue_host_autologin(validated, {}, "remote", state, 600)
        self.assertIn("exec -T wordpress", checked.call_args_list[0].args[1])

    def test_host_autologin_url_uses_declared_request_path(self):
        validated = {
            "routes": [{"hostname": "example.test", "primary": True}],
            "autologin": {"request_path": "/wp-login.php"},
        }
        url = hosting.autologin_url(validated, "opaque-token", 1234567890)
        self.assertEqual(
            url,
            "https://example.test/wp-login.php?sandbox_autologin=1#opaque-token",
        )

    def test_rejects_unsafe_autologin_container_path(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "    cloudflare:\n", "    autologin:\n      user: admin\n      container_path: ../wp-config.php\n    cloudflare:\n"
            ))
            with self.assertRaisesRegex(hosting.HostingError, "container_path"):
                hosting.validate_manifest(directory)

    def test_autologin_plugin_has_hash_expiry_and_single_use_guard(self):
        token = "not-written-to-the-server"
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        plugin = hosting.render_autologin_mu_plugin(token_hash, "admin", int(time.time()) + 600)
        self.assertNotIn(token_hash, plugin)
        self.assertNotIn(token, plugin)
        self.assertIn("update_site_option", plugin)
        self.assertIn("sandbox_host_autologin_consume", plugin)

    def test_existing_host_keeps_its_allocated_loopback_port(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {key: {"loopback_port": 18765}}}
        self.assertEqual(hosting.desired_runtime(validated, "myvps", state)["loopback_port"], 18765)

    def test_compose_command_is_namespaced_and_only_starts_declared_services(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        command = hosting.render_compose_command(
            validated, "/srv/example", "/srv/example/.sandbox-hosting.yml"
        )
        self.assertIn("docker compose -p sandbox-host-example-site-production", command)
        self.assertIn("--remove-orphans", command)
        self.assertTrue(command.endswith("web"))

    def test_compose_command_starts_declared_background_services(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080", "container_port: 8080\n      background_services: [worker, scheduler]"
            ))
            validated = hosting.validate_manifest(directory)
        command = hosting.render_compose_command(
            validated, "/srv/example", "/srv/example/.sandbox-hosting.yml"
        )
        self.assertTrue(command.endswith("web worker scheduler"))

    def test_rejects_duplicate_background_service(self):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080", "container_port: 8080\n      background_services: [web]"
            ))
            with self.assertRaisesRegex(hosting.HostingError, "must not be duplicated"):
                hosting.validate_manifest(directory)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_init_service_is_built_before_its_one_shot_run(self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080", "container_port: 8080\n      init_services: [setup]"
            ))
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        remote_checked.return_value = '{"schema_version":1,"status":"absent"}'
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        commands = [call.args[1] for call in remote_checked.call_args_list]
        up_commands = [command for command in commands if " up -d" in command]
        self.assertIn("--force-recreate", up_commands[0])
        self.assertIn("--renew-anon-volumes", up_commands[0])
        self.assertTrue(up_commands[-1].endswith("up -d --no-deps web"))
        build_index = next(i for i, command in enumerate(commands) if command.endswith("build --with-dependencies setup"))
        run_index = next(
            i for i, command in enumerate(commands)
            if command.endswith("run --rm --pull never setup")
        )
        self.assertLess(build_index, run_index)
        init_pending = next(
            i for i, command in enumerate(commands)
            if "/built-images" in command and "' pending '" in command and " setup; }" in command
        )
        init_record = next(
            i for i, command in enumerate(commands)
            if "/built-images" in command and "' record '" in command and " setup; }" in command
        )
        self.assertLess(init_pending, build_index)
        self.assertLess(build_index, init_record)
        self.assertLess(init_record, run_index)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_dependency_completed_initializer_is_not_replayed(self, remote_checked, _write):
        with self._write(_manifest().replace(
                "container_port: 8080", "container_port: 8080\n      init_services: [setup]"
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        remote_checked.return_value = '{"schema_version":1,"status":"succeeded"}'

        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)

        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertFalse(any(" run --rm " in command for command in commands))
        self.assertEqual(sum(" up -d" in command for command in commands), 2)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_nonterminal_initializer_evidence_refuses_replay(self, remote_checked, _write):
        with self._write(_manifest().replace(
                "container_port: 8080", "container_port: 8080\n      init_services: [setup]"
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()

        for status in ("failed", "running", "foreign", "ambiguous"):
            with self.subTest(status=status):
                remote_checked.reset_mock()
                remote_checked.return_value = (
                    '{"schema_version":1,"status":"' + status + '"}'
                )
                with self.assertRaisesRegex(RuntimeError, f"initializer setup has {status}"):
                    hosting_cmd._run_compose(
                        {}, validated, "/srv/example", "/srv/runtime", runtime,
                    )
                commands = [call.args[1] for call in remote_checked.call_args_list]
                self.assertFalse(any(" run --rm " in command for command in commands))
                self.assertEqual(sum(" up -d" in command for command in commands), 1)

    @patch("sandbox.commands.hosting._initializer_dependency_evidence",
           return_value={"status": "foreign", "reason": "config_hash_label_mismatch"})
    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_initializer_refusal_exposes_field_reason_without_replay(
            self, remote_checked, _write, evidence):
        with self._write(_manifest().replace(
                "container_port: 8080", "container_port: 8080\n      init_services: [setup]"
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()

        with self.assertRaisesRegex(
                RuntimeError, "initializer setup has foreign evidence "
                "\\(config_hash_label_mismatch\\); refusing replay"):
            hosting_cmd._run_compose(
                {}, validated, "/srv/example", "/srv/runtime", runtime,
            )

        evidence.assert_called_once()
        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertFalse(any(" run --rm " in command for command in commands))
        self.assertEqual(sum(" up -d" in command for command in commands), 1)

    def test_initializer_status_command_has_bounded_identity_checks(self):
        command = hosting_cmd._initializer_status_command(
            "docker compose -p example -f compose.yml", "setup",
        )
        argv = shlex.split(command)
        self.assertEqual(argv[:2], ["python3", "-c"])
        self.assertIn("config-hash", argv[2])
        self.assertIn("com.docker.compose.project", argv[2])
        self.assertIn("com.docker.compose.service", argv[2])
        self.assertIn("com.docker.compose.config-hash", argv[2])
        self.assertIn("created_at", argv[2])
        self.assertIn("not_before", argv[2])
        self.assertIn("wait_for_completion", argv[2])
        self.assertIn("schema_version':2", argv[2])
        self.assertIn("raw_prefix", argv[2])
        self.assertIn("time.monotonic()+900", argv[2])
        compile(argv[2], "<initializer-status>", "exec")

    def test_initializer_status_command_accepts_env_prefix_and_rejects_stale_container(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            created = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
            docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json,os,sys\n"
                "args=sys.argv[1:]\n"
                "if args and args[0]=='compose':\n"
                " if 'config' in args and '--format' in args: print(json.dumps({'services': {'setup': {'environment': {'SYNTHETIC': '$$literal'}}}}))\n"
                " elif 'config' in args:\n"
                "  if '-' not in args or '--no-interpolate' in args: print('setup ' + 'c' * 64)\n"
                "  else:\n"
                "   resolved=json.load(sys.stdin)\n"
                "   assert resolved['services']['setup']['environment']['SYNTHETIC']=='$$literal'\n"
                "   print(os.environ.get('HASH_OUTPUT', 'setup ' + 'a' * 64))\n"
                " elif 'images' in args: print(os.environ.get('IMAGE_OUTPUT', 'b' * 64))\n"
                " elif 'ps' in args: print('' if os.environ.get('NO_CONTAINER') else 'container-1')\n"
                " else: raise SystemExit(2)\n"
                "elif args and args[0]=='inspect':\n"
                f" print(json.dumps({{'Created': {created!r}, 'Image': 'sha256:' + 'b' * 64, "
                "'Config': {'Labels': {'com.docker.compose.project': os.environ.get('PROJECT_LABEL', 'example'), "
                "'com.docker.compose.service': os.environ.get('SERVICE_LABEL', 'setup'), "
                "'com.docker.compose.config-hash': os.environ.get('CONFIG_HASH_LABEL', 'a' * 64)}}, "
                "'State': {'Status': os.environ.get('CONTAINER_STATUS', 'exited'), 'ExitCode': 0}}))\n"
                "else: raise SystemExit(2)\n"
            )
            docker.chmod(0o755)
            prefix = (
                "SANDBOX_HOST_ENV_FILE=/tmp/example.env "
                "docker compose -p example -f compose.yml"
            )
            marker = root / "initializer-started-at"
            marker.write_text(str(time.time() - 120))
            command = hosting_cmd._initializer_status_command(
                prefix, "setup", marker_path=str(marker),
            )
            argv = shlex.split(command)
            argv[0] = sys.executable
            from tests.subprocess_support import synthetic_environment
            environment = synthetic_environment({
                "PATH": str(root) + os.pathsep + os.defpath,
            })
            result = subprocess.run(
                argv, capture_output=True, text=True, check=False, env=environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "schema_version": 2, "status": "succeeded", "reason": None,
            })

            # Real Compose emits a service-prefixed hash and a bare image ID.
            # Accept equivalent full identities, never wrong services or digests.
            cases = [
                ({"HASH_OUTPUT": "a" * 64}, "succeeded", None),
                ({"IMAGE_OUTPUT": "sha256:" + "b" * 64}, "succeeded", None),
                ({"HASH_OUTPUT": "other " + "a" * 64}, "foreign", "compose_config_hash_invalid"),
                ({"HASH_OUTPUT": "setup " + "c" * 64}, "foreign", "config_hash_label_mismatch"),
                ({"HASH_OUTPUT": "setup " + "a" * 64 + " extra"}, "foreign", "compose_config_hash_invalid"),
                ({"HASH_OUTPUT": "setup " + "a" * 64 + "\nother " + "a" * 64}, "foreign", "compose_config_hash_invalid"),
                ({"IMAGE_OUTPUT": "c" * 64}, "foreign", "container_image_identity_mismatch"),
                ({"IMAGE_OUTPUT": "b" * 12}, "foreign", "expected_image_identity_invalid"),
                ({"IMAGE_OUTPUT": "sha512:" + "b" * 64}, "foreign", "expected_image_identity_invalid"),
                ({"IMAGE_OUTPUT": "b" * 64 + "\n" + "b" * 64}, "foreign", "image_identity_unavailable"),
                ({"PROJECT_LABEL": "wrong"}, "foreign", "project_label_mismatch"),
                ({"SERVICE_LABEL": "wrong"}, "foreign", "service_label_mismatch"),
                ({"CONFIG_HASH_LABEL": "c" * 64}, "foreign", "config_hash_label_mismatch"),
            ]
            for overrides, expected, expected_reason in cases:
                with self.subTest(overrides=overrides):
                    variant = run_test_process(
                        argv, capture_output=True, text=True, check=False,
                        env={
                            "PATH": str(root) + os.pathsep + os.defpath,
                            **overrides,
                        },
                    )
                    self.assertEqual(variant.returncode, 0, variant.stderr)
                    receipt = json.loads(variant.stdout)
                    self.assertEqual(receipt["status"], expected)
                    self.assertEqual(receipt["reason"], expected_reason)

            stale = hosting_cmd._initializer_status_command(
                prefix, "setup", not_before=time.time() + 5,
            )
            stale_argv = shlex.split(stale)
            stale_argv[0] = sys.executable
            stale_result = subprocess.run(
                stale_argv, capture_output=True, text=True, check=False, env=environment,
            )
            self.assertEqual(stale_result.returncode, 0, stale_result.stderr)
            self.assertEqual(json.loads(stale_result.stdout), {
                "schema_version": 2, "status": "foreign",
                "reason": "container_precedes_apply",
            })

            absent = hosting_cmd._initializer_status_command(
                "NO_CONTAINER=1 " + prefix, "setup", not_before=time.time() - 120,
            )
            absent_argv = shlex.split(absent)
            absent_argv[0] = sys.executable
            absent_result = subprocess.run(
                absent_argv, capture_output=True, text=True, check=False, env=environment,
            )
            self.assertEqual(absent_result.returncode, 0, absent_result.stderr)
            self.assertEqual(json.loads(absent_result.stdout), {
                "schema_version": 2, "status": "absent", "reason": None,
            })

            running = hosting_cmd._initializer_status_command(
                prefix, "setup", marker_path=str(marker), wait_for_completion=False,
            )
            running_argv = shlex.split(running)
            running_argv[0] = sys.executable
            running_result = run_test_process(
                running_argv, capture_output=True, text=True, check=False,
                env={"PATH": str(root) + os.pathsep + os.defpath,
                     "CONTAINER_STATUS": "running"},
            )
            self.assertEqual(running_result.returncode, 0, running_result.stderr)
            self.assertEqual(json.loads(running_result.stdout), {
                "schema_version": 2, "status": "running",
                "reason": "container_still_running",
            })

    @patch("sandbox.commands.hosting._remote_checked")
    def test_initializer_dependency_status_refuses_malformed_receipt(self, remote_checked):
        remote_checked.return_value = '{"schema_version":1,"status":"unknown"}'
        with self.assertRaisesRegex(RuntimeError, "initializer setup proof was malformed"):
            hosting_cmd._initializer_dependency_status({}, "docker compose", "setup")

    @patch("sandbox.commands.hosting._remote_checked")
    def test_initializer_dependency_evidence_accepts_legacy_and_closed_v2(self, remote_checked):
        remote_checked.return_value = '{"schema_version":1,"status":"succeeded"}'
        self.assertEqual(hosting_cmd._initializer_dependency_evidence(
            {}, "docker compose", "setup"), {"status": "succeeded", "reason": None})

        remote_checked.return_value = json.dumps({
            "schema_version": 2, "status": "foreign",
            "reason": "config_hash_label_mismatch",
        })
        self.assertEqual(hosting_cmd._initializer_dependency_evidence(
            {}, "docker compose", "setup", wait_for_completion=False), {
                "status": "foreign", "reason": "config_hash_label_mismatch",
            })
        self.assertEqual(remote_checked.call_args.kwargs["timeout"], 60)

        remote_checked.return_value = json.dumps({
            "schema_version": 2, "status": "foreign", "reason": "raw-label-value",
        })
        with self.assertRaisesRegex(RuntimeError, "initializer setup proof was malformed"):
            hosting_cmd._initializer_dependency_evidence({}, "docker compose", "setup")

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_a_busy_publish_lock_is_busy_only_before_the_route_moved(self, remote_checked, _write):
        # Fable review 2 (re-check S1): once a blue-green side serves, the runtime
        # has changed, so a busy base up is an ordinary recreate failure.
        from sandbox.hosting import ports
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)

        def checked(entry, command, timeout=180, **kwargs):
            if kwargs.get("log_phase") == "compose_recreate":
                raise hosting_cmd.HostRemoteCommandFailed("", phase="compose_recreate",
                                                          exit_code=ports.LOCK_BUSY_EXIT)
            return ""
        remote_checked.side_effect = checked
        with self.assertRaises(hosting_cmd.HostComposePublishBusy):
            hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", _observed_runtime())
        side = Mock(serving=True, strategy="auto")
        side.start.return_value = True
        side.base_up_command.return_value = "docker compose up -d web"
        with self.assertRaises(hosting_cmd.HostRemoteCommandFailed) as raised:
            hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", _observed_runtime(),
                                     side_load=side)
        self.assertNotIsInstance(raised.exception, hosting_cmd.HostComposePublishBusy)
        self.assertEqual(raised.exception.phase, "compose_recreate")
        recreate = [call for call in remote_checked.call_args_list
                    if call.kwargs.get("log_phase") == "compose_recreate"][-1]
        budget = int(validated["compose"].get("build_timeout_seconds", 900))
        self.assertEqual(recreate.kwargs["timeout"], budget + hosting_cmd._compose_publish_lock_wait(validated))

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_background_services_are_recreated_and_started_with_web(self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080", "container_port: 8080\n      background_services: [worker]"
            ))
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        everything = [call.args[1] for call in remote_checked.call_args_list]
        self.assertIn(" record ", everything[2])
        self.assertTrue(everything[2].endswith(" web worker; } 2>/dev/null || echo 'built image record skipped'"))
        commands = [command for command in everything if "/built-images" not in command]
        self.assertTrue(commands[0].endswith(" build --with-dependencies web worker"))
        self.assertIn("up -d --no-build --force-recreate --always-recreate-deps --renew-anon-volumes --remove-orphans web worker", commands[1])
        # The recreating up runs under the compose-publish lock, never the edge locks.
        self.assertIn('"%s"' % hosting_cmd._COMPOSE_PUBLISH_LOCK_PATH, commands[1])
        self.assertNotIn(hosting_cmd._CADDY_LOCK_PATH, commands[1])
        self.assertTrue(commands[-1].endswith("up -d --no-deps web worker"))

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._preflight_no_build_images")
    @patch("sandbox.commands.hosting._build_checked")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_build_false_deploys_without_rebuilding_any_image(
            self, remote_checked, build_checked, preflight, _write):
        with self._write(_manifest()) as directory:
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080",
                "container_port: 8080\n      build: false\n"
                "      background_services: [worker]\n      init_services: [setup]",
            ))
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        remote_checked.return_value = '{"schema_version":1,"status":"absent"}'
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        commands = [call.args[1] for call in remote_checked.call_args_list]
        preflight.assert_called_once()
        self.assertEqual(preflight.call_args.args[2], ["web", "worker", "setup"])
        build_checked.assert_not_called()
        self.assertNotIn("--build", "\n".join(commands))
        self.assertTrue(all(
            "--no-build" in command
            for command in commands
            if " up -d" in command or " run --rm " in command
        ))
        self.assertIn(
            "up -d --no-build --force-recreate --always-recreate-deps --renew-anon-volumes "
            "--remove-orphans web worker",
            next(command for command in commands if " up -d" in command),
        )
        self.assertFalse(any(command.endswith(" build --with-dependencies setup") for command in commands))
        self.assertTrue(any(
            command.endswith("run --rm --pull never --no-build setup")
            for command in commands
        ))

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._preflight_no_build_images")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_build_false_preflight_fails_before_active_compose_mutation(
            self, remote_checked, preflight, _write):
        with self._write(_manifest().replace(
            "container_port: 8080", "container_port: 8080\n      build: false",
        )) as directory:
            validated = hosting.validate_manifest(directory)
        preflight.side_effect = RuntimeError(
            "no-build image preflight failed: web has no explicit existing image"
        )
        runtime = _observed_runtime()

        with self.assertRaisesRegex(RuntimeError, "no-build image preflight failed"):
            hosting_cmd._run_compose(
                {}, validated, "/srv/example", "/srv/runtime", runtime,
            )

        # Only the image claim ran, and it ran before the preflight (decision 0009).
        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertIn(" claim ", commands[0])
        self.assertIn("/srv/runtime/built-images", commands[0])

    @patch("sandbox.commands.hosting._remote_checked")
    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._preflight_no_build_images")
    @patch("sandbox.commands.hosting._record_built_images")
    def test_build_false_local_images_forwards_delivered_ids_to_claim(
            self, record_built, _preflight, _write, _remote):
        with self._write(_manifest().replace(
            "container_port: 8080", "container_port: 8080\n      build: false",
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        delivered = {"app/web:1": "sha256:" + "a" * 64}

        with patch("sandbox.commands.hosting._run_locked_compose_up"):
            hosting_cmd._run_compose(
                {}, validated, "/srv/example", "/srv/runtime", runtime,
                local_images_verified=True, local_images_delivered=delivered,
            )
            hosting_cmd._run_compose(
                {}, validated, "/srv/example", "/srv/runtime", runtime,
            )

        self.assertEqual(record_built.call_args_list[0].kwargs["mode"], "claim")
        self.assertEqual(record_built.call_args_list[0].kwargs["recorded_images"], delivered)
        self.assertEqual(record_built.call_args_list[1].kwargs["mode"], "claim")
        self.assertIsNone(record_built.call_args_list[1].kwargs["recorded_images"])

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._preflight_no_build_images")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_build_false_targeted_convergence_keeps_hard_no_build(
            self, remote_checked, preflight, _write):
        with self._write(_manifest().replace(
            "container_port: 8080", "container_port: 8080\n      build: false",
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()

        hosting_cmd._run_compose(
            {}, validated, "/srv/example", "/srv/runtime", runtime,
            force_recreate=False,
            runtime_convergence_proof={
                "requested_revision": "a" * 40,
                "recorded_revision": "a" * 40,
                "observed_runtime_revision": "a" * 40,
                "requested_config_digest": "sha256:digest",
                "recorded_config_digest": "sha256:digest",
                "topology_state": "ready",
                "health_state": "ready",
                "source_revision_state": "ready",
            },
        )

        preflight.assert_called_once()
        compose_calls = [call for call in remote_checked.call_args_list
                         if "/built-images" not in call.args[1]]
        self.assertTrue(all("--no-build" in call.args[1] for call in compose_calls))
        self.assertFalse(any("--build" in call.args[1] for call in compose_calls))

    def test_no_build_image_preflight_checks_explicit_images_for_all_services(self):
        command = hosting_cmd._no_build_image_preflight_command(
            "docker compose -p example -f compose.yml", ["web", "worker", "setup"],
        )

        self.assertIn("config --format json", command)
        self.assertIn("docker", command)
        self.assertIn("image", command)
        self.assertIn("inspect", command)
        self.assertIn("web", command)
        self.assertIn("worker", command)
        self.assertIn("setup", command)
        self.assertIn("no-build image preflight failed", command)

    def test_no_build_image_preflight_fails_closed_and_accepts_existing_images(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = Path(directory) / "docker"
            docker.write_text(
                f"#!{sys.executable}\n"
                "import json,sys\n"
                "args=sys.argv[1:]\n"
                "if args[:1] == ['compose']:\n"
                " mode=args[args.index('-p')+1]\n"
                " image=None if mode == 'no-explicit' else "
                "('missing:latest' if mode == 'missing-local' else 'present:latest')\n"
                " service={'build': {'context': '.'}}\n"
                " if image is not None: service['image']=image\n"
                " if mode == 'pull-build': service['pull_policy']='build'\n"
                " padding=70000 if mode == 'large-valid' else "
                "(1048576 if mode == 'oversized' else 0)\n"
                " print(json.dumps({'services': {name: dict(service) for name in "
                "('web','worker','setup')}, 'x-padding': 'x' * padding}))\n"
                " raise SystemExit(0)\n"
                "if args[:2] == ['image','inspect'] and args[-1] == 'present:latest':\n"
                " print('sha256:present')\n"
                " raise SystemExit(0)\n"
                "raise SystemExit(1)\n"
            )
            docker.chmod(0o700)
            results = {}
            for mode in (
                    "no-explicit", "missing-local", "pull-build", "ready", "large-valid", "oversized"):
                command = hosting_cmd._no_build_image_preflight_command(
                    f"docker compose -p {mode} -f compose.yml",
                    ["web", "worker", "setup"],
                )
                argv = shlex.split(command)
                argv[0] = sys.executable
                results[mode] = run_test_process(
                    argv, env={"PATH": directory}, capture_output=True, text=True,
                    check=False, timeout=5,
                )

        self.assertNotEqual(results["no-explicit"].returncode, 0)
        self.assertNotEqual(results["missing-local"].returncode, 0)
        self.assertNotEqual(results["pull-build"].returncode, 0)
        self.assertEqual(results["ready"].returncode, 0)
        self.assertEqual(json.loads(results["ready"].stdout), {"ok": True, "services": 3})
        self.assertEqual(results["large-valid"].returncode, 0)
        self.assertNotEqual(results["oversized"].returncode, 0)

    def test_build_context_probe_warns_only_for_large_unignored_top_level_dirs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (".pnpm-store", "node_modules", "src", ".next"):
                (root / name).mkdir()
            (root / ".pnpm-store" / "blob").write_bytes(b"x" * 3 * 1024 * 1024)
            (root / "node_modules" / "blob").write_bytes(b"x" * 3 * 1024 * 1024)
            (root / ".next" / "blob").write_bytes(b"x" * 3 * 1024 * 1024)
            (root / "src" / "app.py").write_text("print(1)\n")
            (root / ".dockerignore").write_text("# deps\n/node_modules/\n**/.next\n!keep\n")
            before = sorted(p.name for p in root.iterdir())
            command = hosting_cmd._build_context_probe_command(directory, threshold_mb=1)
            self.assertTrue(command.endswith("|| true"))
            with tempfile.TemporaryDirectory() as shims:
                shim = Path(shims) / "timeout"
                shim.write_text("#!/bin/sh\nshift 3\nexec \"$@\"\n")
                shim.chmod(0o700)
                (Path(shims) / "python3").symlink_to(sys.executable)
                result = run_test_process(
                    ["sh", "-c", command], capture_output=True, text=True, check=False,
                    timeout=30, env={"PATH": shims + os.pathsep + os.defpath})
            after = sorted(p.name for p in root.iterdir())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, after)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertIn("build context warning", lines[0])
        self.assertIn(".pnpm-store/", lines[0])
        self.assertIn(".dockerignore", lines[0])

    def test_build_context_probe_is_silent_for_missing_or_small_context(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "src").mkdir()
            for target in (directory, str(Path(directory) / "absent")):
                result = run_test_process(
                    ["sh", "-c", hosting_cmd._build_context_probe_command(target)],
                    capture_output=True, text=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_build_apply_runs_context_probe_before_build_and_no_build_skips_it(
            self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        build_command = next(call.args[1] for call in remote_checked.call_args_list
                             if "/built-images" not in call.args[1])
        probe = hosting_cmd._build_context_probe_command("/srv/example")
        self.assertTrue(build_command.startswith(probe + "; "))
        self.assertTrue(build_command.endswith(" build --with-dependencies web"))

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_default_compose_apply_requests_a_fresh_build(self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        everything = [call.args[1] for call in remote_checked.call_args_list]
        # The build is preceded by claiming its tags and followed by recording its image ids.
        self.assertIn(" pending ", everything[0])
        self.assertIn("/srv/runtime/built-images", everything[0])
        self.assertTrue(everything[0].endswith(" web; } 2>/dev/null || echo 'built image record skipped'"))
        self.assertTrue(everything[1].endswith(" build --with-dependencies web"))
        self.assertIn(" record ", everything[2])
        self.assertEqual(remote_checked.call_args_list[1].kwargs["log_phase"], "compose_build")
        commands = [command for command in everything if "/built-images" not in command]
        self.assertTrue(commands[0].endswith(" build --with-dependencies web"))
        self.assertIn("up -d --no-build --force-recreate", commands[1])

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_current_config_uses_targeted_idempotent_compose_convergence(
            self, remote_checked, _write):
        with self._write(_manifest().replace(
            "      service: web\n",
            "      service: web\n      init_services: [migrate]\n",
        )) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()

        hosting_cmd._run_compose(
            {}, validated, "/srv/example", "/srv/runtime", runtime,
            force_recreate=False,
            runtime_convergence_proof={
                "requested_revision": "a" * 40,
                "recorded_revision": "a" * 40,
                "observed_runtime_revision": "a" * 40,
                "requested_config_digest": "sha256:digest",
                "recorded_config_digest": "sha256:digest",
                "topology_state": "ready",
                "health_state": "ready",
                "source_revision_state": "ready",
            },
        )

        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertTrue(any("up -d --remove-orphans web" in command for command in commands))
        self.assertFalse(any("--force-recreate" in command for command in commands))
        self.assertFalse(any("--renew-anon-volumes" in command for command in commands))
        self.assertFalse(any("run --rm migrate" in command for command in commands))

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_targeted_compose_refuses_without_exact_runtime_proof(self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()

        with self.assertRaisesRegex(RuntimeError, "requires exact source, config, and topology"):
            hosting_cmd._run_compose(
                {}, validated, "/srv/example", "/srv/runtime", runtime,
                force_recreate=False,
            )

        remote_checked.assert_not_called()

    @patch("sandbox.commands.hosting.remote.ssh_stream")
    def test_logged_remote_commands_use_stream_transport(self, ssh_stream):
        ssh_stream.return_value = subprocess.CompletedProcess(
            [], 0, stdout="remote output\n", stderr="",
        )
        lines = []
        callback = lines.append
        output = hosting_cmd._remote_checked(
            {}, "printf output", timeout=42, progress=callback,
            log_path="/srv/runtime/apply.log",
        )
        self.assertEqual(output, "remote output\n")
        ssh_stream.assert_called_once()
        self.assertIn("tee -a", ssh_stream.call_args.args[1])
        self.assertEqual(ssh_stream.call_args.kwargs["timeout"], 42)
        self.assertEqual(ssh_stream.call_args.kwargs["on_line"], callback)

    def test_apply_log_entries_record_named_timestamped_phase_and_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "apply.log")
            command = hosting_cmd._logged_remote_command(
                "printf '%s\\n' 'safe synthetic payload'", path,
                phase="compose_recreate",
            )
            result = run_test_process(
                ("sh", "-c", command), capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = Path(path).read_text().splitlines()
            self.assertIn("[Sandbox] apply phase=compose_recreate event=started at=", lines[0])
            self.assertTrue(lines[0].endswith("Z"))
            self.assertEqual(lines[1], "safe synthetic payload")
            self.assertIn("[Sandbox] apply phase=compose_recreate event=finished at=", lines[2])
            self.assertTrue(lines[2].endswith("exit=0"))

            failed = hosting_cmd._logged_remote_command("false", path, phase="initializer_run")
            failure = run_test_process(
                ("sh", "-c", failed), capture_output=True, text=True, check=False,
            )
            self.assertEqual(failure.returncode, 1)
            self.assertIn("phase=initializer_run event=finished", Path(path).read_text())
            self.assertTrue(Path(path).read_text().rstrip().endswith("exit=1"))

        with self.assertRaisesRegex(ValueError, "invalid apply-log phase"):
            hosting_cmd._logged_remote_command("true", "/tmp/apply.log", phase="bad;phase")

    def test_log_read_allows_a_split_utf8_character_at_the_byte_limit(self):
        with patch.object(hosting_cmd.remote, "ssh_run", return_value=subprocess.CompletedProcess(
                "logs", 0, b"\x80\x80\nready\n", b"")) as run:
            text = hosting_cmd._remote_checked({}, "logs", private_output=True)
        self.assertEqual(run.call_args.kwargs["input_data"], b"")
        self.assertTrue(text.endswith("\nready\n"))

    def test_log_read_failure_never_includes_partial_output(self):
        for failure in (subprocess.TimeoutExpired("logs", 60, b"sentinel", b"sentinel"),
                        subprocess.CompletedProcess("logs", 1, "sentinel", "sentinel"),
                        subprocess.CompletedProcess("logs", 255, "sentinel", "sentinel")):
            with patch.object(hosting_cmd.remote, "ssh_run") as run:
                if isinstance(failure, Exception):
                    run.side_effect = failure
                else:
                    run.return_value = failure
                with self.assertRaises(RuntimeError) as exc:
                    hosting_cmd._remote_checked({}, "logs", private_output=True)
                self.assertNotIn("sentinel", str(exc.exception))

    def test_apply_log_read_reports_absent_file_without_generic_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            existing = Path(directory) / "apply.log"
            existing.write_text("phase one\nphase two\nphase three\n")
            read = run_test_process(
                ("sh", "-c", hosting_cmd._host_apply_log_read_command(str(existing), 2)),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(read.returncode, 0, read.stderr)
            self.assertEqual(read.stdout, "phase one\nphase two\nphase three\n")

            missing = Path(directory) / "missing.log"
            absent = run_test_process(
                ("sh", "-c", hosting_cmd._host_apply_log_read_command(str(missing), 2)),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(absent.returncode, 44)
            self.assertIn("apply log unavailable: protected file is absent or unreadable", absent.stderr)

        with self.assertRaisesRegex(hosting.HostingError, "--lines"):
            hosting_cmd._host_apply_log_read_command("/tmp/apply.log", True)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_compose_progress_is_phase_visible_and_log_is_forwarded(self, remote_checked, _write):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        progress = []
        hosting_cmd._run_compose(
            {}, validated, "/srv/example", "/srv/runtime", runtime,
            progress.append, "/srv/runtime/apply.log",
        )
        self.assertEqual(progress, [
            "Compose build/recreate started (timeout 900s; build=enabled)",
            "Compose build/recreate completed",
        ])
        build_call = next(
            call for call in remote_checked.call_args_list
            if call.args[1].endswith(" build --with-dependencies web")
        )
        self.assertEqual(build_call.kwargs["log_path"], "/srv/runtime/apply.log")

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_nonzero_remote_exit_is_a_typed_known_failure(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess(
            "cmd", 17, stdout="", stderr="step 1\nERROR: failed to solve: exit code 1\n")
        with self.assertRaises(hosting_cmd.HostRemoteCommandFailed) as caught:
            hosting_cmd._remote_checked({}, "docker compose build web", log_phase="compose_build")
        self.assertEqual(caught.exception.exit_code, 17)
        self.assertEqual(caught.exception.phase, "compose_build")
        self.assertIn("compose_build", hosting_cmd._PRE_EFFECT_PHASES)
        self.assertNotIn("compose_recreate", hosting_cmd._PRE_EFFECT_PHASES)
        self.assertIn("failed to solve", str(caught.exception))

    _MEMINFO = "mem MemTotal 4028000\nmem MemAvailable 81000\nmem SwapFree 0\n"

    def _killed_apply(self, probe_stdout=None, probe_exc=None, *, tail="",
                      phase="compose_build", log_path=None,
                      command="docker compose build web"):
        killed = subprocess.CompletedProcess("cmd", 137, stdout="", stderr=tail or "Killed\n")
        probe = (subprocess.CompletedProcess("probe", 0, stdout=probe_stdout or "", stderr="")
                 if probe_exc is None else probe_exc)
        calls = []

        def fake(entry, command, timeout=None, **kwargs):
            calls.append((command, timeout))
            if len(calls) == 1:
                return killed
            if len(calls) == 2:
                if isinstance(probe, BaseException):
                    raise probe
                return probe
            return subprocess.CompletedProcess("log", 0, stdout="", stderr="")

        with patch("sandbox.commands.hosting.remote.ssh_run", side_effect=fake), \
                patch("sandbox.commands.hosting.remote.ssh_stream", side_effect=fake):
            with self.assertRaises(hosting_cmd.HostRemoteCommandFailed) as caught:
                hosting_cmd._remote_checked({}, command,
                                            log_phase=phase, log_path=log_path)
        return caught.exception, calls

    def test_kill_classified_as_container_oom_from_docker_state(self):
        error, calls = self._killed_apply(
            "oom_container web-1\nkernel_source journal\nkernel_oom 0\n" + self._MEMINFO)
        self.assertEqual(error.exit_code, 137)
        self.assertEqual(error.kill_evidence["classification"], "container_oom")
        self.assertEqual(error.kill_evidence["oom_containers"], ["web-1"])
        self.assertEqual(error.kill_evidence["memory_kb"]["MemAvailable"], 81000)
        self.assertIn("kill_classification=container_oom", str(error))
        self.assertIn("MemAvailable=81000kB", str(error))
        probe_command, probe_timeout = calls[1]
        self.assertTrue(probe_command.startswith("timeout "))
        self.assertLessEqual(probe_timeout, 60)
        import re
        self.assertIsNone(re.search(
            r"(^|[\s;|(])(rm|kill|pkill|sudo|restart|prune|stop|env)\s", probe_command))
        self.assertNotIn(">", probe_command.replace("2>/dev/null", ""))

    def test_kill_probe_inspects_only_this_compose_project(self):
        _, calls = self._killed_apply(
            "kernel_source unavailable\n" + self._MEMINFO,
            command="docker compose -p sandbox-host-acme-dev build web")
        self.assertTrue(calls[1][0].endswith(" kill-probe sandbox-host-acme-dev"))
        self.assertIn("label=com.docker.compose.project=$1", calls[1][0])
        _, calls = self._killed_apply("kernel_source unavailable\n" + self._MEMINFO)
        self.assertTrue(calls[1][0].endswith(" kill-probe ''"))

    def test_kill_classified_as_container_oom_from_build_output_tail(self):
        error, _ = self._killed_apply(
            "kernel_source journal\nkernel_oom 0\n" + self._MEMINFO,
            tail="#12 ERROR: process did not complete: signal: killed (out of memory)\n")
        self.assertEqual(error.kill_evidence["classification"], "container_oom")

    def test_kill_classified_as_host_memory_pressure_from_kernel_log(self):
        error, _ = self._killed_apply(
            "kernel_source dmesg\nkernel_oom 3\n" + self._MEMINFO)
        self.assertEqual(error.kill_evidence["classification"], "host_memory_pressure")
        self.assertEqual(error.kill_evidence["kernel_source"], "dmesg")

    def test_kill_without_oom_evidence_stays_process_killed(self):
        error, _ = self._killed_apply("kernel_source unavailable\n" + self._MEMINFO)
        self.assertEqual(error.kill_evidence["classification"], "process_killed")
        self.assertEqual(error.kill_evidence["kernel_source"], "unavailable")

    def test_kill_probe_failure_reports_classification_unavailable(self):
        for failure in (subprocess.TimeoutExpired("probe", 30), OSError("boom"),
                        subprocess.CompletedProcess("probe", 1, stdout="", stderr="x")):
            error, _ = self._killed_apply(probe_exc=failure if isinstance(failure, BaseException) else None,
                                          probe_stdout=None) if isinstance(failure, BaseException) \
                else self._killed_apply_with_result(failure)
            self.assertEqual(error.exit_code, 137)
            self.assertEqual(error.kill_evidence["classification"], "classification_unavailable")
            self.assertIn("kill_classification=classification_unavailable", str(error))

    def _killed_apply_with_result(self, result):
        killed = subprocess.CompletedProcess("cmd", 137, stdout="", stderr="Killed\n")
        with patch("sandbox.commands.hosting.remote.ssh_run",
                   side_effect=[killed, result]):
            with self.assertRaises(hosting_cmd.HostRemoteCommandFailed) as caught:
                hosting_cmd._remote_checked({}, "docker compose build web",
                                            log_phase="compose_build")
        return caught.exception, None

    def test_kill_classification_is_appended_to_apply_log(self):
        error, calls = self._killed_apply(
            "kernel_source journal\nkernel_oom 1\n" + self._MEMINFO,
            log_path="/srv/runtime/apply.log")
        self.assertEqual(error.kill_evidence["classification"], "host_memory_pressure")
        self.assertEqual(len(calls), 3)
        self.assertIn("event=kill_classification", calls[2][0])
        self.assertIn("/srv/runtime/apply.log", calls[2][0])

    def test_untracked_phase_and_non_kill_exit_skip_the_probe(self):
        error, calls = self._killed_apply("", phase="unclassified")
        self.assertIsNone(error.kill_evidence)
        self.assertEqual(len(calls), 1)

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_ssh_transport_loss_is_not_a_known_failure(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess(
            "cmd", 255, stdout="#49 [web] resolving provenance\n", stderr="")
        with self.assertRaises(RuntimeError) as caught:
            hosting_cmd._remote_checked({}, "docker compose build web", log_phase="compose_build")
        self.assertNotIsInstance(caught.exception, hosting_cmd.HostRemoteCommandFailed)
        self.assertIn("SSH connection lost during remote phase compose_build", str(caught.exception))

    @patch("sandbox.commands.hosting._observe_host_runtime")
    def test_apply_rejects_a_stale_running_service_revision(self, observe):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        observe.return_value = _ready_observation("b" * 40)
        with self.assertRaisesRegex(RuntimeError, "source revision check failed"):
            hosting_cmd._verify_remote_derived_environment(
                {}, validated, "/srv/source", "/srv/runtime", "a" * 40,
            )
        observe.assert_called_once()

    @patch("sandbox.commands.hosting._observe_host_runtime")
    def test_apply_revision_probe_is_bundled_with_compose_observation(self, observe):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        revision = "a" * 40
        observe.return_value = _ready_observation(revision)

        hosting_cmd._verify_remote_derived_environment(
            {}, validated, "/srv/source", "/srv/runtime", revision,
            progress=lambda _line: None, log_path="/srv/runtime/apply.log",
        )

        self.assertEqual(observe.call_count, 1)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_build_timeout_is_used_for_compose_build_steps(self, remote_checked, _write):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      build_timeout_seconds: 2400\n"
            "      init_services: [setup]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        runtime = _observed_runtime()
        remote_checked.return_value = '{"schema_version":1,"status":"absent"}'
        hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", runtime)
        build_calls = [call for call in remote_checked.call_args_list
                       if "--force-recreate" in call.args[1]
                       or " build --with-dependencies setup" in call.args[1]]
        self.assertGreaterEqual(len(build_calls), 2)
        # The recreating up also gets its wait for the compose-publish lock.
        wait = hosting_cmd._compose_publish_lock_wait(validated)
        self.assertTrue(all(call.kwargs.get("timeout") ==
                            (2400 + wait if "--force-recreate" in call.args[1] else 2400)
                            for call in build_calls))

    def test_build_defaults_to_true_and_rejects_a_non_boolean(self):
        with self._write(_manifest()) as directory:
            self.assertTrue(hosting.validate_manifest(directory)["compose"]["build"])
            manifest = Path(directory) / "sandbox.hosting.yml"
            manifest.write_text(manifest.read_text().replace(
                "container_port: 8080", "container_port: 8080\n      build: cached"
            ))
            with self.assertRaisesRegex(hosting.HostingError, "compose.build must be true or false"):
                hosting.validate_manifest(directory)

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_health_retains_remote_retry_phases(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "schema_version": 1, "complete": True, "status": 200,
            "phases": [
                {"phase": "health", "state": "pending", "attempt": 1},
                {"phase": "health", "state": "ready", "attempt": 2},
            ],
        }), stderr="")
        runtime = {
            "loopback_port": 18001,
            "healthcheck": {"path": "/api/health", "statuses": [200]},
        }

        receipt = hosting_cmd._verify_remote_health({}, runtime)

        self.assertEqual(ssh_run.call_count, 1)
        self.assertEqual(receipt["phases"][0]["state"], "pending")

    def test_healthcheck_deadline_seconds_validation_and_intent_digest(self):
        with self._write(_manifest()) as directory:
            base_validated = hosting.validate_manifest(directory)
            self.assertNotIn("deadline_seconds", base_validated["healthcheck"])
            base_intent_digest = hosting_cmd._nonsecret_host_intent(base_validated)

            manifest_path = Path(directory) / "sandbox.hosting.yml"
            original_text = manifest_path.read_text()

            # Configured valid deadline propagates and changes intent digest
            manifest_path.write_text(original_text.replace(
                "statuses: [200, 399]", "statuses: [200, 399]\n      deadline_seconds: 150"
            ))
            configured_validated = hosting.validate_manifest(directory)
            self.assertEqual(configured_validated["healthcheck"]["deadline_seconds"], 150)
            self.assertNotEqual(hosting_cmd._nonsecret_host_intent(configured_validated), base_intent_digest)

            # Revert: intent digest of a manifest without the field is unchanged
            manifest_path.write_text(original_text)
            reverted_validated = hosting.validate_manifest(directory)
            self.assertEqual(hosting_cmd._nonsecret_host_intent(reverted_validated), base_intent_digest)

            # Refuse 59, 601, string, True
            for bad_val in (59, 601, "120", True):
                val_repr = "true" if bad_val is True else (f'"{bad_val}"' if isinstance(bad_val, str) else str(bad_val))
                manifest_path.write_text(original_text.replace(
                    "statuses: [200, 399]", f"statuses: [200, 399]\n      deadline_seconds: {val_repr}"
                ))
                with self.subTest(bad_val=bad_val):
                    with self.assertRaisesRegex(
                        hosting.HostingError,
                        "healthcheck.deadline_seconds must be an integer between 60 and 600",
                    ):
                        hosting.validate_manifest(directory)

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_health_default_deadline_and_timeout(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "schema_version": 1, "complete": True, "status": 200, "phases": [],
        }), stderr="")
        runtime = {
            "loopback_port": 18001,
            "healthcheck": {"path": "/api/health", "statuses": [200]},
        }
        hosting_cmd._verify_remote_health({}, runtime)
        self.assertEqual(ssh_run.call_count, 1)
        self.assertEqual(ssh_run.call_args.kwargs.get("timeout"), 65)
        cmd_args = shlex.split(ssh_run.call_args.args[1])
        payload = json.loads(base64.b64decode(cmd_args[-1]).decode())
        self.assertEqual(payload["deadline"], 60)

        # On failure, failure message mentions 60 seconds
        ssh_run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "schema_version": 1, "complete": False, "status": None, "phases": [],
        }), stderr="")
        with self.assertRaisesRegex(RuntimeError, "within 60 seconds"):
            hosting_cmd._verify_remote_health({}, runtime)

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_health_configured_deadline_and_timeout(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "schema_version": 1, "complete": True, "status": 200, "phases": [],
        }), stderr="")
        runtime = {
            "loopback_port": 18001,
            "healthcheck": {"path": "/api/health", "statuses": [200], "deadline_seconds": 150},
        }
        hosting_cmd._verify_remote_health({}, runtime)
        self.assertEqual(ssh_run.call_count, 1)
        self.assertEqual(ssh_run.call_args.kwargs.get("timeout"), 155)
        cmd_args = shlex.split(ssh_run.call_args.args[1])
        payload = json.loads(base64.b64decode(cmd_args[-1]).decode())
        self.assertEqual(payload["deadline"], 150)

        # On failure, failure message mentions 150 seconds
        ssh_run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "schema_version": 1, "complete": False, "status": None, "phases": [],
        }), stderr="")
        with self.assertRaisesRegex(RuntimeError, "within 150 seconds"):
            hosting_cmd._verify_remote_health({}, runtime)

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_failure_reports_the_cause_not_the_build_progress(self, ssh_run):
        # Compose writes build progress to stderr, so the cause is at the tail.
        stderr = "\n".join(
            [f" Image sandbox-host-example-service-{index} Building " for index in range(400)]
            + ["target worker: failed to solve: could not resolve base image"]
        )
        ssh_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=stderr,
        )
        with self.assertRaises(RuntimeError) as raised:
            hosting_cmd._remote_checked({}, "docker compose up")
        message = str(raised.exception)
        self.assertIn("failed to solve: could not resolve base image", message)
        self.assertNotIn("Building", message)

    def test_remote_failure_keeps_the_tail_when_no_marker_matches(self):
        text = "\n".join(f"line {index}" for index in range(2000))
        message = hosting_cmd._remote_failure_message(text)
        self.assertTrue(message.startswith("... "))
        self.assertTrue(message.endswith("line 1999"))
        self.assertLessEqual(len(message), 2000)

    def test_remote_failure_falls_back_when_output_is_empty(self):
        self.assertEqual(hosting_cmd._remote_failure_message(""), "remote command failed")

    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_timeout_preserves_bounded_partial_output(self, ssh_run):
        ssh_run.side_effect = subprocess.TimeoutExpired(
            cmd=["ssh", "secret-target"], timeout=45,
            output="step 1\nstep 2\n",
            stderr="target worker: failed to solve: timeout\n",
        )

        with self.assertRaisesRegex(RuntimeError, "remote command timed out after 45 seconds") as raised:
            hosting_cmd._remote_checked({}, "docker compose build", timeout=45)

        self.assertIn("failed to solve: timeout", str(raised.exception))
        self.assertNotIn("secret-target", str(raised.exception))

    def test_host_status_reports_revision_and_bounded_service_health(self):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        state = {"version": 1, "hosts": {
            hosting.state_key("myvps", validated): {"commit": "a" * 40},
        }}
        observation = json.dumps({
            "schema_version": 1,
            "complete": True,
            "configured_services": ["web", "worker"],
            "rows": [
                {"Service": "web", "State": "running", "Health": "healthy"},
                {"Service": "worker", "State": "running", "Health": "unknown"},
            ],
            "revision_checks": [],
            "phases": [{"phase": "compose", "state": "complete"}],
        })
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_remote_checked", return_value=observation) as remote_checked:
            result = hosting_cmd._host_runtime_status(
                validated, {"provisioned": True}, "myvps", state,
            )
        self.assertEqual(result["deployed_revision"], "a" * 40)
        self.assertEqual(result["health"]["state"], "unverified")
        self.assertIn("unknown", result["health"]["reason"])
        self.assertEqual(remote_checked.call_count, 1)
        self.assertEqual([item["service"] for item in result["services"]], ["web", "worker"])
        self.assertEqual(result["topology"], {
            "state": "ready",
            "declared_services": ["web", "worker"],
            "compose_services": ["web", "worker"],
            "running_services": ["web", "worker"],
            "missing_from_compose": [],
            "missing_from_runtime": [],
        })

    def test_exact_observed_runtime_reconciles_a_stale_record_without_compose_reapply(self):
        revision = "7" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        state = {"version": 1, "hosts": {
            hosting.state_key("myvps", validated): {
                "requested_revision": revision,
                "staged_revision": revision,
                "config_digest": "digest-1",
                "source_state_clean": True,
                "source_state_identity": _clean_source_identity(),
                "source_state_identity_version": 2,
                "runtime": {"state": "pending"},
                "edge": {"state": "pending"},
            },
        }}
        observation = {
            "complete": True,
            "topology": {"state": "ready"},
            "health": {"state": "ready"},
            "services": [{"service": "web", "state": "running", "health": "healthy"}],
            "phases": [{"phase": "source_revision:web", "state": "complete"}],
            "observed_runtime_revision": revision,
            "source_revision": {"state": "ready", "checks": [{
                "service": "web", "key": "LENZORA_SOURCE_REVISION",
                "observed": revision, "expected": revision, "state": "match",
            }]},
        }

        with patch.object(hosting_cmd, "_observe_host_runtime", return_value=observation), \
             patch.object(hosting_cmd.hosting, "save_host_state") as save, \
             patch.object(hosting_cmd, "_run_compose") as compose:
            reconciled = hosting_cmd._reconcile_exact_runtime_state(
                validated, "myvps", state, revision, "digest-1",
            )

        self.assertTrue(reconciled)
        compose.assert_not_called()
        save.assert_called_once_with(state)
        record = state["hosts"][hosting.state_key("myvps", validated)]
        self.assertEqual(record["commit"], revision)
        self.assertEqual(record["observed_runtime_revision"], revision)
        self.assertEqual(record["runtime"]["state"], "ready")
        self.assertEqual(record["runtime"]["topology"], {"state": "ready"})
        self.assertEqual(record["runtime"]["health"], {"state": "ready"})
        self.assertEqual(record["runtime"]["services"], observation["services"])
        saved_source = record["runtime"]["source_revision"]
        self.assertEqual(saved_source["state"], "ready")
        self.assertEqual(saved_source["checks"][0]["state"], "match")
        self.assertNotIn("observed", saved_source["checks"][0])
        self.assertEqual(record["edge"]["state"], "pending")

    def test_record_reconcile_rejects_ready_aggregate_with_a_missing_service_key(self):
        revision = "8" * 40
        manifest = _manifest_with_derived_revision().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        state = {"version": 1, "hosts": {
            hosting.state_key("myvps", validated): {
                "config_digest": "digest-1", "edge": {"state": "pending"},
            },
        }}
        malicious_subset = {
            "complete": True, "topology": {"state": "ready"},
            "health": {"state": "ready"}, "observed_runtime_revision": revision,
            "source_revision": {"state": "ready", "checks": [{
                "service": "web", "key": "LENZORA_SOURCE_REVISION",
                "observed": revision, "expected": revision, "state": "match",
            }]},
        }

        with patch.object(hosting_cmd.hosting, "save_host_state") as save:
            reconciled = hosting_cmd._reconcile_exact_runtime_state(
                validated, "myvps", state, revision, "digest-1",
                observation=malicious_subset,
            )

        self.assertFalse(reconciled)
        save.assert_not_called()

    def test_record_reconcile_rejects_mixed_service_revision_checks(self):
        revision = "9" * 40
        manifest = _manifest_with_derived_revision().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        state = {"version": 1, "hosts": {
            hosting.state_key("myvps", validated): {"config_digest": "digest-1"},
        }}
        checks = [
            {"service": "web", "key": "LENZORA_SOURCE_REVISION",
             "observed": revision, "expected": revision, "state": "match"},
            {"service": "worker", "key": "LENZORA_SOURCE_REVISION",
             "observed": "a" * 40, "expected": revision, "state": "mismatch"},
        ]
        observation = {
            "complete": True, "topology": {"state": "ready"},
            "health": {"state": "ready"}, "observed_runtime_revision": revision,
            "source_revision": {"state": "ready", "checks": checks},
        }

        self.assertFalse(hosting_cmd._reconcile_exact_runtime_state(
            validated, "myvps", state, revision, "digest-1", observation=observation,
        ))

    def test_same_config_changed_source_requires_full_recreate(self):
        decision = hosting_cmd._runtime_apply_decision(
            previous={
                "config_digest": "digest-1", "recorded_revision": "a" * 40,
                "observed_runtime_revision": "a" * 40, "edge": {"state": "ready"},
                "source_state_identity": _clean_source_identity(),
            },
            requested_revision="b" * 40,
            config_digest="digest-1",
            source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=False,
        )
        self.assertEqual(decision, "full_recreate")

    def test_edge_pending_replay_requires_exact_runtime_or_refuses(self):
        previous = {
            "config_digest": "digest-1", "recorded_revision": "a" * 40,
            "observed_runtime_revision": "a" * 40, "edge": {"state": "pending"},
            "source_state_identity": _clean_source_identity(),
        }
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision="a" * 40,
            config_digest="digest-1", source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=True,
        ), "edge_only")
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision="a" * 40,
            config_digest="digest-1", source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=False,
        ), "refuse")

    def test_dirty_source_identity_change_cannot_choose_edge_only(self):
        revision = "a" * 40
        decision = hosting_cmd._runtime_apply_decision(
            previous={
                "config_digest": "digest-1", "recorded_revision": revision,
                "observed_runtime_revision": revision,
                "source_state_identity": "sha256:" + "1" * 64,
                "runtime": {"state": "ready"}, "edge": {"state": "pending"},
            },
            requested_revision=revision,
            config_digest="digest-1",
            source_state_identity="sha256:" + "2" * 64,
            source_state_clean=False,
            exact_runtime_proven=True,
        )
        self.assertEqual(decision, "full_recreate")
        previous = {
            "config_digest": "digest-1", "recorded_revision": revision,
            "observed_runtime_revision": revision,
            "source_state_identity": "sha256:" + "2" * 64,
            "runtime": {"state": "ready"}, "edge": {"state": "pending"},
        }
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision=revision,
            config_digest="digest-1", source_state_identity="sha256:" + "2" * 64,
            source_state_clean=False, exact_runtime_proven=True,
        ), "refuse")

    def test_same_staged_unverified_source_refuses_initializer_replay(self):
        revision = "a" * 40
        previous = {
            "config_digest": "digest-1", "staged_revision": revision,
            "source_state_identity": _clean_source_identity(),
            "runtime": {"state": "unverified"}, "edge": {"state": "pending"},
        }
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision=revision,
            config_digest="digest-1", source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=False,
        ), "refuse")
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision=revision,
            config_digest="digest-1", source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=True,
        ), "edge_only")

        without_identity = dict(previous)
        without_identity.pop("source_state_identity")
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=without_identity, requested_revision=revision,
            config_digest="digest-1", source_state_identity=_clean_source_identity(),
            source_state_clean=True,
            exact_runtime_proven=False,
        ), "refuse")

    def test_observer_uses_allowlisted_keys_and_bounds_payload(self):
        command = hosting_cmd._host_observation_command(
            "docker compose", ["web"], ["SOURCE_REVISION"], 60,
        )
        argv = shlex.split(command)
        program = argv[2]
        payload = json.loads(base64.b64decode(argv[3]))
        self.assertNotIn(" exec -T '+service+' env", program)
        self.assertEqual(payload["revision_keys"], ["SOURCE_REVISION"])
        self.assertNotIn("SECRET_TOKEN", command)
        self.assertIn("MAX_OUTPUT_BYTES", program)
        self.assertIn("remaining<=0", program)
        self.assertIn("subprocess.Popen", program)
        self.assertNotIn("capture_output=True", program)

    def test_observer_batches_many_service_revisions_in_one_inspect_phase(self):
        revision = "a" * 40
        services = [f"service-{index}" for index in range(16)]
        rows = [
            {"Service": service, "ID": f"{index + 1:064x}",
             "State": "running", "Health": "healthy"}
            for index, service in enumerate(services)
        ]
        rows.append({
            "Service": "infrastructure-postgres",
            "ID": "f" * 64,
            "State": "running",
            "Health": "healthy",
        })
        secret = "must-not-enter-observer-receipt"
        inspections = {
            row["ID"]: {
                "service": row["Service"],
                "environment": [
                    f"UNRELATED_SECRET={secret}",
                    f"LENZORA_SOURCE_REVISION={revision}",
                ],
            }
            for row in reversed(rows)
        }

        receipt, inspect_count, _elapsed = _run_host_observer_fixture(
            services, rows, inspections,
        )

        self.assertTrue(receipt["complete"])
        self.assertEqual(inspect_count, 1)
        self.assertEqual(
            receipt["revision_checks"],
            [{"service": service, "key": "LENZORA_SOURCE_REVISION",
              "observed": revision} for service in services],
        )
        revision_phases = [
            phase for phase in receipt["phases"]
            if phase["phase"] == "source_revisions"
        ]
        self.assertEqual(len(revision_phases), 1)
        self.assertNotIn(secret, json.dumps(receipt))
        self.assertNotIn("UNRELATED_SECRET", json.dumps(receipt))

    def test_observer_inspect_uses_remaining_total_budget(self):
        ident = "1" * 64
        # The program runs with a clock that only the fake phases advance: each
        # costs some seconds, and the inspect never answers.
        phases = [(3, "epoch"), (1, "web"), (0.5, "head\nbranch\n"),
                  (2, json.dumps([{"Service": "web", "ID": ident}])), (0.5, "[]"), (None, "")]
        prelude = f"""
import json, os, selectors, signal, subprocess, sys, time
clock, budgets, phases = [1000.0], [], {phases!r}
time.monotonic = lambda: clock[0]
os.killpg = lambda *_: None
class Process:
    pid, returncode = 0, 0
    def __init__(self, command, **_):
        self.cost, answer = phases[len(budgets)]
        reader, writer = os.pipe()
        os.write(writer, answer.encode()); os.close(writer)
        self.stdout = os.fdopen(reader, "rb")
        budgets.append(None)
        Process.current = self
    def wait(self, timeout=None): return 0
class Selector:
    def register(self, *_): pass
    def close(self): pass
    def select(self, timeout):
        if budgets[-1] is None:
            budgets[-1] = timeout
            clock[0] += timeout if Process.current.cost is None else Process.current.cost
        return Process.current.cost is not None
subprocess.Popen, selectors.DefaultSelector = Process, Selector
"""
        interpreter, flag, program, payload = shlex.split(hosting_cmd._host_observation_command(
            "compose", ["web"], ["LENZORA_SOURCE_REVISION"], 10, source_dir="/source"))
        result = run_test_process(
            [sys.executable, flag, prelude + program
             + "\nprint(json.dumps([budgets, clock[0] - 1000]))", payload],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt, (budgets, elapsed) = map(json.loads, result.stdout.splitlines())
        self.assertEqual([phase["phase"] for phase in receipt["phases"]],
                         ["epoch_start", "compose_config", "source_git", "compose_runtime",
                          "compose_images", "source_revisions"])
        self.assertEqual(budgets, [10, 7, 6, 5.5, 3.5, 3])
        self.assertEqual(elapsed, 10)
        self.assertEqual(receipt["phases"][-1]["state"], "timeout")
        self.assertFalse(receipt["complete"])

    def test_observer_revision_batch_obeys_the_single_total_deadline(self):
        service = "web"
        ident = "1" * 64
        # The deadline also covers the phases before the inspect. On a busy
        # host they can use it up, and then there is no inspect to interrupt:
        # the receipt says so, and a longer deadline is tried.
        for deadline in (2, 10, 50):
            receipt, inspect_count, elapsed = _run_host_observer_fixture(
                [service],
                [{"Service": service, "ID": ident,
                  "State": "running", "Health": "healthy"}],
                {ident: {"service": service,
                         "environment": ["LENZORA_SOURCE_REVISION=" + "a" * 40]}},
                deadline=deadline, inspect_delay=deadline + 60, hang_guard=60,
            )
            # Every run obeys the deadline, whichever phase it interrupts.
            self.assertFalse(receipt["complete"])
            self.assertIn(receipt["phases"][-1]["state"], ("timeout", "deadline"))
            # An inspect that was not interrupted sleeps past this.
            self.assertLess(elapsed, deadline + 10)
            if receipt["phases"][-1]["phase"] == "source_revisions" and inspect_count:
                break

        self.assertEqual(inspect_count, 1)
        self.assertEqual(receipt["revision_checks"], [{
            "service": service, "key": "LENZORA_SOURCE_REVISION",
            "observed": None,
        }])
        self.assertEqual(
            [phase["state"] for phase in receipt["phases"]
             if phase["phase"] == "source_revisions"],
            ["timeout"],
        )

    def _observer_revision_batch_refuses_inexact_container_evidence(self, label):
        revision = "b" * 40
        cases = {
            "missing": (
                [{"Service": "web", "ID": "1" * 64,
                  "State": "running", "Health": "healthy"}],
                {"1" * 64: {"service": "web", "environment": []}},
            ),
            "duplicate": (
                [{"Service": "web", "ID": "1" * 64},
                 {"Service": "web", "ID": "2" * 64}],
                {"1" * 64: {"service": "web", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]},
                 "2" * 64: {"service": "web", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]}},
            ),
            "unexpected": (
                [{"Service": "web", "ID": "1" * 64},
                 {"Service": "intruder", "ID": "2" * 64}],
                {"1" * 64: {"service": "web", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]},
                 "2" * 64: {"service": "intruder", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]}},
            ),
            "swapped_identity": (
                [{"Service": "web", "ID": "1" * 64},
                 {"Service": "worker", "ID": "2" * 64}],
                {"1" * 64: {"service": "worker", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]},
                 "2" * 64: {"service": "web", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]}},
            ),
            "malformed": (
                [{"Service": "web", "ID": "1" * 64},
                 {"Service": "worker", "ID": "2" * 64}],
                {"1" * 64: {"service": "web", "environment": [
                    "LENZORA_SOURCE_REVISION=" + revision]},
                 "2" * 64: "not-json"},
            ),
        }
        expected = [
            {"service": service, "key": "LENZORA_SOURCE_REVISION",
             "observed": None}
            for service in ("web", "worker")
        ]
        for label, (rows, inspections) in [(label, cases[label])]:
            with self.subTest(label=label):
                receipt, inspect_count, _elapsed = _run_host_observer_fixture(
                    ["web", "worker"], rows, inspections,
                )
                self.assertEqual(receipt["revision_checks"], expected)
                self.assertNotIn(revision, json.dumps(receipt))
                self.assertLessEqual(inspect_count, 1)

    def test_observer_revision_batch_refuses_missing(self):
        self._observer_revision_batch_refuses_inexact_container_evidence("missing")

    def test_observer_revision_batch_refuses_duplicate(self):
        self._observer_revision_batch_refuses_inexact_container_evidence("duplicate")

    def test_observer_revision_batch_refuses_unexpected(self):
        self._observer_revision_batch_refuses_inexact_container_evidence("unexpected")

    def test_observer_revision_batch_refuses_swapped_identity(self):
        self._observer_revision_batch_refuses_inexact_container_evidence("swapped_identity")

    def test_observer_revision_batch_refuses_malformed(self):
        self._observer_revision_batch_refuses_inexact_container_evidence("malformed")

    def test_observer_revision_batch_drops_malformed_value_without_leaking_it(self):
        secret = "token-like-value-that-must-not-survive"
        ident = "1" * 64
        receipt, inspect_count, _elapsed = _run_host_observer_fixture(
            ["web"], [{"Service": "web", "ID": ident}],
            {ident: {"service": "web", "environment": [
                "LENZORA_SOURCE_REVISION=" + secret]}},
        )

        self.assertEqual(inspect_count, 1)
        self.assertEqual(receipt["revision_checks"][0]["observed"], None)
        self.assertNotIn(secret, json.dumps(receipt))

    def test_observer_binds_remote_git_and_every_declared_compose_file_in_epoch(self):
        paths = ("/src/compose.yml", "/src/worker.yml", "/run/override.yml")
        command = hosting_cmd._host_observation_command(
            "docker compose", ["web"], ["SOURCE_REVISION"], 60,
            config_paths=paths, source_dir="/src")
        argv = shlex.split(command)
        program = argv[2]
        payload = json.loads(base64.b64decode(argv[3]))
        self.assertEqual(payload["config_paths"], list(paths))
        self.assertEqual(payload["source_dir"], "/src")
        self.assertIn("GIT_CONFIG_NOSYSTEM=1 git", program)
        self.assertIn("env -i PATH=/usr/local/bin:/usr/bin:/bin", program)
        self.assertIn("GIT_OPTIONAL_LOCKS=0", program)
        self.assertIn("GIT_CONFIG_NOSYSTEM=1", program)
        self.assertIn("core.fsmonitor=false", program)
        self.assertIn("core.untrackedCache=false", program)
        self.assertNotIn("--ignore-submodules=all", program)
        self.assertIn("status --porcelain", program)
        self.assertIn("source_branch", program)
        self.assertIn("sha256sum", program)
        compile(program, "<host-observer>", "exec")

        key = "remote/project/development"
        operation = {
            "compose_file_count": 1,
            "expected_persistent_services": ["web"],
            "expected_initializer_services": [],
            "expected_one_shot_phases": [],
            "source": {"commit": "a" * 40},
            "evidence": {
                "secret_binding_metadata_id": "sha256:" + "5" * 64,
                "secret_binding_revision": 1,
                "secret_binding_key_version": "v1-test",
                "source_branch": "main", "one_shot_phases": [
                    {"phase": "init:setup", "state": "pending"}],
            },
        }
        operation["digest"] = hosting_cmd.canonical_digest(operation)
        state = {"version": 1, "hosts": {key: {"hosting_operation": operation}}}
        saved = MagicMock()
        with patch.object(hosting_cmd.personal_secrets,
                          "hosting_binding_broker_lock", return_value=nullcontext()), \
             patch.object(hosting_cmd.personal_secrets,
                          "read_hosting_binding_metadata", return_value={
                              "metadata_id": "sha256:" + "5" * 64,
                              "revision": 1}) as read_metadata, \
             patch.object(hosting_cmd.personal_secrets, "hosting_binding_key",
                          return_value=(b"k" * 32, "v1-test")):
            hosting_cmd._refresh_hosting_operation(
                state, key,
                classified={"source_revision": {"state": "ready"}, "phases": []},
                observation={
                    "source_head": "a" * 40, "source_branch": "main",
                    "source_clean": True, "images": [],
                    "configured_services": [], "config_digests": [
                        {"name": str(index), "digest": "sha256:" + "6" * 64}
                        for index in range(4)]},
                save_state=saved)
        saved.assert_called_once_with(state)
        # The apply compares its own bound values when the shared file changed (bca4e8ac).
        read_metadata.assert_called_once_with(key, compare_values=True)
        self.assertNotEqual(
            state["hosts"][key]["hosting_operation"]["evidence"]
            ["config_file_digests"][2]["digest"], "sha256:" + "6" * 64)
        saved.reset_mock()
        with patch.object(hosting_cmd, "_write_remote_text"):
            hosting_cmd._mark_hosting_init_complete(
                state, key, entry={}, runtime_dir="/runtime", save_state=saved)
        saved.assert_called_once_with(state)

        near_operation = {
            "evidence": {"one_shot_phases": [
                {"phase": "init:setup", "state": "pending"}]},
            "padding": "", "digest": "sha256:" + "0" * 64,
        }
        encoded = lambda value: len(json.dumps(
            value, sort_keys=True, separators=(",", ":")).encode())
        near_operation["padding"] = "x" * (
            hosting_cmd.MAX_RECEIPT_BYTES - encoded(near_operation))
        self.assertEqual(encoded(near_operation), hosting_cmd.MAX_RECEIPT_BYTES)
        near_state = {"version": 1, "hosts": {
            key: {"hosting_operation": near_operation}}}
        before = json.loads(json.dumps(near_state))
        remote_write = MagicMock()
        saved.reset_mock()
        with patch.object(hosting_cmd, "_write_remote_text", remote_write), \
             self.assertRaisesRegex(RuntimeError, "persistence bound"):
            hosting_cmd._mark_hosting_init_complete(
                near_state, key, entry={}, runtime_dir="/runtime", save_state=saved)
        remote_write.assert_not_called()
        saved.assert_not_called()
        self.assertEqual(near_state, before)

    def test_secret_bearing_environment_digest_is_opaque_before_evidence(self):
        raw = "sha256:" + "1" * 64
        observation = {"config_digests": [
            {"name": "0", "digest": "sha256:" + "2" * 64},
            {"name": "1", "digest": "sha256:" + "3" * 64},
            {"name": "2", "digest": raw},
            {"name": "3", "digest": "sha256:" + "4" * 64},
        ]}
        result = hosting_cmd._opaque_recovery_config_digests(
            observation, 1, b"k" * 32)
        self.assertEqual(result[0]["digest"], "sha256:" + "2" * 64)
        self.assertNotEqual(result[2]["digest"], raw)
        self.assertRegex(result[2]["digest"], r"^sha256:[0-9a-f]{64}$")

    def test_config_digest_keys_secret_bearing_environment(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        first = {"compose_override": "services: {}\n", "environment": "TOKEN=first\n"}
        second = {"compose_override": "services: {}\n", "environment": "TOKEN=second\n"}
        keyed_first = hosting_cmd._host_config_digest(
            validated, first, binding_key=b"k" * 32)
        keyed_second = hosting_cmd._host_config_digest(
            validated, second, binding_key=b"k" * 32)
        plain = "sha256:" + hashlib.sha256(json.dumps({
            "compose": validated["compose"], "compose_override": "services: {}\n",
            "environment": "TOKEN=first\n", "services": ["web"],
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertNotEqual(keyed_first, plain)
        self.assertNotEqual(keyed_first, keyed_second)

    def test_mismatched_revision_value_is_never_retained_or_exposed(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        hostile = "credential-looking-value-that-must-not-survive"
        classified = hosting_cmd._classify_host_observation(validated, {
            "complete": True,
            "configured_services": ["web"],
            "rows": [{"Service": "web", "State": "running", "Health": "healthy"}],
            "revision_checks": [{
                "service": "web", "key": "LENZORA_SOURCE_REVISION",
                "observed": hostile,
            }],
            "phases": [{"phase": "source_revision:web", "state": "complete"}],
        }, "a" * 40)

        self.assertEqual(classified["source_revision"]["checks"][0]["state"], "mismatch")
        self.assertNotIn(hostile, json.dumps(classified))
        self.assertNotIn("observed", classified["source_revision"]["checks"][0])
        key = hosting.state_key("myvps", validated)
        legacy = {"version": 1, "hosts": {key: {"runtime": {
            "state": "unverified", "source_revision": {
                "state": "degraded", "checks": [{
                    "service": "web", "key": "LENZORA_SOURCE_REVISION",
                    "state": "mismatch", "observed": hostile,
                }],
            },
        }}}}
        status = hosting_cmd._host_runtime_status(
            validated, {"provisioned": False}, "myvps", legacy,
        )
        self.assertNotIn(hostile, json.dumps(status))

    def test_observer_stops_scheduling_at_expired_total_deadline(self):
        command = hosting_cmd._host_observation_command(
            "false", ["web"], ["SOURCE_REVISION"], 0,
        )
        result = subprocess.run(
            shlex.split(command), capture_output=True, text=True, check=False,
        )
        receipt = json.loads(result.stdout)
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["phases"][0]["state"], "deadline")
        self.assertEqual(len(receipt["phases"]), 1)

    def test_observer_caps_phase_output_and_marks_partial(self):
        noisy = shlex.join([sys.executable, "-c", "print('x' * 70000)"])
        command = hosting_cmd._host_observation_command(noisy, [], [], 5)
        result = subprocess.run(
            shlex.split(command), capture_output=True, text=True, check=False,
        )
        receipt = json.loads(result.stdout)
        self.assertFalse(receipt["complete"])
        self.assertTrue(receipt["bounded"])
        self.assertEqual(receipt["phases"][0]["state"], "partial")
        self.assertLessEqual(
            receipt["phases"][0]["bytes"],
            hosting_cmd._HOST_OBSERVATION_MAX_OUTPUT_BYTES,
        )
        self.assertLessEqual(
            len(result.stdout.encode()), hosting_cmd._HOST_OBSERVATION_MAX_RECEIPT_BYTES,
        )

    def test_post_compose_observation_poll_accepts_transient_unhealthy_then_ready(self):
        revision = "a" * 40
        manifest = _manifest_with_derived_revision().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        transient = _ready_observation(revision, services=("web", "worker"))
        transient["rows"][1]["Health"] = "unhealthy"
        ready = _ready_observation(revision, services=("web", "worker"))
        now = [0.0]

        with patch.object(hosting_cmd, "_observe_host_runtime",
                          side_effect=[transient, ready]) as observe, \
             patch.object(hosting_cmd.time, "monotonic",
                          side_effect=lambda: now[0]), \
             patch.object(hosting_cmd.time, "sleep",
                          side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)) as sleep:
            observation, classified = hosting_cmd._poll_post_compose_host_observation(
                validated, {}, "/source", "/runtime", revision,
                deadline_seconds=5, initial_backoff_seconds=1,
                max_backoff_seconds=2,
            )

        self.assertIs(observation, ready)
        self.assertEqual(classified["health"]["state"], "ready")
        self.assertEqual(observe.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_post_compose_observation_default_covers_late_readiness_receipt(self):
        revision = "a" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        transient = _ready_observation(revision)
        transient["rows"][0]["Health"] = "starting"
        ready = _ready_observation(revision)
        now = [0.0]

        with patch.object(
                hosting_cmd, "_observe_host_runtime",
                side_effect=[*[transient] * 10, ready]) as observe, \
             patch.object(hosting_cmd.time, "monotonic",
                          side_effect=lambda: now[0]), \
             patch.object(hosting_cmd.time, "sleep",
                          side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            _, classified = hosting_cmd._poll_post_compose_host_observation(
                validated, {}, "/source", "/runtime", revision,
            )

        self.assertGreater(now[0], 30)
        self.assertEqual(classified["health"]["state"], "ready")
        self.assertEqual(observe.call_count, 11)

    def test_post_compose_observation_timeout_retains_last_evidence(self):
        revision = "b" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        transient = _ready_observation(revision)
        transient["rows"][0]["Health"] = "starting"
        now = [0.0]

        with patch.object(hosting_cmd, "_observe_host_runtime",
                          return_value=transient) as observe, \
             patch.object(hosting_cmd.time, "monotonic",
                          side_effect=lambda: now[0]), \
             patch.object(hosting_cmd.time, "sleep",
                          side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            with self.assertRaises(hosting_cmd._HostRuntimeObservationNotReady) as raised:
                hosting_cmd._poll_post_compose_host_observation(
                    validated, {}, "/source", "/runtime", revision,
                    deadline_seconds=3, initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                )

        self.assertIs(raised.exception.observation, transient)
        self.assertEqual(raised.exception.classified["health"]["state"], "degraded")
        self.assertFalse(raised.exception.stable)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(
            str(raised.exception),
            "remote runtime source/topology/health did not become fully ready before deadline: "
            "web running/starting")

    def test_the_readiness_timeout_names_each_service_that_is_not_ready(self):
        services = ["web", "renderer", "plain", "silent", "gone"]
        validated = {"compose": {"service": "web", "background_services": services[1:]},
                     "deploy": {}}
        observation = _ready_observation(services=services)
        rows = {row["Service"]: row for row in observation["rows"]}
        rows["renderer"]["Health"] = "unhealthy"
        rows["plain"]["Health"] = ""
        del rows["silent"]["Health"]
        observation["rows"].remove(rows["gone"])

        def named(seen):
            return hosting_cmd._not_ready_services(
                seen, hosting_cmd._classify_host_observation(validated, seen))

        self.assertEqual(named(observation),
                         "renderer running/unhealthy; plain running/no health check; "
                         "silent running/unknown; gone not running")
        # A service without a health check is named, never accepted as ready.
        self.assertFalse(hosting_cmd._host_observation_is_exact_ready(
            validated, hosting_cmd._classify_host_observation(validated, observation), "a" * 40))
        # A partial observation proves nothing about any service.
        self.assertEqual(named({**observation, "complete": False}), "")
        many = [f"svc-{index}" for index in range(20)]
        validated["compose"]["background_services"] = many
        text = named(_ready_observation(services=["web"]))
        self.assertIn("svc-7 not running; and 12 more", text)

    def test_post_compose_source_mismatch_stops_without_replay_or_mutation(self):
        revision = "c" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        mismatch = _ready_observation("d" * 40)

        with patch.object(hosting_cmd, "_observe_host_runtime",
                          return_value=mismatch) as observe, \
             patch.object(hosting_cmd.time, "sleep") as sleep, \
             patch.object(hosting_cmd, "_run_compose") as compose, \
             patch.object(hosting_cmd, "_mark_hosting_init_complete") as initializer, \
             patch.object(hosting_cmd, "_configure_host_caddy") as edge:
            with self.assertRaises(hosting_cmd._HostRuntimeObservationNotReady) as raised:
                hosting_cmd._poll_post_compose_host_observation(
                    validated, {}, "/source", "/runtime", revision,
                )

        self.assertTrue(raised.exception.stable)
        self.assertEqual(
            raised.exception.classified["source_revision"]["checks"][0]["state"],
            "mismatch",
        )
        observe.assert_called_once()
        sleep.assert_not_called()
        compose.assert_not_called()
        initializer.assert_not_called()
        edge.assert_not_called()

    def test_post_compose_observation_renews_budget_after_controller_suspend(self):
        # A laptop controller that sleeps after Compose wakes with a dead
        # network. The poll must not spend its whole budget on transport
        # errors and report the finished apply as failed.
        revision = "e" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        ready = _ready_observation(revision)
        mono = [0.0]
        wall = [1_000.0]
        calls = [0]

        def observe(*_args, **_kwargs):
            calls[0] += 1
            if calls[0] == 1:
                # Suspended for 40 minutes; monotonic time barely moves.
                wall[0] += 2400
                mono[0] += 1
                raise RuntimeError("network unreachable")
            if calls[0] < 4:
                mono[0] += 2
                wall[0] += 2
                raise RuntimeError("network unreachable")
            return ready

        def sleep(seconds):
            mono[0] += seconds
            wall[0] += seconds

        with patch.object(hosting_cmd, "_observe_host_runtime", side_effect=observe), \
             patch.object(hosting_cmd.time, "monotonic", side_effect=lambda: mono[0]), \
             patch.object(hosting_cmd.time, "time", side_effect=lambda: wall[0]), \
             patch.object(hosting_cmd.time, "sleep", side_effect=sleep):
            observation, _ = hosting_cmd._poll_post_compose_host_observation(
                validated, {}, "/source", "/runtime", revision,
                deadline_seconds=10, initial_backoff_seconds=1,
                max_backoff_seconds=2,
            )

        self.assertIs(observation, ready)
        self.assertEqual(calls[0], 4)

    def test_post_compose_observation_suspend_renewals_are_bounded(self):
        revision = "e" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        mono = [0.0]
        wall = [1_000.0]

        def observe(*_args, **_kwargs):
            wall[0] += 600
            mono[0] += 1
            raise RuntimeError("network unreachable")

        def sleep(seconds):
            mono[0] += seconds
            wall[0] += seconds

        with patch.object(hosting_cmd, "_observe_host_runtime", side_effect=observe) as observed, \
             patch.object(hosting_cmd.time, "monotonic", side_effect=lambda: mono[0]), \
             patch.object(hosting_cmd.time, "time", side_effect=lambda: wall[0]), \
             patch.object(hosting_cmd.time, "sleep", side_effect=sleep):
            with self.assertRaises(hosting_cmd._HostRuntimeObservationNotReady):
                hosting_cmd._poll_post_compose_host_observation(
                    validated, {}, "/source", "/runtime", revision,
                    deadline_seconds=3, initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                )
        self.assertLess(observed.call_count, 20)

    def test_hold_controller_awake_stops_caffeinate_on_exit(self):
        holder = MagicMock()
        with patch.object(hosting_cmd.os, "uname",
                          return_value=types.SimpleNamespace(sysname="Darwin")), \
             patch.object(hosting_cmd.subprocess, "Popen", return_value=holder) as popen:
            with self.assertRaises(RuntimeError):
                with hosting_cmd._hold_controller_awake():
                    raise RuntimeError("apply failed")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:4], ["caffeinate", "-i", "-s", "-w"])
        holder.terminate.assert_called_once()

    def test_hold_controller_awake_is_noop_off_macos(self):
        with patch.object(hosting_cmd.os, "uname",
                          return_value=types.SimpleNamespace(sysname="Linux")), \
             patch.object(hosting_cmd.subprocess, "Popen") as popen:
            with hosting_cmd._hold_controller_awake():
                pass
        popen.assert_not_called()

    def test_post_compose_observation_exception_can_recover_to_ready(self):
        revision = "e" * 40
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        ready = _ready_observation(revision)
        now = [0.0]

        with patch.object(hosting_cmd, "_observe_host_runtime",
                          side_effect=[RuntimeError("temporary transport failure"), ready]) as observe, \
             patch.object(hosting_cmd.time, "monotonic",
                          side_effect=lambda: now[0]), \
             patch.object(hosting_cmd.time, "sleep",
                          side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            observation, classified = hosting_cmd._poll_post_compose_host_observation(
                validated, {}, "/source", "/runtime", revision,
                deadline_seconds=5, initial_backoff_seconds=1,
                max_backoff_seconds=2,
            )

        self.assertIs(observation, ready)
        self.assertTrue(classified["complete"])
        self.assertEqual(observe.call_count, 2)

    def test_observer_rejects_service_and_key_fanout_above_bounds(self):
        command = hosting_cmd._host_observation_command(
            "true",
            [f"service-{index}" for index in range(17)],
            [], 60,
        )
        self.assertTrue(command.startswith("python3 -c "))

        with self.assertRaisesRegex(ValueError, "service limit"):
            hosting_cmd._host_observation_command(
                "docker compose",
                [f"service-{index}" for index in range(
                    hosting_cmd._HOST_OBSERVATION_MAX_SERVICES + 1
                )],
                [], 60,
            )
        with self.assertRaisesRegex(ValueError, "revision-key limit"):
            hosting_cmd._host_observation_command(
                "docker compose", ["web"],
                [f"KEY_{index}" for index in range(
                    hosting_cmd._HOST_OBSERVATION_MAX_KEYS + 1
                )],
                60,
            )

    def test_classification_caps_hostile_rows_and_phases(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        observation = {
            "complete": False,
            "configured_services": ["web"],
            "rows": [{"Service": "web", "State": "running", "Health": "healthy"}] * 500,
            "revision_checks": [],
            "phases": [{"phase": f"phase-{index}", "state": "complete"}
                       for index in range(500)],
        }
        classified = hosting_cmd._classify_host_observation(validated, observation)
        self.assertLessEqual(len(classified["phases"]), hosting_cmd._HOST_OBSERVATION_MAX_PHASES)
        self.assertEqual(len(classified["services"]), 1)

    @patch("sandbox.commands.hosting.time.sleep")
    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_remote_health_uses_one_bounded_session_with_total_deadline(self, ssh_run, sleep):
        ssh_run.return_value = subprocess.CompletedProcess(
            [], 0,
            stdout=json.dumps({
                "schema_version": 1,
                "complete": True,
                "phases": [
                    {"phase": "health", "state": "pending", "attempt": 1},
                    {"phase": "health", "state": "ready", "attempt": 2},
                ],
                "status": 200,
            }),
            stderr="",
        )
        runtime = {
            "loopback_port": 18001,
            "healthcheck": {"path": "/api/health", "statuses": [200]},
        }

        receipt = hosting_cmd._verify_remote_health({}, runtime)

        self.assertTrue(receipt["complete"])
        self.assertEqual(ssh_run.call_count, 1)
        self.assertEqual(ssh_run.call_args.kwargs["timeout"], 65)
        sleep.assert_not_called()

    def test_host_status_includes_profiled_declared_services_without_counting_init_or_db(self):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      init_services: [migrate]\n"
            "      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_observe_host_runtime", return_value={
                 **_ready_observation(services=("web", "worker", "db")),
                 "configured_services": ["web", "worker", "migrate", "db"],
             }) as observe:
            result = hosting_cmd._host_runtime_status(
                validated, {"provisioned": True}, "myvps", {"version": 1, "hosts": {}},
            )
        observe.assert_called_once()
        self.assertEqual(result["health"], {"state": "ready"})
        self.assertEqual(result["topology"]["compose_services"], ["web", "worker"])
        self.assertEqual(result["topology"]["running_services"], ["web", "worker"])
        self.assertNotIn("migrate", result["topology"]["compose_services"])
        self.assertNotIn("db", result["topology"]["running_services"])

    def test_host_status_marks_manifest_service_missing_from_compose_as_degraded(self):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_observe_host_runtime", return_value={
                 **_ready_observation(), "configured_services": ["web"],
             }):
            result = hosting_cmd._host_runtime_status(
                validated, {"provisioned": True}, "myvps", {"version": 1, "hosts": {}},
            )
        self.assertEqual(result["health"]["state"], "degraded")
        self.assertEqual(result["topology"]["state"], "degraded")
        self.assertEqual(result["topology"]["missing_from_compose"], ["worker"])
        self.assertEqual(result["topology"]["missing_from_runtime"], ["worker"])

    def test_host_status_marks_compose_service_without_runtime_row_as_degraded(self):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n      background_services: [worker]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_observe_host_runtime", return_value={
                 **_ready_observation(), "configured_services": ["web", "worker"],
             }):
            result = hosting_cmd._host_runtime_status(
                validated, {"provisioned": True}, "myvps", {"version": 1, "hosts": {}},
            )
        self.assertEqual(result["health"]["state"], "degraded")
        self.assertEqual(result["topology"]["missing_from_compose"], [])
        self.assertEqual(result["topology"]["missing_from_runtime"], ["worker"])

    def test_host_status_fails_closed_to_unavailable_without_mutation(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        state = {"version": 1, "hosts": {}}
        with patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_observe_host_runtime",
                          side_effect=RuntimeError("ssh unavailable")):
            result = hosting_cmd._host_runtime_status(
                validated, {"provisioned": True}, "myvps", state,
            )
        self.assertEqual(result["health"]["state"], "unavailable")
        self.assertIn("ssh unavailable", result["health"]["reason"])
        self.assertEqual(state["hosts"], {})

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_caddy_apply_is_locked_digest_aware_and_phase_bounded(self, remote_checked, write):
        desired = "example.test { reverse_proxy 127.0.0.1:18001 }\n"
        digest = hashlib.sha256(desired.encode()).hexdigest()
        remote_checked.return_value = (
            f"[Sandbox] caddy phase=digest state=changed digest={digest}\n"
            "[Sandbox] caddy phase=validate state=passed\n"
            "[Sandbox] caddy phase=reload state=passed\n"
            "[Sandbox] caddy phase=observe state=active\n"
        )

        receipt = hosting_cmd._configure_host_caddy(
            {}, "sandbox-host-example-site-production", desired,
            log_path="/srv/runtime/apply.log",
        )

        self.assertEqual(receipt, {"state": "changed", "digest": digest})
        write.assert_called_once()
        command = remote_checked.call_args.args[1]
        self.assertIn("flock -w 30", command)
        self.assertIn("sha256sum", command)
        self.assertIn("timeout 30 caddy validate", command)
        self.assertIn("timeout 30 systemctl reload caddy", command)
        self.assertIn("timeout 30 systemctl is-active --quiet caddy", command)
        self.assertIn("phase noop unchanged", command)
        self.assertEqual(remote_checked.call_args.kwargs["timeout"], 150)
        self.assertEqual(remote_checked.call_args.kwargs["log_path"], "/srv/runtime/apply.log")
        syntax = subprocess.run(
            ["sh", "-n", "-c", command], capture_output=True, text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_caddy_digest_noop_returns_unchanged_receipt(self, remote_checked, _write):
        desired = "example.test { reverse_proxy 127.0.0.1:18001 }\n"
        digest = hashlib.sha256(desired.encode()).hexdigest()
        remote_checked.return_value = (
            f"[Sandbox] caddy phase=digest state=unchanged digest={digest}\n"
            f"[Sandbox] caddy phase=noop state=unchanged digest={digest}\n"
            f"[Sandbox] caddy phase=observe state=active digest={digest}\n"
        )
        receipt = hosting_cmd._configure_host_caddy(
            {}, "sandbox-host-example-site-production", desired,
        )
        self.assertEqual(receipt, {"state": "unchanged", "digest": digest})

    @patch("sandbox.commands.hosting._write_remote_text")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_caddy_restore_reports_exact_rollback_state(self, remote_checked, _write):
        previous = "example.test { reverse_proxy 127.0.0.1:18000 }\n"
        digest = hashlib.sha256(previous.encode()).hexdigest()
        remote_checked.return_value = (
            f"[Sandbox] caddy phase=rollback state=rollback_complete digest={digest}\n"
        )
        receipt = hosting_cmd._restore_host_caddy(
            {}, "sandbox-host-example-site-production", previous,
            log_path="/srv/runtime/apply.log",
        )
        self.assertEqual(receipt, {"state": "rollback_complete", "digest": digest})

        remote_checked.side_effect = RuntimeError("reload timed out")
        with self.assertRaisesRegex(hosting.HostingError, "rollback_incomplete.*reload timed out"):
            hosting_cmd._restore_host_caddy(
                {}, "sandbox-host-example-site-production", previous,
                log_path="/srv/runtime/apply.log",
            )

    def test_host_diagnose_combines_disk_images_and_source_revision_evidence(self):
        manifest = _manifest_with_derived_revision().replace(
            "container_port: 8080", "container_port: 8080\n      init_services: [setup]",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)
        revision = "a" * 40
        state = {"version": 1, "hosts": {
            hosting.state_key("myvps", validated): {"commit": revision},
        }}
        status = {
            "project": "example-site", "environment": "production", "remote": "myvps",
            "deployed_revision": revision, "state_record": "present",
            "services": [{"service": "web", "state": "running", "health": "healthy"}],
            "health": {"state": "ready"},
            "source_revision": {"state": "ready", "checks": [{
                "service": "web", "key": "LENZORA_SOURCE_REVISION",
                "provider": "pushed_commit_sha", "observed": revision,
                "expected": revision, "state": "match",
            }]},
        }
        images = '{"Service":"web","Image":"example:web","ID":"sha256:1","Created":"now"}\n'
        with patch.object(hosting_cmd, "_host_runtime_status", return_value=status), \
             patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_remote_disk_free_mb", return_value=4096), \
             patch.object(hosting_cmd, "_remote_checked", return_value=images) as checked, \
             patch.object(hosting_cmd, "_initializer_dependency_evidence",
                          return_value={"status": "foreign",
                                        "reason": "project_label_mismatch"}) as initializer:
            result = hosting_cmd._host_runtime_diagnose(
                validated, {"provisioned": True}, "myvps", state,
                initializer_service="setup",
            )
        self.assertEqual(result["disk"], {"state": "ready", "free_mb": 4096})
        self.assertEqual(result["image_state"], {"state": "ready"})
        self.assertEqual(result["source_revision"]["state"], "ready")
        self.assertEqual(result["source_revision"]["checks"][0]["state"], "match")
        self.assertEqual(result["initializer_evidence"], {
            "service": "setup", "status": "foreign",
            "reason": "project_label_mismatch",
        })
        self.assertEqual(initializer.call_args.args[2], "setup")
        self.assertFalse(initializer.call_args.kwargs["wait_for_completion"])
        self.assertTrue(initializer.call_args.kwargs["marker_path"].endswith(
            "/.initializer-started-at"))
        self.assertEqual(checked.call_count, 1)
        self.assertTrue(result["apply_log"].endswith("/apply.log"))

        with patch.object(hosting_cmd, "_host_runtime_status") as status:
            with self.assertRaisesRegex(hosting.HostingError, "compose.init_services"):
                hosting_cmd._host_runtime_diagnose(
                    validated, {"provisioned": True}, "myvps", state,
                    initializer_service="undeclared",
                )
        status.assert_not_called()

    def test_host_diagnose_parses_json_array_images_without_scanning_initializers(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        validated["compose"]["init_services"] = ["migrate"]
        state = {"version": 1, "hosts": {}}
        status = {
            "project": "example-site", "environment": "production", "remote": "myvps",
            "health": {"state": "ready"},
            "services": [{"service": "web", "state": "running", "health": "healthy"}],
        }
        images_json_array = json.dumps([
            {"Service": "web", "Image": "example:web", "ID": "sha256:1", "Created": "now"}
        ])
        with patch.object(hosting_cmd, "_host_runtime_status", return_value=status), \
             patch.object(hosting_cmd.remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_remote_disk_free_mb", return_value=4096), \
             patch.object(hosting_cmd, "_remote_checked", return_value=images_json_array), \
             patch.object(hosting_cmd, "_initializer_dependency_status") as initializer_status:
            result = hosting_cmd._host_runtime_diagnose(
                validated, {"provisioned": True}, "myvps", state,
            )
        initializer_status.assert_not_called()
        self.assertEqual(result["images"], [
            {"Service": "web", "Image": "example:web", "ID": "sha256:1", "Created": "now"}
        ])

    @patch("sandbox.commands.hosting.info")
    @patch("sandbox.commands.hosting._remote_checked")
    def test_stale_buildkit_snapshot_recovers_with_a_no_cache_rebuild(self, remote_checked, _info):
        stale = RuntimeError(
            "target worker: failed to solve: failed to commit abc to def during finalize: "
            "failed to stat active key during commit: snapshot abc does not exist: not found"
        )
        remote_checked.side_effect = [stale, "", ""]
        hosting_cmd._build_checked({}, "compose", "compose up -d --build web", "web")
        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertEqual(commands[1], "compose build --no-cache web")
        self.assertEqual(commands[2], "compose up -d --build web")

    @patch("sandbox.commands.hosting._remote_checked")
    def test_unrelated_build_failure_is_not_retried(self, remote_checked):
        remote_checked.side_effect = RuntimeError("failed to solve: dockerfile parse error")
        with self.assertRaisesRegex(RuntimeError, "dockerfile parse error"):
            hosting_cmd._build_checked({}, "compose", "compose up -d --build web", "web")
        self.assertEqual(remote_checked.call_count, 1)

    @patch("sandbox.commands.hosting.remote.resolve_sandbox_home", return_value="/srv/sandbox")
    @patch("sandbox.commands.hosting._remote_checked",
           side_effect=[
               "web\nworker\nmigrate\n",
               "web | ready\nworker | polling\n"
               "migrate | failed: token at https://example.test/"
               "?sandbox_autologin=log-secret-sentinel\n",
           ])
    def test_reads_bounded_logs_for_runtime_background_and_initializer_services(
            self, remote_checked, _resolve_home):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n"
            "      background_services: [worker]\n"
            "      init_services: [migrate]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)

        output = hosting_cmd._read_host_logs(validated, {}, lines=75)

        self.assertIn("web | ready", output)
        self.assertIn("worker | polling", output)
        self.assertIn("migrate | failed", output)
        self.assertIn("REDACTED", output)
        self.assertNotIn("log-secret-sentinel", output)
        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertIn("--profile '*' config --services", commands[0])
        self.assertIn("docker compose", commands[1])
        self.assertIn("-p sandbox-host-example-site-production", commands[1])
        self.assertTrue(remote_checked.call_args_list[1].kwargs["private_output"])
        self.assertIn("--profile '*' logs --no-color --tail 76 web worker migrate | tail -c 1048576",
                      shlex.split(commands[1])[-2])
        self.assertTrue(commands[1].endswith(" 2>/dev/null"))

    @patch("sandbox.commands.hosting.remote.resolve_sandbox_home", return_value="/srv/sandbox")
    @patch("sandbox.commands.hosting._remote_checked",
           side_effect=["web\n", "web | ready\n"])
    def test_reads_present_logs_and_reports_missing_declared_service(self, remote_checked, _resolve_home):
        manifest = _manifest().replace(
            "      service: web\n",
            "      service: web\n"
            "      background_services: [worker]\n"
            "      init_services: [migrate]\n",
        )
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)

        output = hosting_cmd._read_host_logs(validated, {}, lines=50)

        self.assertIn("[missing service: worker]", output)
        self.assertIn("[missing service: migrate]", output)
        self.assertIn("web | ready", output)
        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertIn("config --services", commands[0])
        self.assertIn("logs --no-color --tail 51 web", commands[1])

    @patch("sandbox.commands.hosting.remote.resolve_sandbox_home", return_value="/srv/sandbox")
    @patch("sandbox.commands.hosting._remote_checked", return_value="apply line 1\napply line 2\n")
    def test_host_logs_apply_log_uses_guarded_remote_check(self, remote_checked, _resolve_home):
        manifest = _manifest()
        with self._write(manifest) as directory:
            validated = hosting.validate_manifest(directory)

        args = types.SimpleNamespace(
            action="logs", remote="myvps", lines=20, apply_log=True, json=True,
            project_dir=None, environment=None,
        )
        entry = {"provisioned": True}
        output_buf = io.StringIO()
        with patch("sandbox.commands.hosting.hosting.validate_manifest", return_value=validated), \
             patch("sandbox.commands.hosting.remote.get_remote", return_value=entry), \
             patch("sandbox.commands.hosting.hosting.load_host_state", return_value={}), \
             redirect_stdout(output_buf):
            hosting_cmd.cmd_host({}, args)

        commands = [call.args[1] for call in remote_checked.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertIn("if [ -f", commands[0])
        self.assertIn("&& [ -r", commands[0])
        self.assertIn("then tail -c", commands[0])
        data = json.loads(output_buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["output"], "apply line 1\napply line 2\n")

    def test_state_round_trip_is_atomic_and_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hosts.json"
            state = {"version": 1, "hosts": {"myvps/example/production": {"loopback_port": 18001}}}
            hosting.save_host_state(state, path)
            self.assertEqual(hosting.load_host_state(path), state)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_remote_disk_free_prefers_authenticated_diagnostics(self):
        entry = {"control_url": "https://control.example.test", "bearer_token": "token"}
        with patch.object(hosting_cmd.remote, "remote_diagnostics", return_value={"disk_free_mb": 4096}) as diagnostics, \
             patch.object(hosting_cmd.remote, "ssh_run") as ssh:
            self.assertEqual(hosting_cmd._remote_disk_free_mb(entry, "/srv/sandbox"), 4096)
        diagnostics.assert_called_once_with(entry)
        ssh.assert_not_called()

    def test_remote_disk_free_falls_back_to_registered_ssh(self):
        entry = {"ssh": "alim@example.test"}
        result = subprocess.CompletedProcess([], 0, stdout="2048\n", stderr="")
        with patch.object(hosting_cmd.remote, "ssh_run", return_value=result) as ssh:
            self.assertEqual(hosting_cmd._remote_disk_free_mb(entry, "/srv/sandbox"), 2048)
        self.assertIn("df -Pm /srv/sandbox", ssh.call_args.args[1])

    def test_host_apply_disk_preflight_rejects_before_reservation(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        entry = {"ssh": "alim@example.test"}
        with patch.object(hosting_cmd, "_remote_disk_free_mb", return_value=1055), \
             patch.object(hosting_cmd, "_remote_checked") as checked:
            with self.assertRaisesRegex(hosting.HostingError, "1056 MiB"):
                hosting_cmd._prepare_host_apply(entry, "/srv/sandbox", validated)
        checked.assert_not_called()

    def test_host_apply_disk_preflight_reserves_bounded_rollback_space(self):
        with self._write(_manifest()) as directory:
            validated = hosting.validate_manifest(directory)
        entry = {"ssh": "alim@example.test"}
        with patch.object(hosting_cmd, "_remote_disk_free_mb", return_value=1056), \
             patch.object(hosting_cmd, "_remote_checked", return_value="") as checked:
            reservation = hosting_cmd._prepare_host_apply(entry, "/srv/sandbox", validated)
        self.assertEqual(
            reservation,
            "/srv/sandbox/.sandbox/host-apply-example-site-production.rollback.reserve",
        )
        command = checked.call_args.args[1]
        self.assertIn("fallocate -l 32M", command)
        self.assertIn("chmod 0600", command)

    def test_failed_apply_calls_rollback(self):
        events = []

        def apply():
            events.append("apply")
            raise RuntimeError("remote rejected Caddy config")

        with self.assertRaisesRegex(RuntimeError, "remote rejected"):
            hosting.apply_with_rollback(apply, lambda: events.append("rollback"))
        self.assertEqual(events, ["apply", "rollback"])

    def test_failed_apply_continues_all_rollback_steps_and_reports_every_failure(self):
        events = []

        def apply():
            raise RuntimeError("Caddy validation failed")

        def failed_dns_restore():
            events.append("dns")
            raise RuntimeError("DNS API unavailable")

        def failed_caddy_restore():
            events.append("caddy")
            raise RuntimeError("Caddy reload unavailable")

        with self.assertRaisesRegex(hosting.HostingError, "Caddy validation failed.*DNS API unavailable.*Caddy reload unavailable"):
            hosting.apply_with_rollback(apply, [failed_dns_restore, failed_caddy_restore])
        self.assertEqual(events, ["dns", "caddy"])

    def test_apply_rejects_disallowed_branch_before_reading_remote_state(self):
        args = types.SimpleNamespace(
            action="apply", project_dir=None, environment=None,
            remote="not-configured", confirm=True, json=True,
            allow_zone_ssl_change=False,
        )
        validated = {
            "project_root": "/tmp/example-site",
            "project": "example-site",
            "environment": "production",
            "deploy": {"allowed_branches": ["main"], "require_clean": True},
        }
        clean = subprocess.CompletedProcess(
            ["git", "status", "--porcelain"], 0, stdout="", stderr=""
        )

        with patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
             patch.object(hosting_cmd.remote, "current_branch", return_value="dev"), \
             patch.object(hosting_cmd.remote, "get_remote") as get_remote, \
             patch.object(hosting_cmd.subprocess, "run", return_value=clean), \
             patch.object(hosting_cmd, "die", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                hosting_cmd.cmd_host(None, args)

        get_remote.assert_not_called()

    def test_apply_rejects_dirty_source_before_remote_push_for_derived_environment(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        dirty = subprocess.CompletedProcess(
            ["git", "status", "--porcelain"], 0,
            stdout=" M sandbox.hosting.yml\n", stderr="",
        )
        with patch.object(hosting_cmd.remote, "current_branch", return_value="main"), \
             patch.object(hosting_cmd.subprocess, "run", return_value=dirty), \
             patch.object(hosting_cmd.remote, "push_commits") as push:
            with self.assertRaisesRegex(hosting.HostingError, "requires a clean working tree"):
                hosting_cmd._validate_apply_source(validated)
        push.assert_not_called()

    def test_host_plan_reports_only_unresolved_derived_environment_metadata(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        args = types.SimpleNamespace(
            action="plan", project_dir=directory, environment=None,
            remote="myvps", confirm=False, json=True,
            allow_zone_ssl_change=False,
        )
        entry = {"provisioned": True, "origin_ipv4": "203.0.113.10", "origin_ipv6": None}
        with patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
             patch.object(hosting_cmd.remote, "get_remote", return_value=entry), \
             patch.object(hosting_cmd.hosting, "load_host_state", return_value={"version": 1, "hosts": {}}), \
             patch.object(hosting_cmd, "_secret_status", return_value=({}, [])), \
             patch.object(hosting_cmd, "_declared_secret_sources", return_value=set()), \
             patch.object(hosting_cmd, "_cloudflare_drift", return_value={"configured": False}), \
             patch("builtins.print") as printed:
            hosting_cmd.cmd_host(None, args)
        plan = json.loads(printed.call_args.args[0])
        self.assertEqual(plan["runtime"]["derived_environment"], [{
            "key": "LENZORA_SOURCE_REVISION",
            "provider": "pushed_commit_sha",
            "resolved_at_apply": True,
        }])
        self.assertNotIn("commit", plan["runtime"])
        self.assertNotIn("value", plan["runtime"]["derived_environment"][0])

    def _plan(self, entry, *, as_json=True):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        args = types.SimpleNamespace(
            action="plan", project_dir=directory, environment=None,
            remote="myvps", confirm=False, json=as_json, allow_zone_ssl_change=False)
        code, output = 0, io.StringIO()
        with patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
             patch.object(hosting_cmd.remote, "get_remote", return_value=entry), \
             patch.object(hosting_cmd.hosting, "load_host_state",
                          return_value={"version": 1, "hosts": {}}), \
             patch.object(hosting_cmd, "_secret_status", return_value=({}, [])), \
             patch.object(hosting_cmd, "_declared_secret_sources", return_value=set()), \
             patch.object(hosting_cmd, "_cloudflare_drift", return_value={"configured": False}), \
             redirect_stdout(output):
            try:
                hosting_cmd.cmd_host(None, args)
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), validated

    def test_host_plan_blocks_on_a_missing_origin_address_as_apply_does(self):
        for entry in ({"provisioned": True}, {"provisioned": True, "origin_ipv6": "2001:db8::1"}):
            with self.subTest(entry=entry):
                code, output, validated = self._plan(entry)
                plan = json.loads(output)
                self.assertEqual((code, plan["ok"]), (1, False))
                self.assertEqual([row["code"] for row in plan["blockers"]],
                                 ["origin_address_missing"])
                with self.assertRaises(hosting.HostingError) as refused:
                    hosting_cmd._guarded_host_apply_plan(
                        validated, entry, "myvps", allow_zone_ssl_change=False)
                self.assertEqual(plan["blockers"][0]["message"], str(refused.exception))
        code, output, _ = self._plan({"provisioned": True}, as_json=False)
        self.assertEqual(code, 1)
        self.assertIn("blocker: origin_address_missing: remote 'myvps' has no public origin", output)

    def test_host_plan_without_a_blocker_keeps_its_shape_and_exit_code(self):
        code, output, _ = self._plan({"provisioned": True, "origin_ipv4": "203.0.113.10"})
        plan = json.loads(output)
        self.assertEqual((code, plan["ok"]), (0, True))
        self.assertNotIn("blockers", plan)

    def test_host_validate_all_emits_one_result_per_environment(self):
        with self._write(_manifest_with_environments(["production", "development"])) as directory:
            args = types.SimpleNamespace(
                action="validate", project_dir=directory, environment=None,
                all=True, json=True,
            )
            with patch("builtins.print") as printed:
                hosting_cmd.cmd_host(None, args)

        payload = json.loads(printed.call_args.args[0])
        self.assertTrue(payload["ok"])
        self.assertEqual(
            [item["environment"] for item in payload["environments"]],
            ["development", "production"],
        )
        self.assertTrue(all(item["ok"] for item in payload["environments"]))
    def test_host_apply_json_returns_sanitized_revision_evidence(self):
        fixture = _HostingOwnerFixture(self, _public_acme_manifest().replace(
            "      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n"))
        args = types.SimpleNamespace(action="apply", project_dir=str(fixture.root),
            environment=None, remote=fixture.remote_name, confirm=True, json=True,
            allow_zone_ssl_change=False)
        fixture.patch.object(hosting_cmd, "_cloudflare_drift", return_value={"configured": False})
        fixture.patch.object(hosting_cmd, "_declared_secret_sources", return_value=set())
        fixture.patch.object(hosting_cmd.hosting, "load_host_state", return_value=fixture.state)
        output = io.StringIO()
        with redirect_stdout(output):
            hosting_cmd.cmd_host(None, args)
        evidence = json.loads(output.getvalue())
        self.assertTrue(evidence["ok"])
        self.assertEqual(evidence["commit"], fixture.commit)
        self.assertEqual(evidence["remote"], fixture.remote_name)
        self.assertEqual(evidence["remote_selection"], "explicit")
        self.assertTrue(evidence["delivery"]["delivery_succeeded"])
        self.assertEqual(evidence["derived_environment"], [{
            "key": "LENZORA_SOURCE_REVISION", "provider": "pushed_commit_sha",
            "resolved_at_apply": True}])
        self.assertNotIn("environment.env", output.getvalue())
        self.assertNotIn("LENZORA_SOURCE_REVISION=", output.getvalue())

    def test_apply_prepares_nested_revision_before_admission_and_publishes_literal_object(self):
        manifest = _public_acme_manifest().replace("      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest, nested=True)
        self.assertNotEqual(fixture.commit, fixture.deployed_commit)
        events = []
        def publish(*args, **kwargs):
            events.append("push")
            admitted = fixture.repository.read_delivery_projection(fixture.key)["admission"]
            self.assertIsNone(fixture.repository.load()["hosts"][fixture.key]["hosting_operation"]["evidence"]["source_revision"])
            self.assertEqual(admitted["source"]["commit"], fixture.commit)
            self.assertEqual(admitted["source"]["artifact"]["revision"], fixture.deployed_commit)
            self.assertEqual(admitted["evidence"]["config_digest"], fixture.config_digest())
            return fixture.deployed_commit
        fixture.push.side_effect = publish
        fixture.update.side_effect = lambda *args, **kwargs: events.append("reset")
        fixture.compose.side_effect = lambda *args, **kwargs: events.append("compose")
        result = fixture.apply()
        self.assertEqual(events, ["push", "reset", "compose"])
        self.assertEqual(fixture.push.call_args.args[1], fixture.checkout)
        self.assertEqual(fixture.push.call_args.kwargs["source_ref"], fixture.deployed_commit)
        self.assertEqual(fixture.push.call_args.kwargs["resolved_sha"], fixture.deployed_commit)
        self.assertIn("LENZORA_SOURCE_REVISION=" + fixture.deployed_commit + "\n",
                      fixture.compose.call_args.args[4]["environment"])
        for field in ("commit", "requested_revision", "staged_revision", "recorded_revision", "observed_runtime_revision"):
            self.assertEqual(result[field], fixture.deployed_commit)
        self.assertEqual(result["runtime"]["state"], "ready")
        self.assertEqual(result["edge"]["state"], "ready")
        self.assertTrue(result["delivery"]["delivery_succeeded"])
        admission = fixture.repository.read_delivery_projection(fixture.key)["admission"]
        self.assertEqual(admission["job_id"], fixture.context["job_id"])
        self.assertEqual(admission["source"]["commit"], fixture.commit)
        self.assertEqual(admission["source"]["artifact"], {
            "schema_version": 1, "kind": "git_subtree", "root_relative": "site",
            "revision": fixture.deployed_commit})
        self.assertEqual(admission["source_schema"], 2)
        self.assertEqual(fixture.delivery()["operation"]["requested_outcome"]["application"]["commit"], fixture.commit)
        self.assertNotIn("environment", result)

    def test_only_a_completed_apply_reaches_the_stack_record(self):
        """Feedback 20153592: a job bound to a checkout subfolder is admitted, and
        only an apply that completes hands its delivery to the stack record."""
        manifest = _public_acme_manifest().replace("      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest, nested=True)
        self.assertEqual(fixture.validated["project_root"], str(fixture.root))
        with patch.object(hosting_cmd, "_record_stack_delivery") as record:
            result = fixture.apply()
        self.assertTrue(result["delivery"]["delivery_succeeded"])
        record.assert_called_once_with(fixture.validated, fixture.remote_name, result["delivery"])
        failed = _HostingOwnerFixture(self, manifest, nested=True)
        failed.observe.return_value = _ready_observation(failed.commit)
        with patch.object(hosting_cmd, "_record_stack_delivery") as record, \
                self.assertRaises(RuntimeError):
            failed.apply()
        record.assert_not_called()

    def test_nested_runtime_outer_commit_cannot_complete_delivery(self):
        manifest = _public_acme_manifest().replace("      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest, nested=True)
        fixture.observe.return_value = _ready_observation(fixture.commit)
        with self.assertRaisesRegex(RuntimeError, "stable contradictory evidence"):
            fixture.apply()
        fixture.edge.assert_not_called()
        record = fixture.repository.load()["hosts"][fixture.key]
        self.assertEqual(record["staged_revision"], fixture.deployed_commit)
        self.assertEqual(record["runtime"]["state"], "unverified")
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_local_image_apply_requires_engine_lock_before_admission(self):
        manifest = _public_acme_manifest().replace(
            "      container_port: 8080\n",
            "      container_port: 8080\n      build: false\n").replace(
            "      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest)
        with self.assertRaisesRegex(hosting.HostingError,
                                    "engine lock is unavailable"):
            fixture.apply(local_images_digest="sha256:" + "a" * 64)
        fixture.prepare.assert_not_called()
        fixture.push.assert_not_called()
        fixture.update.assert_not_called()
        fixture.save.assert_not_called()

    def test_local_image_digest_completes_runtime_identity_evidence(self):
        manifest = _public_acme_manifest().replace(
            "      container_port: 8080\n",
            "      container_port: 8080\n      build: false\n").replace(
            "      require_clean: true\n",
            "      require_clean: true\n      derived_environment:\n"
            "        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest)
        digest = "sha256:" + "a" * 64
        lease = MagicMock()
        fixture.patch.object(
            hosting_cmd, "_verify_receipt_bound_local_images",
            return_value={"remote_receipt_digest": digest,
                          "local_receipt_digest": "sha256:" + "b" * 64})
        result = fixture.apply(local_images_digest=digest,
                               active_image_lease=lease)
        self.assertTrue(result["delivery"]["delivery_succeeded"], result)
        self.assertEqual(result["delivery"]["evidence_completeness"], "complete")
        self.assertEqual(fixture.delivery()["operation"]["runtime"]["images"],
                         [digest])
        self.assertGreaterEqual(lease.require.call_count, 3)

    def test_local_image_apply_forwards_delivered_images_without_polluting_hosts_json(self):
        manifest = _public_acme_manifest().replace(
            "      container_port: 8080\n",
            "      container_port: 8080\n      build: false\n")
        fixture = _HostingOwnerFixture(self, manifest)
        digest = "sha256:" + "a" * 64
        local_digest = "sha256:" + "b" * 64
        delivered = {"app:test": "sha256:" + "1" * 64}
        lease = MagicMock()
        fixture.patch.object(
            hosting_cmd, "_verify_receipt_bound_local_images",
            return_value={"remote_receipt_digest": digest,
                          "local_receipt_digest": local_digest,
                          "delivered_images": delivered})
        fixture.apply(local_images_digest=digest, active_image_lease=lease)
        self.assertEqual(fixture.compose.call_args.kwargs["local_images_delivered"], delivered)
        saved = fixture.repository.load()["hosts"][fixture.key]["local_images"]
        self.assertEqual(saved, {"remote_receipt_digest": digest,
                                 "local_receipt_digest": local_digest})

    def test_invalid_derived_push_sha_fails_before_reset_compose_or_state(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        fixture.push.return_value = "abc123"
        with self.assertRaisesRegex(hosting.HostingError, "source_artifact_mismatch"):
            fixture.apply()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()
        # Admission already committed before the source effect. Keep that fence.
        admission = fixture.repository.read_delivery_projection(fixture.key)["admission"]
        self.assertEqual(admission["request_id"], fixture.context["request_id"])
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_post_push_dirty_clean_source_fails_before_remote_mutation_or_state(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        fixture.patch.object(hosting_cmd.remote, "capture_uncommitted",
                             return_value=("diff --git a/x b/x\n", ["new.txt"]))
        with self.assertRaisesRegex(hosting.HostingError, "working tree changed before source staging"):
            fixture.apply()
        fixture.prepare.assert_not_called()
        fixture.push.assert_not_called()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()
        fixture.save.assert_not_called()
        self.assertEqual(fixture.state, {"version": 1, "hosts": {}})

    def test_dirty_allowed_source_refuses_before_effects(self):
        fixture = _HostingOwnerFixture(self, _public_acme_manifest().replace(
            "      require_clean: true\n", "      require_clean: false\n"))
        (fixture.root / "new.txt").write_text("synthetic dirty source\n")
        with self.assertRaisesRegex(ValueError, "recovery_source_dirty"):
            fixture.apply()
        fixture.prepare.assert_not_called()
        fixture.push.assert_not_called()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()
        fixture.save.assert_not_called()
        self.assertEqual(fixture.delivery()["status"], "missing")

    def test_observation_timeout_preserves_staged_receipt_without_claiming_runtime(self):
        fixture = _HostingOwnerFixture(self)
        unavailable = hosting_cmd._unavailable_host_observation()
        failure = hosting_cmd._HostRuntimeObservationNotReady("observation deadline reached",
            observation=unavailable, classified=hosting_cmd._classify_host_observation(
                fixture.validated, unavailable, fixture.commit))
        fixture.patch.object(hosting_cmd, "_poll_post_compose_host_observation", side_effect=failure)
        with self.assertRaisesRegex(RuntimeError, "observation deadline reached"):
            fixture.apply()
        record = fixture.repository.load()["hosts"][fixture.key]
        self.assertEqual(record["requested_revision"], fixture.commit)
        self.assertEqual(record["staged_revision"], fixture.commit)
        self.assertEqual(record["runtime"]["state"], "unverified")
        self.assertEqual(record["runtime"]["observation"], [{"phase": "observation", "state": "unavailable"}])
        self.assertEqual(record["edge"]["state"], "pending")
        self.assertNotIn("commit", record)
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_partial_observation_receipt_is_persisted_before_apply_raises(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        partial = _ready_observation(fixture.commit)
        partial.update(complete=False, phases=[{"phase": "source_revision:web", "state": "timeout"}])
        partial["revision_checks"][0]["observed"] = None
        classified = hosting_cmd._classify_host_observation(fixture.validated, partial, fixture.commit)
        fixture.patch.object(hosting_cmd, "_poll_post_compose_host_observation",
            side_effect=hosting_cmd._HostRuntimeObservationNotReady("partial observation",
                observation=partial, classified=classified))
        with self.assertRaisesRegex(RuntimeError, "partial observation"):
            fixture.apply()
        record = fixture.repository.load()["hosts"][fixture.key]
        self.assertEqual(record["runtime"]["state"], "unverified")
        self.assertEqual(record["runtime"]["observation"], partial["phases"])
        self.assertNotIn("recorded_revision", record)
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_complete_observation_timeout_refreshes_receipt_for_recovery(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        observed = _ready_observation(fixture.commit)
        observed["images"] = [{"name": "web", "digest": "sha256:" + "1" * 64}]
        observed["config_digests"] = [{"name": "1", "digest": "sha256:" + "2" * 64}]
        classified = hosting_cmd._classify_host_observation(fixture.validated, observed, fixture.commit)
        fixture.patch.object(hosting_cmd, "_poll_post_compose_host_observation",
            side_effect=hosting_cmd._HostRuntimeObservationNotReady("health deadline reached",
                observation=observed, classified=classified))
        with self.assertRaisesRegex(RuntimeError, "health deadline reached"):
            fixture.apply()
        record = fixture.repository.load()["hosts"][fixture.key]
        evidence = record["hosting_operation"]["evidence"]
        self.assertEqual(record["runtime"]["state"], "unverified")
        self.assertNotIn("commit", record)
        self.assertEqual(evidence["images"], observed["images"])
        self.assertEqual(evidence["config_file_digests"], observed["config_digests"])
        self.assertEqual(evidence["topology"], ["web"])
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_identical_staged_unverified_retry_never_reruns_compose_or_initializer(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        fixture.state["hosts"][fixture.key] = {
            "requested_revision": fixture.commit, "staged_revision": fixture.commit,
            "source_state_identity": _clean_source_identity(), "source_state_clean": True,
            "source_state_identity_version": 2, "config_digest": fixture.config_digest(),
            "runtime": {"state": "unverified"}, "edge": {"state": "pending"}}
        partial = _ready_observation(fixture.commit)
        partial.update(complete=False, revision_checks=[])
        fixture.observe.return_value = partial
        with self.assertRaisesRegex(RuntimeError, "refusing Compose or initializer replay"):
            fixture.apply()
        fixture.compose.assert_not_called()
        fixture.health.assert_not_called()
        fixture.configure_edge.assert_not_called()
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    def _refused_replay(self, manifest, observation, **recorded):
        """Re-apply the staged commit against ``observation``: (refusal, saved runtime)."""
        fixture = _HostingOwnerFixture(self, manifest)
        fixture.state["hosts"][fixture.key] = {
            "requested_revision": fixture.commit, "staged_revision": fixture.commit,
            "source_state_identity": _clean_source_identity(), "source_state_clean": True,
            "source_state_identity_version": 2, "config_digest": fixture.config_digest(),
            "runtime": {"state": "unverified"}, "edge": {"state": "pending"}, **recorded}
        fixture.observe.return_value = observation(fixture.commit)
        with self.assertRaises(hosting_cmd.HostRuntimeApplyRefused) as caught:
            fixture.apply()
        fixture.compose.assert_not_called()
        return (fixture, caught.exception,
                fixture.repository.load()["hosts"][fixture.key]["runtime"])

    def test_refused_replay_names_a_healthy_stack_without_a_declared_commit(self):
        # Feedback e674a79e: ready health and topology, yet the refusal gave no reason.
        fixture, refusal, runtime = self._refused_replay(None, lambda _commit: _ready_observation())
        expected = [
            {"check": "source_revision", "expected": "ready", "observed": "not_declared"},
            {"check": "observed_runtime_revision", "expected": fixture.commit, "observed": None}]
        self.assertEqual(refusal.detail["unproven_checks"], expected)
        self.assertEqual(runtime["unproven_checks"], expected)
        self.assertIn("source_revision: expected ready, got not_declared", str(refusal))

    def test_refused_replay_names_the_service_that_is_not_healthy(self):
        def starting(commit):
            observation = _ready_observation(commit)
            observation["rows"][0]["Health"] = "starting"
            return observation
        _, refusal, runtime = self._refused_replay(_manifest_with_derived_revision(), starting)
        expected = [{"check": "health", "expected": "ready", "observed": "web running/starting"}]
        self.assertEqual(refusal.detail["unproven_checks"], expected)
        self.assertEqual(runtime["unproven_checks"], expected)

    def test_a_replay_that_was_never_observed_names_the_recorded_fact(self):
        checks = hosting_cmd._unproven_runtime_checks(None, "a" * 40, {
            "source_state_clean": True, "observed_runtime_revision": "b" * 40,
            "runtime": {"state": "ready"}})
        self.assertEqual(checks, [{"check": "recorded.observed_runtime_revision",
                                   "expected": "a" * 40, "observed": "b" * 40}])

    def test_identical_staged_ready_retry_observes_exact_runtime_without_reapplying(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        fixture.patch.object(
            hosting_cmd, "_origin_certificate",
            return_value=("/cert.pem", "/key.pem", "cert-data"),
        )
        fixture.client.current_ssl_mode.return_value = "strict"
        fixture.state["hosts"][fixture.key] = {
            "commit": "a" * 40, "recorded_revision": "a" * 40,
            "requested_revision": fixture.commit, "staged_revision": fixture.commit,
            "source_state_identity": _clean_source_identity(), "source_state_clean": True,
            "source_state_identity_version": 2, "config_digest": fixture.config_digest(),
            "runtime": {"state": "ready"}, "edge": {"state": "pending"},
        }
        fixture.observe.return_value = _ready_observation(fixture.commit)

        result = fixture.apply()

        fixture.observe.assert_called_once()
        fixture.compose.assert_not_called()
        fixture.health.assert_not_called()
        self.assertEqual(result["runtime"]["state"], "ready")
        self.assertEqual(result["edge"]["state"], "ready")
        self.assertEqual(fixture.state["hosts"][fixture.key]["recorded_revision"], fixture.commit)
        self.assertTrue(fixture.delivery()["operation"]["delivery_succeeded"])

    def test_current_dirty_same_identity_refuses_for_pending_and_ready_receipts(self):
        fixture = _HostingOwnerFixture(self, _public_acme_manifest().replace(
            "      require_clean: true\n", "      require_clean: false\n"))
        (fixture.root / "new.txt").write_text("changed overlay\n")
        for state in ("unverified", "ready"):
            with self.subTest(runtime=state):
                fixture.state["hosts"][fixture.key] = {"recorded_revision": fixture.commit,
                    "source_state_identity": "sha256:" + "d" * 64, "source_state_clean": False,
                    "runtime": {"state": state}, "edge": {"state": "pending"}}
                before = json.loads(json.dumps(fixture.state))
                with self.assertRaisesRegex(ValueError, "recovery_source_dirty"):
                    fixture.apply()
                self.assertEqual(fixture.state, before)
        fixture.prepare.assert_not_called()
        fixture.push.assert_not_called()
        fixture.compose.assert_not_called()
        fixture.save.assert_not_called()

    def test_current_dirty_changed_artifact_refuses_without_recreate(self):
        fixture = _HostingOwnerFixture(self, _public_acme_manifest().replace(
            "      require_clean: true\n", "      require_clean: false\n"))
        fixture.state["hosts"][fixture.key] = {"recorded_revision": fixture.commit,
            "source_state_identity": "sha256:" + "d" * 64, "source_state_clean": False,
            "runtime": {"state": "ready"}, "edge": {"state": "pending"}}
        before = json.loads(json.dumps(fixture.state))
        (fixture.root / "new.txt").write_text("different artifact\n")
        with self.assertRaisesRegex(ValueError, "recovery_source_dirty"):
            fixture.apply()
        self.assertEqual(fixture.state, before)
        fixture.prepare.assert_not_called()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()
        fixture.save.assert_not_called()

    def test_legacy_dirty_or_missing_identity_policy_switch_refuses_before_remote_mutation(self):
        for receipt in ({}, {"source_state_identity": "sha256:" + "d" * 64, "source_state_clean": False}):
            with self.subTest(receipt=receipt):
                fixture = _HostingOwnerFixture(self)
                fixture.state["hosts"][fixture.key] = {"recorded_revision": fixture.commit,
                    "observed_runtime_revision": fixture.commit, "config_digest": fixture.config_digest(),
                    "runtime": {"state": "ready"}, "edge": {"state": "pending"}, **receipt}
                with self.assertRaisesRegex(RuntimeError, "source identity cannot be safely replayed"):
                    fixture.apply()
                fixture.update.assert_not_called()
                fixture.observe.assert_not_called()
                fixture.compose.assert_not_called()
                self.assertIsNotNone(fixture.repository.read_delivery_projection(fixture.key)["admission"])
                self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])
                fixture.stack.close()

    def test_source_replay_reason_distinguishes_missing_or_unsupported_history(self):
        revision = "a" * 40
        for receipt in (
                {},
                {"source_state_identity": "sha256:" + "b" * 64,
                 "source_state_clean": False},
                {"source_state_identity": "sha256:" + "b" * 64,
                 "source_state_clean": False,
                 "source_state_identity_version": 1},
                {"source_state_identity": "not-a-digest",
                 "source_state_clean": True,
                 "source_state_identity_version": 2},
        ):
            with self.subTest(receipt=receipt):
                previous = {
                    "recorded_revision": revision,
                    "config_digest": "digest-1",
                    **receipt,
                }
                reason = hosting_cmd._source_replay_refusal_reason(
                    previous, revision, "digest-1", _clean_source_identity(), True,
                )
                self.assertEqual(
                    reason,
                    hosting_cmd._SOURCE_REPLAY_HISTORICAL_PROOF_UNAVAILABLE,
                )
                self.assertTrue(hosting_cmd._source_replay_must_refuse(
                    previous, revision, "digest-1", _clean_source_identity(), True,
                ))

    def test_source_replay_reason_distinguishes_unchanged_dirty_artifact(self):
        revision = "a" * 40
        identity = "sha256:" + "b" * 64
        previous = {
            "recorded_revision": revision,
            "config_digest": "digest-1",
            "source_state_identity": identity,
            "source_state_identity_version": 2,
            "source_state_clean": False,
        }
        self.assertEqual(
            hosting_cmd._source_replay_refusal_reason(
                previous, revision, "digest-1", identity, False,
            ),
            hosting_cmd._SOURCE_REPLAY_UNCHANGED_DIRTY,
        )
        self.assertTrue(hosting_cmd._source_replay_must_refuse(
            previous, revision, "digest-1", identity, False,
        ))
        self.assertIsNone(hosting_cmd._source_replay_refusal_reason(
            previous, revision, "digest-1", "sha256:" + "c" * 64, False,
        ))
        self.assertFalse(hosting_cmd._source_replay_must_refuse(
            previous, revision, "digest-1", "sha256:" + "c" * 64, False,
        ))

    def test_changed_source_with_same_saved_config_runs_full_recreate(self):
        fixture = _HostingOwnerFixture(self)
        fixture.state["hosts"][fixture.key] = {"commit": "3" * 40,
            "recorded_revision": "3" * 40, "observed_runtime_revision": "3" * 40,
            "config_digest": fixture.config_digest(),
            "runtime": {"state": "ready"}, "edge": {"state": "ready"}}
        fixture.apply()
        fixture.compose.assert_called_once()
        self.assertTrue(fixture.compose.call_args.kwargs["force_recreate"])

    def test_exact_edge_pending_replay_is_edge_only_and_skips_initializers(self):
        manifest = _public_acme_manifest().replace(
            "      service: web\n", "      service: web\n      init_services: [migrate]\n").replace(
            "      require_clean: true\n", "      require_clean: true\n"
            "      derived_environment:\n        LENZORA_SOURCE_REVISION: pushed_commit_sha\n")
        fixture = _HostingOwnerFixture(self, manifest)
        fixture.state["hosts"][fixture.key] = {"commit": fixture.commit,
            "recorded_revision": fixture.commit, "observed_runtime_revision": fixture.commit,
            "config_digest": fixture.config_digest(),
            "source_state_identity": "sha256:" + hashlib.sha256(b"sandbox-dirty-overlay-v1\0").hexdigest(),
            "runtime": {"state": "ready"}, "edge": {"state": "pending"}}
        result = fixture.apply()
        fixture.compose.assert_not_called()
        fixture.health.assert_not_called()
        self.assertEqual(result["runtime"]["state"], "ready")
        self.assertEqual(result["edge"]["state"], "ready")
        migrated = fixture.state["hosts"][fixture.key]
        self.assertEqual(migrated["source_state_identity_version"], 2)
        self.assertTrue(migrated["source_state_clean"])

    @patch("sandbox.commands.hosting.time.sleep")
    @patch("sandbox.commands.hosting.urllib.request.build_opener")
    def test_edge_verification_accepts_basic_auth_challenge_for_served_route(self, build_opener, _sleep):
        response = urllib.error.HTTPError(
            "https://example.test/", 401, "Unauthorized", {}, io.BytesIO(),
        )
        build_opener.return_value.open.side_effect = response

        try:
            hosting_cmd._verify_edge(
                [{"hostname": "example.test", "mode": "serve"}],
                basic_auth_enabled=True,
            )
        finally:
            response.close()

        self.assertEqual(build_opener.return_value.open.call_count, 1)

    @patch("sandbox.commands.hosting.urllib.request.build_opener")
    def test_edge_verification_waits_before_resolving_a_freshly_created_hostname(self, build_opener):
        events = []
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        build_opener.return_value.open.side_effect = lambda *_a, **_k: events.append("open") or response
        with patch("sandbox.commands.hosting.time.sleep",
                   side_effect=lambda seconds: events.append(("sleep", seconds))):
            hosting_cmd._verify_edge(
                [{"hostname": "fresh.example.test", "mode": "serve"},
                 {"hostname": "old.example.test", "mode": "serve"}],
                fresh_hostnames=frozenset({"fresh.example.test"}),
            )
        self.assertEqual(events, [
            ("sleep", hosting_cmd._NEW_DNS_RECORD_GRACE_SECONDS), "open", "open"])

    @patch("sandbox.commands.hosting.time.sleep")
    @patch("sandbox.commands.hosting.urllib.request.build_opener")
    def test_edge_verification_has_no_dns_grace_for_existing_hostnames(self, build_opener, sleep):
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        build_opener.return_value.open.return_value = response
        hosting_cmd._verify_edge([{"hostname": "old.example.test", "mode": "serve"}])
        sleep.assert_not_called()

    def test_apply_marks_only_newly_created_dns_hostnames_as_fresh(self):
        fixture = _HostingOwnerFixture(self)
        hostnames = [record["hostname"] for record in fixture.runtime["records"]]
        existing = {"id": "record-0", "type": "A", "name": hostnames[0],
                    "content": "192.0.2.1", "proxied": True, "ttl": 1}
        fixture.client.records.side_effect = lambda _zone, hostname: (
            [existing] if hostname == hostnames[0] else [])
        fixture.apply()
        self.assertEqual(fixture.edge.call_args.kwargs["fresh_hostnames"],
                         frozenset(hostnames[1:]))

    def test_public_acme_apply_skips_origin_ca_and_creates_dns_only_records(self):
        fixture = _HostingOwnerFixture(self)
        origin_certificate = fixture.patch.object(hosting_cmd, "_origin_certificate")
        fixture.apply()
        origin_certificate.assert_not_called()
        fixture.client.current_ssl_mode.assert_not_called()
        fixture.client.ssl_mode.assert_not_called()
        self.assertTrue(fixture.client.upsert_address.call_count)
        self.assertTrue(all(call.kwargs["proxied"] is False
                            for call in fixture.client.upsert_address.call_args_list))
        self.assertNotIn("    tls ", fixture.configure_edge.call_args.args[2])
        fixture.edge.assert_called_once_with(fixture.validated["routes"],
            healthcheck_path="/", basic_auth_enabled=False,
            fresh_hostnames=frozenset(record["hostname"] for record in fixture.runtime["records"]),
            fresh_since=ANY)
        self.assertEqual(fixture.repository.load()["hosts"][fixture.key]["edge"]["state"], "ready")

    @patch("sandbox.commands.hosting.cloudflare.cloudflare_token", return_value="configured")
    @patch("sandbox.commands.hosting.cloudflare.Client")
    def test_public_acme_drift_does_not_accept_redirect_cname_as_origin_route(
        self, client_type, _token,
    ):
        client = client_type.return_value
        client.zone.return_value = {"id": "zone-1", "name": "example.test"}
        client.records.return_value = [{
            "id": "cname-1", "type": "CNAME", "name": "old.example.test",
            "content": "target.example.test", "proxied": False,
        }]
        plan = {
            "records": [{
                "hostname": "old.example.test", "address": "203.0.113.10",
                "proxied": False, "mode": "redirect",
                "target": "https://target.example.test",
            }],
        }

        drift = hosting_cmd._cloudflare_drift(plan)

        self.assertFalse(drift["records"][0]["exists"])
        client.current_ssl_mode.assert_not_called()

    def _guarded_plan(self, live):
        validated = {
            "project": "project", "environment": "production",
            "routes": [{"hostname": name, "mode": "serve"} for name in live],
            "cloudflare": {"proxied": False}, "healthcheck": {"path": "/"},
            "basic_auth": None, "deploy": {},
            "secrets": {"required": {}, "generated": {}}}
        client = MagicMock()
        client.zone.return_value = {"id": "zone-1", "name": "example.test"}
        client.records.side_effect = lambda _zone, hostname: live[hostname]
        with patch.object(hosting_cmd.cloudflare, "cloudflare_token", return_value="configured"), \
                patch.object(hosting_cmd.cloudflare, "Client", return_value=client), \
                patch.object(hosting_cmd, "can_operate_host", return_value=True):
            return hosting_cmd._guarded_host_apply_plan(
                validated, {"origin_ipv4": "203.0.113.10"}, "myvps", allow_zone_ssl_change=False)

    def test_a_worker_managed_record_refuses_the_apply_before_any_change(self):
        # Feedback 83cca354: the apply changed www first and then hit the apex.
        with self.assertRaises(hosting.HostingRefusal) as caught:
            self._guarded_plan({
                "www.example.test": [],
                "example.test": [{"id": "worker-1", "type": "AAAA", "name": "example.test",
                                  "content": "100::", "proxied": True,
                                  "meta": {"read_only": True}}]})
        self.assertEqual(caught.exception.code, "dns_record_provider_managed")
        self.assertIn("example.test (AAAA)", str(caught.exception))
        self.assertNotIn("www.example.test", str(caught.exception))

    def test_read_only_mail_records_and_plain_records_do_not_block_an_apply(self):
        plan = self._guarded_plan({"example.test": [
            {"type": "MX", "content": "route1.mx.cloudflare.net", "meta": {"read_only": True}},
            {"type": "A", "content": "192.0.2.1", "proxied": False, "meta": {}}]})
        self.assertNotIn("provider_managed", plan["cloudflare"])

    def test_public_acme_apply_restores_dns_and_caddy_when_certificate_verification_fails(self):
        fixture = _HostingOwnerFixture(self)
        fixture.patch.object(hosting_cmd, "_read_remote_optional", return_value="old caddy")
        fixture.edge.side_effect = RuntimeError("certificate pending")
        previous = [{"id": "record-1", "type": "A", "name": "example-1.test",
                     "content": "192.0.2.1", "proxied": True, "ttl": 1},
                    {"id": "record-2", "type": "A", "name": "example-2.test",
                     "content": "192.0.2.1", "proxied": True, "ttl": 1}]
        fixture.client.records.side_effect = [[previous[0]], [previous[1]]]
        fixture.client.upsert_address.side_effect = [{"id": "record-1"}, {"id": "record-2"}]
        with self.assertRaisesRegex(RuntimeError, "certificate pending"):
            fixture.apply()
        self.assertEqual([call.args[1] for call in fixture.client.restore_record.call_args_list],
                         list(reversed(previous)))
        fixture.restore_edge.assert_called_once_with(fixture.entry,
            "sandbox-host-example-site-production", "old caddy",
            log_path="/srv/sandbox/runtime/hosts/example-site/production/apply.log")
        record = fixture.repository.load()["hosts"][fixture.key]
        self.assertEqual(record["runtime"]["state"], "ready")
        self.assertEqual(record["edge"]["state"], "pending")
        self.assertFalse(fixture.delivery()["operation"]["delivery_succeeded"])

    @patch("sandbox.commands.hosting.urllib.request.build_opener")
    def test_basic_auth_edge_probe_streams_credentials_only_in_memory(self, build_opener):
        opener = build_opener.return_value
        challenge = urllib.error.HTTPError(
            "https://example.test/", 401, "Unauthorized", {}, io.BytesIO(),
        )
        authenticated = MagicMock(status=200)
        authenticated.__enter__.return_value = authenticated
        opener.open.side_effect = [challenge, authenticated]
        secret = "do-not-print-this-secret"
        hosting_cmd._verify_edge(
            [{"hostname": "example.test", "mode": "serve"}],
            basic_auth_enabled=True,
            basic_auth_credentials=("operator", secret),
        )
        authenticated_request = opener.open.call_args_list[1].args[0]
        self.assertTrue(authenticated_request.get_header("Authorization").startswith("Basic "))
        self.assertNotIn(secret, authenticated_request.full_url)
        self.assertNotIn(secret, repr(authenticated_request))

    def _authenticated_probe(self, answers):
        """Run the Basic Auth probe against scripted answers; (opener, pauses, error)."""
        def http_error(code):
            return urllib.error.HTTPError("https://example.test/", code, "x", {}, io.BytesIO())
        ready = MagicMock(status=200)
        ready.__enter__.return_value = ready
        error = None
        with patch("sandbox.commands.hosting.urllib.request.build_opener") as build_opener, \
                patch.object(hosting_cmd.time, "sleep") as sleep:
            opener = build_opener.return_value
            opener.open.side_effect = [
                ready if code == 200 else http_error(code) for code in answers]
            try:
                hosting_cmd._verify_edge(
                    [{"hostname": "example.test", "mode": "serve"}],
                    basic_auth_enabled=True,
                    basic_auth_credentials=("operator", "do-not-print-this-secret"))
            except RuntimeError as exc:
                error = exc
        return opener.open.call_count, sleep.call_count, error

    def test_basic_auth_edge_probe_waits_for_a_slow_edge_address(self):
        calls, pauses, error = self._authenticated_probe([401, 530, 530, 200])
        self.assertIsNone(error)
        self.assertEqual((calls, pauses), (4, 2))

    def test_basic_auth_edge_probe_stops_after_thirty_tries(self):
        calls, _, error = self._authenticated_probe([401] + [530] * 30)
        self.assertEqual(calls, 31)
        self.assertEqual(
            str(error), "authenticated edge verification failed for example.test: HTTP 530 (healthcheck path)")

    def _edge_failure(self, route, **kwargs):
        with patch("sandbox.commands.hosting.urllib.request.build_opener") as build_opener, \
                patch.object(hosting_cmd.time, "sleep"):
            build_opener.return_value.open.side_effect = lambda *_args, **_kwargs: (_ for _ in ()).throw(
                urllib.error.HTTPError("https://example.test/", 404, "x", {}, io.BytesIO()))
            with self.assertRaises(RuntimeError) as raised:
                hosting_cmd._verify_edge([route], **kwargs)
        return str(raised.exception)

    def test_edge_failure_names_the_probe_but_never_the_path(self):
        route = {"hostname": "example.test", "mode": "serve"}
        self.assertEqual(
            self._edge_failure(route, healthcheck_path="/healthz"),
            "edge verification failed for example.test: HTTP 404 (healthcheck path)")
        self.assertEqual(
            self._edge_failure({**route, "mode": "redirect"}, healthcheck_path="/healthz"),
            "edge verification failed for example.test: HTTP 404 (root path)")

    def test_private_gate_failure_uses_fixed_probe_label(self):
        route = {"hostname": "example.test", "mode": "serve"}
        key = "synthetic-Q7vX2mN9pL4kT8wR"
        for sets, label in (({"gate_hostnames": frozenset({"example.test"})}, "gate check path"),
                            ({"private_hostnames": frozenset({"example.test"})}, "root path")):
            with self.subTest(label=label):
                message = self._edge_failure(
                    route, healthcheck_path=f"/health/{key}", route_tag=key, **sets)
                self.assertEqual(message, "edge verification failed for example.test: HTTP 404 without "
                                          "this apply's route tag; an older route or a cache "
                                          f"answered ({label})")

    def test_host_apply_and_recovery_share_target_single_flight(self):
        from sandbox.hosting.recovery.repository import RecoveryRepository

        with tempfile.TemporaryDirectory() as temporary:
            repository = RecoveryRepository(
                Path(temporary) / "hosts.json", Path(temporary) / "locks")
            target = "remote/project/development"
            with repository.target_lock(target):
                with self.assertRaisesRegex(TimeoutError, "operation_busy"):
                    with repository.target_lock(target, timeout_seconds=0.01):
                        self.fail("competing apply/recovery lock must not be acquired")

    def test_apply_refuses_persisted_active_recovery_owner(self):
        state = {"version": 1, "hosts": {
            "remote/project/development": {
                "active_operation": {"request_id": "recover-owner"},
                "hosting_operation": {"request_id": "old-apply"},
            }}}
        before = json.loads(json.dumps(state))
        with self.assertRaisesRegex(hosting.HostingError, "owns this target"):
            hosting_cmd._assert_no_active_host_operation(
                state, "remote/project/development")
        self.assertEqual(state, before)

        for field in ("active_operation", "recovery_uncertainty"):
            with self.subTest(malformed_non_null=field):
                malformed = {"version": 1, "hosts": {
                    "remote/project/development": {field: {}}}}
                snapshot = json.loads(json.dumps(malformed))
                with self.assertRaisesRegex(hosting.HostingError, "target"):
                    hosting_cmd._assert_no_active_host_operation(
                        malformed, "remote/project/development")
                self.assertEqual(malformed, snapshot)

    def test_apply_lock_wait_is_bounded_and_defaults_to_ten_minutes(self):
        from types import SimpleNamespace
        self.assertEqual(hosting_cmd._host_apply_lock_wait(SimpleNamespace()), 600)
        self.assertEqual(hosting_cmd._host_apply_lock_wait(SimpleNamespace(lock_wait=5)), 5)
        for bad in (0, 3601, True, "60"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                hosting_cmd._host_apply_lock_wait(SimpleNamespace(lock_wait=bad))

    def test_sync_and_login_writer_seam_refuses_active_recovery_owner(self):
        from contextlib import nullcontext

        state = {"version": 1, "hosts": {
            "remote/project/development": {
                "active_operation": {"request_id": "recover-owner"}}}}
        repository = MagicMock()
        repository.target_lock.return_value = nullcontext()
        repository.effect_lock.return_value = nullcontext()
        repository.state_lock.return_value = nullcontext()
        validated = {"project": "project", "environment": "development"}
        for writer, seam in (
                ("sync", hosting_cmd._with_host_effect_lease),
                ("login-url", hosting_cmd._with_host_writer_lock)):
            witness = []
            with self.subTest(writer=writer), \
                 patch.object(hosting_cmd, "RecoveryRepository", return_value=repository), \
                 patch.object(hosting_cmd.hosting, "load_host_state", return_value=state):
                with self.assertRaisesRegex(hosting.HostingError, "owns this target"):
                    if writer == "login-url":
                        seam(validated, "remote",
                             lambda _state, _save: witness.append(writer))
                    else:
                        seam(validated, "remote", lambda _state: witness.append(writer))
            self.assertEqual(witness, [])

        clean_state = {"version": 1, "hosts": {
            "remote/project/development": {}}}
        repository._write.reset_mock()
        with patch.object(hosting_cmd, "RecoveryRepository", return_value=repository), \
             patch.object(hosting_cmd.hosting, "load_host_state",
                          return_value=clean_state):
            hosting_cmd._with_host_writer_lock(
                validated, "remote",
                lambda current, durable_save: durable_save(current))
        repository._write.assert_called_once_with(clean_state)

        from sandbox.hosting.recovery.repository import RecoveryRepository
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            durable_repository = RecoveryRepository(
                root / "hosts.json", root / "locks")
            with patch.object(hosting_cmd, "RecoveryRepository",
                              return_value=durable_repository), \
                 patch.object(hosting_cmd.hosting, "load_host_state",
                              return_value=clean_state), \
                 patch("sandbox.hosting.recovery.repository.os.fsync",
                       wraps=os.fsync) as fsync:
                hosting_cmd._with_host_writer_lock(
                    validated, "remote",
                    lambda current, durable_save: durable_save(current))
            self.assertGreaterEqual(fsync.call_count, 2)
            self.assertTrue((root / "hosts.json").is_file())

    def test_direct_apply_persists_revocation_before_first_remote_effect(self):
        fixture = _HostingOwnerFixture(self, remote_name="remote")
        def first_effect(*args, **kwargs):
            admission = fixture.repository.read_delivery_projection(fixture.key)["admission"]
            self.assertEqual(admission["request_id"], fixture.context["request_id"])
            self.assertEqual(admission["job_id"], fixture.context["job_id"])
            self.assertEqual(fixture.delivery()["status"], "existing")
            self.assertEqual(fixture.delivery()["operation"]["admission"]["result"], "passed")
            raise RuntimeError("stop-before-effect")
        fixture.prepare.side_effect = first_effect
        with self.assertRaisesRegex(RuntimeError, "stop-before-effect"):
            fixture.apply()
        fixture.push.assert_not_called()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()

    def test_environment_backed_secret_refuses_before_publishing_or_deploying(self):
        fixture = _HostingOwnerFixture(self, _manifest_with_derived_revision())
        fixture.patch.object(
            hosting_cmd.personal_secrets, "prospective_hosting_binding_reference",
            return_value={"metadata_id": "sha256:" + "1" * 64, "revision": 1,
                          "key_version": "v1-test",
                          "environment_backed": ["SYNTHETIC_HOSTING_SECRET"]},
        )
        write_binding = fixture.patch.object(
            hosting_cmd.personal_secrets, "write_hosting_binding_metadata")

        with self.assertRaisesRegex(
                hosting.HostingError, "environment overrides cannot authorize recovery"):
            fixture.apply()

        write_binding.assert_not_called()
        fixture.push.assert_not_called()
        fixture.update.assert_not_called()
        fixture.compose.assert_not_called()

    def test_host_delivery_guidance_mints_runnable_command_without_placeholders(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        with patch.object(hosting_cmd, "_resolve_host_source_commit", return_value="a" * 40):
            argv = hosting_cmd._host_delivery_guidance(validated, "scaleway-sandbox")
        joined = " ".join(argv)
        self.assertNotIn("<original-request-id>", joined)
        self.assertNotIn("<full-clean-HEAD>", joined)
        self.assertIn("a" * 40, joined)
        req_idx = argv.index("--request-id") + 1
        self.assertTrue(argv[req_idx].startswith("deploy-"))
        # Admission binds the job to exactly the source root (feedback 20153592).
        job = argv[:argv.index("--")]
        self.assertEqual(job[job.index("--project-dir") + 1], validated["project_root"])
        self.assertIn("--exact-project-dir", job)

    def test_host_status_and_diagnose_report_observed_revision_on_mismatch(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        expected = "a" * 40
        observed = "b" * 40
        classified = hosting_cmd._classify_host_observation(validated, {
            "complete": True,
            "configured_services": ["web"],
            "rows": [{"Service": "web", "State": "running", "Health": "healthy"}],
            "revision_checks": [{
                "service": "web", "key": "LENZORA_SOURCE_REVISION",
                "observed": observed,
            }],
            "phases": [{"phase": "source_revision:web", "state": "complete"}],
        }, expected)
        self.assertEqual(classified["source_revision"]["checks"][0]["observed"], observed)
        self.assertEqual(classified["observed_runtime_revision"], observed)

    def test_host_retire_delivery_clears_host_state(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        target_key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {target_key: {
            "active_operation": "active-1",
            "recovery_uncertainty": "uncertain-1",
            "image_activation": {"active": "active-img"},
        }}}
        with patch("sandbox.delivery.hosting.retire_interrupted_operation",
                   return_value={"request_id": "orig-req", "execution_state": "interrupted", "evidence_completeness": "missing"}), \
                patch("sandbox.core._hosting.load_host_state", return_value=state), \
                patch("sandbox.core._hosting.save_host_state") as mock_save:
            args = types.SimpleNamespace(original_request_id="orig-req", confirm=True, json=True)
            hosting_cmd._cmd_host_retire_delivery(validated, "myvps", args)
        record = state["hosts"][target_key]
        self.assertIsNone(record["active_operation"])
        self.assertIsNone(record["recovery_uncertainty"])
        self.assertIsNone(record["image_activation"]["active"])
        mock_save.assert_called_once_with(state)

    def test_host_retire_delivery_drops_an_unproven_staged_revision(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        target_key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {
            target_key: {"staged_revision": "b" * 40, "recorded_revision": "a" * 40,
                         "config_digest": "cfg", "source_state_identity": "src",
                         "runtime": {"state": "unverified"}},
        }}
        with patch("sandbox.delivery.hosting.retire_interrupted_operation",
                   return_value={"request_id": "orig-req"}), \
                patch("sandbox.core._hosting.load_host_state", return_value=state), \
                patch("sandbox.core._hosting.save_host_state"):
            args = types.SimpleNamespace(original_request_id="orig-req", confirm=True, json=True)
            hosting_cmd._cmd_host_retire_delivery(validated, "myvps", args)
        record = state["hosts"][target_key]
        self.assertIsNone(record["staged_revision"])
        self.assertEqual(record["recorded_revision"], "a" * 40)
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=record, requested_revision="b" * 40, config_digest="cfg",
            source_state_identity="src", source_state_clean=True,
            exact_runtime_proven=False), "full_recreate")

    def test_host_retire_delivery_unfences_an_unobserved_recorded_revision(self):
        # Edge failed after the runtime was recorded but never observed (no
        # declared source revision), so staged == recorded. Retire must still
        # let the same commit converge instead of refusing forever.
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        target_key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {
            target_key: {"staged_revision": "a" * 40, "recorded_revision": "a" * 40,
                         "observed_runtime_revision": None,
                         "config_digest": "cfg", "source_state_identity": "src",
                         "source_state_clean": True,
                         "runtime": {"state": "unverified"}},
        }}
        previous = dict(state["hosts"][target_key])
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=previous, requested_revision="a" * 40, config_digest="cfg",
            source_state_identity="src", source_state_clean=True,
            exact_runtime_proven=False), "refuse")
        with patch("sandbox.delivery.hosting.retire_interrupted_operation",
                   return_value={"request_id": "orig-req"}), \
                patch("sandbox.core._hosting.load_host_state", return_value=state), \
                patch("sandbox.core._hosting.save_host_state"):
            args = types.SimpleNamespace(original_request_id="orig-req", confirm=True, json=True)
            hosting_cmd._cmd_host_retire_delivery(validated, "myvps", args)
        record = state["hosts"][target_key]
        self.assertTrue(record["retired_unproven_runtime"])
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=record, requested_revision="a" * 40, config_digest="cfg",
            source_state_identity="src", source_state_clean=True,
            exact_runtime_proven=False), "full_recreate")
        # A freshly proven runtime still takes the cheaper edge-only path.
        self.assertEqual(hosting_cmd._runtime_apply_decision(
            previous=record, requested_revision="a" * 40, config_digest="cfg",
            source_state_identity="src", source_state_clean=True,
            exact_runtime_proven=True), "edge_only")

    def test_host_retire_delivery_leaves_an_observed_runtime_fenced_normally(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        target_key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {
            target_key: {"staged_revision": "a" * 40, "recorded_revision": "a" * 40,
                         "observed_runtime_revision": "a" * 40},
        }}
        with patch("sandbox.delivery.hosting.retire_interrupted_operation",
                   return_value={"request_id": "orig-req"}), \
                patch("sandbox.core._hosting.load_host_state", return_value=state), \
                patch("sandbox.core._hosting.save_host_state"):
            args = types.SimpleNamespace(original_request_id="orig-req", confirm=True, json=True)
            hosting_cmd._cmd_host_retire_delivery(validated, "myvps", args)
        self.assertNotIn("retired_unproven_runtime", state["hosts"][target_key])

    def test_host_retire_delivery_keeps_a_proven_staged_revision(self):
        with self._write(_manifest_with_derived_revision()) as directory:
            validated = hosting.validate_manifest(directory)
        target_key = hosting.state_key("myvps", validated)
        state = {"version": 1, "hosts": {
            target_key: {"staged_revision": "a" * 40, "recorded_revision": "a" * 40},
        }}
        with patch("sandbox.delivery.hosting.retire_interrupted_operation",
                   return_value={"request_id": "orig-req"}), \
                patch("sandbox.core._hosting.load_host_state", return_value=state), \
                patch("sandbox.core._hosting.save_host_state"):
            args = types.SimpleNamespace(original_request_id="orig-req", confirm=True, json=True)
            hosting_cmd._cmd_host_retire_delivery(validated, "myvps", args)
        self.assertEqual(state["hosts"][target_key]["staged_revision"], "a" * 40)


class TestHostDnsFirstAdoption(unittest.TestCase):
    def test_first_apply_keeps_what_it_found(self):
        changes = [{"zone_id": "z", "previous": None, "created_id": "x"}]
        result = hosting_cmd._first_adoption_records(None, changes)
        self.assertEqual(result, changes)

    def test_reapply_keeps_the_original_absence_so_destroy_deletes(self):
        prior = [{"zone_id": "z", "previous": None, "created_id": "x",
                  "applied": {"name": "a.test", "type": "A", "content": "192.0.2.1",
                              "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting"}}]
        changes = [{"zone_id": "z", "previous": {"id": "x", "content": "192.0.2.2"}, "created_id": "x",
                    "applied": {"name": "a.test", "type": "A", "content": "192.0.2.2",
                                "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting"}}]
        result = hosting_cmd._first_adoption_records(prior, changes)
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0]["previous"])
        self.assertEqual(result[0]["applied"], {
            "name": "a.test", "type": "A", "content": "192.0.2.2",
            "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting",
        })

    def test_reapply_keeps_the_original_adopted_record(self):
        first_prev = {"id": "x", "content": "198.51.100.9"}
        prior = [{"zone_id": "z", "previous": first_prev, "created_id": "x",
                  "applied": {"name": "a.test", "type": "A", "content": "198.51.100.9",
                              "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting"}}]
        changes = [{"zone_id": "z", "previous": {"id": "x", "content": "192.0.2.1"}, "created_id": "x",
                    "applied": {"name": "a.test", "type": "A", "content": "192.0.2.1",
                                "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting"}}]
        result = hosting_cmd._first_adoption_records(prior, changes)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["previous"], first_prev)
        self.assertEqual(result[0]["applied"], {
            "name": "a.test", "type": "A", "content": "192.0.2.1",
            "proxied": True, "ttl": 1, "comment": "managed by Sandbox hosting",
        })

    def test_recreated_record_starts_over(self):
        prior = [{"zone_id": "z", "previous": None, "created_id": "old"}]
        changes = [{"zone_id": "z", "previous": None, "created_id": "new"}]
        result = hosting_cmd._first_adoption_records(prior, changes)
        self.assertEqual(result, changes)

    def test_same_id_in_another_zone_is_not_the_same_record(self):
        prior = [{"zone_id": "z1", "previous": None, "created_id": "x"}]
        changes = [{"zone_id": "z2", "previous": None, "created_id": "x"}]
        result = hosting_cmd._first_adoption_records(prior, changes)
        self.assertEqual(result, changes)

    def test_malformed_prior_is_ignored(self):
        changes = [{"zone_id": "z", "previous": None, "created_id": "x"}]
        for prior in ("x", [None, "x"], [{"zone_id": "z"}], [{"zone_id": "z", "created_id": "x"}], {"a": 1}):
            with self.subTest(prior=prior):
                result = hosting_cmd._first_adoption_records(prior, changes)
                self.assertEqual(result, changes)

    def test_destroy_plan_deletes_a_record_after_reapply(self):
        from sandbox.hosting import destroy
        prior = [{"zone_id": "z", "previous": None, "created_id": "x"}]
        changes = [{"zone_id": "z", "previous": {"id": "x", "content": "192.0.2.1"}, "created_id": "x"}]
        records = hosting_cmd._first_adoption_records(prior, changes)
        state = {
            "hosts": {
                "r1/site/sandbox": {
                    "compose_project": "sandbox-host-site-sandbox",
                    "front_door": "nginx",
                    "records": records,
                }
            }
        }
        entry = {"name": "r1", "host": "h", "user": "u", "front_door": "nginx"}
        probe = {
            "containers": 0, "volumes": 0, "networks": 0, "images": 0,
            "runtime_kb": 0, "source_kb": 0, "route": 0, "certs": 0,
        }
        with patch.object(destroy.remote, "resolve_sandbox_home", return_value="/home/u/sandbox"):
            planned = destroy.plan(state, entry, "r1", "site", "sandbox", probe=probe)
        self.assertEqual(
            planned["dns_records"],
            [{"zone_id": "z", "action": "delete", "record_id": "x", "verifiable": False}],
        )

    def test_second_apply_keeps_first_adoption_in_saved_state(self):
        fixture = _HostingOwnerFixture(self)
        hostnames = [record["hostname"] for record in fixture.runtime["records"]]
        ids = {hostname: f"record-{index}" for index, hostname in enumerate(hostnames)}
        fixture.client.records.side_effect = lambda _zone, hostname: [
            {"id": ids[hostname], "type": "A", "name": hostname,
             "content": "203.0.113.10", "proxied": True, "ttl": 1}
        ]
        prior_records = [
            {"zone_id": "zone-1", "previous": None, "created_id": ids[hostname]}
            for hostname in hostnames
        ]
        fixture.state["hosts"][fixture.key] = {
            "records": prior_records,
        }
        fixture.client.upsert_address.side_effect = lambda _zone, hostname, address, proxied=False: {
            "id": ids[hostname], "name": hostname, "type": "A", "content": address, "proxied": proxied,
            "ttl": 1 if proxied else 60, "comment": "managed by Sandbox hosting",
        }
        fixture.apply()
        saved = fixture.repository.load()["hosts"][fixture.key]["records"]
        self.assertTrue(len(saved) > 0)
        for entry in saved:
            self.assertIsNone(entry["previous"])
            expected_hostname = next(h for h, rec_id in ids.items() if rec_id == entry["created_id"])
            self.assertEqual(entry["created_id"], ids[expected_hostname])
            self.assertEqual(entry["applied"]["name"], expected_hostname)
            self.assertEqual(entry["applied"]["type"], "A")
            self.assertEqual(entry["applied"]["ttl"], 1 if entry["applied"]["proxied"] else 60)
            self.assertEqual(entry["applied"]["comment"], "managed by Sandbox hosting")

    def _apply_moved_site(self, *, saved=None, live_change=None, extra_hosts=None, live_error=None):
        """Apply on a new server while the hostname still has the old server's AAAA record."""
        fixture = _HostingOwnerFixture(self)
        hostname = fixture.runtime["records"][0]["hostname"]
        applied = {"name": hostname, "type": "AAAA", "content": "2001:db8::1",
                   "proxied": False, "ttl": 60, "comment": "managed by Sandbox hosting"}
        live = {"id": "old-aaaa", **applied, **(live_change or {})}
        row = {"zone_id": "zone-1", "previous": None, "created_id": "old-aaaa", "applied": applied}
        site = fixture.key.split("/", 1)[1]
        hosts = {f"oldvps/{site}": {"records": [row] if saved is None else saved(row)},
                 **{name: record(row, hostname) for name, record in (extra_hosts or {}).items()}}
        fixture.state["hosts"].update(hosts)
        fixture.repository._write(fixture.state)
        fixture.client.records.side_effect = lambda _zone, name: [live] if name == hostname else []
        fixture.client.record.side_effect = live_error or (lambda _zone, _record: live)
        order = MagicMock()
        order.attach_mock(fixture.edge, "verify")
        order.attach_mock(fixture.client.restore_record, "restore")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            fixture.apply()
        self.assertEqual(fixture.repository.load()["hosts"][fixture.key]["edge"], {"state": "ready"})
        return fixture.client.restore_record, errors.getvalue(), order

    def test_a_moved_site_loses_the_ipv6_record_the_old_server_left(self):
        # Feedback 50735fc8: IPv6 visitors kept reaching the old server.
        restore, errors, order = self._apply_moved_site()
        restore.assert_called_once_with("zone-1", None, "old-aaaa")
        self.assertEqual([call[0] for call in order.mock_calls], ["verify", "restore"])
        self.assertIn("removed the old server's AAAA record", errors)

    def test_a_left_over_record_without_full_proof_is_kept_with_a_warning(self):
        other = {"other/site/production": lambda row, _name: {"records": [row]}}
        cases = {
            "no saved row": {"saved": lambda _row: []},
            "existed before Sandbox": {"saved": lambda row: [{**row, "previous": {"id": "old-aaaa"}}]},
            "older row without a first state": {"saved": lambda row: [
                {name: value for name, value in row.items() if name != "previous"}]},
            "older row without a snapshot": {"saved": lambda row: [
                {name: value for name, value in row.items() if name != "applied"}]},
            "another record id": {"saved": lambda row: [{**row, "created_id": "else"}]},
            "changed since": {"live_change": {"content": "2001:db8::2"}},
            "saved by another target": {"extra_hosts": other},
            "Cloudflare fails": {"live_error": hosting_cmd.cloudflare.CloudflareError("down")},
        }
        for name, options in cases.items():
            with self.subTest(name):
                restore, errors, _order = self._apply_moved_site(**options)
                restore.assert_not_called()
                self.assertIn("warning: kept the AAAA record of", errors)

    def test_a_left_over_record_whose_name_is_reserved_is_kept(self):
        with patch("sandbox.hosting.recovery.repository.reserved_hostnames",
                   side_effect=lambda state, _key=None: {
                       row["applied"]["name"]: "other/site/production"
                       for host, record in state["hosts"].items() if host.startswith("oldvps/")
                       for row in record["records"]}):
            restore, errors, _order = self._apply_moved_site()
        restore.assert_not_called()
        self.assertIn("an unfinished apply of other/site/production holds the hostname", errors)

    def _moved_site_direct(self, state, *, written=frozenset(), kind="AAAA", content="2001:db8::1"):
        applied = {"name": "a.test", "type": kind, "content": content}
        row = {"zone_id": "z", "previous": None, "created_id": "r1", "applied": applied}
        state["hosts"] = {"oldvps/site/production": {"records": [row, *state.pop("more", [])]}}
        repository = MagicMock()
        repository.load.return_value = state
        client = MagicMock()
        client.record.return_value = {"id": "r1", **applied}
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            hosting_cmd._remove_moved_site_addresses(
                repository, "newvps/site/production",
                {("z", "r1"): ("a.test", {"id": "r1", **applied})}, client, written)
        return repository, client, errors.getvalue()

    def test_moved_site_cleanup_deletes_under_the_state_lock(self):
        repository, client, errors = self._moved_site_direct({})
        repository.state_lock.assert_called_once()
        client.restore_record.assert_called_once()
        self.assertIn("removed the old server's AAAA record", errors)

    def test_moved_site_cleanup_keeps_everything_when_some_state_is_unreadable(self):
        class State(dict):
            unreadable = frozenset({"0123456789abcdef"})
        _repository, client, errors = self._moved_site_direct(State())
        client.restore_record.assert_not_called()
        self.assertIn("cannot be read", errors)

    def test_moved_site_cleanup_keeps_everything_when_the_state_lock_is_busy(self):
        repository = MagicMock()
        repository.state_lock.side_effect = TimeoutError("operation_busy")
        client = MagicMock()
        with contextlib.redirect_stderr(io.StringIO()):
            hosting_cmd._remove_moved_site_addresses(repository, "n/site/production", {}, client)
        repository.load.assert_not_called()

    def test_moved_site_cleanup_keeps_the_record_of_the_same_machine_under_another_name(self):
        ipv4 = {"zone_id": "z", "previous": None, "created_id": "r0",
                "applied": {"name": "a.test", "type": "A", "content": "192.0.2.7"}}
        _repository, client, errors = self._moved_site_direct(
            {"more": [ipv4]}, written=frozenset({"192.0.2.7"}))
        client.restore_record.assert_not_called()
        self.assertIn("warning: kept the AAAA record", errors)

    def test_moved_site_cleanup_never_deletes_an_ipv4_record(self):
        _repository, client, errors = self._moved_site_direct({}, kind="A", content="192.0.2.9")
        client.restore_record.assert_not_called()
        self.assertIn("only an old IPv6 record is removed", errors)

    def test_login_check_stops_after_three_same_answers_from_the_site(self):
        def answers(code):
            opener = MagicMock()
            opener.open.side_effect = hosting_cmd.urllib.error.HTTPError("u", code, "x", {}, None)
            return opener
        with patch.object(hosting_cmd, "_edge_retry_pause"):
            site = answers(401)
            self.assertIsNotNone(hosting_cmd._wait_for_route_answer(
                site, MagicMock(), accepts=lambda code: False, settled_after=3))
            self.assertEqual(site.open.call_count, 3)
            edge = answers(530)
            hosting_cmd._wait_for_route_answer(
                edge, MagicMock(), accepts=lambda code: False, settled_after=3)
            self.assertEqual(edge.open.call_count, hosting_cmd._EDGE_VERIFY_ATTEMPTS)

    def test_applied_record_handles_non_dict(self):
        self.assertEqual(hosting_cmd._applied_record(None), {})
        self.assertEqual(hosting_cmd._applied_record(MagicMock()), {})
        self.assertEqual(hosting_cmd._applied_record({"name": "a.test", "type": "A"}), {})
        full = {"id": "x", "name": "a.test", "type": "A", "content": "192.0.2.1",
                "proxied": True, "ttl": 1, "comment": "c"}
        self.assertEqual(hosting_cmd._applied_record(full),
                         {key: full[key] for key in ("name", "type", "content", "proxied", "ttl", "comment")})

    def test_reused_certificate_keeps_the_recorded_id(self):
        edge = hosting_cmd._NginxHostEdge({"name": "r1"})
        edge.nginx = MagicMock()
        edge.nginx.ensure_origin_certificate.return_value = (
            "c", "k", {"id": None, "hostnames": ["a.test"], "issuer": "origin-ca"}
        )
        state_entry = {"certificate": {"id": "cert-1", "hostnames": ["a.test"]}}
        _cert_path, _key_path, certificate = edge.certificate(
            True, {}, {"certificate_hostnames": ["a.test"]}, state_entry,
            None, "", "sandbox-route"
        )
        self.assertEqual(certificate["id"], "cert-1")

    def test_reused_certificate_with_other_hostnames_keeps_no_id(self):
        edge = hosting_cmd._NginxHostEdge({"name": "r1"})
        edge.nginx = MagicMock()
        edge.nginx.ensure_origin_certificate.return_value = (
            "c", "k", {"id": None, "hostnames": ["a.test"], "issuer": "origin-ca"}
        )
        state_entry = {"certificate": {"id": "cert-1", "hostnames": ["b.test"]}}
        _cert_path, _key_path, certificate = edge.certificate(
            True, {}, {"certificate_hostnames": ["a.test"]}, state_entry,
            None, "", "sandbox-route"
        )
        self.assertIsNone(certificate["id"])

    def test_new_certificate_id_is_not_replaced(self):
        edge = hosting_cmd._NginxHostEdge({"name": "r1"})
        edge.nginx = MagicMock()
        edge.nginx.ensure_origin_certificate.return_value = (
            "c", "k", {"id": "cert-new", "hostnames": ["a.test"], "issuer": "origin-ca"}
        )
        state_entry = {"certificate": {"id": "cert-1", "hostnames": ["a.test"]}}
        _cert_path, _key_path, certificate = edge.certificate(
            True, {}, {"certificate_hostnames": ["a.test"]}, state_entry,
            None, "", "sandbox-route"
        )
        self.assertEqual(certificate["id"], "cert-new")


class _Response:
    def __init__(self, data):
        self.data = data

    def read(self):
        return json.dumps(self.data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestCloudflareClient(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_record_returns_record_on_success(self, mock_open):
        mock_open.return_value = _Response({"success": True, "result": {"id": "rec-1", "name": "a.test"}})
        client = cloudflare.Client("token")
        self.assertEqual(client.record("zone-1", "rec-1"), {"id": "rec-1", "name": "a.test"})
        request = mock_open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertTrue(request.full_url.endswith("/zones/zone-1/dns_records/rec-1"))

    def test_record_only_treats_a_real_404_as_gone(self):
        client = cloudflare.Client.__new__(cloudflare.Client)
        with patch.object(client, "_request", side_effect=cloudflare.CloudflareError(
                "Cloudflare request failed: HTTP 500: upstream said HTTP 404")):
            with self.assertRaises(cloudflare.CloudflareError):
                client.record("zone-1", "rec-1")
        for body in ({}, {"result": None}, {"result": "x"}):
            with self.subTest(body=body), patch.object(client, "_request", return_value=body):
                with self.assertRaises(cloudflare.CloudflareError):
                    client.record("zone-1", "rec-1")

    @patch("urllib.request.urlopen")
    def test_record_returns_none_on_404(self, mock_open):
        mock_open.side_effect = urllib.error.HTTPError(
            "url", 404, "Not Found", {}, io.BytesIO(b'{"errors": [{"message": "record not found"}]}')
        )
        client = cloudflare.Client("token")
        self.assertIsNone(client.record("zone-1", "rec-1"))

    @patch("urllib.request.urlopen")
    def test_record_reraises_other_cloudflare_errors(self, mock_open):
        mock_open.side_effect = urllib.error.HTTPError(
            "url", 500, "Internal Server Error", {}, io.BytesIO(b'{"errors": [{"message": "server error"}]}')
        )
        client = cloudflare.Client("token")
        with self.assertRaises(cloudflare.CloudflareError):
            client.record("zone-1", "rec-1")

    @patch("urllib.request.urlopen")
    def test_account_scoped_discovery_lists_tunnels_and_access_apps(self, mock_open):
        mock_open.side_effect = [
            _Response({"success": True, "result": [{"id": "tunnel-1"}]}),
            _Response({"success": True, "result": [{"id": "app-1"}]}),
        ]
        client = cloudflare.Client("token")
        self.assertEqual(client.tunnels("account-1"), [{"id": "tunnel-1"}])
        self.assertEqual(client.access_applications("account-1"), [{"id": "app-1"}])
        tunnel_request, access_request = [call.args[0] for call in mock_open.call_args_list]
        self.assertTrue(tunnel_request.full_url.endswith("/accounts/account-1/cfd_tunnel"))
        self.assertTrue(access_request.full_url.endswith("/accounts/account-1/access/apps"))
        self.assertNotIn("token", tunnel_request.full_url)

    @patch("urllib.request.urlopen")
    def test_upsert_uses_existing_matching_record_only(self, mock_open):
        mock_open.side_effect = [
            _Response({"success": True, "result": [{"id": "rec-1", "type": "A"}]}),
            _Response({"success": True, "result": {"id": "rec-1"}}),
        ]
        client = cloudflare.Client("token")
        record = client.upsert_address("zone", "example.com", "203.0.113.10")
        self.assertEqual(record["id"], "rec-1")
        request = mock_open.call_args_list[1].args[0]
        self.assertEqual(request.get_method(), "PUT")
        self.assertIn("rec-1", request.full_url)
        self.assertNotIn("token", request.full_url)

    @patch("urllib.request.urlopen")
    def test_upsert_ttl_is_automatic_when_proxied_and_60s_when_dns_only(self, mock_open):
        for proxied, ttl in ((True, 1), (False, 60)):
            mock_open.reset_mock()
            mock_open.side_effect = [
                _Response({"success": True, "result": []}),
                _Response({"success": True, "result": {"id": "rec-1"}}),
            ]
            cloudflare.Client("token").upsert_address(
                "zone", "example.com", "203.0.113.10", proxied=proxied)
            body = json.loads(mock_open.call_args_list[1].args[0].data)
            self.assertEqual(body["ttl"], ttl)
            self.assertEqual(body["proxied"], proxied)

    @patch("urllib.request.urlopen")
    def test_api_errors_do_not_echo_token(self, mock_open):
        mock_open.return_value = _Response({"success": False, "errors": [{"message": "denied"}]})
        with self.assertRaisesRegex(cloudflare.CloudflareError, "denied") as raised:
            cloudflare.Client("sensitive-token").zone("example.com")
        self.assertNotIn("sensitive-token", str(raised.exception))

    @patch("urllib.request.urlopen")
    def test_delete_addresses_one_record_only(self, mock_open):
        mock_open.return_value = _Response({"success": True, "result": {"id": "rec-1"}})
        cloudflare.Client("token").delete_record("zone-1", "rec-1")
        request = mock_open.call_args.args[0]
        self.assertEqual(request.get_method(), "DELETE")
        self.assertTrue(request.full_url.endswith("/zones/zone-1/dns_records/rec-1"))

    @patch("urllib.request.urlopen")
    def test_restore_updates_only_the_captured_record(self, mock_open):
        mock_open.return_value = _Response({"success": True, "result": {"id": "rec-1"}})
        cloudflare.Client("token").restore_record("zone-1", {
            "id": "rec-1", "type": "A", "name": "example.com", "content": "192.0.2.1",
            "proxied": True, "ttl": 1,
        })
        request = mock_open.call_args.args[0]
        self.assertEqual(request.get_method(), "PUT")
        self.assertTrue(request.full_url.endswith("/zones/zone-1/dns_records/rec-1"))

    @patch("urllib.request.urlopen")
    def test_update_cname_keeps_target_and_enables_proxy(self, mock_open):
        mock_open.return_value = _Response({"success": True, "result": {"id": "rec-1"}})
        cloudflare.Client("token").update_record("zone-1", {
            "id": "rec-1", "type": "CNAME", "name": "www.example.com", "content": "example.com", "ttl": 1,
        }, proxied=True)
        body = json.loads(mock_open.call_args.args[0].data.decode())
        self.assertEqual(body["content"], "example.com")
        self.assertTrue(body["proxied"])


class TestRemotePreviewIdentity(unittest.TestCase):
    @contextmanager
    def _preview_owners(self, root, *, kind="wordpress", relation="created"):
        """Keep the real attempt, receipt joins, store, and route aggregator."""
        from sandbox.delivery import exposure, routes
        from sandbox.delivery.models import canonical_digest, now
        from sandbox.server_config.models import (
            creation_digest, validate_creation_context, validate_creation_receipt,
            validate_url_mutation_result,
        )

        owners = types.SimpleNamespace(context=None, receipt=None)
        incarnation = "inc_" + "1" * 32

        def prepare(_entry, target, label, *, operation_id, request_id,
                    delivery_intent_digest, target_scope_digest, create_allowed):
            self.assertEqual(target, "/srv/demo")
            self.assertEqual(label, "preview-label")
            self.assertTrue(create_allowed)
            fields = {
                "schema_version": 1, "delivery_intent_digest": delivery_intent_digest,
                "target_scope_digest": target_scope_digest,
                "project_identity": "remote-demo",
                "project_root_digest": creation_digest(target), "label": label,
                "instance_config_digest": "sha256:" + "e" * 64,
                "create_allowed": create_allowed,
            }
            owners.context = validate_creation_context({
                "schema_version": 1, "operation_id": operation_id,
                "request_id": request_id, "job_id": None,
                "intent_digest": creation_digest(fields), "intent_fields": fields,
                **{key: fields[key] for key in (
                    "project_identity", "project_root_digest", "label")},
            })
            stamp = now()
            owners.receipt = validate_creation_receipt({
                **{key: owners.context[key] for key in (
                    "schema_version", "operation_id", "request_id", "job_id",
                    "intent_digest", "project_identity", "project_root_digest", "label")},
                "instance_id": "preview-demo", "instance_incarnation_id": incarnation,
                "relation": relation, "owner_commit_at": stamp,
                "completion": "succeeded", "completed_at": stamp, "result_code": None,
            })
            return {"ok": True, "schema_version": 1,
                    "creation_context": owners.context}

        def receipt(_entry, target, label, *, creation_context):
            self.assertEqual(target, "/srv/demo")
            self.assertEqual(label, "preview-label")
            self.assertEqual(creation_context, owners.context)
            return {"ok": True, "schema_version": 1,
                    "creation_receipt": owners.receipt, "instance": "preview-demo",
                    "instance_incarnation_id": incarnation, "lookup_only": True}

        def set_url(_entry, target, instance, url, *, label, creation_context,
                    expected_incarnation):
            self.assertEqual((target, instance, label), ("/srv/demo", "preview-demo", "preview-label"))
            self.assertEqual(creation_context, owners.context)
            self.assertEqual(expected_incarnation, incarnation)
            self.assertTrue(url.startswith("https://"))
            return validate_url_mutation_result({
                "operation_id": creation_context["operation_id"],
                "request_id": creation_context["request_id"],
                "target_digest": creation_context["intent_fields"]["target_scope_digest"],
                "expected_incarnation": incarnation, "observed_incarnation": incarnation,
                "before_observed_at": now(), "finished_at": now(),
                "writes": {"home": "succeeded", "siteurl": "succeeded"},
                "readback": {"home": True, "siteurl": True},
                "result_code": "remote_instance_url_verified",
            })

        class RouteProcess:
            """Synthetic worker output; observe_routes still validates and joins it."""
            returncode = 0

            def __init__(self, argv, **_kwargs):
                self.args = argv
                self.stdin, self.stdout = io.BytesIO(), io.BytesIO()

            def communicate(self, payload, timeout):
                contract = json.loads(payload)["contract"]
                stamp = now()
                hosts = []
                for hostname in contract["hostnames"]:
                    checks = [{
                        "path": check["path"], "result": "passed", "attempts": 1,
                        "started_at": stamp, "finished_at": stamp,
                        "origin": "https://" + hostname,
                        "status": check["statuses"][0], "query_preserved": True,
                        "http_upgrade": True, "tls": "passed", "redirect_count": 0,
                        "marker_digests": [canonical_digest(marker)
                                           for marker in check["markers"]],
                    } for check in contract["delivery"]["routes"]["checks"]]
                    hosts.append({
                        "hostname": hostname,
                        "dns": {"result": "passed", "observed_at": stamp,
                                "address_count": 1, "address_digest": "sha256:" + "f" * 64},
                        "checks": checks, "release_identity": {"state": "unsupported"},
                    })
                return json.dumps({"hosts": hosts}).encode(), b""

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        # Shadow only the route module's subprocess reference. Patching the
        # shared subprocess.Popen would also intercept the local Git reader.
        route_transport = types.SimpleNamespace(
            Popen=RouteProcess, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(exposure, "RUNTIME_DIR", root.parent / "preview-delivery-home" / "runtime"))
            stack.enter_context(patch.object(remote, "resolve_sandbox_home", return_value="/srv/sandbox"))
            stack.enter_context(patch("sandbox.resources.context.authenticated_target_identity",
                return_value={"schema_version": 1, "target_identity": "b" * 24,
                              "evidence_state": "known", "observed_at": now()}))
            owners.capability = stack.enter_context(patch.object(remote, "remote_creation_capability",
                return_value={"ok": True, "schema_version": 1,
                              "capabilities": ["instance_creation_receipt_v1"],
                              "kind": kind, "scope": "controller_support"}))
            owners.prepare = stack.enter_context(patch.object(remote, "prepare_creation_context", side_effect=prepare))
            owners.read = stack.enter_context(patch.object(remote, "read_remote_creation_receipt", side_effect=receipt))
            owners.set_url = stack.enter_context(patch.object(remote, "set_remote_instance_url", side_effect=set_url))
            stack.enter_context(patch.object(routes, "subprocess", route_transport))
            for name in ("ssh_run", "ssh_stream", "remote_host_memory_request"):
                stack.enter_context(patch.object(remote, name,
                    side_effect=AssertionError("unexpected remote transport in exposure fixture")))
            yield owners

    def _preview_fixture(self):
        owner = _HostingOwnerFixture(self, remote_name="preview")
        (owner.root / "sandbox.config.json").write_text('{"slug":"demo","plugins":{"demo":"."}}')
        # DNS reads back what this run created; custody needs exactly that record.
        created = []
        def create_address(_zone_id, name, address, **_kwargs):
            record = {"id": "preview-record-1", "type": "A", "name": name, "content": address}
            created.append(record)
            return record
        owner.client.create_address.side_effect = create_address
        owner.client.records.side_effect = lambda _zone_id, name, *_args, **_kwargs: [
            record for record in created if record["name"] == name]
        args = types.SimpleNamespace(action="create", json=True, confirm=True,
            ttl_hours=24, remote="preview", project_dir=str(owner.root), name=None,
            base_domain="sandbox.asb.bd", request_id="preview/request-a")
        config = MagicMock()
        config.load_project_config.return_value = {"root": str(owner.root), "slug": "demo"}
        owner.patch.object(preview, "_load_state", return_value={"version": 1, "previews": {}})
        owner.patch.object(preview, "_save_state")
        owner.patch.object(preview.core, "_core", return_value=config)
        owner.patch.object(preview, "preflight_project_capability", return_value=None)
        owner.patch.object(preview, "preview_identity", return_value=("preview-id", "preview-label"))
        owner.patch.object(remote, "ensure_deploy_repo", return_value="/srv/demo")
        owner.patch.object(remote, "capture_uncommitted", return_value=("", []))
        owner.patch.object(remote, "ensure_remote_instance", return_value={
            "instance": "preview-demo", "wordpress_port": 8188,
            "login_url": "http://127.0.0.1:8188/wp-login.php?sandbox_autologin=fixture"})
        owner.patch.object(remote, "reconcile_remote_instance", return_value={"instance": "preview-demo"})
        owner.patch.object(remote, "activate_remote_plugin")
        owner.patch.object(remote, "configure_instance_https_route")
        owner.patch.object(remote, "verify_instance_https_route")
        owner.patch.object(remote, "remove_instance_https_route")
        owner.patch.object(remote, "delete_remote_instance_for_label")
        return owner, args, config

    def test_preview_transfers_ignored_descriptor_before_remote_ensure(self):
        owner, args, _ = self._preview_fixture()
        with self._preview_owners(owner.root) as ports, redirect_stdout(io.StringIO()):
            ports.prepare.side_effect = RuntimeError("stop after overlay")
            with self.assertRaises(SystemExit):
                preview.cmd_preview(None, args)
        call = owner.update.call_args
        self.assertEqual(call.args, (owner.entry, "/srv/demo", owner.commit))
        self.assertEqual(call.kwargs["project_root"], owner.root)
        self.assertEqual(call.kwargs["untracked"], ["sandbox.config.json"])
        self.assertEqual(call.kwargs["diff_text"], "")
        self.assertIsNotNone(call.kwargs["overlay_snapshot"]["identity"])

    def test_preview_retains_uncertain_instance_when_ensure_fails(self):
        owner, args, _ = self._preview_fixture()
        ensure = owner.patch.object(remote, "ensure_remote_instance", side_effect=RuntimeError("bootstrap failed"))
        cleanup = owner.patch.object(remote, "delete_remote_instance_for_label")
        with self._preview_owners(owner.root) as ports, redirect_stdout(io.StringIO()):
            ports.read.side_effect = None
            ports.read.return_value = {"ok": False}
            with self.assertRaises(SystemExit):
                preview.cmd_preview(None, args)
            ensure.assert_called_once()
            ports.read.assert_called_once()
        cleanup.assert_not_called()

    def test_preview_failure_json_always_names_label_and_instance(self):
        owner, args, _ = self._preview_fixture()
        owner.patch.object(remote, "reconcile_remote_instance", side_effect=RuntimeError("apply failed"))
        output = io.StringIO()
        with self._preview_owners(owner.root), redirect_stdout(output):
            with self.assertRaises(SystemExit):
                preview.cmd_preview(None, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["preview"], {"label": "preview-label", "instance": "preview-demo"})
        self.assertFalse(payload["delivery"]["delivery_succeeded"])

    def test_preview_reports_no_push_budget_in_json(self):
        for error, code in ((remote.RemotePushNoTime(1), "remote_push_no_time_left"),
                            (remote.RemotePushTimeout(60), "remote_push_timeout"), (RuntimeError("other"), None)):
            with self.subTest(code=code):
                owner, args, _ = self._preview_fixture()
                owner.push.side_effect = error
                output = io.StringIO()
                with self._preview_owners(owner.root), redirect_stdout(output), self.assertRaises(SystemExit):
                    preview.cmd_preview(None, args)
                payload = json.loads(output.getvalue())
                self.assertEqual(payload.get("code"), code)
                self.assertIn(str(error).split(";")[0], payload["error"])

    def test_preview_create_loads_project_config_from_core_facade(self):
        owner, args, config = self._preview_fixture()
        output = io.StringIO()
        with self._preview_owners(owner.root) as ports, redirect_stdout(output):
            preview.cmd_preview(None, args)
        payload = json.loads(output.getvalue())
        config.load_project_config.assert_called_once_with(str(owner.root))
        self.assertEqual(payload["preview"]["instance"], "preview-demo")
        self.assertIn("https://", payload["preview"]["login_url"])
        ports.set_url.assert_called_once()
        self.assertTrue(payload["delivery"]["delivery_succeeded"], payload)

    def test_preview_refuses_a_reused_instance_and_keeps_it(self):
        owner, args, _ = self._preview_fixture()
        output = io.StringIO()
        with self._preview_owners(owner.root, relation="reused") as ports, redirect_stdout(output):
            with self.assertRaises(SystemExit):
                preview.cmd_preview(None, args)
        payload = json.loads(output.getvalue())
        self.assertIn("preview_requires_original_created_instance", payload["error"])
        self.assertFalse(payload["delivery"]["delivery_succeeded"])
        ports.set_url.assert_not_called()
        remote.delete_remote_instance_for_label.assert_not_called()

    def test_preview_identity_is_stable_and_namespaced(self):
        first = preview.preview_identity("/tmp/example", "fix/login", "login")
        second = preview.preview_identity("/tmp/example", "fix/login", "login")
        self.assertEqual(first, second)
        self.assertTrue(first[0].startswith("login-"))
        self.assertTrue(first[1].startswith("preview-"))

    def test_preview_human_success_names_instance_and_label(self):
        message = preview._ready_message({
            "url": "https://preview.example.test",
            "instance": "preview-demo",
            "expires_at": "2026-08-26T00:00:00+00:00",
        }, "preview-label")
        self.assertIn("instance preview-demo", message)
        self.assertIn("label preview-label", message)

    def test_preview_domain_is_dns_safe(self):
        domain = preview.preview_domain("login-1234abcd", "My Plugin", "sandbox.asb.bd")
        self.assertEqual(domain, "login-1234abcd-my-plugin.sandbox.asb.bd")

    def test_preview_domain_rejects_invalid_base(self):
        with self.assertRaisesRegex(ValueError, "base domain"):
            preview.preview_domain("login-1234abcd", "plugin", "bad/domain")


class TestPreviewList(unittest.TestCase):
    def _synthetic_state(self, *, extra_preview=None):
        previews = {
            "p1": {
                "id": "p1",
                "remote": "r1",
                "project_root": "/path/to/p1",
                "instance": "inst1",
                "domain": "p1.sandbox.asb.bd",
                "url": "https://p1.sandbox.asb.bd",
                "login_url": "https://a.test/?sandbox_autologin=SYNTHETIC",
                "zone_id": "z1",
                "dns_record_id": "dns1",
                "expires_at": "2026-11-05T00:00:00+00:00",
            },
            "p2": {
                "id": "p2",
                "remote": "r2",
                "project_root": "/path/to/p2",
                "instance": "inst2",
                "domain": "p2.sandbox.asb.bd",
                "url": "https://p2.sandbox.asb.bd",
                "login_url": "https://a.test/?sandbox_autologin=SYNTHETIC",
                "zone_id": "z2",
                "dns_record_id": "dns2",
                "expires_at": "2026-11-06T00:00:00+00:00",
            },
        }
        if extra_preview:
            previews.update(extra_preview)
        return {"version": 1, "previews": previews}

    def test_preview_list_never_prints_the_saved_url(self):
        urls = (
            "https://a.test/?sandbox_autologin%3DSYNTHETIC",
            "https://a.test/?x=https%3A%2F%2Fb.test%2F%3Fsandbox_autologin%3DSYNTHETIC",
            "https://a.test/?other=SYNTHETIC",
            "https://a.test/#SYNTHETIC",
            "https://SYNTHETIC@a.test/",
            "https://a.test/;token=SYNTHETIC",
            "https://a.test/\\SYNTHETIC",
            "odd:SYNTHETIC",
            {"token": "SYNTHETIC"},
            "https://[SYNTHETIC",
        )
        for raw_url in urls:
            state = self._synthetic_state()
            state["previews"]["p1"]["url"] = raw_url
            for as_json in (True, False):
                with self.subTest(url=raw_url, json=as_json):
                    with tempfile.TemporaryDirectory() as td:
                        state_file = Path(td) / "remote-previews.json"
                        state_file.write_text(json.dumps(state))
                        with patch.object(preview, "_STATE_PATH", state_file):
                            buf = io.StringIO()
                            args = types.SimpleNamespace(action="list", remote=None, json=as_json)
                            with redirect_stdout(buf):
                                preview.cmd_preview(None, args)
                            out = buf.getvalue()
                            self.assertNotIn("SYNTHETIC", out)
                            self.assertIn("https://p1.sandbox.asb.bd", out)
                            self.assertIn("https://p2.sandbox.asb.bd", out)

    def test_preview_list_preserves_public_inventory_fields(self):
        state = self._synthetic_state()
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "remote-previews.json"
            state_file.write_text(json.dumps(state))
            with patch.object(preview, "_STATE_PATH", state_file):
                buf = io.StringIO()
                args = types.SimpleNamespace(action="list", remote="r1", json=True)
                with redirect_stdout(buf):
                    preview.cmd_preview(None, args)
                self.assertEqual(json.loads(buf.getvalue())["previews"], [{
                    "id": "p1", "remote": "r1", "project_root": "/path/to/p1", "instance": "inst1",
                    "domain": "p1.sandbox.asb.bd", "url": "https://p1.sandbox.asb.bd",
                    "zone_id": "z1", "dns_record_id": "dns1",
                    "expires_at": "2026-11-05T00:00:00+00:00",
                }])
                buf = io.StringIO()
                args = types.SimpleNamespace(action="list", remote="r1", json=False)
                with redirect_stdout(buf):
                    preview.cmd_preview(None, args)
                self.assertEqual(buf.getvalue().strip(),
                                 "p1  https://p1.sandbox.asb.bd  expires 2026-11-05T00:00:00+00:00")

    def test_preview_list_survives_a_row_with_no_usable_domain(self):
        state = self._synthetic_state()
        del state["previews"]["p1"]["domain"]
        state["previews"]["p1"]["url"] = "https://[SYNTHETIC"
        for as_json in (True, False):
            with self.subTest(json=as_json), tempfile.TemporaryDirectory() as td:
                state_file = Path(td) / "remote-previews.json"
                state_file.write_text(json.dumps(state))
                with patch.object(preview, "_STATE_PATH", state_file):
                    buf = io.StringIO()
                    args = types.SimpleNamespace(action="list", remote=None, json=as_json)
                    with redirect_stdout(buf):
                        preview.cmd_preview(None, args)
                    out = buf.getvalue()
                    self.assertNotIn("SYNTHETIC", out)
                    self.assertIn("p1", out)
                    self.assertIn("https://p2.sandbox.asb.bd", out)

    def test_preview_list_prints_only_named_fields(self):
        state = self._synthetic_state()
        state["previews"]["p1"]["future_secret"] = "SYNTHETIC"
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "remote-previews.json"
            state_file.write_text(json.dumps(state))
            with patch.object(preview, "_STATE_PATH", state_file):
                for as_json in (True, False):
                    with self.subTest(json=as_json):
                        buf = io.StringIO()
                        args = types.SimpleNamespace(action="list", remote=None, json=as_json)
                        with redirect_stdout(buf):
                            preview.cmd_preview(None, args)
                        out = buf.getvalue()
                        self.assertNotIn("future_secret", out)
                        self.assertNotIn("login_url", out)
                        self.assertNotIn("SYNTHETIC", out)
                        if as_json:
                            payload = json.loads(out)
                            self.assertTrue(payload["ok"])
                            for row in payload["previews"]:
                                self.assertNotIn("future_secret", row)
                                self.assertNotIn("login_url", row)

    def test_preview_list_honours_remote(self):
        state = self._synthetic_state()
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "remote-previews.json"
            state_file.write_text(json.dumps(state))
            with patch.object(preview, "_STATE_PATH", state_file):
                # with remote="r1", only r1's row
                for as_json in (True, False):
                    with self.subTest(remote="r1", json=as_json):
                        buf = io.StringIO()
                        args = types.SimpleNamespace(action="list", remote="r1", json=as_json)
                        with redirect_stdout(buf):
                            preview.cmd_preview(None, args)
                        out = buf.getvalue()
                        self.assertIn("p1", out)
                        self.assertNotIn("p2", out)
                        if as_json:
                            payload = json.loads(out)
                            self.assertEqual(len(payload["previews"]), 1)
                            self.assertEqual(payload["previews"][0]["id"], "p1")

                # with no remote, both
                for as_json in (True, False):
                    with self.subTest(remote=None, json=as_json):
                        buf = io.StringIO()
                        args = types.SimpleNamespace(action="list", remote=None, json=as_json)
                        with redirect_stdout(buf):
                            preview.cmd_preview(None, args)
                        out = buf.getvalue()
                        self.assertIn("p1", out)
                        self.assertIn("p2", out)
                        if as_json:
                            payload = json.loads(out)
                            self.assertEqual(len(payload["previews"]), 2)

    def test_preview_state_keeps_the_login_url(self):
        state = self._synthetic_state()
        raw_json = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode()
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "remote-previews.json"
            state_file.write_bytes(raw_json)
            with patch.object(preview, "_STATE_PATH", state_file):
                args = types.SimpleNamespace(action="list", remote=None, json=True)
                with redirect_stdout(io.StringIO()):
                    preview.cmd_preview(None, args)
                after = state_file.read_bytes()
                self.assertEqual(raw_json, after)
                self.assertIn(b"login_url", after)
                self.assertIn(b"SYNTHETIC", after)

    def test_preview_list_survives_a_row_with_no_expiry(self):
        state = self._synthetic_state()
        del state["previews"]["p1"]["expires_at"]
        state["previews"]["p2"]["expires_at"] = 7
        for as_json in (True, False):
            with self.subTest(json=as_json), tempfile.TemporaryDirectory() as td:
                state_file = Path(td) / "remote-previews.json"
                state_file.write_text(json.dumps(state))
                with patch.object(preview, "_STATE_PATH", state_file):
                    buf = io.StringIO()
                    args = types.SimpleNamespace(action="list", remote=None, json=as_json)
                    with redirect_stdout(buf):
                        preview.cmd_preview(None, args)
                    out = buf.getvalue()
                    if as_json:
                        payload = json.loads(out)
                        self.assertTrue(payload["ok"])
                        self.assertEqual(len(payload["previews"]), 2)
                        ids = [r["id"] for r in payload["previews"]]
                        self.assertIn("p1", ids)
                        self.assertIn("p2", ids)
                    else:
                        self.assertIn("p1", out)
                        self.assertIn("p2", out)


class TestPersonalSecretFile(unittest.TestCase):
    def test_reads_quoted_export_and_environment_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".zshrc.secrets"
            path.write_text("export TOKEN='value with spaces'\nOTHER=two\n")
            self.assertEqual(personal_secrets.read_secret_file(path)["TOKEN"], "value with spaces")
            with patch.dict("os.environ", {"TOKEN": "from-environment"}):
                self.assertEqual(personal_secrets.resolve_secret("TOKEN", path), "from-environment")

    def test_rejects_shell_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".zshrc.secrets"
            path.write_text("export TOKEN=$OTHER\n")
            with self.assertRaisesRegex(personal_secrets.SecretError, "expansion"):
                personal_secrets.read_secret_file(path)

    def test_allows_dollar_in_single_quoted_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".zshrc.secrets"
            path.write_text("export TOKEN='dollar$literal'\n")
            self.assertEqual(personal_secrets.read_secret_file(path)["TOKEN"], "dollar$literal")

    def test_write_secret_is_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".zshrc.secrets"
            personal_secrets.write_secret("TOKEN", "value", path)
            self.assertEqual(personal_secrets.read_secret_file(path)["TOKEN"], "value")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_migrates_only_known_zshrc_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            zshrc = directory / ".zshrc"
            target = directory / ".zshrc.secrets"
            zshrc.write_text("export OPENAI_API_KEY='key'\nexport PATH=/bin\n")
            with patch("sandbox.core._paths.CONFIG_LOCAL", directory / "sandbox.local.yml"):
                self.assertEqual(personal_secrets.migrate_zshrc(target, zshrc), ["OPENAI_API_KEY"])
            self.assertEqual(personal_secrets.read_secret_file(target)["OPENAI_API_KEY"], "key")
            self.assertNotIn("OPENAI_API_KEY", zshrc.read_text())
            self.assertIn("PATH=/bin", zshrc.read_text())

    def test_migrates_configured_zshrc_names(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            zshrc = directory / ".zshrc"
            target = directory / ".zshrc.secrets"
            local = directory / "sandbox.local.yml"
            local.write_text("secret_organizer:\n  zshrc_migrate: [ACME_TOKEN]\n")
            zshrc.write_text("export ACME_TOKEN='key'\nexport OTHER_TOKEN='kept'\n")
            with patch("sandbox.core._paths.CONFIG_LOCAL", local):
                self.assertEqual(personal_secrets.migrate_zshrc(target, zshrc), ["ACME_TOKEN"])
                local.write_text("secret_organizer:\n  zshrc_migrate: [bad name]\n")
                with self.assertRaises(personal_secrets.SecretError):
                    personal_secrets.migrate_zshrc(target, zshrc)
            self.assertIn("OTHER_TOKEN", zshrc.read_text())


class TestHostingSecrets(unittest.TestCase):
    @patch("sandbox.commands.hosting.remote.ssh_run")
    def test_basic_auth_password_is_streamed_to_remote_hash_command(self, ssh_run):
        ssh_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="$2a$14$generated", stderr="",
        )
        hashed = hosting_cmd._remote_basic_auth_hash({"ssh": "alim@example.test"}, "secret-value")
        self.assertEqual(hashed, "$2a$14$generated")
        self.assertEqual(ssh_run.call_args.args[1], "caddy hash-password")
        self.assertEqual(ssh_run.call_args.kwargs["input_data"], "secret-value\n")

    def test_renders_declared_public_and_secret_values(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = _manifest().replace(
                "    cloudflare:\n",
                "    secrets:\n      values:\n        PUBLIC_VALUE: fixed\n      required:\n        PRIVATE_VALUE: TEST_SECRET\n    cloudflare:\n",
            )
            with TestHostingManifest()._write(manifest) as project:
                validated = hosting.validate_manifest(project)
            rendered = hosting.render_env_file(validated, {"TEST_SECRET": "hidden value"})
            self.assertIn("PUBLIC_VALUE=fixed", rendered)
            self.assertIn("PRIVATE_VALUE='hidden value'", rendered)

    def test_renders_exact_pushed_revision_and_ignores_hostile_process_environment(self):
        revision = "a" * 40
        with TestHostingManifest()._write(_manifest_with_derived_revision()) as project:
            validated = hosting.validate_manifest(project)
        with patch.dict("os.environ", {"LENZORA_SOURCE_REVISION": "b" * 40}):
            rendered = hosting.render_env_file(
                validated, {}, pushed_commit_sha=revision,
            )
        self.assertIn(f"LENZORA_SOURCE_REVISION={revision}\n", rendered)
        self.assertNotIn("b" * 40, rendered)

    def test_rejects_missing_malformed_or_noncanonical_pushed_revision(self):
        with TestHostingManifest()._write(_manifest_with_derived_revision()) as project:
            validated = hosting.validate_manifest(project)
        for revision in (None, "abc123", "A" * 40, "a" * 39, "a" * 41):
            with self.subTest(revision=revision):
                with self.assertRaisesRegex(hosting.HostingError, "lowercase 40-hex"):
                    hosting.render_env_file(
                        validated, {}, pushed_commit_sha=revision,
                    )

    def test_manifest_without_derived_environment_keeps_rendering_behavior(self):
        with TestHostingManifest()._write(_manifest()) as project:
            validated = hosting.validate_manifest(project)
        self.assertEqual(
            hosting.render_env_file(validated, {}, pushed_commit_sha="not-a-sha"),
            "",
        )

    def test_basic_auth_secret_is_not_rendered_into_compose_environment(self):
        manifest = _manifest().replace(
            "    cloudflare:\n",
            "    basic_auth:\n      username: lnzr_dev\n      password_secret: BASIC_AUTH_PASSWORD\n    cloudflare:\n",
        )
        with TestHostingManifest()._write(manifest) as project:
            validated = hosting.validate_manifest(project)
        rendered = hosting.render_env_file(validated, {"BASIC_AUTH_PASSWORD": "secret-value"})
        self.assertNotIn("BASIC_AUTH_PASSWORD", rendered)
        self.assertNotIn("secret-value", rendered)

    def test_missing_declared_secret_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = _manifest().replace(
                "    cloudflare:\n",
                "    secrets:\n      required:\n        PRIVATE_VALUE: TEST_SECRET\n    cloudflare:\n",
            )
            with TestHostingManifest()._write(manifest) as project:
                validated = hosting.validate_manifest(project)
            with self.assertRaisesRegex(hosting.HostingError, "TEST_SECRET"):
                hosting.render_env_file(validated, {})

    def test_compose_prefix_selects_the_generated_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with TestHostingManifest()._write(_manifest()) as project:
                validated = hosting.validate_manifest(project)
            command = hosting_cmd._compose_prefix(validated, "/srv/site", "/runtime/override.yml", "/runtime/env")
            self.assertIn("SANDBOX_HOST_ENV_FILE=/runtime/env", command)
            self.assertIn("--env-file /runtime/env", command)

    @patch("sandbox.commands.hosting._remote_checked")
    def test_host_source_uses_manifest_project_not_wordpress_slug(self, mocked):
        target = hosting_cmd._ensure_host_source(
            {"ssh": "ubuntu@example.test"}, "/srv/sandbox", "alimuzzaman-me",
        )
        self.assertEqual(target, "/srv/sandbox/deploy-src/hosts/alimuzzaman-me")
        self.assertIn("deploy-src/hosts/alimuzzaman-me", mocked.call_args.args[1])
        # The owner publication guard refuses a group-writable destination.
        command = mocked.call_args.args[1]
        self.assertTrue(command.startswith("set -e; umask 022;"))
        self.assertLess(command.index("flock -x"), command.index("/deploy-src/hosts/"))


class TestApplyShareNotice(unittest.TestCase):
    """The apply reports a replaced share gate in its result and on stderr."""

    DROPPED = {"links": ["l-aaaaaaaaaaaa"], "sessions": 0, "listed": True, "gate_replaced": True,
               "message": "this apply replaced the share gate: gone"}

    def apply(self, dropped, compose_error=None):
        from sandbox.commands import host_share
        fixture = _HostingOwnerFixture(self)

        def compose(*_args, before_recreate, **_kwargs):
            before_recreate()
            if compose_error:
                raise compose_error
        fixture.compose.side_effect = compose
        stderr = io.StringIO()
        with patch.object(host_share, "before_apply", return_value={"gate": "old"}), \
             patch.object(host_share, "after_apply", return_value=dropped) as self.after, \
             contextlib.redirect_stderr(stderr):
            try:
                return fixture.apply(), stderr.getvalue()
            except RuntimeError as exc:
                return exc, stderr.getvalue()

    def test_a_dropped_link_is_in_the_result_and_on_stderr(self):
        result, stderr = self.apply(self.DROPPED)
        self.assertEqual(result["share_links_dropped"], self.DROPPED)
        self.assertIn("warning: " + self.DROPPED["message"], stderr)
        self.assertEqual(self.after.call_args.args[0], {"gate": "old"})

    @patch("sandbox.commands.hosting._write_remote_text")
    def test_links_are_listed_after_the_build_and_before_the_recreate(self, _write):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "sandbox.hosting.yml").write_text(_manifest())
            Path(directory, "compose.yml").write_text("services: {}\n")
            validated = hosting.validate_manifest(directory)
        steps = []

        def remote(_entry, command, **_kwargs):
            steps.append("build" if " build --with-dependencies" in command else
                         "recreate" if "--force-recreate" in command else "other")
            return ""
        with patch.object(hosting_cmd, "_remote_checked", side_effect=remote):
            hosting_cmd._run_compose({}, validated, "/srv/example", "/srv/runtime", _observed_runtime(),
                                     before_recreate=lambda: steps.append("list"))
        self.assertLess(steps.index("build"), steps.index("list"))
        self.assertEqual(steps[steps.index("list") + 1], "recreate")

    def test_an_apply_that_drops_nothing_says_nothing(self):
        result, stderr = self.apply(None)
        self.assertNotIn("share_links_dropped", result)
        self.assertNotIn("share gate", stderr)

    def test_a_failed_compose_run_still_says_it_and_keeps_its_own_error(self):
        result, stderr = self.apply(self.DROPPED, RuntimeError("compose broke"))
        self.assertIn("compose broke", str(result))
        self.assertIn(self.DROPPED["message"], stderr)


class TestApplyGeneratesSecrets(unittest.TestCase):
    """`sb host apply --generate` creates the missing declared generated secrets."""

    VALIDATED = {"project_root": "/tmp/proj", "manifest_root": "/tmp/proj", "project": "proj",
                 "environment": "production",
                 "secrets": {"required": {"LICENSE": "PROJ_LICENSE"},
                             "generated": {"SALT": "PROJ_SALT", "KEY": "PROJ_KEY"}}}

    def apply(self, *, eligible=True, submitted=False, **fields):
        args = types.SimpleNamespace(remote="remote1", json=True, action="apply", project_dir="/tmp/proj",
                                     environment="production", confirm=True, **fields)
        eligibility = {"eligible": eligible, "code": "durable_context_required", "prepare_argv": ["sb"]}
        with patch.object(hosting_cmd.hosting, "validate_manifest", return_value=dict(self.VALIDATED)), \
             patch.object(hosting_cmd, "_submit_existing_owner_apply", return_value=submitted), \
             patch.object(hosting_cmd, "_validate_apply_source", return_value="main"), \
             patch.object(hosting_cmd, "_host_recovery_eligibility", return_value=eligibility), \
             patch.object(hosting_cmd, "_secret_status", return_value=({}, ["PROJ_LICENSE", "PROJ_SALT"])), \
             patch.object(hosting_cmd.personal_secrets, "hosting_binding_broker_lock"), \
             patch.object(hosting_cmd.personal_secrets, "resolve_secret", return_value=None), \
             patch.object(hosting_cmd.personal_secrets, "write_secret") as write, \
             patch.object(hosting_cmd, "host_target", return_value=None), \
             redirect_stdout(io.StringIO()):
            try:
                hosting_cmd.cmd_host({}, args)
            except SystemExit:
                pass
        return [call.args[0] for call in write.call_args_list]

    def test_the_applying_run_creates_only_missing_generated_secrets(self):
        self.assertEqual(self.apply(generate_secrets=True), ["PROJ_SALT"])

    def test_nothing_is_created_without_the_flag_or_by_a_run_that_does_not_apply(self):
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.apply(generate_secrets=True, eligible=False), [])
        self.assertEqual(self.apply(generate_secrets=True, submitted=True), [])

    def test_a_secret_created_since_the_check_is_kept(self):
        # Another run writes PROJ_SALT after this one read it as missing, before it has the lock.
        secrets = hosting_cmd.personal_secrets
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory).resolve() / "secrets"
            real_lock = secrets.hosting_binding_broker_lock

            def lock_after_the_other_run():
                secrets.write_secret("PROJ_SALT", "other-run", store)
                return real_lock()
            with patch.object(secrets, "secret_file", return_value=store), \
                 patch.dict(os.environ), \
                 patch.object(secrets, "hosting_binding_broker_lock", side_effect=lock_after_the_other_run), \
                 redirect_stdout(io.StringIO()) as output:
                for name in ("PROJ_SALT", "PROJ_KEY", "PROJ_LICENSE"):
                    os.environ.pop(name, None)
                hosting_cmd._cmd_host_secrets(
                    self.VALIDATED, types.SimpleNamespace(generate_secrets=True, json=True))
                values = secrets.read_secret_file(store)
        self.assertEqual(values["PROJ_SALT"], "other-run")
        self.assertTrue(values["PROJ_KEY"])
        report = json.loads(output.getvalue())
        self.assertEqual((report["present"], report["missing"]),
                         (["PROJ_KEY", "PROJ_SALT"], ["PROJ_LICENSE"]))

    def test_the_submitted_apply_carries_the_flag(self):
        with_flag = hosting_cmd._host_apply_argv(
            self.VALIDATED, "remote1", types.SimpleNamespace(generate_secrets=True))
        self.assertEqual(with_flag.count("--generate"), 1)
        self.assertNotIn("--generate", hosting_cmd._host_apply_argv(
            self.VALIDATED, "remote1", types.SimpleNamespace()))


class TestRuntimeApplyRefusalDiagnostics(unittest.TestCase):
    """A refusal must name the input that caused it, not just the verdict."""

    def _reason(self, previous, **overrides):
        arguments = {
            "previous": previous,
            "requested_revision": "a" * 40,
            "config_digest": "digest-1",
            "source_state_identity": _clean_source_identity(),
            "source_state_clean": True,
            "exact_runtime_proven": False,
        }
        arguments.update(overrides)
        return hosting_cmd._runtime_apply_refusal_reason(**arguments)

    def test_staged_predecessor_that_never_proved_itself_is_named(self):
        previous = {
            "config_digest": "digest-1", "staged_revision": "a" * 40,
            "runtime": {"state": "unverified"},
            "source_state_identity": _clean_source_identity(),
        }
        reason = self._reason(previous)
        self.assertEqual(reason["code"], "unproven_staged_revision")
        self.assertEqual(reason["staged_revision"], "a" * 40)
        self.assertEqual(reason["runtime_state"], "unverified")
        self.assertFalse(reason["config_digest_changed"])
        self.assertFalse(reason["source_state_identity_changed"])
        self.assertFalse(reason["exact_runtime_proven"])

    def test_missing_source_state_identity_is_distinguished(self):
        previous = {
            "config_digest": "digest-1", "staged_revision": "a" * 40,
            "runtime": {"state": "pending"}, "source_state_identity": None,
        }
        self.assertEqual(self._reason(previous)["code"],
                         "unknown_source_state_identity")

    def test_recorded_revision_refusal_is_distinguished(self):
        previous = {
            "config_digest": "digest-1", "recorded_revision": "a" * 40,
            "observed_runtime_revision": "a" * 40, "runtime": {"state": "ready"},
            "source_state_identity": _clean_source_identity(),
        }
        reason = self._reason(previous)
        self.assertEqual(reason["code"], "unproven_recorded_revision")
        self.assertEqual(reason["observed_runtime_revision"], "a" * 40)

    def test_refusal_reason_carries_no_credential_bearing_field(self):
        previous = {
            "config_digest": "digest-1", "staged_revision": "a" * 40,
            "runtime": {"state": "unverified"},
            "source_state_identity": _clean_source_identity(),
            "basic_auth": {"password_secret": "SECRET_KEY"},
            "ssh": "ubuntu@example.test",
        }
        reason = self._reason(previous)
        self.assertEqual(set(reason), {
            "code", "requested_revision", "recorded_revision", "staged_revision",
            "observed_runtime_revision", "runtime_state", "config_digest_changed",
            "source_state_identity_changed", "source_state_clean",
            "exact_runtime_proven",
        })

    def test_exception_carries_the_reason_and_states_the_code(self):
        reason = {"code": "unproven_staged_revision"}
        error = hosting_cmd.HostRuntimeApplyRefused(reason)
        self.assertIs(error.detail, reason)
        self.assertEqual(error.code, "unproven_staged_revision")
        self.assertIn("unproven_staged_revision", str(error))
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("check of the running stack", str(error))
        named = hosting_cmd.HostRuntimeApplyRefused({**reason, "evidence_error": "docker ps timed out"})
        self.assertIn("the check of the running stack failed: docker ps timed out", str(named))

    def test_host_recovery_eligibility_surfaces_revision_mismatch(self):
        from sandbox.resources.host_memory.remote import RemoteProtocolError
        with patch("sandbox.commands.hosting._durable_host_context", return_value={"job_id": "j" * 32, "request_id": "r" * 32}), \
             patch("sandbox.delivery.context.require_delivery_capabilities"), \
             patch("sandbox.resources.context.authenticated_target_identity",
                   side_effect=RemoteProtocolError("remote_runtime_revision_mismatch", "mismatch")):
            eligibility = hosting_cmd._host_recovery_eligibility(
                {"project_root": "/path/to/project", "project": "proj", "environment": "env"}, "myvps")
            self.assertFalse(eligibility["eligible"])
            self.assertEqual(eligibility["code"], "remote_runtime_revision_mismatch")
            self.assertIn("remote_runtime_revision_mismatch", eligibility["prerequisite_failures"])

    def test_host_recovery_eligibility_names_why_the_identity_read_failed(self):
        """Feedback 5b993352, 50650fc6: the refusal kept no cause at all."""
        from sandbox.resources.host_memory.remote import RemoteProtocolError
        for error, text in (
                (RemoteProtocolError("remote_target_identity_mismatch", "token=secret"),
                 "the machine that answered is not the registered one"),
                (TimeoutError("token=secret"), "timed out"),
                (RuntimeError("token=secret"), "RuntimeError")):
            with self.subTest(error=type(error).__name__), \
                 patch("sandbox.commands.hosting._durable_host_context",
                       return_value={"job_id": "j" * 32, "request_id": "r" * 32}), \
                 patch("sandbox.delivery.context.require_delivery_capabilities"), \
                 patch("sandbox.resources.context.authenticated_target_identity", side_effect=error):
                eligibility = hosting_cmd._host_recovery_eligibility(
                    {"project_root": "/path/to/project", "project": "proj", "environment": "env"}, "myvps")
                self.assertEqual(eligibility["code"], "recovery_target_identity_unavailable")
                self.assertIn(text, eligibility["target_identity_error"])
                self.assertIn("./sb remote service status myvps", eligibility["target_identity_error"])
                self.assertNotIn("secret", json.dumps(eligibility))

    def _without_control_dns(self, call):
        """Run ``call`` with the control hostname gone from DNS and no recorded origin."""
        from sandbox.resources import context
        entry = {"name": "myvps", "provisioned": True, "control_transport": "https",
                 "control_url": "https://sb-myvps.example.test", "bearer_token": "t",
                 "mcp_service": {"ownership_marker": "a" * 24,
                                 "runtime_revision": "b" * 24}}
        with patch.object(remote, "get_remote", return_value=entry), \
             patch.object(context, "_require_compatible_runtime"), \
             patch.object(remote, "_control_primary_open", side_effect=urllib.error.URLError(
                 socket.gaierror(socket.EAI_NONAME, "no such name"))), \
             patch("sandbox.hosting.server_cli_target.selected_owner_target", return_value=None):
            return call()

    def test_a_missing_control_dns_record_is_named_in_the_identity_refusal(self):
        # Feedback 5a74ded2: a removed record was reported as an unknown machine.
        from sandbox.hosting.recovery.service import RecoveryAuthorityError
        with self.assertRaises(RecoveryAuthorityError) as caught:
            self._without_control_dns(
                lambda: hosting_cmd._authenticated_machine_identity("myvps"))
        self.assertEqual(
            str(caught.exception),
            "recovery_target_identity_unavailable: control host sb-myvps.example.test does not "
            "resolve in DNS; restore its DNS-only A record to the origin")

    def test_host_recovery_eligibility_names_a_missing_control_dns_record(self):
        with patch("sandbox.commands.hosting._durable_host_context",
                   return_value={"job_id": "j" * 32, "request_id": "r" * 32}), \
             patch("sandbox.delivery.context.require_delivery_capabilities"):
            eligibility = self._without_control_dns(lambda: hosting_cmd._host_recovery_eligibility(
                {"project_root": "/path/to/project", "project": "proj", "environment": "env"},
                "myvps"))
        self.assertEqual(eligibility["code"], "control_dns_record_missing")
        self.assertIn("recovery_target_identity_unavailable", eligibility["prerequisite_failures"])
        self.assertIn("sb-myvps.example.test does not resolve", eligibility["target_identity_error"])

    def test_cmd_host_required_evidence_missing_advice_formats_previous_request_id(self):
        die_msg = self._required_evidence_advice(
            {"project_root": "/tmp/proj", "project": "proj", "environment": "production"})
        self.assertIn("--original-request-id req-prev-12345", die_msg)
        self.assertIn("retire-delivery --project-dir /tmp/proj ", die_msg)

    def test_a_stack_retire_advice_names_the_stack_not_its_server_path(self):
        # The stack checkout exists only on the server; a controller copying the
        # server path got server_cli_execution_unavailable (staff-1116).
        die_msg = self._required_evidence_advice(
            {"project_root": "/home/alim/sandbox/runtime/stacks/staff-1116/source/x",
             "manifest_root": "/home/alim/sandbox/runtime/stacks/staff-1116",
             "project": "proj", "environment": "production", "stack": {"slug": "staff-1116"}})
        self.assertIn("retire-delivery --name staff-1116 --remote remote1 ", die_msg)
        self.assertNotIn("/home/alim/sandbox/runtime/stacks", die_msg)
        self.assertIn("--original-request-id req-prev-12345", die_msg)

    def test_a_registration_lock_held_through_the_wait_exits_busy_before_admission(self):
        # Feedback 5fe22743: follows started together collided on the remote's
        # registration lock; the apply must exit LOCK_BUSY_EXIT so the follow
        # retries on its next poll instead of parking the heads as failed.
        from sandbox.hosting import ports
        waits = []

        def lock(*_args, **kwargs):
            if "timeout_seconds" in kwargs:
                waits.append(kwargs["timeout_seconds"])
                raise hosting_cmd.remote.RemoteRegistrationBusy(None)
            return contextlib.nullcontext()

        validated = {"project_root": "/tmp/proj", "project": "proj", "environment": "production"}
        args = types.SimpleNamespace(remote="remote1", json=True, action="apply", project_dir="/tmp/proj",
                                     environment="production", confirm=True, lock_wait=600)
        output = io.StringIO()
        with patch.object(hosting_cmd.remote, "get_remote", return_value={"host": "1.2.3.4"}), \
             patch.object(hosting_cmd.remote, "registered_remote_lock", side_effect=lock), \
             patch.object(hosting_cmd, "_host_recovery_eligibility", return_value={"eligible": True}), \
             patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
             patch.object(hosting_cmd, "_validate_apply_source", return_value="main"), \
             patch.object(hosting_cmd, "RecoveryRepository"), \
             patch.object(hosting_cmd, "_guarded_host_apply_plan", return_value={"records": []}), \
             patch.object(hosting_cmd, "_apply_host") as apply_host, \
             redirect_stdout(output):
            with self.assertRaises(SystemExit) as caught:
                hosting_cmd.cmd_host({}, args)
        self.assertEqual(caught.exception.code, ports.LOCK_BUSY_EXIT)
        payload = json.loads(output.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["code"], "remote_registration_busy")
        self.assertFalse(payload["message"].startswith("remote_registration_busy"))
        self.assertEqual(payload["admission_state"], "not_admitted")
        self.assertEqual(waits, [hosting_cmd._COMPOSE_PUBLISH_MAX_WAIT_SECONDS])
        apply_host.assert_not_called()

    def test_a_refused_apply_prints_the_fields_that_differ(self):
        message = self._required_evidence_advice(
            {"project_root": "/tmp/proj", "project": "proj", "environment": "production"},
            hosting_cmd.DeliveryError("binding_mismatch", ["config_digest", "source.commit"]))
        self.assertIn("binding_mismatch (differs: config_digest, source.commit);", message)

    def _required_evidence_advice(self, validated, exc=None):
        exc = exc or hosting_cmd.DeliveryError("required_evidence_missing")
        args = types.SimpleNamespace(remote="remote1", json=False, action="apply", project_dir="/tmp/proj", environment="production", confirm=True)
        
        with patch.object(hosting_cmd.remote, "get_remote", return_value={"host": "1.2.3.4"}), \
             patch.object(hosting_cmd.remote, "registered_remote_lock",
                          side_effect=lambda *_a, **_kw: contextlib.nullcontext()), \
             patch.object(hosting_cmd, "_host_recovery_eligibility", return_value={"eligible": True}), \
             patch.object(hosting_cmd.hosting, "validate_manifest", return_value=validated), \
             patch.object(hosting_cmd, "_validate_apply_source", return_value="main"), \
             patch.object(hosting_cmd, "RecoveryRepository"), \
             patch.object(hosting_cmd, "_guarded_host_apply_plan", return_value={"records": []}), \
             patch.object(hosting_cmd.hosting, "load_host_state", return_value={"hosts": {"remote1/proj/production": {"hosting_operation": {"request_id": "req-prev-12345"}}}}), \
             patch.object(hosting_cmd.hosting, "desired_runtime", return_value={}), \
             patch.object(hosting_cmd, "_host_port_observation", return_value={
                 "identity": {"target": "machine-1", "uid": 1000, "home": "/home/sandbox"},
                 "engine_id": "engine-1"}), \
             patch.object(hosting_cmd, "_apply_host", side_effect=exc), \
             patch.object(hosting_cmd, "die", side_effect=SystemExit(1)) as mock_die:
            with self.assertRaises(SystemExit):
                hosting_cmd.cmd_host({}, args)
            self.assertTrue(mock_die.called)
            return mock_die.call_args[0][0]


class TestComposeServiceStates(unittest.TestCase):
    def test_summarizes_bounded_service_states(self):
        raw = "web=created\ndb=running\nbad line with spaces\n"
        with patch.object(hosting_cmd, "_remote_checked", return_value=raw):
            self.assertEqual(hosting_cmd._compose_service_states({}, "docker compose"),
                             "db=running, web=created")

    def test_unobservable_states_return_empty(self):
        with patch.object(hosting_cmd, "_remote_checked", side_effect=RuntimeError("ssh")):
            self.assertEqual(hosting_cmd._compose_service_states({}, "docker compose"), "")


class TestEdgeFailureDetail(unittest.TestCase):
    def test_classifies_without_leaking_exception_text(self):
        import socket
        import ssl
        import urllib.error
        cert = urllib.error.URLError(ssl.SSLCertVerificationError("secret-host detail"))
        self.assertIn("Origin CA", hosting_cmd._edge_failure_detail(cert))
        self.assertNotIn("secret-host", hosting_cmd._edge_failure_detail(cert))
        self.assertEqual(hosting_cmd._edge_failure_detail(
            urllib.error.URLError(socket.gaierror())), "DNS resolution failed")
        self.assertEqual(hosting_cmd._edge_failure_detail(
            urllib.error.URLError(ConnectionRefusedError())), "connection refused")
        self.assertEqual(hosting_cmd._edge_failure_detail(ValueError("x")), "route unavailable")


class TestLocalImageApplyLease(unittest.TestCase):
    def test_receipt_bound_apply_uses_the_transfer_target_lease(self):
        digest = "sha256:" + "a" * 64
        lease = MagicMock()
        lease.__enter__.return_value = lease
        with patch("sandbox.transports.remote_local_images.target_image_lease",
                   return_value=lease) as factory:
            with hosting_cmd._local_image_apply_lease(
                    {"project": "app", "environment": "development"},
                    "remote", digest) as acquired:
                self.assertIs(acquired, lease)
        factory.assert_called_once_with("remote", "app", "development", digest, entry=None)
        lease.__exit__.assert_called_once()

    def test_receipt_free_apply_does_not_open_remote_image_coordination(self):
        with patch("sandbox.transports.remote_local_images.target_image_lease") as factory:
            with hosting_cmd._local_image_apply_lease(
                    {"project": "app", "environment": "development"},
                    "remote", None) as acquired:
                self.assertIsNone(acquired)
        factory.assert_not_called()


class TestLocalImageReviewFixes(unittest.TestCase):
    @staticmethod
    def _validated():
        return {"project": "app", "environment": "development",
                "source_root": "/synthetic/source", "secrets": {"required": {}, "generated": {}},
                "compose": {"files": ["compose.yml", "compose.jobs.yml"],
                            "service": "web", "build": False}}

    @staticmethod
    def _observation():
        return {"schema": 1, "engine": "linux/amd64", "config_error": None,
                "services": {"web": {"present": True, "image": "app:test", "pull_policy": None}},
                "images": {"app:test": {"present": True, "id": "sha256:" + "1" * 64,
                    "platform": "linux/amd64", "layers_digest": "sha256:" + "4" * 64,
                    "repo_digests": []}}, "remote_receipt": None}

    def test_remote_compose_model_probes_candidate_inputs_over_stdin(self):
        from tests.test_hosting_local_images import _receipt
        validated = self._validated()
        runtime = {"environment": "SYNTHETIC=value", "compose_override": "services: {}"}
        entry = {"host": "original"}
        with patch.object(hosting_cmd, "_write_remote_text") as write, \
             patch.object(hosting_cmd, "_remote_checked",
                          return_value=json.dumps(self._observation())) as checked:
            hosting_cmd._verify_remote_local_image_model(
                validated, entry, _receipt(), "/remote/source", runtime)
        write.assert_not_called()
        command_text = checked.call_args.args[1]
        self.assertNotIn(runtime["environment"], command_text)
        self.assertNotIn(runtime["compose_override"], command_text)
        self.assertEqual(json.loads(checked.call_args.kwargs["input_data"]), {
            "environment": runtime["environment"], "override": runtime["compose_override"]})
        command = shlex.split(command_text)
        payload = json.loads(base64.b64decode(command[-1]))
        config = payload["config_command"]
        for fragment in ('--env-file "$SANDBOX_HOST_ENV_FILE"',
                         "-f /remote/source/compose.yml", "-f /remote/source/compose.jobs.yml",
                         '-f "${SANDBOX_HOST_ENV_FILE%/*}/compose.override.yml"',
                         "--profile '*' config --format json"):
            self.assertIn(fragment, config)
        self.assertEqual(payload["refs"], ["app:test"])
        self.assertEqual(payload["services"], ["web"])

    def test_remote_compose_reference_and_exact_portable_id_must_match(self):
        from tests.test_hosting_local_images import _receipt
        for reason in ("remote_interpolation", "portable_id", "platform", "layers", "missing", "config", "build_policy"):
            observation = self._observation()
            if reason == "remote_interpolation":
                # The locally verified reference exists, but remote Compose
                # resolves DOCKER_CONTEXT's fallback to a different existing tag.
                observation["services"]["web"]["image"] = "app:default"
                observation["images"]["app:default"] = {**observation["images"]["app:test"]}
            elif reason == "portable_id":
                observation["images"]["app:test"]["id"] = _receipt()["artifacts"]["image-1"]["builder_image_id"]
            elif reason in ("platform", "layers"):
                key = "platform" if reason == "platform" else "layers_digest"
                observation["images"]["app:test"][key] = "different"
            elif reason == "missing":
                observation["services"] = {}
            elif reason == "config":
                observation["config_error"] = "unavailable"
            else:
                observation["services"]["web"]["pull_policy"] = "build"
            with self.subTest(reason=reason), \
                 patch.object(hosting_cmd, "_remote_checked", return_value=json.dumps(observation)):
                with self.assertRaisesRegex(hosting.HostingError, "remote Compose verification refused"):
                    hosting_cmd._verify_remote_local_image_model(
                        self._validated(), {}, _receipt(), "/remote/source",
                        {"environment": "", "compose_override": ""})

    def test_receipt_verifier_rejects_remote_render_after_local_render_matches(self):
        from sandbox.hosting import local_images
        from sandbox.transports import remote_local_images
        from tests.test_hosting_local_images import _receipt
        receipt = _receipt()
        observation = self._observation()
        local_model = self._observation()
        local_model["services"]["web"]["build_digest"] = receipt["services"]["web"]["build_digest"]
        document = {"local_receipt": receipt, "machine_identity": "machine",
                    "registered_host_digest": "host", "daemon_identity": "daemon"}
        remote_model = self._observation()
        remote_model["services"]["web"]["image"] = "app:default"
        with ExitStack() as stack:
            stack.enter_context(patch.object(remote_local_images, "read_receipt", return_value=document))
            stack.enter_context(patch.object(remote_local_images, "observe", return_value=observation))
            stack.enter_context(patch.object(local_images, "compare_remote_receipt", return_value=[]))
            stack.enter_context(patch.object(local_images, "observe_local_model", return_value=local_model))
            stack.enter_context(patch.object(hosting, "render_env_file", return_value=""))
            stack.enter_context(patch.object(remote, "resolve_sandbox_home", return_value="/srv/sandbox"))
            stack.enter_context(patch("sandbox.delivery.context.registered_host_digest", return_value="host"))
            checked = stack.enter_context(patch.object(hosting_cmd, "_remote_checked",
                side_effect=["daemon", json.dumps(remote_model)]))
            with self.assertRaisesRegex(hosting.HostingError, "remote Compose verification refused"):
                hosting_cmd._verify_receipt_bound_local_images(
                    self._validated(), {}, "target", "sha256:" + "a" * 64,
                    receipt["commit"], receipt["source_revision"], "machine", {},
                    source_dir="/remote/source",
                    runtime={"environment": "", "compose_override": ""})
            self.assertEqual(checked.call_count, 2)

    def test_receipt_verifier_containerd_v2_accepts_manifest_digest_only_when_proven_and_consistent(self):
        from sandbox.hosting import local_images
        from sandbox.transports import remote_local_images
        from tests.test_hosting_local_images import SharedBundleReceiptTests

        receipt = SharedBundleReceiptTests.receipt()
        manifest_id = receipt["artifacts"]["image-1"]["manifest_digest"]
        config_id = receipt["artifacts"]["image-1"]["image_id"]
        builder_id = receipt["artifacts"]["image-1"]["builder_image_id"]

        for case in (
            "valid_containerd",
            "initial_classic",
            "initial_unproven",
            "remote_model_classic",
            "remote_model_unproven",
            "initial_builder_id",
            "remote_model_drifted_to_config_digest",
            "remote_model_builder_id",
        ):
            initial = self._observation()
            initial["image_store"] = "containerd"
            initial["images"]["app:test"]["id"] = manifest_id
            local_model = self._observation()
            local_model["services"]["web"]["build_digest"] = receipt["services"]["web"]["build_digest"]
            remote_model = self._observation()
            remote_model["image_store"] = "containerd"
            remote_model["images"]["app:test"]["id"] = manifest_id
            document = local_images.remote_receipt_document(
                receipt, {"app:test": {"id": manifest_id, "artifact": "image-1"}}, verified_at="synthetic")
            document.update(machine_identity="machine", registered_host_digest="host", daemon_identity="daemon")
            initial["remote_receipt"] = {"state": "present", "document": document}

            if case == "initial_classic":
                initial["image_store"] = "classic"
            elif case == "initial_unproven":
                initial["image_store"] = None
            elif case == "remote_model_classic":
                remote_model["image_store"] = "classic"
            elif case == "remote_model_unproven":
                remote_model["image_store"] = None
            elif case == "initial_builder_id":
                initial["images"]["app:test"]["id"] = builder_id
            elif case == "remote_model_drifted_to_config_digest":
                remote_model["images"]["app:test"]["id"] = config_id
            elif case == "remote_model_builder_id":
                remote_model["images"]["app:test"]["id"] = builder_id

            with self.subTest(case=case), ExitStack() as stack:
                stack.enter_context(patch.object(remote_local_images, "read_receipt", return_value=document))
                stack.enter_context(patch.object(remote_local_images, "observe", return_value=initial))
                stack.enter_context(patch.object(local_images, "observe_local_model", return_value=local_model))
                stack.enter_context(patch.object(hosting, "render_env_file", return_value=""))
                stack.enter_context(patch.object(remote, "resolve_sandbox_home", return_value="/srv/sandbox"))
                stack.enter_context(patch("sandbox.delivery.context.registered_host_digest", return_value="host"))
                stack.enter_context(patch.object(
                    hosting_cmd, "_remote_checked", side_effect=["daemon", json.dumps(remote_model)]))
                if case == "valid_containerd":
                    verified = hosting_cmd._verify_receipt_bound_local_images(
                        self._validated(), {}, "target", "sha256:" + "a" * 64,
                        receipt["commit"], receipt["source_revision"], "machine", {},
                        source_dir="/remote/source",
                        runtime={"environment": "", "compose_override": ""})
                    self.assertEqual(verified["local_receipt_digest"], receipt["receipt_digest"])
                else:
                    with self.assertRaises(hosting.HostingError):
                        hosting_cmd._verify_receipt_bound_local_images(
                            self._validated(), {}, "target", "sha256:" + "a" * 64,
                            receipt["commit"], receipt["source_revision"], "machine", {},
                            source_dir="/remote/source",
                            runtime={"environment": "", "compose_override": ""})

    def test_receipt_verifier_returns_delivered_images_excluding_pinned_refs(self):
        from sandbox.hosting import local_images
        from sandbox.transports import remote_local_images
        from tests.test_hosting_local_images import SharedBundleReceiptTests

        receipt = json.loads(json.dumps(SharedBundleReceiptTests.receipt()))
        pinned_ref = "docker.io/library/redis:7@sha256:" + "e" * 64
        pinned_digest = local_images.canonical_digest({"image": pinned_ref, "build": None})
        receipt["services"]["cache"] = {
            "role": "background", "image": pinned_ref,
            "build_digest": pinned_digest, "source": "pinned", "artifact": None,
        }
        receipt["build_config_digest"] = local_images.canonical_digest(
            {name: svc["build_digest"] for name, svc in receipt["services"].items()})
        receipt = local_images.seal_receipt({k: v for k, v in receipt.items() if k != "receipt_digest"})

        for store, expected_id in (
            ("containerd", receipt["artifacts"]["image-1"]["manifest_digest"]),
            ("classic", receipt["artifacts"]["image-1"]["config_digest"]),
        ):
            with self.subTest(store=store):
                initial = self._observation()
                initial["image_store"] = store
                initial["images"]["app:test"]["id"] = expected_id
                initial["images"][pinned_ref] = {
                    "present": True, "id": "sha256:" + "d" * 64,
                    "platform": "linux/amd64", "layers_digest": "sha256:" + "f" * 64,
                    "repo_digests": ["redis@sha256:" + "e" * 64],
                }
                local_model = self._observation()
                local_model["services"]["web"]["build_digest"] = receipt["services"]["web"]["build_digest"]
                local_model["services"]["cache"] = {"present": True, "image": pinned_ref, "build_digest": pinned_digest}
                remote_model = json.loads(json.dumps(initial))
                remote_model["services"]["cache"] = {"present": True, "image": pinned_ref, "pull_policy": None}
                document = local_images.remote_receipt_document(
                    receipt, {
                        "app:test": {"id": expected_id, "artifact": "image-1"},
                        pinned_ref: {"id": "sha256:" + "d" * 64, "artifact": None},
                    }, verified_at="synthetic")
                document.update(machine_identity="machine", registered_host_digest="host", daemon_identity="daemon")
                initial["remote_receipt"] = {"state": "present", "document": document}
                validated = {**self._validated(), "compose": {
                    **self._validated()["compose"], "background_services": ["cache"]}}

                with ExitStack() as stack:
                    stack.enter_context(patch.object(remote_local_images, "read_receipt", return_value=document))
                    stack.enter_context(patch.object(remote_local_images, "observe", return_value=initial))
                    stack.enter_context(patch.object(local_images, "observe_local_model", return_value=local_model))
                    stack.enter_context(patch.object(hosting, "render_env_file", return_value=""))
                    stack.enter_context(patch.object(remote, "resolve_sandbox_home", return_value="/srv/sandbox"))
                    stack.enter_context(patch("sandbox.delivery.context.registered_host_digest", return_value="host"))
                    stack.enter_context(patch.object(
                        hosting_cmd, "_remote_checked", side_effect=["daemon", json.dumps(remote_model)]))
                    verified = hosting_cmd._verify_receipt_bound_local_images(
                        validated, {}, "target", "sha256:" + "a" * 64,
                        receipt["commit"], receipt["source_revision"], "machine", {},
                        source_dir="/remote/source",
                        runtime={"environment": "", "compose_override": ""})
                self.assertEqual(verified["delivered_images"], {"app:test": expected_id})

    @staticmethod
    def _push_args():
        return types.SimpleNamespace(confirm=True, remote="target", receipt="/synthetic/receipt.json",
                                     timeout=60, artifact_timeout=30, json=True)

    def test_push_local_pins_registration_through_readiness_authentication_and_publication(self):
        from sandbox.transports import remote_local_images
        active = [False]
        events = []
        entry = {"provisioned": True, "host": "original"}
        @contextmanager
        def lock(name):
            self.assertEqual(name, remote.registration_lock_name("target"))
            active[0] = True
            yield
            active[0] = False
        def lookup(name):
            self.assertTrue(active[0])
            events.append("resolve")
            return entry
        def ready(root, name, *, target):
            self.assertTrue(active[0])
            self.assertIs(target.remote, entry)
            self.assertEqual(target.remote_name, "target")
            self.assertEqual(target.sources["remote_selection"], "explicit")
            events.append("ready")
        def authenticate(name):
            self.assertTrue(active[0])
            events.append("authenticate")
            return "machine"
        def transfer(*args, **kwargs):
            self.assertTrue(active[0])
            self.assertIs(kwargs["entry"], entry)
            events.append("publish")
            return {"receipt": {"schema": "sandbox.host.local-images.v1", "receipt_digest": "local"}, "remote_receipt_digest": "remote",
                    "loaded": [], "skipped": []}
        with patch.object(remote, "registered_remote_lock", side_effect=lock), \
             patch.object(remote, "get_remote", side_effect=lookup) as get_remote, \
             patch("sandbox.readiness.gate.require_ready", side_effect=ready), \
             patch.object(remote, "resolve_sandbox_home", return_value="/srv/sandbox"), \
             patch.object(hosting_cmd, "_authenticated_machine_identity", side_effect=authenticate), \
             patch("sandbox.delivery.context.registered_host_digest", return_value="host"), \
             patch.object(remote_local_images, "push_receipt", side_effect=transfer), \
             redirect_stdout(io.StringIO()):
            hosting_cmd._cmd_host_image_push_local(self._push_args())
        self.assertEqual(events, ["resolve", "ready", "authenticate", "publish"])
        get_remote.assert_called_once_with("target")
        self.assertFalse(active[0])

    def test_push_local_publication_failure_preserves_unknown_json(self):
        from sandbox.transports import remote_local_images

        def transfer(*_args, **kwargs):
            return remote_local_images.publish(
                "target", {"synthetic": "publication"}, entry=kwargs["entry"])

        for failure in (OSError("synthetic private detail"),
                        types.SimpleNamespace(returncode=0, stdout=b"[" * 2000)):
            output = io.StringIO()

            def reply(*_args, **_kwargs):
                if isinstance(failure, Exception):
                    raise failure
                return failure

            with self.subTest(failure=type(failure).__name__), \
                 patch.object(remote, "registered_remote_lock"), \
                 patch.object(remote, "get_remote", return_value={"provisioned": True}), \
                 patch("sandbox.readiness.gate.require_ready"), \
                 patch.object(remote, "resolve_sandbox_home", return_value="/synthetic"), \
                 patch.object(hosting_cmd, "_authenticated_machine_identity", return_value="machine"), \
                 patch("sandbox.delivery.context.registered_host_digest", return_value="host"), \
                 patch.object(remote_local_images, "push_receipt", side_effect=transfer), \
                 patch.object(remote, "ssh_run", side_effect=reply) as ssh, \
                 redirect_stdout(output):
                with self.assertRaises(SystemExit) as caught:
                    hosting_cmd._cmd_host_image_push_local(self._push_args())
            self.assertEqual(caught.exception.code, 1)
            self.assertEqual(json.loads(output.getvalue()), {
                "ok": False, "code": "local_images_receipt_publish_unknown",
                "message": "local image transport failed"})
            ssh.assert_called_once()

    def test_push_local_readiness_refusal_preserves_typed_json_before_any_transfer(self):
        from sandbox.readiness.errors import RemoteNotReadyError
        from sandbox.transports import remote_local_images
        refusal = RemoteNotReadyError({"aspect": "capacity", "reason": "full",
                                       "remedy": "./sb remote readiness target"},
                                      remote="target", selection="explicit")
        output = io.StringIO()
        with patch.object(remote, "registered_remote_lock", return_value=nullcontext()), \
             patch.object(remote, "get_remote", return_value={"provisioned": True}), \
             patch("sandbox.readiness.gate.require_ready", side_effect=refusal), \
             patch.object(hosting_cmd, "_authenticated_machine_identity") as authenticate, \
             patch.object(remote_local_images, "push_receipt") as transfer, redirect_stdout(output):
            with self.assertRaises(SystemExit):
                hosting_cmd._cmd_host_image_push_local(self._push_args())
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "remote_not_ready_capacity")
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["side_effects"], {"staging_started": False, "bytes_transferred": 0})
        self.assertEqual(payload["remote_selection"], "explicit")
        authenticate.assert_not_called()
        transfer.assert_not_called()

    def test_push_local_readiness_gate_statically_precedes_transfer(self):
        import ast
        import inspect
        function = ast.parse(inspect.getsource(hosting_cmd._cmd_host_image_push_local))
        calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
        ready = next(call for call in calls if getattr(call.func, "id", None) == "require_ready")
        push = next(call for call in calls if getattr(call.func, "attr", None) == "push_receipt")
        self.assertLess(ready.lineno, push.lineno)
        self.assertIn("target", [keyword.arg for keyword in ready.keywords])


class TestHostRemoteRequiredFirst(unittest.TestCase):
    def test_plan_without_remote_refuses_before_reading_manifest(self):
        args = types.SimpleNamespace(action="plan", remote=None, project_dir="/tmp/x",
                                     environment="production", json=False, initializer=None)
        with patch.object(hosting_cmd.hosting, "validate_manifest") as validate, \
                patch.object(hosting_cmd, "die", side_effect=SystemExit(2)) as die:
            with self.assertRaises(SystemExit):
                hosting_cmd.cmd_host({}, args)
        validate.assert_not_called()
        self.assertIn("--remote is required", die.call_args[0][0])


class TestBuildSecretFingerprint(unittest.TestCase):
    def setUp(self):
        self.inputs = {"BROWSER_DSN": "value", "UPLOAD_TOKEN": "presence",
                       "UPLOAD_ORG": "value", "UPLOAD_PROJECT": "value"}
        self.values = {"BROWSER_DSN": "https://synthetic-dsn.invalid/one",
                       "UPLOAD_TOKEN": "synthetic-upload-token-one",
                       "UPLOAD_ORG": "synthetic-org-one", "UPLOAD_PROJECT": "synthetic-project-one"}
        provider = {"provider": "hmac_sha256_v1", "inputs": self.inputs}
        self.validated = {"secrets": {"values": self.values, "required": {}, "generated": {}},
                          "deploy": {"require_clean": True, "derived_environment": {"BUILD_FP": provider}}}
        self.validated["deploy"]["derived_environment"] = hosting._derived_environment(
            self.validated["deploy"], self.validated["secrets"])

    def fingerprint(self, **changes):
        from copy import deepcopy
        validated = deepcopy(self.validated)
        validated["secrets"]["values"].update(changes)
        return hosting.resolve_environment(validated, {})["BUILD_FP"]

    def test_value_rotations_change_identity_and_token_value_rotation_does_not(self):
        original = self.fingerprint()
        self.assertRegex(original, r"^[0-9a-f]{32}$")
        # Independently generated with Node createHmac; locks the v1 wire framing.
        self.assertEqual(original, "2575ea87dfcaf6a4ec9fd36f5b719c39")
        for key in ("BROWSER_DSN", "UPLOAD_ORG", "UPLOAD_PROJECT"):
            with self.subTest(input=key):
                self.assertNotEqual(original, self.fingerprint(**{key: self.values[key] + "-rotated"}))
        self.assertNotEqual(original, self.fingerprint(UPLOAD_TOKEN=""))
        self.assertEqual(original, self.fingerprint(UPLOAD_TOKEN="synthetic-upload-token-rotated"))

    def test_serialization_is_framed_order_independent_and_never_emits_inputs(self):
        from copy import deepcopy
        original = self.fingerprint()
        reversed_input = deepcopy(self.validated)
        reversed_input["deploy"]["derived_environment"]["BUILD_FP"]["inputs"] = dict(reversed(list(self.inputs.items())))
        self.assertEqual(original, hosting.resolve_environment(reversed_input, {})["BUILD_FP"])
        self.assertNotEqual(self.fingerprint(UPLOAD_ORG="ab", UPLOAD_PROJECT="c"),
                            self.fingerprint(UPLOAD_ORG="a", UPLOAD_PROJECT="bc"))
        output = io.StringIO()
        with redirect_stdout(output), contextlib.redirect_stderr(output):
            self.fingerprint()
        self.assertEqual(output.getvalue(), "")
        self.assertTrue(all(value not in original for value in self.values.values()))

    def test_validation_rejects_unknown_modes_inputs_options_and_chains_without_echo(self):
        from copy import deepcopy
        for provider in [
            {"provider": "hmac_sha256_v1", "inputs": {"BROWSER_DSN": "unsafe-mode"}},
            {"provider": "hmac_sha256_v1", "inputs": {"UNDECLARED": "value"}},
            {"provider": "hmac_sha256_v1", "inputs": {"BUILD_FP": "value"}},
            {"provider": "hmac_sha256_v1", "inputs": {}},
            {"provider": "hmac_sha256_v1", "inputs": self.inputs, "key": "synthetic-private-input"},
        ]:
            deploy = deepcopy(self.validated["deploy"])
            deploy["derived_environment"]["BUILD_FP"] = provider
            with self.assertRaises(hosting.HostingError) as error:
                hosting._derived_environment(deploy, self.validated["secrets"])
            self.assertNotIn("synthetic-private-input", str(error.exception))

    def test_value_mode_warns_once_for_required_and_generated_inputs_without_values(self):
        for source in ("required", "generated"):
            with self.subTest(source=source):
                manifest = _manifest_with_derived_revision().replace(
                    "    cloudflare:\n", "    secrets:\n      " + source + ":\n        PRIVATE_INPUT: SYNTHETIC_SOURCE\n    cloudflare:\n")
                manifest = manifest.replace("        LENZORA_SOURCE_REVISION: pushed_commit_sha\n",
                    "        BUILD_FP:\n          provider: hmac_sha256_v1\n          inputs:\n            PRIVATE_INPUT: value\n"
                    "        SECOND_FP:\n          provider: hmac_sha256_v1\n          inputs:\n            PRIVATE_INPUT: value\n")
                with TestHostingManifest()._write(manifest) as project:
                    validated = hosting.validate_manifest(project)
                resolved = hosting.resolve_environment(validated, {"SYNTHETIC_SOURCE": "synthetic-private-value-123"})
                self.assertRegex(resolved["BUILD_FP"], r"^[0-9a-f]{32}$")
                plan = hosting.desired_plan(validated, "203.0.113.10")
                self.assertEqual(validated["warnings"], plan["warnings"])
                self.assertEqual(len(plan["warnings"]), 1)
                warning = plan["warnings"][0]
                self.assertEqual(warning.count("PRIVATE_INPUT"), 1)
                self.assertIn("hash is guessable if the secret is low-entropy", warning)
                self.assertNotIn("SYNTHETIC_SOURCE", warning)
                for payload in (validated, plan):
                    for as_json in (False, True):
                        output = io.StringIO()
                        with redirect_stdout(output):
                            hosting_cmd._emit(payload, as_json)
                        self.assertEqual(output.getvalue().count(warning), 1)
                        self.assertNotIn("synthetic-private-value-123", output.getvalue())

    def test_value_literals_and_presence_inputs_need_no_guessability_warning(self):
        self.assertEqual(hosting._fingerprint_warnings(self.validated["deploy"], self.validated["secrets"]), [])
        secrets = {"values": {}, "required": {"TOKEN": "SYNTHETIC_SOURCE"}, "generated": {}}
        deploy = {"derived_environment": {"BUILD_FP": {
            "provider": "hmac_sha256_v1", "inputs": {"TOKEN": "presence"}}}}
        self.assertEqual(hosting._fingerprint_warnings(deploy, secrets), [])

    def test_required_and_generated_presence_is_true_or_resolution_fails(self):
        for source in ("required", "generated"):
            with self.subTest(source=source):
                secrets = {"values": {}, "required": {}, "generated": {}}
                secrets[source]["TOKEN"] = "SYNTHETIC_SOURCE"
                deploy = {"require_clean": True, "derived_environment": {"BUILD_FP": {
                    "provider": "hmac_sha256_v1", "inputs": {"TOKEN": "presence"}}}}
                deploy["derived_environment"] = hosting._derived_environment(deploy, secrets)
                validated = {"secrets": secrets, "deploy": deploy}
                first = hosting.resolve_environment(validated, {"SYNTHETIC_SOURCE": "synthetic-token-one"})
                rotated = hosting.resolve_environment(validated, {"SYNTHETIC_SOURCE": "synthetic-token-two"})
                self.assertEqual(first["BUILD_FP"], rotated["BUILD_FP"])
                for values in ({}, {"SYNTHETIC_SOURCE": ""}):
                    with self.assertRaisesRegex(hosting.HostingError, "required hosting secret is missing"):
                        hosting.resolve_environment(validated, values)

    def test_plan_metadata_has_no_inputs_and_runtime_env_checks_exclude_build_fingerprint(self):
        manifest = _manifest_with_derived_revision().replace(
            "    cloudflare:\n", "    secrets:\n      values:\n        BROWSER_DSN: synthetic-dsn\n    cloudflare:\n")
        manifest = manifest.replace("        LENZORA_SOURCE_REVISION: pushed_commit_sha\n",
            "        BUILD_FP:\n          provider: hmac_sha256_v1\n          inputs:\n            BROWSER_DSN: value\n")
        with TestHostingManifest()._write(manifest) as project:
            validated = hosting.validate_manifest(project)
            plan = hosting.desired_runtime(validated, "synthetic-remote")
        self.assertEqual(plan["derived_environment"], [{"key": "BUILD_FP", "provider": "hmac_sha256_v1", "resolved_at_apply": True}])
        self.assertNotIn("synthetic-dsn", json.dumps(plan))
        self.assertNotIn("BROWSER_DSN", json.dumps(plan["derived_environment"]))
        self.assertEqual(hosting_cmd._verify_remote_derived_environment({}, validated, "src", "runtime", "a" * 40),
                         {"state": "not_declared", "checks": []})
        self.assertTrue(hosting_cmd._host_observation_is_exact_ready(validated, {
            "complete": True, "topology": {"state": "ready"}, "health": {"state": "ready"},
            "source_revision": {"state": "not_declared", "checks": []},
        }, "a" * 40))


class PersonalCredentialScopeCompatibilityTests(unittest.TestCase):
    """Caller compatibility under synthetic legacy boundaries, not CLI startup proof."""

    def test_default_and_explicit_scope_keep_validate_contract_with_optional_remote(self):
        for remote_name in (None, "fixture-personal-remote"):
            observed = []
            for scope in (None, "personal-local"):
                args = types.SimpleNamespace(action="validate", json=True, project_dir="/synthetic/project",
                                             environment="fixture", remote=remote_name)
                if scope is not None:
                    args.credential_scope = scope
                validated = {"project": "fixture-project", "environment": "fixture",
                             "secrets": {"required": {"TOKEN": "PROVIDER_TOKEN"},
                                         "generated": {"PASSWORD": "GENERATED_PASSWORD"}}}
                output = io.StringIO()
                with patch.object(hosting, "validate_manifest", return_value=validated) as validate, \
                        patch.object(remote, "get_remote", side_effect=AssertionError("validate must not connect")), \
                        patch.object(hosting_cmd, "_secret_status", side_effect=AssertionError("validate must not read keys")), \
                        redirect_stdout(output):
                    hosting_cmd.cmd_host({}, args)
                validate.assert_called_once_with("/synthetic/project", "fixture")
                payload = json.loads(output.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["secrets"], validated["secrets"])
                observed.append(payload)
            self.assertEqual(observed[0], observed[1])
