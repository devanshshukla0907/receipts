"""Every security finding code maps to a meaningful category."""

from __future__ import annotations

import pytest

from irtg.receipts.checks import security_scan, supplychain
from irtg.receipts.security import rulepack
from irtg.receipts.security.categories import BY_KEY, CATEGORIES, categorize
from irtg.receipts.security.taint import specs


@pytest.mark.parametrize(("code", "cwe", "key"), [
    ("C6.B608", None, "sql_injection"),               # Bandit: SQL built with string formatting
    ("C8.taint.python.sql", "CWE-89", "sql_injection"),
    ("C8.taint.java.sql", "CWE-89", "sql_injection"),
    ("C8.taint.javascript.command", "CWE-78", "command_injection"),
    ("C6.B307", None, "code_injection"),
    ("C6.secret", None, "secrets"),
    ("C6.B105", None, "secrets"),
    ("C6.vuln_dep", None, "dependencies"),
    ("C6.typosquat", None, "dependencies"),
    ("C7.harvest_exfil", None, "supply_chain"),
    ("C7.bidi", None, "hidden_code"),
    ("C6.B613", None, "hidden_code"),
    ("C7.unpinned_action", None, "ci_cd"),
    ("C6.ci_injection", None, "ci_cd"),
    ("C6.B108", None, "path_file"),
    ("C8.java.crypto.weak-cipher", "CWE-327", "crypto"),
    ("C6.Bxyz", None, "other"),
    ("C8.generic.ci.secrets-inherit", "CWE-266", "ci_cd"),
    ("C8.generic.agent.ignore-instructions", "CWE-1427", "hidden_code"),
    ("C8.generic.agent.mcp-shell-command", "CWE-78", "hidden_code"),
    ("C8.generic.ci.github-env-injection", "CWE-74", "ci_cd"),
])
def test_known_codes(code: str, cwe: str | None, key: str) -> None:
    assert categorize(code, cwe).key == key


def test_every_rule_in_the_library_has_a_real_category() -> None:
    rules = rulepack.load()
    assert len(rules) >= 177
    uncategorised = [r.id for r in rules if categorize(f"C8.{r.id}", r.cwe).key == "other"]
    assert uncategorised == [], f"add these to categories.py: {uncategorised}"


def test_every_taint_sink_has_a_real_category() -> None:
    sinks = [s for name in dir(specs) if name.endswith("_SINKS") for s in getattr(specs, name)]
    assert sinks
    for s in sinks:
        lang = "python" if s in getattr(specs, "PY_SINKS", ()) else "javascript"
        assert categorize(f"C8.taint.{lang}.{s.kind}", s.cwe).key != "other", s.kind


def test_every_c6_and_c7_code_has_a_category() -> None:
    codes = {c for c, *_ in security_scan.CODE_RULES} | {c for c, *_ in security_scan.SECRET_RULES} \
        | {c for c, *_ in security_scan.WORKFLOW_RULES} | set(security_scan.FIX) | set(supplychain.FIX)
    assert {c for c in codes if categorize(c).key == "other"} == set()


def test_categories_are_unique_and_ordered_worst_first() -> None:
    assert len(BY_KEY) == len(CATEGORIES)
    assert CATEGORIES[0].key == "sql_injection" and CATEGORIES[-1].key == "other"
