"""Turning SWE-bench test identifiers into something pytest can run.

`FAIL_TO_PASS` and `PASS_TO_PASS` are not written in one format, because the
projects in the benchmark do not use one runner. Three appear in SWE-bench Lite:

1. pytest node ids -- ``tests/test_x.py::TestC::test_y``
   (flask, pytest, sphinx, xarray, pylint, requests, ...)
2. unittest, django's runner style -- ``test_y (module.path.TestC)``
   (django: 114 of the 300 Lite instances)
3. bare function names -- ``test_ccode_sinc``
   (sympy: 77 of the 300, run through sympy's own test driver)

Passing form 2 or 3 to pytest yields "no tests ran", which `classify` reports as
`COLLECTION_ERROR`. Left unhandled, that would silently break the gold baseline
and the PASS_TO_PASS regression check on two thirds of the benchmark -- and,
worse, it would look like a harness result rather than a parsing bug.

Resolution is done against the real checkout rather than from a hardcoded table
per repository: the dotted module is turned into candidate paths and each is
checked for existence. Unresolvable ids are returned separately so the caller can
report them instead of quietly dropping them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from irtg.log import get_logger

log = get_logger(__name__)

# test_method (dotted.module.TestClass)
_UNITTEST = re.compile(r"^(?P<name>[\w<>.]+)\s*\(\s*(?P<dotted>[\w.]+)\s*\)\s*$")
_BARE = re.compile(r"^[A-Za-z_]\w*$")

#: Directories that commonly hold a project's test suite.
_TEST_ROOTS = ("", "tests", "test", "testing", "src")


class NodeIdStyle(StrEnum):
    PYTEST = "pytest"
    UNITTEST = "unittest"
    BARE = "bare"
    UNKNOWN = "unknown"


def classify_node_id(raw: str) -> NodeIdStyle:
    text = raw.strip()
    if not text:
        return NodeIdStyle.UNKNOWN
    if "::" in text:
        return NodeIdStyle.PYTEST
    if _UNITTEST.match(text):
        return NodeIdStyle.UNITTEST
    if _BARE.match(text):
        return NodeIdStyle.BARE
    return NodeIdStyle.UNKNOWN


@dataclass(slots=True)
class RunPlan:
    """How to ask pytest for a set of benchmark test ids."""

    targets: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    styles: set[NodeIdStyle] = field(default_factory=set)

    @property
    def runnable(self) -> bool:
        return bool(self.targets)

    def describe(self) -> str:
        parts = [f"{len(self.targets)} target(s)"]
        if self.extra_args:
            parts.append(f"args {' '.join(self.extra_args)}")
        if self.unresolved:
            parts.append(f"{len(self.unresolved)} unresolved")
        return ", ".join(parts)


def _module_candidates(dotted: str) -> list[str]:
    """Candidate file paths for a dotted module, with and without a trailing class.

    ``test_utils.tests.OverrideSettingsTests`` could be the module
    ``test_utils/tests/OverrideSettingsTests.py`` (unlikely) or the class
    ``OverrideSettingsTests`` inside ``test_utils/tests.py`` (usual). Both are
    offered; existence on disk decides.
    """
    parts = dotted.split(".")
    out: list[tuple[str, str]] = [("/".join(parts) + ".py", "")]
    if len(parts) > 1:
        out.append(("/".join(parts[:-1]) + ".py", parts[-1]))
    if len(parts) > 2:
        out.append(("/".join(parts[:-2]) + ".py", parts[-2]))
    seen: list[str] = []
    for rel, klass in out:
        for root in _TEST_ROOTS:
            candidate = f"{root}/{rel}" if root else rel
            entry = f"{candidate}|{klass}"
            if entry not in seen:
                seen.append(entry)
    return seen


def _resolve_unittest_id(tree: Path, raw: str) -> str | None:
    match = _UNITTEST.match(raw.strip())
    if match is None:
        return None
    name = match.group("name")
    dotted = match.group("dotted")

    for entry in _module_candidates(dotted):
        rel, klass = entry.split("|", 1)
        if (tree / rel).is_file():
            return f"{rel}::{klass}::{name}" if klass else f"{rel}::{name}"
    return None


def _test_files_from_patch(test_patch: str) -> list[str]:
    from irtg.diff.parse import parse_patch

    return [f.path for f in parse_patch(test_patch).files if f.path.endswith(".py")]


def build_run_plan(
    tree: Path | str,
    node_ids: Sequence[str],
    *,
    test_patch: str = "",
    fallback_paths: Sequence[str] = (),
) -> RunPlan:
    """Translate benchmark test ids into pytest targets for `tree`."""
    tree = Path(tree)
    plan = RunPlan()
    bare: list[str] = []

    for raw in node_ids:
        style = classify_node_id(raw)
        plan.styles.add(style)

        if style is NodeIdStyle.PYTEST:
            path = raw.split("::", 1)[0]
            if (tree / path).exists():
                plan.targets.append(raw)
            else:
                plan.unresolved.append(raw)
            continue

        if style is NodeIdStyle.UNITTEST:
            resolved = _resolve_unittest_id(tree, raw)
            if resolved:
                plan.targets.append(resolved)
            else:
                plan.unresolved.append(raw)
            continue

        if style is NodeIdStyle.BARE:
            bare.append(raw.strip())
            continue

        plan.unresolved.append(raw)

    if bare:
        # A bare function name carries no file. Select by name (`-k`) over the
        # files the gold test patch touches, which is where those tests live.
        files = [
            path
            for path in (_test_files_from_patch(test_patch) or list(fallback_paths))
            if (tree / path).exists()
        ]
        if files:
            plan.targets.extend(files)
            plan.extra_args += ["-k", " or ".join(dict.fromkeys(bare))]
        else:
            plan.unresolved.extend(bare)

    # De-duplicate while preserving order.
    plan.targets = list(dict.fromkeys(plan.targets))
    if plan.unresolved:
        log.warning(
            "could not resolve %d test id(s) against %s (e.g. %r)",
            len(plan.unresolved), tree.name, plan.unresolved[0],
        )
    return plan
