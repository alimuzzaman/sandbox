import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.core import _provision as provision
from sandbox.services import plugin_failures


class ForceSymlinkTests(unittest.TestCase):
    def test_replaces_restrictive_web_user_tree_with_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "plugins" / "managed"
            existing.mkdir(parents=True)
            nested = existing / "flat.php"
            nested.write_text("<?php")
            existing.chmod(0o500)
            nested.chmod(0o400)
            source = root / "source"
            source.mkdir()

            provision._force_symlink(existing, source)

            self.assertTrue(existing.is_symlink())
            self.assertTrue(existing.samefile(source))


class PluginActivationOrderTests(unittest.TestCase):
    def test_declared_dependencies_activate_before_dependents(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugins = Path(tmp)
            for slug, requires in (
                ("elementor-pro", "elementor"),
                ("templately", ""),
                ("elementor", ""),
                ("essential-addons-for-elementor-lite", "elementor"),
            ):
                directory = plugins / slug
                directory.mkdir()
                (directory / f"{slug}.php").write_text(
                    "<?php\nPlugin Name: Fixture\n"
                    + (f"Requires Plugins: {requires}\n" if requires else "")
                )

            self.assertEqual(
                provision._plugin_activation_order(
                    plugins,
                    ["elementor-pro", "templately", "elementor",
                     "essential-addons-for-elementor-lite"],
                ),
                ["elementor", "elementor-pro", "templately",
                 "essential-addons-for-elementor-lite"],
            )

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.wpcli")
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_installs_all_sources_before_quiet_dependency_ordered_activation(
            self, wp_dir, plugins_dir, wpcli, _gate, _write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            def install_fixture(args, **_kwargs):
                if args[:2] != ["plugin", "install"]:
                    return
                for entry in args[2:]:
                    slug = "elementor" if "elementor." in entry else "elementor-pro"
                    directory = pdir / slug
                    directory.mkdir(exist_ok=True)
                    requires = "Requires Plugins: elementor\n" if slug == "elementor-pro" else ""
                    (directory / f"{slug}.php").write_text(
                        f"<?php\nPlugin Name: Fixture\n{requires}"
                    )

            wpcli.side_effect = install_fixture
            provision._wire_project_plugins("fixture", str(root), {
                "plugins_resolved": {
                    "elementor-pro": {
                        "source": {"kind": "zip", "value": "https://example.test/elementor-pro.zip"},
                        "active": True,
                    },
                    "elementor": {
                        "source": {"kind": "zip", "value": "https://example.test/elementor.4.1.2.zip"},
                        "active": True,
                    },
                },
            })

            calls = [call.args[0] for call in wpcli.call_args_list]
            self.assertNotIn("--activate", calls[0])
            self.assertEqual(
                calls[-1],
                ["plugin", "activate", "elementor", "elementor-pro", "--skip-plugins"],
            )

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.wpcli")
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_reconciles_active_plugin_to_inactive_without_touching_other_plugins(
            self, wp_dir, plugins_dir, wpcli, _gate, _write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            (pdir / "managed").mkdir()
            (pdir / "user-plugin").mkdir()
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            provision._wire_project_plugins("fixture", str(root), {
                "plugins_resolved": {
                    "managed": {"source": {"kind": "org", "value": None}, "active": False},
                },
            })

            self.assertIn(
                ["plugin", "deactivate", "managed", "--skip-plugins"],
                [call.args[0] for call in wpcli.call_args_list],
            )
            self.assertNotIn("user-plugin", str(wpcli.call_args_list))

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.wpcli")
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_missing_inactive_query_monitor_is_installed_then_deactivated(
            self, wp_dir, plugins_dir, wpcli, _gate, _write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            provision._wire_project_plugins("fixture", str(root), {
                "plugins_resolved": {
                    "query-monitor": {
                        "source": {"kind": "org", "value": None},
                        "active": False,
                        "on_demand": False,
                    },
                },
            })

            calls = [call.args[0] for call in wpcli.call_args_list]
            self.assertEqual(calls, [
                ["plugin", "install", "query-monitor"],
                ["plugin", "deactivate", "query-monitor", "--skip-plugins"],
            ])
            self.assertFalse(any(call[:2] == ["plugin", "activate"] for call in calls))

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.wpcli")
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_missing_ondemand_path_stays_registered_for_fail_closed_install(
            self, wp_dir, plugins_dir, wpcli, _gate, write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            provision._wire_project_plugins("fixture", str(root), {
                "plugins_resolved": {
                    "optional": {
                        "source": {"kind": "path", "value": "missing-checkout"},
                        "on_demand": True,
                    },
                },
            })

            write_sources.assert_called_once_with(
                "fixture", {"optional": {"path": str((root / "missing-checkout").resolve())}}, None)
            self.assertEqual(wpcli.call_count, 0)

    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_rejects_traversal_slug_before_any_filesystem_mutation(
            self, wp_dir, plugins_dir, _gate):
        with self.assertRaises(ValueError):
            provision._wire_project_plugins("fixture", "/tmp/project", {
                "plugins_resolved": {
                    "../outside": {"source": {"kind": "path", "value": "/tmp/source"}},
                },
            })
        plugins_dir.assert_not_called()
        wp_dir.assert_not_called()

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_missing_elementor_dependency_activation_fails_closed(
            self, wp_dir, plugins_dir, _gate, write_sources):
        class SentinelPluginError(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            (pdir / "elementor-pro").mkdir()
            (pdir / "elementor-pro" / "elementor-pro.php").write_text(
                "<?php\nPlugin Name: Elementor Pro\n"
                "Requires Plugins: elementor\n"
            )
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            def wpcli(args, **_kwargs):
                if args[:2] == ["plugin", "activate"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="missing dependency")
                if args[:2] == ["plugin", "list"]:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([{"name": "elementor-pro", "status": "inactive"}]),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch("sandbox.core._provision.wpcli", side_effect=wpcli) as mocked:
                with self.assertRaisesRegex(SentinelPluginError, "elementor-pro"):
                    provision._wire_project_plugins("fixture", str(root), {
                        "plugins_resolved": {
                            "elementor-pro": {
                                "source": {"kind": "org", "value": None},
                                "active": True,
                            },
                        },
                    }, error_factory=SentinelPluginError)

            write_sources.assert_not_called()
            activation = next(call for call in mocked.call_args_list
                              if call.args[0][:2] == ["plugin", "activate"])
            self.assertTrue(activation.kwargs["capture"])

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_nonzero_activation_is_tolerated_when_state_is_already_correct(
            self, wp_dir, plugins_dir, _gate, write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            (pdir / "managed").mkdir()
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            def wpcli(args, **_kwargs):
                if args[:2] == ["plugin", "activate"]:
                    return SimpleNamespace(returncode=1, stdout="already active", stderr="")
                if args[:2] == ["plugin", "list"]:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([{"name": "managed", "status": "active"}]),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch("sandbox.core._provision.wpcli", side_effect=wpcli) as mocked:
                provision._wire_project_plugins("fixture", str(root), {
                    "plugins_resolved": {
                        "managed": {
                            "source": {"kind": "org", "value": None},
                            "active": True,
                        },
                    },
                })

            write_sources.assert_called_once_with("fixture", {}, None)
            observed = next(call for call in mocked.call_args_list
                            if call.args[0][:2] == ["plugin", "list"])
            self.assertEqual(observed.args[0], [
                "plugin", "list", "--fields=name,status", "--format=json",
                "--skip-plugins",
            ])
            self.assertTrue(observed.kwargs["capture"])

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_install_failure_does_not_write_ready_state(
            self, wp_dir, plugins_dir, _gate, write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            def wpcli(args, **_kwargs):
                if args[:2] == ["plugin", "install"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="download failed")
                if args[:2] == ["plugin", "list"]:
                    return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="not installed")

            with patch("sandbox.core._provision.wpcli", side_effect=wpcli):
                with self.assertRaisesRegex(RuntimeError, "missing-plugin"):
                    provision._wire_project_plugins("fixture", str(root), {
                        "plugins_resolved": {
                            "missing-plugin": {
                                "source": {"kind": "org", "value": None},
                                "active": True,
                            },
                        },
                    })

            write_sources.assert_not_called()

    @patch("sandbox.core._provision._write_local_sources")
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.plugins_dir")
    @patch("sandbox.core._provision.wp_dir")
    def test_deactivate_failure_does_not_write_ready_state(
            self, wp_dir, plugins_dir, _gate, write_sources):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "wp-content" / "plugins"
            pdir.mkdir(parents=True)
            (pdir / "managed").mkdir()
            plugins_dir.return_value = pdir
            wp_dir.return_value = root

            def wpcli(args, **_kwargs):
                if args[:2] == ["plugin", "deactivate"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="deactivate failed")
                if args[:2] == ["plugin", "list"]:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([{"name": "managed", "status": "active"}]),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch("sandbox.core._provision.wpcli", side_effect=wpcli):
                with self.assertRaisesRegex(RuntimeError, "managed"):
                    provision._wire_project_plugins("fixture", str(root), {
                        "plugins_resolved": {
                            "managed": {
                                "source": {"kind": "org", "value": None},
                                "active": False,
                            },
                        },
                    })

            write_sources.assert_not_called()


class UnresolvedPluginCauseTests(unittest.TestCase):
    """Feedback cluster PLUGIN: the error must carry the cause and the fix."""

    HEADER = "<?php\n/* Plugin Name: Fixture\n{extra}*/\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.pdir = self.root / "wp-content" / "plugins"
        self.pdir.mkdir(parents=True)
        self.source = self.root / "checkout"

    def _plugin(self, directory, extra="", body=""):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "main.php").write_text(self.HEADER.format(extra=extra) + body)
        return directory

    def _wire(self, plugins, *, states=None, alone=None, settles=(), listing=0):
        """Fail every batch, then answer each single-plugin command."""
        live = dict(states or {})
        self.calls = []

        def wpcli(args, **_kwargs):
            self.calls.append(args)
            if args[1] == "list":
                return SimpleNamespace(returncode=listing, stderr="", stdout=json.dumps(
                    [{"name": k, "status": v} for k, v in live.items()]))
            single = len([a for a in args[2:] if not a.startswith("--")]) == 1
            if single and args[1] == "activate" and args[2] in settles:
                live[args[2]] = "active"
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr=alone or "")

        with patch.object(provision, "_managed_execution_gate", return_value=None), \
                patch.object(provision, "plugins_dir", return_value=self.pdir), \
                patch.object(provision, "wp_dir", return_value=self.root), \
                patch.object(provision, "_write_local_sources"), \
                patch.object(provision, "wpcli", side_effect=wpcli):
            provision._wire_project_plugins(
                "fixture", str(self.root), {"plugins_resolved": plugins})

    def _failure(self, plugins, **kwargs):
        with self.assertRaises(RuntimeError) as caught:
            self._wire(plugins, **kwargs)
        self.message = str(caught.exception)
        self.assertTrue(self.message.startswith("managed plugin "))
        self.failures = {f["plugin"]: f for f in caught.exception.plugin_failures}
        for failure in self.failures.values():
            for field in ("code", "reason", "fix"):
                self.assertIn(failure[field], self.message)
        return self.failures

    def _path(self, active=True):
        return {"demo": {"source": {"kind": "path", "value": str(self.source)},
                         "active": active}}

    def _org(self, *slugs):
        return {slug: {"source": {"kind": "org", "value": None}, "active": True}
                for slug in slugs}

    def test_plugin_stopped_by_the_batch_settles_on_its_own_attempt(self):
        for slug in ("one", "two"):
            self._plugin(self.pdir / slug)
        self._wire(self._org("one", "two"), states={"one": "active", "two": "inactive"},
                   settles=("two",))
        self.assertIn(["plugin", "activate", "two", "--skip-plugins"], self.calls)
        self.assertNotIn(["plugin", "activate", "one", "--skip-plugins"], self.calls)

    def test_missing_vendor_names_the_checkout_and_composer_command(self):
        self._plugin(self.source, body="require __DIR__ . '/vendor/autoload.php';")
        (self.source / "composer.json").write_text("{}")
        failure = self._failure(self._path(), states={"demo": "inactive"},
                                alone="PHP Fatal error: Uncaught RuntimeException: secret-text")
        self.assertEqual(failure["demo"]["code"], "vendor_missing")
        self.assertIn(f"composer install -d {self.source}", self.message)
        self.assertNotIn("secret-text", self.message)

    def test_fatal_names_symbol_and_plugin_file_but_no_other_output(self):
        self._plugin(self.source)
        failure = self._failure(
            self._path(), states={"demo": "inactive"},
            alone='PHP Fatal error: Uncaught Error: Class "Acme\\Boot" not found in '
                  f"{self.source}/includes/boot.php:17 /home/private/x https://h.test/?token=abc")
        self.assertEqual(failure["demo"]["code"], "fatal_on_load")
        self.assertIn("class Acme\\Boot not found", self.message)
        self.assertIn("includes/boot.php:17", self.message)
        self.assertNotIn("/home/private", self.message)
        self.assertNotIn("h.test", self.message)

    def test_version_requirements(self):
        self._plugin(self.source)
        prefix = "Error: Current version does not meet minimum requirements for Demo. "
        for text, code, fact in (
                ("The plugin requires PHP 8.3.", "requires_php", "PHP 8.3 "),
                ("The plugin requires WordPress 6.9.", "requires_wp", "WordPress 6.9 "),
                ("The plugin requires WordPress 6.9 and PHP 8.3.", "requires_php",
                 "PHP 8.3 and WordPress 6.9 ")):
            with self.subTest(text):
                failure = self._failure(self._path(), states={"demo": "inactive"},
                                        alone=prefix + text)
                self.assertEqual(failure["demo"]["code"], code)
                self.assertIn(fact, failure["demo"]["reason"])

    def test_missing_dependency_names_the_config_line(self):
        self._plugin(self.source, extra="Requires Plugins: elementor\n")
        failure = self._failure(self._path(), states={"demo": "inactive"},
                                alone="Error: Demo requires 1 plugin to be installed")
        self.assertEqual(failure["demo"]["code"], "missing_dependency")
        self.assertIn('"elementor": true', failure["demo"]["fix"])

    def test_active_undeclared_dependency_is_not_reported_missing(self):
        self._plugin(self.source, extra="Requires Plugins: elementor\n")
        failure = self._failure(self._path(),
                                states={"demo": "inactive", "elementor": "active"})
        self.assertEqual(failure["demo"]["code"], "unknown")
        self.assertIn("plugin activate demo --skip-plugins", failure["demo"]["fix"])

    def test_missing_source_is_listed_when_its_dependent_fails(self):
        self._plugin(self.pdir / "addon", extra="Requires Plugins: demo\n")
        failure = self._failure({**self._path(), **self._org("addon")},
                                states={"addon": "inactive"})
        self.assertEqual(failure["demo"]["code"], "source_missing")
        self.assertIn(str(self.source), failure["demo"]["reason"])
        self.assertEqual(failure["addon"]["code"], "missing_dependency")
        self.assertIn("repair demo first", failure["addon"]["fix"])

    def test_unlisted_local_source(self):
        self.source.mkdir()
        (self.source / "readme.php").write_text("<?php")
        self.assertEqual(self._failure(self._path())["demo"]["code"], "no_plugin_file")

        self._plugin(self.source)
        with patch("sandbox.services.plugin_failures._blocked_directory", return_value=None):
            self.assertEqual(self._failure(self._path())["demo"]["code"],
                             "not_visible_in_container")

    def test_private_mounted_workspace_names_the_chmod(self):
        workspace = self.root / "workspace"
        self.source = self._plugin(workspace / "checkout")
        self.source.chmod(0o755)
        workspace.chmod(0o700)
        for mount, code in ((workspace, "source_not_readable"),
                            # Above the mount, host modes do not reach the container.
                            (self.source, "not_visible_in_container")):
            with self.subTest(mount=mount.name), \
                    patch.object(provision, "load_config", return_value={}), \
                    patch.object(provision, "_plugins_home", return_value="/nonexistent"), \
                    patch.object(provision, "resolve_instances", return_value={
                        "fixture": {"extra_mounts": [str(mount)]}}):
                failure = self._failure(self._path(active=False))
                self.assertEqual(failure["demo"]["code"], code)
        self.assertNotIn("chmod", self.message)
        blocked = plugin_failures._blocked_directory(self.source, [workspace])
        self.assertEqual(blocked, (workspace, "o+x"))

    def test_install_failures(self):
        zipped = {"demo": {"source": {"kind": "zip", "value": "https://h.test/d.zip?key=abc"},
                           "active": True}}
        for plugins, output, code in (
                (self._org("demo"),
                 "Warning: Couldn't find 'demo' in the WordPress.org plugin directory.",
                 "not_on_wordpress_org"),
                (self._org("demo"), "Error: cURL error 28", "download_failed"),
                (zipped, "Download failed: https://h.test/d.zip?key=abc", "download_failed"),
                (zipped, "Destination folder already exists.", "folder_name_mismatch")):
            with self.subTest(code=code, output=output):
                failure = self._failure(plugins, alone=output)
                self.assertEqual(failure["demo"]["code"], code)
                self.assertNotIn("h.test", self.message)

    def test_unreadable_plugin_list_does_not_retry(self):
        self._plugin(self.source)
        failure = self._failure(self._path(), listing=1)
        self.assertEqual(failure["demo"]["code"], "wordpress_unavailable")
        self.assertEqual([call[1] for call in self.calls], ["activate", "list"])

    def test_plugin_that_stays_active(self):
        self._plugin(self.source)
        failure = self._failure(self._path(active=False), states={"demo": "active"})
        self.assertEqual(failure["demo"]["code"], "still_active")

    def test_ensure_and_apply_json_carry_the_causes(self):
        import contextlib
        import io
        import sandbox_core
        from sandbox.commands import config_setup, instances_cmd
        failures = [{"plugin": "demo", "code": "vendor_missing", "reason": "r", "fix": "f"}]
        error = provision._plugin_configuration_error(
            ["activate"], ["demo"], sandbox_core.ConfigError, failures)

        def invoke(_request):
            raise error

        service = SimpleNamespace(invoke=invoke)
        for module, command in ((instances_cmd, instances_cmd.cmd_ensure),
                                (config_setup, config_setup.cmd_apply_config)):
            args = SimpleNamespace(local=True, json=True, label="default",
                                   project_dir=str(self.root))
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(command.__name__), \
                    patch.object(module, "wordpress_runtime_service", return_value=service), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit):
                command({}, args)
            document = json.loads(out.getvalue())
            self.assertFalse(document["ok"])
            self.assertEqual(document["error"]["code"], "config_error")
            self.assertEqual(document["error"]["plugins"], failures)
            self.assertIn("demo: vendor_missing: r. Fix: f", document["error"]["message"])


class ThemeProvisioningTests(unittest.TestCase):
    @patch("sandbox.core._provision._managed_execution_gate", return_value=None)
    @patch("sandbox.core._provision.wpcli")
    @patch("sandbox.core._provision.wp_dir")
    def test_install_and_activation_skip_project_plugins(self, wp_dir, wpcli, _gate):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wp-content" / "themes").mkdir(parents=True)
            wp_dir.return_value = root

            provision._wire_project_themes("fixture", str(root), {
                "themes": ["https://example.test/fixture-theme.1.0.zip"],
            })

            calls = [call.args[0] for call in wpcli.call_args_list]
            self.assertEqual(calls, [
                ["theme", "install", "https://example.test/fixture-theme.1.0.zip",
                 "--skip-plugins"],
                ["theme", "activate", "fixture-theme", "--skip-plugins"],
            ])


if __name__ == "__main__":
    unittest.main()
