"""Per-test outcomes from pytest's JUnit XML.

Why JUnit XML rather than parsing the terminal output: the terminal summary only
gives counts, and C1 needs *which* test failed on which tree. JUnit XML is
written by a plugin that ships with pytest itself (no extra dependency), works
identically inside a container, and has a stable schema.

Node id <-> JUnit mapping mirrors pytest's own `mangle_test_address`:
``tests/test_a.py::TestX::test_f[1]`` becomes classname ``tests.test_a.TestX``
and name ``test_f[1]``. We only ever convert *our* node ids into that form, so
the ambiguity of dots in the reverse direction never arises.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # noqa: N817 - parsing our own pytest output
from dataclasses import dataclass
from pathlib import Path

from irtg.receipts.models import TestOutcome


@dataclass(slots=True)
class JUnitCase:
    classname: str
    name: str
    outcome: str        # passed | failed | error | skipped
    message: str
    time: float

    @property
    def key(self) -> str:
        return f"{self.classname}::{self.name}" if self.classname else self.name

    @property
    def is_collection_error(self) -> bool:
        # pytest reports a module that failed to import as a testcase with an
        # empty classname and the dotted module path as its name.
        return self.outcome == "error" and not self.classname


def junit_address(node_id: str) -> tuple[str, str]:
    """(classname, name) that pytest writes for `node_id`."""
    path, bracket, params = node_id.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


def module_of(node_id: str) -> str:
    return re.sub(r"\.py$", "", node_id.split("::", 1)[0].replace("/", "."))


def parse_junit(path: Path) -> list[JUnitCase] | None:
    """All testcases in the report, or None if there is no readable report."""
    if not path.is_file():
        return None
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return None
    cases: list[JUnitCase] = []
    for case in root.iter("testcase"):
        outcome, message = "passed", ""
        for tag in ("failure", "error", "skipped"):
            child = case.find(tag)
            if child is not None:
                outcome = {"failure": "failed"}.get(tag, tag)
                message = (child.get("message") or (child.text or "")).strip()
                break
        cases.append(
            JUnitCase(
                classname=case.get("classname", ""),
                name=case.get("name", ""),
                outcome=outcome,
                message=" ".join(message.split())[:400],
                time=float(case.get("time") or 0.0),
            )
        )
    return cases


def outcomes_for(node_ids: list[str], cases: list[JUnitCase]) -> list[TestOutcome]:
    """Outcome per requested node id.

    A parametrized test maps to several cases; it passes only if all pass and
    fails if any fails. A test whose module failed to import is reported as an
    error carrying the collection message, and a test that simply is not in the
    report is ``missing`` (for example: it was deleted on this tree).
    """
    collection_errors = {c.name: c for c in cases if c.is_collection_error}
    out: list[TestOutcome] = []
    for node_id in node_ids:
        classname, name = junit_address(node_id)
        matched = [
            c
            for c in cases
            if c.classname == classname and (c.name == name or c.name.startswith(name + "["))
        ]
        if not matched:
            err = collection_errors.get(module_of(node_id))
            if err is not None:
                out.append(
                    TestOutcome(
                        node_id=node_id,
                        outcome="error",
                        message=f"collection error: {err.message}"[:400],
                    )
                )
            else:
                out.append(TestOutcome(node_id=node_id, outcome="missing"))
            continue
        failing = [c for c in matched if c.outcome in ("failed", "error")]
        if failing:
            outcome, message = failing[0].outcome, failing[0].message
        elif all(c.outcome == "skipped" for c in matched):
            outcome, message = "skipped", matched[0].message
        else:
            outcome, message = "passed", ""
        out.append(
            TestOutcome(
                node_id=node_id,
                outcome=outcome,
                message=message,
                duration_seconds=round(sum(c.time for c in matched), 4),
            )
        )
    return out
