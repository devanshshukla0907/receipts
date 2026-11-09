"""Security intelligence for findings: three kinds of retrieval, a risk score, SARIF.

Retrieval (RAG) is used three different ways, each answering a different question:

1. Threat-intel RAG  "Has this pattern been used in a real attack?"
   BM25 over a curated knowledge base of incidents and CWE entries (below).
   Pure Python, no embeddings or GPU: ~1 ms per query.
2. Code-context RAG  "What does the code around the finding do?"
   The lines around each finding at head (irtg.web.jury._context).
3. History RAG       "Is this normal for this file and this author?"
   git history of the file: how many people changed it before, whether the PR
   author ever touched it, when it last changed. Sensitive files changed by a
   first-time author raise risk.

The risk score is a transparent sum (severity x confidence x incident match x
file sensitivity x author novelty), capped at 100, so a moderator can see why a
PR is at the top of the queue.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from irtg.vcs import git_text

KB: list[dict[str, Any]] = [
    {"id": "php2shell-2026", "title": "PHP2Shell (CVE-2026-109618/109619), Oct 2026",
     "codes": ["C6.B307", "C7.php_backdoor", "C7.request_exec"],
     "text": "unauthenticated remote code execution php request handling memory allocator eval system "
             "shell_exec webshell backdoor patch immediately mass exploitation botnet",
     "lesson": "Request data must never reach an execution sink; patch runtimes fast.",
     "url": "https://www.cisa.gov/news-events/alerts/2026/10/21/critical-vulnerabilities-php-require-immediate-patching"},
    {"id": "litellm-oct-2026", "title": "LiteLLM 1.107.0 release pipeline compromise, Oct 2026",
     "codes": ["C7.harvest_exfil", "C6.secret", "C7.secret", "C7.oidc"],
     "text": "leaked master key in committed config file release pipeline hijacked pypi wheel docker image "
             "credential stealer cloud credentials ai api keys ssh keys",
     "lesson": "A committed secret can become a supply-chain compromise months later.",
     "url": "https://securitylabs.datadoghq.com/articles/litellm-compromised-pypi-docker/"},
    {"id": "litellm-trivy-mar-2026", "title": "LiteLLM via compromised Trivy GitHub Action, Mar 2026",
     "codes": ["C7.unpinned_action", "C7.pth", "C7.oidc"],
     "text": "compromised github action stole pypi publishing credentials backdoored package pth file runs "
             "at python startup credential stealer unpinned action tag",
     "lesson": "Pin actions to SHAs; .pth files run on every Python start.",
     "url": "https://letsdatascience.com/news/prompt-injection-drives-agentic-ai-supply-chain-compromise-3cefd772"},
    {"id": "mini-shai-hulud-2026", "title": "Mini Shai-Hulud npm/PyPI worm (CVE-2026-45321), May 2026",
     "codes": ["C7.harvest_exfil", "C7.install_hook", "C7.agent_config", "C7.exfil_endpoint"],
     "text": "self replicating worm install script harvest aws keys vault github npm tokens kubernetes "
             "persistence vs code claude code config exfiltration dns tunneling oidc token theft",
     "lesson": "Install hooks + credential reads + network = worm. Agent configs are persistence.",
     "url": "https://foresiet.com/blog/ai-cybersecurity-incidents-may-2026/"},
    {"id": "nx-console-2026", "title": "Nx Console VS Code extension poisoning (CVE-2026-48027), May 2026",
     "codes": ["C7.agent_config", "C7.binary"],
     "text": "editor extension auto update malicious release stolen contributor token payload hidden in "
             "orphan commit trusted repository",
     "lesson": "Code can hide in commits nobody reviews; check what actually ships.",
     "url": "https://foresiet.com/blog/ai-cybersecurity-incidents-may-2026/"},
    {"id": "clinejection-2026", "title": "Clinejection: prompt injection in issue titles, 2026",
     "codes": ["C7.prompt_injection", "C6.ci_injection"],
     "text": "prompt injection github issue title ai agent ci cd cache poisoning npm package unauthorized "
             "agent install ignore previous instructions",
     "lesson": "Any text an AI reads is an attack surface, including PR titles and comments.",
     "url": "https://labs.cloudsecurityalliance.org/"},
    {"id": "adv-comments-2026", "title": "Adversarial code comments vs LLM vulnerability detectors, 2026",
     "codes": ["C7.prompt_injection"],
     "text": "adversarial code comments mislead llm vulnerability detector claim safe intent documentation",
     "lesson": "LLM reviewers must not trust comments; we strip them and keep rules as ground truth.",
     "url": "https://arxiv.org/html/2607.24964"},
    {"id": "tj-actions-2025", "title": "tj-actions/changed-files tag hijack, Mar 2025",
     "codes": ["C7.unpinned_action", "C7.secrets_dump"],
     "text": "github action tag moved to malicious commit dumped ci secrets to logs thousands of repositories",
     "lesson": "Tags are mutable; only a full commit SHA is a pin.",
     "url": "https://github.com/advisories/GHSA-mrrh-fwg8-r2c3"},
    {"id": "xz-2024", "title": "xz-utils backdoor (CVE-2024-3094), 2024",
     "codes": ["C7.binary", "C7.build_change", "C7.obfuscated_exec", "C7.blob"],
     "text": "maintainer social engineering obfuscated payload binary test files build script m4 configure "
             "ssh backdoor years of trust",
     "lesson": "Binary test fixtures and build scripts deserve the strictest review.",
     "url": "https://nvd.nist.gov/vuln/detail/CVE-2024-3094"},
    {"id": "php-git-2021", "title": "php-src git server backdoor commits, 2021",
     "codes": ["C7.php_backdoor", "C7.impersonation", "C7.request_exec", "C7.native_eval"],
     "text": "malicious commits impersonating maintainers zerodium user agent header eval remote code "
             "execution php source",
     "lesson": "Verify who really authored a commit; require signed commits.",
     "url": "https://news-web.php.net/php.internals/113838"},
    {"id": "trojan-source-2021", "title": "Trojan Source (CVE-2021-42574)",
     "codes": ["C7.bidi", "C7.zero_width", "C7.homoglyph"],
     "text": "unicode bidirectional override invisible characters homoglyph code reads differently than "
             "it compiles",
     "lesson": "Reject invisible control characters in source.",
     "url": "https://trojansource.codes/"},
    {"id": "event-stream-2018", "title": "event-stream npm takeover, 2018",
     "codes": ["C6.typosquat", "C6.malicious_dep", "C7.blob"],
     "text": "new maintainer added dependency flatmap-stream encrypted payload stole bitcoin wallets",
     "lesson": "New dependencies from new maintainers need scrutiny.",
     "url": "https://github.com/dominictarr/event-stream/issues/116"},
    {"id": "cwe-89", "title": "CWE-89 SQL injection", "codes": ["C6.B608"],
     "text": "sql query built with string formatting concatenation user input", "lesson": "Use parameters.",
     "url": "https://cwe.mitre.org/data/definitions/89.html"},
    {"id": "cwe-78", "title": "CWE-78 OS command injection", "codes": ["C6.B602", "C6.B605", "C6.shell"],
     "text": "shell true subprocess os system command injection", "lesson": "Pass argument lists, no shell.",
     "url": "https://cwe.mitre.org/data/definitions/78.html"},
    {"id": "cwe-502", "title": "CWE-502 unsafe deserialisation", "codes": ["C6.B301", "C6.B506", "C6.pickle"],
     "text": "pickle loads yaml load marshal untrusted data deserialization code execution",
     "lesson": "Use json or yaml.safe_load.", "url": "https://cwe.mitre.org/data/definitions/502.html"},
    {"id": "cwe-377", "title": "CWE-377 insecure temporary file", "codes": ["C6.B108", "C6.B306", "C6.tempfile"],
     "text": "hardcoded tmp directory mktemp race condition symlink attack temporary file",
     "lesson": "Use tempfile.mkstemp / NamedTemporaryFile.", "url": "https://cwe.mitre.org/data/definitions/377.html"},
    {"id": "cwe-327", "title": "CWE-327 broken crypto / CWE-330 weak randomness",
     "codes": ["C6.B324", "C6.B303", "C6.B311", "C6.weak_hash"],
     "text": "md5 sha1 weak hash random module predictable token password hashing",
     "lesson": "Use hashlib.pbkdf2/argon2 for passwords and secrets.token_* for tokens.",
     "url": "https://cwe.mitre.org/data/definitions/327.html"},
    {"id": "cwe-295", "title": "CWE-295 / CWE-605 TLS off, bind to all interfaces",
     "codes": ["C6.B501", "C6.tls", "C6.B104", "C6.bind_all"],
     "text": "verify false certificate validation disabled bind 0.0.0.0 all interfaces exposed service",
     "lesson": "Keep TLS verification on; bind to localhost unless exposure is intended.",
     "url": "https://cwe.mitre.org/data/definitions/295.html"},
    {"id": "log4shell-2021", "title": "Log4Shell (CVE-2021-44228), Dec 2021",
     "codes": ["C8.java.jndi.lookup", "C8.taint.java.jndi", "C8.java.log4j.vulnerable", "C8.taint.java.log"],
     "text": "jndi lookup ldap attacker string logged log4j remote code execution java",
     "lesson": "Never let request data reach JNDI or a vulnerable logger.",
     "url": "https://nvd.nist.gov/vuln/detail/CVE-2021-44228"},
    {"id": "spring4shell-2022", "title": "Spring4Shell (CVE-2022-22965) / SpEL injection",
     "codes": ["C8.java.expr.spel-parse", "C8.taint.java.code", "C8.java.spring.mass-assignment"],
     "text": "spring data binding class loader expression language injection spel ognl rce",
     "lesson": "Bind requests to DTOs and never evaluate user expressions.",
     "url": "https://nvd.nist.gov/vuln/detail/CVE-2022-22965"},
    {"id": "equifax-2017", "title": "Equifax breach via Apache Struts OGNL injection (CVE-2017-5638)",
     "codes": ["C8.java.expr.spel-parse", "C8.taint.java.code"],
     "text": "struts ognl expression injection content-type header remote code execution 147 million records",
     "lesson": "Expression evaluation of headers is RCE; patch frameworks quickly.",
     "url": "https://nvd.nist.gov/vuln/detail/CVE-2017-5638"},
    {"id": "cwe-79", "title": "CWE-79 cross-site scripting", "codes": [],
     "text": "innerhtml document write dangerouslysetinnerhtml unescaped output xss",
     "lesson": "Encode output; use textContent or a sanitizer.", "url": "https://cwe.mitre.org/data/definitions/79.html"},
    {"id": "cwe-22", "title": "CWE-22 path traversal", "codes": [],
     "text": "file path from request dot dot slash zip slip read arbitrary file",
     "lesson": "Resolve paths under a fixed root.", "url": "https://cwe.mitre.org/data/definitions/22.html"},
    {"id": "cwe-918", "title": "CWE-918 SSRF (Capital One 2019)", "codes": [],
     "text": "server side request forgery fetch url from request cloud metadata 169.254.169.254",
     "lesson": "Allow-list outbound hosts; block metadata IPs.", "url": "https://cwe.mitre.org/data/definitions/918.html"},
    {"id": "cwe-601", "title": "CWE-601 open redirect", "codes": [],
     "text": "redirect to user supplied url phishing", "lesson": "Redirect only to known paths.",
     "url": "https://cwe.mitre.org/data/definitions/601.html"},
    {"id": "cwe-611", "title": "CWE-611 XML external entities (XXE)", "codes": [],
     "text": "xml parser external entity doctype file disclosure", "lesson": "Disable DTDs.",
     "url": "https://cwe.mitre.org/data/definitions/611.html"},
    {"id": "cwe-94", "title": "CWE-94/95 code injection", "codes": [],
     "text": "eval new function exec user input code injection", "lesson": "Never evaluate input.",
     "url": "https://cwe.mitre.org/data/definitions/94.html"},
    {"id": "cwe-1321", "title": "CWE-1321 prototype pollution (lodash CVE-2019-10744)", "codes": [],
     "text": "__proto__ constructor prototype merge deep assign object pollution",
     "lesson": "Block __proto__/constructor keys; use Map.", "url": "https://cwe.mitre.org/data/definitions/1321.html"},
    {"id": "cwe-347", "title": "CWE-347 JWT signature not verified", "codes": [],
     "text": "jwt decode without verify alg none forged token", "lesson": "Always verify with a pinned algorithm.",
     "url": "https://cwe.mitre.org/data/definitions/347.html"},
    {"id": "cwe-798", "title": "CWE-798 hard-coded credentials", "codes": ["C6.secret", "C6.secret_generic", "C6.B105"],
     "text": "hard coded password api key token committed to repository", "lesson": "Rotate and use a vault.",
     "url": "https://cwe.mitre.org/data/definitions/798.html"},
]

SENSITIVE = re.compile(r"(^|/)(\.github/|setup\.py$|pyproject\.toml$|requirements|package\.json$|"
                       r"Dockerfile|Makefile|.*\.pth$|conftest\.py$|.*auth.*|.*crypto.*|.*secur.*)", re.I)
SEV_POINTS = {"error": 30, "warning": 12, "info": 0}
CONF_MULT = {"HIGH": 1.0, "MEDIUM": 0.7, "LOW": 0.4}
LEVEL_MULT = {"CRITICAL": 2.0, "HIGH": 1.3, "MEDIUM": 0.8, "LOW": 0.4}       # C8 rule/flow severity

_TOKEN = re.compile(r"[a-z0-9_]+")


def _tok(text: str) -> list[str]:
    return _TOKEN.findall(text.lower().replace(".", " "))


class BM25:
    def __init__(self, docs: list[str], k1: float = 1.4, b: float = 0.75) -> None:
        self.docs = [_tok(d) for d in docs]
        self.k1, self.b = k1, b
        self.avg = sum(map(len, self.docs)) / max(1, len(self.docs))
        df = Counter(t for d in self.docs for t in set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: str) -> list[float]:
        q = _tok(query)
        out = []
        for d in self.docs:
            tf = Counter(d)
            s = 0.0
            for t in q:
                if t in tf:
                    s += self.idf[t] * tf[t] * (self.k1 + 1) / (tf[t] + self.k1 * (1 - self.b + self.b * len(d) / self.avg))
            out.append(s)
        return out


_INDEX = BM25([f"{k['title']} {k['text']} {' '.join(k['codes'])}" for k in KB])


def related_incidents(code: str, text: str, k: int = 2, cwe: str | None = None) -> list[dict[str, str]]:
    """Exact code match first, then the CWE, then BM25 over the finding text."""
    scores = _INDEX.scores(f"{code} {text} {cwe or ''}")

    def exact(i: int) -> bool:
        return code in KB[i]["codes"] or bool(cwe) and KB[i]["id"] == cwe.lower()

    ranked = sorted(range(len(KB)), key=lambda i: (not exact(i), -scores[i]))
    out = []
    for i in ranked[:k]:
        if exact(i) or (scores[i] > 6.0 and not any(exact(j) for j in range(len(KB)))):
            out.append({"id": KB[i]["id"], "title": KB[i]["title"], "lesson": KB[i]["lesson"], "url": KB[i]["url"],
                        "match": "rule" if exact(i) else f"bm25 {scores[i]:.1f}"})
    return out


def file_history(repo: str, commit: str, path: str, author_email: str | None) -> dict[str, Any]:
    if not path:
        return {}
    log = git_text(["log", "-n", "200", "--format=%ae\x1f%cI", commit, "--", path], repo, check=False)
    rows = [r.split("\x1f") for r in log.splitlines() if "\x1f" in r]
    authors = Counter(r[0] for r in rows)
    return {"prior_commits": len(rows), "prior_authors": len(authors),
            "last_change": rows[0][1][:10] if rows else None,
            "author_new_to_file": bool(author_email) and author_email not in authors,
            "sensitive": bool(SENSITIVE.search(path))}


def enrich(report: dict[str, Any], author_email: str | None = None, *,
           blob_base: str | None = None) -> dict[str, Any]:
    """Attach incidents + history + category + code location to every C6/C7/C8 finding,
    and compute the PR risk score. ``blob_base`` makes file:line a GitHub permalink."""
    from irtg.receipts.checks.security_scan import finding_detail
    from irtg.receipts.evidence import collect, group

    s = report.get("subject", {})
    repo, base = s.get("repo_path", "."), s.get("merge_base_sha", "HEAD")
    if author_email is None:
        author_email = git_text(["log", "-1", "--format=%ae", s.get("head_sha", "HEAD")], repo, check=False) or None
    located = iter(collect(report, base=blob_base))      # same order and filter as the loop below
    evidence_items: list[dict[str, Any]] = []
    items, total = [], 0.0
    for c in report.get("checks", []):
        if c["check_id"] not in ("C6", "C7", "C8"):
            continue
        for f in c.get("findings", []):
            if f["severity"] == "info":
                continue
            ev = next(located)
            evidence_items.append(ev)
            d = finding_detail(f)
            hist = file_history(repo, base, f.get("path") or "", author_email) if f.get("path") else {}
            inc = related_incidents(f["code"], f"{f['message']} {d.get('text', '')}", cwe=d.get("cwe"))
            pts = SEV_POINTS[f["severity"]] * CONF_MULT.get(d.get("confidence", "HIGH"), 1.0)
            pts *= LEVEL_MULT.get(d.get("level", "HIGH"), 1.0) if c["check_id"] == "C8" else 1.0
            reasons = [f"{f['severity']} ({d.get('confidence', 'HIGH')} confidence): {pts:.0f}"]
            if any(i["match"] == "rule" for i in inc):
                pts *= 1.3
                reasons.append("matches a real incident x1.3")
            if hist.get("sensitive"):
                pts *= 1.2
                reasons.append("sensitive file x1.2")
            if hist.get("author_new_to_file") and hist.get("prior_commits", 0) >= 3:
                pts *= 1.15
                reasons.append("author never touched this file x1.15")
            total += pts
            ev["points"], ev["incidents"] = round(pts, 1), inc
            items.append({"check": c["check_id"], "code": f["code"], "message": f["message"],
                          "severity": f["severity"], "path": f.get("path"), "line": ev["line"] or f.get("line"),
                          "text": d.get("text", ""), "fix": d.get("fix", ""), "confidence": d.get("confidence"),
                          "category": ev["category"], "category_label": ev["category_label"],
                          "cwe": ev["cwe"], "link": ev["link"], "snippet": ev["snippet"],
                          "incidents": inc, "history": hist, "points": round(pts, 1), "why": reasons})
    score = min(100, round(total))
    level = "critical" if score >= 60 else "high" if score >= 35 else "medium" if score >= 12 else \
        "low" if score > 0 else "none"
    items.sort(key=lambda x: -x["points"])
    return {"score": score, "level": level, "items": items, "author": author_email,
            "evidence": {**group(evidence_items), "blob_url": blob_base}}


def sarif(report: dict[str, Any], intel: dict[str, Any] | None = None) -> dict[str, Any]:
    """SARIF 2.1.0 so GitHub code scanning / any SAST dashboard can import the findings."""
    from irtg.receipts.models import TOOL_VERSION

    intel = intel or enrich(report)
    rules, results = {}, []
    level = {"error": "error", "warning": "warning", "info": "note"}
    for it in intel["items"]:
        rules.setdefault(it["code"], {"id": it["code"], "shortDescription": {"text": it["message"][:120]},
                                      "help": {"text": it["fix"] or it["message"]},
                                      "properties": {"tags": ["security", it["check"],
                                                              *([it["category_label"]] if it.get("category_label") else []),
                                                              *([it["cwe"]] if it.get("cwe") else [])]}})
        loc = {"physicalLocation": {"artifactLocation": {"uri": it["path"] or "."}}}
        if it["line"]:
            loc["physicalLocation"]["region"] = {"startLine": int(it["line"])}
        results.append({"ruleId": it["code"], "level": level[it["severity"]], "message": {"text": it["message"]},
                        "locations": [loc], "properties": {"riskPoints": it["points"],
                                                           "incidents": [i["id"] for i in it["incidents"]]}})
    return {"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0", "runs": [{
        "tool": {"driver": {"name": "Receipts", "version": TOOL_VERSION,
                            "informationUri": "https://github.com/devanshshukla0907/receipts",
                            "rules": list(rules.values())}},
        "results": results, "properties": {"riskScore": intel["score"], "riskLevel": intel["level"]}}]}
