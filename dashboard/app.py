"""IRTG dashboard: a working tool, not a slide.

Six views, each answering a question a developer actually asks:

* **Scorecard**  -- can I point this at my repo and get usable tests?
* **Changes**    -- for this change: what function, what behaviour, what test, what
                    happened when we ran it? This is the drill-down.
* **Ablation**   -- does retrieval help, and can the sample size support saying so?
* **Tests**      -- show me every generated test and let me filter to the ones
                    that matter.
* **Compute**    -- what did this cost in tokens, calls, seconds and dollars?
* **Provenance** -- which model actually made each decision?

Every number is computed by `irtg.bench` and read from SQLite, so this view cannot
drift from the markdown report or the JSON API.

Run with `irtg dashboard`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

# Streamlit puts the script's own directory on sys.path, not the project root, so
# `dashboard.data` and `irtg` are only importable once the root is added.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dashboard import data  # noqa: E402
from irtg.bench.scorecard import GRADES, WEIGHTS  # noqa: E402
from irtg.config import get_settings  # noqa: E402
from irtg.models import Condition, ExecStatus  # noqa: E402

st.set_page_config(page_title="IRTG", page_icon="::", layout="wide")

GRADE_COLOUR = {"A": "#1a7f37", "B": "#2da44e", "C": "#bf8700", "D": "#bc4c00", "E": "#cf222e"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def pct(value: float | None) -> str:
    return "--" if value is None else f"{value:.1%}"


def status_icon(status: ExecStatus) -> str:
    if status.is_pass:
        return f"PASS ({status})"
    if status is ExecStatus.NOT_RUN:
        return "not run"
    return f"FAIL ({status})"


def verdict_banner(report) -> None:  # noqa: ANN001
    verdict = report.verdict
    if verdict.is_fault_revealing:
        st.success(
            f"**Fault-revealing.** Failed on the buggy code "
            f"(`{verdict.pre.status}`) and passed on the fixed code "
            f"(`{verdict.post.status}`)."
        )
    elif not report.test.syntax_ok:
        st.error(f"**Rejected before running:** {report.test.syntax_error}")
    else:
        st.warning(f"**Not fault-revealing.** {verdict.reason}")


def sidebar_run_picker() -> str | None:
    st.sidebar.title("IRTG")
    st.sidebar.caption("Fault-revealing regression tests from code diffs")

    all_runs = data.runs()
    if not all_runs:
        return None

    labels = {
        f"{r['run_id']}  ({r['n_instances']} changes)": r["run_id"] for r in all_runs
    }
    choice = st.sidebar.selectbox("Run", list(labels))
    run_id = labels[choice]
    row = data.run_row(run_id) or {}

    st.sidebar.markdown("---")
    st.sidebar.markdown("**This run used**")
    st.sidebar.write(
        {
            "dataset": row.get("dataset", "?"),
            "generation": row.get("generation_backend") or "unknown",
            "decisions": row.get("decision_backend") or "unknown",
        }
    )

    if (row.get("decision_backend") or "") != "http" and not row.get("jev_enabled"):
        st.sidebar.warning(
            "Typed decisions did **not** come from Jev. See Provenance for what did."
        )
    if (row.get("generation_backend") or "") == "scripted":
        st.sidebar.error(
            "Generation replayed **recorded** completions. These numbers verify the "
            "harness; they do not measure a model."
        )

    dropped = data.excluded(run_id)
    if dropped:
        st.sidebar.warning(
            f"{len(dropped)} change(s) failed the harness self-check and should be "
            "excluded from any conclusion."
        )

    st.sidebar.markdown("---")
    if st.sidebar.button("Refresh data"):
        data.clear()
        st.rerun()
    return run_id


# ---------------------------------------------------------------------------
# page: scorecard
# ---------------------------------------------------------------------------


def page_scorecard(run_id: str) -> None:
    st.title("Repository scorecard")
    st.caption(
        "One grade per repository, answering: if I point IRTG at this codebase, "
        "will it produce regression tests I can actually use?"
    )

    cards = data.scorecards(run_id)
    if not cards:
        st.info("No results for this run yet.")
        return

    for card in cards:
        colour = GRADE_COLOUR.get(card.grade, "#57606a")
        left, right = st.columns([1, 5])
        with left:
            st.markdown(
                f"<div style='text-align:center'>"
                f"<div style='font-size:76px;line-height:1;font-weight:700;color:{colour}'>"
                f"{card.grade}</div>"
                f"<div style='color:#57606a'>{card.composite:.2f} / 1.00</div></div>",
                unsafe_allow_html=True,
            )
        with right:
            st.subheader(card.repo)
            st.write(f"**{card.verdict}**")
            st.caption(
                f"{card.n_instances} change(s) · {card.n_tests} generated test(s) · "
                f"confidence: {card.confidence}"
            )

        cols = st.columns(5)
        labels = {
            "yield": "Yield",
            "oracle_strength": "Oracle strength",
            "reach": "Reach",
            "reliability": "Reliability",
            "harness_fidelity": "Harness fidelity",
        }
        for col, (key, value) in zip(cols, card.components().items(), strict=False):
            col.metric(
                labels[key],
                f"{value:.2f}",
                help=f"weight {WEIGHTS[key]:.0%} of the grade",
            )

        detail, action = st.columns([2, 3])
        with detail:
            st.markdown("**Counts**")
            st.write(
                {
                    "changes with a fault-revealing test": (
                        f"{card.n_fault_revealing_instances}/{card.n_instances}"
                    ),
                    "fault-revealing tests": card.n_fault_revealing_tests,
                    "accepted (passed the gate)": card.n_accepted,
                    "flagged for human review": card.n_needs_review,
                    "discarded as unstable": card.n_discarded,
                    "rejected before running": card.n_compile_failures,
                    "best configuration": card.best_condition or "--",
                }
            )
        with action:
            st.markdown("**What to fix first**")
            st.info(card.advice())
            if card.fault_classes:
                st.markdown("**Kinds of bug it caught**")
                st.write(card.fault_classes)

        for warning in card.warnings:
            st.warning(warning)
        st.markdown("---")

    with st.expander("How the grade is computed"):
        st.markdown(
            f"""
Five measured components, weighted:

| Component | Weight | Meaning |
|---|---|---|
| Yield | {WEIGHTS['yield']:.0%} | share of changes that got at least one fault-revealing test |
| Oracle strength | {WEIGHTS['oracle_strength']:.0%} | mean mutation score of those tests -- how much they actually pin down |
| Reach | {WEIGHTS['reach']:.0%} | share of the diff's executable changed lines the tests run |
| Reliability | {WEIGHTS['reliability']:.0%} | share of accepted tests that passed the flakiness gate cleanly |
| Harness fidelity | {WEIGHTS['harness_fidelity']:.0%} | share of the repo's **own** tests our harness reproduced |

Harness fidelity is the honesty term. If the harness cannot reproduce a project's
existing regression tests, a high yield there is not trustworthy, and the grade
says so instead of hiding it.

Grades are coarse on purpose: {", ".join(f"{letter} >= {t:.2f}" for t, letter, _ in GRADES[:-1])}.
At these sample sizes a 0.02 difference means nothing.
"""
        )


# ---------------------------------------------------------------------------
# page: changes (the drill-down)
# ---------------------------------------------------------------------------


def page_changes(run_id: str) -> None:
    st.title("Changes")
    st.caption(
        "For one change: which function moved, what behaviour changed, what test we "
        "wrote, and exactly what happened when we ran it on both versions."
    )

    grouped = data.instances_for(run_id)
    if not grouped:
        st.info("No results for this run yet.")
        return

    def label(instance_id: str) -> str:
        items = grouped[instance_id]
        solved = sum(1 for r in items if r.any_fault_revealing)
        mark = "[ok]" if solved else "[--]"
        return f"{mark} {instance_id}  ({solved}/{len(items)} arms succeeded)"

    picked = st.selectbox(
        "Change", sorted(grouped), format_func=label, key="change_picker"
    )
    variants = grouped[picked]
    instance = data.instance_record(run_id, picked)

    # ---- what changed -----------------------------------------------------
    st.header("1. What changed")
    if instance:
        head = instance.problem_statement.splitlines()[0] if instance.problem_statement else ""
        if head:
            st.markdown(f"> {head}")
        meta = st.columns(3)
        meta[0].metric("Repository", instance.repo)
        meta[1].metric("Buggy commit", instance.base_commit[:10] or "--")
        meta[2].metric("Source", instance.source)

    reference = variants[0]
    gold = reference.gold_reproduced
    if gold is True:
        st.success(
            "Harness self-check passed: the developer's own test for this change also "
            "came out fault-revealing here, so this environment is sound."
        )
    elif gold is False:
        st.error(
            "Harness self-check **failed**: the developer's own test did not reproduce "
            "here. Numbers for this change are not trustworthy -- fix the environment."
        )
    else:
        st.info("Harness self-check was not run for this change (use `--gold`).")

    left, right = st.columns([3, 2])

    with left:
        st.subheader("Functions the fix touched")
        if reference.parsed_diff and reference.parsed_diff.changed_symbols:
            frame = pd.DataFrame(
                [
                    {
                        "File": s.path,
                        "Function / class": s.qualname,
                        "Kind": s.kind,
                        "Lines": f"{s.start_line}-{s.end_line}",
                        "Churn": s.churn,
                    }
                    for s in reference.parsed_diff.changed_symbols
                ]
            )
            st.dataframe(frame, hide_index=True, use_container_width=True)
        else:
            st.caption("No symbols resolved (the diff may not touch Python).")

    with right:
        st.subheader("Behaviour that changed")
        summary = reference.change_summary
        if summary and summary.summary:
            st.markdown(f"**In one line:** {summary.summary}")
            if summary.buggy_behaviour:
                st.markdown(f"**Before (broken):** {summary.buggy_behaviour}")
            if summary.fixed_behaviour:
                st.markdown(f"**After (fixed):** {summary.fixed_behaviour}")
            if summary.trigger_conditions:
                st.markdown("**Inputs that expose it:**")
                for trigger in summary.trigger_conditions:
                    st.markdown(f"- {trigger}")
            st.caption(f"Analysis written by {summary.model}")
        else:
            st.caption("No change analysis recorded.")

    if instance and instance.patch:
        with st.expander("The developer's fix (diff)"):
            st.code(instance.patch[:8000], language="diff")
    if instance and instance.fail_to_pass:
        with st.expander("The developer's own test (held out as ground truth)"):
            st.write(instance.fail_to_pass)
            if instance.test_patch:
                st.code(instance.test_patch[:6000], language="diff")

    # ---- what we generated ------------------------------------------------
    st.header("2. What we generated, and what happened")
    tabs = st.tabs([r.condition.label for r in variants])
    for tab, result in zip(tabs, variants, strict=False):
        with tab:
            render_condition(result)


def render_condition(result) -> None:  # noqa: ANN001
    if result.error:
        st.error(f"This arm failed: {result.error}")
    for note in result.notes:
        st.caption(f"note: {note}")

    head = st.columns(4)
    head[0].metric("Tests generated", len(result.tests))
    head[1].metric(
        "Fault-revealing", sum(1 for t in result.tests if t.verdict.is_fault_revealing)
    )
    head[2].metric("Generative calls", result.llm_calls)
    head[3].metric("Seconds", f"{result.wall_seconds:.0f}")

    if result.retrieval and result.retrieval.n_retrieved:
        bundle = result.retrieval
        with st.expander(
            f"Context retrieved: {bundle.n_kept} kept of {bundle.n_retrieved} "
            f"(filtered by {bundle.decision_source})"
        ):
            st.caption(
                "Every retrieved chunk is judged for relevance before the generator "
                "sees it. Dropped chunks are shown too, so the filter is auditable."
            )
            rows = []
            for item in bundle.code_chunks + bundle.history_chunks:
                decision = item.relevance
                rows.append(
                    {
                        "Kept": "yes" if item.kept else "no",
                        "P(relevant)": (
                            f"{decision.probability:.2f}" if decision else "--"
                        ),
                        "Where": item.chunk.header,
                        "Channel": item.chunk.channel,
                        "Vector score": f"{item.vector_score:.3f}",
                    }
                )
            st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

    if not result.tests:
        st.info("No candidate tests were produced for this arm.")
        return

    for index, report in enumerate(
        sorted(result.tests, key=lambda r: -r.score.total)
    ):
        name = report.test.test_name or report.test.test_id[:8]
        with st.container(border=True):
            st.markdown(f"#### Test {index + 1}: `{name}`")
            verdict_banner(report)

            score_cols = st.columns(6)
            score_cols[0].metric("Score", f"{report.score.total:.2f}")
            score_cols[1].metric(
                "Mutation",
                f"{report.mutation.score:.2f}" if report.mutation.ran else "--",
                help="Share of deliberately broken versions of the changed code this "
                "test notices. Low means a weak oracle.",
            )
            score_cols[2].metric(
                "Changed-line coverage",
                pct(report.coverage.changed_line_rate) if report.coverage.ran else "--",
            )
            score_cols[3].metric(
                "Stable",
                f"{report.flakiness.pass_rate:.0%}"
                if report.flakiness.runs
                else "--",
                help=f"{report.flakiness.runs} repeat run(s)",
            )
            score_cols[4].metric("Gate", str(report.flakiness_gate.decision))
            score_cols[5].metric("Fault class", str(report.fault_class.label))

            st.markdown("**The test**")
            st.code(report.test.code, language="python")
            if report.test.rationale:
                st.markdown(f"**Why it fails without the fix:** {report.test.rationale}")
            st.caption(
                f"written by {report.test.model} · "
                f"{report.test.prompt_tokens} prompt + "
                f"{report.test.completion_tokens} completion tokens"
            )

            evidence = st.columns(2)
            with evidence[0]:
                st.markdown(f"**On the BUGGY code** -- {status_icon(report.verdict.pre.status)}")
                if report.verdict.pre.failure_signature:
                    st.code(report.verdict.pre.failure_signature, language="text")
                if report.verdict.pre.stdout_tail:
                    with st.expander("full output"):
                        st.code(report.verdict.pre.stdout_tail[-2500:], language="text")
            with evidence[1]:
                st.markdown(f"**On the FIXED code** -- {status_icon(report.verdict.post.status)}")
                if report.verdict.post.failure_signature:
                    st.code(report.verdict.post.failure_signature, language="text")
                if report.verdict.post.stdout_tail:
                    with st.expander("full output"):
                        st.code(report.verdict.post.stdout_tail[-2500:], language="text")

            if report.mutation.ran:
                st.caption(
                    f"Mutation detail: {report.mutation.killed} killed, "
                    f"{report.mutation.survived} survived, "
                    f"{report.mutation.timeout} timed out of {report.mutation.total} "
                    f"mutants of the changed code."
                )
            if report.flakiness.runs:
                st.caption(
                    f"Reran {report.flakiness.runs}x: outcomes "
                    f"{[str(s) for s in report.flakiness.statuses]}, "
                    f"slowest/fastest {report.flakiness.duration_spread}x, "
                    f"gate decided by {report.flakiness_gate.source}"
                    + (
                        f" (confidence {report.flakiness_gate.confidence:.2f})"
                        if report.flakiness_gate.confidence is not None
                        else ""
                    )
                )
            if report.review_reasons:
                st.warning(
                    "**Needs human review:** " + "; ".join(report.review_reasons)
                )
            if report.verdict.regression_suite_ok is False:
                st.error(
                    "Existing tests in the project broke alongside this test -- it may "
                    "be interfering with the suite."
                )


# ---------------------------------------------------------------------------
# page: ablation
# ---------------------------------------------------------------------------


def page_ablation(run_id: str) -> None:
    st.title("Ablation: does retrieval help?")
    st.caption(
        "The same changes run through three configurations. Identical code path in "
        "all three -- only the context differs."
    )

    rows = data.metrics(run_id)
    if not rows:
        st.info("No aggregated metrics for this run.")
        return

    frame = pd.DataFrame([m.model_dump() for m in rows])
    frame["Configuration"] = frame["condition"].map(lambda c: Condition(c).label)

    cols = st.columns(len(rows))
    for col, metric in zip(cols, rows, strict=False):
        col.metric(
            metric.condition.label,
            pct(metric.fault_revealing_rate),
            help=f"{metric.n_instances_fault_revealing} of {metric.n_instances} changes",
        )

    display = frame[
        [
            "Configuration", "n_instances", "fault_revealing_rate",
            "test_level_fault_revealing_rate", "compile_rate", "mean_mutation_score",
            "mean_changed_line_coverage", "mean_score", "n_needs_review",
            "n_discarded_flaky", "mean_wall_seconds",
        ]
    ].rename(
        columns={
            "n_instances": "Changes",
            "fault_revealing_rate": "Fault-revealing rate",
            "test_level_fault_revealing_rate": "Per-test rate",
            "compile_rate": "Compile rate",
            "mean_mutation_score": "Mutation",
            "mean_changed_line_coverage": "Changed-line cov",
            "mean_score": "Score",
            "n_needs_review": "Needs review",
            "n_discarded_flaky": "Discarded",
            "mean_wall_seconds": "s/change",
        }
    )
    st.dataframe(
        display.style.format(
            {
                "Fault-revealing rate": "{:.1%}",
                "Per-test rate": "{:.1%}",
                "Compile rate": "{:.1%}",
                "Mutation": "{:.2f}",
                "Changed-line cov": "{:.1%}",
                "Score": "{:.3f}",
                "s/change": "{:.0f}",
            }
        ),
        hide_index=True,
        use_container_width=True,
    )
    st.bar_chart(
        frame.set_index("Configuration")[["fault_revealing_rate"]],
        y_label="fault-revealing rate",
    )

    st.subheader("Is the difference real?")
    st.caption(
        "Paired on the change, bootstrap 95% interval. An interval spanning zero "
        "means the sample cannot tell the configurations apart."
    )
    comparisons = data.comparisons(run_id)
    if not comparisons:
        st.info("Not enough paired changes to compare.")
    for comparison in comparisons:
        text = comparison.describe()
        if comparison.significant and comparison.delta > 0:
            st.success(text)
        elif comparison.significant:
            st.error(text)
        else:
            st.info(text)

    st.subheader("Kinds of bug caught")
    st.caption("Classified against a fixed taxonomy by the decision model.")
    class_rows = [
        {
            "Configuration": m.condition.label,
            "Fault class": label,
            "Tests": count,
        }
        for m in rows
        for label, count in (m.fault_class_counts or {}).items()
        if count
    ]
    if class_rows:
        pivot = pd.DataFrame(class_rows).pivot_table(
            index="Fault class", columns="Configuration", values="Tests", fill_value=0
        )
        st.dataframe(pivot, use_container_width=True)
    else:
        st.info("No fault-revealing tests to break down yet.")

    st.subheader("Where it failed")
    reasons = data.failures(run_id)
    if reasons:
        st.dataframe(
            pd.DataFrame([{"Reason": k, "Changes": v} for k, v in reasons.items()]),
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "'Fails on both trees' means the generated test was broken, not that the "
            "bug was missed -- that is a repair problem. 'Passes on both trees' means "
            "the test does not exercise the fault at all."
        )
    else:
        st.success("Every change produced at least one fault-revealing test.")


# ---------------------------------------------------------------------------
# page: tests
# ---------------------------------------------------------------------------


def page_tests(run_id: str) -> None:
    st.title("All generated tests")

    rows = []
    for result in data.results(run_id):
        for report in result.tests:
            rows.append(
                {
                    "Change": result.instance_id,
                    "Configuration": result.condition.label,
                    "Test": report.test.test_name or report.test.test_id[:8],
                    "Fault-revealing": report.verdict.is_fault_revealing,
                    "Accepted": report.accepted,
                    "On buggy": str(report.verdict.pre.status),
                    "On fixed": str(report.verdict.post.status),
                    "Mutation": report.mutation.score if report.mutation.ran else None,
                    "Changed-line cov": (
                        report.coverage.changed_line_rate if report.coverage.ran else None
                    ),
                    "Gate": str(report.flakiness_gate.decision),
                    "Fault class": str(report.fault_class.label),
                    "Needs review": report.needs_human_review,
                    "Score": report.score.total,
                    "Compiled": report.test.syntax_ok,
                }
            )
    if not rows:
        st.info("No tests recorded for this run.")
        return

    frame = pd.DataFrame(rows)
    filters = st.columns(4)
    configs = filters[0].multiselect(
        "Configuration", sorted(frame["Configuration"].unique()),
        default=sorted(frame["Configuration"].unique()),
    )
    view_choice = filters[1].selectbox(
        "Show", ["all", "fault-revealing", "accepted", "needs review", "discarded",
                 "rejected before running"],
    )
    min_score = filters[2].slider("Minimum score", 0.0, 1.0, 0.0, 0.05)
    search = filters[3].text_input("Search test name")

    view = frame[frame["Configuration"].isin(configs)]
    view = view[view["Score"] >= min_score]
    if view_choice == "fault-revealing":
        view = view[view["Fault-revealing"]]
    elif view_choice == "accepted":
        view = view[view["Accepted"]]
    elif view_choice == "needs review":
        view = view[view["Needs review"]]
    elif view_choice == "discarded":
        view = view[view["Gate"] == "discard"]
    elif view_choice == "rejected before running":
        view = view[~view["Compiled"]]
    if search:
        view = view[view["Test"].str.contains(search, case=False, na=False)]

    st.caption(f"{len(view)} of {len(frame)} test(s)")
    st.dataframe(
        view.sort_values("Score", ascending=False),
        hide_index=True,
        use_container_width=True,
        column_config={
            "Mutation": st.column_config.ProgressColumn(
                "Mutation", min_value=0.0, max_value=1.0, format="%.2f"
            ),
            "Score": st.column_config.ProgressColumn(
                "Score", min_value=0.0, max_value=1.0, format="%.2f"
            ),
        },
    )
    st.download_button(
        "Download as CSV",
        view.to_csv(index=False),
        file_name=f"irtg-tests-{run_id}.csv",
        mime="text/csv",
    )


# ---------------------------------------------------------------------------
# page: compute and cost
# ---------------------------------------------------------------------------


def page_compute(run_id: str) -> None:
    st.title("Compute and cost")
    st.caption(
        "Calls, tokens and seconds are measured. Dollar figures are estimates from a "
        "hardcoded price table and will drift -- trust the counts first."
    )

    report = data.costs(run_id)
    top = st.columns(5)
    top[0].metric("Changes", report.n_instances)
    top[1].metric("Pipeline runs", report.n_cells, help="changes x configurations")
    top[2].metric("Generative calls", report.llm_calls)
    top[3].metric("Decision calls", report.decision_calls)
    top[4].metric("Sandbox test runs", report.sandbox_runs)

    second = st.columns(5)
    second[0].metric("Tokens in", f"{report.prompt_tokens:,}")
    second[1].metric("Tokens out", f"{report.completion_tokens:,}")
    second[2].metric("Estimated cost", f"${report.generation_usd:.4f}")
    second[3].metric("Per change", f"${report.usd_per_instance:.4f}")
    second[4].metric("Wall time", f"{report.wall_seconds / 60:.1f} min")

    st.subheader("Where the time goes")
    st.caption(
        "Execution dominates, not the model. Each test costs two sandbox runs for the "
        "verdict, plus one per repeat run and one per mutant -- which is why the "
        "mutation budget is the main knob on sweep duration."
    )
    st.write(
        {
            "sandbox test runs": report.sandbox_runs,
            "seconds per pipeline run": report.seconds_per_cell,
            "mean decision latency (ms)": report.mean_decision_latency_ms,
        }
    )

    if report.generation_models:
        st.subheader("Models used")
        st.dataframe(
            pd.DataFrame(
                [
                    {"Model": model, "Tests written": count}
                    for model, count in sorted(
                        report.generation_models.items(), key=lambda kv: -kv[1]
                    )
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )

    savings = report.decision_savings_with_jev()
    if savings:
        st.subheader("What a decision model would change")
        st.caption(
            "Typed decisions in this run were answered by a chat model. Compared with "
            "Jev's published latency for the same number of questions:"
        )
        cols = st.columns(4)
        cols[0].metric("Typed questions asked", savings["questions"])
        cols[1].metric("Measured on chat model", f"{savings['measured_latency_s']:.0f}s")
        cols[2].metric("Projected on Jev", f"{savings['jev_projected_latency_s']:.0f}s")
        cols[3].metric("Speed-up", f"{savings['latency_speedup']:.1f}x")
        st.info(
            "This is the concrete argument for the decision layer: the same judgments, "
            "an order of magnitude faster and cheaper. Measured against published "
            "figures, not assumed."
        )

    st.subheader("Planning a bigger run")
    left, right = st.columns(2)
    target = left.number_input("Changes to run", 1, 5000, 300)
    arms = right.number_input("Configurations", 1, 3, 3)
    projection = report.projected(int(target), int(arms))
    if projection:
        st.write(projection)
        st.caption(
            "Linear extrapolation: per-change cost is a fixed number of calls and "
            "sandbox runs, so it does not amortise. Wall time assumes no parallelism."
        )

    st.subheader("Cost by configuration")
    by_condition = data.condition_costs(run_id)
    if by_condition:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Configuration": Condition(name).label,
                        "Generative calls": c.llm_calls,
                        "Tokens in": c.prompt_tokens,
                        "Tokens out": c.completion_tokens,
                        "Estimated $": round(c.generation_usd, 4),
                        "Seconds": round(c.wall_seconds),
                    }
                    for name, c in by_condition.items()
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "Retrieval arms send more context, so they cost more per change. If they "
            "do not also catch more bugs, that is a finding."
        )


# ---------------------------------------------------------------------------
# page: provenance
# ---------------------------------------------------------------------------


def page_provenance(run_id: str) -> None:
    st.title("Decision provenance")
    st.caption(
        "Which model actually answered each typed question. A run using the fallback "
        "measures something different from a run using a decision model, and this page "
        "exists so that can never be glossed over."
    )

    rows = data.decision_rows(run_id)
    if rows:
        frame = pd.DataFrame(rows).rename(
            columns={
                "kind": "Decision slot",
                "source": "Answered by",
                "n": "Calls",
                "avg_latency_ms": "Avg latency (ms)",
                "questions": "Questions",
            }
        )
        st.dataframe(frame, hide_index=True, use_container_width=True)
    else:
        st.info("No typed decisions recorded for this run.")

    st.subheader("Per-test provenance")
    summary = data.provenance(run_id)
    if summary:
        st.dataframe(
            pd.DataFrame(
                [{"Slot : source": k, "Decisions": v} for k, v in summary.items()]
            ),
            hide_index=True,
            use_container_width=True,
        )

    st.markdown(
        """
| Source | What it means |
|---|---|
| `jev` | A System One model returned a calibrated typed answer. |
| `llm_adapter` | A chat model answered the same typed question. Real judgment, **not calibrated**, ~100x the cost per decision. Confidence is capped and out-of-space answers are discarded in code. |
| `heuristic` | Local rules: keyword overlap, pass-rate thresholds. Weakest tier, present so the pipeline runs with no credentials. |
"""
    )

    dropped = data.excluded(run_id)
    if dropped:
        st.subheader("Changes excluded by the harness self-check")
        st.error(
            "For these changes the developer's own regression test did **not** come "
            "out fault-revealing in our sandbox. That is an environment failure, not "
            "a model failure, and these should be excluded from any conclusion."
        )
        st.write(dropped)

    row = data.run_row(run_id) or {}
    notes = json.loads(row.get("notes") or "[]")
    if notes:
        st.subheader("Run notes")
        for note in notes:
            (st.warning if note.startswith(("WARNING", "NOTE")) else st.caption)(note)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

PAGES = {
    "Scorecard": page_scorecard,
    "Changes (drill-down)": page_changes,
    "Ablation": page_ablation,
    "All tests": page_tests,
    "Compute and cost": page_compute,
    "Provenance": page_provenance,
}


def main() -> None:
    run_id = sidebar_run_picker()
    if run_id is None:
        st.title("No runs recorded yet")
        st.markdown(
            """
            Produce some data first:

            ```bash
            irtg demo                                   # offline self-check
            irtg mine pallets/click --limit 12           # mine real bugs
            irtg bench --source .irtg/datasets/mined-pallets__click.jsonl --gold
            ```
            """
        )
        st.caption(f"Database: {get_settings().db_path.resolve()}")
        return

    choice = st.sidebar.radio("View", list(PAGES), key="page")
    st.sidebar.markdown("---")
    st.sidebar.caption(
        "A test counts as **fault-revealing** only if it fails on the pre-change code "
        "and passes on the post-change code. Decided by execution, not by a model."
    )
    PAGES[choice](run_id)


main()
