"""Fail-closed common authority checks for server configuration fragments."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from sandbox.config.server_config import (
    CACHE_AUTHORITY, PLUGIN_RULES_AUTHORITY, normalize_cache_status_header,
)
from sandbox.services.redaction import REDACTION_FAILED, redact_text

from .input import MAX_FRAGMENT_BYTES


AUTHORITY = CACHE_AUTHORITY
COMMON_POLICY_REVISION = "wordpress-cache-v1/common/2"
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}\Z")
_SENSITIVE_NAME = re.compile(
    r"(?:authorization|cookie|credential|password|passphrase|secret|token|"
    r"api-?key|private-?key|access-?key)(?:s)?\Z",
    re.IGNORECASE,
)
_FORBIDDEN_TEXT = (
    re.compile(r"(?i)(?:\.\./|/etc/|/proc/|/sys/|/dev/|/var/(?!www/[^\s;]*/wp-content/uploads/))"),
    re.compile(r"(?i)/(?:wp-admin(?:/|\b)|wp-login\.php\b|wp-json(?:/|\b)|sandbox[-_/])"),
    re.compile(r"(?i)\b(?:authorization|set-cookie|proxy-authorization)\b"),
    re.compile(r"(?i)\bhttps?://"),
)
_FORBIDDEN_DIRECTIVES = frozenset({
    "chroot", "daemon", "docroot", "error_log", "exec", "fastcgi_pass",
    "grpc_pass", "group", "import", "include", "listen", "load_module", "pid",
    "proxy_pass", "return", "root", "scgi_pass", "server", "ssl_certificate",
    "ssl_certificate_key", "system", "user", "uwsgi_pass", "vhroot",
    "worker_processes",
})
_COMMON_DIRECTIVES = frozenset({
    "access_log", "add_header", "allowbrowse", "cache", "cachecontrol",
    "cachekeymodify", "cachelookup", "context", "enable", "expires", "header",
    "if", "internal", "location", "rewrite", "rewritecond", "rewriterule", "set",
})
_DIRECTIVE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(frozen=True)
class _NativeStatement:
    tokens: tuple[str, ...]
    contexts: tuple[tuple[str, ...], ...]
    opens_block: bool


def _digest(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def validate_fragment_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("fragment_name_invalid")
    if _SENSITIVE_NAME.search(name) or redact_text(f"{name}=synthetic") != f"{name}=synthetic":
        raise ValueError("fragment_secret_like_input")
    return name


def validate_fragment_bytes(payload: bytes) -> str:
    if not isinstance(payload, bytes):
        raise ValueError("fragment_content_invalid")
    if not payload:
        raise ValueError("fragment_source_empty")
    if len(payload) > MAX_FRAGMENT_BYTES:
        raise ValueError("fragment_source_too_large")
    if payload.startswith(b"\xef\xbb\xbf"):
        raise ValueError("fragment_content_invalid")
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("fragment_content_invalid") from None
    if any(
        (ord(character) < 32 and character not in "\t\n\r")
        or 127 <= ord(character) <= 159
        for character in text
    ):
        raise ValueError("fragment_content_invalid")
    quote: str | None = None
    escaped = False
    comment = False
    for character in text:
        if comment:
            if character in "\r\n":
                comment = False
            continue
        if quote is None and character == "#":
            comment = True
            continue
        if escaped:
            escaped = False
            continue
        if character == "\\":
            escaped = True
            continue
        if character in {"'", '"'}:
            if quote is None:
                quote = character
            elif quote == character:
                quote = None
    if quote is not None or escaped:
        raise ValueError("fragment_content_invalid")
    redacted = redact_text(text)
    if redacted == REDACTION_FAILED or redacted != text:
        raise ValueError("fragment_secret_like_input")
    return text


def _native_statements(
    text: str, *, newline_ends_statement: bool = True,
) -> tuple[_NativeStatement, ...]:
    """Parse directive boundaries and retain a balanced enclosing-block stack.

    OpenLiteSpeed ends a statement at a newline. nginx ends one only at ``;``
    or a block brace, so its multi-line directives (``gzip_types``) parse with
    ``newline_ends_statement=False``.
    """
    statements: list[_NativeStatement] = []
    statement: list[str] = []
    contexts: list[tuple[str, ...]] = []
    token: list[str] = []
    quote: str | None = None
    escaped = False
    comment = False
    index = 0

    def finish_token() -> None:
        if token:
            statement.append("".join(token))
            token.clear()

    def finish_statement(*, opens_block: bool = False) -> None:
        finish_token()
        if not statement:
            if opens_block:
                raise ValueError("authority_syntax_invalid")
            return
        tokens = tuple(statement)
        statements.append(_NativeStatement(tokens, tuple(contexts), opens_block))
        statement.clear()
        if opens_block:
            contexts.append(tokens)

    while index < len(text):
        character = text[index]
        if comment:
            if character in "\r\n":
                comment = False
                if newline_ends_statement:
                    finish_statement()
            index += 1
            continue
        if escaped:
            token.append(character)
            escaped = False
            index += 1
            continue
        if character == "\\":
            escaped = True
            token.append(character)
            index += 1
            continue
        if quote is not None:
            token.append(character)
            if character == quote:
                quote = None
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            token.append(character)
            index += 1
            continue
        if character == "#":
            comment = True
            if newline_ends_statement:
                finish_statement()
            else:
                finish_token()
            index += 1
            continue
        if character == "%" and index + 1 < len(text) and text[index + 1] == "{":
            end = text.find("}", index + 2)
            if end < 0:
                raise ValueError("authority_syntax_invalid")
            token.append(text[index:end + 1])
            index = end + 1
            continue
        if character.isspace():
            finish_token()
            if character in "\r\n" and newline_ends_statement:
                finish_statement()
            index += 1
            continue
        if character == ";":
            finish_statement()
            index += 1
            continue
        if character == "{":
            finish_statement(opens_block=True)
            index += 1
            continue
        if character == "}":
            finish_statement()
            if not contexts:
                raise ValueError("authority_syntax_invalid")
            contexts.pop()
            index += 1
            continue
        token.append(character)
        index += 1
    if quote is not None or escaped:
        raise ValueError("authority_syntax_invalid")
    finish_token()
    if statement and not newline_ends_statement:
        raise ValueError("authority_syntax_invalid")
    finish_statement()
    if contexts:
        raise ValueError("authority_syntax_invalid")
    return tuple(statements)


def _cache_path(value: str, *, document_root: bool = False) -> bool:
    candidate = value.strip("()")
    if any(marker in candidate for marker in ("..", "\\", "'", '"', "%")):
        return False
    if document_root and candidate.startswith("$document_root/"):
        candidate = candidate.removeprefix("$document_root/")
    else:
        if "$" in candidate:
            return False
        candidate = candidate.lstrip("/")
    return candidate == "wp-content/cache" or candidate.startswith("wp-content/cache/")


def _validate_statement_scope(item: _NativeStatement, *, server_type: str) -> None:
    statement = item.tokens
    directive = statement[0].lower()
    context_names = tuple(context[0].lower() for context in item.contexts)
    if len(context_names) > 1:
        raise ValueError("authority_scope_forbidden")

    block_directives = (
        {"if", "location"} if server_type == "nginx" else {"rewrite", "context"}
    )
    if item.opens_block != (directive in block_directives):
        raise ValueError("authority_scope_forbidden")

    if directive == "location":
        if (
            server_type != "nginx"
            or context_names
            or len(statement) != 3
            or statement[1] != "^~"
            or not _cache_path(statement[2])
        ):
            raise ValueError("authority_scope_forbidden")
        return
    if directive == "context":
        if (
            server_type != "litespeed"
            or context_names
            or len(statement) != 2
            or not _cache_path(statement[1])
        ):
            raise ValueError("authority_scope_forbidden")
        return
    if directive == "rewrite" and server_type == "litespeed":
        if context_names or statement != ("rewrite",):
            raise ValueError("authority_scope_forbidden")
        return
    if directive == "if":
        if server_type != "nginx" or context_names or len(statement) < 3:
            raise ValueError("authority_scope_forbidden")
        normalized = tuple(token.strip("()") for token in statement[1:])
        for index, token in enumerate(normalized):
            if token in {"-f", "!-f"}:
                if index + 1 >= len(normalized) or not _cache_path(
                    normalized[index + 1], document_root=True
                ):
                    raise ValueError("authority_path_forbidden")
        return
    if server_type == "nginx":
        allowed = {
            (): {"set", "rewrite"},
            ("if",): {"set", "rewrite"},
            ("location",): {
                "internal", "add_header", "access_log", "expires", "cachecontrol",
            },
        }
    else:
        allowed = {
            ("rewrite",): {
                "enable", "rewritecond", "rewriterule", "cache", "cachecontrol",
                "cachekeymodify", "cachelookup", "header", "expires",
            },
            ("context",): {
                "allowbrowse", "cache", "cachecontrol", "cachekeymodify",
                "cachelookup", "header", "expires",
            },
        }
    if directive not in allowed.get(context_names, set()):
        raise ValueError("authority_scope_forbidden")

    if directive == "rewriterule":
        if len(statement) < 3:
            raise ValueError("authority_syntax_invalid")
        destination = statement[2].strip("()")
        if destination != "-" and not _cache_path(destination):
            raise ValueError("authority_path_forbidden")

    for raw in statement[1:]:
        argument = raw.strip("()")
        if argument.startswith("/") and not (
            directive == "rewrite" and _cache_path(argument)
        ):
            raise ValueError("authority_path_forbidden")


def validate_common_authority(
    text: str, *, server_type: str, cache_status_header: str | None = None,
) -> dict[str, str]:
    if server_type not in {"nginx", "litespeed"}:
        raise ValueError("server_unsupported")
    if not isinstance(text, str):
        raise ValueError("authority_input_invalid")
    cache_status_header = normalize_cache_status_header(cache_status_header)
    if any(rule.search(text) for rule in _FORBIDDEN_TEXT):
        raise ValueError("authority_forbidden")
    for item in _native_statements(text):
        statement = item.tokens
        directive = statement[0].lower()
        if _DIRECTIVE.fullmatch(statement[0]) is None:
            raise ValueError("authority_directive_unknown")
        if directive in _FORBIDDEN_DIRECTIVES or directive.startswith("ssl_"):
            raise ValueError("authority_forbidden")
        if directive not in _COMMON_DIRECTIVES:
            raise ValueError("authority_directive_unknown")
        _validate_statement_scope(item, server_type=server_type)
        if directive == "add_header" and (
            len(statement) not in {3, 4}
            or statement[1].lower() != cache_status_header
            or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", statement[2]) is None
            or (len(statement) == 4 and statement[3].lower() != "always")
        ):
            raise ValueError("authority_header_forbidden")
        if directive == "header":
            if (
                len(statement) != 4
                or statement[1].lower() != "set"
                or statement[2].lower() != cache_status_header
                or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", statement[3]) is None
            ):
                raise ValueError("authority_header_forbidden")
        if directive == "access_log":
            if len(statement) != 2:
                raise ValueError("authority_path_forbidden")
            path = statement[1]
            if (
                not path.startswith("wp-content/uploads/")
                or any(marker in path for marker in ("$", "%{", "'", '"', "\\", ".."))
            ):
                raise ValueError("authority_path_forbidden")
        if directive == "rewrite" and statement[1:]:
            path = statement[-2] if len(statement) >= 2 else ""
            if (
                len(statement) < 4
                or statement[-1].lower() != "last"
                or not path.lstrip("/").startswith("wp-content/cache/")
                or any(marker in path for marker in ("$", "%{", "'", '"', "\\", ".."))
            ):
                raise ValueError("authority_path_forbidden")
        for argument in statement[1:]:
            if "wp-content/cache/" in argument and not argument.lstrip("/").startswith(
                "wp-content/cache/"
            ):
                raise ValueError("authority_path_forbidden")
    return {
        "status": "accepted",
        "authority": AUTHORITY,
        "common_policy_revision": COMMON_POLICY_REVISION,
        "checks_digest": _digest(
            {
                "schema": 2,
                "authority": AUTHORITY,
                "server_type": server_type,
                "cache_status_header": cache_status_header,
                "text": text,
            }
        ),
    }


PLUGIN_RULES_POLICY_REVISION = "wordpress-plugin-rules-v1/nginx/1"
SUPPORTED_AUTHORITIES = frozenset({AUTHORITY, PLUGIN_RULES_AUTHORITY})
# The docroot as the Sandbox nginx container sees it; see config/nginx-sandbox.conf.
NGINX_DOCROOT = "/var/www/html"
NGINX_UPLOADS_ROOT = NGINX_DOCROOT + "/wp-content/uploads/"

_PR_VARIABLE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\Z")
_PR_WP_CONTENT_TARGET = re.compile(r"/wp-content/(?:cache|uploads)/[A-Za-z0-9._~/$-]*\Z")
_PR_CACHE_LOCATION = re.compile(r"/wp-content/cache/[a-zA-Z0-9][a-zA-Z0-9._-]*/\Z")
_PR_STATIC_SUFFIXES = (".html", ".webp", ".avif")
_PR_IMAGE_SUFFIXES = (".webp", ".avif")
_PR_IMAGE_SOURCE = r"(.+\.(?:jpe?g|png))$"
_PR_ACCESS_LOG = re.compile(
    re.escape(NGINX_UPLOADS_ROOT) + r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\.log\Z"
)
_PR_EXTENSION_LOCATION = re.compile(r"\\\.(?:\((?:[a-z0-9]+\??)(?:\|[a-z0-9]+\??)*\)|[a-z0-9]+)\$\Z")
_PR_PROTECTED_EXTENSION = re.compile(r"ph|inc\Z")
_PR_HEADER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
_PR_PROTECTED_HEADERS = frozenset({
    "authorization", "connection", "content-length", "content-type", "host",
    "keep-alive", "location", "proxy-authenticate", "proxy-authorization",
    "refresh", "server", "set-cookie", "trailer", "transfer-encoding", "upgrade",
    "www-authenticate",
})
_PR_SERVER_DIRECTIVES = frozenset({
    "set", "if", "location", "rewrite",
    "gzip", "gzip_vary", "gzip_min_length", "gzip_proxied", "gzip_comp_level",
    "gzip_types", "gzip_disable", "gzip_http_version", "gzip_buffers",
})
_PR_CONTEXT_DIRECTIVES = {
    "if": frozenset({"set", "rewrite", "break"}),
    "location": frozenset({"internal", "add_header", "expires", "access_log", "etag"}),
}
_PR_GZIP_PROXIED = frozenset({
    "off", "expired", "no-cache", "no-store", "private", "no_last_modified",
    "no_etag", "auth", "any",
})


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _plugin_rules_target(value: str) -> bool:
    """A rewrite or file-test target inside wp-content/cache or wp-content/uploads."""
    if any(marker in value for marker in ("..", "\\", "'", '"', "%", "?", "//")):
        return False
    return _PR_WP_CONTENT_TARGET.fullmatch(value) is not None


def _plugin_rules_condition(tokens: tuple[str, ...]) -> None:
    parts = list(tokens)
    if not parts or not parts[0].startswith("(") or not parts[-1].endswith(")"):
        raise ValueError("authority_syntax_invalid")
    parts[0] = parts[0][1:]
    parts[-1] = parts[-1][:-1]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("authority_syntax_invalid")
    if len(parts) == 1:
        if _PR_VARIABLE.fullmatch(parts[0]) is None:
            raise ValueError("authority_syntax_invalid")
        return
    if len(parts) != 3 and not (len(parts) == 2 and parts[0] in {"-f", "!-f", "-e", "!-e", "-d", "!-d"}):
        raise ValueError("authority_syntax_invalid")
    if len(parts) == 2:
        path = _unquote(parts[1])
        if path in {f"$document_root$uri{suffix}" for suffix in _PR_IMAGE_SUFFIXES}:
            return
        if not path.startswith("$document_root/"):
            raise ValueError("authority_path_forbidden")
        if not _plugin_rules_target(path.removeprefix("$document_root")):
            raise ValueError("authority_path_forbidden")
        return
    variable, operator, _operand = parts
    if _PR_VARIABLE.fullmatch(variable) is None:
        raise ValueError("authority_syntax_invalid")
    if operator not in {"=", "!=", "~", "~*", "!~", "!~*"}:
        raise ValueError("authority_syntax_invalid")


def _plugin_rules_statement(item: _NativeStatement) -> None:
    tokens = item.tokens
    directive = tokens[0].lower()
    args = tokens[1:]
    contexts = tuple(context[0].lower() for context in item.contexts)
    if len(contexts) > 1:
        raise ValueError("authority_scope_forbidden")
    if item.opens_block != (directive in {"if", "location"}):
        raise ValueError("authority_scope_forbidden")
    allowed = _PR_SERVER_DIRECTIVES if not contexts else _PR_CONTEXT_DIRECTIVES.get(contexts[0], frozenset())
    if directive not in allowed:
        raise ValueError("authority_scope_forbidden")

    if directive == "location":
        if len(args) == 2 and args[0] == "^~":
            target = args[1]
            if _PR_CACHE_LOCATION.fullmatch(target) is None or ".." in target:
                raise ValueError("authority_path_forbidden")
        elif len(args) == 2 and args[0] in {"~", "~*"}:
            pattern = args[1]
            if _PR_EXTENSION_LOCATION.fullmatch(pattern) is None:
                raise ValueError("authority_path_forbidden")
            # A location for a PHP extension would serve source instead of running it.
            extensions = pattern[2:-1].strip("()").lower().split("|")
            if any(_PR_PROTECTED_EXTENSION.match(ext.rstrip("?")) for ext in extensions):
                raise ValueError("authority_path_forbidden")
        else:
            raise ValueError("authority_scope_forbidden")
        return
    if directive == "if":
        _plugin_rules_condition(args)
        return
    if directive == "set":
        if len(args) != 2 or _PR_VARIABLE.fullmatch(args[0]) is None:
            raise ValueError("authority_syntax_invalid")
        return
    if directive == "rewrite":
        if len(args) != 3 or args[2] not in {"last", "break"}:
            raise ValueError("authority_scope_forbidden")
        target = _unquote(args[1])
        if _unquote(args[0]) == _PR_IMAGE_SOURCE and target in {
            f"$1{suffix}" for suffix in _PR_IMAGE_SUFFIXES
        }:
            return
        if not _plugin_rules_target(target) or not target.endswith(_PR_STATIC_SUFFIXES):
            raise ValueError("authority_path_forbidden")
        return
    if directive in {"break", "internal"}:
        if args:
            raise ValueError("authority_syntax_invalid")
        return
    if directive == "etag":
        if args not in {("on",), ("off",)}:
            raise ValueError("authority_syntax_invalid")
        return
    if directive == "expires":
        values = [arg for arg in args if arg != "modified"]
        if len(values) != 1 or len(args) > 2 or (
            values[0] not in {"off", "epoch", "max"}
            and re.fullmatch(r"-?[0-9]{1,9}[smhdwMy]?", values[0]) is None
        ):
            raise ValueError("authority_syntax_invalid")
        return
    if directive == "add_header":
        if len(args) not in {2, 3} or (len(args) == 3 and args[2].lower() != "always"):
            raise ValueError("authority_header_forbidden")
        name, value = args[0], _unquote(args[1])
        if (
            _PR_HEADER_NAME.fullmatch(name) is None
            or name.lower() in _PR_PROTECTED_HEADERS
            or name.lower().startswith(("x-sandbox", "x-forwarded"))
            or _SENSITIVE_NAME.search(name) is not None
            or "$" in value
            or len(value) > 512
        ):
            raise ValueError("authority_header_forbidden")
        return
    if directive == "access_log":
        if args == ("off",):
            return
        if not args or _PR_ACCESS_LOG.fullmatch(args[0]) is None or ".." in args[0]:
            raise ValueError("authority_path_forbidden")
        rest = list(args[1:])
        if rest and rest[0] == "combined":
            rest.pop(0)
        for option in rest:
            if (
                re.fullmatch(r"buffer=[0-9]{1,6}[kKmM]?", option) is None
                and re.fullmatch(r"flush=[0-9]{1,5}[smh]?", option) is None
            ):
                raise ValueError("authority_syntax_invalid")
        return
    # gzip family
    if directive in {"gzip", "gzip_vary"}:
        valid = args in {("on",), ("off",)}
    elif directive == "gzip_min_length":
        valid = len(args) == 1 and re.fullmatch(r"[0-9]{1,9}[kKmM]?", args[0]) is not None
    elif directive == "gzip_comp_level":
        valid = len(args) == 1 and re.fullmatch(r"[1-9]", args[0]) is not None
    elif directive == "gzip_proxied":
        valid = bool(args) and all(arg in _PR_GZIP_PROXIED for arg in args)
    elif directive == "gzip_types":
        valid = bool(args) and all(
            re.fullmatch(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9*][a-z0-9.+*-]*|\*", arg) for arg in args
        )
    elif directive == "gzip_http_version":
        valid = args in {("1.0",), ("1.1",)}
    elif directive == "gzip_buffers":
        valid = len(args) == 2 and re.fullmatch(r"[0-9]{1,4}", args[0]) is not None and re.fullmatch(
            r"[0-9]{1,6}[kKmM]?", args[1]
        ) is not None
    elif directive == "gzip_disable":
        valid = len(args) >= 1
    else:
        valid = False
    if not valid:
        raise ValueError("authority_syntax_invalid")


def validate_plugin_rules_authority(text: str, *, server_type: str) -> dict[str, str]:
    """Check a plugin's generated nginx server-level rules.

    Wider than ``wordpress-cache-v1`` so a plugin's exact output can be tested,
    but closed: server-level variables, ``if`` tests on request variables,
    internal rewrites into wp-content/cache or wp-content/uploads, extension or
    wp-content locations, literal response headers, gzip settings and access
    logs under the docroot's uploads. No proxying, includes, redirects, roots,
    listeners or PHP locations. An operator grants it per machine.
    """
    if server_type != "nginx":
        raise ValueError("server_unsupported")
    if not isinstance(text, str):
        raise ValueError("authority_input_invalid")
    if any(rule.search(text) for rule in _FORBIDDEN_TEXT):
        raise ValueError("authority_forbidden")
    statements = _native_statements(text, newline_ends_statement=False)
    internal_locations = {
        item.contexts[0] for item in statements
        if item.tokens == ("internal",) and len(item.contexts) == 1
    }
    for item in statements:
        directive = item.tokens[0].lower()
        if _DIRECTIVE.fullmatch(item.tokens[0]) is None:
            raise ValueError("authority_directive_unknown")
        if directive in _FORBIDDEN_DIRECTIVES or directive.startswith("ssl_"):
            raise ValueError("authority_forbidden")
        _plugin_rules_statement(item)
        if item.tokens[:2] == ("location", "^~") and item.tokens not in internal_locations:
            raise ValueError("authority_scope_forbidden")
    return {
        "status": "accepted",
        "authority": PLUGIN_RULES_AUTHORITY,
        "common_policy_revision": PLUGIN_RULES_POLICY_REVISION,
        "checks_digest": _digest(
            {"schema": 1, "authority": PLUGIN_RULES_AUTHORITY, "server_type": server_type, "text": text}
        ),
    }


def validate_authority(
    text: str,
    *,
    authority: str,
    server_type: str,
    cache_status_header: str | None = None,
    enabled_authorities: frozenset[str] | None = None,
) -> dict[str, str]:
    """Check text against the fragment's declared authority and the machine grant."""
    if authority not in SUPPORTED_AUTHORITIES:
        raise ValueError("authority_unsupported")
    if authority == AUTHORITY:
        return validate_common_authority(
            text, server_type=server_type, cache_status_header=cache_status_header,
        )
    if server_type != "nginx":
        raise ValueError("server_unsupported")
    if authority not in (enabled_authorities or frozenset()):
        raise ValueError("authority_not_enabled")
    return validate_plugin_rules_authority(text, server_type=server_type)


def access_log_paths(text: str) -> tuple[str, ...]:
    """Absolute access-log paths a plugin-rules fragment writes (for validation mounts)."""
    paths: list[str] = []
    try:
        statements = _native_statements(text, newline_ends_statement=False)
    except ValueError:
        return ()
    for item in statements:
        if item.tokens[0].lower() == "access_log" and len(item.tokens) > 1:
            if _PR_ACCESS_LOG.fullmatch(item.tokens[1]) and ".." not in item.tokens[1]:
                paths.append(item.tokens[1])
    return tuple(paths)


def validate_set_conflicts(items: tuple[dict[str, object], ...]) -> dict[str, str]:
    """Reject duplicate normalized names and declared complete-set ownership keys."""
    seen: dict[str, set[str]] = {
        "name": set(), "variable": set(), "location": set(), "context": set(),
        "cache_key": set(), "marker": set(),
    }
    normalized: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("fragment_set_conflict")
        name = item.get("name")
        if not isinstance(name, str):
            raise ValueError("fragment_set_conflict")
        validate_fragment_name(name)
        for key, values in seen.items():
            raw = item.get(key)
            if key == "name":
                raw = name
            if isinstance(raw, str):
                candidates = (raw,)
            elif raw is None:
                candidates = ()
            elif isinstance(raw, (list, tuple)):
                candidates = tuple(raw)
            else:
                raise ValueError("fragment_set_conflict")
            for candidate in candidates:
                if not isinstance(candidate, str) or candidate in values:
                    raise ValueError("fragment_set_conflict")
                values.add(candidate)
        normalized.append(item)
    normalized.sort(key=lambda item: str(item["name"]))
    return {
        "status": "accepted",
        "checks_digest": _digest({"schema": 1, "items": normalized}),
    }
