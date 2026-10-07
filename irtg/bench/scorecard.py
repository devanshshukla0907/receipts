"""Per-repository scorecard.

One letter grade per repository, built from five measured components. The point is
not to rank projects for its own sake -- it is to answer a question a team
actually has: *"if I point this tool at my repo, will it produce regression tests
I can use?"*

Five components, each in [0, 1], combined with weights that live here in code:

1. **Yield** (35%) -- share of changes that got at least one fault-revealing test.
   The headline: did it work at all.
2. **Oracle strength** (25%) -- mean mutation score of the fault-revealing tests.
   A test that catches the bug but kills no mutants pins down almost nothing.
3. **Reach** (10%) -- mean coverage of the diff's changed lines.
4. **Reliability** (15%) -- share of accepted tests that survived the flakiness
   gate without escalation. A test suite you cannot trust is worse than none.
5. **Harness fidelity** (15%) -- share of that repo's instances where the
   *developer's own* test reproduced as fault-revealing. This is the honesty
   term: if the harness cannot reproduce ground truth on a repo, a high yield
   there is not trustworthy, and the grade must reflect that.

A repo with no measured gold baseline gets a neutral 0.5 on component 5 and is
flagged, rather than being silently rewarded or punished.

Grades are deliberately coarse. A 0.02 difference between two repos means nothing
at these sample sizes, and a letter makes that harder to over-read than "0.47".
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from irtg.log import get_logger
from irtg.models import (
    Condition,
    FaultClass,
    GateDecision,
    InstanceResult,
)  # noqa: F401  (Condition used for label lookup)

log = get_logger(__name__)

WEIGHTS: dict[str, float] = {
    "yield": 0.35,
    "oracle_strength": 0.25,
    "reach": 0.10,
    "reliability": 0.15,
    "harness_fidelity": 0.15,
}

#: Grade thresholds on the composite. Coarse on purpose.
GRADES: tuple[tuple[float, str, str], ...] = (
    (0.75, "A", "Ready to use: high yield with strong oracles."),
    (0.60, "B", "Useful: most changes get a real test, with review."),
    (0.45, "C", "Mixed: works on simple changes, weak oracles."),
    (0.30, "D", "Marginal: expect to write most tests by hand."),
    (0.00, "E", "Not yet viable here -- check the harness first."),
)


@dataclass(slots=True)
class RepoScorecard:
    repo: str
    n_instances: int = 0
    n_cells: int = 0
    n_tests: int = 0

    # components, each 0..1
    yield_score: float = 0.0
    oracle_strength: float = 0.0
    reach: float = 0.0
    reliability: float = 0.0
    harness_fidelity: float = 0.5
    harness_measured: bool = False

    # supporting counts
    n_fault_revealing_instances: int = 0
    n_fault_revealing_tests: int = 0
    n_accepted: int = 0
    n_needs_review: int = 0
    n_discarded: int = 0
    n_compile_failures: int = 0
    best_condition: str = ""
    fault_classes: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def composite(self) -> float:
        return round(
            WEIGHTS["yield"] * self.yield_score
            + WEIGHTS["oracle_strength"] * self.oracle_strength
            + WEIGHTS["reach"] * self.reach
            + WEIGHTS["reliability"] * self.reliability
            + WEIGHTS["harness_fidelity"] * self.harness_fidelity,
            4,
        )

    @property
    def grade(self) -> str:
        for threshold, letter, _ in GRADES:
            if self.composite >= threshold:
                return letter
        return "E"

    @property
    def verdict(self) -> str:
        for threshold, _, text in GRADES:
            if self.composite >= threshold:
                return text
        return GRADES[-1][2]

    @property
    def confidence(self) -> str:
        """How much weight the sample size can bear. Small n, small claims."""
        if self.n_instances >= 50:
            return "high"
        if self.n_instances >= 20:
            return "moderate"
        if self.n_instances >= 8:
            return "low -- treat as a pilot"
        return "very low -- illustrative only"

    def components(self) -> dict[str, float]:
        return {
            "yield": self.yield_score,
            "oracle_strength": self.oracle_strength,
            "reach": self.reach,
            "reliability": self.reliability,
            "harness_fidelity": self.harness_fidelity,
        }

    def weakest_component(self) -> tuple[str, float]:
        return min(self.components().items(), key=lambda kv: kv[1])

    def advice(self) -> str:
        """What to fix first, derived from the weakest component."""
        name, value = self.weakest_component()
        if not self.harness_measured:
            return (
                "Run with --gold so the developer's own tests are measured. Without "
                "that, harness fidelity is assumed, not known."
            )
        return {
            "harness_fidelity": (
                "The harness cannot reproduce this repo's own tests. Fix the "
                "environment first (try --install, or the Docker backend) -- every "
                "other number here is unreliable until it does."
            ),
            "yield": (
                "Few changes get a fault-revealing test. Look at the failure "
                "breakdown: broken tests point at the repair loop, "
                "'passes on both trees' points at the prompt or the context."
            ),
            "oracle_strength": (
                "Tests catch the bug but kill few mutants -- they assert one value "
                "and little else. Ask for more assertions per test, or generate "
                "more candidates per change."
            ),
            "reach": (
                "Tests barely execute the changed lines. Retrieval is probably "
                "handing over the wrong context, or the change needs setup the "
                "model is not seeing."
            ),
            "reliability": (
                "Too many tests are escalated or discarded as unstable. Often "
                "environmental: check for host dependencies, ordering, or shared "
                "state in the generated tests."
            ),
        }.get(name, f"Weakest component is {name} ({value:.2f}).")


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def build_scorecard(
    repo: str,
    results: Sequence[InstanceResult],
    *,
    gold_fault_revealing: dict[str, bool] | None = None,
) -> RepoScorecard:
    """Score one repository from its stored results.

    `gold_fault_revealing` maps instance_id -> whether the developer's own test
    reproduced as fault-revealing. Pass it when available; its absence is recorded
    rather than assumed away.
    """
    scoped = [r for r in results if r.repo == repo]
    card = RepoScorecard(repo=repo)
    if not scoped:
        return card

    instance_ids = {r.instance_id for r in scoped}
    card.n_instances = len(instance_ids)
    card.n_cells = len(scoped)

    # Yield is computed per instance across conditions: an instance counts as
    # solved if *any* arm produced a fault-revealing test. That matches how the
    # tool would be used in practice -- you would run your best configuration.
    solved: set[str] = set()
    mutation_scores: list[float] = []
    coverage_rates: list[float] = []
    accepted = 0
    gated_clean = 0
    classes: dict[str, int] = {str(c): 0 for c in FaultClass}
    per_condition_solved: dict[str, set[str]] = {}

    for result in scoped:
        if result.any_fault_revealing:
            solved.add(result.instance_id)
            per_condition_solved.setdefault(str(result.condition), set()).add(
                result.instance_id
            )
        for report in result.tests:
            card.n_tests += 1
            if not report.test.syntax_ok:
                card.n_compile_failures += 1
            if report.needs_human_review:
                card.n_needs_review += 1
            if report.flakiness_gate.decision is GateDecision.DISCARD:
                card.n_discarded += 1
            if report.verdict.is_fault_revealing:
                card.n_fault_revealing_tests += 1
                classes[str(report.fault_class.label)] += 1
                if report.mutation.ran:
                    mutation_scores.append(report.mutation.score)
                if report.coverage.ran and report.coverage.total_changed_lines:
                    coverage_rates.append(report.coverage.changed_line_rate)
            if report.accepted:
                accepted += 1
                if report.flakiness_gate.decision is GateDecision.KEEP:
                    gated_clean += 1

    card.n_fault_revealing_instances = len(solved)
    card.n_accepted = accepted
    card.fault_classes = {k: v for k, v in classes.items() if v}

    card.yield_score = round(len(solved) / card.n_instances, 4)
    card.oracle_strength = _mean(mutation_scores)
    card.reach = _mean(coverage_rates)
    card.reliability = round(gated_clean / accepted, 4) if accepted else 0.0

    if per_condition_solved:
        best = max(per_condition_solved.items(), key=lambda kv: len(kv[1]))
        card.best_condition = Condition(best[0]).label

    if gold_fault_revealing:
        measured = {
            iid: ok for iid, ok in gold_fault_revealing.items() if iid in instance_ids
        }
        if measured:
            card.harness_measured = True
            card.harness_fidelity = round(sum(measured.values()) / len(measured), 4)
            if card.harness_fidelity < 1.0:
                card.warnings.append(
                    f"the harness reproduced only {card.harness_fidelity:.0%} of this "
                    "repo's own regression tests; instances it could not reproduce "
                    "should be excluded before drawing conclusions"
                )
    if not card.harness_measured:
        card.warnings.append(
            "harness fidelity was not measured (run with --gold); scored as neutral 0.5"
        )

    if card.n_instances < 8:
        card.warnings.append(
            f"only {card.n_instances} instance(s): the grade is illustrative, not a measurement"
        )
    if card.n_compile_failures:
        card.warnings.append(
            f"{card.n_compile_failures} candidate(s) were rejected before execution"
        )

    return card


def all_scorecards(
    results: Sequence[InstanceResult],
    *,
    gold_fault_revealing: dict[str, bool] | None = None,
) -> list[RepoScorecard]:
    repos = sorted({r.repo for r in results if r.repo})
    cards = [
        build_scorecard(repo, results, gold_fault_revealing=gold_fault_revealing)
        for repo in repos
    ]
    return sorted(cards, key=lambda c: -c.composite)


def gold_map_from_results(results: Sequence[InstanceResult]) -> dict[str, bool]:
    """instance_id -> did the developer's own test reproduce as fault-revealing.

    Instances where it was never measured are omitted, so "not measured" stays
    distinct from "did not reproduce".
    """
    out: dict[str, bool] = {}
    for result in results:
        reproduced = result.gold_reproduced
        if reproduced is None:
            continue
        # Any arm measuring it is enough; agreement is expected since the gold test
        # does not depend on the condition.
        out[result.instance_id] = out.get(result.instance_id, False) or reproduced
    return out


def untrustworthy_instances(results: Sequence[InstanceResult]) -> list[str]:
    """Instances whose numbers should be excluded: the harness failed ground truth."""
    return sorted(
        {r.instance_id for r in results if r.gold_reproduced is False}
    )
