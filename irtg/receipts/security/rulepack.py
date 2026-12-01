"""Loading, validating and applying the YAML rule packs.

Every rule must declare at least one ``bad`` example line that it matches; the
test suite asserts this (and that ``good`` examples do not match), so the
library documents and tests itself. Rule ids are ``<language>.<category>.<name>``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cache
from importlib import resources
from pathlib import Path

import yaml

from irtg.receipts.security.model import Language, Level, Rule, SecurityFinding

RULE_DIR = Path(str(resources.files("irtg.receipts.security") / "rules"))
_ID = re.compile(r"^[a-z]+(\.[a-z0-9-]+){2,}$")
_CWE = re.compile(r"^CWE-\d+$")


class RulePackError(ValueError):
    pass


def _rule(raw: dict, source: str) -> Rule:
    missing = {"id", "title", "cwe", "severity", "confidence", "pattern", "message", "fix", "bad"} - set(raw)
    if missing:
        raise RulePackError(f"{source}: rule {raw.get('id', '?')} is missing {sorted(missing)}")
    if not _ID.match(raw["id"]):
        raise RulePackError(f"{source}: bad rule id {raw['id']!r} (want lang.category.name)")
    if not _CWE.match(raw["cwe"]):
        raise RulePackError(f"{source}: {raw['id']} has bad cwe {raw['cwe']!r}")
    langs = raw.get("languages") or [raw["id"].split(".")[0]]
    try:
        re.compile(raw["pattern"])
        if raw.get("unless"):
            re.compile(raw["unless"])
    except re.error as exc:
        raise RulePackError(f"{source}: {raw['id']} has an invalid regex: {exc}") from exc
    as_tuple = lambda v: tuple(v) if isinstance(v, list) else ((v,) if v else ())  # noqa: E731
    # "<+>" splits fake example keys so the YAML never holds a full key-shaped string.
    examples = lambda v: tuple(x.replace("<+>", "") for x in as_tuple(v))  # noqa: E731
    return Rule(
        id=raw["id"], title=raw["title"], cwe=raw["cwe"], severity=Level(raw["severity"]),
        confidence=Level(raw["confidence"]), languages=tuple(Language(x) for x in langs),
        pattern=raw["pattern"], message=raw["message"].strip(), fix=raw["fix"].strip(),
        unless=raw.get("unless"), files=raw.get("files"), examples_bad=examples(raw["bad"]),
        examples_good=examples(raw.get("good")), references=as_tuple(raw.get("references")),
    )


@cache
def load(directory: Path = RULE_DIR) -> tuple[Rule, ...]:
    rules: list[Rule] = []
    for path in sorted(Path(directory).glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for raw in data.get("rules", []):
            rules.append(_rule(raw, path.name))
    ids = [r.id for r in rules]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise RulePackError(f"duplicate rule ids: {sorted(dupes)}")
    return tuple(rules)


@cache
def _compiled(rule: Rule) -> tuple[re.Pattern[str], re.Pattern[str] | None, re.Pattern[str] | None]:
    return (re.compile(rule.pattern), re.compile(rule.unless) if rule.unless else None,
            re.compile(rule.files) if rule.files else None)


def rules_for(language: Language) -> list[Rule]:
    return [r for r in load() if language in r.languages or Language.GENERIC in r.languages]


def matches(rule: Rule, line: str) -> bool:
    pattern, unless, _ = _compiled(rule)
    return bool(pattern.search(line)) and not (unless and unless.search(line))


def scan_lines(path: str, language: Language, lines: Iterable[tuple[int, str]]) -> list[SecurityFinding]:
    out: list[SecurityFinding] = []
    applicable = [r for r in rules_for(language) if not (_compiled(r)[2] and not _compiled(r)[2].search(path))]
    for number, text in lines:
        stripped = text.strip()
        if not stripped or stripped.startswith(("#", "//", "*", "/*")) and "-----BEGIN" not in stripped:
            continue
        for rule in applicable:
            if matches(rule, text):
                out.append(SecurityFinding(
                    rule_id=rule.id, engine="rules", title=rule.title, cwe=rule.cwe, severity=rule.severity,
                    confidence=rule.confidence, language=language, path=path, line=number,
                    code=stripped[:200], message=rule.message, fix=rule.fix))
    return out
