"""Taint (data-flow) analysis engines."""

from __future__ import annotations

from irtg.receipts.security.model import Language, SecurityFinding


def analyze(source: str, path: str, language: Language) -> list[SecurityFinding]:
    """Dispatch to the engine for `language`; unsupported languages return no findings."""
    if language is Language.PYTHON:
        from irtg.receipts.security.taint import python

        return python.analyze(source, path)
    if language in (Language.JAVASCRIPT, Language.TYPESCRIPT, Language.JAVA):
        from irtg.receipts.security.taint import treesitter

        return treesitter.analyze(source, path, language)
    return []


__all__ = ["analyze"]
