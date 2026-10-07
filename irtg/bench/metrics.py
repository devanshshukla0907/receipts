"""Aggregation for the ablation.

The headline metric is the **instance-level fault-revealing rate**: the share of
instances for which at least one generated test failed on the buggy tree and
passed on the fixed tree. Instance-level rather than test-level because that is
the question a user has ("did this PR get a regression test?"), and because
test-level rates can be inflated by generating more candidates.

Both are reported anyway, along with compile rate, mutation score, changed-line
coverage, the fault-class breakdown, and how many tests were escalated for review.

Comparisons between conditions are **paired** on the instance and reported with a
bootstrap confidence interval. With 300 instances, a 4-point difference in
fault-revealing rate is well inside the noise, and an unpaired eyeball comparison
of two percentages would not show that.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from irtg.log import get_logger
from irtg.models import (
    Condition,
    ConditionMetrics,
    FaultClass,
    GateDecision,
    InstanceResult,
)

log = get_logger(__name__)


def aggregate(condition: Condition, results: Sequence[InstanceResult]) -> ConditionMetrics:
    """Roll up one arm of the ablation."""
    scoped = [r for r in results if r.condition is condition]
    metrics = ConditionMetrics(condition=condition, n_instances=len(scoped))
    if not scoped:
        return metrics

    mutation_scores: list[float] = []
    coverage_rates: list[float] = []
    test_scores: list[float] = []
    fault_classes: dict[str, int] = {str(c): 0 for c in FaultClass}

    for result in scoped:
        metrics.n_tests += len(result.tests)
        metrics.n_syntax_ok += sum(1 for t in result.tests if t.test.syntax_ok)
        metrics.n_fault_revealing_tests += sum(
            1 for t in result.tests if t.verdict.is_fault_revealing
        )
        metrics.n_needs_review += sum(1 for t in result.tests if t.needs_human_review)
        metrics.n_discarded_flaky += sum(
            1 for t in result.tests
            if t.flakiness_gate.decision is GateDecision.DISCARD
        )
        if result.any_fault_revealing:
            metrics.n_instances_fault_revealing += 1
        if result.any_accepted:
            metrics.n_instances_accepted += 1

        for report in result.tests:
            if report.mutation.ran:
                mutation_scores.append(report.mutation.score)
            if report.coverage.ran and report.coverage.total_changed_lines:
                coverage_rates.append(report.coverage.changed_line_rate)
            test_scores.append(report.score.total)
            # Only tests that actually revealed the fault contribute to the
            # breakdown; tagging tests that proved nothing would describe the
            # wrong population.
            if report.verdict.is_fault_revealing:
                fault_classes[str(report.fault_class.label)] += 1

    metrics.mean_mutation_score = _mean(mutation_scores)
    metrics.mean_changed_line_coverage = _mean(coverage_rates)
    metrics.mean_score = _mean(test_scores)
    metrics.mean_wall_seconds = _mean([r.wall_seconds for r in scoped])
    metrics.fault_class_counts = fault_classes
    return metrics


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


# ---------------------------------------------------------------------------
# paired comparison
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PairedComparison:
    baseline: Condition
    variant: Condition
    n_paired: int
    baseline_rate: float
    variant_rate: float
    delta: float
    ci_low: float
    ci_high: float
    #: instances the variant solved and the baseline did not, and vice versa
    variant_only: int
    baseline_only: int

    @property
    def significant(self) -> bool:
        """Whether the 95% interval for the paired difference excludes zero."""
        return self.ci_low > 0 or self.ci_high < 0

    def describe(self) -> str:
        if self.delta == 0:
            direction = "no difference"
        else:
            direction = "better" if self.delta > 0 else "worse"
        verdict = "significant" if self.significant else "not significant"
        return (
            f"{self.variant.label} vs {self.baseline.label}: "
            f"{self.variant_rate:.1%} vs {self.baseline_rate:.1%} "
            f"({self.delta:+.1%}, 95% CI [{self.ci_low:+.1%}, {self.ci_high:+.1%}], "
            f"n={self.n_paired}, {direction}, {verdict}); "
            f"{self.variant_only} won / {self.baseline_only} lost"
        )


def compare(
    results: Sequence[InstanceResult],
    baseline: Condition,
    variant: Condition,
    *,
    iterations: int = 5000,
    seed: int = 20260922,
) -> PairedComparison | None:
    """Paired bootstrap on the instance-level fault-revealing indicator."""
    by_condition: dict[Condition, dict[str, bool]] = {}
    for result in results:
        by_condition.setdefault(result.condition, {})[result.instance_id] = (
            result.any_fault_revealing
        )

    left = by_condition.get(baseline, {})
    right = by_condition.get(variant, {})
    shared = sorted(set(left) & set(right))
    if not shared:
        return None

    pairs = [(left[i], right[i]) for i in shared]
    base_rate = sum(1 for a, _ in pairs if a) / len(pairs)
    var_rate = sum(1 for _, b in pairs if b) / len(pairs)

    rng = random.Random(seed)
    deltas: list[float] = []
    n = len(pairs)
    for _ in range(iterations):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        deltas.append(
            sum(1 for _, b in sample if b) / n - sum(1 for a, _ in sample if a) / n
        )
    deltas.sort()
    low = deltas[int(0.025 * iterations)]
    high = deltas[min(int(0.975 * iterations), iterations - 1)]

    return PairedComparison(
        baseline=baseline,
        variant=variant,
        n_paired=n,
        baseline_rate=round(base_rate, 4),
        variant_rate=round(var_rate, 4),
        delta=round(var_rate - base_rate, 4),
        ci_low=round(low, 4),
        ci_high=round(high, 4),
        variant_only=sum(1 for a, b in pairs if b and not a),
        baseline_only=sum(1 for a, b in pairs if a and not b),
    )


def all_comparisons(
    results: Sequence[InstanceResult], conditions: Sequence[Condition]
) -> list[PairedComparison]:
    """Every arm against the LLM-only baseline, plus history against code-only."""
    out: list[PairedComparison] = []
    if Condition.LLM_ONLY in conditions:
        for condition in conditions:
            if condition is Condition.LLM_ONLY:
                continue
            comparison = compare(results, Condition.LLM_ONLY, condition)
            if comparison:
                out.append(comparison)
    if Condition.RAG_CODE in conditions and Condition.RAG_CODE_HISTORY in conditions:
        comparison = compare(results, Condition.RAG_CODE, Condition.RAG_CODE_HISTORY)
        if comparison:
            out.append(comparison)
    return out


# ---------------------------------------------------------------------------
# breakdowns
# ---------------------------------------------------------------------------


def fault_class_table(
    metrics: Sequence[ConditionMetrics],
) -> dict[str, dict[str, int]]:
    """fault class -> condition -> count of fault-revealing tests."""
    table: dict[str, dict[str, int]] = {str(c): {} for c in FaultClass}
    for metric in metrics:
        for label, count in metric.fault_class_counts.items():
            table.setdefault(label, {})[str(metric.condition)] = count
    return table


def per_repo_rates(results: Sequence[InstanceResult]) -> dict[str, dict[str, float]]:
    """repo -> condition -> instance-level fault-revealing rate."""
    buckets: dict[str, dict[str, list[bool]]] = {}
    for result in results:
        repo = result.repo or "(unknown)"
        buckets.setdefault(repo, {}).setdefault(str(result.condition), []).append(
            result.any_fault_revealing
        )
    return {
        repo: {
            condition: round(sum(values) / len(values), 4)
            for condition, values in conditions.items()
        }
        for repo, conditions in sorted(buckets.items())
    }


def decision_source_summary(results: Sequence[InstanceResult]) -> dict[str, int]:
    """How many decisions came from Jev vs the heuristic fallback.

    Reported on every run: a benchmark executed without Jev credentials measures
    something different, and the report has to say so.
    """
    counts: dict[str, int] = {}
    for result in results:
        if result.retrieval is not None:
            key = f"relevance:{result.retrieval.decision_source}"
            counts[key] = counts.get(key, 0) + 1
        for report in result.tests:
            counts[f"fault_class:{report.fault_class.source}"] = (
                counts.get(f"fault_class:{report.fault_class.source}", 0) + 1
            )
            counts[f"flakiness:{report.flakiness_gate.source}"] = (
                counts.get(f"flakiness:{report.flakiness_gate.source}", 0) + 1
            )
    return dict(sorted(counts.items()))


def failure_reasons(results: Sequence[InstanceResult]) -> dict[str, int]:
    """Why instances produced no fault-revealing test. The interesting half."""
    counts: dict[str, int] = {}

    def bump(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for result in results:
        if result.any_fault_revealing:
            continue
        if result.error:
            bump(f"pipeline error: {result.error.split(':')[0][:60]}")
            continue
        if not result.tests:
            bump("no candidate tests generated")
            continue
        if all(not t.test.syntax_ok for t in result.tests):
            bump("every candidate rejected before execution")
            continue
        for report in result.tests:
            if report.test.syntax_ok:
                bump(report.verdict.reason)
                break
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def cost_summary(results: Sequence[InstanceResult]) -> Mapping[str, float | int]:
    return {
        "llm_calls": sum(r.llm_calls for r in results),
        "jev_calls": sum(r.jev_calls for r in results),
        "wall_seconds": round(sum(r.wall_seconds for r in results), 1),
        "instances": len(results),
    }
