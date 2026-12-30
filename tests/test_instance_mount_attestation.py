"""Source-only mount-attestation contracts for the ready ensure fast path."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandbox.core import _docker, _instances  # noqa: E402


class _Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def _inspect_run(mounts_by_service, *, unavailable=False, malformed=False,
                 state="running"):
    """Return a source-only Docker observation fake for every web plane."""
    def run(command, **_kwargs):
        if unavailable:
            return _Result(1, "")
        if command[:4] == ["docker", "ps", "-a", "-q"]:
            label = next(item for item in command if item.startswith("label=com.docker.compose.service="))
            service = label.rsplit("=", 1)[-1]
            return _Result(0, f"container-{service}\n")
        if command[:2] == ["docker", "inspect"]:
            service = command[2].removeprefix("container-")
            document = {
                "State": {"Status": state},
                "Mounts": "malformed" if malformed else mounts_by_service[service],
            }
            return _Result(0, json.dumps([document]))
        raise AssertionError(command)
    return run


class TestSourceMountAttestation(unittest.TestCase):
    def setUp(self):
        # These cases own mount attestation; engine refusal has separate tests.
        probe = mock.patch.object(_instances, "docker_daemon_preflight", return_value={"ok": True})
        probe.start()
        self.addCleanup(probe.stop)

    def _mounts(self, sources):
        # Reverse order and include a non-source bind to prove the source set is
        # canonical and order-independent without treating generated state as a source bind.
        return [
            {"Type": "bind", "Source": source, "Destination": source, "RW": False}
            for source in reversed(sources)
        ] + [{"Type": "bind", "Source": "/runtime/wp-fixture",
               "Destination": "/var/www/html", "RW": True}]

    def test_apache_nginx_and_litespeed_accept_equal_canonical_source_sets(self):
        sources = ["/tmp/plugins-home", "/tmp/extra-source"]
        for server, services in (("apache", ("wp",)),
                                 ("nginx", ("wp", "nginx")),
                                 ("litespeed", ("wp",))):
            mounts = {service: self._mounts(sources) for service in services}
            with self.subTest(server=server), \
                    mock.patch.object(_docker, "run", _inspect_run(mounts)):
                result = _docker.attest_source_mounts("fixture", server,
                                                      ["/tmp/unused/../plugins-home", *sources[1:]])
            self.assertEqual(result, {"ok": True})

    def test_added_removed_or_changed_source_bind_refuses_as_drift(self):
        sources = ["/tmp/plugins-home", "/tmp/extra-source"]
        cases = {
            "added": sources + ["/tmp/unexpected"],
            "removed": [sources[0]],
            "writable": sources,
            "destination_changed": sources,
        }
        for case, observed_sources in cases.items():
            mounts = {"wp": self._mounts(observed_sources)}
            if case == "writable":
                mounts["wp"][0]["RW"] = True
            if case == "destination_changed":
                mounts["wp"][0]["Destination"] = "/tmp/changed-destination"
            with self.subTest(case=case), mock.patch.object(_docker, "run", _inspect_run(mounts)):
                result = _docker.attest_source_mounts("fixture", "apache", sources)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "instance_mount_drift")
            self.assertEqual(result["drift"]["service"], "wp")
            if case == "writable":
                self.assertEqual(result["drift"]["writable"], 1)

    def test_unavailable_or_malformed_docker_evidence_refuses_without_fallback(self):
        sources = ["/tmp/plugins-home"]
        for label, fake in (("unavailable", _inspect_run({}, unavailable=True)),
                            ("malformed", _inspect_run({}, malformed=True))):
            with self.subTest(label=label), mock.patch.object(_docker, "run", fake):
                result = _docker.attest_source_mounts("fixture", "apache", sources)
            self.assertEqual(result, {"ok": False, "code": "instance_mount_state_unavailable"})

    def test_stopped_container_is_reported_separately_from_unavailable_state(self):
        sources = ["/tmp/plugins-home"]
        mounts = {"wp": self._mounts(sources)}
        with mock.patch.object(_docker, "run", _inspect_run(mounts, state="exited")):
            result = _docker.attest_source_mounts("fixture", "apache", sources)
        self.assertEqual(result, {"ok": False, "code": "instance_runtime_stopped"})

    def test_stopped_ready_instance_guides_operator_to_start_the_compose_set(self):
        result = _instances._mount_attestation_refusal(
            "instance_runtime_stopped", "/project", "fixture",
        )
        self.assertEqual(result["error"]["code"], "instance_runtime_stopped")
        self.assertIn("sb up --instance fixture", result["error"]["message"])
        self.assertIn("could not start them", result["error"]["message"])

    def _ensure_stopped(self, attest_results, started):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "plugins-home").mkdir()

            class State:
                ConfigError = RuntimeError

                @staticmethod
                @contextlib.contextmanager
                def project_lock(_value):
                    yield

                @staticmethod
                def load_project_config(_project, label=None):
                    return {"root": str(root), "server": "apache", "plugins": []}

                @staticmethod
                def registry_get(_root, label=None):
                    return {"instance": "fixture", "status": "ready", "server": "apache"}

            with mock.patch.object(_instances, "_core", return_value=State()), \
                    mock.patch.object(_instances, "_desired_source_mounts", return_value={}), \
                    mock.patch.object(_instances, "attest_source_mounts",
                                      side_effect=attest_results) as attest, \
                    mock.patch.object(_instances, "_start_stopped_instance",
                                      return_value=started) as start, \
                    mock.patch.object(_instances, "_resolve_port_conflicts", side_effect=AssertionError):
                result = _instances.ensure_instance(
                    {"defaults": {"plugins_home": str(root / "plugins-home")}}, str(root))
        return result, attest, start

    def test_ensure_starts_a_stopped_instance_then_attests_again(self):
        result, attest, start = self._ensure_stopped(
            [{"ok": False, "code": "instance_runtime_stopped"},
             {"ok": False, "code": "instance_mount_drift"}], None)
        start.assert_called_once_with("fixture")
        self.assertEqual(attest.call_count, 2)
        self.assertEqual(result["error"]["code"], "instance_mount_drift")

    def test_ensure_refuses_when_starting_a_stopped_instance_fails(self):
        result, attest, start = self._ensure_stopped(
            [{"ok": False, "code": "instance_runtime_stopped"}],
            "compose_up_failed: pull access denied")
        start.assert_called_once_with("fixture")
        self.assertEqual(attest.call_count, 1)
        self.assertEqual(result["error"]["code"], "instance_runtime_stopped")
        self.assertIn("compose_up_failed: pull access denied", result["error"]["message"])
        self.assertIn("rerun `sb ensure --project-dir ", result["error"]["message"])

    def test_start_failure_detail_is_the_typed_error_of_sb_up(self):
        typed = mock.Mock(returncode=1, stderr="noise\n", stdout="progress\n" + json.dumps(
            {"ok": False, "error": {"code": "docker_address_pools_exhausted",
                                    "message": "no free pool"}}) + "\n")
        plain = mock.Mock(returncode=1, stdout="", stderr="error: boom\ntrailing\n")
        with mock.patch.object(_instances.subprocess, "run", side_effect=[
                typed, plain, mock.Mock(returncode=0, stdout="", stderr="")]):
            self.assertEqual(_instances._start_stopped_instance("fixture"),
                             "docker_address_pools_exhausted: no free pool")
            self.assertEqual(_instances._start_stopped_instance("fixture"), "error: boom")
            self.assertIsNone(_instances._start_stopped_instance("fixture"))

    def test_ready_refusal_precedes_every_write_capable_ensure_step(self):
        missing_plugins_home = Path(tempfile.mkdtemp()) / "not-created"
        locks = []

        class State:
            ConfigError = RuntimeError

            @staticmethod
            @contextlib.contextmanager
            def project_lock(value):
                locks.append(value)
                yield

            @staticmethod
            def load_project_config(_project, label=None):
                return {"root": "/project", "server": "nginx"}

            @staticmethod
            def registry_get(_root, label=None):
                return {"instance": "fixture", "status": "ready", "server": "nginx"}

            registry_put = mock.Mock()

        state = State()
        cfg = {"defaults": {"plugins_home": str(missing_plugins_home)}}
        writes = ["_resolve_port_conflicts", "_write_local_yaml", "write_compose_files",
                  "prepare_php_extension_runtime", "_wire_project_plugins", "_wire_project_themes"]
        patches = [mock.patch.object(_instances, name, side_effect=AssertionError(name)) for name in writes]
        with mock.patch.object(_instances, "_core", return_value=state), \
                mock.patch.object(_instances, "_instance_reachable", return_value=False), \
                mock.patch.object(_instances, "attest_source_mounts") as attest, \
                contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = _instances.ensure_instance(cfg, "/project")

        self.assertFalse(missing_plugins_home.exists())
        self.assertEqual(result["error"]["code"], "instance_mount_state_unavailable")
        self.assertIn("name=fixture", result["error"]["message"])
        self.assertIn(
            "sb instance delete fixture --yes", result["error"]["message"],
        )
        self.assertFalse(result["mutated"])
        state.registry_put.assert_not_called()
        attest.assert_not_called()
        self.assertEqual(locks, ["/project"])

    def test_ready_attestation_uses_current_project_sources_not_persisted_mounts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            current_source = root / "current-source"
            stale_source = root / "stale-source"
            plugins_home.mkdir()
            current_source.mkdir()
            stale_source.mkdir()

            class State:
                ConfigError = RuntimeError

                @staticmethod
                @contextlib.contextmanager
                def project_lock(_value):
                    yield

                @staticmethod
                def load_project_config(_project, label=None):
                    return {"root": str(root), "server": "apache",
                            "plugins": [str(current_source)]}

                @staticmethod
                def registry_get(_root, label=None):
                    return {"instance": "fixture", "status": "ready", "server": "apache"}

            with mock.patch.object(_instances, "_core", return_value=State()), \
                    mock.patch.object(_instances, "attest_source_mounts", return_value={
                        "ok": False, "code": "instance_mount_drift",
                    }) as attest, \
                    mock.patch.object(_instances, "_resolve_port_conflicts", side_effect=AssertionError), \
                    mock.patch.object(_instances, "resolve_instances", return_value={
                        "fixture": {"server": "apache", "extra_mounts": [str(stale_source)]},
                    }):
                result = _instances.ensure_instance(
                    {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                )

            self.assertEqual(result["error"]["code"], "instance_mount_drift")
            self.assertEqual(set(attest.call_args.args[2]), {
                str(plugins_home.resolve()), str(current_source.resolve()),
            })
            self.assertNotIn(str(stale_source.resolve()), attest.call_args.args[2])
            self.assertEqual(_instances._desired_source_mounts(
                {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                {"plugins": []},
            ), [str(plugins_home.resolve())])

    def test_missing_or_unreadable_declared_local_sources_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            missing = root / "missing-source"
            readable = root / "readable-source"
            plugins_home.mkdir()
            readable.mkdir()
            cfg = {"defaults": {"plugins_home": str(plugins_home)}}
            declarations = (
                {"plugins": [str(missing)]},
                {"themes": [str(missing)]},
                {"mappings": {"legacy": str(missing)}},
                {"mappings_inactive": {"legacy": str(missing)}},
                {"plugins_resolved": {
                    "plugin": {"source": {"kind": "path", "value": str(missing)}},
                }},
            )
            for declaration in declarations:
                with self.subTest(declaration=declaration):
                    self.assertIsNone(_instances._desired_source_mounts(cfg, str(root), declaration))
            with mock.patch.object(
                    _instances.os, "access",
                    side_effect=lambda path, _mode: Path(path).resolve() != readable.resolve(),
            ):
                self.assertIsNone(_instances._desired_source_mounts(
                    cfg, str(root), {"plugins": [str(readable)]},
                ))

    def test_remote_plugin_and_theme_archives_are_not_host_mount_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            plugins_home.mkdir()
            cfg = {"defaults": {"plugins_home": str(plugins_home)}}
            policy = _instances._desired_source_mounts(cfg, str(root), {
                "plugins": [
                    "https://downloads.wordpress.org/plugin/query-monitor.zip",
                ],
                "themes": [
                    "https://downloads.wordpress.org/theme/twentytwentyfive.zip",
                ],
                "plugins_resolved": {
                    "remote": {"source": {
                        "kind": "zip",
                        "value": "https://example.test/remote.zip",
                    }},
                },
            })
            self.assertEqual(policy, [str(plugins_home.resolve())])

    def test_external_vendor_symlink_target_is_added_to_source_mount_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            plugin = root / "plugin"
            plugins_home = Path(temporary) / "plugins-home"
            vendor_target = Path(temporary) / "shared" / "vendor"
            plugin.mkdir(parents=True)
            plugins_home.mkdir()
            vendor_target.mkdir(parents=True)
            (plugin / "vendor").symlink_to(vendor_target, target_is_directory=True)
            pconf = {"plugins": [str(plugin)]}
            cfg = {"defaults": {"plugins_home": str(plugins_home)}}

            policy = _instances._desired_source_mounts(cfg, str(root), pconf)
            with mock.patch.object(_instances, "_plugins_home",
                                   return_value=plugins_home), \
                    mock.patch.object(_instances, "_local_yaml",
                                      return_value={"instances": {}}):
                block = _instances._build_instance_block(
                    cfg, "fixture", str(root), pconf,
                    {"wordpress_port": 8181, "db_port": 3307,
                     "mailpit_port": 8026}, "nginx",
                )

            expected = [
                str(plugins_home.resolve()),
                str(plugin.resolve()),
                str(vendor_target.resolve()),
            ]
            self.assertEqual(policy, expected)
            self.assertEqual(block["extra_mounts"], expected[1:])

    def test_remote_nested_plugin_bind_sees_new_files_after_workspace_refresh(self):
        from sandbox.workspaces.checkout import materialize, plan_materialization

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            deploy = base / "deploy-src"
            source = deploy / "fixture"
            root = deploy / "fixture-workspace-0123456789abcd"
            plugin = source / "release/bundle"
            plugin.mkdir(parents=True)
            entrypoint = plugin / "bundle.php"
            entrypoint.write_text("old")
            plugins_home = base / "plugins-home"
            plugins_home.mkdir()
            external = base / "external/vendor"
            external.mkdir(parents=True)
            (plugin / "vendor").symlink_to(external, target_is_directory=True)
            materialize(plan_materialization(source, root))

            pconf = {"plugins_resolved": {
                "bundle": {"source": {"kind": "path", "value": "./release/bundle"}},
            }}
            cfg = {"defaults": {"plugins_home": str(plugins_home)}}
            ports = {"wordpress_port": 8181, "db_port": 3307, "mailpit_port": 8026}
            with mock.patch.object(_instances, "BASE", base), \
                    mock.patch.object(_instances, "_local_yaml", return_value={}):
                policy = _instances._desired_source_mounts(cfg, str(root), pconf)
                block = _instances._build_instance_block(cfg, "fixture", str(root), pconf, ports, "nginx")

            bind = root / "release"
            self.assertEqual(block["extra_mounts"], [str(bind), str(external)])
            self.assertEqual(policy, [str(plugins_home), *block["extra_mounts"]])
            old_nested_inode = (bind / "bundle").stat().st_ino
            pinned = os.open(bind, os.O_RDONLY | os.O_DIRECTORY)
            try:
                entrypoint.write_text("new")
                materialize(plan_materialization(source, root))
                self.assertNotEqual((bind / "bundle").stat().st_ino, old_nested_inode)
                self.assertEqual(bind.stat().st_ino, os.fstat(pinned).st_ino)
                descriptor = os.open("bundle/bundle.php", os.O_RDONLY, dir_fd=pinned)
                with os.fdopen(descriptor) as refreshed:
                    self.assertEqual(refreshed.read(), "new")
            finally:
                os.close(pinned)

    def test_vendor_symlink_target_covered_by_another_source_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            plugin = root / "plugin"
            shared = Path(temporary) / "shared"
            plugins_home = Path(temporary) / "plugins-home"
            vendor_target = shared / "vendor"
            plugin.mkdir(parents=True)
            plugins_home.mkdir()
            vendor_target.mkdir(parents=True)
            (plugin / "vendor").symlink_to(vendor_target, target_is_directory=True)

            policy = _instances._desired_source_mounts(
                {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                {"plugins": [str(plugin)],
                 "mappings": {"wp-content/mu-plugins/helper": str(shared)}},
            )

            self.assertEqual(policy, [
                str(plugins_home.resolve()), str(plugin.resolve()), str(shared.resolve()),
            ])

    def test_dangling_vendor_symlink_fails_mount_policy_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            plugin = root / "plugin"
            plugins_home = Path(temporary) / "plugins-home"
            plugin.mkdir(parents=True)
            plugins_home.mkdir()
            (plugin / "vendor").symlink_to(
                Path(temporary) / "missing-vendor", target_is_directory=True,
            )

            policy = _instances._desired_source_mounts(
                {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                {"plugins": [str(plugin)]},
            )

            self.assertIsNone(policy)

    def test_ready_ensure_attests_normally_with_remote_theme_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            plugins_home.mkdir()

            class State:
                ConfigError = RuntimeError

                @staticmethod
                @contextlib.contextmanager
                def project_lock(_value):
                    yield

                @staticmethod
                def load_project_config(_project, label=None):
                    return {
                        "root": str(root), "server": "apache",
                        "themes": [
                            "https://downloads.wordpress.org/theme/example.zip",
                        ],
                    }

                @staticmethod
                def registry_get(_root, label=None):
                    return {
                        "instance": "fixture", "status": "ready",
                        "server": "apache",
                    }

            with mock.patch.object(_instances, "_core", return_value=State()), \
                    mock.patch.object(_instances, "attest_source_mounts",
                                      return_value={"ok": False,
                                                    "code": "instance_mount_drift"}) as attest, \
                    mock.patch.object(_instances, "_resolve_port_conflicts",
                                      side_effect=AssertionError):
                result = _instances.ensure_instance(
                    {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                )
            self.assertEqual(result["error"]["code"], "instance_mount_drift")
            self.assertEqual(attest.call_args.args[2], [str(plugins_home.resolve())])

    def test_missing_or_unreadable_plugins_home_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            cfg = {"defaults": {"plugins_home": str(plugins_home)}}

            self.assertIsNone(_instances._desired_source_mounts(cfg, str(root), {}))

            plugins_home.mkdir()
            with mock.patch.object(_instances.os, "access", return_value=False):
                self.assertIsNone(_instances._desired_source_mounts(cfg, str(root), {}))

    def test_missing_declared_source_refuses_before_any_ensure_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugins_home = root / "plugins-home"
            missing = root / "missing-source"
            plugins_home.mkdir()

            class State:
                ConfigError = RuntimeError

                @staticmethod
                @contextlib.contextmanager
                def project_lock(_value):
                    yield

                @staticmethod
                def load_project_config(_project, label=None):
                    return {"root": str(root), "server": "apache",
                            "plugins": [str(missing)]}

                @staticmethod
                def registry_get(_root, label=None):
                    return {"instance": "fixture", "status": "ready", "server": "apache"}

                registry_put = mock.Mock()

            writes = ["_resolve_port_conflicts", "_write_local_yaml", "write_compose_files",
                      "prepare_php_extension_runtime", "_wire_project_plugins", "_wire_project_themes"]
            with mock.patch.object(_instances, "_core", return_value=State()), \
                    mock.patch.object(_instances, "attest_source_mounts") as attest, \
                    contextlib.ExitStack() as stack:
                for name in writes:
                    stack.enter_context(mock.patch.object(
                        _instances, name, side_effect=AssertionError(name),
                    ))
                result = _instances.ensure_instance(
                    {"defaults": {"plugins_home": str(plugins_home)}}, str(root),
                )

            self.assertEqual(result["error"]["code"], "instance_mount_state_unavailable")
            self.assertIn(
                "sb instance delete fixture --yes", result["error"]["message"],
            )
            self.assertFalse(result["mutated"])
            attest.assert_not_called()
            State.registry_put.assert_not_called()

    def test_herd_bypasses_docker_observation(self):
        self.assertEqual(_docker.attest_source_mounts("fixture", "herd", []), {"ok": True})


class TestApplyRuntimeDependencies(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(_instances, "_database_volume_exists", return_value=True))

    def test_running_database_satisfies_non_destructive_apply_preflight(self):
        result = _Result(0, json.dumps([
            {"Service": "db", "State": "running"},
            {"Service": "wp", "State": "exited"},
        ]))
        with mock.patch.object(_instances, "compose", return_value=result):
            _instances._assert_apply_runtime_dependencies("fixture", "nginx")

    def test_a_stopped_stack_is_started_inside_the_same_apply(self):
        running = _Result(0, json.dumps([{"Service": "db", "State": "running"}]))
        with mock.patch.object(_instances, "compose", side_effect=[_Result(0, ""), running]), \
                mock.patch.object(_instances, "_start_stopped_instance",
                                  return_value=None) as start:
            _instances._assert_apply_runtime_dependencies("fixture", "nginx")
        start.assert_called_once_with("fixture")

    def test_a_stack_that_cannot_start_names_the_cause(self):
        with mock.patch.object(_instances, "compose", return_value=_Result(0, "")), \
                mock.patch.object(_instances, "_start_stopped_instance",
                                  return_value="compose_up_failed: pull access denied"):
            with self.assertRaisesRegex(
                    RuntimeError, "could not start them: compose_up_failed: pull access denied.*"
                    "rerun `sb apply`"):
                _instances._assert_apply_runtime_dependencies("fixture", "nginx")

    def test_a_live_web_tier_without_its_database_is_not_restarted(self):
        ps = _Result(0, json.dumps([{"Service": "wp", "State": "running"}]))
        with mock.patch.object(_instances, "compose", return_value=ps), \
                mock.patch.object(_instances, "_start_stopped_instance") as start:
            with self.assertRaisesRegex(RuntimeError, "'db' is missing"):
                _instances._assert_apply_runtime_dependencies("fixture", "nginx")
        start.assert_not_called()

    def test_missing_database_blocks_before_apply_state_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            class State:
                ConfigError = RuntimeError

                @staticmethod
                @contextlib.contextmanager
                def project_lock(_value):
                    yield

                @staticmethod
                def load_project_config(_project, label=None):
                    return {"root": str(root), "server": "nginx"}

                @staticmethod
                def registry_get(_root, label=None):
                    return {
                        "instance": "fixture", "label": "default",
                        "wordpress_port": 8188, "db_port": 3318,
                        "mailpit_port": 8125, "server": "nginx",
                    }

            ps = _Result(0, json.dumps([
                {"Service": "wp", "State": "running"},
            ]))
            with mock.patch.object(_instances, "_core", return_value=State()), \
                    mock.patch.object(_instances, "compose", return_value=ps), \
                    mock.patch.object(_instances, "_local_yaml",
                                      side_effect=AssertionError("state write path reached")):
                with self.assertRaisesRegex(
                        RuntimeError,
                        "required database service 'db' is missing.*"
                        "sb ensure --project-dir <project-dir> --label recovery"):
                    _instances.apply_config({}, str(root))

    def test_build_instance_block_does_not_mount_arbitrary_nested_vendor_symlinks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            project_root = temp_path / "project"
            project_root.mkdir()
            vendor_dir = project_root / "vendor"
            vendor_dir.mkdir()
            external_target = temp_path / "external_pkg"
            external_target.mkdir()
            (vendor_dir / "my_pkg").symlink_to(external_target)

            cfg = {"plugins_home": str(temp_path / "plugins_home")}
            Path(cfg["plugins_home"]).mkdir()
            pconf = {"plugins": [], "mappings": {"vendor": str(vendor_dir)}}

            ports = {"wordpress_port": 8080, "db_port": 3306, "mailpit_port": 8025}
            block = _instances._build_instance_block(
                cfg, "test_inst", str(project_root), pconf, ports, "apache"
            )
            self.assertIn("extra_mounts", block)
            self.assertIn(str(vendor_dir.resolve()), block["extra_mounts"])
            self.assertNotIn(str(external_target.resolve()), block["extra_mounts"])



class MountDriftDetailTests(unittest.TestCase):
    def test_refusal_names_drift_kind_and_service_without_paths(self):
        from sandbox.core import _instances
        refusal = _instances._mount_attestation_refusal(
            "instance_mount_drift", "/p", "fixture",
            drift={"service": "nginx", "missing": 1, "undeclared": 0, "writable": 0})
        message = refusal["error"]["message"]
        self.assertIn("1 declared source(s) not mounted on service nginx", message)
        self.assertNotIn("undeclared", message)
        self.assertIn("sb apply --project-dir /p", message)
        self.assertNotIn("keep a paired plugin", message)
        extra = _instances._mount_attestation_refusal(
            "instance_mount_drift", "/p", "fixture",
            drift={"service": "wp", "missing": 0, "undeclared": 1, "writable": 0})
        self.assertIn("first add its path to `plugins` in sandbox.config.json",
                      extra["error"]["message"])
        plain = _instances._mount_attestation_refusal("instance_mount_drift", "/p", "fixture")
        self.assertIn("do not match the declared policy; run", plain["error"]["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
