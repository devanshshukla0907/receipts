"""Phase 4b: fault-class tagging.

This is what turns one accuracy number into a research breakdown: not "the
pipeline produced fault-revealing tests 41% of the time" but "it succeeds on
boundary and None faults and fails on concurrency ones". That breakdown is the
part a reader can act on.

The taxonomy is fixed in `irtg.models.FaultClass` and the descriptions handed to
Jev are the same `FAULT_CLASS_CRITERIA` the rest of the code uses, so the label
space cannot drift between the classifier, the database and the report.

Two things are asked per test, and combined in code rather than in a prompt:

* a Choice over the taxonomy -- what kind of fault is this,
* a Noul on whether the test actually targets the changed behaviour.

The second is the confidence-gated human-review signal (feature 5): a confidently
labelled test that Jev does not believe targets the change is exactly the case a
human should look at.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from irtg.config import get_settings
from irtg.jev.client import Answer, Choice, JevClient, Noul, Question, get_jev_client
from irtg.log import get_logger
from irtg.models import (
    FAULT_CLASS_CRITERIA,
    BenchInstance,
    FaultClass,
    FaultClassTag,
    GeneratedTest,
    ParsedDiff,
)

log = get_logger(__name__)

_CLASS_INSTRUCTION = (
    "What kind of fault does this generated regression test exercise? Judge the "
    "fault in the code being tested, as described by the issue and the fix diff -- "
    "not the style of the test. Pick the single closest category."
)

_TARGETS_INSTRUCTION = (
    "Does this test actually exercise the behaviour that the fix diff changes? "
    "Answer true only if the assertion would be affected by that diff. Answer false "
    "if it tests neighbouring behaviour, re-tests something the diff did not touch, "
    "or asserts something that holds both before and after the fix."
)

#: Keyword evidence for the offline fallback. Ordered: earlier classes win ties.
_KEYWORDS: list[tuple[FaultClass, tuple[str, ...]]] = [
    (FaultClass.CONCURRENCY, (
        "thread", "threading", "async", "await", "asyncio", "lock", "race",
        "concurren", "deadlock", "executor", "parallel", "atomic", "gil",
    )),
    (FaultClass.OFF_BY_ONE, (
        "off-by-one", "off by one", "+ 1", "- 1", "+1", "-1", "index", "len(",
        "inclusive", "exclusive", "range(", "slice", "last element", "remainder",
    )),
    (FaultClass.NULL_NONE, (
        "none", "null", "nonetype", "missing value", "unset", "not set",
        "attributeerror", "optional", "default value", "nullable",
    )),
    (FaultClass.TYPE_MISMATCH, (
        "typeerror", "dtype", "isinstance", "cast", "coerce", "bytes", "str vs",
        "wrong type", "unsupported type", "float", "decimal",
    )),
    (FaultClass.BOUNDARY, (
        "empty", "boundary", "edge case", "zero", "single element", "max", "min",
        "overflow", "limit", "first", "last", "shorter than",
    )),
]


def _state(
    instance: BenchInstance,
    parsed: ParsedDiff,
    tests: Sequence[GeneratedTest],
) -> dict[str, str]:
    state = {
        "issue": (instance.problem_statement or "(no issue text)")[:2500],
        "fix_diff": "\n".join(f.patch_text for f in parsed.source_files)[:6000],
        "changed_symbols": ", ".join(
            dict.fromkeys(
                s.qualname for s in parsed.changed_symbols if not s.qualname.startswith("<")
            )
        ) or "(unknown)",
    }
    for idx, test in enumerate(tests):
        state[f"test{idx}"] = f"{test.code[:3000]}\n# rationale: {test.rationale[:300]}"
    return state


def _heuristic(state: object, questions: Mapping[str, Question]) -> dict[str, Answer]:
    """Keyword evidence over the issue, diff and test. Clearly weaker than Jev."""
    if not isinstance(state, Mapping):
        return {}
    shared = " ".join(
        str(state.get(k, "")) for k in ("issue", "fix_diff", "changed_symbols")
    ).lower()

    answers: dict[str, Answer] = {}
    for name, question in questions.items():
        idx = "".join(ch for ch in name if ch.isdigit())
        test_text = str(state.get(f"test{idx}", "")).lower()
        haystack = f"{shared}\n{test_text}"

        if question.kind == "noul":
            # Does the test touch a name the diff changed?
            symbols = [
                s.strip().split(".")[-1].lower()
                for s in str(state.get("changed_symbols", "")).split(",")
                if s.strip()
            ]
            hit = any(sym and sym in test_text for sym in symbols)
            answers[name] = Answer(kind="noul", noul=0.8 if hit else 0.35)
            continue

        scores = {
            label: sum(haystack.count(word) for word in words)
            for label, words in _KEYWORDS
        }
        total = sum(scores.values())
        if not total:
            answers[name] = Answer(
                kind="choice", choice=str(FaultClass.OTHER),
                probabilities={str(FaultClass.OTHER): 1.0}, confidence=0.2,
            )
            continue
        probabilities = {str(k): round(v / total, 4) for k, v in scores.items() if v}
        best = max(probabilities, key=lambda k: probabilities[k])
        answers[name] = Answer(
            kind="choice",
            choice=best,
            probabilities=probabilities,
            confidence=round(min(0.6, probabilities[best]), 4),
        )
    return answers


def tag_tests(
    instance: BenchInstance,
    parsed: ParsedDiff,
    tests: Sequence[GeneratedTest],
    *,
    client: JevClient | None = None,
    run_id: str = "",
    condition: str = "",
) -> list[FaultClassTag]:
    """Tag every test for an instance in a single request."""
    if not tests:
        return []
    settings = get_settings()
    client = client or get_jev_client()

    questions: dict[str, Question] = {}
    for idx in range(len(tests)):
        questions[f"class{idx}"] = Choice(_CLASS_INSTRUCTION, dict(FAULT_CLASS_CRITERIA))
        questions[f"targets{idx}"] = Noul(_TARGETS_INSTRUCTION)

    result = client.ask(
        _state(instance, parsed, tests),
        questions,
        fallback=_heuristic,
        kind="fault_class",
        run_id=run_id,
        instance_id=instance.instance_id,
        condition=condition,
    )

    out: list[FaultClassTag] = []
    for idx, test in enumerate(tests):
        answer = result.get(f"class{idx}")
        targets = result.get(f"targets{idx}")
        try:
            label = FaultClass(str(answer.choice)) if answer.choice else FaultClass.OTHER
        except ValueError:
            log.warning("unexpected fault class %r; recording as other", answer.choice)
            label = FaultClass.OTHER

        confidence = answer.confidence
        low = (
            confidence is not None
            and confidence < settings.human_review_confidence_threshold
        ) or not targets.is_true(0.5)

        tag = FaultClassTag(
            label=label,
            probabilities=dict(answer.probabilities),
            confidence=confidence,
            source=result.source,
            low_confidence=bool(low),
        )
        out.append(tag)
        log.info(
            "fault class for %s/%s: %s (confidence=%s, targets_change=%.2f, source=%s)",
            instance.instance_id,
            test.test_name or test.test_id[:8],
            label,
            "n/a" if confidence is None else f"{confidence:.2f}",
            targets.truth,
            result.source,
        )
    return out


def tag_one(
    instance: BenchInstance,
    parsed: ParsedDiff,
    test: GeneratedTest,
    **kwargs: object,
) -> FaultClassTag:
    tags = tag_tests(instance, parsed, [test], **kwargs)  # type: ignore[arg-type]
    return tags[0] if tags else FaultClassTag()


def class_distribution(tags: Sequence[FaultClassTag]) -> dict[str, int]:
    counts: dict[str, int] = {str(c): 0 for c in FaultClass}
    for tag in tags:
        counts[str(tag.label)] += 1
    return counts
