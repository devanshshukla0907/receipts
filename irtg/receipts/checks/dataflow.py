"""C8 Code analysis: rule library + data-flow (taint) analysis, multi-language.

Languages: Python, JavaScript, TypeScript and Java get both rules and taint
tracking; any other text file (Dockerfile, YAML, Terraform, PHP, .env, ...) gets
the generic rules. Only problems the PR introduced are reported (see
irtg.receipts.security.scan).

Static analysis is *not* execution evidence, so C8 never makes a PR
Contradicted on its own: findings are warnings that feed the risk score, the AI
jury and the moderator review queue.
"""

from __future__ import annotations

import json
import re
import time

from irtg.diff.parse import changed_line_map
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.security import rulepack, scan
from irtg.receipts.security.model import SecurityFinding
from irtg.receipts.subject import Subject

CHECK_ID = "C8"
NAME = "Code analysis: rule library and data-flow tracking"

_SKIP = re.compile(r"(^|/)(node_modules|vendor|third_party|dist|build|\.venv|site-packages)/|\.min\.(js|css)$|"
                   r"\.(lock|map|svg|png|jpe?g|gif|ico|pdf|zip|gz|jar|class|so|dll|exe|woff2?)$|"
                   r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml)$")


def _finding(f: SecurityFinding) -> Finding:
    detail = {
        "text": f.code, "layer": "dataflow" if f.engine == "taint" else "rules",
        "confidence": f.confidence.value.upper(), "level": f.severity.value.upper(),
        "fix": f.fix, "cwe": f.cwe, "language": f.language.value, "title": f.title,
        "trace": [{"line": s.line, "code": s.code, "note": s.note} for s in f.trace],
    }
    if f.engine == "taint":
        detail["text"] = f.trace_text
    return Finding(code=f"C8.{f.rule_id}", message=f"{f.title} ({f.cwe}): {f.message}",
                   severity=Severity.WARNING, path=f.path, line=f.line,
                   detail=json.dumps(detail, ensure_ascii=False))


def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    added = changed_line_map(subject.patch, include_tests=True).post
    files: dict[str, tuple[str | None, str, set[int]]] = {}
    for f in subject.files:
        if f.status == "D" or _SKIP.search(f.path) or f.path not in added:
            continue
        after = subject.read(subject.head_sha, f.path)
        if after is None:
            continue
        before = subject.read(subject.merge_base, f.path) if f.status != "A" else None
        files[f.path] = (before, after, added[f.path])
    if not files:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.SKIPPED,
                           summary="No source or configuration lines added.")
    results = scan(files)
    findings = [_finding(r) for r in results]
    flows = sum(1 for r in results if r.engine == "taint")
    languages = sorted({r.language.value for r in results})
    facts: dict[str, str | int | float | bool | None] = {
        "files_scanned": len(files), "rules_loaded": len(rulepack.load()), "rule_matches": len(results) - flows,
        "taint_flows": flows, "critical": sum(1 for r in results if r.severity.value == "critical"),
        "languages": ", ".join(languages) or "-",
    }
    duration = round(time.perf_counter() - started, 3)
    if findings:
        summary = (f"{flows} data-flow path(s) and {len(results) - flows} rule match(es) in "
                   f"{len(files)} file(s) ({facts['critical']} critical).")
        status = CheckStatus.WARN
    else:
        summary = f"{len(files)} file(s) checked against {facts['rules_loaded']} rules and data-flow tracking; clean."
        status = CheckStatus.PASS
    return CheckResult(check_id=CHECK_ID, name=NAME, status=status, summary=summary, findings=findings,
                       duration_seconds=duration, facts=facts)
