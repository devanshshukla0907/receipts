"""Phases 5-6: execution, mutation, coverage, the graph, and the reports.

These are the tests that matter most. If the fault-revealing determination is
wrong, every number this project produces is wrong, so the verdict is checked
against tests whose outcome is known by construction: one that must fail before
the fix, one that cannot, and one that never runs at all.
"""

from __future__ import annotations

import pytest

from irtg.bench import aggregate, compare, render_benchmark_report, render_pr_comment
from irtg.db import get_store
from irtg.diff.parse import changed_line_map
from irtg.execution import InstanceSandbox, generate_mutants, score_test
from irtg.execution.pytest_runner import classify, failure_signature, parse_counts
from irtg.models import (
    Condition,
    ExecStatus,
    FaultRevealingVerdict,
    FlakinessSignals,
    GeneratedTest,
    ScoreBreakdown,
)
from irtg.pipeline import run_pipeline, score_test_report

pytestmark = pytest.mark.timeout(1200)

REVEALING = '''\
from toybox.chunking import chunk


def test_remainder_is_kept():
    assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
'''

PASSES_BOTH = '''\
from toybox.chunking import chunk


def test_exact_multiple():
    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
'''

BROKEN_IMPORT = '''\
from toybox.nonexistent import missing_thing


def test_cannot_import():
    assert missing_thing(1) == 1
'''


def _test(instance, code: str, name: str) -> GeneratedTest:
    return GeneratedTest(
        instance_id=instance.instance_id,
        condition=Condition.LLM_ONLY,
        code=code,
        test_name=name,
        target_path=f"tests/test_irtg_{name}.py",
        model="handwritten",
    )


class TestOutputParsing:
    def test_counts(self):
        counts = parse_counts("2 passed, 1 failed, 3 skipped in 0.12s")
        assert counts == {"passed": 2, "failed": 1, "skipped": 3}

    def test_collection_error_beats_everything(self):
        status = classify(1, "ERROR collecting tests/test_x.py", {"failed": 1})
        assert status is ExecStatus.COLLECTION_ERROR

    def test_no_tests_collected(self):
        assert classify(5, "no tests ran", {}) is ExecStatus.COLLECTION_ERROR

    def test_usage_error_is_not_a_failure(self):
        assert classify(4, "ERROR: unrecognized arguments", {}) is ExecStatus.ERROR

    def test_pass_and_fail(self):
        assert classify(0, "1 passed", {"passed": 1}) is ExecStatus.PASSED
        assert classify(1, "1 failed", {"failed": 1}) is ExecStatus.FAILED

    def test_skipped_proves_nothing(self):
        assert classify(0, "1 skipped", {"skipped": 1}) is ExecStatus.SKIPPED

    def test_failure_signature(self):
        text = "    def test_x():\n>       assert 1 == 2\nE       assert 1 == 2\n"
        assert failure_signature(text) == "assert 1 == 2"


class TestFaultRevealingVerdict:
    def test_definition(self):
        from irtg.models import ExecutionResult

        def verdict(pre: ExecStatus, post: ExecStatus) -> FaultRevealingVerdict:
            return FaultRevealingVerdict(
                pre=ExecutionResult(status=pre), post=ExecutionResult(status=post)
            )

        assert verdict(ExecStatus.FAILED, ExecStatus.PASSED).is_fault_revealing
        assert verdict(ExecStatus.ERROR, ExecStatus.PASSED).is_fault_revealing
        assert not verdict(ExecStatus.PASSED, ExecStatus.PASSED).is_fault_revealing
        assert not verdict(ExecStatus.FAILED, ExecStatus.FAILED).is_fault_revealing
        assert not verdict(ExecStatus.SKIPPED, ExecStatus.PASSED).is_fault_revealing


@pytest.mark.slow
class TestSandbox:
    def test_gold_test_is_fault_revealing(self, chunk_instance):
        """The harness self-check: the benchmark's own ground truth must reproduce."""
        with InstanceSandbox(chunk_instance) as sandbox:
            verdict = sandbox.gold_test_verdict()
        assert verdict.is_fault_revealing, verdict.reason

    def test_pre_and_post_trees_differ(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            pre = (trees.pre / "toybox/chunking.py").read_text(encoding="utf-8")
            post = (trees.post / "toybox/chunking.py").read_text(encoding="utf-8")
        # Match chunk()'s loop specifically: window() legitimately contains a
        # `len(seq) - size + 1` bound in both trees.
        buggy_loop = "for start in range(0, len(seq) - size + 1, size)"
        fixed_loop = "for start in range(0, len(seq), size)"
        assert buggy_loop in pre and fixed_loop not in pre
        assert fixed_loop in post and buggy_loop not in post

    def test_developers_test_is_absent_from_the_trees(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            assert not (trees.post / "tests/test_chunk_remainder.py").exists()
            assert not (trees.pre / "tests/test_chunk_remainder.py").exists()

    def test_verdicts_for_known_tests(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            revealing = sandbox.evaluate(_test(chunk_instance, REVEALING, "revealing"))
            both = sandbox.evaluate(_test(chunk_instance, PASSES_BOTH, "both"))
            broken = sandbox.evaluate(_test(chunk_instance, BROKEN_IMPORT, "broken"))

        assert revealing.is_fault_revealing
        assert revealing.pre.status is ExecStatus.FAILED
        assert revealing.post.status is ExecStatus.PASSED

        assert not both.is_fault_revealing
        assert both.pre.status is ExecStatus.PASSED
        assert "both trees" in both.reason

        assert not broken.is_fault_revealing
        assert broken.pre.status is ExecStatus.COLLECTION_ERROR

    def test_the_test_file_is_removed_after_each_run(self, chunk_instance):
        test = _test(chunk_instance, REVEALING, "cleanup")
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            sandbox.evaluate(test)
            assert not (trees.pre / test.target_path).exists()
            assert not (trees.post / test.target_path).exists()

    def test_reruns_report_determinism(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            signals = sandbox.rerun(_test(chunk_instance, REVEALING, "rerun"), times=2)
        assert signals.runs == 2
        assert signals.pass_rate == 1.0
        assert signals.is_deterministic

    def test_regression_suite_check(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            verdict = sandbox.evaluate(
                _test(chunk_instance, REVEALING, "regr"), check_regressions=True
            )
        assert verdict.regression_suite_ok is True


class TestMutation:
    def test_mutants_stay_inside_the_line_range(self):
        source = (
            "def a():\n    return 1 + 1\n\n\ndef b():\n    return 2 + 2\n"
        )
        mutants = generate_mutants(source, "m.py", line_range=(1, 2))
        assert mutants
        assert all(1 <= m.line <= 2 for m in mutants)

    def test_docstrings_are_never_mutated(self):
        source = 'def a():\n    """Doc."""\n    return 1 + 1\n'
        mutants = generate_mutants(source, "m.py")
        assert not any("Doc." in m.before for m in mutants)

    def test_operators_are_varied(self):
        source = (
            "def f(x):\n"
            "    if x <= 0 and x != 5:\n"
            "        return True\n"
            "    return x + 1\n"
        )
        operators = {m.operator.split(":")[0] for m in generate_mutants(source, "m.py")}
        assert {"comparison", "arithmetic", "logic"} <= operators

    def test_unparseable_source_is_skipped(self):
        assert generate_mutants("def (((", "bad.py") == []

    @pytest.mark.slow
    def test_scoring_kills_some_mutants(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            result = score_test(
                sandbox,
                _test(chunk_instance, REVEALING, "mut"),
                targets=[("toybox/chunking.py", (10, 21))],
                limit=8,
            )
        assert result.ran
        assert result.total > 0
        assert result.killed > 0
        assert 0.0 < result.score <= 1.0

    @pytest.mark.slow
    def test_invalid_tests_are_not_scored(self, chunk_instance):
        test = _test(chunk_instance, REVEALING, "invalid").model_copy(
            update={"syntax_ok": False}
        )
        with InstanceSandbox(chunk_instance) as sandbox:
            result = score_test(
                sandbox, test, targets=[("toybox/chunking.py", None)], limit=2
            )
        assert not result.ran
        assert "skipped" in result.note


@pytest.mark.slow
class TestCoverage:
    def test_changed_lines_are_covered_by_a_revealing_test(self, chunk_instance):
        from irtg.execution.coverage import measure_changed_line_coverage

        test = _test(chunk_instance, REVEALING, "cov")
        changed = changed_line_map(chunk_instance.patch).post
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            sandbox.write_test(trees.post, test)
            try:
                result = measure_changed_line_coverage(
                    trees.post, test.target_path, changed
                )
            finally:
                sandbox.remove_test(trees.post, test)
        assert result.ran
        assert result.total_changed_lines > 0
        assert result.changed_line_rate == 1.0


class TestScoring:
    def test_fault_revealing_dominates(self):
        """A weak-but-revealing test must outrank a strong-but-useless one."""
        from irtg.models import CoverageResult, ExecutionResult, MutationResult

        stable = FlakinessSignals(
            runs=1, statuses=[ExecStatus.PASSED], durations=[0.1]
        )
        revealing = score_test_report(
            FaultRevealingVerdict(
                pre=ExecutionResult(status=ExecStatus.FAILED),
                post=ExecutionResult(status=ExecStatus.PASSED),
            ),
            MutationResult(ran=True, total=10, killed=0, survived=10),
            CoverageResult(ran=True, covered_changed_lines=0, total_changed_lines=4),
            stable,
        )
        not_revealing = score_test_report(
            FaultRevealingVerdict(
                pre=ExecutionResult(status=ExecStatus.PASSED),
                post=ExecutionResult(status=ExecStatus.PASSED),
            ),
            MutationResult(ran=True, total=10, killed=10, survived=0),
            CoverageResult(ran=True, covered_changed_lines=4, total_changed_lines=4),
            stable,
        )
        assert revealing.total > not_revealing.total

    def test_weights_sum_to_one(self):
        assert abs(sum(ScoreBreakdown().weights.values()) - 1.0) < 1e-9

    def test_perfect_test_scores_one(self):
        score = ScoreBreakdown(
            fault_revealing=1.0, mutation=1.0, coverage=1.0, stability=1.0
        )
        assert score.total == 1.0


@pytest.mark.slow
class TestPipeline:
    @pytest.mark.parametrize("condition", list(Condition))
    def test_every_condition_produces_a_fault_revealing_test(
        self, chunk_instance, condition
    ):
        result = run_pipeline(
            chunk_instance,
            condition,
            run_id="pytest",
            run_mutation=False,
            run_coverage=False,
            run_flakiness=False,
        )
        assert not result.error, result.error
        assert result.tests
        assert result.any_fault_revealing
        assert result.best_score > 0

    def test_rag_conditions_retrieve_context(self, chunk_instance):
        result = run_pipeline(
            chunk_instance,
            Condition.RAG_CODE_HISTORY,
            run_id="pytest",
            run_mutation=False,
            run_coverage=False,
            run_flakiness=False,
        )
        assert result.retrieval is not None
        assert result.retrieval.n_retrieved > 0
        assert result.retrieval.history_chunks

    def test_llm_only_retrieves_nothing(self, chunk_instance):
        result = run_pipeline(
            chunk_instance,
            Condition.LLM_ONLY,
            run_id="pytest",
            run_mutation=False,
            run_coverage=False,
            run_flakiness=False,
        )
        assert result.retrieval is None

    def test_test_only_diffs_fail_cleanly(self, chunk_instance):
        """A documentation or test-only diff must be reported, not crash."""
        instance = chunk_instance.model_copy(
            update={
                "instance_id": "test-only",
                "patch": chunk_instance.test_patch,
                "test_patch": "",
            }
        )
        result = run_pipeline(instance, Condition.LLM_ONLY, run_id="pytest")
        assert result.error
        assert "no source files" in result.error
        assert result.tests == []

    def test_results_round_trip_through_sqlite(self, chunk_instance):
        result = run_pipeline(
            chunk_instance,
            Condition.LLM_ONLY,
            run_id="persist",
            run_mutation=False,
            run_coverage=False,
            run_flakiness=False,
        )
        store = get_store()
        store.upsert_instance(chunk_instance)
        store.save_result(result)
        assert store.is_done("persist", chunk_instance.instance_id, Condition.LLM_ONLY)
        loaded = store.load_results("persist", Condition.LLM_ONLY)
        assert loaded
        assert loaded[0].instance_id == result.instance_id
        assert len(loaded[0].tests) == len(result.tests)
        assert store.load_tests("persist")


class TestMetricsAndReports:
    def _results(self):  # noqa: ANN202
        from irtg.models import ExecutionResult, InstanceResult, TestReport

        def report(revealing: bool) -> TestReport:
            return TestReport(
                test=GeneratedTest(
                    instance_id="i", condition=Condition.RAG_CODE, code="x", test_name="t"
                ),
                verdict=FaultRevealingVerdict(
                    pre=ExecutionResult(
                        status=ExecStatus.FAILED if revealing else ExecStatus.PASSED
                    ),
                    post=ExecutionResult(status=ExecStatus.PASSED),
                ),
            )

        out = []
        for index in range(6):
            for condition in Condition:
                revealing = index % 2 == 0 or condition is Condition.RAG_CODE_HISTORY
                out.append(
                    InstanceResult(
                        run_id="r",
                        instance_id=f"inst-{index}",
                        condition=condition,
                        repo="a/b",
                        tests=[report(revealing)],
                    )
                )
        return out

    def test_aggregate_counts_instances(self):
        results = self._results()
        metrics = aggregate(Condition.RAG_CODE_HISTORY, results)
        assert metrics.n_instances == 6
        assert metrics.fault_revealing_rate == 1.0
        assert aggregate(Condition.LLM_ONLY, results).fault_revealing_rate == 0.5

    def test_paired_comparison_is_directional(self):
        comparison = compare(
            self._results(), Condition.LLM_ONLY, Condition.RAG_CODE_HISTORY,
            iterations=500,
        )
        assert comparison is not None
        assert comparison.n_paired == 6
        assert comparison.delta > 0
        assert comparison.variant_only == 3
        assert "vs" in comparison.describe()

    def test_report_renders(self):
        from irtg.models import BenchmarkReport

        results = self._results()
        report = BenchmarkReport(
            run_id="r",
            n_instances=6,
            conditions=[aggregate(c, results) for c in Condition],
        )
        markdown = render_benchmark_report(report, results)
        assert "# IRTG benchmark report" in markdown
        assert "Fault-revealing rate" in markdown
        assert "LLM + RAG (code + history)" in markdown

    def test_pr_comment_renders_and_is_updatable(self):
        from irtg.bench.report import comment_marker

        comment = render_pr_comment(self._results()[0], repo="a/b", pr_number=7)
        assert comment_marker() in comment
        assert "fault-revealing" in comment

    def test_pr_comment_handles_no_tests(self):
        from irtg.models import InstanceResult

        comment = render_pr_comment(
            InstanceResult(
                run_id="r", instance_id="i", condition=Condition.LLM_ONLY,
                error="nothing generated",
            )
        )
        assert "No tests to propose" in comment


class TestCoverageDenominator:
    """Only Python lines belong in the changed-line coverage denominator.

    A bug fix that also edits CHANGES.md would otherwise cap the metric below 1.0
    for reasons that have nothing to do with the generated test.
    """

    def test_non_python_files_are_excluded(self, tmp_path):
        from irtg.execution.coverage import measure_changed_line_coverage

        (tmp_path / "CHANGES.md").write_text("# changelog\n", encoding="utf-8")
        result = measure_changed_line_coverage(
            tmp_path, "tests/nothing.py", {"CHANGES.md": {1, 2, 3}}
        )
        assert result.total_changed_lines == 0
        assert result.changed_line_rate == 0.0

    def test_missing_files_are_excluded(self, tmp_path):
        from irtg.execution.coverage import measure_changed_line_coverage

        result = measure_changed_line_coverage(
            tmp_path, "tests/nothing.py", {"src/gone.py": {1, 2}}
        )
        assert result.total_changed_lines == 0


class TestRepairPolicy:
    """Repair is driven by the *post*-change tree, and only by it.

    The fixed tree defines correct behaviour, so a test failing there is wrong and
    may be repaired. A test failing only on the buggy tree is succeeding, and
    repairing it would fit the test to the bug and make the metric circular.
    """

    def _verdict(self, pre: ExecStatus, post: ExecStatus) -> FaultRevealingVerdict:
        from irtg.models import ExecutionResult

        return FaultRevealingVerdict(
            pre=ExecutionResult(status=pre), post=ExecutionResult(status=post)
        )

    def test_fault_revealing_tests_are_never_repaired(self):
        verdict = self._verdict(ExecStatus.FAILED, ExecStatus.PASSED)
        assert verdict.passes_post          # loop guard in node_execute breaks here
        assert verdict.is_fault_revealing

    @pytest.mark.parametrize(
        ("pre", "post"),
        [
            (ExecStatus.FAILED, ExecStatus.FAILED),            # broken test
            (ExecStatus.PASSED, ExecStatus.FAILED),            # asserts old behaviour
            (ExecStatus.ERROR, ExecStatus.ERROR),              # bad import
            (ExecStatus.COLLECTION_ERROR, ExecStatus.COLLECTION_ERROR),
        ],
    )
    def test_post_failures_are_eligible_for_repair(self, pre, post):
        assert not self._verdict(pre, post).passes_post

    def test_a_test_passing_on_both_is_not_repaired(self):
        """It is not broken, it just does not exercise the fault."""
        verdict = self._verdict(ExecStatus.PASSED, ExecStatus.PASSED)
        assert verdict.passes_post
        assert not verdict.is_fault_revealing


@pytest.mark.slow
class TestChangedLineDenominator:
    """Only *executable* changed lines belong in the denominator.

    A diff's changed lines include blank lines and comments. Coverage cannot
    report those, so counting them caps the metric below 1.0 for reasons that have
    nothing to do with the test. This was a real bug: a click instance reported 0/9
    when the honest answer was 6/6.
    """

    def test_blank_lines_are_not_counted(self, chunk_instance):
        from irtg.execution.coverage import measure_changed_line_coverage

        test = _test(chunk_instance, REVEALING, "denom")
        # Claim a blank line and a real one as changed.
        source = "toybox/chunking.py"
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            lines = (trees.post / source).read_text(encoding="utf-8").splitlines()
            blank = next(
                i + 1 for i, text in enumerate(lines) if not text.strip()
            )
            real = next(
                i + 1 for i, text in enumerate(lines) if "for start in range" in text
            )
            sandbox.write_test(trees.post, test)
            try:
                result = measure_changed_line_coverage(
                    trees.post, test.target_path, {source: {blank, real}}
                )
            finally:
                sandbox.remove_test(trees.post, test)

        assert result.ran
        # The blank line is dropped, so the denominator is 1, not 2.
        assert result.total_changed_lines == 1
        assert result.covered_changed_lines == 1
        assert result.changed_line_rate == 1.0


@pytest.mark.slow
class TestTreeIntegrity:
    """The sandbox must verify its own preconditions before trusting a verdict.

    A worktree that exists but is missing the source under test makes every test
    fail to import, which is indistinguishable from a failing test unless we look.
    That produced silently wrong measurements, so a broken tree is now an ERROR and
    the sandbox repairs itself once before giving up.
    """

    def test_healthy_tree_verifies(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            assert sandbox.verify_tree(trees.pre) == ""
            assert sandbox.verify_tree(trees.post) == ""

    def test_missing_changed_file_is_detected(self, chunk_instance):
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            victim = trees.pre / "toybox" / "chunking.py"
            victim.unlink()
            reason = sandbox.verify_tree(trees.pre)
        assert reason
        assert "missing" in reason

    def test_sandbox_repairs_itself(self, chunk_instance):
        """A deleted source file is restored by re-creating the worktree."""
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            (trees.pre / "toybox" / "chunking.py").unlink()
            assert sandbox.ensure_tree(trees.pre) == ""
            assert (trees.pre / "toybox" / "chunking.py").exists()
            assert any("recovered" in n for n in sandbox.notes)

    def test_unusable_tree_yields_error_not_failure(self, chunk_instance, monkeypatch):
        """If repair is impossible the result is ERROR -- never FAILED."""
        test = _test(chunk_instance, REVEALING, "broken_tree")
        with InstanceSandbox(chunk_instance) as sandbox:
            trees = sandbox.prepare()
            monkeypatch.setattr(sandbox, "verify_tree", lambda tree: "simulated damage")
            monkeypatch.setattr(sandbox, "_repair_tree", lambda tree: False)
            result = sandbox.run_test(trees.pre, test)
        assert result.status is ExecStatus.ERROR
        assert not result.status.is_pass
        assert "sandbox not usable" in result.failure_signature
