"""Harmless output that once read as a credential (feedback cluster 4).

Each harmless shape is paired with a credential of similar shape that must
still be hidden. All values are synthetic.
"""

from __future__ import annotations

import base64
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
    is_credential_free,
    redact_text,
)
from sandbox.services.process import ProcessResult
from tests.redaction_corpus import (
    ASSIGNMENT_TOKEN, AWS, GOOGLE, HARMLESS_TEXT_CASES, NEAR_MISS_CASES,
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

    def test_a_name_at_the_end_of_the_url_still_hides_its_value(self):
        for text in (f"https://[host]/token = {ASSIGNMENT_TOKEN}", f"https://[host]/?api_key= {ASSIGNMENT_TOKEN}",
                     f"https://[host]/authorization: Bearer {ASSIGNMENT_TOKEN}",
                     f"https://user:{ASSIGNMENT_TOKEN}@[host]/x"):
            with self.subTest(text=text[:24]):
                rendered = redact_text(f"302 {text}\n")
                self.assertTrue(rendered.startswith(f"302 {REDACTION_FAILED}"))
                self.assertNotIn(ASSIGNMENT_TOKEN, rendered)

    def test_a_url_after_a_name_is_hidden_as_one_value(self):
        rendered = redact_text(f"hook_secret=https://[host]/{ASSIGNMENT_TOKEN}&sig={ASSIGNMENT_TOKEN} done\n")
        self.assertEqual(rendered, f"hook_secret={REDACTED} done\n")

    def test_exact_value_in_userinfo_does_not_hide_the_status(self):
        value = "fixture-user:fixture-password"
        rendered = redact_text(f"HTTP 302 https://{value}@example.test/login\n", exact_values=[value])
        self.assertIn("HTTP 302 ", rendered)
        self.assertNotIn("fixture", rendered)


class SendingStaysStrict(unittest.TestCase):
    """What may be sent or stored follows the rules an older runtime applies.

    A job is refused by the remote only after its source was uploaded, so the
    controller must not accept more than a runtime at control protocol 41 does.
    """

    def test_harmless_output_shapes_are_still_refused_in_argv(self):
        refused = (
            ["echo", "token:js"], ["env", "XS_TOKEN=missing"], ["env", "TEMP_SECRET_FILES_LEFT=0"],
            ["git", "switch", "task-fix-the-disk-usage-page"],
            ["sb", "secrets", "run", "--source", "personal", "--secret",
             "FIXTURE_CF_API_TOKEN=CLOUDFLARE_API_TOKEN", "--", "sb", "host", "apply"],
            ["echo", base64.b64encode(random.Random(5).randbytes(90)).decode() + AWS],
        )
        for argv in refused:
            with self.subTest(argv=argv[:2]):
                self.assertTrue(argv_contains_credentials(argv))
                self.assertTrue(argv_credential_classes(argv))
        self.assertFalse(argv_contains_credentials(
            ["sb", "secrets", "run", "--key", "FIXTURE_CF_API_TOKEN",
             "--destination", "CLOUDFLARE_API_TOKEN", "--", "sb", "host", "apply"]))

    def test_identifiers_and_fragments_use_the_strict_rules(self):
        from sandbox.delivery.models import DeliveryError, request_identifier
        from sandbox.hosting.recovery.models import validate_source_artifact
        from sandbox.server_config.models import _creation_request_text
        from sandbox.server_config.policy import validate_fragment_bytes, validate_fragment_name
        slug = "task-fix-the-disk-usage-page"
        for value in ("token:200", slug, f"x_token: {ASSIGNMENT_TOKEN}", "https://[host]/"):
            with self.subTest(value=value[:12]):
                self.assertFalse(is_credential_free(value))
        self.assertTrue(is_credential_free("release-20261229"))
        for value in ("token:200", slug):
            with self.subTest(identifier=value), self.assertRaises(DeliveryError):
                request_identifier(value)
            with self.subTest(creation=value), self.assertRaises(ValueError):
                _creation_request_text(value)
        with self.assertRaisesRegex(ValueError, "fragment_secret_like_input"):
            validate_fragment_name(slug)
        with self.assertRaisesRegex(ValueError, "fragment_secret_like_input"):
            validate_fragment_bytes(b"# x_token: 200\n")
        artifact = {"schema_version": 1, "kind": "git_subtree", "revision": "a" * 40, "root_relative": "web"}
        self.assertTrue(validate_source_artifact(artifact, "b" * 40))
        with self.assertRaisesRegex(ValueError, "source_artifact_invalid"):
            validate_source_artifact({**artifact, "root_relative": slug}, "b" * 40)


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
