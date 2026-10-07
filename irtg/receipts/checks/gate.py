"""C1 Gate: does any PR test fail when the PR's source changes are removed?

This is the core claim of Receipts. A test that passes with the fix and fails
without it is *observed* evidence that the fix changes behaviour the test
checks. A test that passes either way proves nothing about the fix, however
plausible it looks.

Strength levels, reported separately because they are not equally convincing:

* ``behavioural`` -- the test ran on the reverted tree and failed (assertion or
  exception inside the test).
* ``import-level`` -- the test could not even be collected on the reverted tree,
  usually because it imports a name the PR adds. That shows the test depends on
  the new code, not that the new code is correct. Reported as a warning.
"""

from __future__ import annotations

import time

from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.runner import Workspace
from irtg.receipts.subject import Subject

CHECK_ID = "C1"
NAME = "Gate: PR tests fail without the fix"


def run(subject: Subject, ws: Workspace) -> CheckResult:
    started = time.perf_counter()

    def done(status: CheckStatus, summary: str, **kw: object) -> CheckResult:
        return CheckResult(
            check_id=CHECK_ID,
            name=NAME,
            status=status,
            summary=summary,
            duration_seconds=round(time.perf_counter() - started, 3),
            **kw,  # type: ignore[arg-type]
        )

    ids = subject.pr_test_ids
    has_source = bool(subject.source_files)

    if not ids:
        if has_source:
            return done(
                CheckStatus.UNPROVEN,
                "The PR changes source code but adds or changes no tests, so nothing "
                "shows the change does what it claims.",
                findings=[
                    Finding(
                        code="C1.no_tests",
                        message="No test functions were added or modified by this PR.",
                        severity=Severity.WARNING,
                    )
                ],
            )
        return done(CheckStatus.SKIPPED, "No source or test changes to gate.")

    head = ws.run("head", ids, "c1-head")
    if head.infra_error:
        return done(CheckStatus.ERROR, f"Could not run PR tests: {head.infra_error}")
    head_out = head.outcomes(ids)
    outcomes = {"head": head_out}

    broken = [o for o in head_out if not o.passed and o.outcome != "skipped"]
    if broken:
        findings = [
            Finding(
                code="C1.fails_on_head",
                message=f"{o.node_id} does not pass on the PR's own code ({o.outcome}).",
                severity=Severity.ERROR,
                detail=o.message,
            )
            for o in broken
        ]
        if all(o.message.startswith("collection error") for o in broken):
            # Every failure is an import/collection problem on head: most often a
            # missing dependency in the runner environment, not a PR defect.
            return done(
                CheckStatus.ERROR,
                "PR tests could not be collected on head. Check that the project's "
                "dependencies are installed in the Receipts environment.",
                findings=findings,
                outcomes=outcomes,
            )
        return done(
            CheckStatus.FAIL,
            f"{len(broken)} of {len(ids)} PR test(s) fail on the PR's own code.",
            findings=findings,
            outcomes=outcomes,
        )

    runnable = [o.node_id for o in head_out if o.passed]
    if not runnable:
        return done(
            CheckStatus.UNPROVEN,
            "Every PR test was skipped on head, so none can gate the fix.",
            outcomes=outcomes,
        )

    if not has_source and not subject.non_test_files:
        return done(
            CheckStatus.SKIPPED,
            f"Test-only change: {len(runnable)} PR test(s) pass on head; nothing to revert.",
            outcomes=outcomes,
            facts={"mode": "test_only"},
        )

    reverted = ws.run("reverted", runnable, "c1-reverted")
    if reverted.infra_error:
        return done(
            CheckStatus.ERROR,
            f"Could not run PR tests without the fix: {reverted.infra_error}",
            outcomes=outcomes,
        )
    rev_out = reverted.outcomes(runnable)
    outcomes["reverted"] = rev_out

    import_level = [o for o in rev_out if _is_import_level(o.outcome, o.message)]
    behavioural = [o for o in rev_out if o.failed and o not in import_level]
    still_pass = [o for o in rev_out if o.passed]

    facts: dict[str, str | int | float | bool | None] = {
        "pr_tests": len(ids),
        "revealing_behavioural": len(behavioural),
        "revealing_import_level": len(import_level),
        "pass_without_fix": len(still_pass),
    }
    findings = [
        Finding(
            code="C1.revealing",
            message=f"{o.node_id} passes with the fix and fails without it.",
            detail=o.message,
        )
        for o in behavioural
    ]
    findings += [
        Finding(
            code="C1.vacuous",
            message=f"{o.node_id} passes with or without the fix; it does not test the change.",
            severity=Severity.WARNING,
        )
        for o in still_pass
    ]

    if behavioural:
        facts["strength"] = "behavioural"
        return done(
            CheckStatus.PASS,
            f"{len(behavioural)} of {len(runnable)} PR test(s) fail without the fix and "
            "pass with it.",
            findings=findings,
            outcomes=outcomes,
            facts=facts,
        )
    if import_level:
        facts["strength"] = "import-level"
        findings.append(
            Finding(
                code="C1.import_level",
                message="PR tests only fail without the fix because they cannot import "
                "it. That proves the tests use the new code, not that it behaves correctly.",
                severity=Severity.WARNING,
                detail="; ".join(o.message for o in import_level if o.message)[:400],
            )
        )
        return done(
            CheckStatus.PASS,
            f"{len(import_level)} PR test(s) fail without the fix, but only at import time.",
            findings=findings,
            outcomes=outcomes,
            facts=facts,
        )
    facts["strength"] = "none"
    return done(
        CheckStatus.UNPROVEN,
        f"All {len(runnable)} PR test(s) pass even with the fix removed, so they do not "
        "show that the fix works.",
        findings=findings,
        outcomes=outcomes,
        facts=facts,
    )


_IMPORT_MARKERS = ("ImportError", "ModuleNotFoundError", "cannot import name")


def _is_import_level(outcome: str, message: str) -> bool:
    """The test failed only because the code it imports does not exist yet."""
    if outcome == "missing" or message.startswith("collection error"):
        return True
    return outcome in ("failed", "error") and any(m in message[:200] for m in _IMPORT_MARKERS)
