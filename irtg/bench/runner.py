"""Phase 6: the benchmark sweep.

Runs N instances x up to 3 conditions and writes every cell to SQLite as it goes.

Two design points that matter at 300 instances:

* **Resumable.** A sweep of this size will be interrupted. Completed cells are
  skipped on restart, so an interrupted run costs nothing but the cell in flight.
* **Instance-major ordering.** All conditions for one instance run together, so
  the repository checkout and the vector index are built once and reused across
  the three arms instead of three times. It also means a partial run is balanced
  across conditions -- stopping halfway leaves a comparable subset rather than a
  complete `llm_only` arm and nothing else.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from irtg.bench.metrics import aggregate
from irtg.config import get_settings
from irtg.db import Store, get_store
from irtg.jev import get_jev_client, triage
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    BenchmarkReport,
    Condition,
    InstanceResult,
)
from irtg.pipeline import run_pipeline

log = get_logger(__name__)

ALL_CONDITIONS: tuple[Condition, ...] = (
    Condition.LLM_ONLY,
    Condition.RAG_CODE,
    Condition.RAG_CODE_HISTORY,
)

ProgressHook = Callable[[str, InstanceResult], None]


def make_run_id(prefix: str = "run") -> str:
    return f"{prefix}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"


def run_benchmark(
    instances: Sequence[BenchInstance],
    *,
    conditions: Sequence[Condition] = ALL_CONDITIONS,
    run_id: str | None = None,
    dataset: str = "swebench_lite",
    resume: bool = True,
    use_triage: bool = False,
    store: Store | None = None,
    on_result: ProgressHook | None = None,
    stop_after_errors: int | None = None,
    **pipeline_options: Any,
) -> BenchmarkReport:
    """Run the sweep and return the aggregated report."""
    settings = get_settings()
    store = store or get_store()
    run_id = run_id or make_run_id()
    conditions = list(conditions)

    jev = get_jev_client()
    from irtg.generation.llm import get_llm_client

    llm = get_llm_client()

    selected = list(instances)
    notes: list[str] = [
        f"generative backend: {getattr(llm, 'backend', 'unknown')}",
        f"decision backend: {jev.transport}",
        f"embedding backend: {settings.embedding_backend}",
        f"sandbox backend: {settings.sandbox_backend}",
    ]
    if not jev.available:
        if jev.decides_with_a_model:
            notes.append(
                "NOTE: Jev was not configured; typed decisions were answered by a "
                "chat model through the LLM adapter (DecisionSource.LLM_ADAPTER). "
                "Real judgments, but not calibrated the way Jev's are."
            )
        else:
            notes.append(
                "WARNING: no decision model was reachable; every typed decision "
                "came from the labelled heuristic fallback"
            )
    if getattr(llm, "backend", "") == "scripted":
        notes.append(
            "WARNING: generation used recorded completions; these numbers verify the "
            "harness and do not measure model quality"
        )

    if use_triage:
        report = triage(selected, run_id=run_id)
        keep = set(report.kept)
        dropped = [i for i in selected if i.instance_id not in keep]
        notes.append(
            f"triage ({report.source}) dropped {len(dropped)} of {len(selected)} instances"
        )
        for verdict in report.dropped:
            notes.append(f"  dropped {verdict.instance_id}: {verdict.reason}")
        selected = [i for i in selected if i.instance_id in keep]

    store.start_run(
        run_id,
        dataset,
        len(selected),
        conditions,
        jev_enabled=jev.available,
        groq_enabled=getattr(llm, "backend", "") == "groq",
        generation_backend=getattr(llm, "backend", ""),
        decision_backend=jev.transport,
    )
    for instance in selected:
        store.upsert_instance(instance)

    log.info(
        "benchmark %s: %d instance(s) x %d condition(s) = %d cell(s)",
        run_id, len(selected), len(conditions), len(selected) * len(conditions),
    )

    results: list[InstanceResult] = []
    consecutive_errors = 0
    started = time.perf_counter()
    total_cells = len(selected) * len(conditions)
    done_cells = 0

    for index, instance in enumerate(selected, 1):
        for condition in conditions:
            done_cells += 1
            if resume and store.is_done(run_id, instance.instance_id, condition):
                log.info(
                    "[%d/%d] skip (already done) %s [%s]",
                    done_cells, total_cells, instance.instance_id, condition,
                )
                cached = [
                    r for r in store.load_results(run_id, condition)
                    if r.instance_id == instance.instance_id
                ]
                results.extend(cached)
                continue

            log.info(
                "[%d/%d] %s [%s] (instance %d/%d)",
                done_cells, total_cells, instance.instance_id, condition,
                index, len(selected),
            )
            result = run_pipeline(
                instance, condition, run_id=run_id, **pipeline_options
            )
            store.save_result(result)
            results.append(result)
            if on_result:
                try:
                    on_result(run_id, result)
                except Exception as exc:  # noqa: BLE001
                    log.debug("progress hook failed: %s", exc)

            if result.error:
                consecutive_errors += 1
                if stop_after_errors and consecutive_errors >= stop_after_errors:
                    notes.append(
                        f"aborted after {consecutive_errors} consecutive errors; "
                        "the environment is probably misconfigured"
                    )
                    log.error(notes[-1])
                    return _finalise(store, run_id, dataset, selected, conditions,
                                     results, notes, jev, llm)
            else:
                consecutive_errors = 0

    notes.append(f"sweep wall time: {round(time.perf_counter() - started, 1)}s")
    return _finalise(
        store, run_id, dataset, selected, conditions, results, notes, jev, llm
    )


def _finalise(
    store: Store,
    run_id: str,
    dataset: str,
    instances: Sequence[BenchInstance],
    conditions: Sequence[Condition],
    results: Sequence[InstanceResult],
    notes: Sequence[str],
    jev: Any,
    llm: Any,
) -> BenchmarkReport:
    report = BenchmarkReport(
        run_id=run_id,
        dataset=dataset,
        n_instances=len(instances),
        jev_enabled=bool(getattr(jev, "available", False)),
        groq_enabled=getattr(llm, "backend", "") == "groq",
        generation_backend=getattr(llm, "backend", ""),
        decision_backend=getattr(jev, "transport", ""),
        notes=list(notes),
        finished_at=datetime.now(UTC),
    )
    # Aggregate from the database rather than from `results`, so a resumed run
    # reports over every completed cell, not only the ones this process ran.
    persisted = store.load_results(run_id)
    source = persisted or list(results)
    report.conditions = [aggregate(condition, source) for condition in conditions]
    store.save_report(report)
    log.info("benchmark %s complete: %s", run_id, {
        str(m.condition): m.fault_revealing_rate for m in report.conditions
    })
    return report


def rerun_failures(
    run_id: str, *, store: Store | None = None, **pipeline_options: Any
) -> list[InstanceResult]:
    """Retry only the cells that errored. Useful after fixing an environment."""
    store = store or get_store()
    rows = store.query(
        "SELECT instance_id, condition FROM results WHERE run_id=? AND ok=0", (run_id,)
    )
    out: list[InstanceResult] = []
    for row in rows:
        instance = store.get_instance(row["instance_id"])
        if instance is None:
            continue
        condition = Condition(row["condition"])
        log.info("retrying %s [%s]", instance.instance_id, condition)
        result = run_pipeline(instance, condition, run_id=run_id, **pipeline_options)
        store.save_result(result)
        out.append(result)
    return out
