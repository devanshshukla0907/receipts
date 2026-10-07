"""Thin reporting and integration layer: webhook receiver, PR bot, JSON API."""

from irtg.api.github_bot import (
    PRAnalysis,
    analyse_local_diff,
    analyse_pull_request,
    instance_from_pull_request,
)

__all__ = [
    "PRAnalysis",
    "analyse_local_diff",
    "analyse_pull_request",
    "instance_from_pull_request",
]
