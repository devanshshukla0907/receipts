"""Language detection and cached tree-sitter parsers."""

from __future__ import annotations

from functools import cache
from pathlib import PurePosixPath
from typing import Any

from irtg.receipts.security.model import Language

_EXTENSIONS: dict[str, Language] = {
    ".py": Language.PYTHON,
    ".js": Language.JAVASCRIPT, ".mjs": Language.JAVASCRIPT, ".cjs": Language.JAVASCRIPT,
    ".jsx": Language.JAVASCRIPT,
    ".ts": Language.TYPESCRIPT, ".tsx": Language.TYPESCRIPT, ".mts": Language.TYPESCRIPT,
    ".java": Language.JAVA,
}


def detect(path: str) -> Language:
    return _EXTENSIONS.get(PurePosixPath(path).suffix.lower(), Language.GENERIC)


def is_minified(source: str) -> bool:
    """Bundled/minified files are generated, unreviewable and full of false matches."""
    lines = source.splitlines() or [""]
    return len(source) > 2000 and sum(len(ln) for ln in lines) / len(lines) > 300


@cache
def parser(language: Language, tsx: bool = False) -> Any | None:
    """A tree-sitter parser, or None when the grammar package is not installed."""
    try:
        import tree_sitter as ts

        if language is Language.JAVASCRIPT:
            import tree_sitter_javascript as grammar

            lang = ts.Language(grammar.language())
        elif language is Language.TYPESCRIPT:
            import tree_sitter_typescript as grammar

            lang = ts.Language(grammar.language_tsx() if tsx else grammar.language_typescript())
        elif language is Language.JAVA:
            import tree_sitter_java as grammar

            lang = ts.Language(grammar.language())
        else:
            return None
        return ts.Parser(lang)
    except ImportError:
        return None
