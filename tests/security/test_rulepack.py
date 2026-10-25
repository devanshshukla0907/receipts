"""The rule library tests itself: every rule's `bad` examples must match, `good` must not."""

from __future__ import annotations

import pytest

from irtg.receipts.security import rulepack
from irtg.receipts.security.model import Language

RULES = rulepack.load()


def test_library_size_and_coverage() -> None:
    by_lang = {lang: sum(1 for r in RULES if lang in r.languages) for lang in Language}
    assert len(RULES) >= 150
    assert by_lang[Language.PYTHON] >= 30 and by_lang[Language.JAVA] >= 40
    js_family = sum(1 for r in RULES if {Language.JAVASCRIPT, Language.TYPESCRIPT} & set(r.languages))
    assert js_family >= 40 and by_lang[Language.GENERIC] >= 25


def test_ids_are_unique_and_well_formed() -> None:
    ids = [r.id for r in RULES]
    assert len(ids) == len(set(ids))
    assert all(r.id.split(".")[0] in {"python", "javascript", "java", "generic"} for r in RULES)


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.id)
def test_rule_examples(rule: rulepack.Rule) -> None:
    for line in rule.examples_bad:
        assert rulepack.matches(rule, line), f"{rule.id} should match: {line!r}"
    for line in rule.examples_good:
        assert not rulepack.matches(rule, line), f"{rule.id} should NOT match: {line!r}"
