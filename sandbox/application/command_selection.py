"""Read the actual installed CLI grammar without dispatch, output or effects."""
import argparse
import copy
import re
from contextvars import ContextVar
from dataclasses import dataclass


class CommandSelectionUnavailable(ValueError):
    pass


@dataclass(frozen=True)
class ParsedCommandSelection:
    command: tuple[str | None, str | None]
    stdin_requested: bool


_SELECTOR = ContextVar('sandbox_cli_command_selector', default=None)


_NEGATIVE_NUMBER = re.compile(r'^-\d+$|^-\d*\.\d+$')


def _subparser(parser, name):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices.get(name)
    return None


def _option_arity(parser, token):
    """Tokens an option uses (itself excluded), or None when it is not known."""
    if token.startswith('--') and '=' in token:
        name, inline = token.split('=', 1)[0], True
    elif token.startswith('--') or len(token) == 2:
        name, inline = token, False
    else:
        return None  # combined short flags or -xVALUE: leave argv as written
    action = parser._option_string_actions.get(name)
    if action is None and parser.allow_abbrev and name.startswith('--'):
        found = {id(item): item for option, item in parser._option_string_actions.items()
                 if option.startswith(name)}
        action = next(iter(found.values())) if len(found) == 1 else None
    if action is None or action.nargs not in (None, 0):
        return None
    return 0 if inline or action.nargs == 0 else 1


def _is_option(token):
    return token.startswith('-') and token != '-' and not _NEGATIVE_NUMBER.match(token)


def host_positionals_first(parser, argv):
    """Move the ``host`` positionals ahead of its options.

    Python before 3.12.7 (Ubuntu 24.04 ships 3.12.3) matches the optional
    ``host`` positionals as empty once an option follows the action, so
    ``host stack --remote R list`` is refused there although newer Pythons
    parse it. Options keep their relative order, so the parsed namespace is the
    same. Every top-level and ``host`` option takes zero or one value; a token
    whose arity is not known leaves argv unchanged, and nothing after ``--``
    moves.
    """
    values = list(argv)
    host = _subparser(parser, 'host')
    if host is None:
        return values
    end = values.index('--') if '--' in values else len(values)
    index = 0
    while index < end and values[index] != 'host':
        if not _is_option(values[index]):
            return values
        arity = _option_arity(parser, values[index])
        if arity is None:
            return values
        index += 1 + arity
    if index >= end:
        return values
    positionals, options, cursor = [], [], index + 1
    while cursor < end:
        token = values[cursor]
        if _is_option(token):
            arity = _option_arity(host, token)
            if arity is None or cursor + arity >= end:
                return values
            options.extend(values[cursor:cursor + 1 + arity])
            cursor += 1 + arity
        else:
            positionals.append(token)
            cursor += 1
    return [*values[:index + 1], *positionals, *options, *values[end:]]


class _Selector:
    """One bound grammar. Parsing never changes its silent copy, so it is made
    once, and again when a command was added to the grammar since.

    An option added to a known command later would be missed. None is: ``main``
    binds after its last ``add_argument``, and a CLI that loaded only some
    commands starts again as a new process instead of loading more."""

    def __init__(self, parser, normalize):
        self._original, self.normalize, self._copied, self._silent = parser, normalize, None, None

    def parser(self):
        commands = [name for action in self._original._actions
                    if isinstance(action, argparse._SubParsersAction) for name in action.choices]
        if self._copied != commands:
            silent = copy.deepcopy(self._original)
            _silence(silent)
            self._copied, self._silent = commands, silent
        return self._silent


def _silence(parser):
    visited = set()
    def refuse(*args, **kwargs):
        raise CommandSelectionUnavailable('retained CLI command does not match the installed grammar')
    def quiet(item):
        if id(item) in visited:
            return
        visited.add(id(item))
        item._print_message = lambda *args, **kwargs: None
        item.exit = refuse
        for action in item._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    quiet(child)
    quiet(parser)


def bind_cli_command_parser(parser, normalize):
    """CLI composition supplies its completed real parser, never a client claim."""
    return _SELECTOR.set(_Selector(parser, normalize))


def reset_cli_command_parser(token):
    """Restore an embedding's previous parser after its invocation ends."""
    _SELECTOR.reset(token)


def selected_command(argv):
    selection = selected_invocation(argv)
    return selection.command if selection is not None else None


def selected_invocation(argv):
    selected = _SELECTOR.get()
    if selected is None:
        return None
    parser = selected.parser()
    values = host_positionals_first(parser, selected.normalize(list(argv)))
    try:
        args = parser.parse_args(values)
    except (argparse.ArgumentError, SystemExit, CommandSelectionUnavailable):
        # The host parser deliberately has no REMAINDER: main assigns the
        # original tail to exec after parsing its head. Only that actual
        # command may use this path, including argparse global abbreviations.
        try:
            if '--' not in values:
                raise CommandSelectionUnavailable('retained CLI command does not match the installed grammar')
            args = parser.parse_args(values[:values.index('--')])
            if (getattr(args, 'cmd', None), getattr(args, 'action', None)) != ('host', 'exec'):
                raise CommandSelectionUnavailable('retained CLI command does not match the installed grammar')
        except (argparse.ArgumentError, SystemExit):
            raise CommandSelectionUnavailable('retained CLI command does not match the installed grammar') from None
    # Use the installed parser's resolved destinations. Argparse accepts legal
    # abbreviations, so the original token spelling is not an input-mode fact.
    stdin_requested = any(value is True and (name == 'stdin' or name.endswith('_stdin')
                                             or name == 'interactive')
                          for name, value in vars(args).items())
    stdin_requested = stdin_requested or getattr(args, 'file', None) == '-'
    return ParsedCommandSelection(
        (getattr(args, 'cmd', None), getattr(args, 'action', None)), stdin_requested)
