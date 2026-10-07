"""The DECISION role: TypeSafe Jev, a System One model.

Jev does not generate text. You hand it one `state` plus a set of typed
questions, and it answers all of them in parallel against that state, returning
values your code can branch on plus calibrated probabilities and confidence.

Three primitives, and the whole decision layer is built from them:

* ``Noul``   -- is this statement true? returns a probability in [0, 1]
* ``Choice`` -- pick one option from a named set; returns choice + probabilities
                + confidence
* ``Score``  -- position on a rubric you define; returns score + confidence

Why this and not another LLM call: every decision in this pipeline (is this chunk
relevant, which fault class is this, keep or discard this test) has a known,
closed answer space. Asking a text model to emit JSON for those answers means
parsing strings, no calibration, and a latency/cost profile that makes per-chunk
filtering unaffordable. Here, one request covers every chunk in a retrieval
bundle.

Three transports, in preference order:

1. the official ``typesafe-sdk``,
2. raw HTTP to ``POST /v1/systemone`` (identical semantics, no extra dependency),
3. a per-caller heuristic fallback so the pipeline stays runnable without a key.

Fallback answers are tagged ``DecisionSource.HEURISTIC`` and carried through to
the database and the report. No number in this project can silently attribute a
heuristic decision to Jev.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from irtg.config import Settings, get_settings
from irtg.log import get_logger
from irtg.models import DecisionSource

log = get_logger(__name__)

QuestionKind = Literal["noul", "choice", "score"]

#: Jev's documented ceiling on options per Choice question.
MAX_CHOICE_OPTIONS = 255
#: Keep a comfortable margin under the 64k context budget for state + questions.
MAX_STATE_CHARS = 90_000


# ---------------------------------------------------------------------------
# questions
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Question:
    kind: QuestionKind
    instructions: str
    criteria: Mapping[str, str] | Sequence[str] | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": self.kind, "instructions": self.instructions}
        if self.criteria is not None:
            payload["criteria"] = (
                dict(self.criteria)
                if isinstance(self.criteria, Mapping)
                else list(self.criteria)
            )
        return payload


def Noul(instructions: str) -> Question:  # noqa: N802 - mirrors the SDK's naming
    """Is this statement true? Returns P(true)."""
    return Question(kind="noul", instructions=instructions)


def Choice(instructions: str, criteria: Mapping[str, str]) -> Question:  # noqa: N802
    """Pick one option. `criteria` maps option name -> what it means."""
    if len(criteria) > MAX_CHOICE_OPTIONS:
        raise ValueError(f"Choice supports at most {MAX_CHOICE_OPTIONS} options")
    return Question(kind="choice", instructions=instructions, criteria=criteria)


def Score(instructions: str, criteria: Sequence[str]) -> Question:  # noqa: N802
    """Position on an ordered rubric, lowest rung first."""
    return Question(kind="score", instructions=instructions, criteria=list(criteria))


# ---------------------------------------------------------------------------
# answers
# ---------------------------------------------------------------------------


class Answer(BaseModel):
    kind: QuestionKind = "noul"
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None

    @property
    def truth(self) -> float:
        """P(true) for a Noul; the winning probability otherwise."""
        if self.noul is not None:
            return float(self.noul)
        if self.probabilities:
            return float(max(self.probabilities.values()))
        return 0.0

    def is_true(self, threshold: float = 0.5) -> bool:
        """Thresholding is the caller's decision, never the model's.

        Raise the threshold where a false positive is expensive; lower it where a
        false negative is.
        """
        return self.truth >= threshold


class JevResult(BaseModel):
    answers: dict[str, Answer] = Field(default_factory=dict)
    model: str = ""
    source: DecisionSource = DecisionSource.HEURISTIC
    latency_ms: float = 0.0
    n_questions: int = 0
    input_tokens: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.answers) and not self.error

    @property
    def from_jev(self) -> bool:
        return self.source is DecisionSource.JEV

    def get(self, name: str) -> Answer:
        return self.answers.get(name, Answer())

    def truth(self, name: str, default: float = 0.0) -> float:
        answer = self.answers.get(name)
        return answer.truth if answer else default


#: A fallback computes answers locally when Jev is unreachable. It lives with the
#: caller, next to the domain knowledge that justifies it.
Fallback = Callable[[Any, Mapping[str, Question]], dict[str, Answer]]


# ---------------------------------------------------------------------------
# answer parsing (shared by both transports)
# ---------------------------------------------------------------------------


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_answer(raw: Any, question: Question) -> Answer:
    """Tolerantly read one answer, whether it arrives as an object or a dict."""
    def field(name: str) -> Any:
        if isinstance(raw, Mapping):
            return raw.get(name)
        return getattr(raw, name, None)

    probabilities: dict[str, float] = {}
    raw_probs = field("probabilities")
    if isinstance(raw_probs, Mapping):
        for key, value in raw_probs.items():
            coerced = _coerce_float(value)
            if coerced is not None:
                probabilities[str(key)] = coerced

    choice = field("choice")
    return Answer(
        kind=question.kind,
        noul=_coerce_float(field("noul")),
        choice=str(choice) if choice is not None else None,
        score=_coerce_float(field("score")),
        probabilities=probabilities,
        confidence=_coerce_float(field("confidence")),
    )


def _truncate_state(state: Any) -> Any:
    """Keep the request inside Jev's context budget without silent corruption."""
    if isinstance(state, str) and len(state) > MAX_STATE_CHARS:
        log.warning("truncating Jev state from %d to %d chars", len(state), MAX_STATE_CHARS)
        return state[:MAX_STATE_CHARS] + "\n[state truncated]"
    if isinstance(state, Mapping):
        out: dict[str, Any] = {}
        budget = MAX_STATE_CHARS
        for key, value in state.items():
            text = value if isinstance(value, str) else str(value)
            if len(text) > budget:
                out[str(key)] = text[: max(budget, 0)] + "\n[truncated]"
                budget = 0
            else:
                out[str(key)] = value
                budget -= len(text)
        return out
    return state


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------


class JevClient:
    """One typed-decision request per call; many questions per request."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._sdk: Any | None = None
        self._transport = "heuristic"
        if self.settings.has_jev and self.settings.decision_backend in (
            "auto", "jev",
        ):
            self._transport = self._init_remote()
        elif self._adapter_enabled():
            self._transport = "llm_adapter"
            log.warning(
                "no TypeSafe API key: typed decisions will be answered by a chat "
                "model (DecisionSource.LLM_ADAPTER), which is not Jev and is not "
                "calibrated -- see irtg/jev/adapter.py"
            )
        elif not self.settings.jev_allow_heuristic_fallback:
            raise RuntimeError(
                "no decision backend: set IRTG_TYPESAFE_API_KEY, enable the LLM "
                "adapter, or allow the heuristic fallback"
            )
        else:
            log.warning(
                "no TypeSafe API key: decision layer will use labelled heuristics "
                "(DecisionSource.HEURISTIC), not Jev"
            )
        self.calls = 0
        self.questions_asked = 0
        self.total_latency_ms = 0.0

    # ------------------------------------------------------------------ transport
    def _init_remote(self) -> str:
        try:
            from typesafe_sdk import TypeSafeClient  # type: ignore[import-not-found]

            self._sdk = TypeSafeClient(api_key=self.settings.typesafe_api_key)
            log.info("decision backend: Jev via typesafe-sdk (%s)", self.settings.jev_model)
            return "sdk"
        except Exception as exc:  # noqa: BLE001 - SDK is optional
            log.info("typesafe-sdk unavailable (%s); using the HTTP API directly", exc)
            log.info("decision backend: Jev via HTTP (%s)", self.settings.jev_model)
            return "http"

    @property
    def transport(self) -> str:
        return self._transport

    @property
    def available(self) -> bool:
        """True only when *Jev itself* is reachable."""
        return self._transport in ("sdk", "http")

    @property
    def decides_with_a_model(self) -> bool:
        """True when decisions come from a model at all (Jev or the adapter)."""
        return self.available or self._transport == "llm_adapter"

    @property
    def expected_source(self) -> DecisionSource:
        if self.available:
            return DecisionSource.JEV
        if self._transport == "llm_adapter":
            return DecisionSource.LLM_ADAPTER
        return DecisionSource.HEURISTIC

    # ------------------------------------------------------------------------ ask
    def ask(
        self,
        state: Any,
        questions: Mapping[str, Question],
        *,
        fallback: Fallback | None = None,
        kind: str = "decision",
        run_id: str = "",
        instance_id: str = "",
        condition: str = "",
        log_decision: bool = True,
    ) -> JevResult:
        """Evaluate every question against `state` in a single request.

        Adding questions barely changes the latency, so the pipeline batches
        aggressively (every retrieved chunk in one call) rather than looping.
        """
        if not questions:
            return JevResult(source=DecisionSource.HEURISTIC, n_questions=0)

        started = time.perf_counter()
        result: JevResult | None = None

        # Preference order: Jev, then the LLM adapter on the same typed questions,
        # then the caller's local heuristic. Each tier is labelled with its own
        # DecisionSource so a run can always be read for what it actually was.
        if self.available:
            result = self._ask_remote(_truncate_state(state), questions)
            if not result.ok:
                log.warning("Jev call failed (%s); trying the next tier", result.error)
                result = None

        if result is None and self._adapter_enabled():
            adapted = self._ask_adapter(state, questions)
            if adapted is not None and adapted.ok:
                result = adapted

        if result is None:
            if fallback is not None:
                result = self._ask_fallback(state, questions, fallback)
            else:
                result = JevResult(
                    source=DecisionSource.HEURISTIC,
                    error="no decision backend available and no fallback supplied",
                    n_questions=len(questions),
                )

        result.latency_ms = result.latency_ms or round((time.perf_counter() - started) * 1000, 2)
        result.n_questions = len(questions)

        self.calls += 1
        self.questions_asked += len(questions)
        self.total_latency_ms += result.latency_ms

        if log_decision:
            self._record(result, kind, run_id, instance_id, condition)
        return result

    def _adapter_enabled(self) -> bool:
        from irtg.jev.adapter import adapter_available

        return adapter_available(self.settings)

    def _ask_adapter(
        self, state: Any, questions: Mapping[str, Question]
    ) -> JevResult | None:
        """Answer the same typed questions with a chat model (not Jev)."""
        from irtg.jev.adapter import answer_with_llm

        try:
            answers = answer_with_llm(state, questions, settings=self.settings)
        except Exception as exc:  # noqa: BLE001
            log.warning("llm decision adapter raised: %s", exc)
            return None
        if not answers:
            return None
        missing = [name for name in questions if name not in answers]
        if missing:
            # Partial answers are still used: the caller reads each answer by name
            # and a missing one degrades to that slot's documented default, which
            # beats discarding good answers over one bad key.
            log.info(
                "llm adapter left %d/%d question(s) unanswered", len(missing), len(questions)
            )
        return JevResult(
            answers=answers,
            model=f"llm-adapter:{self.settings.bedrock_reasoning_model}"
            if self.settings.has_bedrock
            else "llm-adapter",
            source=DecisionSource.LLM_ADAPTER,
        )

    def _ask_fallback(
        self,
        state: Any,
        questions: Mapping[str, Question],
        fallback: Fallback,
        *,
        error: str = "",
    ) -> JevResult:
        try:
            answers = fallback(state, questions)
        except Exception as exc:  # noqa: BLE001
            log.error("heuristic fallback raised: %s", exc)
            return JevResult(
                source=DecisionSource.HEURISTIC, error=f"fallback failed: {exc}"
            )
        return JevResult(
            answers=answers,
            # Model name records *why* we fell back, so the audit trail explains
            # itself without cross-referencing logs.
            model="heuristic" if not error else f"heuristic (after: {error[:120]})",
            source=DecisionSource.HEURISTIC,
        )

    def _ask_remote(self, state: Any, questions: Mapping[str, Question]) -> JevResult:
        if self._transport == "sdk":
            return self._ask_sdk(state, questions)
        return self._ask_http(state, questions)

    # ------------------------------------------------------------------------ sdk
    def _ask_sdk(self, state: Any, questions: Mapping[str, Question]) -> JevResult:
        try:
            from typesafe_sdk import Choice as SdkChoice  # type: ignore[import-not-found]
            from typesafe_sdk import Noul as SdkNoul
            from typesafe_sdk import Score as SdkScore
        except Exception as exc:  # noqa: BLE001 - pragma: no cover
            return JevResult(error=f"typesafe-sdk import failed: {exc}")

        payload: dict[str, Any] = {}
        for name, question in questions.items():
            if question.kind == "noul":
                payload[name] = SdkNoul(instructions=question.instructions)
            elif question.kind == "choice":
                payload[name] = SdkChoice(
                    instructions=question.instructions, criteria=dict(question.criteria or {})
                )
            else:
                payload[name] = SdkScore(
                    instructions=question.instructions, criteria=list(question.criteria or [])
                )
        try:
            response = self._sdk.system_one(  # type: ignore[union-attr]
                state=state, questions=payload, model=self.settings.jev_model
            )
        except Exception as exc:  # noqa: BLE001
            return JevResult(error=f"{type(exc).__name__}: {exc}")

        raw_answers = getattr(response, "answers", {}) or {}
        answers = {
            name: parse_answer(raw_answers.get(name), question)
            for name, question in questions.items()
            if (raw_answers.get(name) if isinstance(raw_answers, Mapping) else None) is not None
        }
        usage = getattr(response, "usage", None)
        return JevResult(
            answers=answers,
            model=str(getattr(response, "model", self.settings.jev_model)),
            source=DecisionSource.JEV,
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            error="" if answers else "empty answer set from typesafe-sdk",
        )

    # ----------------------------------------------------------------------- http
    def _ask_http(self, state: Any, questions: Mapping[str, Question]) -> JevResult:
        import httpx
        from tenacity import (
            retry,
            retry_if_exception_type,
            stop_after_attempt,
            wait_exponential,
        )

        url = self.settings.jev_base_url.rstrip("/") + "/systemone"
        body = {
            "model": self.settings.jev_model,
            "state": state,
            "questions": {name: q.to_payload() for name, q in questions.items()},
        }

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(min=1, max=15),
            retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
            reraise=True,
        )
        def _call() -> dict[str, Any]:
            response = httpx.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.settings.typesafe_api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=self.settings.jev_timeout_seconds,
            )
            # 429 carries retry-after; tenacity's backoff is a reasonable stand-in.
            response.raise_for_status()
            return response.json()

        try:
            payload = _call()
        except Exception as exc:  # noqa: BLE001
            return JevResult(error=f"{type(exc).__name__}: {exc}")

        raw_answers = payload.get("answers") or {}
        if not isinstance(raw_answers, Mapping):
            return JevResult(error=f"unexpected answers payload: {type(raw_answers).__name__}")
        answers = {
            name: parse_answer(raw_answers[name], question)
            for name, question in questions.items()
            if name in raw_answers
        }
        usage = payload.get("usage") or {}
        return JevResult(
            answers=answers,
            model=str(payload.get("model") or self.settings.jev_model),
            source=DecisionSource.JEV,
            input_tokens=int(usage.get("input_tokens") or 0),
            error="" if answers else "no answers returned",
        )

    # --------------------------------------------------------------------- audit
    def _record(
        self, result: JevResult, kind: str, run_id: str, instance_id: str, condition: str
    ) -> None:
        try:
            from irtg.db import get_store

            get_store().log_decision(
                kind,
                str(result.source),
                run_id=run_id,
                instance_id=instance_id,
                condition=condition,
                model=result.model,
                latency_ms=result.latency_ms,
                n_questions=result.n_questions,
                payload={
                    "error": result.error,
                    "input_tokens": result.input_tokens,
                    "answers": {k: v.model_dump() for k, v in result.answers.items()},
                },
            )
        except Exception as exc:  # noqa: BLE001 - auditing must never break a run
            log.debug("could not log decision (%s)", exc)

    # --------------------------------------------------------------------- stats
    def usage(self) -> dict[str, Any]:
        return {
            "transport": self._transport,
            "calls": self.calls,
            "questions": self.questions_asked,
            "mean_latency_ms": (
                round(self.total_latency_ms / self.calls, 2) if self.calls else 0.0
            ),
        }


_client: JevClient | None = None


def get_jev_client(refresh: bool = False) -> JevClient:
    global _client
    if _client is None or refresh:
        _client = JevClient()
    return _client


def batch_questions(
    prefix: str, items: Sequence[Any], builder: Callable[[Any], Question]
) -> dict[str, Question]:
    """Name a question per item: `prefix0`, `prefix1`, ... (order preserved)."""
    return {f"{prefix}{i}": builder(item) for i, item in enumerate(items)}
