# -*- coding: utf-8 -*-
"""qq_digest — Daily illustrated QQ group digest core package."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

__version__ = "0.1.0"


def configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr streams to UTF-8 safely (including pythonw None streams)."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


configure_utf8_stdio()

__all__ = ["__version__", "configure_utf8_stdio"]
