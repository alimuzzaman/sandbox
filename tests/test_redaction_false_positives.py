"""Harmless output and arguments that once read as credentials (feedback cluster 4).

Each harmless shape is paired with a credential of similar shape that must
still be hidden or refused. All values are synthetic.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import random
import unittest
from types import SimpleNamespace
from unittest import mock

from sandbox.services.redaction import (
    REDACTED,
    REDACTION_FAILED,
    StreamingRedactor,
    argv_contains_credentials,
    argv_credential_classes,
    argv_credential_hint,
    redact_text,
)
from sandbox.services.process import ProcessResult
from tests.redaction_corpus import (
    ALL_FORBIDDEN, ASSIGNMENT_TOKEN, AWS, GOOGLE, HARMLESS_TEXT_CASES, NEAR_MISS_CASES,
)

GOOGLE_REFRESH = "1//0" + "Fixture9" * 5


def _stream(source: bytes, *cuts: int) -> bytes:
    redactor = StreamingRedactor()
    edges = (0, *cuts, len(source))
    return b"".join(redactor.feed(source[a:b]) for a, b in zip(edges, edges[1:])) + redactor.finish()


class HarmlessTextPasses(unittest.TestCase):
    def test_harmless_text_is_unchanged_at_every_split(self):
        for name, text in HARMLESS_TEXT_CASES:
            with self.subTest(case=name):
                self.assertEqual(redact_text(text), text)
                raw = (text + "\n").encode()
                for cut in range(len(raw) + 1):
                    self.assertEqual(_stream(raw, cut), raw, cut)
                self.assertEqual(_stream(raw, *range(1, len(raw))), raw)

    def test_similar_credentials_stay_hidden_at_every_split(self):
        for case in NEAR_MISS_CASES:
            with self.subTest(case=case.name):
                raw = (case.value + "\n").encode()
                rendered = [redact_text(case.value).encode(), _stream(raw, *range(1, len(raw)))]
                rendered += [_stream(raw, cut) for cut in range(len(raw) + 1)]
                self.assertFalse(any(value.encode() in item for item in rendered
                                     for value in case.forbidden))

    def test_a_short_value_is_shown_only_once_its_line_has_ended(self):
        redactor = StreamingRedactor()
        self.assertNotIn(b"200", redactor.feed(b"x_token: 200"))
        rest = redactor.feed(b"4synthetic\n") + redactor.finish()
        self.assertNotIn(b"200", rest)
        self.assertNotIn(b"synthetic", rest)


class Base64Passes(unittest.TestCase):
    def test_binary_data_in_base64_is_unchanged(self):
        rng = random.Random(4)
        for index in range(150):
            text = base64.b64encode(rng.randbytes(12_288)).decode()
            self.assertEqual(redact_text(text), text, index)

    def test_key_prefix_inside_a_base64_run_is_data_and_next_to_a_separator_is_a_key(self):
        run = base64.b64encode(random.Random(5).randbytes(90)).decode()
        self.assertGreater(len(run), 64)
        for key in (AWS, GOOGLE, GOOGLE_REFRESH):
            with self.subTest(prefix=key[:4]):
                self.assertEqual(redact_text(run + key), run + key)
                for before in ("", "=", '"', ":", "\\n", "%3D", "key_", "-", "/", "x", "a/b/",
                               "Ab1" * 13, run + "/", run + "=", run + " ", run + "\n", run + "\\n",
                               "a" * 80, "Ab1/" * 40):
                    self.assertNotIn(key, redact_text(before + key), before[-5:])
                    raw = (before + key + "\n").encode()
                    self.assertNotIn(key.encode(), _stream(raw, len(before) + 2))
        self.assertNotIn(AWS.lower(), redact_text("id " + AWS.lower()))


class UnreadableUrl(unittest.TestCase):
    def test_only_the_url_is_dropped(self):
        rendered = redact_text(f"302 https://[host]/login done\ntoken={ASSIGNMENT_TOKEN}\n")
        self.assertEqual(rendered, f"302 {REDACTION_FAILED} done\ntoken={REDACTED}\n")

    def test_exact_value_in_userinfo_does_not_hide_the_status(self):
        value = "fixture-user:fixture-password"
        rendered = redact_text(f"HTTP 302 https://{value}@example.test/login\n", exact_values=[value])
        self.assertIn("HTTP 302 ", rendered)
        self.assertNotIn("fixture", rendered)


class Arguments(unittest.TestCase):
    RUN = ["sb", "secrets", "run", "--source", "personal"]

    def test_label_arguments_pass_and_credentials_do_not(self):
        for item in ("token:js", "XS_TOKEN=missing", "TEMP_SECRET_FILES_LEFT=0"):
            with self.subTest(item=item):
                self.assertFalse(argv_contains_credentials(["echo", item]))
        for item in ("token:jsx9q", "DB_PASSWORD=missing", "PASSWORD=123", "X_SECRET=1000",
                     f"token:{ASSIGNMENT_TOKEN}"):
            with self.subTest(item=item):
                self.assertTrue(argv_contains_credentials(["echo", item]))

    def test_secret_name_binding_passes_only_as_an_option_of_secrets_run(self):
        binding = "FIXTURE_CF_API_TOKEN=CLOUDFLARE_API_TOKEN"
        child = ["--", "sb", "host", "apply"]
        for program in ("sb", "./sb", "/opt/bin/sb"):
            self.assertFalse(argv_contains_credentials(
                [program, *self.RUN[1:], "--secret", binding, "--secret", "A_KEY=A_KEY", *child]))
        refused = {
            "other tool": ["tool", "--secret", binding],
            "child command": [*self.RUN, "--", "tool", "--secret", binding],
            "lone flag value": [*self.RUN, "--secret", ASSIGNMENT_TOKEN],
            "mixed-case value": [*self.RUN, "--secret", f"A_TOKEN={ASSIGNMENT_TOKEN}"],
            "aws key id": [*self.RUN, "--secret", f"A_KEY={AWS}"],
            "base32 seed": [*self.RUN, "--secret", "A_TOKEN=JBSWY3DPEHPK3PXP"],
            "random groups": [*self.RUN, "--secret", "A_TOKEN=9F8E_7D6C5B_4A39"],
            "child credential": [*self.RUN, "--secret", binding, "--", "env",
                                 f"API_TOKEN={ASSIGNMENT_TOKEN}"],
        }
        for name, argv in refused.items():
            with self.subTest(case=name):
                self.assertTrue(argv_contains_credentials(argv))
                self.assertTrue(argv_credential_classes(argv))

    def test_refusal_names_the_argument_and_line_without_the_value(self):
        script = f"set -e\necho start\nexport API_TOKEN={ASSIGNMENT_TOKEN}\n"
        hint = argv_credential_hint(["bash", "-c", script])
        self.assertIn("rule: assignment in argv[2] line 3", hint)
        self.assertIn("argv[0] is the command", hint)
        self.assertFalse(any(value in hint for value in ALL_FORBIDDEN))
        self.assertNotIn("API_TOKEN", hint)
        self.assertIn("sensitive_flag in argv[1]",
                      argv_credential_hint(["tool", "--token", ASSIGNMENT_TOKEN]))
        self.assertIn("url_unreadable in argv[1]", argv_credential_hint(["grep", "https://[a]/"]))
        many = argv_credential_hint(["env", *[f"T{n}_TOKEN={ASSIGNMENT_TOKEN}" for n in range(9)]])
        self.assertIn("argv[5], 4 more", many)
        self.assertNotIn("argv[6]", many)


class TypedRefusals(unittest.TestCase):
    ARGV = ["env", f"API_TOKEN={ASSIGNMENT_TOKEN}"]

    def test_remote_submission_is_refused_before_any_remote_call(self):
        from sandbox.transports.remote_jobs import RemoteJobArgvRefused, RemoteJobTransport
        unused = mock.Mock(side_effect=AssertionError("remote call"))
        transport = RemoteJobTransport(deploy=unused, ssh_run=unused, remote_lookup=unused,
                                       remote_sb_path=unused)
        submission = SimpleNamespace(target_kind="remote", remote_name="fixture", argv=self.ARGV,
                                     sync_relationship_id=None)
        for call in (lambda: transport.submit(submission), lambda: transport.submit_many([submission])):
            with self.assertRaises(RemoteJobArgvRefused) as raised:
                call()
            payload = raised.exception.to_payload(remote="fixture", operation="exec")
            self.assertEqual(
                (payload["code"], payload["status"], payload["acceptance"], payload["retryable"]),
                ("credential_like_argv", "refused", "not_accepted", False))
            self.assertIn("rule: assignment in argv[1]", payload["error"])
            self.assertNotIn(ASSIGNMENT_TOKEN, json.dumps(payload))

    def test_local_submission_prints_one_json_refusal(self):
        from sandbox.commands.jobs_runtime import _require_safe_local_argv
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            _require_safe_local_argv(self.ARGV, as_json=True)
        self.assertEqual(raised.exception.code, 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "credential_like_argv")
        self.assertIn("argv[1]", payload["error"])
        self.assertNotIn(ASSIGNMENT_TOKEN, output.getvalue())
        self.assertIsNone(_require_safe_local_argv(["echo", "token:js"], as_json=True))

    def test_server_exec_refusal_is_typed(self):
        from sandbox.application.server_cli_exec import ServerCLIExecRefused, _exec_argv, refusal_code
        with self.assertRaises(ServerCLIExecRefused) as raised:
            _exec_argv(self.ARGV)
        self.assertEqual(refusal_code(raised.exception), "host_exec_argv_unsafe")
        self.assertNotIn(ASSIGNMENT_TOKEN, str(raised.exception))


class ComposeConfig(unittest.TestCase):
    def test_range_reader_asks_for_json_safe_redaction(self):
        # Redacting NAME="$VAR" as plain text eats a quote and breaks the JSON.
        from sandbox.remote_network import runtime as range_runtime
        from sandbox.runtimes.compose import ComposeAdapter
        from sandbox.services.process import BoundedProcessRunner
        config = json.dumps({"services": {"db": {
            "entrypoint": 'export POSTGRES_PASSWORD="$$DB_PASSWORD"', "tail": ASSIGNMENT_TOKEN}}})
        runner = BoundedProcessRunner()
        with self.assertRaises(ValueError):
            json.loads(runner._redact(config))

        def run(argv, *, json_output=False, **_kwargs):
            shown = runner._redact_json(config) if json_output else runner._redact(config)
            return ProcessResult(tuple(argv), 0, shown, "")

        adapter = SimpleNamespace(dependencies=SimpleNamespace(process=SimpleNamespace(run=run)))
        with mock.patch.object(range_runtime, "default_runtime",
                               side_effect=lambda compose_config, workspace_of: compose_config):
            read = ComposeAdapter._ranges(adapter, {"root": "/fixture"}, [])
        entrypoint = read("fixture")["services"]["db"]["entrypoint"]
        self.assertEqual(entrypoint, f'export POSTGRES_PASSWORD="{REDACTED}"')


if __name__ == "__main__":
    unittest.main()
