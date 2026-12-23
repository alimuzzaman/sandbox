"""Parse YAML text once per process.

One command reads the same machine config many times: ``sandbox.local.yml`` was
parsed up to ten times by one ``sb job-status``. The memo is keyed by the text
itself, so a caller still reads the file every time and an edited file is parsed
again. Every caller gets its own copy to change.
"""
from __future__ import annotations

import pickle
from collections import OrderedDict

_KEEP = 16
_parsed: OrderedDict[str, bytes] = OrderedDict()


def safe_load(text: str):
    """``yaml.safe_load(text)``; errors are raised as PyYAML raises them, and not kept."""
    import yaml
    kept = _parsed.get(text)
    if kept is not None:
        return pickle.loads(kept)
    value = yaml.safe_load(text)
    # Plain data only (safe_load builds nothing else), pickled so no caller
    # can change what the next one receives.
    _parsed[text] = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    while len(_parsed) > _KEEP:
        try:
            _parsed.popitem(last=False)
        except KeyError:  # another thread emptied it first
            break
    return value
