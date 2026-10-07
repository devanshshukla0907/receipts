"""Phase 4a: chunk relevance filtering.

The cheapest Jev slot to validate, which is why it comes first. Retrieval returns
`top_k` chunks whether or not any of them are useful; a vector score says "this
was the nearest thing in the index", not "this helps write a test for this bug".
Passing all twelve to the generator spends context on noise and, worse, invites
the model to write tests for whichever unrelated function it just read.

One request covers every chunk in the bundle: a Noul per chunk, evaluated in
parallel against the same state. That is the whole reason this is affordable at
benchmark scale -- twelve chunks x 300 instances x 2 RAG arms is 7,200 judgments,
which is one request per instance-condition here and 7,200 LLM calls otherwise.

The keep/drop threshold lives in `settings.relevance_keep_threshold`, in code,
not in the prompt.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from irtg.config import get_settings
from irtg.jev.client import Answer, JevClient, Noul, Question, get_jev_client
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    Condition,
    DecisionSource,
    ParsedDiff,
    RelevanceDecision,
    RetrievalBundle,
    RetrievedChunk,
)
from irtg.rag.embed import code_tokens

log = get_logger(__name__)

_INSTRUCTION = (
    "Would this code help someone write a regression test that fails on the buggy "
    "version of the change described in the state and passes on the fixed version? "
    "Answer true only if it is directly useful: it defines or wraps the code under "
    "change, constructs the inputs that test needs, shows how the code under change "
    "is called, or defines an exception or type the assertion will reference. Answer "
    "false if it merely mentions similar words, belongs to an unrelated feature, or "
    "is boilerplate such as imports, logging setup or configuration."
)

_HISTORY_INSTRUCTION = (
    "Would this past commit help someone write a regression test for the change "
    "described in the state? Answer true only if it concerns the same behaviour or "
    "the same edge case, or shows how this code has previously broken and been "
    "tested. Answer false if it merely touches the same file for unrelated reasons, "
    "such as formatting, renaming or dependency bumps."
)


def _state(
    instance: BenchInstance, parsed: ParsedDiff, chunks: Sequence[RetrievedChunk]
) -> dict[str, str]:
    """The shared state: the change, plus every candidate chunk, labelled."""
    symbols = ", ".join(
        dict.fromkeys(s.qualname for s in parsed.changed_symbols if not s.qualname.startswith("<"))
    )
    parts = {
        "changed_files": ", ".join(f.path for f in parsed.source_files) or "(none)",
        "changed_symbols": symbols or "(unknown)",
        "issue": (instance.problem_statement or "(no issue text)")[:2000],
        "fix_diff": "\n".join(f.patch_text for f in parsed.source_files)[:6000],
    }
    for idx, item in enumerate(chunks):
        parts[f"candidate{idx}"] = f"{item.chunk.header}\n{item.chunk.text[:2500]}"
    return parts


def _heuristic(
    state: object, questions: Mapping[str, Question]
) -> dict[str, Answer]:
    """Lexical-overlap fallback, used only when Jev is unavailable.

    Deliberately simple and deliberately labelled: it measures token overlap
    between the candidate and the change, which is a far weaker signal than the
    judgment Jev makes. Reported as HEURISTIC so no ablation result is ever
    attributed to a decision model that did not run.
    """
    if not isinstance(state, Mapping):
        return {name: Answer(kind="noul", noul=0.5) for name in questions}

    change_tokens = set(
        code_tokens(
            " ".join(
                str(state.get(key, ""))
                for key in ("changed_symbols", "changed_files", "fix_diff", "issue")
            )
        )
    )
    answers: dict[str, Answer] = {}
    for name in questions:
        candidate_key = name.replace("relevance_", "")
        text = str(state.get(candidate_key, ""))
        tokens = set(code_tokens(text))
        if not tokens or not change_tokens:
            answers[name] = Answer(kind="noul", noul=0.0)
            continue
        overlap = len(tokens & change_tokens) / len(tokens)
        # Squash into a probability-like range without pretending to be calibrated.
        answers[name] = Answer(kind="noul", noul=round(min(1.0, overlap * 2.5), 4))
    return answers


def filter_bundle(
    bundle: RetrievalBundle,
    instance: BenchInstance,
    parsed: ParsedDiff,
    *,
    client: JevClient | None = None,
    threshold: float | None = None,
    run_id: str = "",
    keep_at_least: int = 1,
) -> RetrievalBundle:
    """Attach a `RelevanceDecision` to every retrieved chunk.

    `keep_at_least` guards against the degenerate outcome where every chunk is
    dropped and the RAG arm silently degenerates into the LLM-only arm: if
    nothing clears the threshold, the single highest-probability chunk is kept and
    the fact is logged.
    """
    settings = get_settings()
    threshold = settings.relevance_keep_threshold if threshold is None else threshold
    chunks = list(bundle.code_chunks)
    history = list(bundle.history_chunks)
    if not chunks and not history:
        return bundle

    client = client or get_jev_client()
    questions: dict[str, Question] = {
        f"relevance_candidate{i}": Noul(_INSTRUCTION) for i in range(len(chunks))
    }
    questions.update(
        {
            f"relevance_history{i}": Noul(_HISTORY_INSTRUCTION)
            for i in range(len(history))
        }
    )

    state = _state(instance, parsed, chunks)
    for idx, item in enumerate(history):
        state[f"history{idx}"] = item.chunk.text[:2500]

    result = client.ask(
        state,
        questions,
        fallback=_heuristic,
        kind="chunk_relevance",
        run_id=run_id,
        instance_id=instance.instance_id,
        condition=str(bundle.condition),
    )

    def decide(prefix: str, items: list[RetrievedChunk]) -> list[RetrievedChunk]:
        out: list[RetrievedChunk] = []
        for idx, item in enumerate(items):
            answer = result.get(f"relevance_{prefix}{idx}")
            probability = answer.truth
            out.append(
                item.model_copy(
                    update={
                        "relevance": RelevanceDecision(
                            keep=probability >= threshold,
                            probability=round(probability, 4),
                            confidence=answer.confidence,
                            source=result.source,
                            note="" if result.ok else result.error[:200],
                        )
                    }
                )
            )
        return out

    filtered_code = decide("candidate", chunks)
    filtered_history = decide("history", history)

    if keep_at_least and not any(c.kept for c in filtered_code) and filtered_code:
        best = max(
            range(len(filtered_code)),
            key=lambda i: filtered_code[i].relevance.probability if filtered_code[i].relevance else 0.0,
        )
        rescued = filtered_code[best]
        assert rescued.relevance is not None
        filtered_code[best] = rescued.model_copy(
            update={
                "relevance": rescued.relevance.model_copy(
                    update={
                        "keep": True,
                        "note": "kept as best-of-bundle: nothing cleared the threshold",
                    }
                )
            }
        )
        log.info(
            "no chunk cleared relevance threshold %.2f for %s; keeping best (p=%.3f)",
            threshold,
            instance.instance_id,
            rescued.relevance.probability,
        )

    dropped = sum(1 for c in filtered_code + filtered_history if not c.kept)
    updated = bundle.model_copy(
        update={
            "code_chunks": filtered_code,
            "history_chunks": filtered_history,
            "filtered_out": dropped,
            "jev_calls": bundle.jev_calls + 1,
            "decision_source": result.source,
        }
    )
    log.info(
        "relevance filter [%s]: kept %d/%d chunk(s), source=%s, %.0fms",
        bundle.condition,
        updated.n_kept,
        updated.n_retrieved,
        result.source,
        result.latency_ms,
    )
    return updated


def filter_stats(bundle: RetrievalBundle) -> dict[str, float | int | str]:
    """Numbers for the write-up: how selective was the filter, and who decided?"""
    decided = [c for c in bundle.code_chunks + bundle.history_chunks if c.relevance]
    probs = [c.relevance.probability for c in decided if c.relevance]
    return {
        "retrieved": bundle.n_retrieved,
        "kept": bundle.n_kept,
        "dropped": bundle.filtered_out,
        "keep_rate": round(bundle.n_kept / bundle.n_retrieved, 4) if bundle.n_retrieved else 0.0,
        "mean_probability": round(sum(probs) / len(probs), 4) if probs else 0.0,
        "source": str(bundle.decision_source),
    }


def is_noop_condition(condition: Condition) -> bool:
    """The LLM-only arm has nothing to filter; skip the call entirely."""
    return not condition.uses_rag


__all__ = ["DecisionSource", "filter_bundle", "filter_stats", "is_noop_condition"]
