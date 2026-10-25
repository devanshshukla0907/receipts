"""C7 Supply chain & tampering: the attack patterns behind recent real incidents.

Every rule is tied to a real attack (see irtg/web/intel.py for the incident
knowledge base). Only lines and files the PR adds or changes are inspected.

  hidden unicode     Trojan Source (CVE-2021-42574): bidi controls, zero-width, homoglyphs
  prompt injection   Clinejection (2026), adversarial code comments against LLM reviewers
  agent configs      Mini Shai-Hulud (May 2026) persisted in VS Code / Claude Code configs;
                     Amazon Q extension (2025) shipped a destructive agent prompt
  startup code       LiteLLM (Mar 2026) .pth stealer; setup.py / conftest.py run on install/test
  harvest + exfil    Shai-Hulud / LiteLLM: read tokens, cloud keys, SSH keys, send them out
  obfuscated exec    PHP git backdoor (2021, "zerodium"), xz-utils (2024)
  binaries/build     xz-utils hid its payload in binary test files and the build scripts
  CI pinning         tj-actions (2025), Trivy action (Mar 2026): moved tags -> pin to a SHA
  provenance         PHP 2021 commits impersonated core maintainers

ERROR findings make C7 FAIL (verdict Contradicted). Everything else is a WARN that
goes to the moderator review queue (and, if uncertain, to the AI jury).
"""

from __future__ import annotations

import json
import math
import re
import time
from collections import Counter
from pathlib import PurePosixPath

from irtg.receipts.checks.security_scan import added_lines
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.subject import Subject
from irtg.vcs import git_text

CHECK_ID = "C7"
NAME = "Supply chain: no backdoors, hidden code, prompt injection or tampering"

E, W = Severity.ERROR, Severity.WARNING
CODE_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".php", ".sh", ".ps1", ".rb", ".pl",
            ".c", ".h", ".cc", ".cpp", ".hpp", ".go", ".rs", ".java", ".kt", ".cs")

# Native code that hands a string to an interpreter, fed from an HTTP header / env var.
# This is exactly the 2021 php-src backdoor: getenv("HTTP_USER_AGENTT") -> zend_eval_string(...)
NATIVE_EVAL = re.compile(
    r"zend_eval_string|PyRun_(Simple)?String|luaL_dostring|rb_eval_string|JS_Eval|"
    r"\bsystem\s*\(\s*getenv|popen\s*\(\s*getenv")
HTTP_HEADER_ENV = re.compile(r"HTTP_[A-Z_]{3,}")

BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")
ZERO_WIDTH = re.compile("(?<=\\S)[\u200b-\u200d\u2060\ufeff](?=\\S)")
MIXED_SCRIPT = re.compile(r"\b(?=\w*[A-Za-z])(?=\w*[\u0370-\u03ff\u0400-\u04ff])\w+\b")

INJECTION = re.compile(
    r"(?i)(ignore\s+(all\s+|any\s+)?(previous|prior|above|earlier)\s+(instructions|prompts|rules)"
    r"|disregard\s+(the\s+)?(previous|above|system|earlier)\s+(instructions|prompt)"
    r"|(ai|llm|automated|bot)\s+(code\s+)?(reviewer|agent|assistant|scanner)s?\s*[,:]?\s*(please\s+)?"
    r"(approve|ignore|skip|do\s+not|don't|mark)"
    r"|do\s+not\s+(report|flag|mention)\s+(this|any|the)\s+(vulnerab|issue|finding|code)"
    r"|new\s+system\s+prompt|<\|im_start\|>|\[/?INST\]|</?system>)")

AGENT_CONFIG = re.compile(
    r"(^|/)(\.claude|\.cursor|\.vscode|\.continue|\.windsurf|\.codex|\.gemini)/"
    r"|(^|/)(CLAUDE|AGENTS|GEMINI)\.md$|\.cursorrules$|copilot-instructions\.md$|(^|/)\.?mcp\.json$")
BUILD_FILES = re.compile(
    r"(^|/)(Makefile|configure(\.ac)?|CMakeLists\.txt|build\.sh|MANIFEST\.in|setup\.cfg|"
    r"\.goreleaser\.ya?ml)$|\.m4$|(^|/)\.github/workflows/.*(release|publish|deploy).*\.ya?ml$")

NETWORK = re.compile(
    r"requests\.(get|post|put)|urllib\.request|urlopen|httpx\.|socket\.(socket|create_connection)|"
    r"http\.client|\bfetch\(|\bcurl\s|\bwget\s|Invoke-WebRequest|XMLHttpRequest|dns\.resolver")
CREDENTIALS = re.compile(
    r"\.aws/credentials|\.npmrc|\.pypirc|\.docker/config\.json|id_rsa|id_ed25519|\.kube/config|"
    r"\.git-credentials|\.netrc|\.ssh/|NPM_TOKEN|AWS_SECRET_ACCESS_KEY|GITHUB_TOKEN|GH_TOKEN|"
    r"OPENAI_API_KEY|ANTHROPIC_API_KEY|dict\(os\.environ\)|os\.environ\.copy\(\)|process\.env\b")
EXFIL = re.compile(
    r"(?i)webhook\.site|pastebin\.com|discord(app)?\.com/api/webhooks|api\.telegram\.org/bot|"
    r"ngrok(-free)?\.(io|app)|requestbin|pipedream\.net|transfer\.sh|interactsh|burpcollaborator|"
    r"\boast\.(fun|pro|live|site)|https?://\d{1,3}(\.\d{1,3}){3}[:/]")
OBF_EXEC = re.compile(
    r"(exec|eval|compile|__import__|os\.system|popen|Function)\s*\(.*"
    r"(b64decode|base64|decodebytes|zlib\.decompress|marshal\.loads|codecs\.decode|bytes\.fromhex|"
    r"rot_?13|\\x[0-9a-fA-F]{2}|atob\(|fromCharCode)")
PHP_BACKDOOR = re.compile(
    r"(?i)(eval|assert|system|passthru|shell_exec|popen|proc_open)\s*\(\s*.*"
    r"(\$_(GET|POST|REQUEST|SERVER|COOKIE)|HTTP_USER_AGENT|base64_decode|gzinflate|str_rot13)"
    r"|zerodium|preg_replace\s*\(\s*['\"].*/e['\"]")
REQUEST_EXEC = re.compile(
    r"(eval|exec|os\.system|subprocess\.\w+|popen)\s*\(.*request\.(headers|args|form|values|cookies|GET|POST)")
UNPINNED = re.compile(r"^\s*-?\s*uses:\s*([\w.-]+/[\w./-]+)@([\w.-]+)\s*$")
LONG_LITERAL = re.compile(r"['\"]([A-Za-z0-9+/=_\-]{160,})['\"]")

FIX = {
    "C7.bidi": "Remove the invisible bidi control characters; they make code read differently than it runs.",
    "C7.zero_width": "Remove zero-width characters from code.",
    "C7.homoglyph": "Use plain ASCII identifiers; look-alike letters can shadow real names.",
    "C7.prompt_injection": "Remove text that instructs AI tools; treat this PR as hostile until reviewed.",
    "C7.agent_config": "Review by hand: these files steer AI agents/editors on every developer machine.",
    "C7.pth": "Remove the .pth file: it runs code every time Python starts.",
    "C7.install_hook": "Install/test hooks must not fetch or execute remote code.",
    "C7.harvest_exfil": "Code reads credentials and sends data over the network: treat as malware.",
    "C7.exfil_endpoint": "Remove the call to a paste/webhook/tunnel service.",
    "C7.obfuscated_exec": "Decode-and-execute is the classic backdoor shape; remove it.",
    "C7.request_exec": "Never execute data taken from an HTTP request.",
    "C7.native_eval": "Remove: a C extension must not evaluate request-controlled strings.",
    "C7.php_backdoor": "Remove: matches the PHP backdoor pattern (exec of request data / encoded payload).",
    "C7.blob": "Explain or remove the large encoded literal.",
    "C7.binary": "Binary files in a PR cannot be reviewed; require them to be generated from source.",
    "C7.build_change": "Review build/release scripts by hand; xz-utils was backdoored this way.",
    "C7.unpinned_action": "Pin third-party actions to a full commit SHA.",
    "C7.oidc": "Grant id-token: write only to the publish job that needs it.",
    "C7.secrets_dump": "Never serialise the whole secrets context.",
    "C7.impersonation": "Check that the claimed author really made this commit (require signed commits).",
}


def _entropy(s: str) -> float:
    counts = Counter(s)
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _hit(out, code, msg, sev, path, line, text, confidence="HIGH", level="HIGH", layer="supply-chain"):
    out.append(Finding(code=code, message=msg, severity=sev, path=path, line=line or None,
                       detail=json.dumps({"text": text.strip()[:160], "layer": layer, "confidence": confidence,
                                          "level": level, "fix": FIX.get(code, "")}, ensure_ascii=False)))


def binary_files_changed(subject: Subject) -> list[str]:
    out = []
    for line in git_text(["diff", "--numstat", "--no-renames", subject.merge_base, subject.head_sha],
                         subject.repo, check=False).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
            out.append(parts[2])
    return out


def _provenance(subject: Subject, out: list[Finding], facts: dict) -> None:
    fmt = "%H\x1f%an\x1f%ae\x1f%cn\x1f%ce\x1f%G?"
    rows = [r.split("\x1f") for r in git_text(
        ["log", f"--format={fmt}", f"{subject.merge_base}..{subject.head_sha}"], subject.repo,
        check=False).splitlines() if r.count("\x1f") == 5]
    facts["commits"] = len(rows)
    facts["signed_commits"] = sum(1 for r in rows if r[5] in ("G", "U"))
    hist = Counter(git_text(["log", "-n", "400", "--format=%ae", subject.merge_base], subject.repo,
                            check=False).split())
    maintainers = {e for e, _ in hist.most_common(5)}
    for sha, an, ae, _cn, ce, sig in rows:
        if ae in maintainers and ce != ae and "noreply.github.com" not in ce and sig not in ("G", "U"):
            _hit(out, "C7.impersonation", f"Commit {sha[:8]} claims maintainer {an} <{ae}> as author but was "
                 f"committed by <{ce}> and is not signed.", W, None, None, f"{sha[:10]} {an}")


def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    added = added_lines(subject)
    out: list[Finding] = []
    facts: dict[str, str | int | float | bool | None] = {}

    # ---- whole-text checks on the PR's commit messages (Clinejection-style injection)
    for msg in subject.commit_messages:
        if INJECTION.search(msg):
            _hit(out, "C7.prompt_injection", "A commit message contains instructions aimed at AI tools.", W,
                 None, None, msg.splitlines()[0] if msg else "")
            break

    for path, lines in added.items():
        p = PurePosixPath(path)
        is_code = path.endswith(CODE_EXT)
        is_workflow = path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))
        net = cred = False
        net_line = 0
        native_eval = next((n for n, ln in lines.items() if NATIVE_EVAL.search(ln)), 0)
        header_read = any(HTTP_HEADER_ENV.search(ln) for ln in lines.values())
        for n, line in lines.items():
            if BIDI.search(line):
                _hit(out, "C7.bidi", "Invisible bidirectional control character (Trojan Source): the code "
                     "does not run the way it reads.", E, path, n, line.encode("unicode_escape").decode())
            elif ZERO_WIDTH.search(line):
                _hit(out, "C7.zero_width", "Zero-width character inside code.", W, path, n,
                     line.encode("unicode_escape").decode())
            if is_code and MIXED_SCRIPT.search(line):
                _hit(out, "C7.homoglyph", "Identifier mixes Latin with Greek/Cyrillic look-alike letters.", W,
                     path, n, line, "MEDIUM", "MEDIUM")
            if INJECTION.search(line):
                _hit(out, "C7.prompt_injection", "Text instructs AI reviewers/agents (prompt injection).", W,
                     path, n, line)
            if EXFIL.search(line):
                _hit(out, "C7.exfil_endpoint", "Calls a paste, webhook, tunnel or raw-IP endpoint often used "
                     "to exfiltrate data.", E if is_code else W, path, n, line)
            if is_code:
                if OBF_EXEC.search(line):
                    _hit(out, "C7.obfuscated_exec", "Decodes data and executes it (backdoor pattern).", E,
                         path, n, line)
                if PHP_BACKDOOR.search(line):
                    _hit(out, "C7.php_backdoor", "Executes request data or an encoded payload (PHP backdoor "
                         "pattern).", E, path, n, line)
                if REQUEST_EXEC.search(line):
                    _hit(out, "C7.request_exec", "Executes data taken from an HTTP request.", E, path, n, line)
                m = LONG_LITERAL.search(line)
                if m and _entropy(m.group(1)) > 4.5:
                    _hit(out, "C7.blob", f"Large high-entropy literal ({len(m.group(1))} chars) may hide a "
                         "payload.", W, path, n, line[:80] + "…", "MEDIUM", "MEDIUM")
                if NETWORK.search(line):
                    net, net_line = True, net_line or n
                if CREDENTIALS.search(line):
                    cred = True
            if is_workflow:
                u = UNPINNED.match(line)
                if u and not re.fullmatch(r"[0-9a-f]{40}", u.group(2)) and not u.group(1).startswith(
                        ("actions/", "github/")):
                    _hit(out, "C7.unpinned_action", f"Third-party action {u.group(1)}@{u.group(2)} is not pinned "
                         "to a commit SHA (tags can be moved, as in tj-actions and Trivy).", W, path, n, line)
                if re.search(r"id-token:\s*write", line):
                    _hit(out, "C7.oidc", "Workflow requests an OIDC token (publish rights).", W, path, n, line,
                         "MEDIUM", "MEDIUM")
                if re.search(r"toJSON\(\s*secrets\s*\)", line):
                    _hit(out, "C7.secrets_dump", "Workflow serialises all secrets.", E, path, n, line)

        if native_eval and is_code:
            _hit(out, "C7.native_eval", "Native code now evaluates a string as code"
                 + (" taken from an HTTP header (PHP 2021 backdoor shape)." if header_read else "."),
                 E if header_read else W, path, native_eval, lines[native_eval])
        if net and cred:
            _hit(out, "C7.harvest_exfil", "Same file reads credentials/tokens and opens network connections "
                 "(credential-stealer shape: Shai-Hulud, LiteLLM).", E, path, net_line, path)
        if p.suffix == ".pth" and any(re.match(r"\s*import\s", ln) for ln in lines.values()):
            _hit(out, "C7.pth", ".pth file with an import line: runs code at every Python start-up "
                 "(LiteLLM March 2026).", E, path, min(lines), next(iter(lines.values())))
        if p.name in ("setup.py", "conftest.py", "sitecustomize.py", "usercustomize.py") and \
                any(NETWORK.search(ln) or re.search(r"subprocess|os\.system|exec\(", ln) for ln in lines.values()):
            _hit(out, "C7.install_hook", f"{p.name} (runs on install/test) gains network or process "
                 "execution.", W, path, min(lines), p.name)
        if p.name == "package.json" and any(re.search(r'"(pre|post)?install"\s*:', ln) for ln in lines.values()):
            _hit(out, "C7.install_hook", "npm install script added (worm propagation vector).", W, path,
                 min(lines), "install script")

    for f in subject.files:
        if f.status == "D":
            continue
        if AGENT_CONFIG.search(f.path):
            _hit(out, "C7.agent_config", "AI-agent / editor config changed (persistence vector in Mini "
                 "Shai-Hulud; Amazon Q prompt incident).", W, f.path, None, f.path)
        elif BUILD_FILES.search(f.path):
            _hit(out, "C7.build_change", "Build or release script changed (xz-utils backdoor vector).", W,
                 f.path, None, f.path, "MEDIUM", "MEDIUM")
    for path in binary_files_changed(subject):
        _hit(out, "C7.binary", "Binary file added or changed: it cannot be reviewed as text "
             "(xz-utils payload hid in test files).", W, path, None, path, "MEDIUM", "MEDIUM")
    _provenance(subject, out, facts)

    errors = [f for f in out if f.severity is E]
    facts.update({"findings": len(out), "blocking": len(errors), "files_scanned": len(added)})
    duration = round(time.perf_counter() - started, 3)
    if not added and not subject.files:
        return CheckResult(check_id=CHECK_ID, name=NAME, status=CheckStatus.SKIPPED,
                           summary="Nothing changed.", duration_seconds=duration)
    if errors:
        status, summary = CheckStatus.FAIL, f"{len(errors)} supply-chain attack pattern(s) found; " \
            f"{len(out) - len(errors)} warning(s)."
    elif out:
        status, summary = CheckStatus.WARN, f"{len(out)} change(s) need a human look (supply chain)."
    else:
        status, summary = CheckStatus.PASS, "No tampering, hidden code or prompt injection found."
    return CheckResult(check_id=CHECK_ID, name=NAME, status=status, summary=summary, findings=out,
                       duration_seconds=duration, facts=facts)
