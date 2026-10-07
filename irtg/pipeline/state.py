"""Pipeline state and scoring.

The graph is stateful, and this is the state. Keeping it in one typed object
(rather than a loose dict) means every node's contract is visible, and the object
that comes out of the graph is the object that gets persisted and reported.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from irtg.config import Settings, get_settings
from irtg.models import (
    BenchInstance,
    ChangeSummary,
    Condition,
    CoverageResult,
    ExecStatus,
    FaultRevealingVerdict,
    FlakinessSignals,
    GeneratedTest,
    InstanceResult,
    MutationResult,
    ParsedDiff,
    RetrievalBundle,
    ScoreBreakdown,
    TestReport,
)


@dataclass
class PipelineState:
    """Everything one (instance, condition) run needs and produces."""

    instance: BenchInstance
    condition: Condition
    run_id: str = "adhoc"
    settings: Settings = field(default_factory=get_settings)

    # phase outputs
    parsed_diff: ParsedDiff | None = None
    anchors: list[str] = field(default_factory=list)
    change_summary: ChangeSummary | None = None
    retrieval: RetrievalBundle | None = None
    context_text: str = ""
    tests: list[GeneratedTest] = field(default_factory=list)
    reports: list[TestReport] = field(default_factory=list)
    gold_verdict: FaultRevealingVerdict | None = None

    # bookkeeping
    #: Live `InstanceSandbox`, shared by the execute/mutate/gate nodes and torn
    #: down in `score`. Not serialised.
    sandbox: Any = None
    repo_path: Path | None = None
    mutation_targets: list[tuple[str, tuple[int, int] | None]] = field(default_factory=list)
    changed_lines: dict[str, set[int]] = field(default_factory=dict)
    llm_calls: int = 0
    jev_calls: int = 0
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    started_at: float = 0.0
    wall_seconds: float = 0.0

    # options
    run_mutation: bool = True
    run_coverage: bool = True
    run_flakiness: bool = True
    check_regressions: bool = True
    compare_gold: bool = False
    keep_worktrees: bool = False
    install_repo: bool = False

    def note(self, message: str) -> None:
        self.notes.append(message)

    def fail(self, message: str) -> None:
        self.errors.append(message)

    @property
    def failed(self) -> bool:
        return bool(self.errors)

    def to_result(self) -> InstanceResult:
        return InstanceResult(
            run_id=self.run_id,
            instance_id=self.instance.instance_id,
            condition=self.condition,
            repo=self.instance.repo,
            parsed_diff=self.parsed_diff,
            change_summary=self.change_summary,
            retrieval=self.retrieval,
            tests=list(self.reports),
            gold_verdict=self.gold_verdict,
            notes=list(self.notes),
            error="; ".join(self.errors)[:2000],
            wall_seconds=round(self.wall_seconds, 3),
            jev_calls=self.jev_calls,
            llm_calls=self.llm_calls,
        )


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------


def stability_component(signals: FlakinessSignals, verdict: FaultRevealingVerdict) -> float:
    """1.0 for a deterministic test, degrading with disagreement between runs."""
    if signals.runs == 0:
        # Not measured. Fall back to the single post-change run we do have.
        return 1.0 if verdict.passes_post else 0.0
    base = signals.pass_rate
    if not signals.is_deterministic:
        base *= 0.5
    if signals.duration_spread > 10:
        base *= 0.9
    return round(max(0.0, min(1.0, base)), 4)


def score_test_report(
    verdict: FaultRevealingVerdict,
    mutation: MutationResult,
    coverage: CoverageResult,
    signals: FlakinessSignals,
) -> ScoreBreakdown:
    """The composite Fault-Revealing Score.

    Weights live here, in code, and are reported alongside the number. The
    fault-revealing term dominates deliberately: a test that does not fail on the
    buggy tree is not a regression test, however much it covers.
    """
    return ScoreBreakdown(
        fault_revealing=1.0 if verdict.is_fault_revealing else 0.0,
        mutation=mutation.score if mutation.ran else 0.0,
        coverage=coverage.changed_line_rate if coverage.ran else 0.0,
        stability=stability_component(signals, verdict),
    )


def review_reasons(report: TestReport) -> list[str]:
    """Why a human should look at this test (feature 5).

    Escalate on uncertainty, not on failure: a confidently-wrong test is cheap to
    discard automatically, while a borderline one is exactly where a person adds
    value.
    """
    reasons: list[str] = []
    settings = get_settings()

    if report.flakiness_gate.decision.value == "needs_review":
        confidence = report.flakiness_gate.confidence
        reasons.append(
            "flakiness gate escalated"
            + (f" (confidence {confidence:.2f})" if confidence is not None else "")
        )
    if report.fault_class.low_confidence:
        confidence = report.fault_class.confidence
        reasons.append(
            "fault class below the confidence threshold "
            f"({settings.human_review_confidence_threshold:.2f})"
            + (f": {confidence:.2f}" if confidence is not None else "")
        )
    if report.verdict.pre.status is ExecStatus.COLLECTION_ERROR:
        reasons.append("test did not collect on the buggy tree -- verdict unreliable")
    if report.verdict.regression_suite_ok is False:
        reasons.append("existing PASS_TO_PASS tests broke alongside this test")
    if report.verdict.is_fault_revealing and report.mutation.ran and report.mutation.score < 0.2:
        reasons.append("fault-revealing but kills almost no mutants -- weak oracle")
    if not report.test.syntax_ok:
        reasons.append(f"rejected before execution: {report.test.syntax_error}")
    return reasons


def finalise_report(report: TestReport) -> TestReport:
    """Attach score and review flags once every measurement is in."""
    score = score_test_report(
        report.verdict, report.mutation, report.coverage, report.flakiness
    )
    reasons = review_reasons(report)
    return report.model_copy(
        update={
            "score": score,
            "review_reasons": reasons,
            "needs_human_review": bool(reasons),
        }
    )


def summarise_state(state: PipelineState) -> dict[str, Any]:
    """Compact telemetry line for logs and the PR comment."""
    return {
        "instance": state.instance.instance_id,
        "condition": str(state.condition),
        "tests": len(state.reports),
        "fault_revealing": sum(1 for r in state.reports if r.verdict.is_fault_revealing),
        "accepted": sum(1 for r in state.reports if r.accepted),
        "needs_review": sum(1 for r in state.reports if r.needs_human_review),
        "llm_calls": state.llm_calls,
        "jev_calls": state.jev_calls,
        "wall_seconds": round(state.wall_seconds, 2),
        "errors": state.errors,
    }
