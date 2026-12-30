"""Harmless log text that once read as a credential (feedback cluster 4).

Only a log on its way to the reader shows these shapes. Each is paired with a
credential of similar shape that must still be hidden. All values are synthetic.
"""

from __future__ import annotations

import base64
import json
import random
import re
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.services.redaction import (
    REDACTED,
    REDACTION_FAILED,
    StreamingRedactor,
    argv_contains_credentials,
    argv_credential_classes,
    is_credential_free,
    redact_structure,
    redact_text,
    redact_url,
)
from sandbox.services.process import ProcessResult
from tests.redaction_corpus import (
    ASSIGNMENT_TOKEN, AWS, GOOGLE, HARMLESS_TEXT_CASES, NEAR_MISS_CASES,
)

GOOGLE_REFRESH = "1//0" + "Fixture9" * 5
REPO = Path(__file__).resolve().parents[1]


def _shown(text: str, **kwargs) -> str:
    return redact_text(text, shown_log=True, **kwargs)


def _stream(source: bytes, *cuts: int, secrets=()) -> bytes:
    redactor = StreamingRedactor(secrets)
    edges = (0, *cuts, len(source))
    return b"".join(redactor.feed(source[a:b]) for a, b in zip(edges, edges[1:])) + redactor.finish()


class HarmlessTextPasses(unittest.TestCase):
    def test_harmless_text_is_unchanged_at_every_split(self):
        for name, text in HARMLESS_TEXT_CASES:
            with self.subTest(case=name):
                self.assertEqual(_shown(text), text)
                raw = (text + "\n").encode()
                for cut in range(len(raw) + 1):
                    self.assertEqual(_stream(raw, cut), raw, cut)
                self.assertEqual(_stream(raw, *range(1, len(raw))), raw)

    def test_similar_credentials_stay_hidden_at_every_split(self):
        for case in NEAR_MISS_CASES:
            with self.subTest(case=case.name):
                raw = (case.value + "\n").encode()
                rendered = [_shown(case.value).encode(), _stream(raw, *range(1, len(raw)))]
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
            self.assertEqual(_shown(text), text, index)

    def test_key_prefix_inside_a_base64_run_is_data_and_next_to_a_separator_is_a_key(self):
        run = base64.b64encode(random.Random(5).randbytes(90)).decode()
        self.assertGreater(len(run), 64)
        for key in (AWS, GOOGLE, GOOGLE_REFRESH):
            with self.subTest(prefix=key[:4]):
                self.assertEqual(_shown(run + key), run + key)
                for before in ("", "=", '"', ":", "\\n", "%3D", "key_", "-", "/", "x", "a/b/",
                               "Ab1" * 13, run + "/", run + "=", run + " ", run + "\n", run + "\\n",
                               "a" * 80, "Ab1/" * 40):
                    self.assertNotIn(key, _shown(before + key), before[-5:])
                    raw = (before + key + "\n").encode()
                    self.assertNotIn(key.encode(), _stream(raw, len(before) + 2))
        self.assertNotIn(AWS.lower(), _shown("id " + AWS.lower()))

    def test_private_key_status_and_non_base64_key_suffix_stay_redacted(self):
        """The accepted exemptions stop at key names, and at characters base64 does not have."""
        run = base64.b64encode(random.Random(5).randbytes(90)).decode()
        for name in ("private_key", "deploy-private-key", "PRIVATEKEY", "aws_access_key_id", "access-key"):
            for value in ("123", "ab", "missing", "set"):
                with self.subTest(name=name, value=value):
                    text = f"{name}: {value}"
                    self.assertNotIn(value, _shown(text)[len(name):])
                    self.assertNotIn(value.encode(), _stream((text + "\n").encode(), len(name) + 3)[len(name):])
        for key in ("AIza" + "D" * 20 + "-" + "D" * 14, "AIza" + "D" * 34 + "_x", "1//0" + "Fixture9" * 5 + "_tail",
                    "1//0" + "Fixture9" * 5 + ".tail"):
            for before in (run, run * 4):
                with self.subTest(key=key[:4], length=len(before)):
                    self.assertNotIn(key, _shown(before + key))
                    raw = (before + key + "\n").encode()
                    for cut in range(len(before), len(raw) + 1):
                        self.assertNotIn(key.encode(), _stream(raw, cut))


    def test_google_key_suffix_is_found_at_any_distance(self):
        """The search for a character that base64 lacks is limited, so a longer run is a key itself."""
        run = base64.b64encode(random.Random(5).randbytes(90)).decode()
        for prefix in ("AIza", "1//"):
            for length in (255, 256, 257, 5000):
                key = prefix + "Q" * length + "_tail"
                for before in (run, run * 4, "aA1+" * 20):
                    with self.subTest(prefix=prefix, length=length, before=len(before)):
                        for text in (_shown(before + key), _shown(before + key[:-5] + "Q" * 5)):
                            self.assertNotIn("Q" * 40, text)
                        raw = (before + key + "\n").encode()
                        suffix = len(before) + len(key) - 5
                        for cut in (len(before), len(before) + 2, len(before) + 200, suffix - 1, suffix, suffix + 1):
                            self.assertNotIn(b"Q" * 40, _stream(raw, cut))


class UnreadableUrl(unittest.TestCase):
    def test_the_rest_of_the_line_is_dropped_and_other_lines_stay(self):
        text = f"start\n302 https://[host]/login done\ntoken={ASSIGNMENT_TOKEN}\nend\n"
        expected = f"start\n302 {REDACTION_FAILED}\ntoken={REDACTED}\nend\n"
        self.assertEqual(_shown(text), expected)
        for cut in range(len(text) + 1):
            self.assertEqual(_stream(text.encode(), cut).decode(), expected, cut)
        # A value that starts after the hidden line does not hide the text after it.
        self.assertEqual(_shown(f"https://[host]/ token=Bearer\n{ASSIGNMENT_TOKEN} readable\n"),
                         f"{REDACTION_FAILED}\n readable\n")

    def test_hidden_url_overflow_preserves_second_open_pem(self):
        """A complete key before it must not hide that another one is still open."""
        begin, end = "-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"
        body, filler = "fixtureKeyBody42" * 4, "z" * 70 * 1024
        for name, head in {
            "one open key": f"https://[host]/x {begin} ",
            "a complete key first": f"https://[host]/x {begin} aa {end} {begin} ",
            "two complete keys first": f"https://[host]/x {begin} aa {end} {begin} bb {end} {begin} ",
            "no url": f"{begin} aa {end} {begin} ",
        }.items():
            with self.subTest(case=name):
                parts = [f"before\n{head}{filler}", "\n", f"{body}\n", f"{end}\nafter\n"]
                stream = StreamingRedactor()
                shown = b"".join(stream.feed(part.encode()) for part in parts) + stream.feed(b"", final=True)
                self.assertNotIn("fixtureKeyBody42", shown.decode())
                self.assertNotIn("fixtureKeyBody42", _shown("".join(parts)))
                self.assertTrue(shown.startswith(b"before\n") and shown.endswith(b"\nafter\n"), shown[-200:])

    def test_invalid_url_with_escaped_quotes_hides_value_at_every_split(self):
        value = "fixture-opaque-42"
        long_run = "a," * 40_000
        cases = {
            "escaped quote": '{"url":"https://[host]/?token=\\"%s\\""}' % value,
            "plain quote": f'https://[host]/?token="{value}"',
            "single quote": f"https://[host]/?token='{value}'",
            "space and quote": f'https://[host]/ \\"{value}\\" more',
            "bad port": '{"url":"https://host:port/?token=\\"%s\\""}' % value,
            "name before": f'hook_secret=https://[host]/"{value}"',
            "quoted name before": f'hook_secret="https://[host]/x {value}" {value}',
            "colour code": f'https://[host]/\x1b[0m token "{value}"',
            "key around it": f"-----BEGIN PRIVATE KEY----- https://[host]/ -----END PRIVATE KEY----- {value}",
            "value on the next line": f"https://[host]/ token =\n{value}",
            "scheme before the line break": f"https://[host]/ token=Bearer\n{value}",
            "bearer before the line break": f"https://[host]/ Bearer\n{value}",
        }
        for name, line in cases.items():
            with self.subTest(case=name):
                text = f"before\n{line}\nafter\n"
                expected = _shown(text)
                self.assertNotIn(value, expected)
                self.assertTrue(expected.startswith("before\n") and expected.endswith("\nafter\n"), expected)
                raw = text.encode()
                for cut in range(len(raw) + 1):
                    self.assertEqual(_stream(raw, cut).decode(), expected, cut)
                self.assertEqual(_stream(raw, *range(1, len(raw))).decode(), expected)
        # Past the withheld limit the rest of the line is still hidden, and so is a
        # value on the next line whose name ended the hidden one.
        for name, line in {
            "delimiters": f'https://[host]/{long_run}?token=\\"{value}\\" {value}',
            "no delimiter": f'https://[host]/{"a" * 80_000}\\"{value}\\" {value}',
            "words": f'https://[host]/ {"word " * 20_000}{value}',
            "host never ends": f'https://{"a" * 80_000}[host]/ {value}',
            "name at the end": f"https://[host]/{long_run} token =\n{value}",
            "long gap": f"https://[host]/ token{' ' * 80_000}= Bearer{' ' * 80_000}\n{value}",
            "long name": f"https://[host]/ token{'-a' * 40_000}=\n{value}",
            "open key": f"https://[host]/ -----BEGIN PRIVATE KEY-----{long_run}\n{value}\n-----END PRIVATE KEY-----",
        }.items():
            raw = f"before\n{line}\nafter\n".encode()
            for step in (4_096, 70_000, len(raw)):
                with self.subTest(overflow=name, step=step):
                    shown = _stream(raw, *range(step, len(raw), step)).decode()
                    self.assertNotIn(value, shown)
                    self.assertIn(REDACTION_FAILED, shown)
                    self.assertTrue(shown.startswith("before\n") and shown.endswith("\nafter\n"), shown[-80:])

    def test_a_url_made_unreadable_by_an_exact_value_is_held_the_same_way(self):
        secret = "fixture host"
        text = f"GET https://{secret}]/ rest token \"tail\"\nnext\n"
        expected = _shown(text, exact_values=[secret])
        self.assertNotIn("tail", expected)
        for cut in range(len(text) + 1):
            self.assertEqual(_stream(text.encode(), cut, secrets=[secret]).decode(), expected, cut)

    def test_a_name_at_the_end_of_the_url_still_hides_its_value(self):
        for text in (f"https://[host]/token = {ASSIGNMENT_TOKEN}", f"https://[host]/?api_key= {ASSIGNMENT_TOKEN}",
                     f"https://[host]/authorization: Bearer {ASSIGNMENT_TOKEN}",
                     f"https://user:{ASSIGNMENT_TOKEN}@[host]/x"):
            with self.subTest(text=text[:24]):
                rendered = _shown(f"302 {text}\n")
                self.assertTrue(rendered.startswith(f"302 {REDACTION_FAILED}"))
                self.assertNotIn(ASSIGNMENT_TOKEN, rendered)

    def test_a_url_after_a_name_is_hidden_as_one_value(self):
        rendered = _shown(f"hook_secret=https://[host]/{ASSIGNMENT_TOKEN}&sig={ASSIGNMENT_TOKEN} done\n")
        self.assertEqual(rendered, f"hook_secret={REDACTED}{REDACTION_FAILED}\n")

    def test_exact_value_in_userinfo_does_not_hide_the_status(self):
        value = "fixture-user:fixture-password"
        rendered = _shown(f"HTTP 302 https://{value}@example.test/login\n", exact_values=[value])
        self.assertIn("HTTP 302 ", rendered)
        self.assertNotIn("fixture", rendered)


# What a log shows and everything else hides: (text, the part that is hidden).
SHOWN_ONLY = (
    ("token=7", "7"), ("renderer /capacity with token: 200", "200"), ("API_KEY = present", "present"),
    ("switched to task-fix-the-disk-usage-page", "sk-fix-the-disk-usage-page"),
    ("TEMP_SECRET_FILES_LEFT=0", "0"),
)


class HiddenOutsideLogs(unittest.TestCase):
    """A caller that says nothing gets every rule (Sol, rounds 5 and 6)."""

    # Each place that shows the text of a log. Add one only for such a place.
    SITES = {
        "sandbox/commands/hosting.py": 1,        # host logs
        "sandbox/commands/run.py": 1,            # the digests in the report of `sb run`
        "sandbox/hosting/host_wait.py": 1,       # the end of a failed job's log
        "sandbox/jobs/digest.py": 2,             # what a failed job's log says
        "sandbox/jobs/panel_runs.py": 2,         # the output view of the panel
        "sandbox/services/redaction.py": 1,      # StreamingRedactor
        "sandbox/transports/remote_jobs.py": 1,  # the log text in a remote answer
    }

    def test_only_log_readers_show_harmless_shapes(self):
        found = {}
        for path in sorted((REPO / "sandbox").rglob("*.py")):
            count = len(re.findall(r"shown_log=(?!shown_log\b)", path.read_text(encoding="utf-8")))
            if count:
                found[path.relative_to(REPO).as_posix()] = count
        self.assertEqual(found, self.SITES)

    def test_text_structures_and_urls_hide_them_by_default(self):
        for text, part in SHOWN_ONLY:
            with self.subTest(text=text):
                self.assertEqual(_shown(text), text)
                hidden = redact_text(text)
                self.assertEqual(hidden, text.replace(part, REDACTED))
                try:
                    raise RuntimeError("outer") from ValueError(text)
                except RuntimeError as exc:
                    error = exc
                self.assertEqual(redact_structure({"a": [text, (text,)], text: text.encode(), "e": error}), {
                    "a": [hidden, (hidden,)], hidden: hidden,
                    "e": {"type": "RuntimeError", "message": "outer",
                          "cause": {"type": "ValueError", "message": hidden}}})
                self.assertEqual(redact_structure({"a": [text]}, shown_log=True), {"a": [text]})
        self.assertNotIn("200", redact_url("https://example.test/?note=token%3A200"))
        for case in NEAR_MISS_CASES:
            with self.subTest(case=case.name):
                self.assertFalse(any(value in redact_text(case.value) for value in case.forbidden))

    def test_a_delivery_reason_is_stored_without_them(self):
        from sandbox.delivery.repository import DeliveryRepository
        from sandbox.delivery.models import request_scope
        from tests.test_delivery_models import make_operation, make_terminal
        with tempfile.TemporaryDirectory() as home:
            repository = DeliveryRepository(Path(home))
            operation = make_operation("stored-reason")
            repository.reserve_request(request_scope(operation["target"]), operation["request_id"],
                                       operation["operation_id"], operation["intent_digest"], operation=operation)
            terminal = make_terminal(operation, succeeded=False)
            terminal["reason"] = {"code": terminal["reason"]["code"], "message": "refused: token=7"}
            repository.write_operation(terminal)
            with closing(sqlite3.connect(Path(home) / "runtime/delivery/outcomes.sqlite3")) as database:
                stored = [row[0] for row in database.execute("SELECT document FROM operations")]
        self.assertEqual(len(stored), 1)
        self.assertIn(f"refused: token={REDACTED}", str(stored[0]))
        self.assertNotIn("token=7", str(stored[0]))


class LogReadersShowThem(unittest.TestCase):
    TEXT = "\n".join([*(text for text, _part in SHOWN_ONLY), "done"]) + "\n"
    SECRET = f"token={ASSIGNMENT_TOKEN}"

    def test_remote_job_output_and_digest(self):
        from sandbox.transports.remote_jobs import RemoteJobTransport
        transport = RemoteJobTransport(deploy=None, ssh_run=None, remote_lookup=lambda _name: {"provisioned": True})
        run = base64.b64encode(random.Random(5).randbytes(90)).decode() + AWS
        with mock.patch.object(transport, "_read") as read:
            for data in (self.TEXT, run):
                page = {"ok": True, "job_id": "b" * 32, "stream": "combined", "data": data, "note": "token=7"}
                read.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(page), stderr="")
                self.assertEqual(transport.read_output("r", "b" * 32), {**page, "note": f"token={REDACTED}"})
            state = {"ok": True, "job_id": "b" * 32, "log_digest": self.TEXT + self.SECRET, "reason": "token=7"}
            read.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(state), stderr="")
            self.assertEqual(transport.control("r", ["job-status", "b" * 32]), {
                **state, "log_digest": f"{self.TEXT}token={REDACTED}", "reason": f"token={REDACTED}"})
            page["data"] = self.TEXT + self.SECRET
            read.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(page), stderr="")
            self.assertEqual(transport.read_output("r", "b" * 32)["data"], f"{self.TEXT}token={REDACTED}")
            # A field with a credential name is hidden even where the log text would be.
            page["data"] = {"password": "7"}
            read.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(page), stderr="")
            self.assertEqual(transport.read_output("r", "b" * 32)["data"], {"password": REDACTED})

    def test_the_end_of_a_failed_jobs_log(self):
        from sandbox.hosting.host_wait import _log_tail
        page = {"data": base64.b64encode((self.TEXT + self.SECRET).encode()).decode(), "has_more": False}
        owner = SimpleNamespace(read_output=lambda *_args, **_kwargs: page)
        self.assertEqual(_log_tail(owner, "r", "b" * 32, size=4_096, deadline=time.monotonic() + 60),
                         f"{self.TEXT}token={REDACTED}")

    def test_the_panel_output_view(self):
        from sandbox.jobs.panel_runs import _output_view
        line = json.dumps({"message": "on task-fix-the-disk-usage-page", "password": "200"})
        view = _output_view(f"{self.TEXT}{line}\n{self.SECRET}\n", available=True, truncated=False)
        shown = json.dumps({"message": "on task-fix-the-disk-usage-page", "password": REDACTED})
        self.assertEqual(view["text"], f"{self.TEXT}{shown}\ntoken={REDACTED}\n")

    def test_host_logs(self):
        from sandbox.commands import hosting
        validated = {"project": "fixture", "environment": "dev", "compose": {"service": "web"}}
        answers = iter(["web\n", "".join(f"web | {line}\n" for line in (*self.TEXT.splitlines(), self.SECRET))])
        with mock.patch.object(hosting.remote, "resolve_sandbox_home", return_value="/srv/fixture"), \
                mock.patch.object(hosting, "_compose_prefix", return_value="docker compose"), \
                mock.patch.object(hosting, "_remote_checked", side_effect=lambda *_a, **_k: next(answers)):
            shown = hosting._read_host_logs(validated, {}, lines=50)
        self.assertEqual(shown, "".join(
            f"web | {line}\n" for line in (*self.TEXT.splitlines(), f"token={REDACTED}")))

    def test_the_report_of_a_quick_run(self):
        from sandbox.commands import run
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "check.log").write_text(f"{self.TEXT}{self.SECRET}\n")
            made = Path(folder) / "files" / "token=8"
            made.parent.mkdir()
            made.touch()
            state = {"id": "id, token=8", "status": "ended", "result": "finished", "steps": [
                {"name": "check", "image": "x", "status": "done", "exit_code": 1, "seconds": 1,
                 "note": "step note, token=8"}],
                "notes": ["run note, token=8"], "hints": ["hint, token=8"]}
            for as_json in (False, True):
                with self.subTest(json=as_json), redirect_stdout(StringIO()) as printed:
                    run.finish(SimpleNamespace(json=as_json), "box", state, Path(folder))
                shown = printed.getvalue()
                self.assertIn("renderer /capacity with token: 200", shown)
                self.assertIn(f"token={REDACTED}", shown)
                self.assertNotIn(ASSIGNMENT_TOKEN, shown)
                # Only the digest is a log (Sol, round 7).
                self.assertNotIn("token=8", shown)
                for note in ("step", "run"):
                    self.assertIn(f"{note} note, token={REDACTED}", shown)
                self.assertIn(f"hint, token={REDACTED}", shown)
                self.assertIn(f"id, token={REDACTED}", shown)  # Sol, round 8: the remote sends it back.
                if as_json:
                    report = json.loads(shown)
                    self.assertEqual(report["files"], [str(made).replace("token=8", f"token={REDACTED}")])
                    self.assertIn("token: 200", report["steps"][0]["digest"])
                else:
                    self.assertIn(f"files: {folder}/files/ (1)", shown)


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


    def test_strict_url_query_and_pin_decisions_match_base(self):
        from sandbox.remote_runtime import pins
        from sandbox.resources.network_capacity import _normalize_range
        from sandbox.server_config.policy import validate_fragment_bytes
        for query in ("note=token%3A200", "note=x_token%3Dmissing", "note=API_KEY%3A+js",
                      "note=token%0A%3D%3D%3D%3D%3D", "a=1&note=task-fix-the-disk-usage-page",
                      "note=" + base64.b64encode(random.Random(5).randbytes(90)).decode().replace("+", "%2B") + AWS):
            url = f"https://example.test/?{query}"
            with self.subTest(query=query[:24]):
                self.assertFalse(is_credential_free(url))
                with self.assertRaisesRegex(ValueError, "fragment_secret_like_input"):
                    validate_fragment_bytes(f"# {url}\n".encode())
        self.assertTrue(is_credential_free("https://example.test/?note=plain"))

        store = pins.PinStore({"name": "fixture"}, mock.Mock(side_effect=AssertionError("SSH was used")))
        with mock.patch.object(store, "_call", return_value={"ok": True}) as call:
            for checkout in ("/srv/fixture/token:200", "/srv/task-fix-the-disk-usage-page"):
                pin = pins.new_pin("a" * 24, "sb job-start", checkout=checkout)
                with self.subTest(checkout=checkout), self.assertRaises(pins.PinError) as raised:
                    store.register(pin)
                self.assertEqual(raised.exception.code, pins.PIN_UNVERIFIABLE)
            call.assert_not_called()
            try:
                store.register(pins.new_pin("a" * 24, "sb job-start", checkout="/srv/fixture/plain"))
            except pins.PinError:
                pass  # The fixture answer holds no pin; only the send matters here.
            call.assert_called_once()

        def table(owner):
            return _normalize_range({"range": {"capacity": 2, "allocated": 1, "usable": 1}, "table": [
                {"owner_id": owner, "workspace_id": "ws-fixture", "owner_kind": "workspace",
                 "age_seconds": 1}]})["table"]
        self.assertEqual(len(table("fixture-owner")), 1)
        self.assertEqual(table("task-fix-the-disk-usage-page"), [])


class LongBannerLines(unittest.TestCase):
    def test_many_banner_candidates_take_linear_time(self):
        cases = {
            "one line": "token\n" + "=== a " * 40_000 + "x\n",
            "one line of rulers": "token\n" + "===END " + "=== " * 60_000 + "x\n",
            "one ruler": "token\n" + "=" * 240_000 + "x\n",
            "many names": "token\n=== a === b\n" * 16_000,
        }
        for name, text in cases.items():
            for render in (redact_text, _shown, lambda item: _stream(
                    item.encode(), *range(4_096, len(item), 4_096))):
                with self.subTest(case=name):
                    # CPU time, best of three: a busy host does not count. Quadratic
                    # work on 240 KB takes minutes; the slowest case needs under 1 s.
                    seconds = 99.0
                    for _attempt in range(3):
                        started = time.thread_time()
                        render(text)
                        seconds = min(seconds, time.thread_time() - started)
                        if seconds < 5.0:
                            break
                    self.assertLess(seconds, 5.0)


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
