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
}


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
