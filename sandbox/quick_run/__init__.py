"""`sb run`: run commands on a remote with the current files and wait for the result.

``runner.py`` is the server side. It is sent over SSH with each call, so it may
use only the standard library of Python 3.8 and nothing of this package.
"""
