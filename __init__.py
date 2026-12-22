"""xiaomi-home — direct LAN control of Xiaomi Mi Home devices from Hermes."""

from __future__ import annotations

import logging

from .tools import register_tools

logger = logging.getLogger(__name__)

__all__ = ["register", "register_tools"]


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin loader."""
    register_tools(ctx)
