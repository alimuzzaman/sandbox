"""The ``sb host`` arguments a ``server.cli`` runtime of the recorded minimum accepts.

A joined host command reaches the server as argv, and the server's own parser
reads it only after the source was staged. An argument it does not know must
therefore be found here first (decision 0030). The accepted arguments are a
closed list, recorded with the verb's minimum protocol in ``control_shapes.json``,
so one that is added later is not covered until that minimum moves.
"""
from __future__ import annotations

import argparse
import functools
import json
import re
from pathlib import Path

VERB = 'server.cli'
_TYPES = {'int': int, 'float': float}
_NAMED = re.compile(r'--[a-z][a-z0-9-]*|(?<=^argument )[a-z_]+')


class _Refused(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Refused(message)


def describe(parser, protocol: int) -> dict:
    """The recordable grammar of the real ``host`` parser at ``protocol``."""
    positionals, options = [], {}
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue  # The CLI prints help itself and sends nothing.
        if action.nargs not in ((0, None) if action.option_strings else (None, '?')):
            raise ValueError(f'host argument {action.dest} has an arity this grammar cannot record')
        shape = {}
        if action.nargs == 0:
            shape['value'] = False
        if action.choices is not None:
            shape['choices'] = sorted(action.choices)
        kind = getattr(action.type, '__name__', None)
        if kind in _TYPES:
            shape['type'] = kind
        if action.option_strings:
            options[' '.join(action.option_strings)] = shape
        else:
            positionals.append({'name': action.dest, 'optional': action.nargs == '?', **shape})
    exclusive = sorted(sorted(item.option_strings[0] for item in group._group_actions)
                       for group in parser._mutually_exclusive_groups)
    return {'protocol': protocol, 'positionals': positionals, 'options': options,
            'exclusive': exclusive}


def installed_host_parser():
    """This checkout's completed ``host`` parser, for the manifest writer and tests.

    ``main`` builds it. Asking for help ends there, before any command runs.
    """
    import contextlib
    import io
    import sys
    from unittest import mock
    from sandbox import cli
    from sandbox.application import command_selection
    token = command_selection._SELECTOR.set(None)
    try:
        with mock.patch.object(sys, 'argv', ['sb', 'host', '--help']), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(SystemExit):
            cli.main()
        selector = command_selection._SELECTOR.get()
        parser = command_selection._subparser(selector.parser(), 'host') if selector else None
    finally:
        command_selection.reset_cli_command_parser(token)
    if parser is None:
        raise ValueError('the host command parser could not be read')
    return parser


def build(grammar: dict) -> argparse.ArgumentParser:
    """A parser that accepts exactly what ``grammar`` records, abbreviations included."""
    top = _Parser(prog='sb', add_help=False)
    host = top.add_subparsers(dest='cmd', parser_class=_Parser).add_parser('host', add_help=False)
    def options_of(shape):
        if shape.get('value') is False:
            return {'action': 'store_true'}
        return {key: value for key, value in (
            ('choices', shape.get('choices')), ('type', _TYPES.get(shape.get('type')))) if value}
    for item in grammar['positionals']:
        host.add_argument(item['name'], **({'nargs': '?'} if item['optional'] else {}), **options_of(item))
    groups = {name: group for names in grammar['exclusive']
              for group in [host.add_mutually_exclusive_group()] for name in names}
    for number, (names, shape) in enumerate(grammar['options'].items()):
        strings = names.split(' ')
        groups.get(strings[0], host).add_argument(*strings, dest=f'option_{number}', **options_of(shape))
    return top


@functools.lru_cache(maxsize=1)
def _recorded() -> tuple[int, argparse.ArgumentParser] | None:
    """The recorded minimum and its parser, or None when the record is unusable."""
    from sandbox.remote_runtime import verdict
    since = verdict.required_protocol(VERB)
    try:
        manifest = json.loads(Path(verdict.__file__).with_name('control_shapes.json').read_text(encoding='utf-8'))
        grammar = manifest['verbs'][VERB]['grammar']
        if since is None or grammar['protocol'] != since:
            return None
        return since, build(grammar)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, argparse.ArgumentError):
        return None


def uncovered(argv) -> str | None:
    """Why the recorded minimum does not cover ``('host', ...)``, or None when it does.

    Names the option or argument only. A value is never repeated.
    """
    recorded = _recorded()
    if recorded is None:
        return 'the recorded `sb host` arguments are unavailable'
    since, parser = recorded
    from sandbox.application.command_selection import host_positionals_first
    values = list(argv)
    if '--' in values:
        return f'arguments after -- are not covered by control protocol {since}'
    try:
        parser.parse_args(host_positionals_first(parser, values))
    except _Refused as exc:
        found = _NAMED.search(str(exc))
        named = f'`{found.group(0)}`' if found else 'an argument'
        return f'control protocol {since} does not accept {named} as given for `sb host`'
    return None
