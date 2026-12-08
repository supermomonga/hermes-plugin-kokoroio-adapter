"""kokoro.io platform adapter plugin for Hermes Agent.

Kept import-light: the adapter (and Hermes' gateway modules) load only when Hermes calls register().
"""

from __future__ import annotations

from typing import Any

__all__ = ['register']


def register(ctx: Any) -> None:
    from .adapter import register as register_platform

    register_platform(ctx)
