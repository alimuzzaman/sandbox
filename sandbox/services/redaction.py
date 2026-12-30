"""Shared fail-closed redaction for public and durable Sandbox output.

Detection is syntactic plus exact-match. Arbitrarily transformed or encoded
output remains outside the guarantee and must not be described as safe.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any, Iterable
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit


REDACTED = "[REDACTED]"
REDACTION_FAILED = "[REDACTION_FAILED]"


class RedactionError(RuntimeError):
    """Stable internal failure with no source text attached."""


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# The same characters as bytes. They are ASCII, so they never occur inside a
# multibyte UTF-8 sequence and stripping them from bytes matches ``_CONTROL``
# on the decoded text.
_CONTROL_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NOT_CONTROL_BYTE = re.compile(rb"[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_KEYWORDS = (
    r"authorization|cookie|credential|password|passphrase|secret|token|"
    r"api[_-]?key|private[_-]?key|basic[_-]?auth|access[_-]?key(?:[_-]?id)?"
)
# A credential name is a whole run of name characters holding a keyword. The
# run starts where no name character precedes it, the lookahead proves the
# keyword, and the captured run is consumed as a unit (an atomic group), so a
# long run without a separator costs one linear scan instead of a retry at
# every position and every split. The name is always the whole run because
# the separator that must follow is not a name character.
_NAME_START = r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?(?:" + _KEYWORDS + r"))"
_NAME_RUN = r"(?=(?P<name>[A-Za-z0-9_-]+))(?P=name)"
_NAME = _NAME_START + _NAME_RUN
# A quote inside a JSON string is escaped, once more for every level of nesting
# (1, 3, 7 or 15 backslashes). The limit keeps a long run of them cheap.
_ESCAPE = r"\\{0,15}"
# A name in quotes is a key of JSON or of a printed mapping. Only a key that ends in
# one of these words holds a credential: ``token_count`` and ``secret_names`` do not.
_KEY_WORDS = r"(?:" + _KEYWORDS + r"|secret[_-]?key)"
# A line that starts with an assignment or a quoted key of its own is not the value of
# a name on the line before. ``=`` at the end of base64 text is no assignment.
_BEFORE_NAME = r"(?:[^\s=:,;&\]\[}{\"']*[.$/])?"
_NEXT_NAME = (
    r"(?:" + _BEFORE_NAME + _NAME_START + r"[A-Za-z0-9_-]+\s*(?::\s*|=[^\S\r\n]*)"
    r"(?:\"(?:[^\"'\r\n\\]|\\.)*\"|'(?:[^\"'\r\n\\]|\\.)*'|\[REDACTED\]|[^\s,;&\]\[}{\"'=:])|" +
    _ESCAPE + r"[\"'][A-Za-z0-9_-]*" + _KEY_WORDS + r"s?" + _ESCAPE + r"[\"'][ \t]*[=:])"
)
_SCHEME = r"(?:bearer|basic)(?:[^\S\r\n]+(?=\S)|\s+(?!" + _NEXT_NAME + r"))"
_VALUE = (
    r"(?:(?P<quote>[\"'])(?P<quoted_value>(?:[^\"'\r\n\\]|\\.)*)(?P=quote)|(?P<value>[^\s,;&\]\[\}\{\"\']+))"
)
_ASSIGNED_VALUE = (
    r"(?P<separator>\s*[=:](?:[^\S\r\n]*(?=\S)|\s*(?!" + _NEXT_NAME + r")))(?:" + _SCHEME + r")?" + _VALUE
)


# Names whose value is a login or another secret that a person may have chosen.
_CHOSEN = (r"pass|pwd|cookie|credential|authorization|basic[_-]?auth|"
           r"private[_-]?key|access[_-]?key")


def _assignment(line_end: str) -> "re.Pattern[str]":
    """The assignment rule, minus shapes that cannot hold a credential.

    Both exemptions are lookaheads, so a skipped name consumes nothing and
    everything after it is still scanned. ``line_end`` decides what proves
    that the value ends there: streamed text that may continue needs a real
    line break, because ``token: 200`` could still become a longer value.

    1. A status: up to three digits, up to two letters, or one fixed word,
       alone at the end of its line. Not for a name that suggests a value a
       person chose (password, PIN, cookie, login header), because those can be
       short, and not for a private or access key.
    2. A ruler (``=====``) or banner (``===END file===``, ``=== title ===``)
       on a line after the name, where ``=`` starts no assignment.
    """
    status = (
        r"(?![A-Za-z0-9_-]*?(?:" + _CHOSEN + r"|"
        r"(?<![A-Za-z0-9])(?:pin|otp|cvv|cvc)(?![A-Za-z0-9])))"
        r"[A-Za-z0-9_-]+[ \t]*[=:][ \t]*"
        r"(?:[0-9]{1,3}|[A-Za-z]{1,2}|missing|present|set|unset|true|false|none|failed)"
        r"[ \t]*" + line_end
    )
    banner = (
        r"[A-Za-z0-9_-]+(?:[ \t]*\r?\n)+={3,}"
        r"(?:|(?-i:[A-Z]{1,16})?[ \t][^\r\n]*(?<====))[ \t]*" + line_end
    )
    return re.compile(
        r"(?i)" + _NAME_START + r"(?!" + status + r")(?!" + banner + r")" + _NAME_RUN +
        _ASSIGNED_VALUE
    )


_SENSITIVE_NAME = re.compile(r"(?i)" + _KEY_WORDS + r"s?$")
# The text of a value in quotes, and its end: the same quote with the same escape, after
# any escaped backslashes. A quote that is escaped once more is part of the value. Any
# other one ends a string around it, so the text stops there too, before its backslashes.
# Each step takes a whole run and never gives it back, which keeps this linear.
_ESCAPED_BACKSLASHES = r"(?:(?P=escape)(?P=escape)\\\\)*"
_QUOTED_END = _ESCAPED_BACKSLASHES + r"(?P=escape)(?P=quote)"
_QUOTED_TEXT = (
    r"(?P<body>(?:(?=(?P<plain>[^\\\"'\r\n]+))(?P=plain)|(?!(?P=quote))[\"']|"
    r"(?=(?P<run>\\+))(?P=run)(?!(?P=quote))|" +
    _ESCAPED_BACKSLASHES + r"(?P=escape)(?P=escape)\\(?P=quote))*)"
)
# A value whose end is missing goes up to the end of its line.
_QUOTED_VALUE = _QUOTED_TEXT + r"(?:(?P<end>" + _QUOTED_END + r")|(?=\\*(?P=quote)|[\r\n]|\Z))"
_KEY = (
    r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]+" + _ESCAPE + r"[\"'])"
    r"(?=[A-Za-z0-9_-]*" + _KEY_WORDS + r"s?" + _ESCAPE + r"[\"'])"
    r"(?=(?P<chosen>(?=[A-Za-z0-9_-]*(?<!s)" + _ESCAPE + r"[\"'])[A-Za-z0-9_-]*?(?:" + _CHOSEN + r"))?)" +
    _NAME_RUN + r"(?P<escape>" + _ESCAPE + r")(?P<key_quote>[\"'])[ \t\r\n]*"
)
_KEY_SEPARATOR = r"(?P<separator>=>?|:)[ \t\r\n]*"
_BARE = r"[^\s,;&\]\[}{\"'\\=:]"
# The value after a quoted name: ``"token": "..."``, also escaped. Shown, because it holds
# no credential: a value without a letter or a digit, a scheme word alone, a placeholder
# (``$TOKEN``, ``${token}``, ``%s``), and without quotes a word without a digit (``null``)
# and a number, unless the name suggests a value that a person chose.
_KEYED_VALUE = re.compile(
    r"(?i)" + _KEY + _KEY_SEPARATOR +
    r"(?!" + _ESCAPE + r"[\"'][A-Za-z0-9_-]*" + _KEY_WORDS + r"s?" + _ESCAPE + r"[\"'][ \t]*[=:])"
    r"(?:(?P=escape)(?P<quote>[\"'])"
    r"(?!(?:bearer|basic)?[ \t]*(?:(?:(?!(?P=quote))[^\w\\\r\n]){0,3}|\[REDACTED\]|%s|"
    r"(?-i:\$[A-Z_]+)|\$\{[A-Za-z_][A-Za-z0-9_.]*\})(?:" + _QUOTED_END + r"|(?P=quote)|[\r\n]|\Z))" +
    _QUOTED_VALUE + r"|(?(chosen)|(?!-?[0-9.]+(?:e[+-]?[0-9]+)?(?!" + _BARE + r")))"
    r"(?!" + _BARE + r"*[=:])(?=" + _BARE + r"*[0-9])(?P<value>" + _BARE + r"+))"
)
_ASSIGNMENT = _assignment(r"(?:[\r\n]|\Z)")
# For a piece of a stream: its end does not prove that a value is complete.
_ASSIGNMENT_IN_STREAM = _assignment(r"[\r\n]")
# Every assignment, without the exemptions above. The strict patterns are the
# default, and decide what may be sent (argv, ``is_credential_free``): there they
# must match what a runtime at control protocol 41 refuses. The exemptions hold
# only for log text that is shown (``shown_log``).
_STRICT_ASSIGNMENT = re.compile(r"(?i)" + _NAME + _ASSIGNED_VALUE)
# Such a runtime also takes the next line for the value when it is an assignment of its own.
_REFUSED_ASSIGNMENT = re.compile(r"(?i)" + _NAME + r"\s*[=:]\s*(?:bearer\s+|basic\s+)?" + _VALUE)
_AUTH_HEADER = re.compile(
    r"(?i)\b(?P<name>authorization)\s*:\s*" + _SCHEME + r"[^\s,;]+"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")


def _not_after_base64(length: int, last: str) -> str:
    """No unbroken standard base64 run of ``length`` characters ends here.

    The run must hold lower case, upper case and digits, which a filler or a
    hex digest does not, and end in one of ``last``.
    """
    rest = "{0,%d}" % (length - 1)
    return (r"(?<!(?-i:(?=[A-Z0-9+/]" + rest + r"[a-z])(?=[a-z0-9+/]" + rest + r"[A-Z])"
            r"(?=[A-Za-z+/]" + rest + r"[0-9]))[A-Za-z0-9+/]{" + str(length - 1) + "}" + last + ")")


# AWS and Google key prefixes occur by chance in base64 of images and archives.
# 64 is longer than an AWS secret key, and any separator (``=``, a quote, a
# backslash escape, ``-``, ``_``) breaks the run, so a key written next to a
# name or another key is still found. After a ``/`` the prefix may be the last
# part of a path, so the run must be longer than such a path would be. A Google
# key that goes on with ``-``, ``_`` or ``.`` is not in standard base64. Base64
# hardly ever has 256 characters without ``+`` or ``/``, so a longer one is a key
# too: it is not searched any further for such a character.
_NOT_IN_BASE64 = (r"(?:(?=(?:AIza|1//)(?:[0-9A-Za-z]{256}|[0-9A-Za-z]{0,255}[._-]))|" +
                  _not_after_base64(64, "[A-Za-z0-9+]") +
                  _not_after_base64(256, "/") + ")")
# ``sk-`` that ends one of these whole English words starts no key when the rest
# is a plain slug: three or more short lower-case words or numbers
# (``task-fix-the-login-page``). A backslash or ``%`` before the word may be an
# escape, so it never exempts.
_NOT_IN_SLUG = (
    r"(?!(?<=(?<![A-Za-z0-9\\%])(?:ta|di|ri|de|ma))"
    r"(?-i:sk(?:[-_](?:[a-z]{1,15}|[0-9]{1,4})(?![A-Za-z0-9])){3,}(?![_-])))"
)


def _provider_secret(not_in_slug: str = "", not_in_base64: str = "") -> "re.Pattern[str]":
    return re.compile(
        r"(?i)(?:"
        r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"sk_(?:live|test)_[A-Za-z0-9]{12,}|rk_(?:live|test)_[A-Za-z0-9]{12,}|"
        r"pk_(?:live|test)_[A-Za-z0-9]{12,}|(?=sk-)" + not_in_slug + r"sk-(?:proj-)?[A-Za-z0-9_-]{20,}|"
        r"(?:xoxe\.)?xox[baprs]-[A-Za-z0-9-]{12,}|"
        r"(?=AKIA|ASIA|AIza|1//)" + not_in_base64 +
        r"(?:(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|1//[0-9A-Za-z._-]{12,})|"
        r"FwoGZXIvYXdz[A-Za-z0-9+/=]{20,}|"
        r"ya29\.[0-9A-Za-z._-]{12,}|"
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----"
        r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----|[\s\S]*)|"
        r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----|"
        r"BEGIN (?:RSA|OPENSSH|EC|DSA|PGP|PRIVATE) KEY"
        r")"
    )


_PROVIDER_SECRET = _provider_secret(_NOT_IN_SLUG, _NOT_IN_BASE64)
_STRICT_PROVIDER_SECRET = _provider_secret()
_URL = re.compile(r"(?i)\bhttps?://[^\s<>'\"]+")
_QUERY_WORDS = (r"(?:access[_-]?token|auth|authorization|credential|key|"
                r"password|passphrase|secret|signature|sig|token|api[_-]?key)s?")
_SENSITIVE_QUERY_NAME = re.compile(r"(?i)(?:^sandbox_autologin$|" + _QUERY_WORDS + r"$)")
# ``_URL`` ends at a quote, so a query value in quotes needs a rule of its own. A quote
# after ``token=`` may also end the text around it (``{"a":"?token=","b":1}``): then
# comes one of the characters that no value starts with.
_QUOTED_QUERY_START = (
    r"(?i)(?P<before>[?&](?:sandbox_autologin|[^\s=&?#<>'\"\\]*?" + _QUERY_WORDS + r")=)"
    r"(?P<escape>" + _ESCAPE + r")(?P<quote>[\"'])(?![\s,;:)\]}>.?|]|\\+[nrt])"
)
_QUOTED_QUERY = re.compile(_QUOTED_QUERY_START + _QUOTED_VALUE)
_SENSITIVE_FLAG = re.compile(
    r"(?i)^--?(?:authorization|cookie|credential|password|passphrase|secret|token|"
    r"api[-_]?key|private[-_]?key|basic[-_]?auth|access[-_]?key(?:[-_]?id)?)$"
)
_PENDING_CREDENTIAL_CONTEXT = re.compile(
    rb"(?i)(?:(?<![A-Za-z0-9])(?:"
    rb"authorization[ \t\r\n]*:[ \t\r\n]*(?:(?:bearer|basic)[ \t\r\n]+)?[^\r\n,;&\]\[}{]*|"
    rb"bearer[ \t\r\n]+[^\r\n,;&\]\[}{]*)|" + _NAME.encode() +
    rb"(?:[ \t\r\n]*[=:][ \t\r\n]*(?:(?:bearer|basic)[ \t\r\n]+)?[^\r\n,;&\]\[}{]*)?"
    rb")[ \t]*\Z"
)
# No byte of a pending credential context is one of these, so the context
# starts after the last of them and the search can begin there.
_CONTEXT_BREAKS = tuple(bytes([item]) for item in b"\r\n,;&][}{")
# A quoted assignment value whose closing quote has not arrived yet. Its body
# may hold delimiters (``,``, ``{``) that end the generic context above.
_PENDING_OPEN_QUOTED_ASSIGNMENT = re.compile(
    rb"(?i)" + _NAME.encode() +
    rb"\s*[=:]\s*(?:(?:bearer|basic)\s+)?(?P<quote>[\"'])(?:[^\"'\r\n\\]|\\.)*"
    rb"(?P<escape>\\?)\Z"
)
# The same for a quoted query value, and for a quoted name: also when its separator or its
# value has not arrived yet, or only the start of one without quotes (``rest``).
_PENDING_QUERY = re.compile((_QUOTED_QUERY_START + _QUOTED_TEXT + r"\Z").encode())
_PENDING_KEY = re.compile((
    r"(?i)" + _KEY + r"(?:" + _KEY_SEPARATOR + r"(?:(?P<open>(?P=escape)(?P<quote>[\"']))" + _QUOTED_TEXT +
    r"|(?P<rest>" + _ESCAPE + r"|" + _BARE + r"+)))?\Z").encode())
# A credential context that has its separator (or scheme) but no value byte
# yet: the value (quoted or not) starts in a later chunk, possibly after a
# newline (matching ``\s*`` / ``\s+`` in ``_ASSIGNMENT`` / ``_AUTH_HEADER`` / ``_BEARER``).
_AWAITING_CREDENTIAL_VALUE = re.compile(
    rb"(?i)(?:(?:(?<![A-Za-z0-9])authorization[ \t\r\n]*:|" + _NAME.encode() + rb"[ \t\r\n]*[=:])"
    rb"[ \t\r\n]*(?:(?:bearer|basic)[ \t\r\n]+)?|(?<![A-Za-z0-9])bearer[ \t\r\n]+)\Z"
)
# A credential context whose overflow cut landed inside a leading ``Bearer``
# or ``Basic`` scheme word before the space and value arrive.
_AWAITING_SCHEME_PREFIX = re.compile(
    rb"(?i)(?:(?<![A-Za-z0-9])authorization[ \t\r\n]*:|" + _NAME.encode() + rb"[ \t\r\n]*[=:])"
    rb"[ \t\r\n]*(?P<scheme>b|be|bea|bear|beare|bearer|ba|bas|basi|basic)\Z"
)
# A sensitive credential name at the very end of a chunk, possibly followed by
# a newline: the next chunk may begin with ``=`` or ``:`` (``_ASSIGNMENT`` uses
# ``\s*[=:]``). Withhold only the trailing name until the next byte arrives.
_PENDING_CREDENTIAL_NAME = re.compile(
    rb"(?i)(?:(?<![A-Za-z0-9])authorization|" + _NAME.encode() + rb")[ \t\r\n]*\Z"
)
# A complete value without quotes, which may itself look like a name. One with a separator
# may be an assignment of its own (``token=``, then ``password: "..."`` on the next line).
_VALUE_BEFORE_SPACE = re.compile(
    rb"(?i)" + _NAME.encode() + rb"\s*[=:]\s*(?:(?:bearer|basic)\s+)?"
    rb"(?!(?:bearer|basic)\s)[^\s,;&\]\[}{\"'=:]+(?=\s)")
# Whitespace and stripped control bytes before an awaited value (matches
# ``\s*`` / ``\s+`` in ``_ASSIGNMENT``, ``_AUTH_HEADER``, and ``_BEARER``).
_AWAITED_VALUE_START = re.compile(rb"[^ \t\r\n\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Where a discarded open quoted value can end: its closing quote or a line
# break, as in ``_ASSIGNMENT``; a backslash escapes the byte after it.
_QUOTED_VALUE_STOPS = {
    ord('"'): re.compile(rb'[\\"\r\n]'),
    ord("'"): re.compile(rb"[\\'\r\n]"),
}
# A PEM private key header still being written, or a whole block whose END
# line has not arrived: the body lines are whitespace-separated key material.
_PENDING_PRIVATE_KEY = re.compile(
    rb"(?i)-{0,5}BEGIN(?:[ \t]+[A-Z0-9]+)*-*[ \t]*\Z|"
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----"
    rb"(?:(?!-----END [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----)[\s\S])*\Z"
)
_PRIVATE_KEY_OPEN = re.compile(rb"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----")
_PRIVATE_KEY_END = re.compile(rb"(?i)-----END [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----")
# A cut in streamed output goes after an ASCII whitespace byte, or, inside an
# overlong line, after one of these delimiters. Either way it is used only when
# no full credential match in the withheld data crosses it (``_CutSafety``).
_CUT_WHITESPACE = (b" ", b"\t", b"\n", b"\r")
_FLUSH_DELIMITER = re.compile(rb"[,;{}\[\]]")
_CUT_SPAN_PATTERNS = (
    # The third: the rest of a URL after a query value in quotes (``_hide_query``).
    _URL, _QUOTED_QUERY, re.compile(r"(?<=[\"'])&[^\s<>'\"]+"), _AUTH_HEADER, _KEYED_VALUE, _ASSIGNMENT_IN_STREAM, _BEARER, _PROVIDER_SECRET,
    # What follows a name and its colon on the next line decides whether that line is an
    # assignment of its own (``_NEXT_NAME``).
    re.compile(r"(?i)(?:" + _NAME + r"\s*:\s+" + _BEFORE_NAME + r")+\S"),
)
_MAX_FLUSH_CANDIDATES = 64
_LOG_SOURCE = rb"(?P<source>[A-Za-z0-9][A-Za-z0-9._-]{0,192})[ \t]*\|[ \t]*"
_WP_PROMPT = re.compile(
    rb"(?im)^(?:" + _LOG_SOURCE + rb")?(?P<prompt>[0-9]{1,8}/[0-9]{1,8}[ \t]+"
    rb"\[?--(?:admin[_-]password|user[_-]pass|dbpass)=<[^<>\r\n]{1,64}>\]?)"
)
_WP_PROMPT_EMPTY_REPLY = re.compile(
    rb"(?:[ \t]+\([^\r\n]{0,1024}\))?(?:[ \t]+\[[^\r\n]{0,256}\])?:[ \t\r]*\Z"
)
_WP_PROMPT_PREFIX = re.compile(
    rb"[A-Za-z0-9][A-Za-z0-9._-]{0,192}[ \t]{0,16}|"
    rb"(?:" + _LOG_SOURCE + rb")?(?:[0-9]{1,8}(?:/[0-9]{0,8}(?:[ \t]+[^\r\n]*)?)?)?"
)
_LOG_SOURCE_RE = re.compile(_LOG_SOURCE)


def _wordpress_prompt_ranges(
    data: bytes,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], dict[bytes, int]]:
    """Find echoed WP-CLI password responses and the ranges that must stay together."""
    replacements, spans, waiting = [], [], {}
    if not _WP_PROMPT.search(data):
        return replacements, spans, waiting
    for line in re.finditer(rb"[^\n]+", data):
        start, end = line.span()
        source = _LOG_SOURCE_RE.match(data, start, end)
        name = source["source"] if source else b""
        body = source.end() if source else start
        prompt = _WP_PROMPT.match(data, start, end)
        if prompt:
            replacements.append((prompt.start("prompt"), end))
            spans.append((start, end))
            waiting.pop(name, None)
            if _WP_PROMPT_EMPTY_REPLY.fullmatch(data, prompt.end(), end):
                waiting[name] = start
        elif b"" in waiting and line[0].strip():
            # A bare reply may itself look like a service prefix.
            replacements.append((start, end))
            # It might also be unrelated output. Only an unprefixed
            # response can end a bare prompt without that ambiguity.
            if not name:
                spans.append((waiting.pop(b""), end))
            elif name in waiting and data[body:end].strip():
                spans.append((waiting.pop(name), end))
        elif name in waiting and data[body:end].strip():
            replacements.append((body, end))
            spans.append((waiting.pop(name), end))
    spans.extend((start, len(data)) for start in waiting.values())
    return replacements, spans, waiting


def _redact_wordpress_prompts(text: str) -> str:
    if "=<" not in text:
        return text
    data = text.encode("utf-8", "surrogatepass")
    replacements, _, _ = _wordpress_prompt_ranges(data)
    parts, cursor = [], 0
    for start, end in replacements:
        parts.extend((data[cursor:start], REDACTED.encode()))
        cursor = end
    return b"".join([*parts, data[cursor:]]).decode("utf-8", "surrogatepass")


def _split_url(value: str) -> tuple[SplitResult, str]:
    """The parts of one URL and its host with port. ``ValueError``: unreadable."""
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("not a readable URL")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    return parsed, f"{host}{port}"


def _redact_url_impl(value: str, *, shown_log: bool = False) -> str:
    parsed, netloc = _split_url(value)
    if parsed.username is not None or parsed.password is not None:
        netloc = f"{REDACTED}@{netloc}"
    query = []
    for name, item in parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=False):
        if _SENSITIVE_QUERY_NAME.search(name):
            query.append((name, REDACTED))
        else:
            query.append((name, _redact_text_impl(item, redact_urls=False, shown_log=shown_log)))
    return urlunsplit((parsed.scheme, netloc, parsed.path, urlencode(query), ""))


def redact_url(value: object) -> str:
    """Normalize one URL, returning a marker if it cannot be handled safely."""
    try:
        if not isinstance(value, str):
            return REDACTION_FAILED
        return _redact_url_impl(value)
    except Exception:
        return REDACTION_FAILED


# Nothing tells where a URL that cannot be parsed (``https://[host]/``) ends, so it
# is hidden with the rest of its line. The other rules still see that text first: a
# name before the URL can own it, and a name at the end of the line can own a value
# on the next one. Until then a control byte, which the text no longer holds, marks
# where the hidden part starts.
_HIDDEN = "\0"
_HIDDEN_LINE = re.compile(r"\x00[^\r\n]*")
_LINE_END = re.compile(r"[\r\n]|\Z")
# A URL whose host may still continue in the next chunk.
_OPEN_URL_HOST = re.compile(rb"(?i)https?://[^\s<>'\"/?#]*\Z")


def _redact_or_mark_url(match: "re.Match[str]", shown_log: bool) -> str:
    try:
        return _redact_url_impl(match.group(0), shown_log=shown_log)
    except Exception:
        return _HIDDEN + match.group(0)


def _marked(match: "re.Match[str]", shown: str) -> str:
    """``shown`` for ``match``, so that exactly the rest of a marked line is hidden.

    A mark in the last line of the match is kept. When the match began in a marked
    line and swallowed its line break, the break is put back.
    """
    found = match.group(0)
    if _HIDDEN in found.rpartition("\n")[2]:
        return shown + _HIDDEN
    if "\n" in found and "\n" not in shown:
        line_start = match.string.rfind("\n", 0, match.start()) + 1
        if match.string.find(_HIDDEN, line_start, match.end()) >= 0:
            return shown + "\n"
    return shown


def _hide_query(match: "re.Match[str]") -> str:
    """The quotes go with the value. A space ends the URL where they did, if needed.

    Not before the next ``&name=value``: it belongs to the same URL.
    """
    following = match.string[match.end():match.end() + 1]
    return match["before"] + REDACTED + ("" if following in "\r\n\t <>'\"&" else " ")


def _hide_keyed(match: "re.Match[str]") -> str:
    """Only the value is replaced. One without quotes gets them, so JSON stays valid."""
    quote = match["escape"] + (match["quote"] or match["key_quote"])
    if match["quote"]:
        return match.string[match.start():match.start("body")] + REDACTED + (quote if match["end"] else "")
    return match.string[match.start():match.start("value")] + quote + REDACTED + quote


def _hidden_ranges(text: str, exact_values: Iterable[str], hidden: bool) -> list[tuple[int, int]]:
    """Where ``_redact_text_impl`` hides ``text`` up to the end of a line.

    ``text`` holds no control bytes. ``hidden``: its first line is hidden from the start.
    """
    ranges = [(0, _LINE_END.search(text).start())] if hidden else []
    if "://" not in text:
        return ranges
    for value in sorted(set(exact_values), key=len, reverse=True):
        # The same length, so positions stay valid; the same effect on a URL as REDACTED.
        text = text.replace(value, "[" + "R" * (len(value) - 2) + "]" if len(value) > 1 else "[")
    for match in _URL.finditer(text):
        if ranges and match.start() < ranges[-1][1]:
            continue
        try:
            _split_url(match.group(0))
        except Exception:
            ranges.append((match.start(), _LINE_END.search(text, match.start()).start()))
    return ranges


def _redact_text_impl(value: str, *, exact_values: Iterable[str | bytes] = (),
                      redact_urls: bool = True, complete: bool = True,
                      shown_log: bool = False, hidden: bool = False) -> str:
    """Redact one text. ``complete=False``: more of the same text may follow.

    ``hidden``: the text continues a line whose rest must stay hidden.
    ``shown_log`` leaves harmless shapes of command output readable.
    """
    text = _redact_wordpress_prompts(_CONTROL.sub("", value))
    normalized: list[str] = []
    for item in exact_values:
        if isinstance(item, bytes):
            item = item.decode("utf-8", errors="replace")
        if not isinstance(item, str):
            raise RedactionError("exact redaction values must be text or bytes")
        if item:
            normalized.append(item)
    for item in sorted(set(normalized), key=len, reverse=True):
        text = text.replace(item, REDACTED)
    text = _QUOTED_QUERY.sub(lambda match: _marked(match, _hide_query(match)), text)
    if redact_urls:
        text = _URL.sub(lambda match: _redact_or_mark_url(match, shown_log), text)
    if hidden:
        text = _HIDDEN + text
    text = _AUTH_HEADER.sub(
        lambda match: _marked(match, f"{match.group('name')}: {REDACTED}"), text)
    text = _KEYED_VALUE.sub(lambda match: _marked(match, _hide_keyed(match)), text)
    assignment = _STRICT_ASSIGNMENT if not shown_log else _ASSIGNMENT if complete else _ASSIGNMENT_IN_STREAM
    text = assignment.sub(
        lambda match: _marked(match, f"{match.group('name')}{match.group('separator')}{match.group('quote') or ''}{REDACTED}{match.group('quote') or ''}"),
        text,
    )
    text = _BEARER.sub(lambda match: _marked(match, f"Bearer {REDACTED}"), text)
    text = (_PROVIDER_SECRET if shown_log else _STRICT_PROVIDER_SECRET).sub(
        lambda match: _marked(match, REDACTED), text)
    return _HIDDEN_LINE.sub(REDACTION_FAILED, text)


def redact_text(value: object, *, exact_values: Iterable[str | bytes] = (),
                shown_log: bool = False) -> str:
    """Redact text without ever returning raw input after an internal failure.

    ``shown_log`` is only for the text of a command or service log on its way to the
    reader: a few harmless shapes (``token: 200``) stay readable there. Never set it
    for a record, a message, a request or what a report says around a log.
    """
    try:
        if not isinstance(value, str):
            return REDACTION_FAILED
        return _redact_text_impl(value, exact_values=exact_values, shown_log=shown_log)
    except Exception:
        return REDACTION_FAILED


def is_credential_free(value: str) -> bool:
    """Whether the rules find nothing in ``value``.

    For an identifier, path or file that will be sent or stored. A runtime at an
    older revision applies the same rules, so accepting more here would fail
    halfway through a remote command.
    """
    try:
        return _redact_text_impl(value) == value and all(
            REDACTED in match[0] for match in _REFUSED_ASSIGNMENT.finditer(value))
    except Exception:
        return False


def _redact_stream_piece(data: bytes, exact_values: Iterable[str], *,
                         complete: bool = False, hidden: bool = False) -> bytes:
    """``redact_text`` for one piece of a streamed log."""
    try:
        return _redact_text_impl(data.decode("utf-8", errors="replace"),
                                 exact_values=exact_values, complete=complete,
                                 shown_log=True, hidden=hidden).encode()
    except Exception:
        return REDACTION_FAILED.encode()


def _redact_structure_impl(value: Any, *, exact_values: Iterable[str | bytes],
                           shown_log: bool, depth: int, seen: set[int]) -> Any:
    if depth > 32:
        return REDACTION_FAILED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_text_impl(value, exact_values=exact_values, shown_log=shown_log)
    if isinstance(value, bytes):
        return _redact_text_impl(value.decode("utf-8", errors="replace"), exact_values=exact_values,
                                 shown_log=shown_log)
    identity = id(value)
    if identity in seen:
        return REDACTION_FAILED
    if isinstance(value, BaseException):
        seen.add(identity)
        try:
            result: dict[str, Any] = {
                "type": type(value).__name__,
                "message": _redact_text_impl(str(value), exact_values=exact_values, shown_log=shown_log),
            }
            chained = value.__cause__ or (None if value.__suppress_context__ else value.__context__)
            if chained is not None:
                result["cause"] = _redact_structure_impl(
                    chained, exact_values=exact_values, shown_log=shown_log, depth=depth + 1, seen=seen,
                )
            return result
        finally:
            seen.remove(identity)
    if isinstance(value, Mapping):
        seen.add(identity)
        try:
            output = {}
            for key, item in value.items():
                safe_key = _redact_text_impl(str(key), exact_values=exact_values, shown_log=shown_log)
                output[safe_key] = (
                    REDACTED if _SENSITIVE_NAME.search(str(key)) else
                    _redact_structure_impl(item, exact_values=exact_values, shown_log=shown_log,
                                           depth=depth + 1, seen=seen)
                )
            return output
        finally:
            seen.remove(identity)
    if isinstance(value, (list, tuple, set, frozenset)):
        seen.add(identity)
        try:
            items = [
                _redact_structure_impl(item, exact_values=exact_values, shown_log=shown_log,
                                       depth=depth + 1, seen=seen)
                for item in value
            ]
            return tuple(items) if isinstance(value, tuple) else items
        finally:
            seen.remove(identity)
    return REDACTION_FAILED


def redact_structure(value: Any, *, exact_values: Iterable[str | bytes] = (),
                     shown_log: bool = False) -> Any:
    """Recursively sanitize JSON-like values and bounded exception chains.

    ``shown_log``: as in ``redact_text``, for a log line that holds JSON.
    """
    try:
        return _redact_structure_impl(value, exact_values=tuple(exact_values), shown_log=shown_log,
                                      depth=0, seen=set())
    except Exception:
        return REDACTION_FAILED


# Typed values that cannot carry a credential, even under a name such as
# SANDBOX_SECRET_CANARY_*: a digest-pinned OCI image reference, and a numeric
# UID/GID. Each is matched whole, so nothing else may ride along.
_PUBLIC_TYPED_ASSIGNMENT = re.compile(
    r"[A-Z][A-Z0-9_]{0,127}=[a-z0-9][a-z0-9.-]{0,252}(?::[0-9]{1,5})?"
    r"(?:/[a-z0-9][a-z0-9._-]{0,127}){1,8}@sha256:[0-9a-f]{64}"
    r"|[A-Z][A-Z0-9_]{0,123}_(?:UID|GID)=[0-9]{1,10}")


def argv_contains_credentials(argv: object) -> bool:
    """Return true when argv would persist recognizable credential material."""
    try:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
            return True
        items = list(argv)
        if any(not isinstance(item, str) for item in items):
            return True
        for index, item in enumerate(items):
            if _PUBLIC_TYPED_ASSIGNMENT.fullmatch(item):
                continue
            if _text_contains_credentials(item):
                return True
            if _SENSITIVE_FLAG.fullmatch(item) and index + 1 < len(items):
                return True
        return False
    except Exception:
        return True


def _text_contains_credentials(value: str) -> bool:
    """Classify credential syntax without treating URL normalization as removal."""
    if any(pattern.search(value) for pattern in (
        _AUTH_HEADER, _KEYED_VALUE, _REFUSED_ASSIGNMENT, _BEARER, _STRICT_PROVIDER_SECRET,
    )):
        return True
    for match in _URL.finditer(value):
        parsed = urlsplit(match.group(0))
        if parsed.username is not None or parsed.password is not None:
            return True
        if any(_SENSITIVE_QUERY_NAME.search(name) for name, _item in parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=False)):
            return True
    return False


_PRIVATE_KEY_MARKER = re.compile(r"(?i)BEGIN [A-Z0-9 ]*(?:PRIVATE )?KEY")

ARGV_CREDENTIAL_ALTERNATIVE = (
    "pass the value on stdin (for example --token-stdin), from a project-relative "
    "file, or through `sb secrets run`"
)


def _text_credential_classes(value: str) -> list[str]:
    classes = []
    if _AUTH_HEADER.search(value):
        classes.append("auth_header")
    if _KEYED_VALUE.search(value) or _REFUSED_ASSIGNMENT.search(value):
        classes.append("assignment")
    if _BEARER.search(value):
        classes.append("bearer")
    for match in _STRICT_PROVIDER_SECRET.finditer(value):
        classes.append("private_key" if _PRIVATE_KEY_MARKER.search(match.group(0))
                       else "token_prefix")
    for match in _URL.finditer(value):
        parsed = urlsplit(match.group(0))
        if parsed.username is not None or parsed.password is not None:
            classes.append("url_userinfo")
        if any(_SENSITIVE_QUERY_NAME.search(name) for name, _item in parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=False)):
            classes.append("url_query")
    return classes


def argv_credential_classes(argv: object) -> tuple[str, ...]:
    """Name the rule classes that make argv unsafe to persist.

    Only fixed class names are returned, never argv text. The result is empty
    exactly when ``argv_contains_credentials`` is false; when that check
    refuses for a reason no class explains, ``unclassified`` is returned.
    """
    refused = argv_contains_credentials(argv)
    if not refused:
        return ()
    classes: list[str] = []
    try:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
            classes.append("invalid_argv")
        else:
            items = list(argv)
            if any(not isinstance(item, str) for item in items):
                classes.append("invalid_argv")
            else:
                for index, item in enumerate(items):
                    if _PUBLIC_TYPED_ASSIGNMENT.fullmatch(item):
                        continue
                    classes.extend(_text_credential_classes(item))
                    if _SENSITIVE_FLAG.fullmatch(item) and index + 1 < len(items):
                        classes.append("sensitive_flag")
    except Exception:
        classes.append("unclassified")
    ordered = tuple(dict.fromkeys(classes))
    return ordered or ("unclassified",)


def argv_credential_hint(argv: object) -> str:
    """Refusal text naming the matched rule classes and the safe alternative."""
    classes = argv_credential_classes(argv) or ("unclassified",)
    return (
        "command arguments contain credential-like material and cannot be persisted "
        f"(rule: {', '.join(classes)}); {ARGV_CREDENTIAL_ALTERNATIVE}"
    )


class CredentialLikeArgv(ValueError):
    """The arguments look like they hold a credential; nothing was stored or run."""

    error_code = "credential_like_argv"
    retryable = False


def require_safe_argv(argv: object) -> None:
    if argv_contains_credentials(argv):
        raise CredentialLikeArgv(argv_credential_hint(argv))


def _open_credential(text: bytes) -> int | None:
    """Where a credential starts whose value or end is not in ``text`` yet."""
    found = [match.start() for pattern in (
        _PENDING_KEY, _PENDING_QUERY, _PENDING_OPEN_QUOTED_ASSIGNMENT, _AWAITING_CREDENTIAL_VALUE,
        _PENDING_CREDENTIAL_NAME, _PENDING_PRIVATE_KEY) if (match := pattern.search(text))]
    return min(found, default=None)


class _Clean:
    """``data`` without the control bytes ``redact_text`` strips first.

    Pending credentials are detected on ``text``, the representation the
    redaction patterns see, so a control byte inside a keyword or a PEM
    header cannot hide it. ``raw_offset`` maps a position in ``text`` back to
    the byte in ``data`` that holds that character.
    """

    def __init__(self, data: bytes) -> None:
        removed = [match.start() for match in _CONTROL_BYTES.finditer(data)]
        self.text = _CONTROL_BYTES.sub(b"", data) if removed else data
        # Position in ``text`` of the character after each removed byte.
        self._shifts = [offset - index for index, offset in enumerate(removed)]

    def raw_offset(self, position: int) -> int:
        return position + bisect_right(self._shifts, position)


def _open_private_key(text: bytes) -> "re.Match[bytes] | None":
    """The BEGIN line of a private key whose END has not arrived, after any complete key."""
    opened = _PRIVATE_KEY_OPEN.search(text)
    while opened is not None:
        end = _PRIVATE_KEY_END.search(text, opened.end())
        if end is None:
            return opened
        opened = _PRIVATE_KEY_OPEN.search(text, end.end())
    return None


class _CutSafety:
    """Decide whether ``data[:cut]`` can be redacted apart from the rest.

    A cut is unsafe when it splits an exact secret, or when a full credential
    match in ``data`` starts before it and continues past it (or runs to the
    end of ``data``, where the next chunk may extend it). The hidden rest of a
    line after an unreadable URL counts as one match. Matches are taken on
    the same control-stripped text ``redact_text`` sees. Cuts sit on character
    boundaries, so a prefix decodes to the characters it holds in that text.
    """

    def __init__(self, data: bytes, exact_bytes: tuple[bytes, ...],
                 prompt_spans: list[tuple[int, int]], hidden: bool = False) -> None:
        self._data = data
        self._exact_bytes = exact_bytes
        self._prompt_spans = prompt_spans
        self._hidden = hidden
        self._spans: list[tuple[int, int]] | None = None
        self._end = 0
        self._cut = len(data)
        self._position = 0

    def _text_position(self, cut: int) -> int:
        if self._spans is None:
            text = _CONTROL.sub("", self._data.decode("utf-8", errors="replace"))
            self._spans = [match.span() for pattern in _CUT_SPAN_PATTERNS
                           for match in pattern.finditer(text)]
            self._spans += _hidden_ranges(
                text, [raw.decode() for raw in self._exact_bytes], self._hidden)
            # An exact value whose bytes are split by a stripped control byte
            # appears whole only in the text ``redact_text`` sees. Without
            # control bytes the raw check in ``safe`` already covers it.
            stripped = _CONTROL_BYTES.search(self._data) is not None
            for raw in self._exact_bytes if stripped else ():
                value = raw.decode("utf-8", errors="replace")
                start = text.find(value)
                while len(value) > 1 and start >= 0:
                    self._spans.append((start, start + len(value)))
                    start = text.find(value, start + 1)
            self._end = self._position = len(text)
        low, high = sorted((cut, self._cut))
        delta = len(_CONTROL.sub("", self._data[low:high].decode("utf-8", errors="replace")))
        self._position += delta if cut > self._cut else -delta
        self._cut = cut
        return self._position

    def safe(self, cut: int) -> bool:
        if any(start < cut <= end for start, end in self._prompt_spans):
            return False
        for raw in self._exact_bytes:
            if len(raw) > 1 and self._data.find(
                    raw, max(0, cut - len(raw) + 1), cut + len(raw) - 1) >= 0:
                return False
        position = self._text_position(cut)
        return not any(start < position and (position < end or end == self._end)
                       for start, end in self._spans or ())


class StreamingRedactor:
    """Token-buffered redaction shared by child and durable output paths.

    The current lexical token and every suffix that could complete an exact
    secret are withheld across chunks. An overlong token is replaced rather
    than partially emitted, keeping malformed output fail-closed.
    """

    max_pending_bytes = 65_536
    # Past this many withheld bytes, try a delimiter cut so a long line keeps
    # streaming and each feed rescans only a short tail.
    flush_lookback_bytes = 4_096

    def __init__(self, secrets: Iterable[bytes | str] = ()) -> None:
        normalized = []
        for value in secrets:
            raw = value.encode() if isinstance(value, str) else value
            if not isinstance(raw, bytes) or not raw:
                raise RedactionError("redaction secrets must be non-empty bytes")
            normalized.append(raw.decode("utf-8", errors="replace"))
        self._exact_values = tuple(normalized)
        self._pending = bytearray()
        self._discarding = False
        # After an overlong open quoted assignment fails closed, discard
        # through its closing quote (or line break), never to the next
        # whitespace inside the quoted value.
        self._discard_quote: int | None = None
        self._discard_escaped = False
        # The discarded text began inside a quoted value, so what ends it is no name.
        self._discard_inside_value = False
        # After an overlong credential context whose value has not started
        # (``password = `` at the end of the withheld tail), the value may
        # open with a quote in the next chunk; skip leading horizontal
        # whitespace and, on a quote, discard through its closing quote.
        self._discard_awaiting_value = False
        self._discard_scheme_buf = bytearray()
        # After an overlong open private key block fails closed, discard
        # through its END line rather than to the next whitespace.
        self._discarding_key = False
        self._discard_tail = b""
        self._discard_prompt_line = False
        self._discard_prompt_stream = False
        # The withheld tail continues a line that is hidden up to its end.
        self._hidden_line = False
        self._fed = 0

    def feed(self, chunk: bytes, *, final: bool = False) -> bytes:
        if not isinstance(chunk, bytes):
            raise RedactionError("output chunk must be bytes")
        self._fed += len(chunk)
        if self._discard_prompt_stream:
            return b""
        if self._discard_prompt_line:
            _, newline, chunk = chunk.partition(b"\n")
            if not newline:
                return b""
            self._discard_prompt_line = False
            chunk = newline + chunk
        if self._discarding_key:
            window = self._discard_tail + chunk
            end = _PRIVATE_KEY_END.search(window)
            if end is None:
                self._discard_tail = b"" if final else window[-128:]
                self._discarding_key = not final
                return b""
            self._discarding_key = False
            self._discard_tail = b""
            chunk = window[end.end():]
        if self._discarding:
            boundary = None if final else self._discard_end(chunk)
            window = (self._discard_tail + chunk[:boundary])[-self.flush_lookback_bytes:]
            if boundary is None:
                self._discard_tail = window
                self._discarding = not final
                if final:
                    self._reset_discard()
                return b""
            self._discarding = False
            inside_value = self._discard_inside_value
            self._reset_discard()
            chunk = chunk[boundary:]
            # The discarded text may end inside a credential: then the rest of the line goes too.
            window = _VALUE_BEFORE_SPACE.sub(b"", _CONTROL_BYTES.sub(b"", window))
            start = None if inside_value else _open_credential(window)
            if start is not None:
                self._hidden_line = True
                chunk = window[start:] + chunk
        data = bytes(self._pending) + chunk
        self._pending.clear()
        if final:
            return self._emit(data, complete=True)
        # Retain the final non-whitespace token because it may be the prefix of
        # a provider token, assignment, or credential-bearing URL. Also retain
        # a complete credential context through its trailing horizontal
        # whitespace and partial value. Otherwise a split immediately after
        # ``Authorization: Bearer `` or ``token = `` could emit the context
        # before the next chunk makes the value recognizable. ``hard`` is the
        # earliest byte that must stay withheld whatever the line length.
        # Every check runs on the control-stripped text ``redact_text`` sees.
        clean = _Clean(data)
        text = clean.text
        hard = len(text)
        _, prompt_spans, waiting_prompts = _wordpress_prompt_ranges(text)
        line_start = text.rfind(b"\n") + 1
        if line_start < len(text) <= line_start + 512 and _WP_PROMPT_PREFIX.fullmatch(text, line_start):
            hard = line_start
        for start, end in prompt_spans:
            if end == len(text):
                hard = min(hard, start)
        context_start = max(text.rfind(item) for item in _CONTEXT_BREAKS) + 1
        awaiting_end = len(text.rstrip(b" \t\r\n"))
        awaiting_start = max(text.rfind(item, 0, awaiting_end) for item in _CONTEXT_BREAKS) + 1
        span_end = awaiting_end
        # If the current line holds only a single incomplete value token (no
        # horizontal whitespace after it), step back one line so a preceding
        # ``Bearer\n`` or ``password\n=\nBasic\n`` stays attached until complete.
        tail_seg = text[awaiting_start:span_end].strip(b" \t\r\n")
        if (awaiting_start > 0 and tail_seg
                and b" " not in tail_seg and b"\t" not in tail_seg
                and text[awaiting_end:] == b""):
            prev_end = len(text[:awaiting_start].rstrip(b" \t\r\n"))
            prev_start = max(text.rfind(item, 0, prev_end) for item in _CONTEXT_BREAKS) + 1
            prev_seg = text[prev_start:prev_end].strip(b" \t\r\n").lower()
            if (prev_seg.endswith((b"=", b":", b"bearer", b"basic"))
                    or prev_seg in (b"=", b":", b"bearer", b"basic")):
                span_end = prev_end
                awaiting_start = prev_start
        for _ in range(3):
            if awaiting_start <= 0:
                break
            segment = text[awaiting_start:span_end].strip(b" \t\r\n").lower()
            if not (segment in (b"=", b":", b"bearer", b"basic")
                    or segment.startswith((b"=", b":"))
                    or (segment.isalpha() and (b"bearer".startswith(segment)
                                               or b"basic".startswith(segment)))):
                break
            span_end = len(text[:awaiting_start].rstrip(b" \t\r\n"))
            awaiting_start = max(text.rfind(item, 0, span_end) for item in _CONTEXT_BREAKS) + 1
        open_quote = _PENDING_OPEN_QUOTED_ASSIGNMENT.search(text)
        for context in (
            _PENDING_CREDENTIAL_CONTEXT.search(text, min(context_start, awaiting_start)),
            _AWAITING_CREDENTIAL_VALUE.search(text, awaiting_start),
            _AWAITING_SCHEME_PREFIX.search(text, awaiting_start),
            _PENDING_CREDENTIAL_NAME.search(text, awaiting_start),
            open_quote,
            _PENDING_KEY.search(text),
            _PENDING_QUERY.search(text),
            _PENDING_PRIVATE_KEY.search(text),
        ):
            if context is not None:
                hard = min(hard, context.start())
        exact_bytes = tuple(secret.encode() for secret in self._exact_values)
        for raw in exact_bytes:
            for size in range(1, min(len(raw) - 1, len(text)) + 1):
                if text.endswith(raw[:size]):
                    hard = min(hard, len(text) - size)
        hidden_from = self._open_hidden_line(text)
        if hidden_from is not None:
            hard = min(hard, hidden_from)
        hard = clean.raw_offset(hard)
        safety = _CutSafety(data, exact_bytes, [
            (clean.raw_offset(start), clean.raw_offset(end)) for start, end in prompt_spans
        ], self._hidden_line)
        # Use the newest whitespace cut that no credential match or exact
        # value crosses. A whitespace boundary can cut a complete exact value,
        # or a header and its value, so step back until the cut is safe.
        spaces = data[:hard].translate(bytes.maketrans(b"\t\r\n", b"   "))
        keep_from = spaces.rfind(b" ") + 1
        while keep_from and not safety.safe(keep_from):
            keep_from = spaces.rfind(b" ", 0, keep_from - 1) + 1
        complete, pending = data[:keep_from], data[keep_from:]
        if len(pending) > self.flush_lookback_bytes:
            cut = self._overflow_cut(data, keep_from, hard, safety)
            if cut is not None:
                complete, pending = data[:cut], data[cut:]
        shown = self._emit(complete)
        if len(pending) > self.max_pending_bytes:
            pending_text = _Clean(pending).text
            if waiting_prompts:
                # An interleaved stream can exceed the buffer before the same
                # service answers. No later bytes can safely complete this record.
                self._discard_prompt_stream = True
            elif (hidden_from is not None or _OPEN_URL_HOST.search(pending_text)
                  or _PENDING_KEY.search(pending_text) or _PENDING_QUERY.search(pending_text)):
                self._hidden_line = True
                self._pending.extend(self._hidden_tail(pending, pending_text))
                return shown
            elif _open_private_key(pending_text) is not None:
                self._discarding_key = True
                self._discard_tail = pending[-128:]
            elif any(end == len(text) for _, end in prompt_spans):
                self._discard_prompt_line = True
            else:
                self._discarding = True
                self._discard_tail = pending[-self.flush_lookback_bytes:]
                if open_quote is not None:
                    # The withheld tail ends inside this quoted value.
                    self._discard_inside_value = True
                    self._discard_quote = open_quote.group("quote")[0]
                    self._discard_escaped = bool(open_quote.group("escape"))
                elif _AWAITING_CREDENTIAL_VALUE.search(pending_text) is not None:
                    # The withheld tail ends before the value starts.
                    self._discard_awaiting_value = True
                else:
                    scheme_match = _AWAITING_SCHEME_PREFIX.search(pending_text)
                    if scheme_match is not None:
                        self._discard_awaiting_value = True
                        self._discard_scheme_buf = bytearray(scheme_match.group("scheme").lower())
            self._hidden_line = False
            return shown + REDACTION_FAILED.encode()
        self._pending.extend(pending)
        return shown

    def _emit(self, data: bytes, *, complete: bool = False) -> bytes:
        if not data:
            return b""
        hidden, self._hidden_line = self._hidden_line, False
        return _redact_stream_piece(data, self._exact_values, complete=complete, hidden=hidden)

    def _open_hidden_line(self, text: bytes) -> int | None:
        """Where the last line of ``text`` starts to be hidden, if it is."""
        shown = text.decode("utf-8", errors="surrogateescape")
        ranges = _hidden_ranges(shown, self._exact_values, self._hidden_line)
        if not ranges or ranges[-1][1] != len(shown):
            return None
        return len(shown[:ranges[-1][0]].encode("utf-8", errors="surrogateescape"))

    def _hidden_tail(self, pending: bytes, text: bytes) -> bytes:
        """What an overlong hidden line must still keep: the start of a credential
        that may go on in the next line."""
        size = self.flush_lookback_bytes + max(
            (len(value.encode()) for value in self._exact_values), default=0)
        tail = pending[-size:]
        if _open_private_key(text) is not None:
            return b"-----BEGIN PRIVATE KEY----- " + tail
        space = b" " if text[-1:] in _CUT_WHITESPACE else b""
        for pattern, short in (
            (_PENDING_OPEN_QUOTED_ASSIGNMENT, b"token=%(quote)s%(escape)s"),
            # Any kept name will do; behind this one a number is hidden too.
            (_PENDING_KEY, b"password%(escape)s%(key_quote)s%(separator)s %(open)s"),
            (_AWAITING_CREDENTIAL_VALUE, b"token= "),
            (_AWAITING_SCHEME_PREFIX, b"token= %(scheme)s"),
            (_PENDING_CREDENTIAL_NAME, b"token" + space),
        ):
            context = pattern.search(text)
            if context is not None and context.start() < len(text) - size:
                # A name or a gap longer than the tail: keep its meaning only.
                return short % {key.encode(): value for key, value in context.groupdict(b"").items()}
        return tail

    def _reset_discard(self) -> None:
        self._discard_quote, self._discard_escaped = None, False
        self._discard_inside_value = False
        self._discard_tail = b""
        self._discard_awaiting_value = False
        self._discard_scheme_buf.clear()

    def _discard_end(self, chunk: bytes) -> int | None:
        """Offset just past the byte that ends the discarded value, if any."""
        position = 0
        while self._discard_awaiting_value:
            if not self._discard_scheme_buf:
                start = _AWAITED_VALUE_START.search(chunk, position)
                if start is None:
                    return None
                position = start.start()
                first = chunk[position]
                if first in _QUOTED_VALUE_STOPS:
                    self._discard_awaiting_value = False
                    self._discard_quote = first
                    position += 1
                    break
            # Support a ``Bearer`` or ``Basic`` scheme word before a quoted or
            # unquoted credential value, even when split across chunks,
            # followed by a newline, or interleaved with stripped control bytes.
            matched_scheme = False
            while position < len(chunk):
                byte = chunk[position]
                if byte < 0x20 and byte not in (0x09, 0x0a, 0x0d) or byte == 0x7f:
                    position += 1
                    continue
                lower = bytes([byte]).lower()
                if lower.isalpha():
                    candidate = bytes(self._discard_scheme_buf) + lower
                    if b"bearer".startswith(candidate) or b"basic".startswith(candidate):
                        self._discard_scheme_buf.extend(lower)
                        position += 1
                        continue
                if bytes(self._discard_scheme_buf) in (b"bearer", b"basic") and byte in (0x20, 0x09, 0x0a, 0x0d):
                    self._discard_scheme_buf.clear()
                    position += 1
                    matched_scheme = True
                break
            else:
                return None
            if matched_scheme:
                continue
            self._discard_awaiting_value = False
            self._discard_scheme_buf.clear()
            break
        quote = self._discard_quote
        if quote is None:
            # Stop only at real ASCII whitespace that redact_text preserves;
            # stripped control bytes such as \x0b/\x0c/\x1c-\x1f are part of
            # the same unquoted value in whole-buffer redaction.
            boundary = next(
                (index for index, item in enumerate(chunk[position:], position)
                 if item in (0x20, 0x09, 0x0a, 0x0d)), None,
            )
            return None if boundary is None else boundary + 1
        while True:
            if self._discard_escaped:
                # Control bytes are stripped before matching, so the escaped
                # byte is the next one that is not a control byte.
                escaped = _NOT_CONTROL_BYTE.search(chunk, position)
                if escaped is None:
                    return None
                self._discard_escaped = False
                position = escaped.end()
                if chunk[escaped.start()] == 0x0a:
                    # A backslash cannot escape a line feed; the value ends.
                    return position
                continue
            stop = _QUOTED_VALUE_STOPS[quote].search(chunk, position)
            if stop is None:
                return None
            position = stop.end()
            if chunk[stop.start()] != 0x5c:
                return position
            self._discard_escaped = True

    def _overflow_cut(self, data: bytes, keep_from: int, hard: int,
                      safety: "_CutSafety") -> int | None:
        """Find a safe flush point inside a long withheld line.

        Long single-line output (minified JSON, test reporter summaries) has
        no whitespace to flush at. A cut directly after a ``_FLUSH_DELIMITER``
        byte is used only when it is past ``keep_from``, not past any hard
        retention point, leaves at most ``max_pending_bytes`` withheld and is
        safe for ``_CutSafety``. Only the newest candidates are tried; when
        none qualifies, the caller keeps withholding and, past the limit,
        emits the fail-closed ``[REDACTION_FAILED]`` marker.
        """
        lowest = max(keep_from + 1, len(data) - self.max_pending_bytes)
        if hard < lowest:
            return None
        candidates = [match.end() for match in _FLUSH_DELIMITER.finditer(
            data, lowest - 1, min(hard, len(data)))][-_MAX_FLUSH_CANDIDATES:]
        for cut in reversed(candidates):
            if safety.safe(cut):
                return cut
        return None

    def finish(self) -> bytes:
        return self.feed(b"", final=True)

    @property
    def consumed_bytes(self) -> int:
        """Input bytes already emitted (redacted) or discarded.

        Everything fed before this offset has been accounted for and will
        never be emitted later; only the withheld tail is still pending. The
        session display uses it to align redacted output with its input.
        """
        return self._fed - len(self._pending)


__all__ = [
    "REDACTED", "REDACTION_FAILED", "CredentialLikeArgv", "RedactionError", "StreamingRedactor",
    "ARGV_CREDENTIAL_ALTERNATIVE", "argv_contains_credentials",
    "argv_credential_classes", "argv_credential_hint", "is_credential_free",
    "redact_structure", "redact_text", "redact_url", "require_safe_argv",
]
