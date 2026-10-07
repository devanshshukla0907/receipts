"""Fast unit tests for the pure parts of Receipts (no git, no pytest runs)."""

from __future__ import annotations

import ast
from pathlib import Path

from irtg.receipts.checks.imports import new_imports, normalise
from irtg.receipts.checks.regression import _score, module_name
from irtg.receipts.checks.weakening import assertion_count, skip_markers
from irtg.receipts.claims import parse_claims
from irtg.receipts.junit import junit_address, outcomes_for, parse_junit
from irtg.receipts.models import (
    CheckResult,
    CheckStatus,
    Finding,
    ReceiptsReport,
    RuleTrace,
    Severity,
    SubjectSummary,
    Verdict,
)
from irtg.receipts.render import to_markdown
from irtg.receipts.subject import collect_tests, is_test_module
from irtg.receipts.verdict import RULES, exit_code


def _fn(src: str) -> ast.FunctionDef:
    node = ast.parse(src).body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


# ------------------------------------------------------------------ claims
def test_claims_closing_keywords_and_conventional_type() -> None:
    c = parse_claims("fix(parser): handle empty", "Closes #12 and resolves owner/repo#3")
    assert c.issue_refs == [3, 12]
    assert c.conventional_type == "fix"
    assert c.claims_fix


def test_claims_absent() -> None:
    c = parse_claims("Update README", "")
    assert c.issue_refs == [] and c.conventional_type is None and not c.claims_fix


# ------------------------------------------------------------------ junit
def test_junit_address_matches_pytest_mangling() -> None:
    assert junit_address("tests/test_a.py::test_f") == ("tests.test_a", "test_f")
    assert junit_address("tests/test_a.py::TestX::test_f[1-a]") == (
        "tests.test_a.TestX",
        "test_f[1-a]",
    )


def test_outcomes_from_report(tmp_path: Path) -> None:
    xml = tmp_path / "r.xml"
    xml.write_text(
        """<?xml version="1.0"?><testsuites><testsuite>
        <testcase classname="tests.test_a" name="test_ok" time="0.1"/>
        <testcase classname="tests.test_a" name="test_p[1]"/>
        <testcase classname="tests.test_a" name="test_p[2]"><failure message="assert 1 == 2"/></testcase>
        <testcase classname="" name="tests.test_b"><error message="ImportError: nope"/></testcase>
        </testsuite></testsuites>""",
        encoding="utf-8",
    )
    cases = parse_junit(xml)
    assert cases is not None
    out = {
        o.node_id: o
        for o in outcomes_for(
            [
                "tests/test_a.py::test_ok",
                "tests/test_a.py::test_p",
                "tests/test_b.py::test_x",
                "tests/test_a.py::test_gone",
            ],
            cases,
        )
    }
    assert out["tests/test_a.py::test_ok"].outcome == "passed"
    assert out["tests/test_a.py::test_p"].outcome == "failed"
    assert out["tests/test_b.py::test_x"].message.startswith("collection error")
    assert out["tests/test_a.py::test_gone"].outcome == "missing"
    assert parse_junit(tmp_path / "absent.xml") is None


# ------------------------------------------------------------------ subject
def test_collect_tests_spans_include_decorators() -> None:
    src = "import pytest\n\n@pytest.mark.x\ndef test_a():\n    pass\n\nclass TestK:\n    def test_b(self):\n        pass\n    def helper(self):\n        pass\n"
    tests = collect_tests("tests/test_m.py", src)
    assert [t.node_id for t in tests] == [
        "tests/test_m.py::test_a",
        "tests/test_m.py::TestK::test_b",
    ]
    assert tests[0].start == 3


def test_is_test_module() -> None:
    assert is_test_module("tests/test_x.py") and is_test_module("pkg/x_test.py")
    assert not is_test_module("tests/conftest.py") and not is_test_module("tests/helpers.py")


# ------------------------------------------------------------------ C2
def test_module_name_and_relatedness() -> None:
    assert module_name("src/pkg/mod.py") == "pkg.mod"
    assert module_name("pkg/__init__.py") == "pkg"
    assert module_name("README.md") is None
    assert _score({"pkg.mod"}, {"pkg.mod"}) == 3
    assert _score({"pkg"}, {"pkg.mod"}) == 1
    assert _score({"other"}, {"pkg.mod"}) == 0


# ------------------------------------------------------------------ C3
def test_skip_markers_and_assertions() -> None:
    fn = _fn(
        "@pytest.mark.skipif(True, reason='x')\ndef test_a(self):\n"
        "    assert x\n    assert True\n    self.assertEqual(1, 1)\n"
        "    with pytest.raises(E):\n        pass\n    pytest.skip('later')\n"
    )
    assert skip_markers(fn) == {"@pytest.mark.skipif", "pytest.skip()"}
    assert assertion_count(fn) == 3  # `assert True` does not count


# ------------------------------------------------------------------ C4
def test_new_imports_only_on_added_lines_and_guard_detection() -> None:
    src = (
        "import os\n"
        "try:\n    import ujson\nexcept ImportError:\n    ujson = None\n"
        "from .sub import thing\n"
        "import brandnew\n"
    )
    found = {i.module: i for i in new_imports(src, {3, 6, 7})}
    assert set(found) == {"ujson", "sub", "brandnew"}
    assert found["ujson"].guarded and not found["brandnew"].guarded
    assert found["sub"].level == 1
    assert normalise("Py.YAML-x") == "py_yaml_x"


# ------------------------------------------------------------------ verdict/render
def _report(verdict: Verdict, finding_msg: str = "ok") -> ReceiptsReport:
    return ReceiptsReport(
        verdict=verdict,
        rule=RuleTrace(rule=3, verdict=verdict, reason="because `x` | y"),
        subject=SubjectSummary(
            repo_path=".", base_ref="main", head_ref="HEAD", base_sha="a" * 40,
            head_sha="b" * 40, merge_base_sha="c" * 40,
        ),
        checks=[
            CheckResult(
                check_id="C1", name="Gate", status=CheckStatus.FAIL, summary="s",
                findings=[Finding(code="C1.x", message=finding_msg, severity=Severity.ERROR)],
            )
        ],
    )


def test_rules_are_numbered_in_order() -> None:
    assert [r.number for r in RULES] == list(range(1, len(RULES) + 1))


def test_exit_codes_respect_fail_on() -> None:
    assert exit_code(Verdict.CONTRADICTED, {Verdict.CONTRADICTED}) == 1
    assert exit_code(Verdict.UNPROVEN, {Verdict.CONTRADICTED}) == 0
    assert exit_code(Verdict.UNPROVEN, {Verdict.UNPROVEN}) == 2
    assert exit_code(Verdict.INCONCLUSIVE, set()) == 0


def test_markdown_neutralises_pr_controlled_text() -> None:
    md = to_markdown(_report(Verdict.CONTRADICTED, "evil <img src=x> @maintainer `x`"))
    assert "<img" not in md
    assert "@maintainer" not in md  # zero-width space breaks the mention
    assert "Receipts: Contradicted" in md


def test_report_json_roundtrip() -> None:
    r = _report(Verdict.VERIFIED)
    again = ReceiptsReport.model_validate_json(r.model_dump_json())
    assert again.verdict is Verdict.VERIFIED and again.schema_version == "1"


# ------------------------------------------------------------------ runner
def test_pytest_child_never_blocks_on_stdin(tmp_path: Path) -> None:
    """A test calling input() must finish fast, not hang until the timeout."""
    from irtg.execution.pytest_runner import run_pytest
    from irtg.models import ExecStatus

    (tmp_path / "test_reads.py").write_text(
        "def test_reads():\n    assert input() == 'x'\n", encoding="utf-8"
    )
    result = run_pytest(tmp_path, ["test_reads.py", "-s"], timeout=60)
    assert result.status is not ExecStatus.TIMEOUT
    assert result.duration_seconds < 30
