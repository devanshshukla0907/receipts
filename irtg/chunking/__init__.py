"""AST-level code chunking (tree-sitter, with a stdlib `ast` fallback)."""

from irtg.chunking.treesitter import (
    PythonChunker,
    chunk_repo,
    chunk_source,
    enclosing_symbol_sources,
    iter_python_files,
    locate_changed_symbols,
    treesitter_available,
)

__all__ = [
    "PythonChunker",
    "chunk_repo",
    "chunk_source",
    "enclosing_symbol_sources",
    "iter_python_files",
    "locate_changed_symbols",
    "treesitter_available",
]
