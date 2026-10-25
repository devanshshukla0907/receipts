"""Taint specifications: where untrusted data comes from and where it must not go.

* source     produces attacker-controlled data (request params, argv, env, DOM)
* sink       is dangerous with such data (SQL, shell, eval, file paths, URLs)
* sanitizer  makes data safe for a sink (int(), shlex.quote, encodeURIComponent)

Sink patterns are matched against the dotted callee text, e.g.
``request.args.get`` or ``response.getWriter().println``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Sink:
    kind: str                         # sql | command | code | path | ssrf | deserialization | xss | ...
    cwe: str
    pattern: re.Pattern[str]
    title: str
    fix: str
    severity: str = "high"
    args: tuple[int, ...] | None = None   # argument positions that matter; None = any argument
    requires_shell: bool = False          # Python subprocess: only with shell=True


def sink(kind: str, cwe: str, pattern: str, title: str, fix: str, severity: str = "high", *,
         args: tuple[int, ...] | None = None, requires_shell: bool = False) -> Sink:
    return Sink(kind, cwe, re.compile(pattern), title, fix, severity, args, requires_shell)


# ============================================================== Python
PY_SOURCES = re.compile(
    r"^(flask\.)?request\.(args|form|values|files|json|data|cookies|headers|get_json|get_data|"
    r"query_params|path_params|GET|POST|body|COOKIES|META|FILES|query|stream)\b"
    r"|^(input|raw_input)$|^sys\.argv\b|^os\.environ\b|^os\.getenv$"
    r"|^self\.request\.(GET|POST|body|data|query_params)\b")
PY_ROUTE_DECORATOR = re.compile(r"\.(route|get|post|put|patch|delete|api_route|websocket)$")
PY_SANITIZERS = re.compile(
    r"^(int|float|bool|len|abs|round|ord|uuid\.UUID|UUID|ipaddress\.\w+|shlex\.quote|pipes\.quote|"
    r"html\.escape|escape|markupsafe\.escape|bleach\.clean|os\.path\.basename|secure_filename|"
    r"werkzeug\.utils\.secure_filename|urllib\.parse\.quote(_plus)?|re\.escape|safe_join|"
    r"\w*(validate|sanitize|sanitise|clean)\w*)$")

PY_SINKS: tuple[Sink, ...] = (
    sink("command", "CWE-78", r"^(os\.(system|popen)|subprocess\.(getoutput|getstatusoutput))$",
         "OS command injection", "Pass an argument list to subprocess.run without a shell.", "critical"),
    sink("command", "CWE-78", r"^subprocess\.(run|call|check_call|check_output|Popen)$",
         "OS command injection (shell=True)", "Remove shell=True and pass a list.", "critical",
         args=(0,), requires_shell=True),
    sink("code", "CWE-94", r"^(eval|exec|compile)$", "Code injection", "Never evaluate input; parse it.",
         "critical", args=(0,)),
    sink("sql", "CWE-89", r"\.(execute|executemany|executescript)$|^(text|sqlalchemy\.text)$|\.raw$",
         "SQL injection", "Use placeholders and pass values as a separate argument.", "critical", args=(0,)),
    sink("path", "CWE-22", r"^(open|io\.open|os\.(remove|unlink|rmdir|rename|makedirs|listdir)|"
         r"shutil\.(rmtree|copy|copyfile|move)|send_file|send_from_directory|FileResponse)$",
         "Path traversal", "Resolve under a fixed base directory and reject '..'.", args=(0,)),
    sink("ssrf", "CWE-918", r"^(requests\.(get|post|put|patch|delete|head|request)|"
         r"httpx\.(get|post|put|request)|urllib\.request\.urlopen|urlopen)$",
         "Server-side request forgery", "Validate the URL host against an allow-list.", args=(0,)),
    sink("deserialization", "CWE-502", r"^(pickle\.loads?|marshal\.loads?|yaml\.load|yaml\.unsafe_load|"
         r"dill\.loads?|jsonpickle\.decode)$", "Unsafe deserialisation", "Use json or yaml.safe_load.",
         "critical", args=(0,)),
    sink("template", "CWE-1336", r"^(render_template_string|jinja2\.Template|Template)$",
         "Server-side template injection", "Render a fixed template and pass values as variables.",
         "critical", args=(0,)),
    sink("redirect", "CWE-601", r"^(redirect|HttpResponseRedirect|RedirectResponse)$", "Open redirect",
         "Redirect only to relative paths or an allow-list.", "medium", args=(0,)),
    sink("xss", "CWE-79", r"^(Markup|mark_safe|HttpResponse)$", "Cross-site scripting",
         "Escape output or let the template engine escape it.", "medium", args=(0,)),
    sink("ldap", "CWE-90", r"\.search_s$", "LDAP injection", "Escape filter values.", args=(2,)),
)

# ============================================================== JavaScript / TypeScript
JS_SOURCES = re.compile(
    r"\breq(uest)?\.(query|body|params|headers|cookies|files|url|originalUrl|path)\b|"
    r"\bctx\.(query|params|headers|request\.body)\b|"
    r"\b(window\.|document\.)?location\.(search|hash|href|pathname)\b|\bdocument\.(cookie|referrer|URL)\b|"
    r"\bprocess\.argv\b|\b(event|e|evt|msg)\.data\b|\blocalStorage\.getItem\b|\.target\.value\b")
JS_SANITIZERS = re.compile(
    r"\b(encodeURIComponent|encodeURI|DOMPurify\.sanitize|sanitize\w*|escape\w*|validator\.\w+|"
    r"parseInt|parseFloat|Number|Boolean|path\.basename|he\.encode|_\.escape|validate\w*)\s*\(")
JS_SINKS: tuple[Sink, ...] = (
    sink("code", "CWE-95", r"^(eval|Function|setTimeout|setInterval|vm\.run\w*)$", "Code injection",
         "Never evaluate input.", "critical", args=(0,)),
    sink("command", "CWE-78", r"(^|\.)(exec|execSync)$", "Command injection",
         "Use execFile/spawn with an argument array and no shell.", "critical", args=(0,)),
    sink("sql", "CWE-89", r"\.(query|raw|\$queryRawUnsafe|\$executeRawUnsafe|whereRaw)$", "SQL injection",
         "Use placeholders and pass values separately.", "critical", args=(0,)),
    sink("nosql", "CWE-943", r"\.(find|findOne|updateOne|updateMany|deleteOne|deleteMany)$", "NoSQL injection",
         "Build queries from validated fields only.", "high", args=(0,)),
    sink("path", "CWE-22", r"(^|\.)(readFile|readFileSync|createReadStream|writeFile|writeFileSync|sendFile|"
         r"download|unlink|unlinkSync|rmSync)$", "Path traversal", "Resolve under a fixed root.", args=(0,)),
    sink("ssrf", "CWE-918", r"^(fetch|axios|axios\.(get|post|put|request)|got|https?\.(get|request))$",
         "Server-side request forgery", "Validate the host against an allow-list.", args=(0,)),
    sink("redirect", "CWE-601", r"(^res|\.res)?\.redirect$|^(location\.(assign|replace)|window\.open)$",
         "Open redirect", "Redirect to allow-listed paths.", "medium"),
    sink("xss", "CWE-79", r"^document\.(write|writeln)$|\.insertAdjacentHTML$|^res\.send$",
         "Cross-site scripting", "Encode output or use textContent.", "high"),
    sink("deserialization", "CWE-502", r"(\.unserialize|^unserialize)$", "Unsafe deserialisation",
         "Use JSON.parse.", "critical", args=(0,)),
)
JS_PROPERTY_SINKS: tuple[Sink, ...] = (
    sink("xss", "CWE-79", r"\.(innerHTML|outerHTML)$", "DOM XSS via innerHTML", "Use textContent or DOMPurify."),
    sink("redirect", "CWE-601", r"^(window\.)?location(\.href)?$", "Open redirect / javascript: URL",
         "Validate the URL first.", "medium"),
)

# ============================================================== Java
JAVA_SOURCES = re.compile(
    r"\.(getParameter|getParameterValues|getParameterMap|getHeader|getHeaders|getQueryString|getCookies|"
    r"getInputStream|getReader|getRequestURI|getPathInfo)\s*\(|\bSystem\.getenv\s*\(|\bargs\s*\[")
JAVA_PARAM_ANNOTATIONS = re.compile(r"@(RequestParam|PathVariable|RequestBody|RequestHeader|CookieValue|"
                                    r"QueryParam|PathParam|FormParam|HeaderParam)\b")
JAVA_SANITIZERS = re.compile(
    r"\b(Integer\.parseInt|Long\.parseLong|Integer\.valueOf|Long\.valueOf|UUID\.fromString|Encode\.for\w+|"
    r"StringEscapeUtils\.escape\w+|HtmlUtils\.htmlEscape|FilenameUtils\.getName|sanitize\w*|validate\w*)\s*\(")
JAVA_SINKS: tuple[Sink, ...] = (
    sink("command", "CWE-78", r"(getRuntime\(\)\.exec|^new ProcessBuilder)$", "Command injection",
         "Use ProcessBuilder with a fixed program and separate arguments.", "critical"),
    sink("sql", "CWE-89", r"\.(executeQuery|executeUpdate|execute|addBatch|prepareStatement|createQuery|"
         r"createNativeQuery|createSQLQuery|queryForObject|queryForList)$|(jdbcTemplate|template)\.(query|update)$",
         "SQL injection", "Use PreparedStatement / named parameters.", "critical", args=(0,)),
    sink("path", "CWE-22", r"^new (File|FileInputStream|FileOutputStream|FileReader|FileWriter)$|"
         r"^(Paths\.get|Path\.of)$", "Path traversal", "Normalize and check against a base directory."),
    sink("ssrf", "CWE-918", r"^(new URL|URI\.create)$|[Tt]emplate\.(getForObject|getForEntity|exchange)$",
         "Server-side request forgery", "Validate the host.", args=(0,)),
    sink("xss", "CWE-79", r"getWriter\(\)\.(print|println|write|append)$", "Cross-site scripting",
         "Encode with the OWASP Java Encoder.", "high"),
    sink("redirect", "CWE-601", r"\.sendRedirect$", "Open redirect", "Allow-list redirect targets.", "medium"),
    sink("code", "CWE-917", r"(parser|Parser)\.parseExpression$|^(Ognl\.getValue|MVEL\.eval)$|"
         r"(engine|Engine)\.eval$", "Expression/script injection", "Never evaluate input.", "critical"),
    sink("jndi", "CWE-74", r"(ctx|context|Context\(\))\.lookup$", "JNDI injection",
         "Look up fixed names only.", "critical"),
    sink("deserialization", "CWE-502", r"^new (ObjectInputStream|XMLDecoder)$", "Unsafe deserialisation",
         "Use JSON or an ObjectInputFilter allow-list.", "critical"),
)
