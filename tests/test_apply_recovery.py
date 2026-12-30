"""`sb apply` recovery: links, dead web tiers, stopped stacks and fatal lines."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.core import _instances, _provision
from sandbox.project_registry.lifecycle import project_lock_path, project_writer

OPAQUE = "zq7Vb1mXk9TtR4"


def _done(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _lines(rows):
    return "\n".join(json.dumps(row) for row in rows)


class _Fixture(unittest.TestCase):
    """One registered instance on a temporary disk; Docker and WP-CLI are fakes."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.root = self.tmp / "project"
        self.wp = self.tmp / "wp"
        self.locks = self.tmp / "locks"
        self.plugins = self.wp / "wp-content" / "plugins"
        self.themes = self.wp / "wp-content" / "themes"
        for path in (self.root, self.plugins, self.themes, self.locks,
                     *(self.tmp / "src" / name for name in
                       ("old", "new", "added", "folder", "old-theme/skin", "new-theme/skin"))):
            path.mkdir(parents=True)
        self.compose_path = self.tmp / "fixture.yml"
        self.compose_path.write_text("old\n")
        source = self.tmp / "src"
        self.pconf = {
            "root": str(self.root), "server": "nginx",
            "plugins_resolved": {
                "demo": {"source": {"kind": "path", "value": str(source / "new")}, "active": True},
                "added": {"source": {"kind": "path", "value": str(source / "added")}, "active": True},
            },
            "themes": [str(source / "new-theme" / "skin")],
        }
        (self.plugins / "demo").symlink_to(source / "old")
        (self.themes / "skin").symlink_to(source / "old-theme" / "skin")
        (self.plugins / "unrelated").symlink_to(source / "old")
        self.web = {"wp": "running", "nginx": "running"}
        self.format = _lines
        self.logs = ""
        self.links_at_up = []
        self.ups = 0
        self.reachable = []

        record = {"instance": "fixture", "label": "default", "status": "ready", "root": str(self.root),
                  "wordpress_port": 8188, "db_port": 3318, "mailpit_port": 8125, "server": "nginx"}
        self.published = []
        test = self

        class Core:
            ConfigError = ValueError

            @staticmethod
            def load_project_config(_project, label=None):
                return test.pconf

            @staticmethod
            def registry_get(_root, label="default"):
                return {**record, "server": test.runtime["server"]}

            @staticmethod
            def registry_list_for_root(_root):
                return [record]

            @staticmethod
            def registry_put(_root, **fields):
                test.published.append(fields)
                return {**record, **fields}

            @staticmethod
            def project_lock(root):
                return project_writer(root, test.locks)

        self.runtime = {"server": "nginx", "wordpress_port": 8188, "db_port": 3318, "mailpit_port": 8125}
        for module, name, value in (
                (_instances, "_core", lambda: Core),
                (_instances, "_local_yaml", lambda: {"instances": {"fixture": {}}}),
                (_instances, "_write_local_yaml", lambda _value: None),
                (_instances, "_build_instance_block", lambda *_a, **_k: {"server": "nginx"}),
                (_instances, "prepare_php_extension_runtime", lambda *_a: None),
                (_instances, "load_config", lambda: {}),
                (_instances, "write_compose_files", lambda _cfg: None),
                (_instances, "resolve_instances", lambda _cfg: {"fixture": self.runtime}),
                (_instances, "compose_file", lambda _name: self.compose_path),
                (_instances, "announce_port_binding", lambda *_a: None),
                (_instances, "_reconcile_wp_core", lambda *_a: {}),
                (_instances, "site_url", lambda _cfg: "http://localhost:8188"),
                (_instances, "compose", self.compose),
                (_instances, "_wait_reachable", self.wait_reachable),
                (_instances, "wp_dir", lambda _name: self.wp),
                (_provision, "wp_dir", lambda _name: self.wp),
                (_provision, "plugins_dir", lambda _name: self.plugins),
                (_provision, "_managed_execution_gate", lambda *_a, **_k: None),
                (_provision, "wpcli", lambda *_a, **_k: _done()),
                *((_instances, helper, lambda _name: None) for helper in (
                    "_write_mail_muplugin", "_write_loopback_muplugin", "_write_dl_cache_muplugin",
                    "_write_ondemand_muplugin", "_write_host_runtime_muplugins",
                    "_write_licensing_muplugin", "_remove_obsolete_builder_authoring_assets"))):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def compose(self, *args, **_kwargs):
        if args[0] == "ps":
            rows = [{"Service": "db", "State": "running"},
                    *({"Service": name, "State": state} for name, state in self.web.items())]
            return _done(self.format(rows))
        if args[0] == "logs":
            return _done(self.logs)
        if args[0] == "up":
            self.ups += 1
            self.links_at_up.append(self.target("demo"))
        return _done()

    def wait_reachable(self, _runtime, timeout=30, **_kwargs):
        return self.reachable.pop(0)

    def target(self, slug):
        path = self.plugins / slug
        return Path(os.readlink(path)).name if path.is_symlink() else None

    def apply(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return _instances.apply_config({}, str(self.root))

    def apply_fails(self, *parts):
        with self.assertRaises(ValueError) as caught:
            self.apply()
        for part in parts:
            self.assertIn(part, str(caught.exception))
        self.assertEqual(self.published, [])
        return str(caught.exception)


class ApplyLinkRecoveryTests(_Fixture):
    # Every array and line form of `compose ps`.
    FORMATS = {"array": json.dumps, "lines": _lines}

    def test_a_5xx_repaired_by_new_links_is_applied(self):
        self.reachable = [False, False, True]
        self.apply()
        self.assertEqual((self.target("demo"), self.target("added")), ("new", "added"))
        self.assertEqual(self.published[-1]["status"], "ready")

    def test_a_failed_apply_restores_only_the_links_it_changed(self):
        for name, form in self.FORMATS.items():
            with self.subTest(format=name):
                self.format = form
                self.links_at_up = []
                self.reachable = [False, False, False, False]
                message = self.apply_fails("rollback=succeeded", "Plugin and theme links are restored",
                                    "did not answer before this apply either")
                self.assertNotIn("incomplete", message)
                self.assertEqual((self.target("demo"), self.target("added")), ("old", None))
                self.assertEqual(self.target("unrelated"), "old")
                self.assertEqual(os.readlink(self.themes / "skin"),
                                 str(self.tmp / "src" / "old-theme" / "skin"))
                self.assertFalse((self.wp / "wp-content/mu-plugins/sandbox-local-sources.json").exists())
                # The old mounts come back with the old links already in place.
                self.assertEqual(self.links_at_up, ["old", "old"])

    def test_an_unreadable_state_after_the_rollback_is_incomplete(self):
        self.reachable = [False, False, False, False]
        real = self.compose

        def compose(*args, **kwargs):
            if args[0] == "up" and self.ups == 1:  # The rollback's own start.
                self.format = lambda rows: _lines(rows) + "\nnot json"
            return real(*args, **kwargs)

        with patch.object(_instances, "compose", compose):
            self.apply_fails("rollback=incomplete", "the state of wp and nginx could not be read")
        self.assertEqual((self.ups, self.target("demo")), (2, "old"))

    def test_apply_skips_wiring_on_unproven_web_state(self):
        """Wiring can replace a real plugin folder, so silence is not enough."""
        real = self.compose
        answers = {
            "nonzero": lambda rows: _done(_lines(rows), returncode=1),
            "empty": lambda _rows: _done(""),
            "mixed": lambda rows: _done(_lines(rows) + "\nnot json"),
            "partial": lambda rows: _done(_lines(rows[:-1])),
        }
        folder = self.plugins / "added"
        folder.mkdir()
        (folder / "work.php").write_text("mine")
        for name, answer in answers.items():
            with self.subTest(name):
                self.ups, self.reachable = 0, [False, False, False]

                def compose(*args, **kwargs):
                    if args[0] == "ps" and self.ups:
                        rows = [{"Service": service, "State": "running"} for service in ("db", "wp", "nginx")]
                        return answer(rows)
                    return real(*args, **kwargs)

                with patch.object(_instances, "compose", compose), \
                        patch.object(_instances, "_wire_project_plugins") as plugins, \
                        patch.object(_instances, "_wire_project_themes") as themes:
                    self.apply_fails("web reconcile did not become reachable")
                plugins.assert_not_called()
                themes.assert_not_called()
                self.assertEqual((folder / "work.php").read_text(), "mine")

    def test_a_dead_web_tier_is_final_and_never_a_succeeded_rollback(self):
        for name, form in self.FORMATS.items():
            with self.subTest(format=name):
                self.format = form
                self.web = {"wp": "running", "nginx": "running"}
                self.reachable = [False, False, False]
                real, ups = self.compose, []

                def dies(*args, **kwargs):
                    if args[0] == "up":
                        self.web["wp"] = "exited"
                        ups.append(args)
                    return real(*args, **kwargs)

                with patch.object(_instances, "compose", dies):
                    self.apply_fails("web service(s) not running: wp (exited)", "rollback=incomplete")
                self.assertEqual(len(ups), 2)
                self.assertEqual(self.target("demo"), "old")

    def test_failed_apply_preserves_user_files_in_real_plugin_directory(self):
        """A site that still fails afterwards could not get them back."""
        folder, theme = self.plugins / "added", self.themes / "skin"
        folder.mkdir()
        (folder / "mine.php").write_text("mine\n")
        theme.unlink()
        theme.mkdir()
        (theme / "style.css").write_text("mine\n")
        self.reachable = [False, False, True]
        self.apply_fails("rollback=succeeded", "a rollback cannot bring back",
                         "wp-content/plugins/added, wp-content/themes/skin;", "sb apply")
        self.assertEqual((folder / "mine.php").read_text(), "mine\n")
        self.assertEqual((theme / "style.css").read_text(), "mine\n")
        self.assertEqual(self.target("demo"), "old")

    def test_failed_unhealthy_apply_preserves_files_under_overlapping_mappings(self):
        """Linking the outer path first makes the inner path a folder of the project."""
        assets, other = self.tmp / "src" / "assets", self.tmp / "src" / "other"
        (assets / "images").mkdir(parents=True)
        (assets / "images" / "mine.png").write_text("mine\n")
        other.mkdir()
        for order in (("wp-content/assets", "wp-content/assets/images"),
                      ("wp-content/assets/images", "wp-content/assets")):
            with self.subTest(order=order):
                sources = {"wp-content/assets": str(assets), "wp-content/assets/images": str(other)}
                self.pconf["mappings"] = {path: sources[path] for path in order}
                self.reachable = [False, False, False, False]
                message = self.apply_fails("rollback=succeeded")
                if order[0] == "wp-content/assets":  # Else nothing goes through the outer link.
                    self.assertIn("a rollback cannot bring back", message)
                    self.assertIn(str(assets / "images"), message)
                self.assertEqual((assets / "images" / "mine.png").read_text(), "mine\n")
                self.assertFalse((self.wp / "wp-content" / "assets").exists())
        with self.subTest("a plugin inside a mapped plugins folder"):
            (assets / "demo").mkdir()
            (assets / "demo" / "mine.php").write_text("mine\n")
            for name in ("demo", "unrelated"):
                (self.plugins / name).unlink()
            self.plugins.rmdir()
            self.pconf["mappings"] = {"wp-content/plugins": str(assets)}
            self.reachable = [False, False, False, False]
            self.apply_fails("rollback=succeeded")
            self.assertEqual((assets / "demo" / "mine.php").read_text(), "mine\n")
            self.assertFalse(os.path.lexists(self.plugins))
            self.plugins.symlink_to(assets)
            self.reachable = [False, False, False, False]
            self.apply_fails("rollback=succeeded", "a rollback cannot bring back", "wp-content/plugins/demo")
            self.assertEqual((assets / "demo" / "mine.php").read_text(), "mine\n")

    def test_a_source_that_an_earlier_mapping_brings_about_removes_no_files(self):
        """Sol, round 6: the third source exists only after the second link."""
        project = self.tmp / "src"
        images, replacement = project / "assets" / "images", project / "replacement"
        images.mkdir(parents=True)
        (images / "mine.png").write_text("mine\n")
        (replacement / "images").mkdir(parents=True)
        self.pconf["mappings"] = {
            "wp-content/assets": str(project / "assets"),
            "wp-content/assets/incoming": str(replacement),
            "wp-content/assets/images": str(project / "assets" / "incoming" / "images")}
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=succeeded", "a rollback cannot bring back", str(images))
        self.assertEqual((images / "mine.png").read_text(), "mine\n")
        self.assertEqual(os.listdir(project / "assets"), ["images"])
        self.assertFalse(os.path.lexists(self.wp / "wp-content" / "assets"))

    def test_links_through_two_mappings_are_checked_and_undone_where_they_lead(self):
        """``c`` leads into ``a/b``, which an earlier mapping has turned into a link."""
        project = self.tmp / "src"
        a, b, other = project / "a", project / "b", project / "other"
        for folder in (a, b, other):
            folder.mkdir()
        self.pconf["mappings"] = {"wp-content/a": str(a), "wp-content/a/b": str(b),
                                  "wp-content/c": str(a / "b"), "wp-content/c/deep/d": str(other)}
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=succeeded")
        self.assertEqual([os.listdir(folder) for folder in (a, b, other)], [[], [], []])
        self.assertEqual({"a", "c"} & set(os.listdir(self.wp / "wp-content")), set())
        (b / "deep" / "d").mkdir(parents=True)
        (b / "deep" / "d" / "mine.txt").write_text("mine\n")
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=succeeded", "a rollback cannot bring back", str(b / "deep" / "d"))
        self.assertEqual((b / "deep" / "d" / "mine.txt").read_text(), "mine\n")
        self.assertEqual(os.listdir(a), [])

    def test_a_file_that_appears_in_an_empty_folder_is_kept(self):
        folder = self.plugins / "added"
        folder.mkdir()
        real = os.rmdir

        def late(path, *args, **kwargs):
            if path == folder.name:
                (folder / "late.php").write_text("mine\n")
            real(path, *args, **kwargs)

        self.reachable = [False, False, False, False]
        with patch.object(_provision.os, "rmdir", late):
            self.apply_fails("rollback=succeeded")
        self.assertEqual((folder / "late.php").read_text(), "mine\n")

    def _nested(self):
        """A mapping inside a folder that the wiring makes, then one in its place."""
        outer, inner = self.tmp / "src" / "outer", self.tmp / "src" / "inner"
        outer.mkdir()
        inner.mkdir()
        self.pconf["mappings"] = {"wp-content/deep/a/b": str(inner), "wp-content/deep": str(outer)}
        return self.wp / "wp-content" / "deep"

    def test_a_folder_the_wiring_made_gives_way_to_a_later_mapping(self):
        deep = self._nested()
        for reachable in ([True, True], [False, False, True]):
            with self.subTest(reachable=reachable[0]):
                self.reachable = list(reachable)
                self.apply()
                self.assertEqual(os.readlink(deep), str(self.tmp / "src" / "outer"))
                deep.unlink()
        self.published.clear()
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=succeeded")
        self.assertFalse(os.path.lexists(deep))

    def _before_the_nested_link(self, change):
        """Run `change` once the first mapping made its folders, right before the second needs their place."""
        real, deep = _provision._source_found_at, self.wp / "wp-content" / "deep"

        def found(place, source):
            if place == deep and not deep.is_symlink():
                change()
            return real(place, source)
        return patch.object(_provision, "_source_found_at", found)

    def test_a_late_file_in_a_folder_the_wiring_made_is_kept(self):
        """Sol, rounds 7 and 8: nothing decides from an earlier look into the folder."""
        deep = self._nested()
        late = deep / "a" / "late.txt"
        for reachable in ([True, True, True], [False, False, False, False]):
            with self.subTest(reachable=reachable[0]), \
                    self._before_the_nested_link(lambda: late.write_text("mine\n")):
                self.reachable = list(reachable)
                self.apply_fails("rollback=succeeded", "something else changed wp-content/deep", "sb apply")
                self.assertEqual(late.read_text(), "mine\n")
                self.assertEqual(os.listdir(late.parent), ["late.txt"])
                self.assertEqual((self.target("demo"), self.target("added")), ("old", None))
                late.unlink()
                late.parent.rmdir()
                deep.rmdir()

    def test_a_folder_that_gave_way_to_a_link_is_not_followed(self):
        """Sol, round 8: the recorded paths below it would lead into a folder of someone else."""
        deep, inner = self._nested(), self.tmp / "src" / "inner"
        real = _provision._remove_wired
        # The whole folder, or one inside it, becomes a link right after the wiring looked at it.
        for swapped in (deep, deep / "a"):
            for reachable in ([True, True, True], [False, False, False, False]):
                with self.subTest(swapped=swapped.name, reachable=reachable[0]), \
                        tempfile.TemporaryDirectory(dir=self.tmp) as temporary:
                    theirs = Path(temporary) / "theirs"
                    below = theirs / "a" if swapped == deep else theirs
                    (below / "empty").mkdir(parents=True)
                    (below / "b").symlink_to(inner)

                    def swap(*args, swapped=swapped, theirs=theirs, temporary=temporary):
                        swapped.rename(Path(temporary) / "aside")
                        swapped.symlink_to(theirs)
                        return real(*args)

                    self.reachable = list(reachable)
                    with patch.object(_provision, "_remove_wired", swap):
                        self.apply_fails("something else changed wp-content/deep")
                    self.assertEqual(sorted(path.name for path in below.iterdir()), ["b", "empty"])
                    self.assertEqual(os.readlink(below / "b"), str(inner))
                    self.assertEqual(os.readlink(swapped), str(theirs))
                    swapped.unlink()
                    if swapped != deep:
                        deep.rmdir()

    def test_rollback_does_not_follow_a_link_in_the_place_of_a_folder_it_made(self):
        new = self.tmp / "src" / "new"
        made = self.wp / "wp-content" / "deep"
        self.pconf["mappings"] = {"wp-content/deep/a/b/c": str(new)}
        for same_link in (False, True):
            with self.subTest(same_link=same_link), tempfile.TemporaryDirectory(dir=self.tmp) as temporary:
                theirs = Path(temporary) / "theirs"
                (theirs / "b").mkdir(parents=True)
                if same_link:
                    (theirs / "b" / "c").symlink_to(new)
                captured, _path = self._wired()
                (made / "a").rename(Path(temporary) / "aside")
                (made / "a").symlink_to(theirs)
                errors = _provision._restore_wiring_links(captured)
                self.assertEqual([error.split(" (")[0] for error in errors],
                                 ["links not restored, they can point at the new sources: wp-content/deep/a/b/c"]
                                 if same_link else [])
                self.assertEqual([path.name for path in (theirs / "b").iterdir()], ["c"] if same_link else [])
                (made / "a").unlink()
                made.rmdir()

    def test_a_folder_that_appears_where_a_link_goes_is_kept(self):
        place = self.plugins / "added"
        real = _provision._link_state

        def state(path):
            found = real(path)
            if path == place and found[0] == "absent":
                place.mkdir()
                (place / "late.php").write_text("mine\n")
            return found

        for reachable in ([True, True, True], [False, False, False, False]):
            with self.subTest(reachable=reachable[0]), patch.object(_provision, "_link_state", state):
                self.reachable = list(reachable)
                self.apply_fails("wp-content/plugins/added")
                self.assertEqual((place / "late.php").read_text(), "mine\n")
                self.assertEqual(self.target("demo"), "old")
                (place / "late.php").unlink()
                place.rmdir()

    def test_a_source_that_the_outer_mapping_shows_already_is_left_alone(self):
        """A link there would replace the source with a link to itself."""
        assets = self.tmp / "src" / "assets"
        (assets / "images" / "v2").mkdir(parents=True)
        (assets / "images" / "v2" / "mine.png").write_text("mine\n")
        (self.tmp / "src" / "alias").symlink_to(assets / "images")
        # One folder under several names, also one that macOS reads as the same.
        for inner in ("images", "../alias", *(["../ASSETS/images"] if (self.tmp / "src" / "ASSETS").exists() else []),
                      "images/v2"):
            for reachable in ([True, True], [False, False, True]):
                with self.subTest(inner=inner, reachable=reachable[0]):
                    self.pconf["mappings"] = {"wp-content/assets": str(assets),
                                              "wp-content/assets/images": str(assets / inner)}
                    self.reachable = list(reachable)
                    self.apply()
                    self.assertEqual((assets / "images" / "v2" / "mine.png").read_text(), "mine\n")
                    self.assertFalse((assets / "images").is_symlink())

    def test_overlapping_mappings_without_files_to_lose_are_linked(self):
        assets, other = self.tmp / "src" / "assets", self.tmp / "src" / "other"
        assets.mkdir()
        other.mkdir()
        self.pconf["mappings"] = {"wp-content/assets": str(assets), "wp-content/assets/images": str(other)}
        self.reachable = [False, False, True]
        self.apply()
        self.assertEqual(os.readlink(self.wp / "wp-content" / "assets" / "images"), str(other))

    def test_rollback_restores_links_inside_the_source_of_an_outer_mapping(self):
        """With the outer link gone, the inner one is only found in the project folder."""
        assets, other, before = (self.tmp / "src" / name for name in ("assets", "other", "before"))
        for folder in (assets, other, before):
            folder.mkdir()
        inner = assets / "images"
        site = self.wp / "wp-content" / "assets"
        sources = {"wp-content/assets": str(assets), "wp-content/assets/images": str(other)}
        for order in (list(sources), list(reversed(sources))):
            for previous in (None, str(before)):
                with self.subTest(order=order, previous=previous):
                    inner.unlink(missing_ok=True)
                    if previous:
                        inner.symlink_to(previous)
                    self.pconf["mappings"] = {path: sources[path] for path in order}
                    self.reachable = [False, False, False, False]
                    self.apply_fails("rollback=succeeded")
                    self.assertFalse(os.path.lexists(site))
                    self.assertEqual(os.readlink(inner) if inner.is_symlink() else None, previous)
                    self.assertEqual(os.listdir(assets), ["images"] if previous else [])
        with self.subTest("the outer path was a link before"):
            inner.unlink()
            (before / "images").symlink_to(self.tmp / "src" / "old")
            site.symlink_to(before)
            self.pconf["mappings"] = sources
            self.reachable = [False, False, False, False]
            self.apply_fails("rollback=succeeded")
            self.assertEqual(os.readlink(site), str(before))
            self.assertEqual(os.readlink(before / "images"), str(self.tmp / "src" / "old"))
            self.assertEqual(os.listdir(assets), [])

    def test_apache_apply_repairs_5xx_after_wiring(self):
        self.pconf["server"] = self.runtime["server"] = "apache"
        self.web = {"wp": "running"}
        with patch.object(_instances, "_build_instance_block", lambda *_a, **_k: {"server": "apache"}):
            self.reachable = [False, False, True]
            self.apply()
            self.assertEqual((self.target("demo"), self.published[-1]["status"]), ("new", "ready"))
            self.published.clear()
            (self.plugins / "demo").unlink()
            (self.plugins / "demo").symlink_to(self.tmp / "src" / "old")
            self.reachable = [False, False, False, False]
            self.apply_fails("rollback=succeeded", "after the declared plugins and themes were linked")
            self.assertEqual(self.target("demo"), "old")

    def test_herd_apply_skips_compose_reachability_repair(self):
        """Herd serves the site itself: no containers to start, probe or prove."""
        self.pconf["server"] = self.runtime["server"] = "herd"
        folder = self.plugins / "added"
        folder.mkdir()
        (folder / "old.php").write_text("old\n")
        with patch.object(_instances, "_build_instance_block", lambda *_a, **_k: {"server": "herd"}), \
                patch.object(_instances, "_pin_wp_constants_in_config"), \
                patch.object(_instances, "compose", side_effect=AssertionError("no Compose")), \
                patch.object(_instances, "exec_docker", side_effect=AssertionError("no Docker")), \
                patch.object(_instances, "_wait_reachable", side_effect=AssertionError("no probe")):
            self.apply()
        self.assertEqual((self.target("demo"), self.target("added")), ("new", "added"))
        self.assertEqual(self.published[-1]["status"], "ready")

    def test_a_reachable_site_still_gets_a_link_for_a_real_folder(self):
        folder = self.plugins / "added"
        folder.mkdir()
        (folder / "old.php").write_text("old\n")
        self.reachable = [True, True]
        self.apply()
        self.assertEqual(self.target("added"), "added")

    def test_a_replaced_real_folder_is_named_and_not_called_restored(self):
        folder = self.plugins / "added"
        folder.mkdir()
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=incomplete", "real folders that this apply replaced",
                  "wp-content/plugins/added")
        self.assertEqual(self.target("demo"), "old")

    def test_a_link_that_cannot_be_restored_is_named(self):
        self.reachable = [False, False, False, False]
        real = os.unlink

        def unlink(path, *args, **kwargs):
            if path == "demo" and self.target("demo") == "new":
                raise PermissionError("denied")
            return real(path, *args, **kwargs)

        with patch.object(_provision.os, "unlink", unlink):
            self.apply_fails("rollback=incomplete", "can point at the new sources: wp-content/plugins/demo",
                      "rerun `sb apply")

    def test_a_link_changed_by_something_else_is_left_alone(self):
        captured, _path = self._wired()
        (self.plugins / "demo").unlink()
        (self.plugins / "demo").symlink_to(self.tmp / "elsewhere")
        errors = _provision._restore_wiring_links(captured)
        self.assertEqual(self.target("demo"), "elsewhere")
        self.assertIn("wp-content/plugins/demo", errors[0])

    SOURCES = "wp-content/mu-plugins/sandbox-local-sources.json"

    def _wired(self, before=None):
        """Capture, wire, and return (captured, source map)."""
        path = self.wp / self.SOURCES
        path.parent.mkdir(parents=True, exist_ok=True)
        if before is not None:
            path.write_text(before)
        captured = _provision._new_wiring_record("fixture")
        _provision._wire_project_plugins("fixture", str(self.root), self.pconf, captured=captured)
        return captured, path

    def test_rollback_restores_the_source_map_this_apply_wrote(self):
        self.pconf["plugins_resolved"].update({
            "later": {"source": {"kind": "path", "value": str(self.tmp / "missing")}, "on_demand": True},
            "zipped": {"source": {"kind": "zip", "value": "https://example.test/z.zip"}, "on_demand": True}})
        captured, path = self._wired('{"before": 1}')
        self.assertEqual(set(json.loads(path.read_text())), {"demo", "added", "later", "zipped"})
        mode = path.stat().st_mode
        self.assertEqual(_provision._restore_wiring_links(captured), [])
        self.assertEqual((path.read_text(), path.stat().st_mode), ('{"before": 1}', mode))
        self.assertEqual(os.listdir(path.parent), [path.name])

    def test_rollback_removes_a_source_map_that_did_not_exist(self):
        captured, path = self._wired()
        self.assertEqual(_provision._restore_wiring_links(captured), [])
        self.assertEqual(os.listdir(path.parent), [])

    def test_rollback_leaves_matching_source_map_when_wiring_never_wrote(self):
        """Another writer can store the very bytes this wiring would have written."""
        captured, path = self._wired('{"before": 1}')
        same = path.read_bytes()
        path.write_text('{"before": 1}')
        captured = _provision._new_wiring_record("fixture")
        path.write_bytes(same)
        self.assertEqual(_provision._restore_wiring_links(captured), [])
        self.assertEqual(path.read_bytes(), same)

    def test_rollback_preserves_source_map_replaced_between_check_and_mutation(self):
        for before in (None, '{"before": 1}'):
            for moment in ("check", "rename"):
                with self.subTest(before=before, after=moment):
                    captured, path = self._wired(before)
                    rename = os.rename

                    def racing(source, target, **folders):
                        if moment == "check":  # A new file, after the check of the old one.
                            other = path.with_name("other")
                            other.write_text('{"other": 1}')
                            os.replace(other, path)
                        rename(source, target, **folders)
                        if moment == "rename":  # A new file in the place that is now free.
                            path.write_text('{"other": 1}')

                    with patch.object(_provision.os, "rename", racing):
                        errors = _provision._restore_wiring_links(captured)
                    self.assertEqual(path.read_text(), '{"other": 1}')
                    if (before, moment) != (None, "rename"):  # There, "absent" was restored first.
                        self.assertIn("source map", errors[0])
                    self.assertEqual(os.listdir(path.parent), [path.name])
                    path.unlink()

    def test_source_map_rollback_does_not_follow_a_folder_that_became_a_link(self):
        """Neon, round 9: the folder is swapped after the rollback looked at it."""
        captured, path = self._wired('{"before": 1}')
        theirs, aside = self.tmp / "theirs", self.tmp / "aside"
        theirs.mkdir()
        os.link(path, theirs / path.name)  # The same file, so the check of the content passes.
        written, real = path.read_text(), _provision._file_identity

        def swapping(found):
            if not aside.exists():
                path.parent.rename(aside)
                path.parent.symlink_to(theirs)
            return real(found)

        with patch.object(_provision, "_file_identity", swapping):
            _provision._restore_wiring_links(captured)
        self.assertEqual((theirs / path.name).read_text(), written)
        self.assertEqual(os.listdir(theirs), [path.name])
        self.assertEqual(os.listdir(aside), [path.name])

    def test_a_source_map_that_becomes_a_link_gives_no_mode(self):
        path = self.wp / self.SOURCES
        path.parent.mkdir()
        path.write_text('{"before": 1}')
        path.chmod(0o640)
        theirs = self.tmp / "theirs.json"
        theirs.write_text("{}")
        theirs.chmod(0o777)
        real = _provision._file_state

        def swapping(place):
            found = real(place)
            path.unlink()
            path.symlink_to(theirs)
            return found

        with patch.object(_provision, "_file_state", swapping):
            _provision._write_local_sources("fixture", {"demo": {}})
        self.assertFalse(path.is_symlink())
        self.assertEqual(path.stat().st_mode & 0o111, 0)
        self.assertEqual(theirs.read_text(), "{}")

    def test_source_map_rollback_keeps_both_foreign_writes(self):
        """Two other writers, one before and one after the map is moved aside."""
        captured, path = self._wired('{"before": 1}')
        rename = os.rename

        def racing(source, target, **folders):
            other = path.with_name("other")
            other.write_text('{"first": 1}')
            os.replace(other, path)
            rename(source, target, **folders)
            path.write_text('{"second": 1}')

        with patch.object(_provision.os, "rename", racing):
            errors = _provision._restore_wiring_links(captured)
        self.assertIn("source map", errors[0])
        self.assertEqual(path.read_text(), '{"second": 1}')
        self.assertEqual({(path.parent / name).read_text() for name in os.listdir(path.parent)},
                         {'{"first": 1}', '{"second": 1}'})

    def test_rollback_preserves_replaced_source_map(self):
        for before in (None, '{"before": 1}'):
            with self.subTest(before=before, by="another writer"):
                captured, path = self._wired(before)
                path.write_text('{"other": 1}')
                errors = _provision._restore_wiring_links(captured)
                self.assertIn("source map", errors[0])
                self.assertEqual(path.read_text(), '{"other": 1}')
                path.unlink()
            with self.subTest(before=before, by="a link"):
                captured, path = self._wired(before)
                outside = self.tmp / "outside.json"
                outside.write_bytes(path.read_bytes())
                path.unlink()
                path.symlink_to(outside)
                errors = _provision._restore_wiring_links(captured)
                self.assertIn("source map", errors[0])
                self.assertEqual(set(json.loads(outside.read_text())), {"demo", "added"})
                self.assertTrue(path.is_symlink())
                path.unlink()

    def test_a_source_map_that_appears_before_the_wiring_writes_is_kept(self):
        captured = _provision._new_wiring_record("fixture")
        path = self.wp / self.SOURCES
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"other": 1}')
        self.assertEqual(_provision._restore_wiring_links(captured), [])
        self.assertEqual(path.read_text(), '{"other": 1}')

    def _project_file(self):
        mine = self.tmp / "src" / "mu" / "sandbox-local-sources.json"
        mine.parent.mkdir()
        mine.write_text('{"mine": 1}\n')
        return mine

    def test_the_source_map_never_replaces_a_project_file_that_a_mapping_shows(self):
        """Sol, round 7: the mapping links the map's own path to a file of the project."""
        mine, place = self._project_file(), self.wp / self.SOURCES
        for previous in (None, "link", "map"):
            for reachable in ([True, True, True], [False, False, False, False]):
                with self.subTest(previous=previous, reachable=reachable[0]):
                    self.pconf["mappings"] = {self.SOURCES: str(mine)}
                    place.parent.mkdir(exist_ok=True)
                    if previous == "link":
                        place.symlink_to(mine)
                    elif previous == "map":
                        place.write_text('{"before": 1}')
                    self.reachable = list(reachable)
                    fails = patch.object(_instances, "_reconcile_wp_core", side_effect=RuntimeError("late failure"))
                    with fails if reachable[0] else contextlib.nullcontext():
                        message = self.apply_fails("rollback=")
                    self.assertEqual(mine.read_text(), '{"mine": 1}\n')
                    if previous == "map" and reachable[0]:  # The link replaced a real file for good.
                        self.assertIn("rollback=incomplete", message)
                        self.assertIn(self.SOURCES, message)
                    else:
                        self.assertIn("rollback=succeeded", message)
                        self.assertEqual(os.readlink(place) if place.is_symlink() else None,
                                         str(mine) if previous == "link" else None)
                    if previous == "map" and not reachable[0]:
                        self.assertEqual(place.read_text(), '{"before": 1}')
                    self.assertEqual([path.name for path in mine.parent.iterdir()], [mine.name])
                    if os.path.lexists(place):
                        place.unlink()
        with self.subTest("an apply that succeeds"):
            self.reachable = [True, True]
            self.apply()
            self.assertEqual(mine.read_text(), '{"mine": 1}\n')
            self.assertFalse(place.is_symlink())
            self.assertEqual(set(json.loads(place.read_text())), {"demo", "added"})

    def test_rollback_restores_a_project_file_in_a_mapped_mu_plugins_folder(self):
        mine = self._project_file()
        self.pconf["mappings"] = {"wp-content/mu-plugins": str(mine.parent)}
        self.reachable = [False, False, False, False]
        self.apply_fails("rollback=succeeded")
        self.assertEqual(mine.read_text(), '{"mine": 1}\n')
        self.assertEqual([path.name for path in mine.parent.iterdir()], [mine.name])
        self.assertFalse(os.path.lexists(self.wp / "wp-content" / "mu-plugins"))

    def test_a_source_map_that_cannot_be_written_leaves_what_was_there(self):
        """Sol, round 8: a link was gone already when the new file could not be opened."""
        path, theirs = self.wp / self.SOURCES, self.tmp / "theirs.json"
        path.parent.mkdir()
        theirs.write_text('{"theirs": 1}')
        real_open, real_fdopen = os.open, os.fdopen

        def no_descriptor(target, flags, *args, **kwargs):
            if "sandbox-local-sources" in str(target) and flags & os.O_CREAT:
                raise OSError(24, "Too many open files")
            return real_open(target, flags, *args, **kwargs)

        def full(descriptor, *args, **kwargs):
            handle = real_fdopen(descriptor, *args, **kwargs)
            write = handle.write

            class Full:
                fileno, flush = handle.fileno, handle.flush

                def write(self, text):
                    write(text[:5])
                    handle.flush()
                    raise OSError(28, "No space left on device")

            class Opened:
                def __enter__(self):
                    return Full()

                def __exit__(self, *_error):
                    handle.close()

            return Opened()

        def refused(*_args, **_kwargs):
            raise PermissionError(13, "Permission denied")

        for before in ("nothing", "link", "file"):
            for call, failing in (("open", no_descriptor), ("fdopen", full), ("replace", refused)):
                for journal in (True, False):
                    with self.subTest(before=before, call=call, journal=journal):
                        path.unlink(missing_ok=True)
                        if before == "link":
                            path.symlink_to(theirs)
                        elif before == "file":
                            path.write_text('{"before": 1}')
                        state = _provision._file_state(path)
                        captured = _provision._new_wiring_record("fixture") if journal else None
                        with patch.object(_provision.os, call, failing), self.assertRaises(OSError):
                            _provision._wire_project_plugins(
                                "fixture", str(self.root), self.pconf, captured=captured)
                        self.assertEqual(_provision._file_state(path), state)
                        if journal:
                            self.assertEqual(_provision._restore_wiring_links(captured), [])
                            self.assertEqual(_provision._file_state(path), state)
                        self.assertEqual(os.listdir(path.parent), [] if before == "nothing" else [path.name])
                        self.assertEqual(theirs.read_text(), '{"theirs": 1}')

    def test_a_new_source_map_keeps_the_mode_of_the_old_one(self):
        path = self.wp / self.SOURCES
        path.parent.mkdir()
        path.write_text('{"before": 1}')
        path.chmod(0o664)
        self.reachable = [True, True]
        self.apply()
        self.assertEqual(path.stat().st_mode & 0o777, 0o664)
        self.assertEqual(set(json.loads(path.read_text())), {"demo", "added"})


class StoppedApplyTests(_Fixture):
    def setUp(self):
        super().setUp()
        self.volumes = ["sandbox-fixture_db_data"]
        self.docker = []

        def exec_docker(*args, **_kwargs):
            self.docker.append(args)
            found = args[-1] in self.volumes
            return _done(args[-1] + "\n" if found else "", returncode=0 if found else 1)

        self.enterContext(patch.object(_instances, "exec_docker", exec_docker))

    def test_stopped_apply_refuses_a_missing_database_volume(self):
        """`up` would create an empty one behind the site's files."""
        self.format = lambda _rows: ""
        gone = lambda *_a, **_k: _done("", returncode=1)
        for name, answer in (("missing", gone), ("no docker", lambda *_a, **_k: None),
                             ("another name", lambda *_a, **_k: _done("other\n"))):
            with self.subTest(name), patch.object(_instances, "exec_docker", answer), \
                    patch.object(_instances, "_start_stopped_instance") as start:
                self.apply_fails("database volume could not be confirmed", "will not create or replace that volume",
                                 "restore a snapshot")
                start.assert_not_called()
        self.assertEqual((self.ups, self.target("demo")), (0, "old"))

    def test_a_stopped_apply_starts_the_child_once_under_the_project_lock(self):
        rows = []
        self.format = lambda _rows: _lines(rows)
        starts = []

        def child(argv, **_kwargs):
            with open(project_lock_path(self.root, self.locks), "a") as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            starts.append(argv[1:])
            rows.extend({"Service": name, "State": "running"} for name in ("db", "wp", "nginx"))
            return _done('{"ok": true}\n')

        self.reachable = [True, True]
        with patch.object(_instances.subprocess, "run", side_effect=child):
            self.apply()
        self.assertEqual(starts, [["up", "--instance", "fixture", "--json"]])
        self.assertEqual(self.published[-1]["status"], "ready")

    def test_malformed_state_output_never_starts_a_stack(self):
        for output in ("not json", "[1, null]", "{}", '{"Service": "wp"}',
                       '{"Service": "wp", "State": ""}'):
            with self.subTest(output=output):
                self.format = lambda _rows, output=output: output
                with patch.object(_instances, "_start_stopped_instance") as start:
                    self.apply_fails("runtime dependency state is unavailable")
                start.assert_not_called()

    def test_ps_forms(self):
        row = {"Service": "wp", "State": "running"}
        oneoff = {"Service": "wp", "State": "exited", "Labels": "com.docker.compose.oneoff=True"}
        for output, expected in (("", ([], True)), ("[]", ([], True)),
                                 (json.dumps([row, oneoff]), ([row], True)),
                                 (_lines([row, oneoff]), ([row], True)),
                                 (_lines([row]) + "\nnoise", ([row], False))):
            with self.subTest(output=output):
                self.assertEqual(_instances._compose_ps_rows(output), expected)


class FatalLineTests(_Fixture):
    def summary(self, line):
        self.logs = line
        return _instances._last_php_fatal("fixture")

    def test_only_structured_parts_are_shown(self):
        plugin = "/var/www/html/wp-content/plugins/demo/inc/a.php"
        text = " (its text: `sb logs --instance fixture`)"
        for line, expected in (
                (f"PHP Fatal error:  Uncaught Acme\\Api\\Failure: key {OPAQUE} in {plugin}:12",
                 "Fatal error (Acme\\Api\\Failure) at plugins/demo/inc/a.php:12"),
                (f"PHP Fatal error:  Uncaught Exception: key {OPAQUE}", "Fatal error (Exception)"),
                (f"PHP Parse error:  unexpected '{OPAQUE}' in /srv/{OPAQUE}/b.php on line 3",
                 "Parse error at b.php:3"),
                (f"PHP Fatal error:  {OPAQUE} in {plugin} on line 9 and {OPAQUE}", "Fatal error"),
                (f"PHP Fatal error:  Uncaught {OPAQUE} is wrong", "Fatal error")):
            with self.subTest(line=line):
                result = self.summary("wp-1  | " + line)
                self.assertEqual(result, f"; last PHP error: {expected}{text}")
                self.assertNotIn(OPAQUE, result)

    def test_an_opaque_value_never_reaches_the_apply_error(self):
        self.logs = f"wp-1  | PHP Fatal error:  Uncaught Error: refused {OPAQUE} in /x/demo.php:4\n"
        self.reachable = [False, False, False, False]
        self.assertNotIn(OPAQUE, self.apply_fails("last PHP error: Fatal error (Error) at demo.php:4"))


if __name__ == "__main__":
    unittest.main()
