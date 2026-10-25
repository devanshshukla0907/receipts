"""End-to-end: real git branches, real pytest runs, one verdict per scenario."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from scenario_repo import build  # noqa: E402

from irtg.receipts.engine import Options, check_refs  # noqa: E402
from irtg.receipts.models import CheckStatus, Verdict  # noqa: E402
from irtg.receipts.render import to_markdown  # noqa: E402
from irtg.receipts.runner import RunConfig  # noqa: E402

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build(tmp_path_factory.mktemp("receipts-scenarios") / "calc")


@pytest.fixture(scope="module")
def reports(repo: Path) -> dict:
    cache: dict = {}

    def get(branch: str):
        if branch not in cache:
            cache[branch] = check_refs(
                str(repo), "main", branch, Options(run=RunConfig(timeout=120))
            )
        return cache[branch]

    return get  # type: ignore[return-value]


EXPECTED = {
    "genuine": (Verdict.VERIFIED, 4),
    "vacuous": (Verdict.UNPROVEN, 6),
    "no_tests": (Verdict.UNPROVEN, 6),
    "regression": (Verdict.CONTRADICTED, 3),
    "weakened": (Verdict.VERIFIED_WITH_WARNINGS, 5),
    "phantom": (Verdict.CONTRADICTED, 3),
    "import_level": (Verdict.VERIFIED_WITH_WARNINGS, 5),
    "fails_on_head": (Verdict.CONTRADICTED, 3),
    "docs_only": (Verdict.NOT_APPLICABLE, 1),
    "test_only": (Verdict.NOT_APPLICABLE, 7),
    "sec_secret": (Verdict.CONTRADICTED, 3),
    "sec_risky": (Verdict.VERIFIED_WITH_WARNINGS, 5),
    "sec_supply": (Verdict.CONTRADICTED, 3),
}


def test_polyglot_dataflow_scenario(reports) -> None:
    r = reports("sec_polyglot")
    c8 = r.check("C8")
    codes = {f.code for f in c8.findings}
    assert {"C8.taint.javascript.sql", "C8.taint.javascript.command", "C8.taint.java.sql",
            "C8.java.crypto.weak-cipher"} <= codes
    assert c8.status.value == "warn" and r.verdict is Verdict.NOT_APPLICABLE
    assert "static analysis found" in r.rule.reason
    assert reports("genuine").check("C8").status.value in ("pass", "skipped")


def test_supply_chain_scenario(reports) -> None:
    c7 = reports("sec_supply").check("C7")
    codes = {f.code for f in c7.findings}
    assert {"C7.bidi", "C7.prompt_injection", "C7.harvest_exfil", "C7.exfil_endpoint",
            "C7.unpinned_action", "C7.oidc", "C7.install_hook"} <= codes
    assert c7.status.value == "fail"
    assert reports("genuine").check("C7").status.value == "pass"   # no false alarm on a clean fix


def test_security_dependency_scenario(reports) -> None:
    """Contradicted when osv.dev is reachable (pyyaml 5.3 has CVEs); a warning offline."""
    r = reports("sec_dep")
    codes = {f.code for f in r.check("C6").findings}
    assert "C6.typosquat" in codes
    if r.check("C6").facts.get("osv") == "ok":
        assert r.verdict is Verdict.CONTRADICTED and "C6.vuln_dep" in codes
    else:
        assert r.verdict is Verdict.VERIFIED_WITH_WARNINGS


def test_security_only_new_issues_are_reported(reports) -> None:
    r = reports("sec_risky")
    c6 = r.check("C6")
    assert c6.status.value == "warn"
    assert {f.path for f in c6.findings} == {"calc/store.py"}
    assert c6.facts["engine"] in ("bandit", "regex")
    assert r.check("C6").facts["needs_review"] >= 1


@pytest.mark.parametrize("branch", sorted(EXPECTED))
def test_verdict(reports, branch: str) -> None:
    report = reports(branch)
    verdict, rule = EXPECTED[branch]
    assert report.verdict is verdict, report.rule.reason
    assert report.rule.rule == rule


def test_genuine_evidence(reports) -> None:
    r = reports("genuine")
    c1 = r.check("C1")
    assert r.subject.pr_test_ids == ["tests/test_calc.py::test_clamp_high"]
    assert c1.facts["strength"] == "behavioural"
    assert [o.outcome for o in c1.outcomes["reverted"]] == ["failed"]
    assert r.check("C2").status is CheckStatus.PASS
    assert r.claims.issue_refs == [7] and r.claims.claims_fix


def test_regression_names_the_broken_test(reports) -> None:
    c2 = reports("regression").check("C2")
    assert c2.status is CheckStatus.FAIL
    assert any("test_add" in o.node_id for o in c2.outcomes["regressions"])


def test_weakening_findings(reports) -> None:
    codes = {f.code for f in reports("weakened").check("C3").findings}
    assert codes == {"C3.skip_added", "C3.assert_removed"}


def test_phantom_import_is_cited(reports) -> None:
    c4 = reports("phantom").check("C4")
    assert c4.status is CheckStatus.FAIL
    assert c4.findings[0].path == "calc/__init__.py" and "fancyretry" in c4.findings[0].message


def test_markdown_render(reports) -> None:
    md = to_markdown(reports("genuine"))
    assert md.startswith("<!-- receipts-report -->")
    assert "Receipts: Verified" in md


def test_worktrees_cleaned_up(repo: Path, reports) -> None:
    reports("genuine")
    from irtg.vcs import git_text

    listed = git_text(["worktree", "list"], repo).splitlines()
    assert len(listed) == 1, listed
