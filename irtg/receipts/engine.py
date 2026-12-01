"""Orchestration: subject -> checks -> verdict -> report.

Static checks run first because they are cheap and need no worktree. Execution
checks run only when there is Python code or tests to execute. All checks always
run (no short-circuit on the first failure), because a maintainer deciding what
to do with a PR wants the whole picture, not just the first problem.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from irtg.log import get_logger
from irtg.receipts.checks import (
    behaviour,
    dataflow,
    gate,
    imports,
    regression,
    security_scan,
    supplychain,
    weakening,
)
from irtg.receipts.claims import parse_claims
from irtg.receipts.models import CheckResult, CheckStatus, ReceiptsReport
from irtg.receipts.runner import RunConfig, Workspace
from irtg.receipts.security import secrets
from irtg.receipts.subject import Subject, load_subject
from irtg.receipts.verdict import decide

log = get_logger(__name__)


@dataclass(slots=True)
class Options:
    run: RunConfig = field(default_factory=RunConfig)
    title: str = ""
    body: str = ""
    static_only: bool = False
    max_regression_files: int = 10
    regression_budget_seconds: int = 300
    #: Called as progress(step, message) before each stage. It may raise to
    #: cancel the run; the workspace is still cleaned up.
    progress: Callable[[str, str], None] | None = None

    def report(self, step: str, message: str) -> None:
        if self.progress is not None:
            self.progress(step, message)


def _crashed(check_id: str, name: str, exc: Exception) -> CheckResult:
    """A bug or environment failure inside a check must not crash the report."""
    log.exception("check %s crashed", check_id)
    return CheckResult(
        check_id=check_id,
        name=name,
        status=CheckStatus.ERROR,
        summary=f"Check crashed: {type(exc).__name__}: {exc}"[:400],
    )


def _redact_findings(checks: list[CheckResult]) -> None:
    """Mask secrets in the static checks' findings: every renderer (HTML, SARIF, Markdown,
    PR comment, web UI) and the AI jury read the report, never the raw lines."""
    for c in checks:
        if c.check_id in ("C6", "C7", "C8"):
            for f in c.findings:
                f.message, f.detail = secrets.redact(f.message), secrets.redact(f.detail)


def run_receipts(subject: Subject, options: Options | None = None) -> ReceiptsReport:
    options = options or Options()
    started = time.perf_counter()
    checks: list[CheckResult] = []

    options.report("static", "Checking weakening (C3), imports (C4), security (C6), supply chain (C7) "
                             "and code analysis with data-flow tracking (C8)")
    for mod in (weakening, imports, security_scan, supplychain, dataflow):
        try:
            checks.append(mod.run(subject))
        except Exception as exc:  # noqa: BLE001
            checks.append(_crashed(mod.CHECK_ID, mod.NAME, exc))

    needs_execution = bool(subject.source_files or subject.test_files)
    if needs_execution and not options.static_only:
        with Workspace(subject, options.run) as ws:
            options.report(
                "gate", f"C1: running {len(subject.pr_test_ids)} PR test(s) with and without the fix"
            )
            try:
                checks.append(gate.run(subject, ws))
            except Exception as exc:  # noqa: BLE001
                checks.append(_crashed(gate.CHECK_ID, gate.NAME, exc))
            options.report("regression", "C2: comparing related existing tests, base vs PR")
            try:
                checks.append(
                    regression.run(
                        subject,
                        ws,
                        max_files=options.max_regression_files,
                        budget_seconds=options.regression_budget_seconds,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                checks.append(_crashed(regression.CHECK_ID, regression.NAME, exc))
            options.report("behaviour", "C9: reviewing what the PR's tests tried to do")
            try:
                checks.append(behaviour.run(subject, ws))
            except Exception as exc:  # noqa: BLE001
                # SKIPPED, not ERROR: C9 is evidence only and must never make a verdict Inconclusive.
                log.exception("check %s crashed", behaviour.CHECK_ID)
                checks.append(CheckResult(
                    check_id=behaviour.CHECK_ID, name=behaviour.NAME, status=CheckStatus.SKIPPED,
                    summary=f"C9 could not read the probe logs: {type(exc).__name__}",
                ))

    options.report("verdict", "Applying verdict rules")
    checks.sort(key=lambda c: c.check_id)
    _redact_findings(checks)
    rule = decide(subject, checks)
    return ReceiptsReport(
        verdict=rule.verdict,
        rule=rule,
        subject=subject.summary(),
        claims=parse_claims(options.title, options.body, subject.commit_messages),
        checks=checks,
        duration_seconds=round(time.perf_counter() - started, 3),
        backend=options.run.backend,
    )


def check_refs(
    repo: str, base: str, head: str = "HEAD", options: Options | None = None
) -> ReceiptsReport:
    """Convenience entry point used by the CLI and the API."""
    return run_receipts(load_subject(repo, base, head), options)
