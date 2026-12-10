"""Control-protocol declaration and the single compatibility verdict (spec 061)."""
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandbox.remote_runtime import protocol as protocol_mod  # noqa: E402
from sandbox.remote_runtime.protocol import ControlProtocol, parse_protocol  # noqa: E402
from sandbox.remote_runtime import verdict as v  # noqa: E402

M = "a" * 24
F = "b" * 24


class ProtocolTests(unittest.TestCase):
    def test_local_declaration_is_a_valid_range(self):
        local = protocol_mod.local_protocol()
        self.assertGreaterEqual(local.spoken, local.oldest_served)
        self.assertEqual(parse_protocol(local.encode()), local)

    def test_unit_environment_line_round_trips(self):
        line = protocol_mod.unit_environment_line(ControlProtocol(3, 2))
        self.assertEqual(line, "Environment=SANDBOX_REMOTE_MCP_CONTROL_PROTOCOL=3:2")
        self.assertEqual(parse_protocol(line.split("=", 2)[2]), ControlProtocol(3, 2))

    def test_malformed_values_parse_to_none(self):
        for value in (None, "", "1", "0:0", "2:3", "x:1", "1:1:1", " 1 : 1", "-1:1", 5):
            with self.subTest(value=value):
                self.assertIsNone(parse_protocol(value))

    def test_invalid_ranges_are_rejected(self):
        for spoken, oldest in ((0, 1), (1, 2), (True, 1), (1.0, 1)):
            with self.subTest(spoken=spoken, oldest=oldest), self.assertRaises(ValueError):
                ControlProtocol(spoken, oldest)


class VerdictTests(unittest.TestCase):
    def verdict(self, local, installed, *, installed_revision=M, local_revision=F,
                determinate=True, strict=False):
        return v.compatibility(local_revision=local_revision,
                               installed_revision=installed_revision,
                               installed_protocol=installed, determinate=determinate,
                               strict=strict, local=local)

    def test_fixed_controller_state_set(self):
        cases = [
            ("same protocol, different revision", ControlProtocol(2, 1), ControlProtocol(2, 1), {}, v.COMPATIBLE, True),
            ("older but served", ControlProtocol(1, 1), ControlProtocol(3, 1), {}, v.COMPATIBLE, True),
            ("newer protocol", ControlProtocol(3, 1), ControlProtocol(2, 1), {}, v.PROTOCOL_NEWER, False),
            ("older than minimum", ControlProtocol(1, 1), ControlProtocol(3, 2), {}, v.PROTOCOL_TOO_OLD, False),
            ("undeclared runtime, different revision", ControlProtocol(1, 1), None, {}, v.EXACT_ONLY, False),
            ("undeclared runtime, same revision", ControlProtocol(1, 1), None, {"local_revision": M}, v.EXACT_ONLY, True),
            ("indeterminate status", ControlProtocol(1, 1), ControlProtocol(1, 1), {"determinate": False}, v.UNKNOWN, False),
            ("missing installed revision", ControlProtocol(1, 1), ControlProtocol(1, 1), {"installed_revision": None}, v.UNKNOWN, False),
            ("strict at a different revision", ControlProtocol(1, 1), ControlProtocol(1, 1), {"strict": True}, v.COMPATIBLE, False),
            ("strict at the same revision", ControlProtocol(1, 1), ControlProtocol(1, 1), {"strict": True, "local_revision": M}, v.COMPATIBLE, True),
        ]
        for name, local, installed, extra, state, ok in cases:
            with self.subTest(name):
                result = self.verdict(local, installed, **extra)
                self.assertEqual(result.state, state)
                self.assertIs(result.ok, ok)
                self.assertIn(result.state, v.STATES)

    def test_mapping_carries_both_sides(self):
        result = self.verdict(ControlProtocol(2, 1), ControlProtocol(1, 1))
        mapping = result.as_mapping()
        self.assertEqual(mapping["local"], {"revision": F, "protocol": {"spoken": 2, "oldest_served": 1}})
        self.assertEqual(mapping["installed"]["revision"], M)
        self.assertEqual(mapping["state"], v.PROTOCOL_NEWER)

    def test_strict_requested_by_flag_or_environment(self):
        self.assertTrue(v.strict_requested(True, {}))
        self.assertTrue(v.strict_requested(False, {"SANDBOX_STRICT_RUNTIME": "1"}))
        self.assertFalse(v.strict_requested(False, {"SANDBOX_STRICT_RUNTIME": "true"}))
        self.assertFalse(v.strict_requested(None, {}))


class VerbAdmissionTests(unittest.TestCase):
    """Decision 0014: a runtime behind on the global protocol still serves a
    verb whose payloads have not changed since the protocol it speaks."""

    # Fixed numbers, so the next legitimate job payload change (which records
    # since == spoken) does not break these behaviour tests.
    LOCAL = ControlProtocol(12, 1)
    SINCE = 10

    def setUp(self):
        for patch in (mock.patch.object(v, "local_protocol", return_value=self.LOCAL),
                      mock.patch.object(v, "required_protocol",
                                        side_effect=lambda verb: self.SINCE
                                        if verb == "job.exec" else None)):
            patch.start()
            self.addCleanup(patch.stop)

    def status(self, installed_spoken, *, oldest=1, strict=False, local=None):
        local = local or self.LOCAL
        installed = ControlProtocol(installed_spoken, oldest)
        result = v.compatibility(local_revision=F, installed_revision=M,
                                 installed_protocol=installed, strict=strict, local=local)
        return {"compatibility": result.as_mapping()}

    def test_a_runtime_behind_but_at_the_job_minimum_still_serves_jobs(self):
        for spoken in (self.SINCE, self.LOCAL.spoken - 1):
            status = self.status(spoken)
            with self.subTest(spoken=spoken):
                self.assertEqual(v.admitted(status), (False, v.PROTOCOL_NEWER))
                self.assertEqual(v.admitted(status, "job.exec"), (True, v.PROTOCOL_NEWER))

    def test_a_runtime_older_than_the_job_payloads_is_refused(self):
        status = self.status(self.SINCE - 1)
        self.assertEqual(v.admitted(status, "job.exec"), (False, v.PROTOCOL_NEWER))

    def test_strict_mode_and_unknown_verbs_keep_the_global_rule(self):
        behind = self.LOCAL.spoken - 1
        self.assertEqual(v.admitted(self.status(behind, strict=True), "job.exec"),
                         (False, v.PROTOCOL_NEWER))
        self.assertEqual(v.admitted(self.status(behind), "push_local"),
                         (False, v.PROTOCOL_NEWER))

    def test_other_refusals_are_never_widened(self):
        too_old = {"compatibility": v.compatibility(
            local_revision=F, installed_revision=M,
            installed_protocol=ControlProtocol(self.LOCAL.spoken + 5, self.LOCAL.spoken + 1),
        ).as_mapping()}
        self.assertEqual(v.admitted(too_old, "job.exec"), (False, v.PROTOCOL_TOO_OLD))
        unknown = {"compatibility": v.compatibility(
            local_revision=F, installed_revision=M, installed_protocol=None,
            determinate=False).as_mapping()}
        self.assertEqual(v.admitted(unknown, "job.exec"), (False, v.UNKNOWN))
        self.assertEqual(v.admitted(None, "job.exec"), (False, v.UNKNOWN))

    def test_a_malformed_installed_protocol_is_not_trusted(self):
        for bad in (None, {"spoken": "35", "oldest_served": 1}, {"spoken": True, "oldest_served": 1},
                    {"spoken": 35}, {"spoken": 0, "oldest_served": 1}, "35:1"):
            status = self.status(self.LOCAL.spoken - 1)
            status["compatibility"]["installed"]["protocol"] = bad
            with self.subTest(bad=bad):
                self.assertEqual(v.admitted(status, "job.exec"), (False, v.PROTOCOL_NEWER))



class RecordedMinimumTests(unittest.TestCase):
    """The real manifest record that ``required_protocol`` reads."""

    def setUp(self):
        v.required_protocol.cache_clear()
        self.addCleanup(v.required_protocol.cache_clear)

    def test_job_exec_minimum_is_within_the_spoken_protocol(self):
        since = v.required_protocol("job.exec")
        self.assertIsInstance(since, int)
        self.assertTrue(1 <= since <= protocol_mod.local_protocol().spoken)

    def test_a_missing_or_stale_manifest_record_keeps_the_global_rule(self):
        local = protocol_mod.local_protocol()
        with mock.patch.object(v, "local_protocol",
                               return_value=ControlProtocol(local.spoken + 1, 1)):
            self.assertIsNone(v.required_protocol("job.exec"))
        v.required_protocol.cache_clear()
        self.assertIsNone(v.required_protocol("no.such.verb"))


class ExactChecksStayExactTests(unittest.TestCase):
    """Spec 061 FR-004: binding checks keep exact revision comparison.

    Cleanup-routine enable is no longer one (decision 0014): the timer runs
    the host's own ``sb``. Strict mode keeps it exact on the controller.
    """

    def test_exact_sites_do_not_consult_the_verdict(self):
        root = Path(__file__).resolve().parent.parent / "sandbox"
        for relative in ("resources/host_memory/remote.py",
                         "delivery/trace_context.py"):
            with self.subTest(path=relative):
                self.assertNotIn("sandbox.remote_runtime", (root / relative).read_text())


if __name__ == "__main__":
    unittest.main()
