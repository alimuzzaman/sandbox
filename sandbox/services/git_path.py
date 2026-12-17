"""Fixed executable search path for Git probes with a closed environment."""

import os
import sys


def git_probe_path() -> str:
    if sys.platform == "darwin":
        return os.pathsep.join(("/opt/homebrew/bin", "/usr/local/bin", os.defpath))
    return os.defpath
