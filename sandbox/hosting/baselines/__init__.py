"""Immutable models for hosted WordPress baseline operations (spec 085)."""
from __future__ import annotations


class BaselineError(ValueError):
    """A bounded validation error with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
