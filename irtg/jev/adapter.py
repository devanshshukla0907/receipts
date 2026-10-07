"""Answering Jev's typed questions with a chat model, when Jev is unavailable.

This exists because the decision layer should make *real judgments* even without a
TypeSafe key. The alternative in that situation is keyword heuristics, which
cannot tell "this chunk defines the function under change" from "this chunk
mentions the same words".

What this is **not**: Jev. The differences are real and are recorded, not glossed:

* **Calibration.** Jev is trained (RLCD) so that a stated 0.7 means roughly 70%
  correct. A chat model asked for a probability is not calibrated and tends to
  overstate confidence. Here, confidence is derived from the model's own stated
  probability and capped, because a number a chat model invents should not be
  allowed to clear a confidence gate it has not earned.
* **Cost and latency.** One request per *question set* here as well, but each is a
  full generative call: seconds, not ~100ms, and roughly two orders of magnitude
  more per decision.
* **Type safety.** Jev cannot return a value outside the declared answer space.
  Here the answer space is enforced *after* the fact, in code: anything outside
  the declared options is discarded and the question falls back.

Every answer produced here is tagged `DecisionSource.LLM_ADAPTER`, stored that way
in SQLite, and reported that way. The `decision provenance` table in every report
shows exactly how many decisions came from which source.

Keeping this interface identical to the Jev client also means the two can be
compared head to head on the same questions later -- which is the honest way to
justify a decision model in the first place.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from irtg.config import Settings, get_settings
from irtg.jev.client import Answer, Question
from irtg.log import get_logger

log = get_logger(__name__)

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

#: A chat model's self-reported certainty is not calibrated, so it is capped well
#: below 1.0. This keeps `human_review_confidence_threshold` meaningful instead of
#: letting a confident-sounding model wave tests through.
_CONFIDENCE_CAP = 0.75

SYSTEM = """\
You are a decision function inside a program, not an assistant. You answer typed \
questions about a state and return only JSON.

Return a single JSON object whose keys are exactly the question names given to \
you. No prose, no markdown, no code fence.

For each question:
- type "noul": {"probability": <0.0-1.0>} -- the probability the statement is TRUE.
- type "choice": {"choice": "<one of the given option names>", "confidence": \
<0.0-1.0>} -- the option name must match exactly one of the options provided.
- type "score": {"score": <0.0-1.0>, "confidence": <0.0-1.0>} -- position on the \
rubric, 0.0 = lowest rung, 1.0 = highest rung.

Judge each question independently against the state. Be decisive but honest: use \
values near 0.5 when the state genuinely does not settle the question.
"""


def _render_state(state: Any, limit: int = 24000) -> str:
    if isinstance(state, Mapping):
        parts = []
        for key, value in state.items():
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            parts.append(f"### {key}\n{text}")
        rendered = "\n\n".join(parts)
    elif isinstance(state, str):
        rendered = state
    else:
        rendered = json.dumps(state, default=str)
    if len(rendered) > limit:
        rendered = rendered[:limit] + "\n[state truncated]"
    return rendered


def _render_questions(questions: Mapping[str, Question]) -> str:
    lines: list[str] = []
    for name, question in questions.items():
        lines.append(f'- name: "{name}"')
        lines.append(f"  type: {question.kind}")
        lines.append(f"  instructions: {question.instructions}")
        if question.criteria:
            if isinstance(question.criteria, Mapping):
                lines.append("  options:")
                for option, meaning in question.criteria.items():
                    lines.append(f"    - {option}: {meaning}")
            else:
                lines.append("  rubric (lowest to highest):")
                for rung in question.criteria:
                    lines.append(f"    - {rung}")
    return "\n".join(lines)


def _parse_payload(text: str) -> dict[str, Any]:
    if not text:
        return {}
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.strip("`")
        candidate = candidate.split("\n", 1)[-1] if "\n" in candidate else candidate
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        match = _JSON_BLOCK.search(text)
        if not match:
            return {}
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _clamp(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return default
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


def answer_with_llm(
    state: Any,
    questions: Mapping[str, Question],
    *,
    settings: Settings | None = None,
    client: Any = None,
) -> dict[str, Answer]:
    """Answer a typed question set with the generative backend.

    Returns only the questions the model answered *within* their declared answer
    space. Anything malformed or out-of-space is omitted, so the caller's own
    fallback handles it rather than a fabricated value entering the pipeline.
    """
    settings = settings or get_settings()
    if not questions:
        return {}

    from irtg.generation.llm import Message, get_llm_client

    client = client or get_llm_client()
    if getattr(client, "backend", "") in ("scripted", "none"):
        # A recorded-completion backend has nothing to say about novel questions.
        return {}

    prompt = (
        "## State\n"
        + _render_state(state)
        + "\n\n## Questions\n"
        + _render_questions(questions)
        + "\n\nReturn one JSON object keyed by question name."
    )
    response = client.complete(
        [Message(role="system", content=SYSTEM), Message(role="user", content=prompt)],
        role="reasoning",
        temperature=0.0,
        max_tokens=min(2048, 64 + 48 * len(questions)),
        cache_key=f"decision:{len(questions)}",
    )
    if not response.ok:
        log.warning("llm decision adapter failed: %s", response.error[:200])
        return {}

    payload = _parse_payload(response.text)
    if not payload:
        log.warning("llm decision adapter returned unparseable output")
        return {}

    answers: dict[str, Answer] = {}
    for name, question in questions.items():
        raw = payload.get(name)
        if not isinstance(raw, Mapping):
            continue

        if question.kind == "noul":
            probability = _clamp(raw.get("probability", raw.get("noul")))
            if probability is None:
                continue
            answers[name] = Answer(kind="noul", noul=round(probability, 4))
            continue

        confidence = _clamp(raw.get("confidence"), 0.5) or 0.5
        confidence = round(min(confidence, _CONFIDENCE_CAP), 4)

        if question.kind == "choice":
            options = list(question.criteria or {})
            choice = str(raw.get("choice", "")).strip()
            if choice not in options:
                # Enforce the answer space in code. Jev cannot leave it by
                # construction; a chat model can, and that answer is discarded.
                match = next(
                    (o for o in options if o.lower() == choice.lower()), None
                )
                if match is None:
                    log.debug("adapter returned out-of-space choice %r for %s",
                              choice, name)
                    continue
                choice = match
            answers[name] = Answer(
                kind="choice",
                choice=choice,
                probabilities={choice: confidence},
                confidence=confidence,
            )
            continue

        score = _clamp(raw.get("score"))
        if score is None:
            continue
        answers[name] = Answer(
            kind="score", score=round(score, 4), confidence=confidence
        )

    log.info(
        "llm decision adapter answered %d/%d question(s) via %s (%.0fms)",
        len(answers), len(questions), response.model, response.latency_ms,
    )
    return answers


def adapter_available(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    if not settings.allow_llm_decision_adapter:
        return False
    if settings.decision_backend == "heuristic":
        return False
    return settings.has_generation
