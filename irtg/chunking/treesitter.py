"""Chunk a repository along AST boundaries.

Retrieval quality is bounded by chunk quality. Fixed-size windows cut functions
in half and hand the generator a fragment it cannot call; chunking at
function/method/class boundaries means every retrieved chunk is a complete,
callable unit with a name the test can import.

Two backends, same output:

* tree-sitter (preferred) -- error-tolerant, so a file that does not parse under
  the running interpreter (older/newer syntax) still yields usable chunks.
* stdlib `ast` (fallback) -- used when tree-sitter is unavailable.

The same machinery answers the other question Phase 0 left open: *which symbol
does a changed line belong to?* (`locate_changed_symbols`).
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import ChangedSymbol, ChunkKind, CodeChunk

log = get_logger(__name__)

_SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".tox", ".nox", ".venv", "venv", "env",
    "node_modules", "build", "dist", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".eggs", "site-packages", ".idea", ".vscode", "_build", ".irtg",
}
_MAX_FILE_BYTES = 400_000


# ---------------------------------------------------------------------------
# tree-sitter loading
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _load_parser() -> object | None:
    """Return a configured tree-sitter Parser, or None if unavailable."""
    try:
        import tree_sitter_python as ts_python
        from tree_sitter import Language, Parser
    except Exception as exc:  # noqa: BLE001 - optional dependency
        log.info("tree-sitter unavailable (%s); falling back to stdlib ast", exc)
        return None
    try:
        language = Language(ts_python.language())
        try:
            return Parser(language)          # tree-sitter >= 0.22
        except TypeError:                    # pragma: no cover - older API
            parser = Parser()
            parser.set_language(language)    # type: ignore[attr-defined]
            return parser
    except Exception as exc:  # noqa: BLE001
        log.warning("could not initialise tree-sitter python grammar (%s)", exc)
        return None


def treesitter_available() -> bool:
    return _load_parser() is not None


# ---------------------------------------------------------------------------
# internal span representation
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Span:
    qualname: str
    kind: ChunkKind
    start: int                       # 1-based inclusive
    end: int                         # 1-based inclusive
    body_start: int = 0              # for classes: where the body begins
    children: list[str] = field(default_factory=list)

    def contains(self, line: int) -> bool:
        return self.start <= line <= self.end

    @property
    def n_lines(self) -> int:
        return self.end - self.start + 1


class PythonChunker:
    """Turn Python source into `CodeChunk`s at def/class granularity."""

    def __init__(self, max_lines: int | None = None) -> None:
        self.max_lines = max_lines or get_settings().chunk_max_lines

    # ------------------------------------------------------------------ public
    def spans(self, source: str) -> list[_Span]:
        """Ordered, non-overlapping-at-the-top-level symbol spans."""
        parser = _load_parser()
        if parser is not None:
            try:
                return self._spans_treesitter(source, parser)
            except Exception as exc:  # noqa: BLE001
                log.debug("tree-sitter walk failed (%s); trying ast", exc)
        try:
            return self._spans_ast(source)
        except SyntaxError:
            return []

    def chunk_source(
        self,
        source: str,
        path: str,
        *,
        repo: str = "",
        commit: str = "",
        include_module_chunk: bool = True,
    ) -> list[CodeChunk]:
        lines = source.splitlines()
        if not lines:
            return []
        spans = self.spans(source)
        chunks: list[CodeChunk] = []

        for span in spans:
            for sub_start, sub_end, suffix in self._split_span(span):
                text = "\n".join(lines[sub_start - 1 : sub_end])
                if not text.strip():
                    continue
                chunks.append(
                    CodeChunk(
                        repo=repo,
                        commit=commit,
                        path=path,
                        qualname=span.qualname + suffix,
                        kind=span.kind,
                        start_line=sub_start,
                        end_line=sub_end,
                        text=text,
                        channel="code",
                    )
                )

        if include_module_chunk:
            covered = {ln for s in spans for ln in range(s.start, s.end + 1)}
            residual = [i for i in range(1, len(lines) + 1) if i not in covered]
            for block_start, block_end in _contiguous(residual):
                text = "\n".join(lines[block_start - 1 : block_end])
                if len(text.strip()) < 8:      # pure blank/comment filler
                    continue
                chunks.append(
                    CodeChunk(
                        repo=repo,
                        commit=commit,
                        path=path,
                        qualname=f"<module>@{block_start}",
                        kind=ChunkKind.MODULE,
                        start_line=block_start,
                        end_line=block_end,
                        text=text,
                        channel="code",
                    )
                )

        chunks.sort(key=lambda c: c.start_line)
        return chunks

    def chunk_file(
        self, file_path: Path, *, root: Path | None = None, repo: str = "", commit: str = ""
    ) -> list[CodeChunk]:
        try:
            if file_path.stat().st_size > _MAX_FILE_BYTES:
                log.debug("skipping oversized file %s", file_path)
                return []
            source = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log.debug("cannot read %s (%s)", file_path, exc)
            return []
        rel = str(file_path.relative_to(root)) if root else str(file_path)
        return self.chunk_source(source, rel.replace("\\", "/"), repo=repo, commit=commit)

    # ----------------------------------------------------------------- helpers
    def _split_span(self, span: _Span) -> list[tuple[int, int, str]]:
        """Window a span that is too large to embed usefully."""
        if span.n_lines <= self.max_lines:
            return [(span.start, span.end, "")]
        out: list[tuple[int, int, str]] = []
        part = 0
        cursor = span.start
        while cursor <= span.end:
            end = min(cursor + self.max_lines - 1, span.end)
            out.append((cursor, end, f"#part{part}"))
            cursor = end + 1
            part += 1
        return out

    # -------------------------------------------------------- tree-sitter walk
    def _spans_treesitter(self, source: str, parser: object) -> list[_Span]:
        data = source.encode("utf-8", "replace")
        tree = parser.parse(data)  # type: ignore[attr-defined]
        out: list[_Span] = []
        self._ts_collect(tree.root_node, data, [], out)
        out.sort(key=lambda s: (s.start, s.end))
        return out

    def _ts_collect(
        self, node: object, data: bytes, scope: list[str], out: list[_Span]
    ) -> None:
        for child in node.named_children:  # type: ignore[attr-defined]
            ctype = child.type
            definition = child
            span_node = child
            if ctype == "decorated_definition":
                definition = child.child_by_field_name("definition")
                if definition is None:
                    continue
                ctype = definition.type
            if ctype not in ("function_definition", "class_definition"):
                # descend through blocks / if TYPE_CHECKING / try wrappers
                if ctype in ("block", "if_statement", "try_statement", "with_statement",
                             "else_clause", "elif_clause", "except_clause", "finally_clause"):
                    self._ts_collect(child, data, scope, out)
                continue

            name_node = definition.child_by_field_name("name")
            name = _ts_text(name_node, data) if name_node is not None else "<anonymous>"
            qualname = ".".join([*scope, name])
            start = span_node.start_point[0] + 1
            end = span_node.end_point[0] + 1

            if ctype == "function_definition":
                out.append(
                    _Span(
                        qualname=qualname,
                        kind=ChunkKind.METHOD if scope else ChunkKind.FUNCTION,
                        start=start,
                        end=end,
                    )
                )
                continue

            body = definition.child_by_field_name("body")
            body_start = body.start_point[0] + 1 if body is not None else start
            out.append(
                _Span(qualname=qualname, kind=ChunkKind.CLASS, start=start, end=end,
                      body_start=body_start)
            )
            if body is not None:
                self._ts_collect(body, data, [*scope, name], out)

    # --------------------------------------------------------------- ast walk
    def _spans_ast(self, source: str) -> list[_Span]:
        tree = ast.parse(source)
        out: list[_Span] = []

        def visit(body: Iterable[ast.stmt], scope: list[str]) -> None:
            for node in body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    qualname = ".".join([*scope, node.name])
                    start = min(
                        [node.lineno, *[d.lineno for d in node.decorator_list]]
                    )
                    end = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
                    if isinstance(node, ast.ClassDef):
                        out.append(
                            _Span(qualname=qualname, kind=ChunkKind.CLASS, start=start, end=end,
                                  body_start=node.body[0].lineno if node.body else start)
                        )
                        visit(node.body, [*scope, node.name])
                    else:
                        out.append(
                            _Span(
                                qualname=qualname,
                                kind=ChunkKind.METHOD if scope else ChunkKind.FUNCTION,
                                start=start,
                                end=end,
                            )
                        )
                elif isinstance(node, ast.If | ast.Try | ast.With | ast.AsyncWith):
                    visit(node.body, scope)
                    visit(getattr(node, "orelse", []), scope)
                    for handler in getattr(node, "handlers", []):
                        visit(handler.body, scope)

        visit(tree.body, [])
        out.sort(key=lambda s: (s.start, s.end))
        return out

    # ------------------------------------------------------- symbol resolution
    def symbols_for_lines(
        self, source: str, path: str, lines: Sequence[int]
    ) -> list[ChangedSymbol]:
        """Map line numbers to the innermost function/class that encloses them."""
        spans = self.spans(source)
        hits: dict[str, ChangedSymbol] = {}
        for line in lines:
            enclosing = [s for s in spans if s.contains(line)]
            if enclosing:
                # innermost = smallest span
                best = min(enclosing, key=lambda s: s.n_lines)
                key = best.qualname
                if key in hits:
                    hits[key] = hits[key].model_copy(
                        update={"added_lines": hits[key].added_lines + 1}
                    )
                else:
                    hits[key] = ChangedSymbol(
                        path=path,
                        qualname=best.qualname,
                        kind=str(best.kind),
                        start_line=best.start,
                        end_line=best.end,
                        added_lines=1,
                    )
            else:
                key = "<module>"
                if key in hits:
                    hits[key] = hits[key].model_copy(
                        update={"added_lines": hits[key].added_lines + 1}
                    )
                else:
                    hits[key] = ChangedSymbol(
                        path=path, qualname="<module>", kind="module",
                        start_line=line, end_line=line, added_lines=1,
                    )
        return sorted(hits.values(), key=lambda s: -s.churn)

    def enclosing_source(self, source: str, lines: Sequence[int]) -> list[str]:
        """Full text of every symbol touched by `lines` -- the generator's anchor."""
        spans = self.spans(source)
        src_lines = source.splitlines()
        chosen: dict[str, tuple[int, int]] = {}
        for line in lines:
            enclosing = [s for s in spans if s.contains(line)]
            if not enclosing:
                continue
            best = min(enclosing, key=lambda s: s.n_lines)
            chosen[best.qualname] = (best.start, best.end)
        return ["\n".join(src_lines[a - 1 : b]) for a, b in chosen.values()]


def _ts_text(node: object, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")  # type: ignore[attr-defined]


def _contiguous(numbers: Sequence[int]) -> list[tuple[int, int]]:
    """Collapse a sorted line list into (start, end) runs."""
    out: list[tuple[int, int]] = []
    for n in numbers:
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


# ---------------------------------------------------------------------------
# module-level convenience API
# ---------------------------------------------------------------------------


def chunk_source(source: str, path: str, **kwargs: object) -> list[CodeChunk]:
    return PythonChunker().chunk_source(source, path, **kwargs)  # type: ignore[arg-type]


def iter_python_files(
    root: Path, *, include_tests: bool = False, limit: int | None = None
) -> Iterator[Path]:
    """Walk a checkout, skipping vendored and generated trees."""
    from irtg.diff.parse import is_test_path

    count = 0
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if any(p in _SKIP_DIRS for p in rel_parts):
            continue
        rel = "/".join(rel_parts)
        if not include_tests and is_test_path(rel):
            continue
        yield path
        count += 1
        if limit is not None and count >= limit:
            return


def chunk_repo(
    root: Path | str,
    *,
    repo: str = "",
    commit: str = "",
    include_tests: bool = False,
    max_files: int | None = None,
    max_lines: int | None = None,
) -> list[CodeChunk]:
    """Chunk an entire checkout. This is the Phase 1 indexing input."""
    root = Path(root)
    chunker = PythonChunker(max_lines=max_lines)
    out: list[CodeChunk] = []
    n_files = 0
    for file_path in iter_python_files(root, include_tests=include_tests, limit=max_files):
        out.extend(chunker.chunk_file(file_path, root=root, repo=repo, commit=commit))
        n_files += 1
    log.info("chunked %d file(s) into %d chunk(s) from %s", n_files, len(out), root)
    return out


def locate_changed_symbols(
    patch_text: str,
    repo_root: Path | str,
    *,
    pre_change: bool = True,
) -> list[ChangedSymbol]:
    """Refine Phase 0's section-header guesses against the real AST.

    `repo_root` must be a checkout of the tree the line numbers refer to: the
    pre-change (buggy) tree by default, since that is the tree the generated
    test first runs against.

    Takes the raw patch text rather than a `ParsedDiff` on purpose -- a diff
    cannot be losslessly reassembled from per-file fragments.
    """
    from irtg.diff.parse import changed_line_map

    root = Path(repo_root)
    chunker = PythonChunker()
    line_map = changed_line_map(patch_text)
    if pre_change:
        lines_by_file = {
            path: line_map.pre.get(path) or line_map.pre_anchor.get(path, set())
            for path in set(line_map.pre) | set(line_map.pre_anchor)
        }
    else:
        lines_by_file = line_map.post

    out: list[ChangedSymbol] = []
    for rel, lines in lines_by_file.items():
        if not rel.endswith(".py") or not lines:
            continue
        target = root / rel
        if not target.exists():
            continue
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out.extend(chunker.symbols_for_lines(source, rel, sorted(lines)))
    return sorted(out, key=lambda s: -s.churn)


def enclosing_symbol_sources(
    patch_text: str, repo_root: Path | str, *, pre_change: bool = True
) -> dict[str, str]:
    """Full pre-change source of every symbol the diff touches.

    This is the single most valuable piece of context for test generation: the
    complete, callable definition of the code under change, as the generated
    test will first see it.
    """
    from irtg.diff.parse import changed_line_map

    root = Path(repo_root)
    chunker = PythonChunker()
    line_map = changed_line_map(patch_text)
    out: dict[str, str] = {}
    paths = (
        set(line_map.pre) | set(line_map.pre_anchor) if pre_change else set(line_map.post)
    )
    for rel in paths:
        if not rel.endswith(".py"):
            continue
        target = root / rel
        if not target.exists():
            continue
        lines = (
            (line_map.pre.get(rel) or line_map.pre_anchor.get(rel, set()))
            if pre_change
            else line_map.post.get(rel, set())
        )
        if not lines:
            continue
        source = target.read_text(encoding="utf-8", errors="replace")
        for idx, body in enumerate(chunker.enclosing_source(source, sorted(lines))):
            out[f"{rel}#{idx}"] = body
    return out
