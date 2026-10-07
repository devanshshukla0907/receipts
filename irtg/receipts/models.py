"""Receipts domain model.

The JSON form of `ReceiptsReport` is a public contract: the GitHub Action, the
dashboard and third-party bots read it. Renaming or removing a field is a
breaking change and must bump `SCHEMA_VERSION`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

#: Bump on any breaking change to the JSON shape of `ReceiptsReport`.
SCHEMA_VERSION = "1"
TOOL_VERSION = "0.1.0"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Verdict(StrEnum):
    """The single answer a maintainer reads first."""

    VERIFIED = "verified"
    VERIFIED_WITH_WARNINGS = "verified_with_warnings"
    UNPROVEN = "unproven"
    CONTRADICTED = "contradicted"
    INCONCLUSIVE = "inconclusive"
    NOT_APPLICABLE = "not_applicable"

    @property
    def exit_code(self) -> int:
        """Default process exit code (overridable with ``--fail-on``)."""
        return _EXIT_CODES[self]

    @property
    def label(self) -> str:
        return _LABELS[self]


_EXIT_CODES = {
    Verdict.VERIFIED: 0,
    Verdict.VERIFIED_WITH_WARNINGS: 0,
    Verdict.NOT_APPLICABLE: 0,
    Verdict.CONTRADICTED: 1,
    Verdict.UNPROVEN: 2,
    Verdict.INCONCLUSIVE: 3,
}

_LABELS = {
    Verdict.VERIFIED: "Verified",
    Verdict.VERIFIED_WITH_WARNINGS: "Verified (with warnings)",
    Verdict.UNPROVEN: "Unproven",
    Verdict.CONTRADICTED: "Contradicted",
    Verdict.INCONCLUSIVE: "Inconclusive",
    Verdict.NOT_APPLICABLE: "Not applicable",
}


class CheckStatus(StrEnum):
    """Outcome of one check. Ordered roughly from good to bad."""

    PASS = "pass"          # evidence supports the PR
    WARN = "warn"          # something a reviewer should look at; not disqualifying
    FAIL = "fail"          # evidence contradicts the PR
    UNPROVEN = "unproven"  # the check ran but could not produce supporting evidence
    SKIPPED = "skipped"    # not applicable to this PR
    ERROR = "error"        # infrastructure prevented the check from running


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Finding(_Base):
    """One concrete, citable observation. Every verdict traces back to findings."""

    code: str                       # stable machine id, e.g. "C3.assert_removed"
    message: str                    # one plain-English sentence
    severity: Severity = Severity.INFO
    path: str | None = None
    line: int | None = None
    detail: str = ""                # captured output, AST excerpt, ...


class TestOutcome(_Base):
    """A single test's result on one tree, taken from JUnit XML."""

    __test__ = False  # not a pytest test class

    node_id: str
    outcome: str                    # passed | failed | error | skipped | missing
    message: str = ""
    duration_seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"

    @property
    def failed(self) -> bool:
        return self.outcome in ("failed", "error")


class CheckResult(_Base):
    check_id: str                   # "C1".."C4"
    name: str
    status: CheckStatus
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    duration_seconds: float = 0.0
    #: Per-test outcomes, keyed by tree label ("head", "reverted", "base").
    outcomes: dict[str, list[TestOutcome]] = Field(default_factory=dict)
    #: Check-specific structured facts (kept flat and JSON-friendly).
    facts: dict[str, str | int | float | bool | None] = Field(default_factory=dict)


class Claims(_Base):
    """What the PR says about itself. Used only to describe, never to decide."""

    issue_refs: list[int] = Field(default_factory=list)
    conventional_type: str | None = None    # fix, feat, docs, ...
    claims_fix: bool = False


class SubjectSummary(_Base):
    repo_path: str
    base_ref: str
    head_ref: str
    base_sha: str
    head_sha: str
    merge_base_sha: str
    source_files: list[str] = Field(default_factory=list)
    test_files: list[str] = Field(default_factory=list)
    other_files: list[str] = Field(default_factory=list)
    pr_test_ids: list[str] = Field(default_factory=list)


class RuleTrace(_Base):
    """Which verdict rule fired, and why. Printed verbatim in every report."""

    rule: int
    verdict: Verdict
    reason: str


class ReceiptsReport(_Base):
    schema_version: str = SCHEMA_VERSION
    tool_version: str = TOOL_VERSION
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    verdict: Verdict
    rule: RuleTrace
    subject: SubjectSummary
    claims: Claims = Field(default_factory=Claims)
    checks: list[CheckResult] = Field(default_factory=list)
    duration_seconds: float = 0.0
    backend: str = "subprocess"

    def check(self, check_id: str) -> CheckResult | None:
        return next((c for c in self.checks if c.check_id == check_id), None)
