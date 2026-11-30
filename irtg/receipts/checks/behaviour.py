"""C9 Runtime behaviour: what did the PR's tests try to do while they ran?

The probe plugin (``irtg.receipts.probe``) records, inside the test process,
outbound connections to non-loopback hosts, writes outside the workspace and
temp dir, and process starts. C9 reads those logs for the runs on the PR's code
and tests (``head`` and ``reverted``; ``base`` is pre-PR code and is ignored).

Policy: C9 is evidence for a reviewer, never a verdict on its own. Network,
outside writes and starts of shells or network tools are WARNING findings (WARN
status, so a verified PR becomes "Verified (with warnings)" through rule 5).
Other process starts (``git``, ``python``) are INFO. C9 never returns FAIL or
ERROR, so it cannot make a clean PR Contradicted or Inconclusive.
"""

from __future__ import annotations

import json
import time
from pathlib import Path, PurePath

from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.runner import Workspace
from irtg.receipts.subject import Subject

CHECK_ID = "C9"
NAME = "Runtime behaviour of the PR's tests"

#: Tree labels whose runs execute the PR's code or tests.
PR_TREES = ("head", "reverted")
MAX_FINDINGS = 50
#: Executables worth a human look when a test starts them.
SUSPICIOUS_PROCESSES = frozenset({
    "sh", "bash", "zsh", "dash", "cmd", "powershell", "pwsh", "curl", "wget", "nc", "ncat",
    "netcat", "ssh", "scp", "telnet", "nslookup", "dig",
})


def _exe_name(event: dict) -> str:
    exe = str(event.get("exe") or str(event.get("target", "")).split(" ", 1)[0])
    name = PurePath(exe.replace("\\", "/")).name.lower()
    return name[:-4] if name.endswith(".exe") else name


def _read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("kind") in ("network", "write", "process"):
            events.append(event)
    return events


def _where(where: str) -> tuple[str | None, int | None]:
    path, _, line = where.rpartition(":")
    if path and line.isdigit():
        return path, int(line)
    return None, None


def run(subject: Subject, ws: Workspace) -> CheckResult:
    started = time.perf_counter()

    def done(status: CheckStatus, summary: str, **kw: object) -> CheckResult:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=status, summary=summary,
                           duration_seconds=round(time.perf_counter() - started, 3),
                           **kw)  # type: ignore[arg-type]

    records = [r for r in ws.probe_logs if r[0] in PR_TREES]
    if not records:
        return done(CheckStatus.SKIPPED, "No PR tests ran.")
    logs = [(label, path) for label, _tag, path in records if path is not None]
    if not logs:
        return done(CheckStatus.SKIPPED, "Test runs were not instrumented (docker backend).")

    # (kind, target) -> first event, its tree and how often it was seen.
    seen: dict[tuple[str, str], tuple[dict, str, int]] = {}
    total = 0
    for label, path in logs:
        for event in _read(path):
            total += 1
            key = (str(event["kind"]), str(event.get("target", "")))
            first, tree, count = seen.get(key, (event, label, 0))
            seen[key] = (first, tree, count + 1)

    findings: list[Finding] = []
    counts = {"network": 0, "write": 0, "process": 0}
    for (kind, target), (event, tree, count) in seen.items():
        counts[kind] += 1
        test, where = str(event.get("test", "")), str(event.get("where", ""))
        by = f" (test {test})" if test else ""
        if kind == "network":
            code, severity = "C9.network", Severity.WARNING
            message = f"A test opened a connection to {target}{by}."
        elif kind == "write":
            code, severity = "C9.write_outside", Severity.WARNING
            message = f"A test wrote outside the workspace and temp dir: {target}{by}."
        else:
            exe = _exe_name(event)
            code = "C9.process"
            severity = Severity.WARNING if exe in SUSPICIOUS_PROCESSES else Severity.INFO
            message = f"A test started a process: {exe or target}{by}."
        path, line = _where(where)
        findings.append(Finding(
            code=code, message=message, severity=severity, path=path, line=line,
            detail=json.dumps({"text": target, "test": test, "where": where, "count": count,
                               "tree": tree}),
        ))
    # Warnings first, so the cap never hides one behind INFO process starts.
    findings.sort(key=lambda f: f.severity is not Severity.WARNING)
    findings = findings[:MAX_FINDINGS]

    facts: dict[str, str | int | float | bool | None] = {
        "runs_instrumented": len(logs),
        "events": total,
        "network": counts["network"],
        "writes_outside": counts["write"],
        "processes": counts["process"],
    }
    warnings = sum(1 for f in findings if f.severity is Severity.WARNING)
    if warnings:
        return done(CheckStatus.WARN,
                    f"The PR's tests did {warnings} thing(s) worth a look: "
                    f"{counts['network']} network target(s), {counts['write']} write(s) outside "
                    f"the workspace, {counts['process']} process start(s).",
                    findings=findings, facts=facts)
    if findings:
        return done(CheckStatus.PASS,
                    f"No network or outside writes in {len(logs)} instrumented run(s); "
                    f"{counts['process']} ordinary process start(s) recorded.",
                    findings=findings, facts=facts)
    return done(CheckStatus.PASS,
                f"No network, outside writes or process starts in {len(logs)} instrumented run(s).",
                facts=facts)
