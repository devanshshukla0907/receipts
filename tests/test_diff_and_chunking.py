"""Phase 0 and Phase 1: diff parsing and AST chunking."""

from __future__ import annotations

from irtg.chunking import (
    PythonChunker,
    chunk_repo,
    enclosing_symbol_sources,
    locate_changed_symbols,
)
from irtg.diff.parse import (
    changed_line_map,
    is_test_path,
    parse_patch,
    render_diff_for_prompt,
    split_source_and_test_patch,
)
from irtg.models import ChunkKind

SAMPLE = '''\
"""Module docstring."""

import os

CONSTANT = 3


def top_level(a, b=2):
    """Doc."""
    return a + b


class Widget:
    """A widget."""

    slots = ()

    def __init__(self, name):
        self.name = name

    @property
    def label(self):
        return self.name.upper()

    async def fetch(self):
        return None


def _helper():
    def inner():
        return 1

    return inner()
'''


class TestTestPathDetection:
    def test_recognises_test_files(self):
        assert is_test_path("tests/test_a.py")
        assert is_test_path("pkg/tests/helpers.py")
        assert is_test_path("pkg/thing_test.py")
        assert is_test_path("conftest.py")

    def test_leaves_source_alone(self):
        assert not is_test_path("django/core/handlers.py")
        assert not is_test_path("pkg/latest.py")          # 'test' as a substring
        assert not is_test_path("")


class TestParsePatch:
    def test_parses_fixture_patch(self, chunk_instance):
        parsed = parse_patch(chunk_instance.patch)
        assert len(parsed.source_files) == 1
        assert parsed.source_files[0].path == "toybox/chunking.py"
        assert parsed.total_churn > 0

    def test_empty_and_malformed_patches_are_tolerated(self):
        assert parse_patch("").files == []
        assert parse_patch("not a diff at all\njust text\n").files == []

    def test_test_files_are_separated(self, chunk_instance):
        parsed = parse_patch(chunk_instance.test_patch)
        assert parsed.source_files == []
        assert len(parsed.test_files) == 1

    def test_split_source_and_test(self, chunk_instance):
        combined = chunk_instance.patch + chunk_instance.test_patch
        source, tests = split_source_and_test_patch(combined)
        assert "toybox/chunking.py" in source
        assert "toybox/chunking.py" not in tests
        assert "test_chunk_remainder" in tests

    def test_prompt_rendering_is_budgeted(self, chunk_instance):
        rendered = render_diff_for_prompt(parse_patch(chunk_instance.patch), max_chars=200)
        assert len(rendered) <= 260          # budget plus the truncation marker


class TestChangedLineMap:
    def test_added_lines_are_post_numbered(self, chunk_instance):
        mapping = changed_line_map(chunk_instance.patch)
        assert mapping.post["toybox/chunking.py"]
        assert mapping.total_post >= 1

    def test_pure_addition_still_has_a_pre_anchor(self, none_instance):
        """The None fix only adds lines, so `pre` is empty but the anchor is not."""
        mapping = changed_line_map(none_instance.patch)
        assert mapping.post["toybox/naming.py"]
        assert not mapping.pre.get("toybox/naming.py")
        assert mapping.pre_anchor["toybox/naming.py"]


class TestChunker:
    def test_functions_methods_and_classes(self):
        chunks = PythonChunker().chunk_source(SAMPLE, "sample.py")
        names = {(c.qualname, c.kind) for c in chunks}
        assert ("top_level", ChunkKind.FUNCTION) in names
        assert ("Widget", ChunkKind.CLASS) in names
        assert ("Widget.__init__", ChunkKind.METHOD) in names
        assert ("Widget.label", ChunkKind.METHOD) in names      # decorated
        assert ("Widget.fetch", ChunkKind.METHOD) in names      # async
        assert ("_helper", ChunkKind.FUNCTION) in names

    def test_nested_functions_stay_with_their_parent(self):
        chunks = PythonChunker().chunk_source(SAMPLE, "sample.py")
        helper = next(c for c in chunks if c.qualname == "_helper")
        assert "def inner" in helper.text
        assert not any(c.qualname == "inner" for c in chunks)

    def test_module_level_code_is_captured(self):
        chunks = PythonChunker().chunk_source(SAMPLE, "sample.py")
        module_chunks = [c for c in chunks if c.kind is ChunkKind.MODULE]
        assert module_chunks
        assert any("CONSTANT" in c.text for c in module_chunks)

    def test_large_symbols_are_windowed(self):
        body = "\n".join(f"    x = {i}" for i in range(50))
        source = f"def big():\n{body}\n"
        chunks = PythonChunker(max_lines=10).chunk_source(source, "big.py")
        parts = [c for c in chunks if c.qualname.startswith("big#part")]
        assert len(parts) >= 4

    def test_unparseable_source_does_not_raise(self):
        assert PythonChunker().chunk_source("def (((", "bad.py") is not None

    def test_chunk_ids_are_stable_and_unique(self):
        first = PythonChunker().chunk_source(SAMPLE, "sample.py")
        second = PythonChunker().chunk_source(SAMPLE, "sample.py")
        assert [c.chunk_id for c in first] == [c.chunk_id for c in second]
        assert len({c.chunk_id for c in first}) == len(first)


class TestRepoChunking:
    def test_skips_tests_by_default(self, fixture_repo):
        chunks = chunk_repo(fixture_repo, repo="irtg-fixtures/toybox")
        assert chunks
        assert all("tests/" not in c.path for c in chunks)
        assert any(c.qualname == "chunk" for c in chunks)


class TestChangedSymbolLocation:
    def test_locates_the_changed_function(self, chunk_instance, fixture_repo):
        symbols = locate_changed_symbols(chunk_instance.patch, fixture_repo)
        assert any(s.qualname == "chunk" and s.path == "toybox/chunking.py" for s in symbols)

    def test_locates_symbols_for_pure_additions(self, none_instance, fixture_repo):
        symbols = locate_changed_symbols(none_instance.patch, fixture_repo)
        assert any(s.qualname == "normalise_name" for s in symbols)

    def test_anchor_sources_are_complete_definitions(self, chunk_instance, fixture_repo):
        anchors = enclosing_symbol_sources(chunk_instance.patch, fixture_repo)
        assert anchors
        body = next(iter(anchors.values()))
        assert body.startswith("def chunk(")
        assert "return chunks" in body
