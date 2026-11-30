"""The verdict: an ordered list of rules, first match wins.

Why rules and not a score: a maintainer must be able to read *why* a PR got its
label and argue with it. "Contradicted because tests/test_x.py::test_y passed
on base and fails on head" can be checked in a minute; "0.37" cannot. The rules
are listed by `receipts explain`, and the one that fired is in every report.

Order matters and encodes two policies:

* **Inconclusive before Contradicted.** If infrastructure failed we do not know
  enough to accuse anyone. Being wrong about a genuine newcomer's PR is the
  most expensive mistake this tool can make.
* **Contradicted before Verified.** One real regression outweighs any number
  of passing tests.
"""

from __future__ import annotations

from dataclasses import dataclass

from irtg.receipts.models import CheckResult, CheckStatus, RuleTrace, Severity, Verdict
from irtg.receipts.subject import Subject


@dataclass(frozen=True, slots=True)
class Rule:
    number: int
    verdict: Verdict
    description: str


RULES: tuple[Rule, ...] = (
    Rule(1, Verdict.NOT_APPLICABLE, "The PR changes no Python source and no tests."),
    Rule(2, Verdict.INCONCLUSIVE, "An infrastructure error stopped a check that was needed."),
    Rule(
        3,
        Verdict.CONTRADICTED,
        "Evidence against the PR: an existing test broke (C2), a PR test fails on the PR's "
        "own code (C1), a new import resolves nowhere (C4), the PR adds a secret or a "
        "vulnerable/malicious dependency (C6), or a supply-chain attack pattern such as a "
        "backdoor, credential stealer or hidden Unicode (C7).",
    ),
    Rule(
        4,
        Verdict.VERIFIED,
        "At least one PR test fails without the fix and passes with it (C1), and nothing "
        "contradicts the PR.",
    ),
    Rule(
        5,
        Verdict.VERIFIED_WITH_WARNINGS,
        "As rule 4, but tests were weakened (C3), a dependency is undeclared (C4), the "
        "PR tests only fail at import time without the fix (C1), or a risky security or "
        "supply-chain pattern, rule match or data-flow path needs a human look (C6, C7, C8), "
        "or the PR's tests reached for the network, wrote outside the workspace or started a "
        "shell or network tool (C9).",
    ),
    Rule(
        6,
        Verdict.UNPROVEN,
        "Source changed, but no PR test fails without the fix (or the PR has no tests).",
    ),
    Rule(7, Verdict.NOT_APPLICABLE, "Test-only or non-code change with nothing contradicting it."),
)


def _rule(n: int) -> Rule:
    return RULES[n - 1]


def decide(subject: Subject, checks: list[CheckResult]) -> RuleTrace:
    by_id = {c.check_id: c for c in checks}
    c1 = by_id.get("C1")

    def trace(n: int, reason: str) -> RuleTrace:
        return RuleTrace(rule=n, verdict=_rule(n).verdict, reason=reason)

    security = [c for c in checks if c.check_id in ("C6", "C7", "C8")]
    security_fail = [c for c in security if c.status is CheckStatus.FAIL]
    security_warn = sum(len(c.findings) for c in security if c.status is CheckStatus.WARN)
    if not subject.source_files and not subject.test_files and not security_fail:
        if security_warn:
            return trace(1, f"No Python code to execute, so the fix cannot be verified by running tests; "
                            f"static analysis found {security_warn} issue(s) for review (see C6-C8).")
        return trace(1, "No Python source or test files changed.")

    errored = [c for c in checks if c.status is CheckStatus.ERROR]
    if errored:
        return trace(2, "; ".join(f"{c.check_id}: {c.summary}" for c in errored))

    failed = [c for c in checks if c.status is CheckStatus.FAIL]
    if failed:
        first = next((f for c in failed for f in c.findings if f.severity is Severity.ERROR), None)
        reason = "; ".join(f"{c.check_id}: {c.summary}" for c in failed)
        if first is not None:
            reason += f" (e.g. {first.message})"
        return trace(3, reason)

    if c1 is not None and c1.status is CheckStatus.PASS:
        warnings = [
            f
            for c in checks
            for f in c.findings
            if f.severity is Severity.WARNING and f.code != "C1.vacuous"
        ]
        if warnings:
            return trace(
                5,
                f"{c1.summary} Warnings: "
                + "; ".join(sorted({w.code for w in warnings})),
            )
        return trace(4, c1.summary)

    if subject.source_files:
        reason = c1.summary if c1 is not None else "C1 did not run."
        return trace(6, reason)

    return trace(7, "No source code changed; there is no fix to verify.")


def exit_code(verdict: Verdict, fail_on: set[Verdict]) -> int:
    """0 unless the verdict is one the caller asked to fail the build on."""
    return verdict.exit_code if verdict in fail_on else 0
