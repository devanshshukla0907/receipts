"""Two trees, one verdict.

`InstanceSandbox` materialises the same commit twice:

* **pre**  -- `base_commit`, the buggy code,
* **post** -- `base_commit` + the gold fix patch applied.

A generated test is written into both and run in both. The test is
fault-revealing if and only if it fails in `pre` and passes in `post`. That is
the definition, and it is decided here by execution, not by a model.

Details that are load-bearing:

* The trees are `git worktree` checkouts sharing one object store, so two
  checkouts cost roughly one, and teardown is a single git command.
* The gold *test* patch is never applied. The developer's own regression test
  must not be present, or the generated test could pass for the wrong reason
  (or collide with it).
* The test file is deleted from the tree after every run, so nothing a candidate
  wrote can influence the next candidate.
* Both runs use identical commands, identical environments and a fixed
  `PYTHONHASHSEED`. If the two runs differ in anything except the source under
  test, the verdict is measuring the wrong thing.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from irtg.config import Settings, get_settings
from irtg.data.swebench import install_command
from irtg.diff.parse import changed_line_map
from irtg.execution.node_ids import build_run_plan
from irtg.execution.pytest_runner import run_pytest, run_pytest_docker
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    ExecStatus,
    ExecutionResult,
    FaultRevealingVerdict,
    FlakinessSignals,
    GeneratedTest,
)
from irtg.vcs import (
    GitError,
    add_worktree,
    apply_patch,
    ensure_checkout,
    remove_worktree,
)

log = get_logger(__name__)


class SandboxError(RuntimeError):
    pass


@dataclass(slots=True)
class TreePair:
    pre: Path
    post: Path


class InstanceSandbox:
    """Prepared pre/post trees for one benchmark instance."""

    def __init__(
        self,
        instance: BenchInstance,
        *,
        settings: Settings | None = None,
        install: bool = False,
        isolated_env: bool = False,
        keep: bool = False,
    ) -> None:
        self.instance = instance
        self.settings = settings or get_settings()
        self.install = install or isolated_env
        #: Install into a per-tree virtualenv instead of the running interpreter.
        #: Required for real SWE-bench repositories on a host: an editable install
        #: points at one tree, so pre and post need separate environments, and
        #: installing either into the interpreter running IRTG would corrupt it.
        self.isolated_env = isolated_env
        self.keep = keep
        self.repo_path: Path | None = None
        self.trees: TreePair | None = None
        self.notes: list[str] = []
        self._interpreters: dict[Path, str] = {}
        self._prepared = False

    # ------------------------------------------------------------------ lifecycle
    def __enter__(self) -> InstanceSandbox:
        self.prepare()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()

    @property
    def workdir(self) -> Path:
        slug = self.instance.instance_id.replace("/", "__")
        return self.settings.worktree_dir / slug

    def prepare(self) -> TreePair:
        """Create both trees and apply the gold fix to `post`."""
        if self._prepared and self.trees:
            return self.trees

        instance = self.instance
        self.repo_path = ensure_checkout(
            instance.repo,
            instance.base_commit,
            local_path=instance.local_path,
            url=instance.clone_url,
        )

        pre = add_worktree(self.repo_path, instance.base_commit, self.workdir / "pre")
        post = add_worktree(self.repo_path, instance.base_commit, self.workdir / "post")

        ok, message = apply_patch(post, instance.patch)
        if not ok:
            remove_worktree(self.repo_path, pre)
            remove_worktree(self.repo_path, post)
            raise SandboxError(
                f"gold patch does not apply to {instance.instance_id}: {message[:300]}"
            )
        if message not in ("exact", "empty patch"):
            self.notes.append(f"gold patch needed a tolerant apply strategy: {message}")

        # Sanity check: the fix must actually change the pre tree. A silently
        # no-op patch would make every test "pass on both trees" and look like a
        # generation failure rather than the setup failure it is.
        changed = list(changed_line_map(instance.patch).post)
        if changed and not _trees_differ(pre, post, changed):
            self.notes.append("warning: pre and post trees are identical after patching")
            log.warning("pre/post trees identical for %s", instance.instance_id)

        if self.install:
            self._install(pre)
            self._install(post)

        self.trees = TreePair(pre=pre, post=post)
        self._prepared = True
        log.info(
            "sandbox ready for %s (pre=%s, post=%s)",
            instance.instance_id, pre.name, post.name,
        )
        return self.trees

    def _interpreter_for(self, tree: Path) -> str:
        """Which python runs tests in `tree`."""
        return self._interpreters.get(tree, sys.executable)

    def _create_venv(self, tree: Path) -> str | None:
        """A clean virtualenv for one tree.

        Deliberately *not* `--system-site-packages`: inheriting the host's packages
        is how you end up resolving a dependency to an incompatible version that
        the instance never shipped with, and then reporting the resulting
        ImportError as a property of the generated test.
        """
        venv_dir = self.workdir / f"{tree.name}-venv"
        proc = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            capture_output=True, timeout=900, check=False,
        )
        if proc.returncode != 0:
            self.notes.append(
                f"could not create a virtualenv for {tree.name}: "
                + proc.stderr.decode("utf-8", "replace")[-200:]
            )
            return None
        candidates = [
            venv_dir / "Scripts" / "python.exe",     # Windows
            venv_dir / "bin" / "python",             # POSIX
        ]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        self.notes.append(f"virtualenv for {tree.name} has no interpreter")
        return None

    def _install(self, tree: Path) -> None:
        command = self.instance.install_command
        if command is None:
            command = install_command(self.instance.repo)
        if not command.strip():
            return

        python = sys.executable
        if self.isolated_env:
            created = self._create_venv(tree)
            if created is None:
                return
            python = created
            self._interpreters[tree] = created
            self._run_install_step(
                [python, "-m", "pip", "install", "--quiet", "--upgrade",
                 "pip", "setuptools", "wheel", "pytest"],
                tree,
                label="bootstrap",
            )

        log.info("installing %s in %s%s", self.instance.repo, tree.name,
                 " (isolated venv)" if self.isolated_env else "")
        self._run_install_step(_install_argv(command, python), tree, label="project")

    def _run_install_step(
        self, argv: Sequence[str], tree: Path, *, label: str
    ) -> bool:
        """Run one install command as argv, never through a shell.

        `shell=True` is avoided on purpose: on Windows, cmd.exe mangles a command
        whose first token is a quoted absolute path, which silently turned every
        isolated install into "the system cannot find the path specified".
        """
        if not argv:
            return True
        proc = subprocess.run(
            list(argv), cwd=str(tree), capture_output=True, timeout=2400, check=False
        )
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", "replace").strip()[-600:]
            self.notes.append(f"{label} install failed in {tree.name}: {tail[:300]}")
            log.warning("%s install failed in %s: %s", label, tree.name, tail[-200:])
            return False
        return True

    def cleanup(self) -> None:
        if self.keep or not self.trees or not self.repo_path:
            return
        remove_worktree(self.repo_path, self.trees.pre)
        remove_worktree(self.repo_path, self.trees.post)
        if self.workdir.exists():
            shutil.rmtree(self.workdir, ignore_errors=True)
        self._prepared = False
        log.debug("cleaned up sandbox for %s", self.instance.instance_id)

    # ------------------------------------------------------------------- running
    def _run(
        self, tree: Path, targets: Sequence[str], *, timeout: int | None = None,
        extra_args: Sequence[str] = (),
    ) -> ExecutionResult:
        if self.settings.sandbox_backend == "docker":
            image, python_bin, workdir = self._docker_target()
            return run_pytest_docker(
                tree,
                targets,
                image=image,
                timeout=timeout,
                extra_args=extra_args,
                python_bin=python_bin,
                workdir=workdir,
            )
        return run_pytest(
            tree,
            targets,
            timeout=timeout,
            python=self._interpreter_for(tree),
            extra_args=extra_args,
        )

    def _docker_target(self) -> tuple[str, str, str]:
        """(image, interpreter, workdir) for the docker backend.

        SWE-bench instances get their own pre-built image, whose conda environment
        already holds the dependency versions that instance shipped with. Anything
        else gets the generic image.
        """
        settings = self.settings
        is_swebench = self.instance.source.startswith("swebench")
        if settings.sandbox_use_instance_image and is_swebench:
            return (
                settings.sandbox_image_template.format(
                    instance_id=self.instance.instance_id
                ),
                settings.sandbox_instance_python,
                settings.sandbox_instance_workdir,
            )
        return (
            settings.sandbox_image,
            settings.sandbox_container_python,
            settings.sandbox_container_workdir,
        )

    def write_test(self, tree: Path, test: GeneratedTest) -> Path:
        target = tree / test.target_path
        target.parent.mkdir(parents=True, exist_ok=True)
        # newline="" so the file is byte-identical in both trees on every platform.
        target.write_text(test.code, encoding="utf-8", newline="")
        return target

    def remove_test(self, tree: Path, test: GeneratedTest) -> None:
        target = tree / test.target_path
        target.unlink(missing_ok=True)
        cache = target.parent / "__pycache__"
        if cache.exists():
            shutil.rmtree(cache, ignore_errors=True)

    # ------------------------------------------------------------ tree integrity
    def _expected_paths(self) -> list[str]:
        """Files that must exist in a healthy tree: the ones the diff touches."""
        return [
            path
            for path in changed_line_map(self.instance.patch).post
            if path.endswith(".py")
        ]

    def verify_tree(self, tree: Path) -> str:
        """Return "" if the tree looks intact, else a reason.

        Checked before every run. A worktree that exists but is missing its source
        (an interrupted checkout, a sync client mid-operation, a stray cleanup) makes
        every test fail to import -- which is indistinguishable from a failing test
        unless we look. Verifying the precondition converts a silently wrong
        measurement into a loud error.
        """
        if not tree.is_dir():
            return f"tree {tree} does not exist"
        expected = self._expected_paths()
        missing = [p for p in expected if not (tree / p).exists()]
        if missing:
            return f"tree {tree.name} is missing {len(missing)} changed file(s): {missing[:3]}"
        if expected:
            return ""
        # No Python changes recorded: fall back to "the tree is not empty".
        try:
            next(tree.iterdir())
        except (StopIteration, OSError):
            return f"tree {tree.name} is empty"
        return ""

    def _repair_tree(self, tree: Path) -> bool:
        """Re-create one worktree in place. Returns True if it verifies afterwards."""
        if self.repo_path is None or self.trees is None:
            return False
        is_post = tree == self.trees.post
        log.warning("re-creating worktree %s", tree)
        remove_worktree(self.repo_path, tree)
        try:
            add_worktree(self.repo_path, self.instance.base_commit, tree)
        except GitError as exc:
            self.notes.append(f"could not re-create {tree.name}: {exc}")
            return False
        if is_post:
            ok, message = apply_patch(tree, self.instance.patch)
            if not ok:
                self.notes.append(f"re-apply of the gold patch failed: {message[:200]}")
                return False
        reason = self.verify_tree(tree)
        if reason:
            self.notes.append(f"worktree still broken after re-creation: {reason}")
            return False
        return True

    def ensure_tree(self, tree: Path) -> str:
        """Verify, repair once, verify again. Returns "" when usable."""
        reason = self.verify_tree(tree)
        if not reason:
            return ""
        self.notes.append(f"tree check failed: {reason}")
        log.error("tree check failed: %s", reason)
        if self._repair_tree(tree):
            self.notes.append(f"recovered {tree.name} by re-creating it")
            return ""
        return reason

    def run_test(
        self, tree: Path, test: GeneratedTest, *, timeout: int | None = None
    ) -> ExecutionResult:
        """Write, run and remove one generated test in one tree."""
        broken = self.ensure_tree(tree)
        if broken:
            return ExecutionResult(
                status=ExecStatus.ERROR,
                failure_signature=f"sandbox not usable: {broken}",
                backend=self.settings.sandbox_backend,
            )
        self.write_test(tree, test)
        try:
            return self._run(tree, [test.target_path], timeout=timeout)
        finally:
            self.remove_test(tree, test)

    def run_node_ids(
        self, tree: Path, node_ids: Sequence[str], *, timeout: int | None = None
    ) -> ExecutionResult:
        """Run existing benchmark tests by id (gold baseline, PASS_TO_PASS).

        The ids are translated first: SWE-bench writes them in three different
        formats and only one of them is a pytest node id. See
        `irtg.execution.node_ids`.
        """
        if not node_ids:
            return ExecutionResult(status=ExecStatus.NOT_RUN)

        plan = build_run_plan(tree, node_ids, test_patch=self.instance.test_patch)
        if not plan.runnable:
            self.notes.append(
                f"could not resolve any of {len(node_ids)} benchmark test id(s) "
                f"(styles: {', '.join(sorted(str(s) for s in plan.styles))})"
            )
            return ExecutionResult(
                status=ExecStatus.NOT_RUN,
                failure_signature="benchmark test ids could not be resolved",
            )
        if plan.unresolved:
            self.notes.append(
                f"{len(plan.unresolved)} benchmark test id(s) unresolved, "
                f"e.g. {plan.unresolved[0]!r}"
            )
        return self._run(tree, plan.targets, timeout=timeout, extra_args=plan.extra_args)

    # ------------------------------------------------------------------- verdicts
    def evaluate(
        self, test: GeneratedTest, *, check_regressions: bool = False,
        regression_limit: int = 20,
    ) -> FaultRevealingVerdict:
        """The central measurement: run in pre, run in post, compare."""
        trees = self.prepare()
        pre_result = self.run_test(trees.pre, test)
        post_result = self.run_test(trees.post, test)

        verdict = FaultRevealingVerdict(pre=pre_result, post=post_result)

        if check_regressions and self.instance.pass_to_pass:
            suite = self.run_node_ids(
                trees.post,
                self.instance.pass_to_pass[:regression_limit],
                timeout=self.settings.test_timeout_seconds * 3,
            )
            verdict.regression_suite_ok = suite.status.is_pass

        log.info(
            "verdict for %s: pre=%s post=%s -> %s (%s)",
            test.test_name or test.test_id[:8],
            pre_result.status,
            post_result.status,
            "FAULT-REVEALING" if verdict.is_fault_revealing else "not fault-revealing",
            verdict.reason,
        )
        return verdict

    def rerun(
        self, test: GeneratedTest, *, tree: Path | None = None, times: int | None = None
    ) -> FlakinessSignals:
        """Repeat-run the test on the fixed tree to collect flakiness evidence.

        On `post`, not `pre`: a test is shipped against fixed code, so that is the
        tree whose stability matters. Each run is a fresh process.
        """
        trees = self.prepare()
        target_tree = tree or trees.post
        times = times or self.settings.flakiness_reruns

        statuses: list[ExecStatus] = []
        durations: list[float] = []
        signatures: list[str] = []

        self.write_test(target_tree, test)
        try:
            for _ in range(times):
                result = self._run(target_tree, [test.target_path])
                statuses.append(result.status)
                durations.append(result.duration_seconds)
                if result.failure_signature:
                    signatures.append(result.failure_signature)
        finally:
            self.remove_test(target_tree, test)

        signals = FlakinessSignals(
            runs=len(statuses),
            statuses=statuses,
            durations=[round(d, 4) for d in durations],
            distinct_failure_signatures=sorted(set(signatures)),
        )
        log.info(
            "reran %s %dx: pass_rate=%.2f spread=%.1fx deterministic=%s",
            test.test_name or test.test_id[:8],
            signals.runs,
            signals.pass_rate,
            signals.duration_spread,
            signals.is_deterministic,
        )
        return signals

    # ------------------------------------------------------------- gold baselines
    def gold_test_verdict(self) -> FaultRevealingVerdict:
        """Run the developer's own regression test through the same harness.

        This is the human baseline the generated tests are compared against, and a
        self-check on the harness: if the gold `test_patch` is not fault-revealing
        here, the environment is wrong and the instance's numbers are meaningless.
        """
        trees = self.prepare()
        instance = self.instance
        if not instance.test_patch.strip() or not instance.fail_to_pass:
            return FaultRevealingVerdict()

        pre_ok, pre_msg = apply_patch(trees.pre, instance.test_patch)
        post_ok, post_msg = apply_patch(trees.post, instance.test_patch)
        if not (pre_ok and post_ok):
            log.warning(
                "gold test patch did not apply (pre=%s, post=%s)", pre_msg[:120], post_msg[:120]
            )
            return FaultRevealingVerdict()

        try:
            pre_result = self.run_node_ids(trees.pre, instance.fail_to_pass)
            post_result = self.run_node_ids(trees.post, instance.fail_to_pass)
        finally:
            apply_patch(trees.pre, instance.test_patch, reverse=True)
            apply_patch(trees.post, instance.test_patch, reverse=True)

        verdict = FaultRevealingVerdict(pre=pre_result, post=post_result)
        log.info(
            "gold baseline for %s: pre=%s post=%s -> %s",
            instance.instance_id, pre_result.status, post_result.status,
            "fault-revealing" if verdict.is_fault_revealing else "NOT fault-revealing",
        )
        return verdict


def _install_argv(command: str, python: str) -> list[str]:
    """Turn a repo install command into argv, pointed at `python`.

    The per-repo commands in `SWEBENCH_ENV_HINTS` all start with `python -m pip`,
    so the interpreter is substituted rather than interpolated into a shell string.
    """
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        parts = command.split()
    if not parts:
        return []
    if parts[0] in ("python", "python3", "py"):
        parts[0] = python
    elif parts[0] == "pip":
        parts = [python, "-m", *parts]
    return parts


def _trees_differ(pre: Path, post: Path, paths: Sequence[str]) -> bool:
    """Compare only the files the patch claims to change."""
    for rel in paths:
        a, b = pre / rel, post / rel
        if a.exists() != b.exists():
            return True
        if not a.exists():
            continue
        if a.read_bytes() != b.read_bytes():
            return True
    return False
