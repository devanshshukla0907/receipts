"""Value types shared by the rule engine and the taint engines."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Level(StrEnum):
    """Used for both severity (impact) and confidence (likelihood the match is real)."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Language(StrEnum):
    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    JAVA = "java"
    GENERIC = "generic"        # any text file (secrets, IaC, Dockerfiles)


@dataclass(frozen=True, slots=True)
class Rule:
    """One declarative rule from a rule pack (see rules/*.yml)."""

    id: str
    title: str
    cwe: str
    severity: Level
    confidence: Level
    languages: tuple[Language, ...]
    pattern: str
    message: str
    fix: str
    unless: str | None = None          # suppress when this regex also matches the line
    files: str | None = None           # only files whose path matches this regex
    examples_bad: tuple[str, ...] = ()
    examples_good: tuple[str, ...] = ()
    references: tuple[str, ...] = ()


@dataclass(slots=True)
class FlowStep:
    line: int
    code: str
    note: str                           # "source", "assigned", "passed to f()", "sink"


@dataclass(slots=True)
class SecurityFinding:
    """A rule match or a taint flow, located on a line the PR added or changed."""

    rule_id: str                        # e.g. "js.xss.inner-html" or "taint.python.sql"
    engine: str                         # "rules" | "taint"
    title: str
    cwe: str
    severity: Level
    confidence: Level
    language: Language
    path: str
    line: int
    code: str
    message: str
    fix: str
    trace: list[FlowStep] = field(default_factory=list)

    @property
    def trace_text(self) -> str:
        return " → ".join(f"L{s.line} {s.note}" for s in self.trace)
