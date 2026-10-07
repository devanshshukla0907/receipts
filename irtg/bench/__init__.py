"""Benchmarking: the sweep, the metrics, and the rendered reports."""

from irtg.bench.cost import (
    CostReport,
    build_cost_report,
    cost_per_fault_revealing_test,
    estimate_usd,
    per_condition_cost,
)
from irtg.bench.metrics import (
    PairedComparison,
    aggregate,
    all_comparisons,
    compare,
    decision_source_summary,
    failure_reasons,
    fault_class_table,
    per_repo_rates,
)
from irtg.bench.report import (
    comment_marker,
    render_ablation_table,
    render_benchmark_report,
    render_pr_comment,
)
from irtg.bench.runner import (
    ALL_CONDITIONS,
    make_run_id,
    rerun_failures,
    run_benchmark,
)
from irtg.bench.scorecard import (
    WEIGHTS,
    RepoScorecard,
    all_scorecards,
    build_scorecard,
    gold_map_from_results,
    untrustworthy_instances,
)

__all__ = [
    "ALL_CONDITIONS",
    "WEIGHTS",
    "CostReport",
    "PairedComparison",
    "RepoScorecard",
    "aggregate",
    "all_comparisons",
    "all_scorecards",
    "build_cost_report",
    "build_scorecard",
    "comment_marker",
    "compare",
    "cost_per_fault_revealing_test",
    "decision_source_summary",
    "estimate_usd",
    "failure_reasons",
    "fault_class_table",
    "gold_map_from_results",
    "make_run_id",
    "per_condition_cost",
    "per_repo_rates",
    "render_ablation_table",
    "render_benchmark_report",
    "render_pr_comment",
    "rerun_failures",
    "run_benchmark",
    "untrustworthy_instances",
]
