"""C6 Security: risky patterns on lines the PR adds.

A small, fast, static scan. It does not try to be a full SAST tool (use Bandit or
Semgrep for that); it catches the handful of patterns that most often slip into
quick or AI-written PRs. Only *added* lines are scanned, so pre-existing code is
never blamed on the PR. Findings are warnings: each one is a "look here", not a
proof of a vulnerability.
"""

from __future__ import annotations

import re
import time

from irtg.diff.parse import changed_line_map, is_test_path
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.subject import Subject

CHECK_ID = "C6"
NAME = "Security: no risky patterns added"

# (code, regex, message). Applied to added lines of non-test Python files.
CODE_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("C6.eval", re.compile(r"(?<![\w.])(eval|exec)\s*\("),
     "Dynamic code execution (eval/exec) can run attacker-controlled input."),
    ("C6.shell", re.compile(r"shell\s*=\s*True|(?<![\w.])os\.(system|popen)\s*\("),
     "Shell command execution: risk of command injection."),
    ("C6.pickle", re.compile(r"(?<![\w.])(pickle|cPickle|marshal|dill)\.loads?\s*\("),
     "Unsafe deserialisation: loading pickle/marshal data can execute code."),
    ("C6.yaml", re.compile(r"yaml\.load\s*\((?![^)]*Loader\s*=\s*(yaml\.)?(Safe|CSafe)Loader)"),
     "yaml.load without SafeLoader can construct arbitrary objects; use yaml.safe_load."),
    ("C6.tls", re.compile(r"verify\s*=\s*False"),
     "TLS certificate verification disabled."),
    ("C6.tempfile", re.compile(r"tempfile\.mktemp\s*\("),
     "tempfile.mktemp is race-prone; use NamedTemporaryFile or mkstemp."),
    ("C6.weak_hash", re.compile(r"hashlib\.(md5|sha1)\s*\("),
     "MD5/SHA-1 are broken for security purposes (fine for non-security checksums)."),
    ("C6.bind_all", re.compile(r"['\"]0\.0\.0\.0['\"]"),
     "Binding to 0.0.0.0 exposes the service on every network interface."),
]

# Applied to added lines of every file, tests included: secrets leak from anywhere.
SECRET_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("C6.secret", re.compile(r"AKIA[0-9A-Z]{16}"), "Looks like an AWS access key."),
    ("C6.secret", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"), "Looks like a GitHub token."),
    ("C6.secret", re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
     "A private key is being committed."),
    ("C6.secret", re.compile(
        r"(?i)\b(api[_-]?key|secret|passw(or)?d|token)\b\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
     "Hard-coded credential."),
]


def _added_lines(subject: Subject) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    lines = changed_line_map(subject.patch, include_tests=True).post
    for f in subject.files:
        if f.status == "D" or f.path not in lines:
            continue
        text = subject.read(subject.head_sha, f.path)
        if text is None:
            continue
        src = text.splitlines()
        for n in sorted(lines[f.path]):
            if 0 < n <= len(src):
                out.append((f.path, n, src[n - 1]))
    return out


def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    findings: list[Finding] = []
    scanned = 0
    for path, line, text in _added_lines(subject):
        scanned += 1
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        rules = list(SECRET_RULES)
        if path.endswith(".py") and not is_test_path(path):
            rules = CODE_RULES + rules
        for code, rx, msg in rules:
            if rx.search(text):
                detail = stripped[:160]
                if code == "C6.secret":
                    detail = re.sub(r"(['\"])([^'\"]{4})[^'\"]*(['\"])", r"\1\2••••\3", detail)
                findings.append(Finding(code=code, message=msg, severity=Severity.WARNING,
                                        path=path, line=line, detail=detail))
    duration = round(time.perf_counter() - started, 3)
    facts: dict[str, str | int | float | bool | None] = {"lines_scanned": scanned,
                                                         "findings": len(findings)}
    if not scanned:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.SKIPPED,
                           summary="No added lines to scan.", duration_seconds=duration,
                           facts=facts)
    if findings:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.WARN,
                           summary=f"{len(findings)} risky pattern(s) in {scanned} added line(s).",
                           findings=findings, duration_seconds=duration, facts=facts)
    return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.PASS,
                       summary=f"No risky patterns in {scanned} added line(s).",
                       duration_seconds=duration, facts=facts)
