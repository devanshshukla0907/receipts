"""Coverage of the *changed lines*, not of the repository.

Whole-file or whole-repo coverage says almost nothing here: a generated test can
import a 2,000-line module and report high coverage while never touching the four
lines the diff changed. The number that matters is the share of changed lines the
test actually executes, so that is what is measured.

Run on the fixed tree (where the changed lines exist in post-change numbering) via
`coverage run -m pytest`, then read the JSON report.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from irtg.config import get_settings
from irtg.execution.pytest_runner import base_env
from irtg.log import get_logger
from irtg.models import CoverageResult

log = get_logger(__name__)


def measure_changed_line_coverage(
    tree: Path | str,
    test_path: str,
    changed_lines: Mapping[str, set[int]],
    *,
    timeout: int | None = None,
    python: str | None = None,
) -> CoverageResult:
    """Fraction of the diff's changed lines executed by `test_path`."""
    settings = get_settings()
    tree = Path(tree)

    # Only Python files can be covered. Counting a changed CHANGES.md or .rst line
    # in the denominator makes 100% unreachable by construction and quietly
    # understates every test -- a bug fix that also edits a changelog would cap the
    # metric well below 1.0 for reasons that have nothing to do with the test.
    measurable = {
        path: lines
        for path, lines in changed_lines.items()
        if path.endswith(".py") and lines and (tree / path).exists()
    }
    total_changed = sum(len(v) for v in measurable.values())
    result = CoverageResult(total_changed_lines=total_changed)
    if not total_changed:
        return result

    sources = list(measurable)
    changed_lines = measurable

    with tempfile.TemporaryDirectory(prefix="irtg-cov-") as tmpdir:
        data_file = Path(tmpdir) / ".coverage"
        json_file = Path(tmpdir) / "coverage.json"
        env = base_env(tree, {"COVERAGE_FILE": str(data_file)})
        interpreter = python or sys.executable

        run_cmd = [
            interpreter, "-m", "coverage", "run",
            f"--include={','.join(sources)}",
            "--branch",
            "-m", "pytest",
            "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
            "-o", "addopts=",
            test_path,
        ]
        try:
            proc = subprocess.run(
                run_cmd,
                cwd=str(tree),
                capture_output=True,
                timeout=timeout or settings.test_timeout_seconds * 2,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            log.warning("coverage run timed out in %s", tree)
            return result
        except FileNotFoundError as exc:
            log.warning("coverage unavailable (%s)", exc)
            return result

        if not data_file.exists() and proc.returncode not in (0, 1):
            log.debug(
                "coverage produced no data (exit %s): %s",
                proc.returncode,
                proc.stderr.decode("utf-8", "replace")[-300:],
            )
            return result

        report = subprocess.run(
            [interpreter, "-m", "coverage", "json", "-o", str(json_file), "--quiet"],
            cwd=str(tree),
            capture_output=True,
            timeout=120,
            env=env,
            check=False,
        )
        if not json_file.exists():
            log.debug(
                "coverage json failed: %s", report.stderr.decode("utf-8", "replace")[-300:]
            )
            return result

        try:
            payload = json.loads(json_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return result

    files = payload.get("files") or {}
    executed_by_path: dict[str, set[int]] = {}
    executable_by_path: dict[str, set[int]] = {}
    for raw_path, entry in files.items():
        normalised = _normalise(raw_path, tree)
        executed = set(entry.get("executed_lines") or [])
        missing = set(entry.get("missing_lines") or [])
        executed_by_path[normalised] = executed
        # executed + missing = the lines coverage considers *statements*. Anything
        # else in the diff -- blank lines, comments, the closing brace of a
        # multi-line call -- can never be covered, and counting it in the
        # denominator would cap the metric below 1.0 for no real reason.
        executable_by_path[normalised] = executed | missing

    covered = 0
    coverable = 0
    for rel, lines in changed_lines.items():
        key = rel.replace("\\", "/")
        executed = executed_by_path.get(key, set())
        executable = executable_by_path.get(key)
        # If coverage did not report the file at all, fall back to the raw changed
        # lines rather than silently declaring the denominator zero.
        relevant = (lines & executable) if executable else lines
        coverable += len(relevant)
        covered += len(relevant & executed)

    result.ran = True
    result.total_changed_lines = coverable
    result.covered_changed_lines = covered
    totals = payload.get("totals") or {}
    result.line_rate = round(float(totals.get("percent_covered", 0.0)) / 100.0, 4)
    log.info(
        "changed-line coverage for %s: %d/%d executable changed line(s) (%.0f%%)",
        test_path,
        covered,
        coverable,
        100 * result.changed_line_rate,
    )
    return result


def _normalise(raw_path: str, tree: Path) -> str:
    path = Path(raw_path)
    if path.is_absolute():
        try:
            path = path.relative_to(tree)
        except ValueError:
            pass
    return str(path).replace("\\", "/")


def summarise(results: Sequence[CoverageResult]) -> float:
    ran = [r for r in results if r.ran and r.total_changed_lines]
    if not ran:
        return 0.0
    return round(sum(r.changed_line_rate for r in ran) / len(ran), 4)


def coverage_available(python: str | None = None) -> bool:
    interpreter = python or sys.executable
    proc = subprocess.run(
        [interpreter, "-m", "coverage", "--version"],
        capture_output=True,
        check=False,
        env={**os.environ, "COVERAGE_FILE": os.devnull},
    )
    return proc.returncode == 0
