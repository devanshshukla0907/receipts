"""Phase 5 gate: flakiness, decided rather than thresholded.

A test is re-run N times (default 5) on the *fixed* tree and the raw evidence --
per-run status, per-run duration, distinct failure signatures -- is handed to Jev
as state. Jev returns keep / discard / needs_review with confidence.

Why not `if pass_rate < 1.0: discard`? Because the signals disagree in ways a
single number cannot express, and the right call differs by case:

* 4/5 passes with one identical failure and flat timings -- an order-dependent
  test; discard.
* 5/5 passes but the slowest run is 40x the fastest -- probably a timeout-prone
  test on a loaded machine, not a logic problem; keeping it is reasonable, and a
  hardcoded timing threshold would either never fire or fire constantly.
* 5/5 passes with two different failure signatures in the pre-change runs -- the
  test is genuinely exercising the fault along more than one path; keep.

A threshold has to pick one rule for all of these. This is a judgment over a
small, closed state, made in ~100ms, which is precisely a System One decision.

The escalation path matters too: `needs_review` is a real outcome here, not a
synonym for discard. Those tests are surfaced to a human instead of being
silently dropped or silently shipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from irtg.jev.client import Answer, Choice, JevClient, Question, get_jev_client
from irtg.log import get_logger
from irtg.models import (
    ExecStatus,
    FlakinessSignals,
    GateDecision,
    GateVerdict,
    GeneratedTest,
)

log = get_logger(__name__)

_GATE_CRITERIA: dict[str, str] = {
    GateDecision.KEEP: (
        "The test behaves deterministically. Every repeat run reached the same "
        "outcome, and any timing variation is ordinary machine noise rather than "
        "evidence that the test's result depends on timing."
    ),
    GateDecision.DISCARD: (
        "The test is unreliable and should not be shipped. Repeat runs disagreed on "
        "the outcome, or it depends on ordering, shared state, the clock, or a "
        "timeout that it is close to exceeding."
    ),
    GateDecision.NEEDS_REVIEW: (
        "The evidence is mixed or too thin to call. The outcome was consistent but "
        "something else looks wrong, such as an extreme spread in run times, a "
        "suspiciously long run time, or a single unexplained anomaly a person "
        "should look at before the test is trusted."
    ),
}

_INSTRUCTION = (
    "Given the repeat-run evidence in the state, should this generated regression "
    "test be kept in an automated test suite, discarded as unreliable, or escalated "
    "for human review? Judge only reliability and reproducibility, not whether the "
    "test is well written or whether it catches an interesting bug."
)


def _state(test: GeneratedTest, signals: FlakinessSignals) -> dict[str, str]:
    return {
        "test_code": test.code[:3000],
        "runs": str(signals.runs),
        "outcomes": ", ".join(str(s) for s in signals.statuses) or "(none)",
        "pass_rate": f"{signals.pass_rate:.2f}",
        "deterministic": "yes" if signals.is_deterministic else "no",
        "durations_seconds": ", ".join(f"{d:.3f}" for d in signals.durations) or "(none)",
        "mean_duration_seconds": f"{signals.mean_duration:.3f}",
        "slowest_over_fastest": f"{signals.duration_spread:.2f}x",
        "distinct_failure_signatures": (
            "\n".join(signals.distinct_failure_signatures[:5]) or "(none)"
        ),
    }


def _heuristic(state: object, questions: Mapping[str, Question]) -> dict[str, Answer]:
    """The hardcoded rule this gate exists to replace -- kept only as a fallback.

    Its crudeness is the argument: it cannot tell a slow-but-stable test from a
    racy one, because it only has one number to work with.
    """
    if not isinstance(state, Mapping):
        return {}
    answers: dict[str, Answer] = {}
    for name in questions:
        try:
            pass_rate = float(str(state.get("pass_rate", "0")))
        except ValueError:
            pass_rate = 0.0
        deterministic = str(state.get("deterministic", "no")) == "yes"
        try:
            spread = float(str(state.get("slowest_over_fastest", "1x")).rstrip("x"))
        except ValueError:
            spread = 1.0

        if deterministic and pass_rate >= 1.0:
            decision = GateDecision.NEEDS_REVIEW if spread > 10 else GateDecision.KEEP
        elif pass_rate <= 0.0:
            decision = GateDecision.DISCARD
        elif pass_rate >= 0.8:
            decision = GateDecision.NEEDS_REVIEW
        else:
            decision = GateDecision.DISCARD

        answers[name] = Answer(
            kind="choice",
            choice=str(decision),
            probabilities={str(decision): 1.0},
            confidence=0.4,
        )
    return answers


def gate_test(
    test: GeneratedTest,
    signals: FlakinessSignals,
    *,
    client: JevClient | None = None,
    run_id: str = "",
    condition: str = "",
) -> GateVerdict:
    """Decide keep / discard / needs_review for one test."""
    if signals.runs == 0:
        return GateVerdict(
            decision=GateDecision.NEEDS_REVIEW,
            source=GateVerdict().source,
            note="no repeat runs were performed",
        )

    client = client or get_jev_client()
    result = client.ask(
        _state(test, signals),
        {"gate": Choice(_INSTRUCTION, _GATE_CRITERIA)},
        fallback=_heuristic,
        kind="flakiness_gate",
        run_id=run_id,
        instance_id=test.instance_id,
        condition=condition or str(test.condition),
    )
    answer = result.get("gate")
    try:
        decision = GateDecision(str(answer.choice)) if answer.choice else GateDecision.NEEDS_REVIEW
    except ValueError:
        log.warning("unexpected gate decision %r; escalating", answer.choice)
        decision = GateDecision.NEEDS_REVIEW

    verdict = GateVerdict(
        decision=decision,
        probabilities=dict(answer.probabilities),
        confidence=answer.confidence,
        source=result.source,
        note=result.error[:200] if result.error else "",
    )
    log.info(
        "flakiness gate for %s: %s (pass_rate=%.2f, spread=%.1fx, confidence=%s, source=%s)",
        test.test_name or test.test_id[:8],
        decision,
        signals.pass_rate,
        signals.duration_spread,
        "n/a" if answer.confidence is None else f"{answer.confidence:.2f}",
        result.source,
    )
    return verdict


def gate_many(
    tests: Sequence[GeneratedTest],
    signals: Sequence[FlakinessSignals],
    *,
    client: JevClient | None = None,
    run_id: str = "",
    condition: str = "",
) -> list[GateVerdict]:
    """Gate several tests in one request (one Choice question each)."""
    if not tests:
        return []
    client = client or get_jev_client()

    state: dict[str, str] = {}
    questions: dict[str, Question] = {}
    for idx, (test, signal) in enumerate(zip(tests, signals, strict=True)):
        for key, value in _state(test, signal).items():
            state[f"{key}_{idx}"] = value
        questions[f"gate{idx}"] = Choice(
            _INSTRUCTION + f" Judge only the evidence whose keys end in _{idx}.",
            _GATE_CRITERIA,
        )

    result = client.ask(
        state,
        questions,
        fallback=lambda s, q: _heuristic_batch(s, q),
        kind="flakiness_gate_batch",
        run_id=run_id,
        instance_id=tests[0].instance_id,
        condition=condition,
    )

    out: list[GateVerdict] = []
    for idx in range(len(tests)):
        answer = result.get(f"gate{idx}")
        try:
            decision = (
                GateDecision(str(answer.choice)) if answer.choice else GateDecision.NEEDS_REVIEW
            )
        except ValueError:
            decision = GateDecision.NEEDS_REVIEW
        out.append(
            GateVerdict(
                decision=decision,
                probabilities=dict(answer.probabilities),
                confidence=answer.confidence,
                source=result.source,
            )
        )
    return out


def _heuristic_batch(state: object, questions: Mapping[str, Question]) -> dict[str, Answer]:
    if not isinstance(state, Mapping):
        return {}
    answers: dict[str, Answer] = {}
    for name in questions:
        idx = name.removeprefix("gate")
        scoped = {
            key.removesuffix(f"_{idx}"): value
            for key, value in state.items()
            if key.endswith(f"_{idx}")
        }
        answers.update(_heuristic(scoped, {name: questions[name]}))
    return answers


def signals_from_runs(
    statuses: Sequence[ExecStatus], durations: Sequence[float],
    failure_signatures: Sequence[str] = (),
) -> FlakinessSignals:
    return FlakinessSignals(
        runs=len(statuses),
        statuses=list(statuses),
        durations=[round(float(d), 4) for d in durations],
        distinct_failure_signatures=sorted({s for s in failure_signatures if s}),
    )
