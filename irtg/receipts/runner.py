"""Working trees and test execution for Receipts.

Reuses the IRTG execution layer (`run_pytest` / `run_pytest_docker`) so both
products share one hardened code path for "run pytest and never misread the
result". What Receipts adds is per-test outcomes via JUnit XML and the three
trees it needs:

* ``head``     -- the PR as submitted
* ``reverted`` -- head with every non-test change undone (C1)
* ``base``     -- the merge-base (C2)

The reverted tree is built by restoring files from the merge-base rather than
by applying the diff in reverse. Restoring is exact by construction; a reverse
patch can fail or apply fuzzily when hunks overlap.
"""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from irtg.config import get_settings
from irtg.execution.pytest_runner import base_env, run_pytest, run_pytest_docker
from irtg.log import get_logger
from irtg.models import ExecStatus, ExecutionResult
from irtg.receipts.junit import JUnitCase, outcomes_for, parse_junit
from irtg.receipts.models import TestOutcome
from irtg.receipts.probe import ALLOW_ENV, LOG_ENV, PLUGIN, PROBE_DIR
from irtg.receipts.subject import Subject
from irtg.vcs import add_worktree, git, remove_worktree

log = get_logger(__name__)

#: Directory inside each tree for JUnit reports. Relative, so it resolves to the
#: same place on the host and inside a container that mounts the tree.
REPORT_DIR = ".receipts"


@dataclass(slots=True)
class RunConfig:
    backend: str = "subprocess"          # subprocess | docker
    timeout: int = 300
    python: str | None = None            # interpreter for the subprocess backend
    keep: bool = False                   # keep worktrees for debugging
    sandbox_env: str | None = None       # Docker volume with dependencies (backend "sandbox")
    probe: bool = True                   # record network/write/process events for C9


@dataclass(slots=True)
class TestRun:
    """One pytest invocation on one tree."""

    __test__ = False

    label: str
    result: ExecutionResult
    cases: list[JUnitCase] | None        # None: pytest never produced a report

    @property
    def infra_error(self) -> str:
        """Non-empty when nothing trustworthy ran.

        No JUnit report means pytest did not get as far as writing one: the
        interpreter was missing, docker was down, the run timed out or the
        command line was rejected. None of those say anything about the PR.
        """
        if self.result.status is ExecStatus.TIMEOUT:
            return f"{self.label}: {self.result.failure_signature or 'timeout'}"
        if self.cases is None:
            why = self.result.failure_signature or self.result.stderr_tail[-300:].strip()
            return f"{self.label}: pytest produced no report ({why or 'unknown error'})"
        return ""

    def outcomes(self, node_ids: list[str]) -> list[TestOutcome]:
        return outcomes_for(node_ids, self.cases or [])


@dataclass(slots=True)
class Workspace:
    """Owns the temporary worktrees for one Receipts run."""

    subject: Subject
    config: RunConfig = field(default_factory=RunConfig)
    root: Path = field(init=False)
    _trees: dict[str, Path] = field(default_factory=dict, init=False)
    #: One record per test run for C9: (tree label, report tag, probe log; None = not instrumented).
    probe_logs: list[tuple[str, str, Path | None]] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        # Under IRTG_WORKTREE_DIR (a real path), not the process temp dir: with a private /tmp
        # (systemd PrivateTmp) the Docker daemon cannot see worktrees that are bind-mounted into sandboxes.
        self.root = Path(get_settings().worktree_dir) / "receipts-worktrees" / uuid.uuid4().hex[:12]

    # ------------------------------------------------------------- trees
    def tree(self, label: str) -> Path:
        if label not in self._trees:
            builder = {"head": self._head, "reverted": self._reverted, "base": self._base}
            self._trees[label] = builder[label]()
        return self._trees[label]

    def _head(self) -> Path:
        return add_worktree(self.subject.repo, self.subject.head_sha, self.root / "head")

    def _base(self) -> Path:
        return add_worktree(self.subject.repo, self.subject.merge_base, self.root / "base")

    def _reverted(self) -> Path:
        dest = add_worktree(self.subject.repo, self.subject.head_sha, self.root / "reverted")
        restore = [f.path for f in self.subject.non_test_files if f.status != "A"]
        added = [f.path for f in self.subject.non_test_files if f.status == "A"]
        if restore:
            git(["checkout", self.subject.merge_base, "--", *restore], dest)
        for rel in added:
            (dest / rel).unlink(missing_ok=True)
        return dest

    def cleanup(self) -> None:
        if self.config.keep:
            log.info("keeping worktrees under %s", self.root)
            return
        for path in self._trees.values():
            remove_worktree(self.subject.repo, path)
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    # ------------------------------------------------------------- runs
    def run(
        self, label: str, targets: list[str], tag: str, *, timeout: int | None = None
    ) -> TestRun:
        """Run pytest on `targets` in tree `label`; `tag` names the report file."""
        timeout = max(1, int(timeout or self.config.timeout))
        tree = self.tree(label)
        report_rel = f"{REPORT_DIR}/{tag}.xml"
        report = tree / report_rel
        report.parent.mkdir(parents=True, exist_ok=True)
        report.unlink(missing_ok=True)
        # --rootdir pins node ids to repo-relative paths; without it pytest picks
        # the common ancestor of the targets when the repo has no ini file.
        extra = ["--rootdir=.", f"--junitxml={report_rel}", "-o", "junit_family=xunit2"]
        probe_log: Path | None = None
        if self.config.probe and self.config.backend != "docker":
            probe_log = tree / REPORT_DIR / f"{tag}.probe.jsonl"
            probe_log.unlink(missing_ok=True)
        if self.config.backend == "sandbox":
            from irtg.receipts.sandbox import run_pytest_sandbox

            result = run_pytest_sandbox(tree, targets, env_volume=self.config.sandbox_env,
                                        timeout=timeout, report_rel=report_rel, extra_args=extra,
                                        probe_log=probe_log)
        elif self.config.backend == "docker":
            settings = get_settings()
            result = run_pytest_docker(
                tree,
                targets,
                timeout=timeout,
                extra_args=extra,
                image=settings.sandbox_image,
            )
        else:
            env_extra = None
            if probe_log is not None:
                extra += ["-p", PLUGIN]
                env_extra = {
                    "PYTHONPATH": base_env(tree)["PYTHONPATH"] + os.pathsep + str(PROBE_DIR),
                    LOG_ENV: str(probe_log),
                    ALLOW_ENV: os.pathsep.join([str(tree), str(self.root)]),
                }
            result = run_pytest(
                tree,
                targets,
                timeout=timeout,
                python=self.config.python,
                extra_args=extra,
                env_extra=env_extra,
            )
        if self.config.probe:
            self.probe_logs.append((label, tag, probe_log))
        run = TestRun(label=label, result=result, cases=parse_junit(report))
        log.info(
            "%s run on %s: %s (%d cases, %.1fs)",
            tag,
            label,
            result.status.value,
            len(run.cases or []),
            result.duration_seconds,
        )
        return run
