"""Cached data access for the dashboard.

Every figure the dashboard shows is computed by `irtg.bench`, not here. This module
only loads and caches. That separation is deliberate: the markdown report, the
JSON API and this UI must never be able to disagree about a number.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from irtg.bench.cost import CostReport, build_cost_report, per_condition_cost
from irtg.bench.metrics import (
    all_comparisons,
    decision_source_summary,
    failure_reasons,
)
from irtg.bench.scorecard import (
    RepoScorecard,
    all_scorecards,
    gold_map_from_results,
    untrustworthy_instances,
)
from irtg.db import get_store
from irtg.models import Condition, ConditionMetrics, InstanceResult

TTL = 20


@st.cache_resource
def store():  # noqa: ANN201
    return get_store()


@st.cache_data(ttl=TTL)
def runs() -> list[dict[str, Any]]:
    return store().list_runs()


@st.cache_data(ttl=TTL)
def run_row(run_id: str) -> dict[str, Any] | None:
    return next((r for r in runs() if r["run_id"] == run_id), None)


@st.cache_data(ttl=TTL, hash_funcs={"builtins.function": id})
def results(run_id: str) -> list[InstanceResult]:
    return store().load_results(run_id)


@st.cache_data(ttl=TTL)
def metrics(run_id: str) -> list[ConditionMetrics]:
    return store().load_metrics(run_id)


@st.cache_data(ttl=TTL)
def decision_rows(run_id: str) -> list[dict[str, Any]]:
    return store().decision_stats(run_id)


@st.cache_data(ttl=TTL)
def scorecards(run_id: str) -> list[RepoScorecard]:
    data = results(run_id)
    return all_scorecards(data, gold_fault_revealing=gold_map_from_results(data))


@st.cache_data(ttl=TTL)
def costs(run_id: str) -> CostReport:
    return build_cost_report(results(run_id), decision_rows(run_id))


@st.cache_data(ttl=TTL)
def condition_costs(run_id: str) -> dict[str, CostReport]:
    return per_condition_cost(results(run_id))


@st.cache_data(ttl=TTL)
def comparisons(run_id: str) -> list[Any]:
    data = results(run_id)
    present = [c for c in Condition if any(r.condition is c for r in data)]
    return all_comparisons(data, present)


@st.cache_data(ttl=TTL)
def failures(run_id: str) -> dict[str, int]:
    return failure_reasons(results(run_id))


@st.cache_data(ttl=TTL)
def provenance(run_id: str) -> dict[str, int]:
    return decision_source_summary(results(run_id))


@st.cache_data(ttl=TTL)
def excluded(run_id: str) -> list[str]:
    return untrustworthy_instances(results(run_id))


def instances_for(run_id: str) -> dict[str, list[InstanceResult]]:
    """instance_id -> one result per condition."""
    grouped: dict[str, list[InstanceResult]] = {}
    for result in results(run_id):
        grouped.setdefault(result.instance_id, []).append(result)
    for items in grouped.values():
        items.sort(key=lambda r: list(Condition).index(r.condition))
    return grouped


def instance_record(run_id: str, instance_id: str):  # noqa: ANN201
    return store().get_instance(instance_id)


def clear() -> None:
    st.cache_data.clear()
