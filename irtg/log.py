"""Logging setup. Rich when available, plain stdlib otherwise."""

from __future__ import annotations

import logging
import os
import sys

_CONFIGURED = False


def setup_logging(level: str | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    lvl = (level or os.environ.get("IRTG_LOG_LEVEL") or "INFO").upper()
    handler: logging.Handler
    try:  # pragma: no cover - cosmetic
        from rich.logging import RichHandler

        handler = RichHandler(rich_tracebacks=True, show_path=False, markup=False)
        fmt = "%(message)s"
    except Exception:  # pragma: no cover
        handler = logging.StreamHandler(sys.stderr)
        fmt = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
    logging.basicConfig(level=lvl, format=fmt, handlers=[handler], force=True)
    # Third-party noise we never want in a benchmark log.
    for noisy in ("httpx", "httpcore", "urllib3", "chromadb", "datasets", "filelock", "git"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(name)
