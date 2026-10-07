"""Rendering: the ablation table, and the GitHub PR comment.

Two audiences, one source of truth. The benchmark report is the research artefact;
the PR comment is the product surface. Both are rendered from persisted models, so
what a reviewer reads on a pull request and what the write-up reports cannot drift.

Disclosure is not optional in either: which backend generated, which model decided
(Jev or the labelled heuristic fallback), and whether the embedding backend was
semantic or lexical. A number without that context is not interpretable.
"""

from __future__ import annotations

from collections.abc import Sequence

from irtg.bench.metrics import (
    PairedComparison,
    all_comparisons,
    cost_summary,
    decision_source_summary,
    failure_reasons,
    fault_class_table,
    per_repo_rates,
)
from irtg.models import (
    BenchmarkReport,
    Condition,
    ConditionMetrics,
    GateDecision,
    InstanceResult,
    TestReport,
)

_NA = "--"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(out)


def _pct(value: float) -> str:
    return f"{value:.1%}"


# ---------------------------------------------------------------------------
# benchmark report
# ---------------------------------------------------------------------------


def render_ablation_table(metrics: Sequence[ConditionMetrics]) -> str:
    headers = [
        "Condition", "n", "Fault-revealing rate", "Test-level", "Compile rate",
        "Mutation", "Changed-line cov", "Score", "Needs review", "s/instance",
    ]
    rows = []
    for metric in metrics:
        rows.append([
            metric.condition.label,
            metric.n_instances,
            _pct(metric.fault_revealing_rate),
            _pct(metric.test_level_fault_revealing_rate),
            _pct(metric.compile_rate),
            f"{metric.mean_mutation_score:.2f}",
            _pct(metric.mean_changed_line_coverage),
            f"{metric.mean_score:.3f}",
            metric.n_needs_review,
            f"{metric.mean_wall_seconds:.0f}",
        ])
    return _table(headers, rows)


def render_fault_classes(metrics: Sequence[ConditionMetrics]) -> str:
    table = fault_class_table(metrics)
    conditions = [str(m.condition) for m in metrics]
    headers = ["Fault class (Jev)", *[Condition(c).label for c in conditions]]
    rows = []
    for label, counts in table.items():
        values = [counts.get(c, 0) for c in conditions]
        if not any(values):
            continue
        rows.append([label, *values])
    if not rows:
        return "_No fault-revealing tests to break down._"
    return _table(headers, rows)


def render_comparisons(comparisons: Sequence[PairedComparison]) -> str:
    if not comparisons:
        return "_Not enough paired instances for a comparison._"
    lines = []
    for comparison in comparisons:
        lines.append(f"- {comparison.describe()}")
    return "\n".join(lines)


def observed_decision_label(
    report: BenchmarkReport, results: Sequence[InstanceResult] = ()
) -> str:
    """Describe what actually answered the typed questions.

    Derived from the recorded provenance rather than from configuration flags: a
    run can be configured for Jev and still fall through to another tier, and the
    header must say what happened, not what was intended.
    """
    if results:
        counts: dict[str, int] = {}
        for key, value in decision_source_summary(results).items():
            source = key.split(":", 1)[-1]
            counts[source] = counts.get(source, 0) + value
        if counts:
            total = sum(counts.values())
            ranked = sorted(counts.items(), key=lambda kv: -kv[1])
            labels = {
                "jev": "Jev",
                "llm_adapter": "LLM adapter (not Jev, not calibrated)",
                "heuristic": "heuristic fallback",
            }
            head = labels.get(ranked[0][0], ranked[0][0])
            if len(ranked) == 1:
                return head
            share = round(100 * ranked[0][1] / total)
            rest = ", ".join(
                f"{labels.get(name, name)} {round(100 * n / total)}%"
                for name, n in ranked[1:]
            )
            return f"{head} {share}% + {rest}"
    return "Jev" if report.jev_enabled else "heuristic fallback"


def render_benchmark_report(
    report: BenchmarkReport,
    results: Sequence[InstanceResult] = (),
    *,
    include_per_repo: bool = True,
) -> str:
    """The full markdown research report for one sweep."""
    generation = "Groq" if report.groq_enabled else (report.generation_backend or "not Groq")
    parts: list[str] = [
        f"# IRTG benchmark report — `{report.run_id}`",
        "",
        f"**Dataset:** {report.dataset} · **Instances:** {report.n_instances} · "
        f"**Generation:** {generation} · "
        f"**Decisions:** {observed_decision_label(report, results)}",
        "",
        "A test counts as **fault-revealing** only if it fails on the pre-change "
        "(buggy) tree and passes on the post-change (fixed) tree. Both runs use the "
        "same command, the same environment and a fixed `PYTHONHASHSEED`; the "
        "developer's own regression test is never present.",
        "",
        "## Ablation",
        "",
        render_ablation_table(report.conditions),
    ]

    if results:
        conditions = [m.condition for m in report.conditions]
        parts += [
            "",
            "### Paired comparisons (instance-level, bootstrap 95% CI)",
            "",
            render_comparisons(all_comparisons(results, conditions)),
        ]

    parts += [
        "",
        "## Fault classes of the fault-revealing tests",
        "",
        "Assigned by the decision model against a fixed taxonomy, not by the "
        "generative model.",
        "",
        render_fault_classes(report.conditions),
    ]

    if results:
        parts += [
            "",
            "## Where it failed",
            "",
            _table(
                ["Reason", "Instances"],
                [[reason, count] for reason, count in failure_reasons(results).items()]
                or [["(none)", 0]],
            ),
            "",
            "## Decision provenance",
            "",
            _table(
                ["Slot : source", "Decisions"],
                [[key, value] for key, value in decision_source_summary(results).items()]
                or [["(none)", 0]],
            ),
        ]
        if include_per_repo:
            repo_rates = per_repo_rates(results)
            if len(repo_rates) > 1:
                conditions = [str(m.condition) for m in report.conditions]
                parts += [
                    "",
                    "## Fault-revealing rate by repository",
                    "",
                    _table(
                        ["Repository", *[Condition(c).label for c in conditions]],
                        [
                            [repo, *[_pct(rates.get(c, 0.0)) for c in conditions]]
                            for repo, rates in repo_rates.items()
                        ],
                    ),
                ]
        costs = cost_summary(results)
        parts += [
            "",
            "## Cost",
            "",
            f"{costs['llm_calls']} generative call(s), {costs['jev_calls']} decision "
            f"call(s), {costs['wall_seconds']}s total across {costs['instances']} cell(s).",
        ]

    if report.notes:
        parts += ["", "## Run notes", ""] + [f"- {note}" for note in report.notes]

    return "\n".join(parts) + "\n"


# ---------------------------------------------------------------------------
# PR comment
# ---------------------------------------------------------------------------

_MARKER = "<!-- irtg-report -->"


def _verdict_badge(report: TestReport) -> str:
    if not report.test.syntax_ok:
        return "rejected"
    if report.verdict.is_fault_revealing:
        return "fault-revealing"
    if report.verdict.passes_post and not report.verdict.fails_pre:
        return "passes on both trees"
    return "did not run cleanly"


def render_pr_comment(
    result: InstanceResult,
    *,
    repo: str = "",
    pr_number: int | None = None,
    include_code: bool = True,
    max_tests: int = 3,
) -> str:
    """The PR comment: what was generated, what it proves, what needs a human."""
    header = f"{_MARKER}\n## IRTG — generated regression tests"
    if not result.tests:
        reason = result.error or "no candidate tests were produced for this diff"
        return (
            f"{header}\n\nNo tests to propose for this change.\n\n"
            f"**Reason:** {reason}\n"
        )

    accepted = [t for t in result.tests if t.accepted]
    review = [t for t in result.tests if t.needs_human_review]
    lines = [
        header,
        "",
        f"Analysed {len(result.tests)} candidate test(s) against this diff. "
        f"**{len(accepted)}** proved fault-revealing: failing on the pre-change code "
        "and passing with this change applied.",
        "",
        _table(
            ["Test", "Verdict", "Fault class", "Mutation", "Changed-line cov", "Gate", "Score"],
            [
                [
                    f"`{t.test.test_name or t.test.test_id[:8]}`",
                    _verdict_badge(t),
                    str(t.fault_class.label),
                    f"{t.mutation.score:.2f}" if t.mutation.ran else _NA,
                    _pct(t.coverage.changed_line_rate) if t.coverage.ran else _NA,
                    str(t.flakiness_gate.decision),
                    f"{t.score.total:.2f}",
                ]
                for t in sorted(result.tests, key=lambda r: -r.score.total)[:max_tests]
            ],
        ),
    ]

    if include_code and accepted:
        best = max(accepted, key=lambda t: t.score.total)
        lines += [
            "",
            "<details><summary>Proposed test</summary>",
            "",
            f"`{best.test.target_path}`",
            "",
            "```python",
            best.test.code.strip(),
            "```",
            "",
            f"**Why this fails without the fix:** {best.test.rationale or 'see the diff above.'}",
            "",
            f"**Evidence:** pre-change `{best.verdict.pre.status}`"
            + (
                f" — `{best.verdict.pre.failure_signature}`"
                if best.verdict.pre.failure_signature
                else ""
            )
            + f", post-change `{best.verdict.post.status}`.",
            "",
            "</details>",
        ]

    if review:
        lines += [
            "",
            "### Needs a human look",
            "",
        ]
        for item in review:
            name = item.test.test_name or item.test.test_id[:8]
            lines.append(f"- `{name}`: " + "; ".join(item.review_reasons))

    discarded = [
        t for t in result.tests if t.flakiness_gate.decision is GateDecision.DISCARD
    ]
    if discarded:
        lines += [
            "",
            f"{len(discarded)} candidate(s) were discarded as unreliable after "
            "repeat runs.",
        ]

    lines += [
        "",
        "---",
        f"<sub>Condition: {result.condition.label} · "
        f"{result.llm_calls} generative call(s), {result.jev_calls} decision call(s) · "
        f"{result.wall_seconds:.0f}s. Fault classes and gates are typed decisions, not "
        "generated text.</sub>",
    ]
    return "\n".join(lines) + "\n"


def comment_marker() -> str:
    """Marker used to find and update a previous IRTG comment instead of stacking."""
    return _MARKER
