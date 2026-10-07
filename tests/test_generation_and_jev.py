"""Phases 2-4: generation, extraction/validation, and the Jev decision slots."""

from __future__ import annotations

import pytest

from irtg.diff.parse import parse_patch
from irtg.generation import RegressionTestGenerator, get_llm_client
from irtg.generation.extract import (
    collect_test_functions,
    extract_code_block,
    extract_rationale,
    find_forbidden,
    has_real_assertion,
    parse_change_summary,
    sanitise_test_code,
    validate_test_code,
)
from irtg.jev import (
    Answer,
    Choice,
    JevClient,
    Noul,
    filter_bundle,
    gate_test,
    signals_from_runs,
    tag_tests,
    triage,
)
from irtg.models import (
    Condition,
    ExecStatus,
    FaultClass,
    GateDecision,
    RetrievalBundle,
)

GOOD_TEST = '''\
from toybox.chunking import chunk


def test_chunk_keeps_remainder():
    """The trailing partial chunk must survive."""
    assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
'''


class TestExtraction:
    def test_extracts_fenced_code(self):
        response = f"Here you go:\n```python\n{GOOD_TEST}```\nRATIONALE: because.\n"
        assert "def test_chunk_keeps_remainder" in extract_code_block(response)
        assert extract_rationale(response) == "because."

    def test_prefers_a_block_that_parses(self):
        response = "```\nnot python (((\n```\n```python\nx = 1\n```"
        assert extract_code_block(response).strip() == "x = 1"

    def test_accepts_unfenced_valid_python(self):
        assert extract_code_block(GOOD_TEST).startswith("from toybox")

    def test_rejects_unfenced_prose(self):
        assert extract_code_block("I would write a test that checks chunking.") == ""

    def test_sanitiser_strips_main_guard_and_adds_pytest(self):
        code = (
            "def test_raises():\n"
            "    with pytest.raises(ValueError):\n        raise ValueError\n\n"
            'if __name__ == "__main__":\n    test_raises()\n'
        )
        cleaned = sanitise_test_code(code)
        assert cleaned.startswith("import pytest")
        assert "__main__" not in cleaned


class TestValidation:
    def test_accepts_a_good_test(self):
        ok, error, names = validate_test_code(GOOD_TEST)
        assert ok, error
        assert names == ["test_chunk_keeps_remainder"]

    def test_rejects_syntax_errors(self):
        ok, error, _ = validate_test_code("def test_x(:\n  pass")
        assert not ok and "SyntaxError" in error

    def test_rejects_missing_test_function(self):
        ok, error, _ = validate_test_code("x = 1\nassert x == 1\n")
        assert not ok and "no test_*" in error

    @pytest.mark.parametrize(
        "body",
        ["    assert True", "    result = 1\n    assert result", "    pass"],
    )
    def test_rejects_vacuous_assertions(self, body):
        ok, error, _ = validate_test_code(f"def test_x():\n{body}\n")
        assert not ok
        assert "assertion" in error

    def test_accepts_pytest_raises_as_an_oracle(self):
        code = (
            "import pytest\n\n\ndef test_x():\n"
            "    with pytest.raises(ValueError):\n        int('a')\n"
        )
        assert has_real_assertion(code)
        assert validate_test_code(code)[0]

    @pytest.mark.parametrize(
        "call",
        [
            "random.choice([1, 2])",
            "random.randint(1, 2)",
            "time.sleep(0.1)",
            "requests.get('http://x')",
            "uuid.uuid4()",
        ],
    )
    def test_rejects_nondeterminism_and_network(self, call):
        module = call.split(".")[0]
        code = f"import {module}\n\n\ndef test_x():\n    assert {call} is not None\n"
        assert find_forbidden(code)
        ok, error, _ = validate_test_code(code)
        assert not ok
        assert "non-deterministic" in error or "network" in error

    def test_finds_tests_inside_classes(self):
        code = "class TestThing:\n    def test_a(self):\n        assert 1 == 1\n"
        assert collect_test_functions(code) == ["TestThing::test_a"]


class TestChangeSummaryParsing:
    def test_parses_labelled_sections(self):
        raw = (
            "SUMMARY: chunk() drops the remainder.\n"
            "BUGGY: returns [[1,2]] for [1,2,3].\n"
            "FIXED: returns [[1,2],[3]].\n"
            "TRIGGERS:\n- length not a multiple of size\n- shorter than size\n"
            "SYMBOLS: toybox.chunking.chunk, toybox.chunking.window\n"
            "IMPORTS: from toybox.chunking import chunk\n"
        )
        summary = parse_change_summary(raw, model="m")
        assert summary.summary.startswith("chunk() drops")
        assert len(summary.trigger_conditions) == 2
        assert summary.target_symbols == [
            "toybox.chunking.chunk", "toybox.chunking.window"
        ]

    def test_tolerates_garbage(self):
        summary = parse_change_summary("I think the bug is somewhere in chunking.")
        assert summary.summary == ""
        assert summary.trigger_conditions == []


class TestGeneratorWithCassettes:
    def test_scripted_backend_is_selected(self):
        assert getattr(get_llm_client(refresh=True), "backend", "") == "scripted"

    def test_understands_the_change(self, chunk_instance):
        generator = RegressionTestGenerator()
        parsed = parse_patch(chunk_instance.patch)
        summary = generator.understand(chunk_instance, parsed)
        assert "remainder" in summary.summary.lower()
        assert summary.trigger_conditions

    def test_generates_and_validates_candidates(self, chunk_instance, fixture_repo):
        generator = RegressionTestGenerator()
        parsed = parse_patch(chunk_instance.patch)
        tests = generator.generate(
            chunk_instance, parsed, Condition.LLM_ONLY, repo_root=fixture_repo
        )
        assert len(tests) == 3
        assert sum(1 for t in tests if t.syntax_ok) >= 2
        assert all(t.target_path.startswith("tests/") for t in tests)
        assert len({t.test_id for t in tests}) == 3

    def test_rejects_the_nondeterministic_candidate(self, none_instance, fixture_repo):
        """The third recorded candidate uses random.choice and must be refused."""
        generator = RegressionTestGenerator()
        parsed = parse_patch(none_instance.patch)
        tests = generator.generate(
            none_instance, parsed, Condition.LLM_ONLY, repo_root=fixture_repo
        )
        rejected = [t for t in tests if not t.syntax_ok]
        assert rejected
        assert "random" in rejected[0].syntax_error


class TestJevClientFallback:
    def test_reports_heuristic_source_without_a_key(self):
        client = JevClient()
        assert not client.available
        result = client.ask(
            {"text": "hello"},
            {"q": Noul("Is this a greeting?")},
            fallback=lambda state, questions: {
                "q": Answer(kind="noul", noul=0.9)
            },
        )
        assert result.source.value == "heuristic"
        assert result.truth("q") == 0.9
        assert result.n_questions == 1

    def test_no_fallback_yields_an_error_not_a_guess(self):
        result = JevClient().ask({"x": "y"}, {"q": Noul("?")})
        assert not result.ok
        assert "no decision backend" in result.error

    def test_expected_source_is_reported_honestly(self):
        client = JevClient()
        assert not client.available
        assert not client.decides_with_a_model
        assert client.expected_source.value == "heuristic"

    def test_choice_option_ceiling_is_enforced(self):
        with pytest.raises(ValueError):
            Choice("pick", {f"opt{i}": str(i) for i in range(256)})

    def test_question_payload_shape(self):
        assert Noul("x").to_payload() == {"type": "noul", "instructions": "x"}
        payload = Choice("pick", {"a": "first"}).to_payload()
        assert payload["type"] == "choice" and payload["criteria"] == {"a": "first"}

    def test_thresholding_belongs_to_the_caller(self):
        answer = Answer(kind="noul", noul=0.6)
        assert answer.is_true(0.5)
        assert not answer.is_true(0.7)


class TestRelevanceFilter:
    def test_attaches_a_decision_to_every_chunk(self, chunk_instance, fixture_repo):
        from irtg.rag import retrieve

        parsed = parse_patch(chunk_instance.patch)
        bundle = retrieve(chunk_instance, fixture_repo, Condition.RAG_CODE, parsed)
        assert bundle.code_chunks
        filtered = filter_bundle(bundle, chunk_instance, parsed)
        assert all(c.relevance is not None for c in filtered.code_chunks)
        assert filtered.n_kept >= 1
        assert filtered.decision_source.value == "heuristic"

    def test_never_drops_every_chunk(self, chunk_instance, fixture_repo):
        """An empty context would silently turn a RAG arm into the baseline arm."""
        from irtg.rag import retrieve

        parsed = parse_patch(chunk_instance.patch)
        bundle = retrieve(chunk_instance, fixture_repo, Condition.RAG_CODE, parsed)
        filtered = filter_bundle(
            bundle, chunk_instance, parsed, threshold=1.01  # impossible to clear
        )
        assert filtered.n_kept == 1

    def test_llm_only_bundle_is_untouched(self, chunk_instance):
        parsed = parse_patch(chunk_instance.patch)
        empty = RetrievalBundle(condition=Condition.LLM_ONLY)
        assert filter_bundle(empty, chunk_instance, parsed).n_retrieved == 0


class TestFaultClassTagging:
    def test_tags_the_taxonomy(self, chunk_instance, none_instance, fixture_repo):
        generator = RegressionTestGenerator()
        for instance, expected in (
            (chunk_instance, FaultClass.OFF_BY_ONE),
            (none_instance, FaultClass.NULL_NONE),
        ):
            parsed = parse_patch(instance.patch)
            tests = generator.generate(
                instance, parsed, Condition.LLM_ONLY, repo_root=fixture_repo
            )
            tags = tag_tests(instance, parsed, tests)
            assert len(tags) == len(tests)
            assert all(isinstance(t.label, FaultClass) for t in tags)
            assert tags[0].label is expected

    def test_empty_input_is_a_no_op(self, chunk_instance):
        assert tag_tests(chunk_instance, parse_patch(chunk_instance.patch), []) == []


class TestFlakinessGate:
    def _test(self, fixture_repo, chunk_instance):
        return RegressionTestGenerator().generate(
            chunk_instance,
            parse_patch(chunk_instance.patch),
            Condition.LLM_ONLY,
            repo_root=fixture_repo,
        )[0]

    def test_keeps_a_deterministic_test(self, fixture_repo, chunk_instance):
        signals = signals_from_runs([ExecStatus.PASSED] * 5, [0.1, 0.11, 0.1, 0.12, 0.1])
        verdict = gate_test(self._test(fixture_repo, chunk_instance), signals)
        assert verdict.decision is GateDecision.KEEP
        assert verdict.kept

    def test_escalates_a_disagreeing_test(self, fixture_repo, chunk_instance):
        signals = signals_from_runs(
            [ExecStatus.PASSED] * 4 + [ExecStatus.FAILED],
            [0.1, 0.1, 0.1, 0.1, 0.1],
            ["AssertionError: x"],
        )
        verdict = gate_test(self._test(fixture_repo, chunk_instance), signals)
        assert verdict.decision in (GateDecision.NEEDS_REVIEW, GateDecision.DISCARD)
        assert not verdict.kept

    def test_discards_a_consistently_failing_test(self, fixture_repo, chunk_instance):
        signals = signals_from_runs([ExecStatus.FAILED] * 3, [0.1, 0.1, 0.1])
        verdict = gate_test(self._test(fixture_repo, chunk_instance), signals)
        assert verdict.decision is GateDecision.DISCARD

    def test_no_runs_means_escalate_not_keep(self, fixture_repo, chunk_instance):
        from irtg.models import FlakinessSignals

        verdict = gate_test(self._test(fixture_repo, chunk_instance), FlakinessSignals())
        assert verdict.decision is GateDecision.NEEDS_REVIEW

    def test_signal_maths(self):
        signals = signals_from_runs(
            [ExecStatus.PASSED, ExecStatus.FAILED], [0.1, 0.4], ["E: boom", "E: boom"]
        )
        assert signals.pass_rate == 0.5
        assert signals.duration_spread == 4.0
        assert not signals.is_deterministic
        assert signals.distinct_failure_signatures == ["E: boom"]


class TestTriage:
    def test_keeps_behavioural_python_fixes(self, fixture_instances):
        report = triage(list(fixture_instances))
        assert len(report.verdicts) == len(fixture_instances)
        assert report.kept
