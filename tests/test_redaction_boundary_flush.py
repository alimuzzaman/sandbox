"""StreamingRedactor boundary flushing and argv credential rule-class hints.

Fixtures are synthetic. Assertions report case names, never fixture values.
"""

from __future__ import annotations

import base64
import json
import random
import time
import unittest
from unittest import mock

from sandbox.services import redaction
from sandbox.services.redaction import (
    REDACTION_FAILED,
    StreamingRedactor,
    argv_contains_credentials,
    argv_credential_classes,
    argv_credential_hint,
    redact_text,
    require_safe_argv,
)


MAX = StreamingRedactor.max_pending_bytes
BEARER_TOKEN = "bearer-" + "H" * 24
PASSWORD = "assignment-" + "G" * 24
BASIC_USER = "fixture-user"
BASIC_PASSWORD = "fixture-password"
AWS = "AKIA" + "C" * 16
GITHUB = "ghp_" + "a" * 30
STRIPE = "sk_test_" + "E" * 20
PEM_BODY = ("MIIEowIBAAKCAQEAsyntheticbodyline", "Zm9vYmFyc3ludGhldGljYm9keWxpbmUy")
PEM = ("-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(PEM_BODY)
       + "\n-----END RSA PRIVATE KEY-----")

# Each case: (name, credential text, forbidden substrings).
CREDENTIALS = (
    ("bearer", f"Authorization: Bearer {BEARER_TOKEN}", (BEARER_TOKEN,)),
    ("password_assignment", f"PASSWORD={PASSWORD}", (PASSWORD,)),
    ("quoted_assignment", f'api_key="{PASSWORD},{PASSWORD}"', (PASSWORD,)),
    ("url_userinfo", f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test/a,b",
     (BASIC_USER, BASIC_PASSWORD)),
    ("aws", AWS, (AWS,)),
    ("github", GITHUB, (GITHUB,)),
    ("stripe", STRIPE, (STRIPE,)),
    ("pem", PEM, (*PEM_BODY, "PRIVATE KEY")),
)


def _json_filler(size: int) -> str:
    """Whitespace-free minified JSON-like text of at least ``size`` bytes."""
    item = '{"name":"suite/case","status":"passed","duration":12},'
    return (item * (size // len(item) + 1))[:size]


def _stream(source: bytes, cuts, *, secrets=()) -> bytes:
    redactor = StreamingRedactor(secrets)
    rendered = b""
    previous = 0
    for cut in (*cuts, len(source)):
        rendered += redactor.feed(source[previous:cut])
        previous = cut
    rendered += redactor.finish()
    return rendered


def _chunked(source: bytes, size: int, *, secrets=()) -> bytes:
    return _stream(source, range(size, len(source), size), secrets=secrets)


def _leaks(rendered: bytes, forbidden) -> bool:
    return any(value.encode() in rendered for value in forbidden)


class CredentialsAcrossFlushBoundaries(unittest.TestCase):
    def _sources(self, name, credential):
        # The credential straddles the overflow point of a single long line,
        # sits inside minified JSON, and sits in plain text after a long line.
        separator = "," if name != "url_userinfo" else ' '
        straddle = (_json_filler(MAX - len(credential) // 2) + separator
                    + credential + separator + _json_filler(MAX))
        embedded = json.dumps({"log": _json_filler(MAX + 10), "value": credential,
                               "tail": _json_filler(MAX + 10)}, separators=(",", ":"))
        plain = _json_filler(MAX + 100) + "\nline " + credential + "\nend\n"
        return {"straddle": straddle, "embedded": embedded, "plain": plain}

    def test_arbitrary_chunk_sizes_never_leak(self):
        sizes = (2_053, MAX - 1, MAX + 1, 100_003)
        outcomes = {}
        for name, credential, forbidden in CREDENTIALS:
            for shape, text in self._sources(name, credential).items():
                if (name, shape) == ("quoted_assignment", "embedded"):
                    # JSON escapes the quotes, and redact_text itself does not
                    # read ``\"`` as a quote; streaming parity for this shape
                    # is covered by the one-shot equality test.
                    continue
                source = text.encode()
                for size in sizes:
                    rendered = _chunked(source, size)
                    outcomes[(name, shape, size)] = (
                        not _leaks(rendered, forbidden)
                        and REDACTION_FAILED.encode() not in rendered)
        failed = sorted(key for key, ok in outcomes.items() if not ok)
        self.assertEqual(failed, [])

    def test_every_two_piece_split_through_the_credential_never_leaks(self):
        # Long enough on both sides to force a delimiter flush past the
        # lookback, short enough to try every cut through the credential.
        filler = _json_filler(3 * StreamingRedactor.flush_lookback_bytes)
        outcomes = {}
        for name, credential, forbidden in CREDENTIALS:
            separator = "," if name != "url_userinfo" else " "
            source = (filler + separator + credential + separator + filler).encode()
            start = source.index(credential.encode())
            end = start + len(credential.encode())
            for cut in range(start - 2, end + 3):
                rendered = _stream(source, (cut,))
                outcomes[(name, cut - start)] = not _leaks(rendered, forbidden)
        failed = sorted(key for key, ok in outcomes.items() if not ok)
        self.assertEqual(failed, [])

    def test_splits_at_the_65536_byte_edge_never_leak(self):
        outcomes = {}
        for name, credential, forbidden in CREDENTIALS:
            encoded = credential.encode()
            for offset in sorted({-len(encoded) - 1, -len(encoded), -len(encoded) // 2,
                                  -1, 0, 1}):
                prefix = _json_filler(MAX + offset) + ","
                source = (prefix + credential + "," + _json_filler(MAX)).encode()
                for cuts in ((MAX,), (MAX - 1, MAX, MAX + 1)):
                    rendered = _stream(source, cuts)
                    outcomes[(name, offset, cuts)] = not _leaks(rendered, forbidden)
        failed = sorted(key for key, ok in outcomes.items() if not ok)
        self.assertEqual(failed, [])

    def test_streamed_output_matches_one_shot_redaction(self):
        for name, credential, _forbidden in CREDENTIALS:
            for shape, text in self._sources(name, credential).items():
                with self.subTest(case=name, shape=shape):
                    source = text.encode()
                    self.assertEqual(_chunked(source, 7_919).decode(), redact_text(text))

    def test_header_value_is_not_cut_from_its_name_when_text_follows(self):
        # The value and the text after it arrive together, so no pending
        # context remains at the end of the chunk; the cut after ``Bearer ``
        # must still be refused because the header match crosses it.
        for tail in (',"next":"x"', '}', ',more'):
            with self.subTest(tail=tail):
                source = f'"h":"Authorization: Bearer {BEARER_TOKEN}{tail}'.encode()
                rendered = _stream(source, ())
                self.assertNotIn(BEARER_TOKEN.encode(), rendered)
                redactor = StreamingRedactor()
                first = redactor.feed(source)
                self.assertNotIn(BEARER_TOKEN.encode(), first + redactor.feed(b"\n"))

    def test_multibyte_characters_are_never_split(self):
        source = ("caf\u00e9\u00a0" + "\u00e0," * 40_000 + "\n").encode()
        self.assertEqual(_chunked(source, 4_097), source)

    def test_exact_secret_is_never_cut_by_a_delimiter_flush(self):
        secret = "exact,secret{value}"
        source = (_json_filler(MAX + 3) + "," + secret + "," + _json_filler(MAX)).encode()
        start = source.index(secret.encode())
        for cut in (*range(start - 1, start + len(secret) + 2), MAX, MAX + 1):
            with self.subTest(cut=cut):
                rendered = _stream(source, (cut,), secrets=[secret])
                self.assertNotIn(b"exact,secret", rendered)
                self.assertNotIn(b"secret{value}", rendered)

    def test_multiline_pem_block_is_withheld_until_its_end_line(self):
        source = ("log start\n" + PEM + "\nlog end\n").encode()
        for size in range(1, 24):
            with self.subTest(size=size):
                rendered = _chunked(source, size)
                self.assertFalse(_leaks(rendered, (*PEM_BODY, "PRIVATE KEY")))
                self.assertIn(b"log start", rendered)
                self.assertIn(b"log end", rendered)

    def test_unterminated_pem_block_is_redacted_to_the_end(self):
        source = ("log\n" + PEM.split("-----END")[0]).encode()
        for size in (1, 5, 64, len(source)):
            with self.subTest(size=size):
                rendered = _chunked(source, size)
                self.assertFalse(_leaks(rendered, PEM_BODY))


class ControlBytesCannotHideAPendingCredential(unittest.TestCase):
    """``redact_text`` strips control bytes first; pending checks must too."""

    def test_obfuscated_pem_header_split_before_private_key_never_leaks(self):
        for control in ("\x00", "\x7f", "\x1b", "\x08\x01"):
            pem = PEM.replace("BEGIN", "BE" + control + "GIN", 1)
            source = ("log start\n" + pem + "\nlog end\n").encode()
            header = source.index(b"PRIVATE KEY")
            for cut in range(len(b"log start\n"), header + 2):
                with self.subTest(control=repr(control), cut=cut):
                    rendered = _stream(source, (cut,))
                    self.assertFalse(_leaks(rendered, PEM_BODY))
                    self.assertEqual(rendered.decode(), redact_text(source.decode()))
            for size in (1, 3, 7, 13):
                with self.subTest(control=repr(control), size=size):
                    self.assertFalse(_leaks(_chunked(source, size), PEM_BODY))

    def test_obfuscated_overlong_pem_block_discards_to_its_end_line(self):
        source = ("-----BEGIN PRI\x00VATE KEY-----\n" + (PEM_BODY[0] + "\n") * 3000
                  + "-----END PRIVATE KEY-----\nvisible after\n").encode()
        for size in (4_096, 65_537):
            with self.subTest(size=size):
                rendered = _chunked(source, size)
                self.assertFalse(_leaks(rendered, PEM_BODY))
                self.assertEqual(rendered, REDACTION_FAILED.encode() + b"\nvisible after\n")

    def test_obfuscated_assignment_name_split_before_its_value_never_leaks(self):
        for control in ("\x00", "\x7f"):
            source = f"log\npass{control}word = {PASSWORD}\nend\n".encode()
            start = source.index(PASSWORD.encode())
            for cut in range(4, start + 2):
                with self.subTest(control=repr(control), cut=cut):
                    rendered = _stream(source, (cut,))
                    self.assertNotIn(PASSWORD.encode(), rendered)
                    self.assertEqual(rendered.decode(), redact_text(source.decode()))

    def test_exact_value_split_by_a_control_byte_is_not_cut_apart(self):
        secret = "two part"
        source = b"log two\x00 part"
        expected = redact_text(source.decode(), exact_values=[secret]).encode()
        self.assertEqual(expected, b"log [REDACTED]")
        for cuts in ((), (8,), (9,)):
            with self.subTest(cuts=cuts):
                self.assertEqual(_stream(source, cuts, secrets=[secret]), expected)


_BASE64URL = base64.urlsafe_b64encode(random.Random(0).randbytes(96 * 1024)).decode()


class LongNameRunsStayLinear(unittest.TestCase):
    """Long name-character runs once backtracked quadratically."""

    CASES = {
        "base64url_128k": _BASE64URL,
        "a_a_32k": "a_" * (16 * 1024),
        "token_run_32k": "token" * 6554,
        "keyword_words": "secret_value " * 2600,
        "base64url_lines": "\n".join(_BASE64URL[index:index + 76]
                                     for index in range(0, len(_BASE64URL), 76)),
    }

    def _cpu_timed(self, function, *args):
        """The result and its CPU seconds: waiting for a busy host is not work.

        A slow core or a cold cache costs CPU time too, so an over-long run is
        measured again. Quadratic work is over the limit every time.
        """
        for _attempt in range(3):
            started = time.thread_time()
            result = function(*args)
            seconds = time.thread_time() - started
            if seconds < 1.0:
                break
        return result, seconds

    def test_long_runs_redact_in_well_under_a_second(self):
        self.assertEqual(len(self.CASES["base64url_128k"]), 128 * 1024)
        self.assertEqual(len(self.CASES["a_a_32k"]), 32 * 1024)
        for name, text in self.CASES.items():
            with self.subTest(case=name):
                one_shot, seconds = self._cpu_timed(redact_text, text)
                self.assertLess(seconds, 1.0)
                streamed, seconds = self._cpu_timed(_chunked, text.encode(), 4_096)
                self.assertLess(seconds, 1.0)
                _, seconds = self._cpu_timed(argv_contains_credentials, ["tool", text])
                self.assertLess(seconds, 1.0)
                if len(text.split()[0]) > MAX:
                    # One token past the withheld limit fails closed.
                    self.assertEqual(streamed, REDACTION_FAILED.encode())
                else:
                    self.assertEqual(streamed.decode(), one_shot)

    def test_credentials_around_long_runs_are_still_redacted(self):
        for name, run in self.CASES.items():
            text = (f"PASSWORD={PASSWORD} " + run + f" api_key=\"{PASSWORD}\"\n"
                    + run[:4_000] + f"x_token: {PASSWORD}\n")
            with self.subTest(case=name):
                rendered, seconds = self._cpu_timed(_chunked, text.encode(), 4_096)
                self.assertLess(seconds, 1.0)
                self.assertNotIn(PASSWORD.encode(), rendered)
                one_shot, seconds = self._cpu_timed(redact_text, text)
                self.assertLess(seconds, 1.0)
                self.assertNotIn(PASSWORD, one_shot)
                if len(max(text.split(), key=len)) <= MAX:
                    self.assertEqual(rendered.decode(), one_shot)


class LongNonSecretLinesPassThrough(unittest.TestCase):
    def test_minified_vitest_json_summary_is_intact(self):
        report = {
            "numTotalTests": 4000, "success": True,
            "testResults": [{
                "name": f"/repo/tests/unit/case-{index}.test.ts", "status": "passed",
                "assertionResults": [{"title": f"renders-{index}", "status": "passed",
                                      "duration": index % 17}],
            } for index in range(1200)],
        }
        line = json.dumps(report, separators=(",", ":")).encode() + b"\n"
        self.assertGreater(len(line), 120 * 1024)
        self.assertNotIn(b" ", line)
        for size in (1_000, 4_096, MAX, MAX + 1, len(line)):
            with self.subTest(size=size):
                rendered = _chunked(line, size)
                self.assertNotIn(REDACTION_FAILED.encode(), rendered)
                self.assertEqual(rendered, line)

    def test_long_reporter_line_without_trailing_newline_is_intact(self):
        line = ("[" + ",".join(f'"suite{index}>case{index}:ok"' for index in range(9000))
                + "]").encode()
        self.assertGreater(len(line), 120 * 1024)
        for size in (3_000, MAX, len(line)):
            with self.subTest(size=size):
                self.assertEqual(_chunked(line, size), line)

    def test_withheld_tail_stays_bounded_during_a_long_line(self):
        line = _json_filler(5 * MAX).encode()
        redactor = StreamingRedactor()
        emitted = b""
        for index in range(0, len(line), 8_192):
            emitted += redactor.feed(line[index:index + 8_192])
            self.assertLessEqual(len(line[:index + 8_192]) - len(emitted), MAX + 8_192)
        self.assertEqual(emitted + redactor.finish(), line)


class GenuineFailuresStayFailClosed(unittest.TestCase):
    def test_overlong_token_without_delimiters(self):
        rendered = _chunked(b"x" * (MAX + 5_000) + b"\nafter\n", 4_096)
        self.assertEqual(rendered, REDACTION_FAILED.encode() + b"after\n")

    def test_overlong_url_with_commas_is_not_split(self):
        source = ("https://example.test/?q=" + "a," * MAX).encode()
        rendered = _chunked(source, 10_000)
        self.assertIn(REDACTION_FAILED.encode(), rendered)
        self.assertNotIn(b"a,a,", rendered)

    def test_overlong_open_quoted_secret_is_not_split(self):
        source = ('password="' + PASSWORD + "," * MAX).encode()
        rendered = _chunked(source, 10_000)
        self.assertEqual(rendered, REDACTION_FAILED.encode())

    def test_overlong_open_pem_block_is_not_split(self):
        source = ("-----BEGIN PRIVATE KEY-----\n" + (PEM_BODY[0] + ",\n") * 3000).encode()
        rendered = _chunked(source, 10_000)
        self.assertIn(REDACTION_FAILED.encode(), rendered)
        self.assertFalse(_leaks(rendered, PEM_BODY))

    def test_output_resumes_after_the_end_of_a_failed_key_block(self):
        source = ("-----BEGIN PRIVATE KEY-----\n" + (PEM_BODY[0] + "\n") * 3000
                  + "-----END PRIVATE KEY-----\nvisible after\n").encode()
        for size in (4_096, 65_537):
            with self.subTest(size=size):
                rendered = _chunked(source, size)
                self.assertEqual(rendered, REDACTION_FAILED.encode() + b"\nvisible after\n")

    def test_overlong_quoted_value_is_discarded_through_its_closing_quote(self):
        # The quoted value outgrows the withheld limit and holds whitespace.
        # Discarding must not resume at that whitespace: everything up to the
        # closing quote is still the secret.
        marker = "quoted-tail-marker"
        for quote in ('"', "'"):
            # Plain whitespace, an escaped quote, and an escaped backslash
            # followed by whitespace, each before the marker.
            for inside in (f" {marker} more", f"\\{quote} {marker}", f"\\\\ {marker} x"):
                source = (f"password={quote}" + "x" * (2 * MAX) + " " + PASSWORD + inside
                          + f"{quote} after\nvisible\n").encode()
                for size in (997, 4_096, 10_000, MAX, MAX + 1, 2 * MAX + 7):
                    with self.subTest(quote=quote, inside=len(inside), size=size):
                        rendered = _chunked(source, size)
                        self.assertNotIn(marker.encode(), rendered)
                        self.assertNotIn(PASSWORD.encode(), rendered)
                        self.assertEqual(rendered, REDACTION_FAILED.encode()
                                         + b" after\nvisible\n")
        # An escaping backslash that arrives at the very end of a chunk.
        source = ('password="' + "x" * (2 * MAX) + '\\" ' + marker + '" after\n').encode()
        backslash = source.index(b"\\")
        for cuts in ((MAX + 20, backslash + 1), (MAX + 20, backslash, backslash + 1)):
            with self.subTest(cuts=cuts):
                rendered = _stream(source, cuts)
                self.assertEqual(rendered, REDACTION_FAILED.encode() + b" after\n")

    def test_overlong_quoted_value_discard_stops_at_a_line_break(self):
        marker = "after-the-line"
        source = ('token="' + "x" * (2 * MAX) + " hidden\n" + marker + "\n").encode()
        for size in (4_096, MAX + 1):
            with self.subTest(size=size):
                rendered = _chunked(source, size)
                self.assertEqual(rendered, REDACTION_FAILED.encode() + marker.encode() + b"\n")
                self.assertNotIn(b"hidden", rendered)

    def test_overflow_before_the_opening_quote_discards_the_whole_value(self):
        # The withheld tail overflows right after ``password =`` and the value
        # (quoted or not, after optional spaces) arrives in the next chunk.
        # Discarding must skip the leading whitespace and, on a quote, run
        # through the closing quote rather than stop at the first space.
        marker = "SECOND_SECRET_MARKER"
        heads = (b"x" * (MAX + 10) + b"password =   ",
                 b"y " * 10 + b"z" * (MAX + 5) + b"_token:\t",
                 b"x" * (MAX + 10) + b"secret=")
        for quote in ('"', "'"):
            for lead in ("", "   ", " \t"):
                for inside in (f"first_word {marker} third",
                               f"a \\{quote} {marker} b", f"a\\\\ {marker} c"):
                    tail = f"{lead}{quote}{inside}{quote}\nafter\n".encode()
                    for head in heads:
                        with self.subTest(quote=quote, lead=lead, inside=inside,
                                          head=head[-12:]):
                            rendered = _stream(head + tail, (len(head),))
                            self.assertNotIn(marker.encode(), rendered)
                            self.assertIn(REDACTION_FAILED.encode(), rendered)
                            self.assertTrue(rendered.endswith(
                                REDACTION_FAILED.encode() + b"\nafter\n"), rendered[-60:])
        # Whitespace alone in one chunk, the quoted value in the next.
        head = heads[0]
        tail = f'"one {marker} two"\nafter\n'.encode()
        rendered = _stream(head + b"  " + tail, (len(head), len(head) + 2))
        self.assertEqual(rendered, REDACTION_FAILED.encode() + b"\nafter\n")
        # An unquoted value after leading spaces is discarded too.
        rendered = _stream(head + f"  {marker} rest\n".encode(), (len(head),))
        self.assertNotIn(marker.encode(), rendered)
        self.assertEqual(rendered, REDACTION_FAILED.encode() + b"rest\n")

    def test_internal_redaction_error_emits_marker(self):
        with mock.patch.object(redaction, "_redact_text_impl", side_effect=RuntimeError("boom")):
            rendered = _chunked(_json_filler(3 * MAX).encode() + b"\n", 50_000)
        self.assertIn(REDACTION_FAILED.encode(), rendered)
        self.assertNotIn(b"suite/case", rendered)


class ArgvCredentialHints(unittest.TestCase):
    CASES = {
        "assignment": ["env", f"PASSWORD={PASSWORD}"],
        "bearer": ["curl", f"Bearer {BEARER_TOKEN}"],
        "auth_header": ["curl", f"Authorization: Bearer {BEARER_TOKEN}"],
        "url_userinfo": ["git", f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test/r"],
        "url_query": ["curl", f"https://example.test/p?sig={PASSWORD}"],
        "private_key": ["tool", PEM],
        "token_prefix": ["tool", GITHUB],
        "sensitive_flag": ["tool", "--token", PASSWORD],
        "invalid_argv": f"tool {PASSWORD}",
    }
    SECRETS = (PASSWORD, BEARER_TOKEN, BASIC_USER, BASIC_PASSWORD, GITHUB, *PEM_BODY)

    def test_each_rule_class_is_named(self):
        for name, argv in self.CASES.items():
            with self.subTest(rule=name):
                self.assertTrue(argv_contains_credentials(argv))
                self.assertIn(name, argv_credential_classes(argv))

    def test_hint_never_echoes_the_value_and_names_safe_alternatives(self):
        for name, argv in self.CASES.items():
            with self.subTest(rule=name):
                hint = argv_credential_hint(argv)
                self.assertFalse(any(value in hint for value in self.SECRETS))
                self.assertIn(f"rule: ", hint)
                self.assertIn(name, hint)
                self.assertIn("stdin", hint)
                self.assertIn("project-relative file", hint)
                self.assertIn("sb secrets run", hint)
                with self.assertRaises(ValueError) as raised:
                    require_safe_argv(argv)
                self.assertEqual(str(raised.exception), hint)
                self.assertIn("credential-like material", hint)

    def test_classes_agree_with_the_fail_closed_boolean(self):
        safe = (["tool", "--mode", "safe"], ["tool", "https://example.test/p#x"],
                ["env", "SANDBOX_SECRET_CANARY_UID=1000"], [])
        for argv in safe:
            with self.subTest(argv_len=len(argv)):
                self.assertFalse(argv_contains_credentials(argv))
                self.assertEqual(argv_credential_classes(argv), ())
        for argv in (*self.CASES.values(), [b"bytes"], None, ["x", 1]):
            self.assertTrue(argv_contains_credentials(argv))
            self.assertTrue(argv_credential_classes(argv))

    def test_unexplained_refusal_is_reported_as_unclassified(self):
        with mock.patch.object(redaction, "argv_contains_credentials", return_value=True):
            self.assertEqual(argv_credential_classes(["tool", "safe"]), ("unclassified",))

    def test_server_cli_refusal_carries_rule_class_without_the_value(self):
        from sandbox.application.server_cli import _command_argv
        with self.assertRaises(ValueError) as raised:
            _command_argv(("remote", "status", "--token", PASSWORD))
        message = str(raised.exception)
        self.assertIn("rule: sensitive_flag", message)
        self.assertIn("sb secrets run", message)
        self.assertNotIn(PASSWORD, message)


    def test_overflow_before_bearer_or_basic_quoted_value_discards_whole_secret(self):
        limit = StreamingRedactor.max_pending_bytes
        marker = "SCHEME_QUOTED_SECRET_MARKER"
        pad = b"x" * (limit + 64)
        cases = (
            ("after = Bearer", pad + b"password = ", [b'Bearer "first ' + marker.encode() + b' end"\nafter\n']),
            ("after = Basic", pad + b"password = ", [b"Basic 'user " + marker.encode() + b" pass'\nafter\n"]),
            ("after = Bearer split", pad + b"password = ", [b"Be", b"arer", b'  "first ', marker.encode(), b' end"\nafter\n']),
            ("after = Basic ctrl", pad + b"password = ", [b"Ba\x00sic\t\"user ", marker.encode(), b' pass"\nafter\n']),
            ("inside Bea", pad + b"password = Bea", [b'rer "first ' + marker.encode() + b' end"\nafter\n']),
            ("inside B", pad + b"password = B", [b"a", b"sic 'user " + marker.encode() + b" pass'\nafter\n"]),
            ("inside Bearer before space", pad + b"password = Bearer", [b' "first ' + marker.encode() + b' end"\nafter\n']),
            ("inside auth Bear", pad + b"authorization: Bear", [b"er ", b'"first ' + marker.encode() + b' end"\nafter\n']),
            ("inside Bea + newline", pad + b"password = Bea", [b"rer\n" + marker.encode() + b" after\n"]),
            ("inside Ba + newline quoted", pad + b"password = Ba", [b'sic\n"first ' + marker.encode() + b' end"\nafter\n']),
            ("after = + newline", pad + b"password = ", [b"\n" + marker.encode() + b" after\n"]),
            ("unquoted ctrl \\x0b", pad + b"password = val", [b"\x0b" + marker.encode() + b" after\n"]),
            ("unquoted ctrl \\x0c", pad + b"password = val", [b"\x0c" + marker.encode() + b" after\n"]),
            ("unquoted ctrl \\x1f", pad + b"password = val", [b"\x1f" + marker.encode() + b" after\n"]),
        )
        for label, head, tail_chunks in cases:
            with self.subTest(label=label):
                redactor = StreamingRedactor()
                first_out = redactor.feed(head)
                self.assertIn(REDACTION_FAILED.encode(), first_out)
                out = first_out
                for chunk in tail_chunks:
                    out += redactor.feed(chunk)
                out += redactor.feed(b"", final=True)
                text = out.decode("utf-8", errors="replace")
                self.assertNotIn(marker, text)
                self.assertTrue(text.endswith("after\n"), text[-80:])

    def test_chunk_ending_after_bearer_or_assignment_newline_never_leaks(self):
        secret = "MULTILINE_BEARER_SECRET_999"
        heads = (
            b"log line\nBearer\n",
            b"log line\nBearer\r\n",
            b"log line\nAuthorization: Bearer\n",
            b"log line\nAuthorization: Bearer\r\n",
            b"log line\nAuthorization:\nBearer\r\n",
            b"log line\nAuthorization\n:\nBearer\r\n",
            b"log line\npassword = Basic\r\n",
            b"log line\npassword\n=\nBasic\n",
            b"log line\npassword\n= Basic\r\n",
            b"log line\npassword\n\n=\n\nBearer\n",
            b"log line\npassword =\n",
        )
        for head in heads:
            with self.subTest(head=head):
                tail = f"{secret} after\n".encode()
                rendered = _stream(head + tail, (len(head),))
                self.assertNotIn(secret.encode(), rendered)
                self.assertEqual(rendered.decode(), redact_text((head + tail).decode()))
        # Also verify split inside Basic/Bearer after multiline assignment.
        raw = f"log line\npassword\n=\nBasic\n{secret} after\n".encode()
        for cut in range(len(b"log line\n"), raw.index(secret.encode()) + 2):
            with self.subTest(cut=cut):
                rendered = _stream(raw, (cut,))
                self.assertNotIn(secret.encode(), rendered)
                self.assertEqual(rendered.decode(), redact_text(raw.decode()))


if __name__ == "__main__":
    unittest.main()
