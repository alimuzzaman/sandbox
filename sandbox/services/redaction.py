"""Shared fail-closed redaction for public and durable Sandbox output.

Detection is syntactic plus exact-match. Arbitrarily transformed or encoded
output remains outside the guarantee and must not be described as safe.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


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


def _assignment(line_end: str) -> "re.Pattern[str]":
    """The assignment rule, minus shapes that cannot hold a credential.

    Both exemptions are lookaheads, so a skipped name consumes nothing and
    everything after it is still scanned. ``line_end`` decides what proves
    that the value ends there: streamed text that may continue needs a real
    line break, because ``token: 200`` could still become a longer value.

    1. A status: up to three digits, up to two letters, or one fixed word,
       alone at the end of its line. Not for a name that suggests a value a
       person chose (password, PIN, cookie, login header): those can be short.
    2. A ruler (``=====``) or banner (``===END file===``, ``=== title ===``)
       on a line after the name, where ``=`` starts no assignment.
    """
    status = (
        r"(?![A-Za-z0-9_-]*?(?:pass|pwd|cookie|credential|authorization|basic[_-]?auth|"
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
        r"(?P<separator>\s*[=:]\s*)(?:bearer\s+|basic\s+)?"
        r"(?:(?P<quote>[\"'])(?P<quoted_value>(?:[^\"'\r\n\\]|\\.)*)(?P=quote)|(?P<value>[^\s,;&\]\[\}\{\"\']+))"
    )


_SENSITIVE_NAME = re.compile(
    r"(?i)(?:authorization|cookie|credential|password|passphrase|secret|token|"
    r"api[_-]?key|private[_-]?key|basic[_-]?auth|access[_-]?key(?:[_-]?id)?)s?$"
)
_ASSIGNMENT = _assignment(r"(?:[\r\n]|\Z)")
# For a piece of a stream: its end does not prove that a value is complete.
_ASSIGNMENT_IN_STREAM = _assignment(r"[\r\n]")
_AUTH_HEADER = re.compile(
    r"(?i)\b(?P<name>authorization)\s*:\s*(?:bearer|basic)\s+[^\s,;]+"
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
# part of a path, so the run must be longer than such a path would be.
_NOT_IN_BASE64 = _not_after_base64(64, "[A-Za-z0-9+]") + _not_after_base64(256, "/")
# ``sk-`` that ends one of these whole English words starts no key when the rest
# is a plain slug: three or more short lower-case words or numbers
# (``task-fix-the-login-page``). A backslash or ``%`` before the word may be an
# escape, so it never exempts.
_NOT_IN_SLUG = (
    r"(?!(?<=(?<![A-Za-z0-9\\%])(?:ta|di|ri|de|ma))"
    r"(?-i:sk(?:[-_](?:[a-z]{1,15}|[0-9]{1,4})(?![A-Za-z0-9])){3,}(?![_-])))"
)
_PROVIDER_SECRET = re.compile(
    r"(?i)(?:"
    r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"sk_(?:live|test)_[A-Za-z0-9]{12,}|rk_(?:live|test)_[A-Za-z0-9]{12,}|"
    r"pk_(?:live|test)_[A-Za-z0-9]{12,}|(?=sk-)" + _NOT_IN_SLUG + r"sk-(?:proj-)?[A-Za-z0-9_-]{20,}|"
    r"(?:xoxe\.)?xox[baprs]-[A-Za-z0-9-]{12,}|"
    r"(?=AKIA|ASIA|AIza|1//)" + _NOT_IN_BASE64 +
    r"(?:(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|1//[0-9A-Za-z._-]{12,})|"
    r"FwoGZXIvYXdz[A-Za-z0-9+/=]{20,}|"
    r"ya29\.[0-9A-Za-z._-]{12,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----"
    r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----|[\s\S]*)|"
    r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----|"
    r"BEGIN (?:RSA|OPENSSH|EC|DSA|PGP|PRIVATE) KEY"
    r")"
)
_URL = re.compile(r"(?i)\bhttps?://[^\s<>'\"]+")
_SENSITIVE_QUERY_NAME = re.compile(
    r"(?i)(?:^sandbox_autologin$|(?:access[_-]?token|auth|authorization|credential|key|"
    r"password|passphrase|secret|signature|sig|token|api[_-]?key)s?$)"
)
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
_CUT_SPAN_PATTERNS = (_URL, _AUTH_HEADER, _ASSIGNMENT_IN_STREAM, _BEARER, _PROVIDER_SECRET)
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


def _redact_url_impl(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return REDACTION_FAILED
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        return REDACTION_FAILED
    netloc = f"{host}{port}"
    if parsed.username is not None or parsed.password is not None:
        netloc = f"{REDACTED}@{netloc}"
    query = []
    for name, item in parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=False):
        if _SENSITIVE_QUERY_NAME.search(name):
            query.append((name, REDACTED))
        else:
            query.append((name, _redact_text_impl(item, redact_urls=False)))
    return urlunsplit((parsed.scheme, netloc, parsed.path, urlencode(query), ""))


def redact_url(value: object) -> str:
    """Normalize one URL, returning a marker if it cannot be handled safely."""
    try:
        if not isinstance(value, str):
            return REDACTION_FAILED
        return _redact_url_impl(value)
    except Exception:
        return REDACTION_FAILED


def _redact_text_impl(value: str, *, exact_values: Iterable[str | bytes] = (),
                      redact_urls: bool = True, complete: bool = True) -> str:
    """Redact one text. ``complete=False``: more of the same text may follow."""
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
    if redact_urls:
        # A URL that cannot be parsed (``https://[host]/``) is replaced alone;
        # the text around it goes through every other rule as usual.
        text = _URL.sub(lambda match: redact_url(match.group(0)), text)
    text = _AUTH_HEADER.sub(lambda match: f"{match.group('name')}: {REDACTED}", text)
    text = (_ASSIGNMENT if complete else _ASSIGNMENT_IN_STREAM).sub(
        lambda match: f"{match.group('name')}{match.group('separator')}{match.group('quote') or ''}{REDACTED}{match.group('quote') or ''}",
        text,
    )
    text = _BEARER.sub(f"Bearer {REDACTED}", text)
    return _PROVIDER_SECRET.sub(REDACTED, text)


def redact_text(value: object, *, exact_values: Iterable[str | bytes] = ()) -> str:
    """Redact text without ever returning raw input after an internal failure."""
    try:
        if not isinstance(value, str):
            return REDACTION_FAILED
        return _redact_text_impl(value, exact_values=exact_values)
    except Exception:
        return REDACTION_FAILED


def _redact_stream_piece(data: bytes, exact_values: Iterable[str]) -> bytes:
    """``redact_text`` for output whose next bytes have not arrived yet."""
    try:
        return _redact_text_impl(data.decode("utf-8", errors="replace"),
                                 exact_values=exact_values, complete=False).encode()
    except Exception:
        return REDACTION_FAILED.encode()


def _redact_structure_impl(value: Any, *, exact_values: Iterable[str | bytes],
                           depth: int, seen: set[int]) -> Any:
    if depth > 32:
        return REDACTION_FAILED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_text_impl(value, exact_values=exact_values)
    if isinstance(value, bytes):
        return _redact_text_impl(value.decode("utf-8", errors="replace"), exact_values=exact_values)
    identity = id(value)
    if identity in seen:
        return REDACTION_FAILED
    if isinstance(value, BaseException):
        seen.add(identity)
        try:
            result: dict[str, Any] = {
                "type": type(value).__name__,
                "message": _redact_text_impl(str(value), exact_values=exact_values),
            }
            chained = value.__cause__ or (None if value.__suppress_context__ else value.__context__)
            if chained is not None:
                result["cause"] = _redact_structure_impl(
                    chained, exact_values=exact_values, depth=depth + 1, seen=seen,
                )
            return result
        finally:
            seen.remove(identity)
    if isinstance(value, Mapping):
        seen.add(identity)
        try:
            output = {}
            for key, item in value.items():
                safe_key = _redact_text_impl(str(key), exact_values=exact_values)
                output[safe_key] = (
                    REDACTED if _SENSITIVE_NAME.search(str(key)) else
                    _redact_structure_impl(item, exact_values=exact_values, depth=depth + 1, seen=seen)
                )
            return output
        finally:
            seen.remove(identity)
    if isinstance(value, (list, tuple, set, frozenset)):
        seen.add(identity)
        try:
            items = [
                _redact_structure_impl(item, exact_values=exact_values, depth=depth + 1, seen=seen)
                for item in value
            ]
            return tuple(items) if isinstance(value, tuple) else items
        finally:
            seen.remove(identity)
    return REDACTION_FAILED


def redact_structure(value: Any, *, exact_values: Iterable[str | bytes] = ()) -> Any:
    """Recursively sanitize JSON-like values and bounded exception chains."""
    try:
        return _redact_structure_impl(value, exact_values=tuple(exact_values), depth=0, seen=set())
    except Exception:
        return REDACTION_FAILED


# Typed values that cannot carry a credential, even under a name such as
# SANDBOX_SECRET_CANARY_*: a digest-pinned OCI image reference, and a numeric
# UID/GID. Each is matched whole, so nothing else may ride along.
_PUBLIC_TYPED_ASSIGNMENT = re.compile(
    r"[A-Z][A-Z0-9_]{0,127}=[a-z0-9][a-z0-9.-]{0,252}(?::[0-9]{1,5})?"
    r"(?:/[a-z0-9][a-z0-9._-]{0,127}){1,8}@sha256:[0-9a-f]{64}"
    r"|[A-Z][A-Z0-9_]{0,123}_(?:UID|GID)=[0-9]{1,10}")


# ``sb secrets run --secret KEY=DEST`` names a stored key and a child environment
# variable. DEST must read as a name: words of capital letters joined by ``_``,
# each with at most four digits after it, or a repeat of KEY.
_SECRET_BINDING = re.compile(
    r"(?P<key>[A-Z_][A-Z0-9_]{0,127})="
    r"(?:(?P=key)|(?=[^_]*_)(?=[A-Z0-9_]{1,64}\Z)[A-Z]{1,24}[0-9]{0,4}"
    r"(?:_(?:[A-Z]{1,24}[0-9]{0,4}|[0-9]{1,4}))+)")


def _secret_binding_flags(items: Sequence[str]) -> frozenset[int]:
    """Indexes of ``--secret`` flags whose next item is a name-to-name binding.

    Only options of ``sb secrets run`` itself count, so the search stops at the
    ``--`` before its child command.
    """
    flags: set[int] = set()
    for start in range(len(items) - 2):
        if (items[start].rsplit("/", 1)[-1] not in ("sb", "sandbox")
                or items[start + 1:start + 3] != ["secrets", "run"]):
            continue
        for index in range(start + 3, len(items) - 1):
            if items[index] == "--":
                break
            if items[index] == "--secret" and _SECRET_BINDING.fullmatch(items[index + 1]):
                flags.add(index)
    return frozenset(flags)


def argv_contains_credentials(argv: object) -> bool:
    """Return true when argv would persist recognizable credential material."""
    try:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
            return True
        items = list(argv)
        if any(not isinstance(item, str) for item in items):
            return True
        bindings = _secret_binding_flags(items)
        for index, item in enumerate(items):
            if _PUBLIC_TYPED_ASSIGNMENT.fullmatch(item):
                continue
            if _text_contains_credentials(item, binding=index - 1 in bindings):
                return True
            if _SENSITIVE_FLAG.fullmatch(item) and index + 1 < len(items) and index not in bindings:
                return True
        return False
    except Exception:
        return True


def _text_contains_credentials(value: str, *, binding: bool = False) -> bool:
    """Classify credential syntax without treating URL normalization as removal.

    ``binding`` skips only the assignment rule, for a ``--secret`` name pair.
    """
    if any(pattern.search(value) for pattern in (
        _AUTH_HEADER, *(() if binding else (_ASSIGNMENT,)), _BEARER, _PROVIDER_SECRET,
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


def _text_credential_findings(value: str, *, binding: bool = False) -> list[tuple[str, int]]:
    """Every matched rule class with the offset of its match."""
    found = []
    rules = (("auth_header", _AUTH_HEADER), ("assignment", _ASSIGNMENT), ("bearer", _BEARER))
    for name, pattern in rules:
        if name == "assignment" and binding:
            continue
        match = pattern.search(value)
        if match:
            found.append((name, match.start()))
    for match in _PROVIDER_SECRET.finditer(value):
        found.append(("private_key" if _PRIVATE_KEY_MARKER.search(match.group(0))
                      else "token_prefix", match.start()))
    for match in _URL.finditer(value):
        try:
            parsed = urlsplit(match.group(0))
        except ValueError:
            found.append(("url_unreadable", match.start()))
            continue
        if parsed.username is not None or parsed.password is not None:
            found.append(("url_userinfo", match.start()))
        if any(_SENSITIVE_QUERY_NAME.search(name) for name, _item in parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=False)):
            found.append(("url_query", match.start()))
    return found


def _argv_credential_findings(argv: object) -> list[tuple[str, str]]:
    """Matched rule classes and where each matched, never what it matched."""
    if not argv_contains_credentials(argv):
        return []
    found: list[tuple[str, str]] = []
    try:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
            return [("invalid_argv", "")]
        items = list(argv)
        if any(not isinstance(item, str) for item in items):
            return [("invalid_argv", "")]
        bindings = _secret_binding_flags(items)
        for index, item in enumerate(items):
            if _PUBLIC_TYPED_ASSIGNMENT.fullmatch(item):
                continue
            for name, offset in _text_credential_findings(item, binding=index - 1 in bindings):
                place = f"argv[{index}]"
                if "\n" in item:
                    place += f" line {item.count(chr(10), 0, offset) + 1}"
                found.append((name, place))
            if (_SENSITIVE_FLAG.fullmatch(item) and index + 1 < len(items)
                    and index not in bindings):
                found.append(("sensitive_flag", f"argv[{index}]"))
    except Exception:
        found.append(("unclassified", ""))
    return list(dict.fromkeys(found)) or [("unclassified", "")]


def argv_credential_classes(argv: object) -> tuple[str, ...]:
    """Name the rule classes that make argv unsafe to persist.

    Only fixed class names are returned, never argv text. The result is empty
    exactly when ``argv_contains_credentials`` is false; when that check
    refuses for a reason no class explains, ``unclassified`` is returned.
    """
    return tuple(dict.fromkeys(name for name, _place in _argv_credential_findings(argv)))


_MAX_HINT_FINDINGS = 5


def argv_credential_locations(argv: object) -> str:
    """``rule: assignment in argv[2] line 3``: rules and positions, never argv text."""
    found = _argv_credential_findings(argv) or [("unclassified", "")]
    shown = [f"{name} in {place}" if place else name
             for name, place in found[:_MAX_HINT_FINDINGS]]
    if len(found) > _MAX_HINT_FINDINGS:
        shown.append(f"{len(found) - _MAX_HINT_FINDINGS} more")
    start = "; argv[0] is the command" if any(place for _name, place in found) else ""
    return f"rule: {', '.join(shown)}{start}"


def argv_credential_hint(argv: object) -> str:
    """Refusal text naming the matched rules, their arguments and the safe alternative."""
    return (
        "command arguments contain credential-like material and cannot be persisted "
        f"({argv_credential_locations(argv)}); {ARGV_CREDENTIAL_ALTERNATIVE}"
    )


def require_safe_argv(argv: object) -> None:
    if argv_contains_credentials(argv):
        raise ValueError(argv_credential_hint(argv))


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


class _CutSafety:
    """Decide whether ``data[:cut]`` can be redacted apart from the rest.

    A cut is unsafe when it splits an exact secret, or when a full credential
    match in ``data`` starts before it and continues past it (or runs to the
    end of ``data``, where the next chunk may extend it). Matches are taken on
    the same control-stripped text ``redact_text`` sees. Cuts sit on character
    boundaries, so a prefix decodes to the characters it holds in that text.
    """

    def __init__(self, data: bytes, exact_bytes: tuple[bytes, ...],
                 prompt_spans: list[tuple[int, int]]) -> None:
        self._data = data
        self._exact_bytes = exact_bytes
        self._prompt_spans = prompt_spans
        self._spans: list[tuple[int, int]] | None = None
        self._end = 0
        self._cut = len(data)
        self._position = 0

    def _text_position(self, cut: int) -> int:
        if self._spans is None:
            text = _CONTROL.sub("", self._data.decode("utf-8", errors="replace"))
            self._spans = [match.span() for pattern in _CUT_SPAN_PATTERNS
                           for match in pattern.finditer(text)]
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
            if boundary is None:
                self._discarding = not final
                if final:
                    self._reset_discard()
                return b""
            self._discarding = False
            self._reset_discard()
            chunk = chunk[boundary:]
        data = bytes(self._pending) + chunk
        self._pending.clear()
        if final:
            return redact_text(
                data.decode("utf-8", errors="replace"), exact_values=self._exact_values,
            ).encode()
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
            _PENDING_PRIVATE_KEY.search(text),
        ):
            if context is not None:
                hard = min(hard, context.start())
        exact_bytes = tuple(secret.encode() for secret in self._exact_values)
        for raw in exact_bytes:
            for size in range(1, min(len(raw) - 1, len(text)) + 1):
                if text.endswith(raw[:size]):
                    hard = min(hard, len(text) - size)
        hard = clean.raw_offset(hard)
        safety = _CutSafety(data, exact_bytes, [
            (clean.raw_offset(start), clean.raw_offset(end)) for start, end in prompt_spans
        ])
        # Use the newest whitespace cut that no credential match or exact
        # value crosses. A whitespace boundary can cut a complete exact value,
        # or a header and its value, so step back until the cut is safe.
        keep_from = min(max(data.rfind(item) for item in _CUT_WHITESPACE) + 1, hard)
        while keep_from and not safety.safe(keep_from):
            keep_from = max(data.rfind(item, 0, keep_from - 1) for item in _CUT_WHITESPACE) + 1
        complete, pending = data[:keep_from], data[keep_from:]
        if len(pending) > self.flush_lookback_bytes:
            cut = self._overflow_cut(data, keep_from, hard, safety)
            if cut is not None:
                complete, pending = data[:cut], data[cut:]
        if len(pending) > self.max_pending_bytes:
            pending_text = _Clean(pending).text
            opened = _PRIVATE_KEY_OPEN.search(pending_text)
            if waiting_prompts:
                # An interleaved stream can exceed the buffer before the same
                # service answers. No later bytes can safely complete this record.
                self._discard_prompt_stream = True
            elif opened is not None and _PRIVATE_KEY_END.search(pending_text, opened.end()) is None:
                self._discarding_key = True
                self._discard_tail = pending[-128:]
            elif any(end == len(text) for _, end in prompt_spans):
                self._discard_prompt_line = True
            else:
                self._discarding = True
                if open_quote is not None:
                    # The withheld tail ends inside this quoted value.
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
            return _redact_stream_piece(complete, self._exact_values) + REDACTION_FAILED.encode()
        self._pending.extend(pending)
        return _redact_stream_piece(complete, self._exact_values)

    def _reset_discard(self) -> None:
        self._discard_quote, self._discard_escaped = None, False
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
    "REDACTED", "REDACTION_FAILED", "RedactionError", "StreamingRedactor",
    "ARGV_CREDENTIAL_ALTERNATIVE", "argv_contains_credentials",
    "argv_credential_classes", "argv_credential_hint", "argv_credential_locations", "redact_structure", "redact_text", "redact_url",
    "require_safe_argv",
]
