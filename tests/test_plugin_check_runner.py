"""Tests for archive provenance and child-process result boundaries."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.plugin_check.runner import (  # noqa: E402
    ArchiveRunnerError,
    RESULT_PREFIX,
    _safe_runtime_config,
    _isolated_project_config,
    launch_archive_runner,
    resolve_archive_provenance,
)


ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "plugin_check_archive.py"
fixture_spec = importlib.util.spec_from_file_location("plugin_check_runner_fixture", FIXTURE_PATH)
fixtures = importlib.util.module_from_spec(fixture_spec)
assert fixture_spec.loader is not None
sys.modules[fixture_spec.name] = fixtures
fixture_spec.loader.exec_module(fixtures)


def _config(**archive):
    return {
        "pluginCheck": {"archive": archive},
        "plugins_resolved": {
            "plugin-check": {
                "source": {
                    "kind": "zip",
                    "value": "https://downloads.wordpress.org/plugin/plugin-check.2.0.0.zip",
                }
            }
        },
    }


class TestArchiveProvenance(unittest.TestCase):
    def test_explicit_provenance_is_normalized_and_returned(self):
        pin, provenance = resolve_archive_provenance(
            _config(**{
                "sha256": "A" * 64,
                "wordpressVersion": "6.8.2",
                "phpVersion": "8.3",
                "sandboxRevision": "B" * 40,
            }),
            sandbox_root=".",
        )
        self.assertEqual(pin.version, "2.0.0")
        self.assertEqual(pin.sha256, "a" * 64)
        self.assertEqual(provenance, {
            "plugin_check": "2.0.0@" + "a" * 64,
            "wordpress": "6.8.2",
            "php": "8.3",
            "sandbox": "b" * 40,
        })

    def test_missing_digest_or_runtime_pin_fails_before_runtime(self):
        cases = (
            ({"wordpressVersion": "6.8.2", "phpVersion": "8.3", "sandboxRevision": "b" * 40}, "digest"),
            ({"sha256": "a" * 64, "phpVersion": "8.3", "sandboxRevision": "b" * 40}, "WordPress"),
            ({"sha256": "a" * 64, "wordpressVersion": "6.8.2", "sandboxRevision": "b" * 40}, "PHP"),
        )
        for archive, label in cases:
            with self.subTest(label=label), self.assertRaises(ArchiveRunnerError) as raised:
                resolve_archive_provenance(_config(**archive), sandbox_root=".")
            self.assertEqual(raised.exception.code, "archive_provenance_missing")

    def test_invalid_revision_is_not_treated_as_a_version(self):
        with self.assertRaises(ArchiveRunnerError) as raised:
            resolve_archive_provenance(
                _config(**{
                    "sha256": "a" * 64,
                    "wordpressVersion": "6.8.2",
                    "phpVersion": "8.3",
                    "sandboxRevision": "latest",
                }),
                sandbox_root=".",
            )
        self.assertEqual(raised.exception.code, "archive_provenance_missing")

    def test_a_server_release_without_git_uses_its_source_receipt(self):
        pins = {"sha256": "a" * 64, "wordpressVersion": "6.8.2", "phpVersion": "8.3"}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ArchiveRunnerError):
                resolve_archive_provenance(_config(**pins), sandbox_root=directory)
            (Path(directory) / ".source-revision.json").write_text(
                json.dumps({"schema_version": 1, "source_revision": "c" * 40}))
            _pin, provenance = resolve_archive_provenance(_config(**pins), sandbox_root=directory)
        self.assertEqual(provenance["sandbox"], "c" * 40)


class TestArchiveRunnerLaunch(unittest.TestCase):
    def test_safe_runtime_config_uses_distinct_port_lanes_per_review(self):
        first = _safe_runtime_config(Path("/tmp/archive-one"), instance="plugin-check-r1")
        second = _safe_runtime_config(Path("/tmp/archive-two"), instance="plugin-check-r2")
        first_ports = {first["runtime"][key] for key in ("wordpress_port", "db_port", "mailpit_port")}
        second_ports = {second["runtime"][key] for key in ("wordpress_port", "db_port", "mailpit_port")}
        self.assertTrue(first_ports.isdisjoint(second_ports))
        self.assertTrue(all(18000 <= first["runtime"][key] < 21000 for key in ("wordpress_port", "db_port", "mailpit_port")))

    def test_isolated_project_config_has_only_descriptor_plugins(self):
        descriptor = {
            "plugins": {"attacker": {"path": "/outside"}},
            "pluginCheck": {"excludeDirectories": ["tests"], "versionFile": "entry.php", "baselineFile": "baseline.json"},
            "archiveReview": {
                "provenance": {"wordpress": "6.8.2", "php": "8.3"},
                "pluginCheck": {"source": "https://example.test/plugin-check.2.0.0.zip"},
            },
        }
        config = _isolated_project_config(
            descriptor,
            review_root=Path("/tmp/review"),
            plugin_path=Path("/tmp/review/extracted/demo-plugin"),
            plugin_slug="demo-plugin",
        )
        self.assertEqual(set(config["plugins_resolved"]), {"plugin-check"})
        self.assertEqual(config["plugins"], ["/tmp/review/extracted/demo-plugin"])
        self.assertTrue(config["plugins_resolved"]["plugin-check"]["active"])
        self.assertEqual(config["wpVersion"], "6.8.2")
        self.assertEqual(config["phpVersion"], "8.3")

    def test_launch_parses_only_the_structured_result_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = SimpleNamespace(
                descriptor_path=root / "descriptor.json",
                environment={"SANDBOX_HOME": str(root / "state")},
            )
            target.descriptor_path.write_text("{}")
            payload = {
                "ok": True,
                "input_mode": "archive",
                "error": None,
            }
            completed = SimpleNamespace(
                returncode=0,
                stdout="log with fake JSON {not a result}\n"
                + RESULT_PREFIX + json.dumps(payload) + "\n",
                stderr="private path should not be surfaced",
            )
            with patch("sandbox.plugin_check.runner.subprocess.run", return_value=completed) as run:
                result = launch_archive_runner(
                    target,
                    root / "journal.json",
                    timeout=10,
                    root=root,
                )
            self.assertEqual(result, payload)
            command = run.call_args.args[0]
            self.assertEqual(command[0], __import__("sys").executable)
            self.assertIn("--descriptor", command)
            self.assertEqual(run.call_args.kwargs["env"]["SANDBOX_HOME"], str(root / "state"))

    def test_launch_without_a_marker_is_cleanup_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = SimpleNamespace(
                descriptor_path=root / "descriptor.json",
                environment={},
            )
            target.descriptor_path.write_text("{}")
            completed = SimpleNamespace(returncode=1, stdout="child crashed", stderr="")
            with patch("sandbox.plugin_check.runner.subprocess.run", return_value=completed):
                result = launch_archive_runner(
                    target,
                    root / "journal.json",
                    timeout=10,
                    root=root,
                )
            self.assertEqual(result["error"], "archive_cleanup_unknown")
            self.assertTrue(result["cleanup"]["recovery_required"])

    @contextlib.contextmanager
    def _child(self):
        from sandbox.plugin_check import ArchiveReviewJournal, PluginCheckPin, build_archive_review_target, preflight_archive

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caller = root / "caller"
            caller.mkdir()
            archive = root / "release.zip"
            archive.write_bytes(fixtures.build_fixture_corpus()["valid"].data)
            preflight = preflight_archive(archive)
            target = build_archive_review_target(
                caller,
                preflight,
                run_id="run-child",
                sandbox_home=root / "sandbox-state",
                plugin_check=PluginCheckPin(
                    "https://downloads.wordpress.org/plugin/plugin-check.2.0.0.zip",
                    "2.0.0",
                    "a" * 64,
                ),
                wordpress_version="6.8.2",
                php_version="8.3",
                sandbox_revision="b" * 40,
            )
            # Use the normal session path so the child sees the same extracted
            # tree shape as the CLI parent.
            from sandbox.plugin_check import open_archive
            with open_archive(archive) as session:
                session.extract_to(target.extraction_root, preflight)
            journal = ArchiveReviewJournal.create(
                target.sandbox_home.parent / "archive-journal.json",
                run_id="run-child",
                target=target.contract_dict(),
            )
            yield root, target, journal

    def test_child_checks_inactive_target_and_returns_complete_cleanup(self):
        """A fake runtime proves the child ordering without starting Docker."""
        from sandbox.plugin_check.runner import run_archive_child

        with self._child() as (root, target, journal):
            import sandbox.core as core
            import sandbox_core as legacy_core
            import sandbox.commands.plugin_check as command
            original_loader = legacy_core.load_project_config
            inactive = SimpleNamespace(returncode=1, stdout="", stderr="")
            finding_output = SimpleNamespace(returncode=0, stdout="[]", stderr="")
            with patch.object(core, "ensure_instance", return_value={"instance": target.review_instance}), \
                    patch.object(core, "wpcli", side_effect=[inactive]), \
                    patch.object(core, "plugins_dir", return_value=target.sandbox_home / "wp" / "wp-content" / "plugins"), \
                    patch.object(core, "compose_file", return_value=root / "missing-compose.yml"), \
                    patch.object(legacy_core, "registry_remove"), \
                    patch.object(command, "wpcli", return_value=finding_output):
                result = run_archive_child(target.descriptor_path, journal.path)

            self.assertTrue(result["ok"])
            self.assertIsNone(result["error"])
            self.assertEqual(result["findings"], [])
            self.assertEqual(result["cleanup"]["status"], "complete")
            self.assertFalse((target.extraction_root).exists())
            self.assertTrue((target.artifact_dir / "plugin-check-report.html").is_file())
            self.assertIs(legacy_core.load_project_config, original_loader)

    def test_a_failed_child_names_the_phase_and_its_error_without_paths_or_secrets(self):
        from sandbox.plugin_check.runner import run_archive_child
        import sandbox.core as core
        import sandbox_core as legacy_core

        def dies(*_args, **_kwargs):
            print("progress line")
            core.die("PHP extension planes are not verified in /private/tmp/run-1 password=hunter2")

        def fails(*_args, **_kwargs):
            raise RuntimeError("port 18001 is taken by /private/tmp/other")

        for boot, expected in ((dies, "PHP extension planes are not verified in [path]"),
                               (fails, "port 18001 is taken by [path]")):
            printed = io.StringIO()
            with self.subTest(expected), self._child() as (root, target, journal), \
                    patch.object(core, "ensure_instance", side_effect=boot), \
                    patch.object(core, "compose_file", return_value=root / "missing-compose.yml"), \
                    patch.object(legacy_core, "registry_remove"), \
                    contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                result = run_archive_child(
                    target.descriptor_path, journal.path, printed=printed.getvalue)
                retained = json.loads((target.artifact_dir / "result.json").read_text())
            self.assertEqual(result["error"], "archive_isolation_failed")
            self.assertIn(f"archive phase boot failed: {expected}", result["message"])
            self.assertEqual(retained["message"], result["message"])
            self.assertNotIn("hunter2", result["message"])
            self.assertNotIn("progress line", result["message"])


class KilledRunTests(unittest.TestCase):
    """sb feedback 90c8a812: the next start removes what a killed run left."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.objects = {}

    def _run_dir(self, run_id, *, lock=True, phase=None):
        from sandbox.plugin_check import ArchiveReviewJournal
        directory = self.root / run_id
        directory.mkdir(mode=0o700)
        journal = ArchiveReviewJournal.create(
            directory / "archive-journal.json", run_id=run_id,
            target={"review_instance": f"plugin-check-{run_id}", "archive_sha256": "a" * 64})
        if phase:
            journal.transition(phase)
        if lock:
            (directory / "run.lock").touch(mode=0o600)
        for kind in ("container", "network", "volume"):
            self.objects[(kind, f"sandbox-plugin-check-{run_id}")] = [f"{kind}-{run_id}"]
        return directory

    def _docker(self, command, **_kwargs):
        kind, verb = command[1:3]
        if verb == "ls":
            project = command[-1].removeprefix("label=com.docker.compose.project=")
            return SimpleNamespace(returncode=0, stdout="\n".join(self.objects[(kind, project)]))
        for ids in self.objects.values():
            ids[:] = [item for item in ids if item not in command]
        return SimpleNamespace(returncode=0, stdout="")

    def _reap(self, current="new"):
        from sandbox.plugin_check.runner import reap_killed_runs
        core = SimpleNamespace(run=self._docker, project_name=lambda name: f"sandbox-{name}")
        return reap_killed_runs(core, self.root, current=current)

    def _left(self):
        return {project.removeprefix("sandbox-plugin-check-")
                for (_kind, project), ids in self.objects.items() if ids}

    def test_only_a_dead_unfinished_run_is_removed(self):
        import fcntl
        self._run_dir("killed")
        self._run_dir("new")
        self._run_dir("older", lock=False)
        self._run_dir("finished", phase="cleanup:complete")
        running = self._run_dir("running")
        with open(running / "run.lock") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self._reap(), ["killed"])
        self.assertEqual(self._left(), {"new", "older", "finished", "running"})

    def test_a_failed_removal_is_tried_again(self):
        self._run_dir("killed")
        docker, self._docker = self._docker, lambda command, **_kwargs: SimpleNamespace(
            returncode=1, stdout="")
        self.assertEqual(self._reap(), [])
        self._docker = docker
        self.assertEqual(self._reap(), ["killed"])

    def test_the_runner_keeps_the_lock_after_its_command_is_gone(self):
        import fcntl
        import os
        target = SimpleNamespace(descriptor_path=self.root / "descriptor.json", environment={})

        def observe(*_args, **kwargs):
            (inherited,) = kwargs["pass_fds"]
            copy = os.dup(inherited)  # what the runner process holds
            self.addCleanup(os.close, copy)
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        with patch("sandbox.plugin_check.runner.subprocess.run", side_effect=observe):
            launch_archive_runner(target, self.root / "journal.json", timeout=10, root=self.root)
        with open(self.root / "run.lock") as other, self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
