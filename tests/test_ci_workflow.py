"""Static checks on the CI/CD workflow (.github/workflows/ci.yml)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"


@pytest.fixture(scope="module")
def ci() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _steps(ci: dict):
    for job in ci["jobs"].values():
        yield from job.get("steps", [])


def test_every_workflow_parses():
    for path in WORKFLOWS.glob("*.yml"):
        assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict), path


def test_minimal_top_level_permissions(ci):
    assert ci["permissions"] == {"contents": "read"}


def test_actions_are_pinned_to_commit_shas(ci):
    uses = [step["uses"] for step in _steps(ci) if "uses" in step]
    assert uses
    for ref in uses:
        assert re.search(r"@[0-9a-f]{40}$", ref), ref


def test_jobs_exist(ci):
    assert {"test", "docker", "audit", "deploy"} <= set(ci["jobs"])


def test_deploy_is_manual_and_main_only(ci):
    deploy = ci["jobs"]["deploy"]
    assert "refs/heads/main" in deploy["if"]
    assert "workflow_dispatch" in deploy["if"]
    assert "inputs.deploy" in deploy["if"]
    # PyYAML reads the bare `on` key as the boolean True.
    triggers = ci[True]
    assert triggers["workflow_dispatch"]["inputs"]["deploy"]["default"] is False


def test_deploy_steps_skip_without_secrets(ci):
    steps = ci["jobs"]["deploy"]["steps"]
    check, rest = steps[0], steps[1:]
    assert check["id"] == "secrets"
    assert rest
    for step in rest:
        assert "steps.secrets.outputs.configured == 'true'" in step["if"]
    for step in steps:
        assert "secrets." not in step.get("run", "")


def test_lint_and_tests_run(ci):
    runs = [step.get("run", "") for step in ci["jobs"]["test"]["steps"]]
    assert any("ruff check irtg tests" in run for run in runs)
    assert any("pytest" in run for run in runs)
