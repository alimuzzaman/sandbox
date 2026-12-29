"""Synthetic-only redaction cases; consumers report case names, never values."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RedactionCase:
    name: str
    value: object
    forbidden: tuple[str, ...]


def _join(prefix: str, fill: str, count: int) -> str:
    return prefix + fill * count


GITHUB = _join("github_pat_", "a", 30)
OPENAI = _join("sk-proj-", "B", 28)
SLACK = "xoxb-123456789012-123456789012-synthetic"
AWS = "AKIA" + "C" * 16
GOOGLE = "AIza" + "D" * 34
STRIPE = _join("sk_test_", "E", 20)
BASIC_USER = "fixture-user"
BASIC_PASSWORD = "fixture-password"
QUERY_TOKEN = _join("query-", "F", 24)
ASSIGNMENT_TOKEN = _join("assignment-", "G", 24)
BEARER = _join("bearer-", "H", 24)


TEXT_CASES = (
    RedactionCase("bearer_header", f"Authorization: Bearer {BEARER}", (BEARER,)),
    RedactionCase("assignment_token", f"token={ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("assignment_password_mixed", f"PaSsWoRd : {ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("assignment_api_key_spacing", f"api_key   =   {ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("github_provider", f"provider failed {GITHUB}", (GITHUB,)),
    RedactionCase("openai_provider", f"provider failed {OPENAI}", (OPENAI,)),
    RedactionCase("slack_provider", f"provider failed {SLACK}", (SLACK,)),
    RedactionCase("aws_provider", f"provider failed {AWS}", (AWS,)),
    RedactionCase("google_provider", f"provider failed {GOOGLE}", (GOOGLE,)),
    RedactionCase("stripe_provider", f"provider failed {STRIPE}", (STRIPE,)),
    RedactionCase(
        "basic_auth_url",
        f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test/path?mode=safe",
        (BASIC_USER, BASIC_PASSWORD),
    ),
    RedactionCase(
        "token_query",
        f"https://example.test/path?mode=safe&access_token={QUERY_TOKEN}",
        (QUERY_TOKEN,),
    ),
)


STRUCTURE_CASES = (
    RedactionCase(
        "nested_structure",
        {"ok": False, "error": {"message": f"token={ASSIGNMENT_TOKEN}"}, "password": ASSIGNMENT_TOKEN},
        (ASSIGNMENT_TOKEN,),
    ),
    RedactionCase(
        "serialized_argv",
        {"argv": ["tool", "--endpoint", f"https://{BASIC_USER}:{BASIC_PASSWORD}@example.test"]},
        (BASIC_USER, BASIC_PASSWORD),
    ),
)


# Ordinary output that must stay readable, as (name, text).
HARMLESS_TEXT_CASES = (
    ("http_status", "renderer /capacity with token: 200"),
    ("count_zero", "TEMP_SECRET_FILES_LEFT=0"),
    ("count_after_flag_name", "has --secrets-stdin: 1\nnext line"),
    ("status_word", "XS_TOKEN: missing\r\nAPI_KEY = present"),
    ("end_marker", "CONSTANT UnprovenToken\n===END ./tlc/DevAttach-UnprovenToken.cfg==="),
    ("unittest_ruler", "ERROR: test_expired_token\n======\nTraceback"),
    ("pytest_banner", "tests/test_secret\n\n=== short test summary ==="),
    ("branch_name", "switched to task-fix-the-disk-usage-page"),
    ("passed", "remote healthcheck passed"),
)

# Credentials shaped like the harmless cases above.
NEAR_MISS_CASES = (
    RedactionCase("status_then_more", "x_token: 200 synthetic", ("200",)),
    RedactionCase("status_prefix", "x_token: 200synthetic", ("200", "synthetic")),
    RedactionCase("status_joined", "x_token: 200,synthetic", ("200",)),
    RedactionCase("four_digits", "DB_SECRET=4821", ("4821",)),
    RedactionCase("short_password", "DB_PASSWORD=123", ("123",)),
    RedactionCase("password_word", "db_password: missing", ("missing",)),
    RedactionCase("cvv", "card_secret_cvv: 321", ("321",)),
    RedactionCase("cookie", "session_cookie=set", ("=set",)),
    RedactionCase("bearer_status", "x_token: Bearer 200", ("200",)),
    RedactionCase("three_letters", "x_token: qzx", ("qzx",)),
    RedactionCase("word_with_tail", "x_token: missing-synthetic", ("missing", "synthetic")),
    RedactionCase("value_after_line_break", "x_token:\n200", ("200",)),
    RedactionCase("after_ruler", f"x_token\n===\napi_key={ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("inside_banner", f"x_token\n===END token={ASSIGNMENT_TOKEN} ===", (ASSIGNMENT_TOKEN,)),
    RedactionCase("equals_glued", f"x_token\n==={ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("equals_glued_banner", f"x_token\n==={ASSIGNMENT_TOKEN} x===", (ASSIGNMENT_TOKEN,)),
    RedactionCase("next_line_assignment", f"x_token\n= {ASSIGNMENT_TOKEN}", (ASSIGNMENT_TOKEN,)),
    RedactionCase("key_after_word", f"task-{OPENAI}", (OPENAI,)),
    RedactionCase("key_after_escape", "\\task-" + "c0ffee" * 5, ("c0ffee" * 5,)),
    RedactionCase("random_after_word", "task-" + "Ab1Cd2" * 5, ("Ab1Cd2" * 5,)),
)


def nested_exception() -> BaseException:
    try:
        raise ValueError(f"token={ASSIGNMENT_TOKEN}")
    except ValueError as cause:
        try:
            raise RuntimeError(f"request failed at https://{BASIC_USER}:{BASIC_PASSWORD}@example.test") from cause
        except RuntimeError as outer:
            return outer


ALL_FORBIDDEN = tuple(dict.fromkeys(
    item for case in (*TEXT_CASES, *STRUCTURE_CASES) for item in case.forbidden
))


__all__ = [
    "ALL_FORBIDDEN", "ASSIGNMENT_TOKEN", "BASIC_PASSWORD", "BASIC_USER", "BEARER",
    "AWS", "GITHUB", "GOOGLE", "HARMLESS_TEXT_CASES", "NEAR_MISS_CASES", "OPENAI", "QUERY_TOKEN", "SLACK", "STRUCTURE_CASES", "TEXT_CASES",
    "nested_exception",
]
