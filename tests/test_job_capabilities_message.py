"""`sb job-capabilities` says what is wrong with the call and what to pass."""
import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application import server_cli
from sandbox.commands import job_policy


class JobCapabilitiesMessageTests(unittest.TestCase):
    def refusal(self, **given):
        args = SimpleNamespace(**{"inspect_delivery": None, "inspect_host_target": False,
                                  "origin_remote_name": None, "target": None, "name": None,
                                  "environment": None, **given})
        output = io.StringIO()
        with patch.object(server_cli, "capabilities",
                          side_effect=server_cli.ServerCLIUnavailable("/private/path")), \
                redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
            job_policy.cmd_job_capabilities({}, args)
        self.assertEqual(stopped.exception.code, 1)
        answer = json.loads(output.getvalue())
        self.assertEqual(set(answer), {"schema_version", "ok", "code", "error"})
        self.assertEqual(answer["code"], "server_cli_capability_unavailable")
        return answer["error"]

    def test_a_server_name_given_as_target_points_to_the_right_command(self):
        error = self.refusal(target="box")
        self.assertIn("--target works only with --inspect-host-target", error)
        self.assertIn("./sb remote service status NAME", error)

    def test_an_incomplete_inspection_names_the_missing_options(self):
        error = self.refusal(inspect_host_target=True, target="project/dev")
        self.assertIn("needs --origin-remote-name NAME", error)

    def test_a_machine_without_the_service_says_so_without_the_cause(self):
        error = self.refusal()
        self.assertIn("installed on this machine", error)
        self.assertNotIn("/private/path", error)


if __name__ == "__main__":
    unittest.main()
