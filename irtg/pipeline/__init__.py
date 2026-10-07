"""Orchestration: the stateful pipeline graph and its scoring."""

from irtg.pipeline.graph import build_graph, get_graph, run_pipeline, run_sequential
from irtg.pipeline.state import (
    PipelineState,
    finalise_report,
    score_test_report,
    summarise_state,
)

__all__ = [
    "PipelineState",
    "build_graph",
    "finalise_report",
    "get_graph",
    "run_pipeline",
    "run_sequential",
    "score_test_report",
    "summarise_state",
]
