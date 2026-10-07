"""Batch triage: decide which instances are worth spending generation budget on.

Not every SWE-bench instance is a fair test of this pipeline. Some fixes are
documentation or type annotations, some are pure refactors with no observable
behaviour change, some require a running database or a GUI. Generating tests for
those burns tokens and, worse, pollutes the denominator of the headline metric
with cases where no unit test could have succeeded.

Triage is a fan-out decision: one request carries several questions per instance
and dozens of instances, and the answers are combined in code. Reported both ways
in the ablation -- over all instances, and over the triaged subset -- so the
filtering cannot flatter the result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import BaseModel, Field

from irtg.diff.parse import parse_patch
from irtg.jev.client import Answer, JevClient, Noul, Question, Score, get_jev_client
from irtg.log import get_logger
from irtg.models import BenchInstance

log = get_logger(__name__)

_BEHAVIOURAL = (
    "Does this diff change observable runtime behaviour, as opposed to only "
    "comments, documentation, type annotations, formatting, or an internal refactor "
    "that leaves every result identical?"
)
_UNIT_TESTABLE = (
    "Could this change be verified by an ordinary unit test that imports the module "
    "and calls a function directly? Answer false if verifying it would require a "
    "database, a network service, a browser, a GUI, a subprocess, special hardware, "
    "or a multi-minute end-to-end run."
)
_SELF_CONTAINED = (
    "Is the changed behaviour reachable without elaborate setup -- can the inputs "
    "that trigger it be constructed in a few lines of ordinary Python?"
)
_DIFFICULTY = (
    "How hard would it be to write a regression test that fails before this fix and "
    "passes after it?"
)
_DIFFICULTY_RUBRIC = [
    "trivial: call one function with one obvious input",
    "easy: a couple of objects to construct first",
    "moderate: several collaborating objects or a non-obvious trigger",
    "hard: intricate state, timing, or a large object graph",
]


class TriageVerdict(BaseModel):
    instance_id: str
    behavioural: float = 0.0
    unit_testable: float = 0.0
    self_contained: float = 0.0
    difficulty: float = 0.0
    confidence: float | None = None
    source: str = "heuristic"
    keep: bool = True
    reason: str = ""

    @property
    def summary(self) -> str:
        return (
            f"behavioural={self.behavioural:.2f} unit_testable={self.unit_testable:.2f} "
            f"self_contained={self.self_contained:.2f} difficulty={self.difficulty:.2f}"
        )


class TriageReport(BaseModel):
    verdicts: list[TriageVerdict] = Field(default_factory=list)
    source: str = "heuristic"

    @property
    def kept(self) -> list[str]:
        return [v.instance_id for v in self.verdicts if v.keep]

    @property
    def dropped(self) -> list[TriageVerdict]:
        return [v for v in self.verdicts if not v.keep]


def _state(instances: Sequence[BenchInstance]) -> dict[str, str]:
    state: dict[str, str] = {}
    for idx, instance in enumerate(instances):
        parsed = parse_patch(instance.patch)
        state[f"issue_{idx}"] = (instance.problem_statement or "(no issue text)")[:1200]
        state[f"diff_{idx}"] = "\n".join(
            f.patch_text for f in parsed.source_files
        )[:3000] or "(no source changes)"
        state[f"files_{idx}"] = ", ".join(f.path for f in parsed.files)[:400]
    return state


def _heuristic(state: object, questions: Mapping[str, Question]) -> dict[str, Answer]:
    """Structural evidence only: does the diff touch Python source at all?"""
    if not isinstance(state, Mapping):
        return {}
    answers: dict[str, Answer] = {}
    for name, question in questions.items():
        idx = name.rsplit("_", 1)[-1]
        files = str(state.get(f"files_{idx}", ""))
        diff = str(state.get(f"diff_{idx}", ""))
        touches_python = ".py" in files
        substantive = touches_python and len(diff) > 80 and diff != "(no source changes)"
        if question.kind == "score":
            answers[name] = Answer(kind="score", score=1.0, confidence=0.2)
        else:
            answers[name] = Answer(
                kind="noul", noul=0.8 if substantive else 0.2,
            )
    return answers


def triage(
    instances: Sequence[BenchInstance],
    *,
    client: JevClient | None = None,
    run_id: str = "",
    min_behavioural: float = 0.5,
    min_unit_testable: float = 0.5,
    batch_size: int = 12,
) -> TriageReport:
    """Screen instances before generation. Thresholds stay in code."""
    if not instances:
        return TriageReport()
    client = client or get_jev_client()
    report = TriageReport()

    for start in range(0, len(instances), batch_size):
        batch = list(instances[start : start + batch_size])
        questions: dict[str, Question] = {}
        for idx in range(len(batch)):
            scope = f" Judge only the state keys ending in _{idx}."
            questions[f"behavioural_{idx}"] = Noul(_BEHAVIOURAL + scope)
            questions[f"unit_testable_{idx}"] = Noul(_UNIT_TESTABLE + scope)
            questions[f"self_contained_{idx}"] = Noul(_SELF_CONTAINED + scope)
            questions[f"difficulty_{idx}"] = Score(_DIFFICULTY + scope, _DIFFICULTY_RUBRIC)

        result = client.ask(
            _state(batch),
            questions,
            fallback=_heuristic,
            kind="batch_triage",
            run_id=run_id,
        )
        report.source = str(result.source)

        for idx, instance in enumerate(batch):
            behavioural = result.truth(f"behavioural_{idx}")
            unit_testable = result.truth(f"unit_testable_{idx}")
            self_contained = result.truth(f"self_contained_{idx}")
            difficulty_answer = result.get(f"difficulty_{idx}")
            keep = behavioural >= min_behavioural and unit_testable >= min_unit_testable
            reasons = []
            if behavioural < min_behavioural:
                reasons.append("no observable behaviour change")
            if unit_testable < min_unit_testable:
                reasons.append("not reachable from a unit test")
            verdict = TriageVerdict(
                instance_id=instance.instance_id,
                behavioural=round(behavioural, 4),
                unit_testable=round(unit_testable, 4),
                self_contained=round(self_contained, 4),
                difficulty=round(difficulty_answer.score or 0.0, 4),
                confidence=difficulty_answer.confidence,
                source=str(result.source),
                keep=keep,
                reason="; ".join(reasons),
            )
            report.verdicts.append(verdict)
            if not keep:
                log.info("triage dropped %s: %s (%s)", instance.instance_id,
                         verdict.reason, verdict.summary)

    log.info(
        "triage kept %d/%d instance(s) [source=%s]",
        len(report.kept), len(report.verdicts), report.source,
    )
    return report
