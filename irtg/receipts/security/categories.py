"""Security risk categories: one plain-English bucket for every C6/C7/C8 finding code.

Findings come from four sources with four naming schemes (Bandit test ids, our C6/C7
pattern codes, YAML rule ids, taint sink kinds). Reviewers think in categories
("is there SQL injection?"), so every finding is mapped to exactly one category:

1. an exact code match (C6/C7 codes, Bandit ids),
2. for C8, the CWE (most precise), then the rule id's category segment
   (except ``ci`` and ``agent`` rules, whose segment wins over the CWE),
3. otherwise "Other risky patterns".

Pure data + one function; no I/O. Order of ``CATEGORIES`` is the display order
(worst kinds of bug first).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Category:
    key: str
    label: str
    description: str


CATEGORIES: tuple[Category, ...] = (
    Category("sql_injection", "SQL / NoSQL injection",
             "User input is pasted into a database query, so an attacker can read or change any data."),
    Category("command_injection", "Command injection",
             "Input reaches a shell or process call, so an attacker can run commands on the server."),
    Category("code_injection", "Code injection (eval / exec)",
             "Text is executed as code, so whoever controls the text controls the program."),
    Category("secrets", "Secrets & hard-coded credentials",
             "Passwords, tokens or keys are written into the code, where anyone with the repo can use them."),
    Category("supply_chain", "Supply-chain attack & backdoors",
             "Code that steals credentials, phones home, runs on install, or tampers with builds."),
    Category("hidden_code", "Hidden code & prompt injection",
             "Invisible characters or instructions aimed at AI tools make the code look different than it runs."),
    Category("dependencies", "Vulnerable or fake dependencies",
             "A new package has known CVEs, is malicious, or is a typo of a popular name."),
    Category("deserialization", "Unsafe deserialization",
             "Loading untrusted pickled/YAML/serialized data can execute code."),
    Category("xss", "Cross-site scripting (XSS)",
             "Input is written into a web page unescaped, so an attacker can run script in users' browsers."),
    Category("path_file", "Path traversal & unsafe files",
             "Input chooses a file path, or files are created in shared/predictable places."),
    Category("ssrf_redirect", "SSRF & open redirect",
             "Input chooses a URL the server fetches or redirects to."),
    Category("other_injection", "Other injection (LDAP, XPath, XXE, template, expression)",
             "Input reaches another interpreter: directory queries, XML parsers, templates, expression languages."),
    Category("crypto", "Weak cryptography & TLS",
             "Broken hashes or ciphers, predictable randomness, or certificate checks turned off."),
    Category("ci_cd", "CI/CD pipeline",
             "Workflow settings that let a PR run with secrets, write access or unpinned third-party code."),
    Category("dos_validation", "Denial of service & unvalidated input",
             "Input is trusted without checks, or can make the server hang (e.g. catastrophic regex backtracking)."),
    Category("config", "Insecure configuration & access control",
             "Debug mode, listening on all interfaces, weak cookies/CORS, excessive permissions."),
    Category("other", "Other risky patterns", "Risky code that does not fit the categories above."),
)
BY_KEY: dict[str, Category] = {c.key: c for c in CATEGORIES}
ORDER: dict[str, int] = {c.key: i for i, c in enumerate(CATEGORIES)}

# ---------------------------------------------------------------- exact finding codes (C6, C7)
_CODE: dict[str, str] = {
    # C6 built-in fallbacks (used when Bandit is missing)
    "C6.eval": "code_injection", "C6.shell": "command_injection", "C6.pickle": "deserialization",
    "C6.yaml": "deserialization", "C6.tls": "crypto", "C6.weak_hash": "crypto", "C6.tempfile": "path_file",
    "C6.bind_all": "config",
    # C6 secrets, dependencies, CI
    "C6.secret": "secrets", "C6.secret_generic": "secrets", "C6.secret_entropy": "secrets",
    "C6.secret_history": "secrets",
    "C6.vuln_dep": "dependencies", "C6.malicious_dep": "dependencies", "C6.typosquat": "dependencies",
    "C6.osv_offline": "dependencies",
    "C6.ci_prt": "ci_cd", "C6.ci_injection": "ci_cd", "C6.ci_curl_sh": "ci_cd", "C6.ci_perms": "ci_cd",
    # C7 supply chain
    "C7.bidi": "hidden_code", "C7.zero_width": "hidden_code", "C7.homoglyph": "hidden_code",
    "C7.prompt_injection": "hidden_code",
    "C7.agent_config": "supply_chain", "C7.pth": "supply_chain", "C7.install_hook": "supply_chain",
    "C7.harvest_exfil": "supply_chain", "C7.exfil_endpoint": "supply_chain",
    "C7.obfuscated_exec": "supply_chain", "C7.php_backdoor": "supply_chain", "C7.blob": "supply_chain",
    "C7.binary": "supply_chain", "C7.build_change": "supply_chain", "C7.impersonation": "supply_chain",
    "C7.request_exec": "code_injection", "C7.native_eval": "code_injection",
    "C7.unpinned_action": "ci_cd", "C7.oidc": "ci_cd", "C7.secrets_dump": "ci_cd",
}

# Bandit test ids (C6.Bxxx). https://bandit.readthedocs.io/en/latest/plugins/
_BANDIT: dict[str, str] = {
    "B608": "sql_injection", "B610": "sql_injection", "B611": "sql_injection",
    **dict.fromkeys(("B601", "B602", "B603", "B604", "B605", "B606", "B607", "B609"), "command_injection"),
    "B102": "code_injection", "B307": "code_injection",
    **dict.fromkeys(("B105", "B106", "B107"), "secrets"),
    **dict.fromkeys(("B301", "B302", "B506"), "deserialization"),
    **dict.fromkeys(("B303", "B304", "B305", "B311", "B324", "B501", "B502", "B503", "B504", "B505",
                     "B507"), "crypto"),
    **dict.fromkeys(("B108", "B306", "B103"), "path_file"),
    **dict.fromkeys(("B104", "B201", "B202"), "config"),
    "B310": "ssrf_redirect",
    **dict.fromkeys(("B313", "B314", "B315", "B316", "B317", "B318", "B319", "B320"), "other_injection"),
    **dict.fromkeys(("B701", "B702", "B703", "B704"), "xss"),
    "B613": "hidden_code",
}

# ---------------------------------------------------------------- C8: CWE first, then the rule-id segment
_CWE: dict[str, str] = {
    **dict.fromkeys(("89", "943", "564"), "sql_injection"),
    **dict.fromkeys(("78", "77", "88"), "command_injection"),
    **dict.fromkeys(("94", "95", "96", "470"), "code_injection"),
    **dict.fromkeys(("798", "259", "321", "522", "312", "256"), "secrets"),
    **dict.fromkeys(("494", "506", "829", "912"), "supply_chain"),
    **dict.fromkeys(("1104", "1395", "937"), "dependencies"),
    "502": "deserialization",
    **dict.fromkeys(("79", "80", "116"), "xss"),
    **dict.fromkeys(("22", "23", "73", "377", "379", "98", "434"), "path_file"),
    **dict.fromkeys(("918", "601"), "ssrf_redirect"),
    **dict.fromkeys(("90", "643", "611", "776", "1336", "917", "74", "1321", "113"), "other_injection"),
    **dict.fromkeys(("327", "326", "328", "329", "330", "338", "295", "297", "347", "319", "311", "208",
                     "916", "760"), "crypto"),
    **dict.fromkeys(("1333", "400", "20", "1284", "770", "834"), "dos_validation"),
    **dict.fromkeys(("250", "269", "284", "285", "732", "614", "1004", "942", "346", "352", "489", "16",
                     "1188", "200", "209", "548", "538", "668", "922", "915", "693", "345", "532", "306",
                     "287", "862", "863"), "config"),
}
_SEGMENT: dict[str, str] = {
    "sql": "sql_injection", "nosql": "sql_injection",
    "cmd": "command_injection", "command": "command_injection",
    "exec": "code_injection", "code": "code_injection", "reflection": "code_injection",
    "secret": "secrets", "secrets": "secrets",
    "supply": "supply_chain",
    "deser": "deserialization", "deserialization": "deserialization",
    "xss": "xss",
    "path": "path_file", "file": "path_file",
    "ssrf": "ssrf_redirect", "redirect": "ssrf_redirect",
    "ldap": "other_injection", "xpath": "other_injection", "xxe": "other_injection", "xml": "other_injection",
    "template": "other_injection", "expr": "other_injection", "expression": "other_injection",
    "jndi": "other_injection", "log4j": "other_injection", "proto": "other_injection",
    "regex": "dos_validation",
    "crypto": "crypto", "tls": "crypto", "random": "crypto", "jwt": "crypto",
    "debug": "config", "cookie": "config", "cors": "config", "auth": "config", "docker": "config",
    "k8s": "config", "tf": "config", "nginx": "config", "storage": "config", "mass-assignment": "config",
    "log": "config", "exception": "config", "msg": "config",
    "ci": "ci_cd", "agent": "hidden_code",
}
# Segments that decide the category before the CWE does (a CI rule about command
# injection is still a CI/CD finding; an MCP shell command is still agent config).
_SEGMENT_FIRST = frozenset({"ci", "agent"})


def _cwe_number(cwe: str | None) -> str:
    return (cwe or "").upper().removeprefix("CWE-").strip()


def categorize(code: str, cwe: str | None = None) -> Category:
    """The category for one finding code (e.g. ``C6.B608``, ``C8.taint.python.sql``)."""
    if code in _CODE:
        return BY_KEY[_CODE[code]]
    if code.startswith("C6.B") and code[3:] in _BANDIT:
        return BY_KEY[_BANDIT[code[3:]]]
    if code.startswith("C8.") and (parts := code[3:].split("."))[0] != "taint" and len(parts) > 1 \
            and parts[1] in _SEGMENT_FIRST:
        return BY_KEY[_SEGMENT[parts[1]]]
    if (n := _cwe_number(cwe)) in _CWE:
        return BY_KEY[_CWE[n]]
    if code.startswith("C8."):
        parts = code[3:].split(".")
        segment = parts[2] if parts[0] == "taint" and len(parts) > 2 else (parts[1] if len(parts) > 1 else "")
        if segment in _SEGMENT:
            return BY_KEY[_SEGMENT[segment]]
    return BY_KEY["other"]


__all__ = ["BY_KEY", "CATEGORIES", "ORDER", "Category", "categorize"]
