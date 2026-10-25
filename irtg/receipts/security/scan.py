"""Run the rule library and the taint engines over the files a PR changed.

Only findings the PR is responsible for are kept:
* rule matches on lines the PR added or modified;
* taint flows where at least one step (source, assignment, call or sink) is on an
  added line, i.e. the PR introduced or changed part of the flow, and the same
  flow did not already exist at the merge-base.
"""

from __future__ import annotations

from collections.abc import Mapping

from irtg.diff.parse import is_test_path
from irtg.receipts.security import rulepack, taint
from irtg.receipts.security.languages import detect, is_minified
from irtg.receipts.security.model import Language, SecurityFinding

MAX_FILE_BYTES = 400_000


def _flow_key(f: SecurityFinding) -> tuple:
    return (f.rule_id, f.trace[0].code if f.trace else "", f.code)


def scan(files: Mapping[str, tuple[str | None, str, set[int]]]) -> list[SecurityFinding]:
    """`files`: path -> (source at merge-base or None, source at head, added line numbers)."""
    out: list[SecurityFinding] = []
    for path, (before, after, added) in files.items():
        if len(after) > MAX_FILE_BYTES or is_minified(after):
            continue
        language = detect(path)
        lines = after.splitlines()
        added_lines = [(n, lines[n - 1]) for n in sorted(added) if 0 < n <= len(lines)]
        if not is_test_path(path) or language is Language.GENERIC:
            out += rulepack.scan_lines(path, language, added_lines)
        if language is Language.GENERIC or is_test_path(path):
            continue
        flows = taint.analyze(after, path, language)
        if not flows:
            continue
        existing = {_flow_key(f) for f in taint.analyze(before, path, language)} if before else set()
        for flow in flows:
            if any(step.line in added for step in flow.trace) and _flow_key(flow) not in existing:
                out.append(flow)
    return _dedupe(out)


def _dedupe(findings: list[SecurityFinding]) -> list[SecurityFinding]:
    """A taint flow and a rule on the same line and CWE describe one problem: keep the flow."""
    flows = {(f.path, f.line, f.cwe) for f in findings if f.engine == "taint"}
    return [f for f in findings if f.engine == "taint" or (f.path, f.line, f.cwe) not in flows]
