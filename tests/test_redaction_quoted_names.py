"""Credentials behind a quoted name, in a quoted query value, and on the line after
``token=basic``. All values are synthetic."""

from __future__ import annotations

import json
import time
import unittest

from sandbox.services.redaction import (
    REDACTED,
    StreamingRedactor,
    argv_contains_credentials,
    argv_credential_classes,
    is_credential_free,
    redact_structure,
    redact_text,
)

SECRET = "fixture-value-31"
SPACED = "fixture one, {two} three"


def _nested(text: str, levels: int) -> str:
    """``text`` as a string in JSON, ``levels`` times: its quotes get 1, 3, 7 backslashes."""
    for _ in range(levels):
        text = json.dumps({"m": text})
    return text


# (text, what is shown). ``HIDDEN`` texts are also refused in argv.
HIDDEN = (
    # A quoted name.
    (f'{{"token": "{SECRET}"}}', f'{{"token": "{REDACTED}"}}'),
    (f"got 'password': '{SPACED}', next", f"got 'password': '{REDACTED}', next"),
    (f'{{"api_key":"{SPACED}","b":1}}', f'{{"api_key":"{REDACTED}","b":1}}'),
    (f'{{"a": 1, "db-secret-key" : "{SECRET}"}}', f'{{"a": 1, "db-secret-key" : "{REDACTED}"}}'),
    (f"['token' => '{SECRET}']", f"['token' => '{REDACTED}']"),
    (f'{{"token":\n  "{SECRET}"}}', f'{{"token":\n  "{REDACTED}"}}'),
    ('{"token": "it\'s \\"fixture\\" \\\\"}', f'{{"token": "{REDACTED}"}}'),
    (f'{{"Authorization": "Bearer {SECRET}"}}', f'{{"Authorization": "{REDACTED}"}}'),
    (f'{{"token": "\'{SECRET}\'"}}', f'{{"token": "{REDACTED}"}}'),
    (f'{{"password": "token={SPACED}"}}', f'{{"password": "{REDACTED}"}}'),
    ('{"password": 493822, "b": 1}', f'{{"password": "{REDACTED}", "b": 1}}'),
    (f'cut off "token": "{SPACED}', f'cut off "token": "{REDACTED}'),
    *((_nested(f'{{"token": "{SPACED}"}}', level), _nested(f'{{"token": "{REDACTED}"}}', level))
      for level in (1, 2, 3)),
    # A quoted value in the query of a URL.
    (json.dumps({"url": f'https://example.test/?token="{SECRET}"'}),
     json.dumps({"url": f"https://example.test/?token={REDACTED}"})),
    (json.dumps({"url": f"https://example.test/?a=1&token='{SPACED}'"}),
     json.dumps({"url": f"https://example.test/?a=1&token={REDACTED}"})),
    (json.dumps({"url": f'https://example.test/?token="{SPACED}"&password="{SPACED}"'}),
     json.dumps({"url": f"https://example.test/?token={REDACTED}&password={REDACTED}"})),
    # The rest of the same URL is still searched.
    (f'https://example.test/?token="{SECRET}"&key={SECRET} 200',
     f"https://example.test/?token={REDACTED}&key=%5BREDACTED%5D 200"),
    (f'https://example.test/?token="{SECRET}"#password="{SPACED}" 200',
     f'https://example.test/?token={REDACTED} #password="{REDACTED}" 200'),
    (f'https://example.test/?token="{SECRET}"#password=\n{SECRET}',
     f"https://example.test/?token={REDACTED} #password=\n{REDACTED}"),
    # A string that was cut off: the quote that ends the text around it stays.
    (json.dumps({"m": f'{{"token": "{SPACED}\\', "b": 1}), json.dumps({"m": f'{{"token": "{REDACTED}\\', "b": 1})),
    (json.dumps({"url": f'https://example.test/?token="{SPACED}\\', "b": 1}),
     json.dumps({"url": f"https://example.test/?token={REDACTED} \\", "b": 1})),
    (json.dumps({"a": json.dumps({"b": f'{{"token": "{SPACED}'}), "c": 1}),
     json.dumps({"a": json.dumps({"b": f'{{"token": "{REDACTED}'}), "c": 1})),
    (_nested(f'https://example.test/?token="{SPACED}"\nnext', 2),
     _nested(f"https://example.test/?token={REDACTED} \nnext", 2)),
    (f'GET https://example.test/?token="{SPACED}" 200', f"GET https://example.test/?token={REDACTED} 200"),
    # The line after a scheme word, or after a name without a value.
    *((f"token={scheme}\n{line}", f"token={REDACTED}\n{shown}") for scheme in ("basic", "Bearer") for line, shown in (
        (f'password="{SPACED}"', f'password="{REDACTED}"'),
        (f"password: {SECRET}", f"password: {REDACTED}"),
        (f"password={SECRET}", f"password={REDACTED}"),
        (f'spring.db.password="{SPACED}"', f'spring.db.password="{REDACTED}"'),
        (f'"password": "{SPACED}"', f'"password": "{REDACTED}"'),
    )),
    (f"token=basic\nexport DB_PASSWORD='{SPACED}'", f"token={REDACTED} DB_PASSWORD='{REDACTED}'"),
    (f"Authorization: Basic\r\npassword: {SECRET}", f"Authorization: {REDACTED}\r\npassword: {REDACTED}"),
    (f'API_TOKEN=\nDB_PASSWORD="{SPACED}"', f'API_TOKEN=\nDB_PASSWORD="{REDACTED}"'),
    (f"credentials:\n  token:\n    password: {SECRET}", f"credentials:\n  token:\n    password: {REDACTED}"),
    # Still one value, as before.
    (f"token=basic\n{SECRET}", f"token={REDACTED}"),
    (f"Authorization: Basic\n{SECRET}", f"Authorization: {REDACTED}"),
    ("password:\nc2VjcmV0dG9rZW4=", f"password:\n{REDACTED}"),
)

READABLE = (
    '{"token_count": 12}', '{"tokens": 1500}', '{"max_tokens": 4096, "cookies": 12345}',
    '{"password_reset": true}', '{"secret_names": ["A"]}', '{"token": null, "b": 1}', '{"token": ""}',
    '{"token": true}', '{"password": false}', '{"secret": {"name": "A"}}', '{"tokens": []}',
    '{"fencing_token": 1234567}', '{"cost_per_token": 0.0025, "usd_per_token": 2e-06}',
    '{"password": "$DB_PASSWORD", "token": "${api.token}", "secret": "%s", "cookie": "***"}',
    '{"Authorization": "Bearer "}', 'unknown key "token": expected a string',
    '{"tokenizer": "abc", "author": "abc1"}', "the 'password' field, then \"token\"",
    '{"a": "token", "b": "abc1"}', json.dumps({"m": '{"token": null, "tokens": 12}'}),
)


def _shown(text: str) -> str:
    return redact_text(text, shown_log=True)


def _stream(source: bytes, *cuts: int) -> bytes:
    redactor = StreamingRedactor()
    edges = (0, *cuts, len(source))
    return b"".join(redactor.feed(source[a:b]) for a, b in zip(edges, edges[1:])) + redactor.finish()


class OneShot(unittest.TestCase):
    def test_only_the_value_is_hidden(self):
        for text, shown in HIDDEN:
            with self.subTest(text=text):
                self.assertEqual(_shown(text), shown)
                self.assertEqual(redact_text(text), shown)
                self.assertEqual(_shown(shown), shown)

    def test_valid_json_stays_valid(self):
        checked = 0
        for text, shown in HIDDEN:
            try:
                json.loads(text)
            except ValueError:
                continue
            with self.subTest(text=text):
                json.loads(shown)
                checked += 1
        self.assertGreater(checked, 12)

    def test_ordinary_json_stays_readable(self):
        for text in READABLE:
            with self.subTest(text=text):
                self.assertEqual(redact_text(text), text)
                self.assertEqual(_shown(text), text)

    def test_text_and_structures_agree_on_names(self):
        for name in ("token", "secret_key", "API-KEY", "passwords", "token_count", "secret_names", "tokenizer"):
            with self.subTest(name=name):
                item = {name: SECRET}
                self.assertEqual(json.loads(redact_text(json.dumps(item))), redact_structure(item))


class Streamed(unittest.TestCase):
    def test_every_split_gives_the_one_shot_text(self):
        for text in [text for text, _ in HIDDEN] + list(READABLE):
            for end in ("\n", " after\n", ""):
                raw = (text + end).encode()
                expected = _shown(text + end).encode()
                with self.subTest(text=text, end=end):
                    self.assertEqual(_stream(raw, *range(1, len(raw))), expected)
                    for cut in range(1, len(raw)):
                        self.assertEqual(_stream(raw, cut), expected, cut)

    def test_a_split_never_releases_part_of_a_value(self):
        for text, _ in HIDDEN:
            raw = text.encode()
            for cut in range(1, len(raw)):
                first = StreamingRedactor().feed(raw[:cut])
                with self.subTest(text=text, cut=cut):
                    for part in (b"fixture-", b"fixture one", b"two", b"493"):
                        self.assertNotIn(part, first)

    def test_after_an_overlong_token_the_value_stays_hidden(self):
        filler = "x" * (StreamingRedactor.max_pending_bytes + 9)
        for before, after in (
                ('"token"', f' : "{SPACED}"'), ('{"token": ', f'"{SPACED}"}}'), ("{'password' : ", f"'{SPACED}'}}"),
                ('{\\"token\\": ', f'\\"{SPACED}\\"}}'), ('"token": "', f'{SPACED}"'), ('?token=\\"', f'{SPACED}\\"'),
                ("password", f' = "{SPACED}"'), ("password = ", f'"{SPACED}"'), ('password="', f'{SPACED}"'),
                ("token=basic ", f'"{SPACED}"')):
            raw = f"{filler}{before}{after}\nnext line\n".encode()
            for cut in (len(filler) - 9, len(filler), len(filler) + len(before) // 2, len(filler) + len(before),
                        len(filler) + len(before) + 9):
                with self.subTest(before=before, cut=cut):
                    shown = _stream(raw, cut).decode()
                    self.assertTrue(shown.endswith("\nnext line\n"))
                    for part in ("fixture", "one", "two", "three"):
                        self.assertNotIn(part, shown)

    def test_after_an_overlong_token_or_gap_the_value_on_the_next_line_stays_hidden(self):
        filler, gap = b"x" * (StreamingRedactor.max_pending_bytes - 6), b" " * 50
        for first, second in (
                (filler + b"token=\n" + gap, b'password: "fixture one two"'),
                (filler + b"token=basic\n" + gap, b"password: fixture-secret"),
                (filler + b"token=\n" + gap, b"password:\nfixture-secret"),
                (filler + b"token=\n" + gap, b"password=basic fixture-secret"),
                (filler + b"token=basic\n" + gap, b'password:Bearer "fixture one"'),
                (filler + b"token=\n" + gap, b'"password": "fixture one two"'),
                (filler + b"token=basic\n" + gap, b'  "password": 493822'),
                (b'{"password":' + b" " * 70_000, b"\n493822}"),
                (b'{"' + b"a" * 70_000 + b'password":', b"\n493822}")):
            with self.subTest(first=first[:20], end=first[-60:], second=second):
                shown = _stream(first + second + b"\nnext line\n", len(first))
                self.assertNotIn(b"fixture", shown)
                self.assertNotIn(b"493822", shown)
                self.assertTrue(shown.endswith(b"\nnext line\n"))

    def test_the_end_of_an_overlong_quoted_value_is_no_name(self):
        for end in (b"-----BEGIN PRIVATE KEY-----", b"password"):
            with self.subTest(end=end):
                redactor = StreamingRedactor()
                shown = redactor.feed(b'token="' + b"a" * 65_536) + redactor.feed(end + b'" 200\nnext\n')
                self.assertEqual(b"[REDACTION_FAILED] 200\nnext\n", shown + redactor.finish())

    def test_a_long_line_is_not_cut_in_a_url_after_a_quoted_value(self):
        raw = b"a" * 4_100 + f'|https://example.test/?token="{SECRET}"&a=1,&key={SECRET}'.encode()
        expected = _shown(raw.decode())
        self.assertNotIn(SECRET, expected)
        for cut in range(4_100, len(raw) + 1):
            with self.subTest(cut=cut):
                redactor = StreamingRedactor()
                shown = redactor.feed(raw[:cut]) + redactor.feed(raw[cut:]) + redactor.finish()
                self.assertEqual(expected, shown.decode())

    def test_an_overlong_value_is_hidden_to_the_end_of_its_line(self):
        for before in ('{"token": "', '{\\"token\\": \\"', "https://example.test/?token=\\\""):
            raw = f"{before}{'fixture one, ' * 12_000}\"}}\nnext line\n".encode()
            with self.subTest(before=before):
                shown = _stream(raw, *range(4_096, len(raw), 4_096)).decode()
                self.assertNotIn("fixture", shown)
                self.assertTrue(shown.endswith("\nnext line\n"))


class Argv(unittest.TestCase):
    def test_a_value_is_refused(self):
        for text, _ in HIDDEN:
            with self.subTest(text=text):
                self.assertTrue(argv_contains_credentials(["curl", "-d", text]))
                self.assertFalse(is_credential_free(text))
        self.assertEqual(argv_credential_classes([f'{{"token": "{SECRET}"}}']), ("assignment",))

    def test_what_an_older_runtime_refuses_stays_refused(self):
        # It takes the name on the next line for the value, so accepting these would fail there.
        for text in ("token:\npassword=[REDACTED]", "credentials:\n  'token': null", 'token=\n"password": ""'):
            with self.subTest(text=text):
                self.assertEqual(redact_text(text), text)
                self.assertTrue(argv_contains_credentials([text]))
                self.assertEqual(argv_credential_classes([text]), ("assignment",))
                self.assertFalse(is_credential_free(text))
        self.assertTrue(is_credential_free(f'password="{REDACTED}"'))

    def test_json_without_a_value_is_accepted(self):
        for text in READABLE:
            with self.subTest(text=text):
                self.assertFalse(argv_contains_credentials(["curl", "-d", text]))
                self.assertTrue(is_credential_free(text))


class LongLines(unittest.TestCase):
    def test_repeated_openings_take_linear_time(self):
        units = ('"', "\\", "{", "token", 'token"', '"token":', '"token":"', '\\"token\\":\\"', "token=\n",
                 "token=basic\n", "token:\n", '&token="', 'https://example.test/?token=\\"')
        cases = {unit: (unit * 120_000)[:120_000] for unit in units}
        cases["one open value"] = '"token":"' + 'a \\" ' * 24_000
        cases["one open run"] = '"token":"' + "\\" * 120_000
        cases["one long gap"] = '"token"' + " " * 120_000
        cases["one long name"] = "token=\n" + "a.b" * 40_000
        cases["one long key"] = '"' + "pass" * 30_000 + 'tokens": "a"'
        cases["one long plural key"] = '"' + "password" * 15_000 + 's": 1'
        cases["escaped quotes"] = '"token":"' + '\\"' * 60_000
        cases["runs before quotes"] = '"token":"' + ("\\" * 101 + '"') * 1_200 + '"'
        for name, text in cases.items():
            raw = text.encode()
            for render in (lambda: _shown(text), lambda: argv_contains_credentials([text]),
                           lambda: _stream(raw, *range(4_096, len(raw), 4_096))):
                with self.subTest(case=name):
                    # CPU time, best of three: quadratic work on 120 KB takes minutes.
                    seconds = 99.0
                    for _attempt in range(3):
                        started = time.thread_time()
                        render()
                        seconds = min(seconds, time.thread_time() - started)
                        if seconds < 8.0:
                            break
                    self.assertLess(seconds, 8.0)


if __name__ == "__main__":
    unittest.main()
