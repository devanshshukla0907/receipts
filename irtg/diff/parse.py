"""Syntactic diff parsing. No model involved, no repository required.

This is deliberately the dumbest layer in the system: everything here is
deterministic and cheap, so the expensive layers (retrieval, generation) get a
reliable skeleton to hang off. Symbol names recovered here come from hunk
section headers; `irtg.chunking` refines them against the real AST when a
checkout is available.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as dataclass_field

from unidiff import PatchSet
from unidiff.errors import UnidiffParseError

from irtg.log import get_logger
from irtg.models import ChangedSymbol, FileDiff, ParsedDiff

log = get_logger(__name__)

# `@@ -1,5 +1,7 @@ def slugify(value):`  ->  slugify
_SECTION_DEF = re.compile(r"\b(?:async\s+)?def\s+([A-Za-z_]\w*)")
_SECTION_CLASS = re.compile(r"\bclass\s+([A-Za-z_]\w*)")

_TEST_DIR_PARTS = {"tests", "test", "testing", "_test", "spec"}


def is_test_path(path: str) -> bool:
    """Heuristic but strict: we must never count a generated test file as source."""
    if not path:
        return False
    norm = path.replace("\\", "/").lower()
    parts = norm.split("/")
    name = parts[-1]
    if name in {"conftest.py", "tox.ini", "pytest.ini"}:
        return True
    if any(p in _TEST_DIR_PARTS for p in parts[:-1]):
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name.endswith("_tests.py"):
        return True
    return False


def _symbol_from_section_header(header: str) -> tuple[str, str] | None:
    """Return (qualname, kind) from a hunk section header, if it names one."""
    if not header:
        return None
    m = _SECTION_DEF.search(header)
    if m:
        return m.group(1), "function"
    m = _SECTION_CLASS.search(header)
    if m:
        return m.group(1), "class"
    return None


def parse_patch(patch_text: str) -> ParsedDiff:
    """Parse a unified diff into a `ParsedDiff`.

    Tolerant by design: a malformed patch yields an empty result plus a warning
    rather than aborting a 300-instance benchmark run.
    """
    if not patch_text or not patch_text.strip():
        return ParsedDiff()

    try:
        patch = PatchSet.from_string(patch_text)
    except (UnidiffParseError, Exception) as exc:  # noqa: BLE001 - see docstring
        log.warning("could not parse patch (%s); returning empty ParsedDiff", exc)
        return ParsedDiff()

    files: list[FileDiff] = []
    symbols: dict[tuple[str, str], ChangedSymbol] = {}

    for pf in patch:
        path = (pf.path or "").replace("\\", "/")
        source_path = (pf.source_file or "").removeprefix("a/")
        added = sum(1 for h in pf for ln in h if ln.is_added)
        removed = sum(1 for h in pf for ln in h if ln.is_removed)
        hunk_ranges = [
            (int(h.target_start), int(h.target_start) + int(h.target_length) - 1) for h in pf
        ]
        fd = FileDiff(
            path=path,
            old_path=source_path if source_path and source_path != path else None,
            is_new=bool(pf.is_added_file),
            is_deleted=bool(pf.is_removed_file),
            is_test_file=is_test_path(path),
            added_lines=added,
            removed_lines=removed,
            hunk_ranges=hunk_ranges,
            patch_text=str(pf),
        )
        files.append(fd)

        if fd.is_test_file:
            continue

        for hunk in pf:
            found = _symbol_from_section_header(hunk.section_header or "")
            h_added = sum(1 for ln in hunk if ln.is_added)
            h_removed = sum(1 for ln in hunk if ln.is_removed)
            if found:
                qualname, kind = found
            else:
                qualname, kind = f"<module>:{hunk.target_start}", "module"
            key = (path, qualname)
            if key in symbols:
                existing = symbols[key]
                symbols[key] = existing.model_copy(
                    update={
                        "added_lines": existing.added_lines + h_added,
                        "removed_lines": existing.removed_lines + h_removed,
                        "end_line": max(
                            existing.end_line,
                            int(hunk.target_start) + int(hunk.target_length) - 1,
                        ),
                    }
                )
            else:
                symbols[key] = ChangedSymbol(
                    path=path,
                    qualname=qualname,
                    kind=kind,
                    start_line=int(hunk.target_start),
                    end_line=int(hunk.target_start) + int(hunk.target_length) - 1,
                    added_lines=h_added,
                    removed_lines=h_removed,
                )

    ranked = sorted(symbols.values(), key=lambda s: -s.churn)
    return ParsedDiff(files=files, changed_symbols=ranked)


@dataclass(slots=True)
class ChangedLines:
    """Line numbers touched by a diff, in both numbering schemes.

    * `post` -- added lines, in post-change numbering. This is what coverage.py
      reports against the fixed tree.
    * `pre` -- removed lines, in pre-change numbering.
    * `pre_anchor` -- per-hunk anchor lines in pre-change numbering: the removed
      lines where a hunk has any, otherwise the hunk's context lines. A pure
      *addition* removes nothing, so `pre` is empty for it and there would be
      nothing to locate in the buggy tree; the surrounding context still pins
      down which function the change belongs to.
    """

    post: dict[str, set[int]]
    pre: dict[str, set[int]]
    pre_anchor: dict[str, set[int]] = dataclass_field(default_factory=dict)

    @property
    def total_post(self) -> int:
        return sum(len(v) for v in self.post.values())


def changed_line_map(patch_text: str, *, include_tests: bool = False) -> ChangedLines:
    """Map each changed source file to the line numbers the diff touches."""
    post: dict[str, set[int]] = defaultdict(set)
    pre: dict[str, set[int]] = defaultdict(set)
    anchor: dict[str, set[int]] = defaultdict(set)
    if not patch_text or not patch_text.strip():
        return ChangedLines(post={}, pre={}, pre_anchor={})
    try:
        patch = PatchSet.from_string(patch_text)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not parse patch for changed lines (%s)", exc)
        return ChangedLines(post={}, pre={}, pre_anchor={})

    for pf in patch:
        path = (pf.path or "").replace("\\", "/")
        if not include_tests and is_test_path(path):
            continue
        for hunk in pf:
            removed_here: set[int] = set()
            context_here: set[int] = set()
            has_change = False
            for line in hunk:
                if line.is_added and line.target_line_no:
                    post[path].add(int(line.target_line_no))
                    has_change = True
                elif line.is_removed and line.source_line_no:
                    removed_here.add(int(line.source_line_no))
                    has_change = True
                elif line.is_context and line.source_line_no:
                    context_here.add(int(line.source_line_no))
            pre[path].update(removed_here)
            if has_change:
                anchor[path].update(removed_here or context_here)

    return ChangedLines(post=dict(post), pre=dict(pre), pre_anchor=dict(anchor))


def split_source_and_test_patch(patch_text: str) -> tuple[str, str]:
    """Split a combined diff into (source changes, test changes).

    SWE-bench keeps these apart already, but mined commits do not -- and we must
    never let the developer's own test leak into the tree we evaluate against.
    """
    if not patch_text.strip():
        return "", ""
    try:
        patch = PatchSet.from_string(patch_text)
    except Exception:  # noqa: BLE001
        return patch_text, ""
    src = [str(pf) for pf in patch if not is_test_path(pf.path or "")]
    tests = [str(pf) for pf in patch if is_test_path(pf.path or "")]
    return "".join(src), "".join(tests)


def diff_digest(patch_text: str) -> str:
    """Stable short id for a diff -- used for cache keys and run ids."""
    return hashlib.sha256(patch_text.encode("utf-8", "replace")).hexdigest()[:12]


def render_diff_for_prompt(
    parsed: ParsedDiff,
    *,
    max_chars: int = 8000,
    source_only: bool = True,
) -> str:
    """Render the diff for a model prompt, budgeted and test-stripped.

    Ordering matters: files with the most churn come first, so truncation drops
    the least informative material.
    """
    files = parsed.source_files if source_only else list(parsed.files)
    files = sorted(files, key=lambda f: -(f.added_lines + f.removed_lines))
    out: list[str] = []
    used = 0
    for f in files:
        block = f.patch_text.strip()
        if not block:
            continue
        if used + len(block) > max_chars:
            remaining = max_chars - used
            if remaining > 400:
                out.append(block[:remaining] + "\n... [diff truncated]")
            else:
                out.append(f"... [{len(files) - len(out)} more changed file(s) omitted]")
            break
        out.append(block)
        used += len(block)
    return "\n".join(out)


def summarise_diff(parsed: ParsedDiff) -> str:
    """One-line human/telemetry summary."""
    return (
        f"{len(parsed.files)} file(s), +{sum(f.added_lines for f in parsed.files)}"
        f"/-{sum(f.removed_lines for f in parsed.files)}, "
        f"{len(parsed.changed_symbols)} symbol(s) touched"
    )
