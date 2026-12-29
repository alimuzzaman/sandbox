"""Profiling must preserve discovery, including skips and repeated IDs."""

import io
import unittest

from scripts import profile_selftest as profile


def report(names, module):
    return {"discovered": ["a", "a", "b"], "executed": names, "fixture_skips": [],
            "skipped": [], "ok": True, "discovery_seconds": 1, "run_seconds": 2,
            "module_seconds": {module: 2}}


class ProfilerTests(unittest.TestCase):
    def test_longest_first_assignment_keeps_modules_whole(self):
        counts = {"a": 8, "b": 4, "c": 1}
        self.assertEqual(profile.partition(counts, {"c": 9}, 2), {"c": 0, "a": 1, "b": 1})
        with self.assertRaises(ValueError):
            profile.partition(counts, {"c": float("nan")}, 2)

    def test_combine_preserves_multiplicity_and_rejects_partial_results(self):
        first = report(["a", "a"], "one")
        second = report(["b"], "two")
        self.assertEqual(profile.combine([first, second])["cases"], 3)
        for changes in ({"executed": ["a"]}, {"ok": False}, {"discovered": ["b"]},
                        {"module_seconds": {"two": 1}}, {"executed": ["a", "b"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                profile.combine([{**first, **changes}, second])

    def test_class_skip_accounts_for_exactly_the_unstarted_cases(self):
        class NoTool(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("optional tool missing")

            def test_first(self):
                self.fail()

            def test_second(self):
                self.fail()

        cases = [NoTool("test_first"), NoTool("test_second")]
        runner = unittest.TextTestRunner(resultclass=profile.TimedResult, stream=io.StringIO())
        result = runner.run(unittest.TestSuite(cases))
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.executed, [])
        self.assertEqual(profile.fixture_skips(cases + [self], result), [t.id() for t in cases])
