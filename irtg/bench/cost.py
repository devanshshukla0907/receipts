"""Compute and cost accounting.

Two distinct things, kept separate because they are billed differently and because
conflating them hides the whole argument for a decision model:

* **Generative** work -- tokens in and out of a chat model. Expensive per call,
  seconds of latency.
* **Decision** work -- typed questions. With Jev these are ~100ms and priced per
  input token with output free; with the LLM adapter they are full generative
  calls, which is exactly the cost the decision layer is meant to remove.

Money figures are **estimates**. Prices are hardcoded per model below and drift;
token counts come from the providers' own usage fields where available and are
approximated from character counts where they are not. Wall-clock seconds and call
counts are measured, not estimated, and are the numbers to trust.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from irtg.log import get_logger
from irtg.models import Condition, InstanceResult

log = get_logger(__name__)

#: USD per 1M tokens, (input, output). Public list prices at time of writing,
#: recorded here so a cost figure can always be traced to an assumption.
PRICING: dict[str, tuple[float, float]] = {
    # AWS Bedrock
    "us.meta.llama3-3-70b-instruct-v1:0": (0.72, 0.72),
    "meta.llama3-70b-instruct-v1:0": (2.65, 3.50),
    "qwen.qwen3-coder-30b-a3b-v1:0": (0.22, 0.95),
    "qwen.qwen3-coder-next": (0.22, 0.95),
    "qwen.qwen3-32b-v1:0": (0.15, 0.60),
    "deepseek.v3.2": (0.28, 0.42),
    "mistral.devstral-2-123b": (0.50, 1.50),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (1.00, 5.00),
    # Groq
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "qwen-2.5-coder-32b": (0.79, 0.79),
    # TypeSafe Jev: output tokens are free.
    "jev-latest": (0.042, 0.0),
    "jev-1.13.0": (0.042, 0.0),
}

#: Used when a model is not in the table, so an unknown model does not silently
#: report as free.
DEFAULT_PRICE = (0.50, 1.00)

_JEV_LATENCY_MS = 300.0   # midpoint of TypeSafe's published 70-500ms range


def price_for(model: str) -> tuple[float, float]:
    if model in PRICING:
        return PRICING[model]
    for known, price in PRICING.items():
        if known in model or model in known:
            return price
    return DEFAULT_PRICE


def estimate_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    price_in, price_out = price_for(model)
    return (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000


@dataclass(slots=True)
class CostReport:
    """Measured compute plus an estimated bill."""

    n_instances: int = 0
    n_cells: int = 0
    n_tests: int = 0

    # generative (measured)
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    generation_models: dict[str, int] = field(default_factory=dict)

    # decision (measured)
    decision_calls: int = 0
    decision_questions: int = 0
    decision_latency_ms: float = 0.0
    decision_sources: dict[str, int] = field(default_factory=dict)

    # execution (measured)
    wall_seconds: float = 0.0
    sandbox_runs: int = 0

    # estimated
    generation_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def usd_per_instance(self) -> float:
        return round(self.generation_usd / self.n_instances, 5) if self.n_instances else 0.0

    @property
    def seconds_per_cell(self) -> float:
        return round(self.wall_seconds / self.n_cells, 1) if self.n_cells else 0.0

    @property
    def mean_decision_latency_ms(self) -> float:
        if not self.decision_calls:
            return 0.0
        return round(self.decision_latency_ms / self.decision_calls, 1)

    @property
    def jev_share(self) -> float:
        total = sum(self.decision_sources.values())
        return round(self.decision_sources.get("jev", 0) / total, 4) if total else 0.0

    def projected(self, n_instances: int, n_conditions: int = 3) -> dict[str, float]:
        """Scale this run up, for planning a full sweep.

        Linear extrapolation, which is the honest simple model: per-instance cost
        is dominated by a fixed number of calls and sandbox runs, not by anything
        that amortises across instances.
        """
        if not self.n_instances:
            return {}
        scale = (n_instances * n_conditions) / max(self.n_cells, 1)
        return {
            "instances": n_instances,
            "conditions": n_conditions,
            "cells": n_instances * n_conditions,
            "estimated_usd": round(self.generation_usd * scale, 2),
            "estimated_hours": round(self.wall_seconds * scale / 3600, 2),
            "llm_calls": int(self.llm_calls * scale),
            "decision_calls": int(self.decision_calls * scale),
        }

    def decision_savings_with_jev(self) -> dict[str, float]:
        """What the decision layer would cost on Jev instead of the adapter.

        Only meaningful when the adapter answered: it compares what was actually
        spent on typed questions against Jev's published price and latency for the
        same question volume. This is the concrete version of "why a decision
        model", rather than an assertion.
        """
        adapter_calls = self.decision_sources.get("llm_adapter", 0)
        if not adapter_calls or not self.decision_calls:
            return {}
        share = adapter_calls / self.decision_calls
        # Attribute the adapter's share of decision wall time and tokens.
        adapter_ms = self.decision_latency_ms * share
        jev_ms = adapter_calls * _JEV_LATENCY_MS
        return {
            "decision_calls_on_adapter": adapter_calls,
            "questions": self.decision_questions,
            "measured_latency_s": round(adapter_ms / 1000, 1),
            "jev_projected_latency_s": round(jev_ms / 1000, 1),
            "latency_speedup": round(adapter_ms / jev_ms, 1) if jev_ms else 0.0,
        }


def build_cost_report(
    results: Sequence[InstanceResult],
    decision_rows: Sequence[dict] = (),
) -> CostReport:
    """Aggregate measured compute from stored results and the decision audit log.

    `decision_rows` are rows from the `decisions` table (kind, source, n,
    avg_latency_ms, questions), which is the only place per-call decision latency
    is recorded.
    """
    report = CostReport()
    seen_instances: set[str] = set()

    for result in results:
        report.n_cells += 1
        seen_instances.add(result.instance_id)
        report.wall_seconds += result.wall_seconds
        report.llm_calls += result.llm_calls

        for test_report in result.tests:
            report.n_tests += 1
            test = test_report.test
            report.prompt_tokens += test.prompt_tokens
            report.completion_tokens += test.completion_tokens
            if test.model:
                report.generation_models[test.model] = (
                    report.generation_models.get(test.model, 0) + 1
                )
                report.generation_usd += estimate_usd(
                    test.model, test.prompt_tokens, test.completion_tokens
                )
            # Every verdict is two sandbox runs; reruns and mutants add more.
            report.sandbox_runs += 2 + test_report.flakiness.runs + test_report.mutation.total

    report.n_instances = len(seen_instances)

    for row in decision_rows:
        count = int(row.get("n") or 0)
        report.decision_calls += count
        report.decision_questions += int(row.get("questions") or 0)
        report.decision_latency_ms += float(row.get("avg_latency_ms") or 0.0) * count
        source = str(row.get("source") or "unknown")
        report.decision_sources[source] = report.decision_sources.get(source, 0) + count

    report.generation_usd = round(report.generation_usd, 4)
    return report


def per_condition_cost(results: Sequence[InstanceResult]) -> dict[str, CostReport]:
    """Cost split by ablation arm -- is the RAG arm paying for its context?"""
    out: dict[str, CostReport] = {}
    for condition in Condition:
        scoped = [r for r in results if r.condition is condition]
        if scoped:
            out[str(condition)] = build_cost_report(scoped)
    return out


def cost_per_fault_revealing_test(report: CostReport, n_fault_revealing: int) -> float:
    """The number a team would actually budget on: dollars per useful test."""
    if not n_fault_revealing:
        return 0.0
    return round(report.generation_usd / n_fault_revealing, 4)
