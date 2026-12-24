"""``-n`` and ``--stdin-wait``, for ``host exec`` and ``wp --stack``.

Every ``sb`` command builds the parser, so this module imports nothing heavy.
Both options stay on the controller. They are not declared in ``cli.py``, whose
flags count as the job protocol (``sandbox/remote_runtime/shapes.py``).
"""
from __future__ import annotations

import argparse

SERVER_STDIN_INTAKE_SECONDS = 30
# The controller refuses sooner when an open stdin has sent nothing at all;
# `--stdin-wait` raises this for a slow producer, up to the whole intake.
STDIN_FIRST_BYTE_SECONDS = 5


def _seconds(value: str) -> int:
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= SERVER_STDIN_INTAKE_SECONDS:
        raise argparse.ArgumentTypeError(f"must be 1 to {SERVER_STDIN_INTAKE_SECONDS} seconds")
    return int(value)


def add_stdin_arguments(parser, scope: str) -> None:
    parser.add_argument("-n", "--no-stdin", dest="exec_without_input", action="store_true",
        help=f"{scope}: never read stdin; the command gets empty input (like ssh -n)")
    parser.add_argument("--stdin-wait", dest="exec_stdin_wait", type=_seconds, default=None, metavar="SECONDS",
        help=f"{scope}, on a joined remote: wait this long for the first byte of stdin "
             f"(1-{SERVER_STDIN_INTAKE_SECONDS}, default {STDIN_FIRST_BYTE_SECONDS})")
