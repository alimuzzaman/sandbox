"""Run the dashboard poller tests and check the vendored bundle carries the fix."""
import re
import shutil
import unittest
from pathlib import Path
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]


class WebPollerTests(unittest.TestCase):
    def test_poller_node_suite(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is unavailable")
        version = run_test_process([node, "--version"], capture_output=True, text=True, timeout=10).stdout
        match = re.match(r"v(\d+)", version)
        if not match or int(match.group(1)) < 24:
            self.skipTest("node 24 or newer runs TypeScript tests directly")
        result = run_test_process(
            [node, "--test", "src/web/tests/poller.test.ts", "src/web/tests/hostlabels.test.ts",
             "src/web/tests/sharelabels.test.ts", "src/web/tests/stack-route.test.ts",
             "src/web/tests/stackfacts.test.ts", "src/web/tests/morph.test.ts",
             "src/web/tests/stack-signin.test.ts", "src/web/tests/remote-view.test.ts"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-4000:] + result.stderr[-1000:])

    def test_vendored_bundle_contains_the_polling_fix(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        # The operation console (src/web/src/ui/console.ts, actions.ts) names a
        # lost observation and a guarded instance without resubmitting.
        self.assertIn("Observation stopped; the job may still be running", bundle)
        self.assertIn("Observation stopped; completion is unconfirmed", bundle)
        self.assertIn("Action still guarded: ", bundle)

    def test_vendored_bundle_resolves_a_stack_by_its_remote_name(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        self.assertIn("history.replaceState(history.state", bundle)

    def test_vendored_bundle_contains_the_lifetime_follow_up(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        for text in ("unclassified, protected", "applied before tracking", "delivery unverified",
                     "Hosted apps (sb host apply / stacks)", "Sandbox dev instances", "point-in-time"):
            self.assertIn(text, bundle)

    def test_page_shell_fades_only_on_route_changes(self):
        from sandbox.core._paths import _WEB_PAGE
        dev = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        for name, page in (("_WEB_PAGE", _WEB_PAGE), ("index.html", dev)):
            with self.subTest(page=name):
                # A poll redraw must never replay the fade on every panel child.
                self.assertNotIn("#detail > * {", page)
                self.assertIn("#detail.route-enter > * { animation: fadein", page)
                # No imitation window controls.
                for color in ("#ff5f57", "#febc2e", "#28c840"):
                    self.assertNotIn(color, page)
                self.assertIn('id="primaryNav"', page)
                self.assertNotIn('id="usageBtn"', page)

    def test_vendored_bundle_patches_redraws_in_place(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        for text in ("route-enter", "data-morph-preserve", "data-rowmenu-pop", "Panel host",
                     "Review cleanup plan", "Page not found", "Loading agent usage"):
            self.assertIn(text, bundle)
        self.assertNotIn("This server · resources", bundle)

    def test_vendored_bundle_keeps_remote_names_out_of_executable_handlers(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        for action in ("open-cleanup", "refresh-remote"):
            self.assertIn(f'data-page-action="{action}"', bundle)
        self.assertIn('data-scan-mode="deep"', bundle)
        self.assertNotRegex(bundle, r'onclick="sb\.(openCleanup|refreshRemote)\(')
        source = (ROOT / "src/web/src/pages/remote.ts").read_text(encoding="utf-8")
        self.assertIn('data-remote="${esc(name)}"', source)

    def test_vendored_bundle_contains_sign_in_pending_tab_page(self):
        bundle = (ROOT / "config" / "sandbox-web.js").read_text(encoding="utf-8")
        self.assertIn("Opening WordPress admin for ", bundle)


if __name__ == "__main__":
    unittest.main()
