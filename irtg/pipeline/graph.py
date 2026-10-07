"""The pipeline, as a LangGraph state machine.

    plan -> understand -> retrieve -> filter -> generate
         -> execute -> mutate -> gate -> tag -> score

Each node does one thing and records what it did on `PipelineState`. The graph
shape is identical for all three ablation conditions -- `retrieve` and `filter`
become no-ops for `llm_only` rather than being skipped by a different code path,
so the arms cannot diverge in any way other than the context they receive.

Failures are recorded, not raised: one broken instance must not abort a
300-instance sweep, and an instance that failed for environmental reasons has to
be distinguishable in the results from one where generation genuinely failed.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from irtg.chunking import enclosing_symbol_sources, locate_changed_symbols
from irtg.config import Settings, get_settings
from irtg.diff.parse import changed_line_map, parse_patch
from irtg.execution.coverage import measure_changed_line_coverage
from irtg.execution.mutation import score_test as score_mutation
from irtg.execution.sandbox import InstanceSandbox, SandboxError
from irtg.generation import RegressionTestGenerator
from irtg.generation.prompts import module_hint_from_diff
from irtg.jev import filter_bundle, gate_test, get_jev_client, tag_tests
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    Condition,
    CoverageResult,
    ExecStatus,
    FlakinessSignals,
    InstanceResult,
    MutationResult,
    TestReport,
)
from irtg.pipeline.state import PipelineState, finalise_report, summarise_state
from irtg.rag import render_context, retrieve
from irtg.vcs import ensure_checkout

log = get_logger(__name__)

StateDict = dict[str, Any]
_KEY = "state"


def _unwrap(payload: StateDict) -> PipelineState:
    return payload[_KEY]


def _wrap(state: PipelineState) -> StateDict:
    return {_KEY: state}


# ---------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------


def node_plan(payload: StateDict) -> StateDict:
    """Parse the diff, materialise the repo, and locate the changed symbols.

    The AST refinement here is what makes everything downstream work: a diff's
    hunk headers give at best a function name and often nothing, while the real
    AST gives the full pre-change source of every symbol the fix touches -- the
    single most useful thing to put in front of the generator.
    """
    state = _unwrap(payload)
    state.started_at = time.perf_counter()
    instance = state.instance

    state.parsed_diff = parse_patch(instance.patch)
    if not state.parsed_diff.files:
        state.fail("diff could not be parsed or is empty")
        return _wrap(state)
    if not state.parsed_diff.source_files:
        state.fail("diff touches no source files (test-only or documentation change)")
        return _wrap(state)

    state.changed_lines = changed_line_map(instance.patch).post

    try:
        state.repo_path = ensure_checkout(
            instance.repo,
            instance.base_commit,
            local_path=instance.local_path,
            url=instance.clone_url,
        )
    except Exception as exc:  # noqa: BLE001
        state.fail(f"could not obtain a checkout: {exc}")
        return _wrap(state)

    try:
        refined = locate_changed_symbols(instance.patch, state.repo_path, pre_change=True)
        if refined:
            state.parsed_diff = state.parsed_diff.model_copy(
                update={"changed_symbols": refined}
            )
        anchors = enclosing_symbol_sources(instance.patch, state.repo_path, pre_change=True)
        state.anchors = list(anchors.values())
    except Exception as exc:  # noqa: BLE001
        state.note(f"AST refinement unavailable: {exc}")

    post_symbols = locate_changed_symbols(
        instance.patch, state.repo_path, pre_change=False
    )
    state.mutation_targets = [
        (s.path, (s.start_line, s.end_line))
        for s in post_symbols
        if not s.qualname.startswith("<") and s.path.endswith(".py")
    ] or [(path, None) for path in state.changed_lines if path.endswith(".py")]

    log.info(
        "plan %s [%s]: %d changed file(s), symbols=%s",
        instance.instance_id,
        state.condition,
        len(state.parsed_diff.source_files),
        [s.qualname for s in state.parsed_diff.changed_symbols][:5],
    )
    return _wrap(state)


def node_understand(payload: StateDict) -> StateDict:
    """Generative change understanding (reasoning model)."""
    state = _unwrap(payload)
    generator = _generator(state)
    assert state.parsed_diff is not None
    state.change_summary = generator.understand(
        state.instance, state.parsed_diff, anchors=state.anchors
    )
    state.llm_calls = generator.llm_calls
    return _wrap(state)


def node_retrieve(payload: StateDict) -> StateDict:
    """Retrieve repository context. A no-op for the LLM-only arm, by design."""
    state = _unwrap(payload)
    assert state.parsed_diff is not None
    if not state.condition.uses_rag:
        state.retrieval = None
        return _wrap(state)
    try:
        state.retrieval = retrieve(
            state.instance,
            state.repo_path or Path(),
            state.condition,
            state.parsed_diff,
            summary=state.change_summary,
            anchors=state.anchors,
        )
    except Exception as exc:  # noqa: BLE001
        state.note(f"retrieval failed, continuing without context: {exc}")
        state.retrieval = None
    return _wrap(state)


def node_filter(payload: StateDict) -> StateDict:
    """Jev relevance filter over the retrieved chunks."""
    state = _unwrap(payload)
    if state.retrieval is None or state.retrieval.n_retrieved == 0:
        return _wrap(state)
    assert state.parsed_diff is not None
    client = get_jev_client()
    before = client.calls
    state.retrieval = filter_bundle(
        state.retrieval,
        state.instance,
        state.parsed_diff,
        client=client,
        run_id=state.run_id,
    )
    state.jev_calls += client.calls - before
    state.context_text = render_context(state.retrieval)
    return _wrap(state)


def node_generate(payload: StateDict) -> StateDict:
    """Synthesise candidate regression tests."""
    state = _unwrap(payload)
    assert state.parsed_diff is not None
    generator = _generator(state)
    state.tests = generator.generate(
        state.instance,
        state.parsed_diff,
        state.condition,
        repo_root=state.repo_path or Path(),
        anchors=state.anchors,
        retrieved_context=state.context_text,
        summary=state.change_summary,
    )
    state.llm_calls = generator.llm_calls
    if not state.tests:
        state.fail("no candidate tests were generated")
    return _wrap(state)


def node_execute(payload: StateDict) -> StateDict:
    """Run every candidate on both trees: the fault-revealing determination."""
    state = _unwrap(payload)
    if not state.tests:
        return _wrap(state)

    try:
        sandbox = InstanceSandbox(
            state.instance, install=state.install_repo, keep=state.keep_worktrees
        )
        sandbox.prepare()
    except (SandboxError, Exception) as exc:  # noqa: BLE001
        state.fail(f"sandbox preparation failed: {exc}")
        return _wrap(state)

    state.sandbox = sandbox  # type: ignore[attr-defined]
    for note in sandbox.notes:
        state.note(note)

    if state.compare_gold:
        try:
            state.gold_verdict = sandbox.gold_test_verdict()
            if state.gold_verdict.pre.status is not ExecStatus.NOT_RUN and not (
                state.gold_verdict.is_fault_revealing
            ):
                # The harness could not reproduce the benchmark's own ground truth,
                # so nothing measured for this instance can be trusted.
                state.note(
                    "gold regression test is not fault-revealing here: "
                    f"pre={state.gold_verdict.pre.status}, "
                    f"post={state.gold_verdict.post.status} "
                    "(environment is probably incomplete)"
                )
        except Exception as exc:  # noqa: BLE001
            state.note(f"gold baseline unavailable: {exc}")

    generator = _generator(state)
    module_hint = module_hint_from_diff(state.parsed_diff) if state.parsed_diff else ""
    reports: list[TestReport] = []

    for test in state.tests:
        if not test.syntax_ok:
            reports.append(TestReport(test=test))
            continue

        verdict = sandbox.evaluate(test, check_regressions=state.check_regressions)
        current = test

        # Repair policy, and the reasoning matters:
        #
        # The *fixed* tree is the oracle for correct behaviour. A test that fails
        # there is simply wrong -- a bad import, a mocked-away side effect, an
        # assertion on the old behaviour -- and repairing it against that failure
        # is what a developer would do.
        #
        # A test that fails only on the *buggy* tree is doing exactly what it was
        # asked to do, and is never sent here. Repairing on a pre-change failure
        # would be fitting the test to the bug, which would make the whole metric
        # circular.
        attempts = state.settings.repair_attempts
        for attempt in range(attempts):
            if verdict.passes_post:
                break
            error_text = (
                (verdict.post.stderr_tail or "") + "\n" + (verdict.post.stdout_tail or "")
            )
            repaired = generator.repair(
                current,
                error_text,
                anchors=state.anchors,
                module_hint=module_hint,
                attempt=attempt,
            )
            state.llm_calls = generator.llm_calls
            if repaired is None:
                break
            state.note(f"repaired {current.test_name or current.test_id[:8]}")
            current = repaired
            if not current.syntax_ok:
                break
            verdict = sandbox.evaluate(current, check_regressions=state.check_regressions)

        reports.append(TestReport(test=current, verdict=verdict))

    state.reports = reports
    return _wrap(state)


def node_mutate(payload: StateDict) -> StateDict:
    """Mutation score and changed-line coverage for the tests that ran."""
    state = _unwrap(payload)
    sandbox = getattr(state, "sandbox", None)
    if sandbox is None or not state.reports:
        return _wrap(state)

    updated: list[TestReport] = []
    for report in state.reports:
        mutation = MutationResult()
        coverage = CoverageResult(
            total_changed_lines=sum(len(v) for v in state.changed_lines.values())
        )

        # Both measurements require the test to pass on the fixed tree: mutation
        # scoring needs a green baseline to perturb, and coverage of a failing test
        # measures nothing useful.
        if report.test.syntax_ok and report.verdict.passes_post:
            if state.run_mutation and state.mutation_targets:
                try:
                    mutation = score_mutation(
                        sandbox,
                        report.test,
                        targets=state.mutation_targets,
                        limit=state.settings.mutation_max_mutants,
                    )
                except Exception as exc:  # noqa: BLE001
                    state.note(f"mutation scoring failed: {exc}")
            if state.run_coverage and state.changed_lines:
                try:
                    trees = sandbox.prepare()
                    sandbox.write_test(trees.post, report.test)
                    try:
                        coverage = measure_changed_line_coverage(
                            trees.post, report.test.target_path, state.changed_lines
                        )
                    finally:
                        sandbox.remove_test(trees.post, report.test)
                except Exception as exc:  # noqa: BLE001
                    state.note(f"coverage measurement failed: {exc}")

        updated.append(report.model_copy(update={"mutation": mutation, "coverage": coverage}))

    state.reports = updated
    return _wrap(state)


def node_gate(payload: StateDict) -> StateDict:
    """Repeat-run the tests and let Jev decide keep / discard / needs_review."""
    state = _unwrap(payload)
    sandbox = getattr(state, "sandbox", None)
    if sandbox is None or not state.reports:
        return _wrap(state)

    client = get_jev_client()
    updated: list[TestReport] = []
    for report in state.reports:
        signals = FlakinessSignals()
        gate = report.flakiness_gate

        if report.test.syntax_ok and report.verdict.passes_post and state.run_flakiness:
            try:
                signals = sandbox.rerun(report.test)
            except Exception as exc:  # noqa: BLE001
                state.note(f"reruns failed: {exc}")
            if signals.runs:
                before = client.calls
                gate = gate_test(
                    report.test,
                    signals,
                    client=client,
                    run_id=state.run_id,
                    condition=str(state.condition),
                )
                state.jev_calls += client.calls - before
        updated.append(
            report.model_copy(update={"flakiness": signals, "flakiness_gate": gate})
        )

    state.reports = updated
    return _wrap(state)


def node_tag(payload: StateDict) -> StateDict:
    """Fault-class tagging: one Jev request for every test in the instance."""
    state = _unwrap(payload)
    if not state.reports or state.parsed_diff is None:
        return _wrap(state)

    client = get_jev_client()
    before = client.calls
    tags = tag_tests(
        state.instance,
        state.parsed_diff,
        [r.test for r in state.reports],
        client=client,
        run_id=state.run_id,
        condition=str(state.condition),
    )
    state.jev_calls += client.calls - before

    state.reports = [
        report.model_copy(update={"fault_class": tag})
        for report, tag in zip(state.reports, tags, strict=False)
    ]
    return _wrap(state)


def node_score(payload: StateDict) -> StateDict:
    """Finalise scores, flag review cases, tear the sandbox down."""
    state = _unwrap(payload)
    state.reports = [finalise_report(report) for report in state.reports]

    sandbox = getattr(state, "sandbox", None)
    if sandbox is not None:
        try:
            sandbox.cleanup()
        except Exception as exc:  # noqa: BLE001
            log.debug("sandbox cleanup failed: %s", exc)
        state.sandbox = None  # type: ignore[attr-defined]

    if state.started_at:
        state.wall_seconds = time.perf_counter() - state.started_at
    log.info("pipeline done: %s", summarise_state(state))
    return _wrap(state)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_GENERATORS: dict[int, RegressionTestGenerator] = {}


def _generator(state: PipelineState) -> RegressionTestGenerator:
    """One generator per state object, so token counts accumulate correctly."""
    key = id(state)
    if key not in _GENERATORS:
        _GENERATORS[key] = RegressionTestGenerator(settings=state.settings)
    return _GENERATORS[key]


def _release_generator(state: PipelineState) -> None:
    _GENERATORS.pop(id(state), None)


# ---------------------------------------------------------------------------
# graph
# ---------------------------------------------------------------------------


def _should_continue(payload: StateDict) -> str:
    """Short-circuit to scoring when the instance cannot proceed."""
    state = _unwrap(payload)
    return "score" if state.failed else "continue"


def build_graph() -> Any:
    """Compile the pipeline graph.

    Falls back to a plain sequential runner if LangGraph is unavailable, so the
    pipeline never becomes unrunnable because of an orchestration dependency.
    """
    try:
        from langgraph.graph import END, StateGraph
    except ImportError:  # pragma: no cover - optional
        log.warning("langgraph not installed; using the sequential fallback runner")
        return None

    graph = StateGraph(dict)
    graph.add_node("plan", node_plan)
    graph.add_node("understand", node_understand)
    graph.add_node("retrieve", node_retrieve)
    graph.add_node("filter", node_filter)
    graph.add_node("generate", node_generate)
    graph.add_node("execute", node_execute)
    graph.add_node("mutate", node_mutate)
    graph.add_node("gate", node_gate)
    graph.add_node("tag", node_tag)
    graph.add_node("score", node_score)

    graph.set_entry_point("plan")
    graph.add_conditional_edges(
        "plan", _should_continue, {"continue": "understand", "score": "score"}
    )
    graph.add_edge("understand", "retrieve")
    graph.add_edge("retrieve", "filter")
    graph.add_edge("filter", "generate")
    graph.add_conditional_edges(
        "generate", _should_continue, {"continue": "execute", "score": "score"}
    )
    graph.add_edge("execute", "mutate")
    graph.add_edge("mutate", "gate")
    graph.add_edge("gate", "tag")
    graph.add_edge("tag", "score")
    graph.add_edge("score", END)
    return graph.compile()


_SEQUENCE = (
    node_plan,
    node_understand,
    node_retrieve,
    node_filter,
    node_generate,
    node_execute,
    node_mutate,
    node_gate,
    node_tag,
)

_compiled: Any | None = None


def get_graph() -> Any:
    global _compiled
    if _compiled is None:
        _compiled = build_graph()
    return _compiled


def run_sequential(state: PipelineState) -> PipelineState:
    """The graph's semantics without LangGraph: same nodes, same short-circuits."""
    payload = _wrap(state)
    for node in _SEQUENCE:
        payload = node(payload)
        current = _unwrap(payload)
        if current.failed:
            break
    return _unwrap(node_score(payload))


def run_pipeline(
    instance: BenchInstance,
    condition: Condition,
    *,
    run_id: str = "adhoc",
    settings: Settings | None = None,
    **options: Any,
) -> InstanceResult:
    """Run one (instance, condition) end to end and return a persistable result."""
    state = PipelineState(
        instance=instance,
        condition=condition,
        run_id=run_id,
        settings=settings or get_settings(),
        **options,
    )
    graph = get_graph()
    try:
        if graph is None:
            state = run_sequential(state)
        else:
            output = graph.invoke(_wrap(state))
            state = _unwrap(output)
    except Exception as exc:  # noqa: BLE001 - never let one instance kill a sweep
        log.exception("pipeline crashed for %s [%s]", instance.instance_id, condition)
        state.fail(f"pipeline crashed: {type(exc).__name__}: {exc}")
        sandbox = getattr(state, "sandbox", None)
        if sandbox is not None:
            try:
                sandbox.cleanup()
            except Exception:  # noqa: BLE001
                pass
    finally:
        _release_generator(state)
    return state.to_result()
