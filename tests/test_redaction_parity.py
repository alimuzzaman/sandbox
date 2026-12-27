from __future__ import annotations

import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

from sandbox.services.redaction import (
    REDACTION_FAILED,
    StreamingRedactor,
    argv_contains_credentials,
    redact_structure,
    redact_text,
    redact_url,
)
from tests.redaction_corpus import (
    ALL_FORBIDDEN,
    ASSIGNMENT_TOKEN,
    BASIC_PASSWORD,
    BASIC_USER,
    STRUCTURE_CASES,
    TEXT_CASES,
    nested_exception,
)


def _contains_fixture(rendered: object, values=ALL_FORBIDDEN) -> bool:
    text = rendered if isinstance(rendered, str) else json.dumps(rendered, sort_keys=True)
    return any(value in text for value in values)


class SharedRedactionTests(unittest.TestCase):
    def test_text_corpus_has_complete_value_absence(self):
        outcomes = {case.name: not _contains_fixture(redact_text(case.value), case.forbidden)
                    for case in TEXT_CASES}
        self.assertTrue(all(outcomes.values()))

    def test_url_preserves_safe_components_only(self):
        rendered = redact_url(
            f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test/path?mode=safe&token={ASSIGNMENT_TOKEN}"
        )
        self.assertFalse(_contains_fixture(rendered))
        self.assertIn("https://", rendered)
        self.assertIn("example.test/path", rendered)
        self.assertIn("mode=safe", rendered)
        self.assertIn("token=%5BREDACTED%5D", rendered)

    def test_url_redacts_exact_sandbox_autologin_query_only(self):
        rendered = redact_url(
            "https://example.test/wp-admin/?sandbox_autologin=fixture-login"
            "&public_sandbox_autologin=prefix-public"
            "&sandbox_autologin_hint=suffix-public&mode=safe"
        )
        self.assertEqual(
            rendered,
            "https://example.test/wp-admin/?sandbox_autologin=%5BREDACTED%5D"
            "&public_sandbox_autologin=prefix-public"
            "&sandbox_autologin_hint=suffix-public&mode=safe",
        )
        self.assertNotIn("fixture-login", rendered)

    def test_structure_and_exception_chains_are_recursive(self):
        outcomes = {
            case.name: not _contains_fixture(redact_structure(case.value), case.forbidden)
            for case in STRUCTURE_CASES
        }
        outcomes["nested_exception"] = not _contains_fixture(redact_structure(nested_exception()))
        self.assertTrue(all(outcomes.values()))

    def test_streaming_redacts_patterns_split_across_chunks(self):
        redactor = StreamingRedactor()
        source = f"token={ASSIGNMENT_TOKEN}\n".encode()
        cut = len(source) // 2
        rendered = redactor.feed(source[:cut]) + redactor.feed(source[cut:]) + redactor.finish()
        self.assertFalse(_contains_fixture(rendered.decode()))

    def test_wordpress_password_prompts_at_every_stream_boundary(self):
        for field, layout in (
                ("admin_password", "inline"), ("user_pass", "interleaved"), ("dbpass", "bare")):
            with self.subTest(field=field, layout=layout):
                source = "init  | " if layout != "bare" else ""
                prompt = f"{source}1/2 [--{field}=<password>] (Prompt text.): "
                separator = {"inline": "", "interleaved": f"\nweb   | ready\n{source}", "bare": "\n"}[layout]
                response = "synthetic-first | with spaces; [synthetic-last]"
                text = f"{prompt}{separator}{response}\n{source}installed\n"
                expected = f"{source}[REDACTED]\n"
                if layout == "interleaved":
                    expected += "web   | ready\n"
                if layout != "inline":
                    expected += f"{source}[REDACTED]\n"
                expected += "[REDACTED]\n" if layout == "bare" else f"{source}installed\n"
                self.assertEqual(redact_text(text), expected)
                raw = text.encode()
                for cut in range(len(raw) + 1):
                    with self.subTest(cut=cut):
                        redactor = StreamingRedactor()
                        shown = redactor.feed(raw[:cut]) + redactor.feed(raw[cut:]) + redactor.finish()
                        self.assertEqual(shown.decode(), expected)

    def test_bare_prompt_survives_interleaved_service_replies(self):
        raw = (b"1/2 [--dbpass=<password>]: \ninit | 1/2 [--user_pass=<password>]: \n"
               b"web | ready\ninit | named-sentinel\nbare-sentinel\ninit | installed\ndone\n")
        for cut in range(len(raw) + 1):
            redactor = StreamingRedactor()
            shown = redactor.feed(raw[:cut]) + redactor.feed(raw[cut:]) + redactor.finish()
            self.assertNotIn(b"sentinel", shown)
            self.assertTrue(shown.endswith(b"init | installed\ndone\n"), cut)

    def test_overlong_wordpress_prompt_response_is_discarded_through_newline(self):
        redactor = StreamingRedactor()
        prompt = b"1/2 [--admin_password=<password>] (Prompt text.): "
        part = b"synthetic-word "
        raw = prompt + part * (redactor.max_pending_bytes // len(part) + 1)
        shown = redactor.feed(raw) + redactor.feed(b" synthetic-tail\ninstalled\n") + redactor.finish()
        self.assertEqual(shown, b"[REDACTION_FAILED]\ninstalled\n")

    def test_streaming_retains_credential_context_at_every_split_through_flush(self):
        cases = {
            "authorization": f"prefix Authorization: Bearer {ASSIGNMENT_TOKEN}\n",
            "spaced_assignment": f"prefix token = {ASSIGNMENT_TOKEN}\n",
        }
        outcomes = {}
        for name, source in cases.items():
            raw = source.encode()
            for cut in range(1, len(raw)):
                redactor = StreamingRedactor()
                rendered = redactor.feed(raw[:cut]) + redactor.feed(raw[cut:]) + redactor.finish()
                outcomes[(name, cut)] = not _contains_fixture(rendered.decode())
        self.assertTrue(all(outcomes.values()))

    def test_streaming_overlong_unclassified_line_fails_closed(self):
        redactor = StreamingRedactor()
        rendered = redactor.feed(b"x" * (redactor.max_pending_bytes + 1)) + redactor.finish()
        self.assertEqual(rendered.decode(), REDACTION_FAILED)

    def test_exact_values_with_whitespace_remain_whole_at_every_chunk_boundary(self):
        values = ('alpha beta', 'alpha\tbeta', 'alpha\nbeta', ' alpha beta ',
                  'alpha βeta')
        for secret in values:
            for suffix in ('', 'Z', '\npublic done\n'):
                source = ('public start\n' + secret + suffix).encode()
                for first in range(len(source) + 1):
                    with self.subTest(secret=secret, suffix=suffix, first=first):
                        redactor = StreamingRedactor([secret])
                        rendered = (redactor.feed(source[:first])
                            + redactor.feed(source[first:]) + redactor.finish())
                        self.assertNotIn(secret.encode(), rendered)
                        self.assertIn(b'public start', rendered)
                        self.assertEqual(redactor.consumed_bytes, len(source))

    def test_overlapping_exact_matches_cannot_be_cut_by_an_earlier_boundary_move(self):
        secrets = ('alpha beta', 'beta gamma')
        source = b'public alpha beta gammaZ'
        for order in (secrets, secrets[::-1]):
            for cut in range(len(source) + 1):
                with self.subTest(order=order, cut=cut):
                    redactor = StreamingRedactor(order)
                    rendered = redactor.feed(source[:cut]) + redactor.feed(source[cut:]) + redactor.finish()
                    for secret in order:
                        self.assertNotIn(secret.encode(), rendered)
                    self.assertIn(b'public ', rendered)

    def test_credential_like_argv_is_detected_without_rewriting(self):
        unsafe = [
            ["tool", "--token", ASSIGNMENT_TOKEN],
            ["tool", f"api_key={ASSIGNMENT_TOKEN}"],
            ["tool", f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test"],
        ]
        self.assertTrue(all(argv_contains_credentials(item) for item in unsafe))
        self.assertFalse(argv_contains_credentials(["tool", "--mode", "safe"]))

    def test_typed_public_assignments_pass_under_secret_like_names(self):
        digest = "ghcr.io/org/canary@sha256:" + "a" * 64
        self.assertFalse(argv_contains_credentials([
            "env", f"SANDBOX_SECRET_CANARY_IMAGE={digest}",
            "SANDBOX_SECRET_CANARY_UID=1000", "SANDBOX_SECRET_CANARY_GID=1000", "true"]))
        for refused in (
                "SANDBOX_SECRET_CANARY_IMAGE=ghcr.io/org/canary:1",
                "DB_SECRET=1000", "API_TOKEN_UID=abc",
                f"X_SECRET={digest}x", f"api_key={ASSIGNMENT_TOKEN}"):
            with self.subTest(refused=refused):
                self.assertTrue(argv_contains_credentials(["env", refused]))

    def test_argv_classification_ignores_safe_url_normalization(self):
        allowed = [
            ["tool", "https://example.test/path#safe-section"],
            ["tool", "https://example.test/path?next=a%2Fb#safe-section"],
        ]
        refused = [
            ["tool", f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test/path"],
            ["tool", f"https://example.test/path?token={ASSIGNMENT_TOKEN}"],
        ]
        self.assertTrue(all(not argv_contains_credentials(item) for item in allowed))
        self.assertTrue(all(argv_contains_credentials(item) for item in refused))

    def test_fail_closed_public_boundaries_do_not_echo_invalid_objects(self):
        self.assertEqual(redact_text(object()), REDACTION_FAILED)
        self.assertEqual(redact_url(object()), REDACTION_FAILED)

    def test_json_embedded_environment_assignment_parses_cleanly(self):
        data = json.dumps({"Config": {"Env": ["WORDPRESS_DB_PASSWORD=secret123", "SAFE_VAR=hello"]}})
        redacted = redact_text(data)
        parsed = json.loads(redacted)
        self.assertEqual(parsed["Config"]["Env"][0], "WORDPRESS_DB_PASSWORD=[REDACTED]")
        self.assertEqual(parsed["Config"]["Env"][1], "SAFE_VAR=hello")

    def test_quoted_assignment_preserves_quotes(self):
        self.assertEqual(
            redact_text('export DB_PASSWORD="mysecret"'),
            'export DB_PASSWORD="[REDACTED]"',
        )
        self.assertEqual(
            redact_text("export DB_PASSWORD='mysecret'"),
            "export DB_PASSWORD='[REDACTED]'",
        )


class SurfaceParityTests(unittest.TestCase):
    def test_names_and_counts_evidence_contains_no_fixture_value(self):
        evidence_path = (
            Path(__file__).parent.parent / "specs/041-safe-secret-inspection/evidence/redaction-parity.json"
        )
        evidence_text = evidence_path.read_text(encoding="utf-8")
        evidence = json.loads(evidence_text)
        self.assertFalse(_contains_fixture(evidence_text))
        self.assertEqual(evidence["aggregate"]["fixture_value_matches"], 0)
        self.assertEqual(evidence["aggregate"]["surface_pattern_failures"], 0)

    def test_named_surface_matrix_has_zero_complete_fixture_values(self):
        surface_results = {}
        corpus_text = "\n".join(str(case.value) for case in TEXT_CASES)

        from sandbox.commands.secrets import _emit
        cli_outputs = []
        for as_json in (False, True):
            output = io.StringIO()
            with redirect_stdout(output):
                _emit({"ok": True, "operation": "run", "result": {
                    "output": corpus_text, "termination": "exited",
                }}, as_json)
            cli_outputs.append(output.getvalue())
        surface_results["cli"] = not _contains_fixture(cli_outputs)

        mcp_root = Path(__file__).parent.parent / "mcp/wp-server"
        sys.path.insert(0, str(mcp_root))
        try:
            from tools import secrets as mcp_secrets
            surface_results["mcp"] = not _contains_fixture(
                mcp_secrets._safe(lambda: {"ok": True, "details": [
                    case.value for case in TEXT_CASES
                ]})
            )
        finally:
            sys.path.remove(str(mcp_root))

        from sandbox.feedback.service import FeedbackService, FeedbackStore
        with tempfile.TemporaryDirectory() as temp:
            feedback = FeedbackService(FeedbackStore(Path(temp) / "feedback"))
            receipt = feedback.submit("synthetic redaction corpus", details=corpus_text)
            stored = "".join(path.read_text() for path in (Path(temp) / "feedback").glob("*.json"))
            surface_results["feedback"] = not _contains_fixture((receipt, stored))

        from sandbox.transports.remote_jobs import _last_json
        remote_job = _last_json(json.dumps({
            "ok": True, "details": [case.value for case in TEXT_CASES],
        }))
        surface_results["remote_job"] = not _contains_fixture(remote_job)

        from sandbox.transports.remote_workspaces import _parse_envelope
        remote_workspace = _parse_envelope(json.dumps({
            "ok": False, "code": "fixture_failed",
            "details": [case.value for case in TEXT_CASES],
        }))
        surface_results["remote_workspace"] = not _contains_fixture(remote_workspace)

        from sandbox.core._remote import redact_ssh_connection
        remote_detail = redact_ssh_connection(corpus_text)
        surface_results["remote_verification"] = not _contains_fixture(remote_detail)

        from sandbox.jobs.models import JobSubmission, OutputQuery, SourceIdentity
        from sandbox.jobs.output import JobOutputStore
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        with tempfile.TemporaryDirectory() as temp:
            repository = JobRepository(Path(temp) / "jobs.sqlite")
            try:
                job, _ = repository.accept(JobSubmission(
                    "test", temp, "fixture", "local", "unit", ("tool", "safe"), 10,
                    SourceIdentity("fixture"),
                ))
                storage = JobStorage(temp, free_disk_reserve=0)
                storage.job_dir(job["job_id"], create=True)
                retained = JobOutputStore(storage, repository, job["job_id"])
                retained.append("stderr", (corpus_text + "\n").encode())
                retained.finish("stderr")
                surface_results["job_output"] = not _contains_fixture(
                    retained.read(OutputQuery())["data"]
                )
            finally:
                repository.close()

        from sandbox.services.process import BoundedProcessRunner
        process_result = BoundedProcessRunner().run(
            [sys.executable, "-c", "import os,sys;sys.stderr.write(os.environ['FIXTURE_OUTPUT'])"],
            env={"FIXTURE_OUTPUT": corpus_text}, timeout=5,
        )
        surface_results["process_stderr"] = not _contains_fixture(process_result.stderr)

        from sandbox.secrets.runner import run_with_secret
        child_outputs = []
        for case in TEXT_CASES:
            child = run_with_secret(
                [sys.executable, "-c", "import os;print(os.environ['FIXTURE_VALUE'])"],
                destination="FIXTURE_VALUE", value=str(case.value), timeout_seconds=5,
            )
            child_outputs.append(child.output)
        surface_results["secret_child"] = not _contains_fixture(child_outputs)

        self.assertEqual(set(surface_results), {
            "cli", "mcp", "feedback", "remote_job", "remote_workspace",
            "remote_verification", "job_output", "process_stderr", "secret_child",
        })
        self.assertTrue(all(surface_results.values()))

    def test_job_output_store_redacts_whitespace_splits_before_durable_write(self):
        from sandbox.jobs.models import JobSubmission, OutputQuery, SourceIdentity
        from sandbox.jobs.output import JobOutputStore
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage

        chunks = []
        for source, cut in (
            (f"Authorization: Bearer {ASSIGNMENT_TOKEN}\n".encode(), 22),
            (f"Authorization: Bearer {ASSIGNMENT_TOKEN}\n".encode(), 23),
            (f"token = {ASSIGNMENT_TOKEN}\n".encode(), 7),
            (f"token = {ASSIGNMENT_TOKEN}\n".encode(), 8),
        ):
            chunks.extend((source[:cut], source[cut:]))
        with tempfile.TemporaryDirectory() as temp:
            repository = JobRepository(Path(temp) / "jobs.sqlite")
            try:
                job, _ = repository.accept(JobSubmission(
                    "test", temp, "fixture", "local", "unit", ("tool", "safe"), 10,
                    SourceIdentity("fixture"),
                ))
                storage = JobStorage(temp, free_disk_reserve=0)
                storage.job_dir(job["job_id"], create=True)
                retained = JobOutputStore(storage, repository, job["job_id"])
                for chunk in chunks:
                    retained.append("stderr", chunk)
                retained.finish("stderr")
                retained.complete()
                rendered = retained.read(OutputQuery())["data"]
                self.assertFalse(_contains_fixture(rendered))
            finally:
                repository.close()


if __name__ == "__main__":
    unittest.main()
