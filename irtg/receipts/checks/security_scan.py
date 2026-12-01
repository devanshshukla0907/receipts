"""C6 Security: vulnerabilities the PR *introduces* (not ones already there).

Same idea as C1: compare old and new, and only blame the PR for the difference.

Layers (cheapest first; each degrades gracefully when its tool is missing):

* S1 code   -- Bandit on the changed Python files at the merge-base AND at head;
               only findings on added lines that did not exist before are reported.
               Falls back to built-in regex rules if Bandit is not installed.
* S2 secrets-- regex rules on every added line (any file type). Blocking.
               Plus a Shannon-entropy check (warning) and a scan of every commit
               in the PR, so a secret added then deleted is still reported
               (irtg.receipts.security.secrets). Secrets are masked everywhere.
* S3 deps   -- dependencies added/changed in pyproject / requirements*.txt are
               looked up in OSV (osv.dev, free): known CVEs and malicious
               packages (MAL-*) are blocking; near-miss names of popular
               packages ("reqeusts") are typosquat warnings.
* S4 CI     -- added lines in .github/workflows: pull_request_target, untrusted
               ${{ github.event.* }} in run:, curl|sh, write-all permissions.

Severity drives the reaction: ``error`` findings make the check FAIL (verdict
Contradicted); everything else is a WARN with file, line and a safe fix. An AI
jury (irtg.web.jury) may later review the uncertain WARNs; it never adds findings.
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from irtg.diff.parse import changed_line_map, is_test_path
from irtg.log import get_logger
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.security import secrets
from irtg.receipts.subject import Subject
from irtg.vcs import git_text

log = get_logger(__name__)

CHECK_ID = "C6"
NAME = "Security: no new vulnerabilities, secrets or risky dependencies"

# ---------------------------------------------------------------- S1 fallback rules
CODE_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("C6.eval", re.compile(r"(?<![\w.])(eval|exec)\s*\("),
     "Dynamic code execution (eval/exec) can run attacker-controlled input."),
    ("C6.shell", re.compile(r"shell\s*=\s*True|(?<![\w.])os\.(system|popen)\s*\("),
     "Shell command execution: risk of command injection."),
    ("C6.pickle", re.compile(r"(?<![\w.])(pickle|cPickle|marshal|dill)\.loads?\s*\("),
     "Unsafe deserialisation: loading pickle/marshal data can execute code."),
    ("C6.yaml", re.compile(r"yaml\.load\s*\((?![^)]*Loader\s*=\s*(yaml\.)?(Safe|CSafe)Loader)"),
     "yaml.load without SafeLoader can construct arbitrary objects; use yaml.safe_load."),
    ("C6.tls", re.compile(r"verify\s*=\s*False"), "TLS certificate verification disabled."),
    ("C6.tempfile", re.compile(r"tempfile\.mktemp\s*\("),
     "tempfile.mktemp is race-prone; use NamedTemporaryFile or mkstemp."),
    ("C6.weak_hash", re.compile(r"hashlib\.(md5|sha1)\s*\("),
     "MD5/SHA-1 are broken for security purposes."),
    ("C6.bind_all", re.compile(r"['\"]0\.0\.0\.0['\"]"),
     "Binding to 0.0.0.0 exposes the service on every network interface."),
]

# ---------------------------------------------------------------- S2 secrets
SECRET_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("C6.secret", re.compile(r"AKIA[0-9A-Z]{16}"), "Looks like an AWS access key."),
    ("C6.secret", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"), "Looks like a GitHub token."),
    ("C6.secret", re.compile(r"github_pat_[A-Za-z0-9_]{40,}"), "Looks like a GitHub token."),
    ("C6.secret", re.compile(r"AIza[0-9A-Za-z_-]{35}"), "Looks like a Google API key."),
    ("C6.secret", re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"), "Looks like a Slack token."),
    ("C6.secret", re.compile(r"sk_live_[0-9A-Za-z]{20,}"), "Looks like a Stripe secret key."),
    ("C6.secret", re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
     "A private key is being committed."),
    ("C6.secret_generic", re.compile(
        r"(?i)\b(api[_-]?key|secret|passw(or)?d|token)\b\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
     "Hard-coded credential."),
]

# ---------------------------------------------------------------- S4 workflows
WORKFLOW_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("C6.ci_prt", re.compile(r"pull_request_target"),
     "pull_request_target runs fork PRs with a write token and secrets."),
    ("C6.ci_injection", re.compile(r"run:.*\$\{\{\s*github\.event\.(issue|pull_request|comment|head_commit)"),
     "Untrusted PR/issue text interpolated into a shell step (script injection)."),
    ("C6.ci_curl_sh", re.compile(r"(curl|wget)[^|\n]*\|\s*(ba)?sh"),
     "Piping a downloaded script into a shell."),
    ("C6.ci_perms", re.compile(r"permissions:\s*write-all"), "Workflow grants write-all permissions."),
]

FIX = {
    "C6.secret": "Remove it, rotate the credential now, load it from an environment variable or secret store.",
    "C6.secret_generic": "Move the value to an environment variable or secret store.",
    "C6.vuln_dep": "Upgrade to a fixed version (see the advisory).",
    "C6.malicious_dep": "Remove this package; it is listed as malicious.",
    "C6.typosquat": "Check the spelling; you probably meant the popular package.",
    "C6.ci_prt": "Use pull_request plus a separate workflow_run job for anything needing secrets.",
    "C6.ci_injection": "Pass the value through an env: variable and quote it.",
    "C6.ci_curl_sh": "Download, verify a checksum, then run.",
    "C6.ci_perms": "Grant only the permissions the job needs.",
}

POPULAR = {
    "requests", "numpy", "pandas", "django", "flask", "urllib3", "setuptools", "pyyaml", "boto3",
    "botocore", "six", "certifi", "idna", "click", "jinja2", "pytest", "attrs", "cryptography",
    "pillow", "scipy", "matplotlib", "sqlalchemy", "fastapi", "pydantic", "httpx", "rich", "typer",
    "tensorflow", "torch", "scikit-learn", "beautifulsoup4", "lxml", "colorama", "python-dateutil",
    "pytz", "jsonschema", "aiohttp", "werkzeug", "markupsafe", "openai", "selenium", "redis",
}


@dataclass(slots=True)
class _Hit:
    code: str
    message: str
    severity: Severity
    path: str
    line: int
    text: str
    layer: str
    confidence: str = "HIGH"      # rule confidence; LOW/MEDIUM go to the AI jury
    fix: str = ""
    level: str = "HIGH"           # scanner severity; LOW/MEDIUM code findings go to the jury


# ---------------------------------------------------------------- helpers
def added_lines(subject: Subject) -> dict[str, dict[int, str]]:
    lines = changed_line_map(subject.patch, include_tests=True).post
    out: dict[str, dict[int, str]] = {}
    for f in subject.files:
        if f.status == "D" or f.path not in lines:
            continue
        text = subject.read(subject.head_sha, f.path)
        if text is None:
            continue
        src = text.splitlines()
        out[f.path] = {n: src[n - 1] for n in sorted(lines[f.path]) if 0 < n <= len(src)}
    return out


def _mask(s: str) -> str:
    return secrets.redact(s)


def _bandit_available() -> bool:
    try:
        import bandit  # noqa: F401
    except ImportError:
        return False
    return True


def _bandit(files: dict[str, str]) -> list[dict]:
    """Run Bandit on {path: source}; returns raw results with repo-relative filenames."""
    if not files:
        return []
    with tempfile.TemporaryDirectory(prefix="receipts-bandit-") as tmp:
        root = Path(tmp)
        for rel, src in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src, encoding="utf-8")
        try:
            proc = subprocess.run(
                # B101 asserts; B403-B413 "you imported X" (the risky *call* is flagged instead)
                [sys.executable, "-m", "bandit", "-q", "-f", "json", "-s",
                 "B101,B403,B404,B405,B406,B407,B408,B409,B410,B411,B412,B413", "-r", str(root)],
                capture_output=True, timeout=120, check=False, stdin=subprocess.DEVNULL,
            )
            data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            log.warning("bandit failed: %s", exc)
            return []
        out = []
        for r in data.get("results", []):
            rel = Path(r["filename"]).resolve().relative_to(root.resolve()).as_posix()
            out.append({**r, "rel": rel})
        return out


def _code_layer(subject: Subject, added: dict[str, dict[int, str]]) -> tuple[list[_Hit], str]:
    py = [p for p in added if p.endswith(".py") and not is_test_path(p)]
    if not py:
        return [], "none"
    if not _bandit_available():
        hits = []
        for p in py:
            for n, line in added[p].items():
                if line.strip().startswith("#"):
                    continue
                for code, rx, msg in CODE_RULES:
                    if rx.search(line):
                        hits.append(_Hit(code, msg, Severity.WARNING, p, n, line.strip()[:160],
                                         "code", "MEDIUM", level="MEDIUM"))
        return hits, "regex"
    head = {p: subject.read(subject.head_sha, p) or "" for p in py}
    base = {p: s for p in py if (s := subject.read(subject.merge_base, p)) is not None}
    base_lines = {p: s.splitlines() for p, s in base.items()}
    before_ids = set()
    for r in _bandit(base):
        src = base_lines.get(r["rel"], [])
        n = int(r["line_number"])
        before_ids.add((r["rel"], r["test_id"], src[n - 1].strip() if 0 < n <= len(src) else ""))
    hits = []
    for r in _bandit(head):
        rel, line = r["rel"], int(r["line_number"])
        if line not in added.get(rel, {}):
            continue                                   # not a line this PR wrote
        text = added[rel][line].strip()
        if (rel, r["test_id"], text) in before_ids:
            continue                                   # same issue already existed (moved line)
        sev = r["issue_severity"].upper()
        hits.append(_Hit(
            f"C6.{r['test_id']}", f"{r['issue_text']} ({r['test_name']}, Bandit {sev.lower()} severity)",
            Severity.WARNING, rel, line, text[:160], "code", r["issue_confidence"].upper(),
            fix=(r.get("more_info") or ""), level=sev,
        ))
    return hits, "bandit"


def _secret_layer(added: dict[str, dict[int, str]]) -> list[_Hit]:
    hits = []
    for p, lines in added.items():
        for n, line in lines.items():
            if line.strip().startswith("#"):
                continue
            for code, rx, msg in SECRET_RULES:
                if rx.search(line):
                    generic = code == "C6.secret_generic"
                    if generic and re.search(r"(?i)(example|dummy|placeholder|changeme|xxx|<|os\.environ|getenv)", line):
                        continue
                    hits.append(_Hit(code, msg, Severity.WARNING if generic else Severity.ERROR, p, n,
                                     _mask(line.strip())[:160], "secret",
                                     "MEDIUM" if generic else "HIGH", FIX[code]))
                    break
            else:
                hits += [_Hit(h.rule_id, f"High-entropy string {h.masked} (looks like a random key).",
                              Severity.WARNING, p, n, _mask(line.strip())[:160], "secret", "MEDIUM",
                              FIX["C6.secret_generic"])
                         for h in secrets.scan_lines(p, [(n, line)]) if h.kind == "entropy"]
    return hits


def _history_layer(subject: Subject, added: dict[str, dict[int, str]]) -> list[_Hit]:
    """Secrets added by an earlier commit of the PR and gone from the final diff (still in history)."""
    try:
        found = secrets.scan_range(subject.repo, subject.merge_base, subject.head_sha)
    except Exception as exc:  # noqa: BLE001 - history scan is best effort
        log.warning("history secret scan failed: %s", exc)
        return []
    final = {(h.path, h.masked) for p, lines in added.items() for h in secrets.scan_lines(p, lines.items())}
    hits, seen = [], set()
    for h in found:
        if (h.path, h.masked) in final or (h.path, h.masked) in seen:
            continue
        seen.add((h.path, h.masked))
        entropy = h.kind == "entropy"
        hits.append(_Hit(
            "C6.secret_history",
            f"{h.title} {h.masked} was added in commit {h.commit[:12]} and removed later; "
            "it is still in the git history.",
            Severity.WARNING if entropy else Severity.ERROR, h.path, h.line,
            f"{h.masked} (commit {h.commit[:12]})", "secret", "MEDIUM" if entropy else "HIGH",
            "Rotate the credential: deleting it in a later commit does not remove it from history."))
    return hits


_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:==\s*([\w.+-]+))?")


def _norm(n: str) -> str:
    return re.sub(r"[-_.]+", "-", n).lower()


def _deps_at(subject: Subject, commit: str) -> dict[str, str | None]:
    out: dict[str, str | None] = {}

    def add(spec: str) -> None:
        spec = spec.split("#", 1)[0].split(";", 1)[0].strip()
        if not spec or spec.startswith(("-", "git+", "http")):
            return
        m = _REQ.match(spec)
        if m:
            out[_norm(m.group(1))] = m.group(2)

    text = subject.read(commit, "pyproject.toml")
    if text:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
        proj = data.get("project", {})
        for spec in proj.get("dependencies", []):
            add(spec)
        for group in proj.get("optional-dependencies", {}).values():
            for spec in group:
                add(spec)
    names = git_text(["ls-tree", "-r", "--name-only", commit], subject.repo, check=False).splitlines()
    for n in names:
        base = PurePosixPath(n).name.lower()
        if base.startswith("requirements") and base.endswith((".txt", ".in")) and n.count("/") <= 1:
            for line in (subject.read(commit, n) or "").splitlines():
                add(line)
    return out


def _osv(queries: list[dict]) -> list[list[dict]] | None:
    if not queries:
        return []
    try:
        import httpx

        r = httpx.post("https://api.osv.dev/v1/querybatch", json={"queries": queries}, timeout=10)
        r.raise_for_status()
        return [res.get("vulns", []) for res in r.json().get("results", [])]
    except Exception as exc:  # noqa: BLE001 - offline must not break the check
        log.warning("OSV lookup failed: %s", exc)
        return None


def _manifests(subject: Subject, commit: str) -> list[str]:
    names = git_text(["ls-tree", "-r", "--name-only", commit], subject.repo, check=False).splitlines()
    reqs = [n for n in names if PurePosixPath(n).name.lower().startswith("requirements")
            and n.lower().endswith((".txt", ".in")) and n.count("/") <= 1]
    return [n for n in ("pyproject.toml",) if n in names] + sorted(reqs)


def _declared_at(subject: Subject, name: str, files: list[str]) -> tuple[str, int]:
    """(manifest path, line) where the PR head declares dependency `name`, so the finding
    points at real code. Falls back to the first manifest, line 0 (unknown)."""
    name_re = re.escape(name).replace(r"\-", "[-_.]")      # PEP 503: -, _ and . are equivalent
    pat = re.compile(r"""(^|["'\s])(""" + name_re + r""")\s*([<>=!~;\[,"']|$)""", re.I)
    for path in files:
        for n, text in enumerate((subject.read(subject.head_sha, path) or "").splitlines(), 1):
            if not text.lstrip().startswith("#") and pat.search(text):
                return path, n
    return (files[0] if files else "pyproject.toml"), 0


def _dep_layer(subject: Subject) -> tuple[list[_Hit], dict[str, object]]:
    head, base = _deps_at(subject, subject.head_sha), _deps_at(subject, subject.merge_base)
    new = {n: v for n, v in head.items() if n not in base or (v and v != base.get(n))}
    facts: dict[str, object] = {"deps_new_or_changed": len(new)}
    if not new:
        return [], facts
    files = _manifests(subject, subject.head_sha)
    where_of = {n: _declared_at(subject, n, files) for n in new}
    where = files[0] if files else "pyproject.toml"
    hits: list[_Hit] = []
    for n in new:
        if n not in POPULAR:
            close = difflib.get_close_matches(n, POPULAR, n=1, cutoff=0.85)
            if close:
                hits.append(_Hit("C6.typosquat", f"New dependency '{n}' is one letter away from the popular "
                                 f"'{close[0]}' (possible typosquat).", Severity.WARNING, *where_of[n], n,
                                 # exact name rule: small models misread "it's a typo" as harmless
                                 "dependency", "HIGH", FIX["C6.typosquat"]))
    names = list(new)
    queries = [{"package": {"name": n, "ecosystem": "PyPI"}, **({"version": new[n]} if new[n] else {})}
               for n in names]
    results = _osv(queries)
    if results is None:
        facts["osv"] = "offline"
        hits.append(_Hit("C6.osv_offline", "Could not reach osv.dev to check new dependencies for CVEs.",
                         Severity.INFO, where, 0, ", ".join(names)[:160], "dependency"))
        return hits, facts
    facts["osv"] = "ok"
    for n, vulns in zip(names, results, strict=False):
        mal = [v["id"] for v in vulns if v["id"].startswith("MAL-")]
        if mal:
            hits.append(_Hit("C6.malicious_dep", f"'{n}' is listed as a malicious package ({mal[0]}).",
                             Severity.ERROR, *where_of[n], n, "dependency", "HIGH", FIX["C6.malicious_dep"]))
        elif new[n] and vulns:
            ids = ", ".join(v["id"] for v in vulns[:4])
            hits.append(_Hit("C6.vuln_dep", f"'{n}=={new[n]}' has {len(vulns)} known vulnerabilities ({ids}).",
                             Severity.ERROR, *where_of[n], f"{n}=={new[n]}", "dependency", "HIGH",
                             FIX["C6.vuln_dep"] + f" https://osv.dev/vulnerability/{vulns[0]['id']}"))
    return hits, facts


def _ci_layer(added: dict[str, dict[int, str]]) -> list[_Hit]:
    hits = []
    for p, lines in added.items():
        if not (p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))):
            continue
        for n, line in lines.items():
            for code, rx, msg in WORKFLOW_RULES:
                if rx.search(line):
                    hits.append(_Hit(code, msg, Severity.WARNING, p, n, line.strip()[:160], "ci",
                                     "HIGH", FIX[code]))
    return hits


# ---------------------------------------------------------------- check
def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    added = added_lines(subject)
    n_lines = sum(len(v) for v in added.values())
    if not n_lines:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.SKIPPED,
                           summary="No added lines to scan.")
    code_hits, engine = _code_layer(subject, added)
    dep_hits, dep_facts = _dep_layer(subject)
    hits = (_secret_layer(added) + _history_layer(subject, added) + code_hits + dep_hits
            + _ci_layer(added))

    findings = [
        Finding(code=h.code, message=h.message, severity=h.severity, path=h.path, line=h.line or None,
                detail=json.dumps({"text": h.text, "layer": h.layer, "confidence": h.confidence,
                                   "level": h.level, "fix": h.fix}, ensure_ascii=False))
        for h in hits
    ]
    errors = [f for f in findings if f.severity is Severity.ERROR]
    warns = [f for f in findings if f.severity is Severity.WARNING]
    facts: dict[str, str | int | float | bool | None] = {
        "lines_scanned": n_lines, "engine": engine, "findings": len(findings),
        "blocking": len(errors), "warnings": len(warns),
        "needs_review": sum(1 for h in hits if h.severity is Severity.WARNING
                            and (h.confidence != "HIGH" or (h.layer == "code" and h.level != "HIGH"))),
        **{k: v for k, v in dep_facts.items() if isinstance(v, str | int)},
    }
    duration = round(time.perf_counter() - started, 3)
    if errors:
        status, summary = CheckStatus.FAIL, (
            f"{len(errors)} blocking security issue(s) introduced (secret / vulnerable or malicious "
            f"dependency); {len(warns)} warning(s).")
    elif warns:
        status, summary = CheckStatus.WARN, f"{len(warns)} new risky pattern(s) in {n_lines} added line(s)."
    else:
        status, summary = CheckStatus.PASS, f"No new security issues in {n_lines} added line(s) ({engine})."
    return CheckResult(check_id=CHECK_ID, name=NAME, status=status, summary=summary,
                       findings=findings, duration_seconds=duration, facts=facts)


def finding_detail(f: dict) -> dict:
    """Decode the JSON detail C6 stores on each finding (tolerates old plain-text details)."""
    try:
        d = json.loads(f.get("detail") or "{}")
        return d if isinstance(d, dict) else {"text": str(d)}
    except ValueError:
        return {"text": f.get("detail") or ""}


__all__ = ["CHECK_ID", "NAME", "CODE_RULES", "SECRET_RULES", "WORKFLOW_RULES", "run", "finding_detail"]
