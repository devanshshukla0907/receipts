"""C3 Weakening: did the PR make the existing tests easier to pass?

The cheapest way to make CI green is to weaken the tests. C3 compares every
modified or deleted test file between the merge-base and head, at the AST level
(so reformatting and comments never trigger it), and reports:

* test files deleted, and test functions removed;
* skip / xfail markers added (decorators or `pytest.skip()` calls in the body);
* fewer assertions in a test that still exists.

Every finding is a WARN, never a FAIL: removing an obsolete test is a normal
part of maintenance. The point is that a reviewer sees it instead of missing it
in a 40-file diff.
"""

from __future__ import annotations

import ast
import time

from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.subject import CollectedTest, Subject, collect_tests

CHECK_ID = "C3"
NAME = "Weakening: tests were not made easier to pass"

_SKIP_MARKS = {"skip", "skipif", "xfail"}
_SKIP_CALLS = {"skip", "xfail", "skipTest"}
_UNITTEST_SKIPS = {"skip", "skipIf", "skipUnless", "expectedFailure"}


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Name):
        return node.id
    return ""


def skip_markers(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Skip/xfail markers on or inside a test, as readable strings."""
    found: set[str] = set()
    for dec in fn.decorator_list:
        name = _dotted(dec)
        last = name.rsplit(".", 1)[-1]
        if (".mark." in f".{name}" and last in _SKIP_MARKS) or (
            name.startswith("unittest.") and last in _UNITTEST_SKIPS
        ):
            found.add(f"@{name}")
    body_nodes = (n for stmt in fn.body for n in ast.walk(stmt))
    for node in body_nodes:
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name.rsplit(".", 1)[-1] in _SKIP_CALLS and (
                name.startswith("pytest.") or name.startswith("self.")
            ):
                found.add(f"{name}()")
    return found


def assertion_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Meaningful assertions: `assert x` (not `assert True`), `self.assert*()`,
    and `pytest.raises` / `pytest.warns` blocks."""
    count = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            if not (isinstance(node.test, ast.Constant) and node.test.value):
                count += 1
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            last = name.rsplit(".", 1)[-1]
            if name.startswith("self.") and last.startswith("assert"):
                count += 1
            elif name in ("pytest.raises", "pytest.warns", "pytest.deprecated_call"):
                count += 1
    return count


def _by_id(tests: list[CollectedTest]) -> dict[str, CollectedTest]:
    return {t.node_id: t for t in tests}


def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    findings: list[Finding] = []
    examined = 0

    for f in subject.test_files:
        if f.status == "A":
            continue
        before_src = subject.read(subject.merge_base, f.path)
        if before_src is None:
            continue
        examined += 1
        before = _by_id(collect_tests(f.path, before_src))

        if f.status == "D":
            findings.append(
                Finding(
                    code="C3.file_deleted",
                    message=f"Test file deleted with {len(before)} test(s) in it.",
                    severity=Severity.WARNING,
                    path=f.path,
                    detail=", ".join(t.name for t in before.values())[:400],
                )
            )
            continue

        after_src = subject.read(subject.head_sha, f.path) or ""
        after = _by_id(collect_tests(f.path, after_src))

        for node_id, old in before.items():
            new = after.get(node_id)
            if new is None:
                findings.append(
                    Finding(
                        code="C3.test_removed",
                        message=f"Test {old.name} was removed.",
                        severity=Severity.WARNING,
                        path=f.path,
                        line=old.start,
                    )
                )
                continue
            added_skips = skip_markers(new.node) - skip_markers(old.node)
            if added_skips:
                findings.append(
                    Finding(
                        code="C3.skip_added",
                        message=f"Test {new.name} is now skipped or expected to fail "
                        f"({', '.join(sorted(added_skips))}).",
                        severity=Severity.WARNING,
                        path=f.path,
                        line=new.start,
                    )
                )
            n_old, n_new = assertion_count(old.node), assertion_count(new.node)
            if n_new < n_old:
                findings.append(
                    Finding(
                        code="C3.assert_removed",
                        message=f"Test {new.name} has fewer assertions ({n_old} -> {n_new}).",
                        severity=Severity.WARNING,
                        path=f.path,
                        line=new.start,
                    )
                )

    duration = round(time.perf_counter() - started, 3)
    facts: dict[str, str | int | float | bool | None] = {
        "files_examined": examined,
        "weakenings": len(findings),
    }
    if not examined:
        return CheckResult(
            check_id=CHECK_ID,
            name=NAME,
            status=CheckStatus.SKIPPED,
            summary="No existing test file was modified or deleted.",
            duration_seconds=duration,
            facts=facts,
        )
    if findings:
        return CheckResult(
            check_id=CHECK_ID,
            name=NAME,
            status=CheckStatus.WARN,
            summary=f"{len(findings)} test weakening(s) in {examined} modified test file(s).",
            findings=findings,
            duration_seconds=duration,
            facts=facts,
        )
    return CheckResult(
        check_id=CHECK_ID,
        name=NAME,
        status=CheckStatus.PASS,
        summary=f"{examined} modified test file(s); no test removed, skipped or weakened.",
        duration_seconds=duration,
        facts=facts,
    )
