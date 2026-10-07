"""C2 Regression: do existing tests that passed before the PR still pass?

Selection: running a project's full suite twice per PR is too slow for large
repos, so C2 picks the *related* test files -- existing test modules that import
a module the PR changed, ranked so exact-module importers come first -- and caps
them at `max_files`. The selection is printed in the report, so a reviewer can
see exactly what was and was not covered.

Only a pass -> fail transition counts. A test that already failed on the base
is pre-existing breakage and is not blamed on the PR. Tests the PR itself added
or changed are C1's job and are excluded here.
"""

from __future__ import annotations

import ast
import time
from pathlib import PurePosixPath

from irtg.receipts.junit import junit_address
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity, TestOutcome
from irtg.receipts.runner import Workspace
from irtg.receipts.subject import Subject, is_test_module
from irtg.vcs import git_text

CHECK_ID = "C2"
NAME = "Regression: existing tests still pass"


def module_name(path: str) -> str | None:
    """`src/pkg/mod.py` -> `pkg.mod`; `pkg/__init__.py` -> `pkg`."""
    p = PurePosixPath(path)
    if p.suffix != ".py":
        return None
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or None


def _imports(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
    return names


def _score(imported: set[str], changed: set[str]) -> int:
    """3 = imports a changed module exactly, 1 = imports its package, 0 = unrelated."""
    best = 0
    for mod in changed:
        for name in imported:
            if name == mod or name.startswith(mod + "."):
                return 3
            if mod.startswith(name + "."):
                best = max(best, 1)
    return best



def related_test_files(
    subject: Subject, max_files: int = 10, max_package_files: int = 5
) -> list[str]:
    """Existing test modules most likely to exercise the changed code.

    Tiers, strongest first:

    * imports a changed module exactly, and/or is named after it
      (``core.py`` -> ``test_core.py``);
    * only imports the enclosing package (``import click``). In a library,
      nearly every test does that, so this tier is used only when the first is
      empty, and capped lower.

    Within a tier, smaller files go first: under a time budget, covering more
    files beats finishing one huge stress suite.
    """
    changed = {m for f in subject.source_files if (m := module_name(f.path))}
    if not changed:
        return []
    listing = git_text(["ls-tree", "-r", "--name-only", subject.merge_base], subject.repo)
    candidates = [p for p in listing.splitlines() if is_test_module(p)]
    stems = {PurePosixPath(f.path).stem for f in subject.source_files} - {"__init__"}

    strong: list[tuple[int, int, str]] = []
    weak: list[tuple[int, int, str]] = []
    for path in candidates:
        source = subject.read(subject.merge_base, path) or ""
        score = _score(_imports(source), changed)
        name_match = PurePosixPath(path).stem.removeprefix("test_").removesuffix("_test")
        if name_match in stems:
            score += 2
        if score >= 2:
            strong.append((-score, len(source), path))
        elif score == 1:
            weak.append((-score, len(source), path))
    if strong:
        return [p for *_, p in sorted(strong)[:max_files]]
    return [p for *_, p in sorted(weak)[: min(max_files, max_package_files)]]


def run(
    subject: Subject, ws: Workspace, *, max_files: int = 10, budget_seconds: int = 300
) -> CheckResult:
    """Compare related tests on base vs head, one file at a time, within a budget.

    Per-file runs cost a little interpreter start-up each, but they turn a slow
    suite into *partial* evidence instead of none: files that finish are
    compared, files that do not are listed as not covered.
    """
    started = time.perf_counter()

    def elapsed() -> float:
        return time.perf_counter() - started

    def done(status: CheckStatus, summary: str, **kw: object) -> CheckResult:
        return CheckResult(
            check_id=CHECK_ID,
            name=NAME,
            status=status,
            summary=summary,
            duration_seconds=round(elapsed(), 3),
            **kw,  # type: ignore[arg-type]
        )

    if not subject.source_files:
        return done(CheckStatus.SKIPPED, "No source changes, so no regression risk to check.")

    deleted = {f.path for f in subject.files if f.status == "D"}
    files = [f for f in related_test_files(subject, max_files=max_files) if f not in deleted]
    if not files:
        return done(
            CheckStatus.SKIPPED,
            "No existing test module imports the changed code; nothing to compare.",
        )

    pr_keys = {"::".join(junit_address(i)) for i in subject.pr_test_ids}

    def is_pr_test(key: str) -> bool:
        # Parametrized cases carry a `[...]` suffix on the base name.
        return key.split("[", 1)[0] in pr_keys

    completed: list[str] = []
    not_covered: list[str] = []
    passed_before: list[str] = []
    regressions: list[TestOutcome] = []
    base_uncollectable = 0

    for i, path in enumerate(files):
        remaining = budget_seconds - elapsed()
        # Both trees must fit: give the base half of what is left (at least 10s).
        per_run = int(min(ws.config.timeout, remaining / 2))
        if per_run < 10:
            not_covered.extend(files[i:])
            break
        base = ws.run("base", [path], f"c2-base-{i}", timeout=per_run)
        if base.result.status.value == "timeout":
            not_covered.append(path)
            continue
        if base.infra_error:
            return done(CheckStatus.ERROR, f"Could not run base tests: {base.infra_error}")
        head = ws.run("head", [path], f"c2-head-{i}", timeout=max(per_run, 10))
        if head.result.status.value == "timeout":
            not_covered.append(path)
            continue
        if head.infra_error:
            return done(CheckStatus.ERROR, f"Could not run head tests: {head.infra_error}")
        completed.append(path)

        base_cases = [c for c in base.cases or [] if not c.is_collection_error]
        if not base_cases and base.cases:
            base_uncollectable += 1
        head_cases = {c.key: c for c in head.cases or []}
        head_collection = [c for c in head.cases or [] if c.is_collection_error]
        for case in base_cases:
            if case.outcome != "passed" or is_pr_test(case.key):
                continue
            passed_before.append(case.key)
            after = head_cases.get(case.key)
            if after is not None and after.outcome in ("failed", "error"):
                regressions.append(
                    TestOutcome(node_id=case.key, outcome=after.outcome, message=after.message)
                )
            elif after is None and head_collection:
                regressions.append(
                    TestOutcome(
                        node_id=case.key,
                        outcome="error",
                        message=f"collection error: {head_collection[0].message}",
                    )
                )

    facts: dict[str, str | int | float | bool | None] = {
        "files_selected": len(files),
        "files_compared": len(completed),
        "files_not_covered": len(not_covered),
        "passed_on_base": len(passed_before),
        "regressions": len(regressions),
        "selected": ", ".join(files)[:1000],
        "budget_seconds": budget_seconds,
    }
    outcomes = {"regressions": regressions}
    findings: list[Finding] = [
        Finding(
            code="C2.regression",
            message=f"{o.node_id} passed before the PR and "
            f"{'fails' if o.outcome == 'failed' else 'errors'} after it.",
            severity=Severity.ERROR,
            detail=o.message,
        )
        for o in regressions
    ]
    if not_covered:
        findings.append(
            Finding(
                code="C2.partial",
                message=f"{len(not_covered)} related test file(s) did not finish within the "
                f"{budget_seconds}s budget and were not compared.",
                severity=Severity.WARNING,
                detail=", ".join(not_covered)[:400],
            )
        )

    if regressions:
        return done(
            CheckStatus.FAIL,
            f"{len(regressions)} existing test(s) broke: passed on base, fail with the PR.",
            findings=findings,
            outcomes=outcomes,
            facts=facts,
        )
    if not completed:
        return done(
            CheckStatus.WARN,
            f"None of the {len(files)} related test file(s) finished within the budget.",
            findings=findings,
            facts=facts,
        )
    if not passed_before:
        if base_uncollectable == len(completed):
            return done(
                CheckStatus.ERROR,
                "Related tests could not be collected on the base; check the environment.",
                facts=facts,
            )
        return done(
            CheckStatus.SKIPPED,
            "No related test passed on the base; nothing to compare.",
            findings=findings,
            facts=facts,
        )
    status = CheckStatus.WARN if not_covered else CheckStatus.PASS
    return done(
        status,
        f"{len(passed_before)} related existing test(s) in {len(completed)} file(s) still pass"
        + (f"; {len(not_covered)} file(s) not covered." if not_covered else "."),
        findings=findings,
        outcomes=outcomes,
        facts=facts,
    )
