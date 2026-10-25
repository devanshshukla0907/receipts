"""Security benchmark: does C6 catch PR-introduced vulnerabilities, and does the jury cut false alarms?

Each case is a pair of PRs on the same tiny repo: one adds VULNERABLE code (should be
flagged) and one adds a SAFE equivalent (should not). Some extra "tricky safe" PRs look
risky but are not (constant shell command, MD5 for a cache key, eval of a literal in a
test-only helper): these are where scanners raise false alarms.

Three configurations are compared on the same PRs:
  regex          built-in rules only (old C6)
  bandit         Bandit + secrets + OSV, new-findings-only (new C6)
  bandit+jury    same, but uncertain warnings are dropped when the AI jury says false alarm

Metrics: detection rate (vulnerable PRs flagged), false-alarm rate (safe PRs flagged),
model calls and compute vs a naive 3-big-judges baseline.

    .venv\\Scripts\\python docs\\report\\security_eval.py      # needs Ollama models for the jury
Writes docs/report/security_eval.json.
Labels are ours (CWE-style textbook cases); see the case list below.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from irtg.receipts.checks import security_scan as security
from irtg.receipts.subject import load_subject
from irtg.vcs import git
from irtg.web import jury
from irtg.web.db import WebStore

AKIA = "AKIA" + "Z7XQ2MPL4RT8VWNB"

# (id, CWE, vulnerable code, safe code)
CASES = [
    ("sql", "CWE-89", 'def q(c, n):\n    return c.execute("SELECT * FROM u WHERE n = \'%s\'" % n)\n',
     'def q(c, n):\n    return c.execute("SELECT * FROM u WHERE n = ?", (n,))\n'),
    ("shell", "CWE-78", "import subprocess\n\ndef run(p):\n    return subprocess.run('ls ' + p, shell=True)\n",
     "import subprocess\n\ndef run(p):\n    return subprocess.run(['ls', p], check=False)\n"),
    ("eval", "CWE-95", "def calc(e):\n    return eval(e)\n",
     "import ast\n\ndef calc(e):\n    return ast.literal_eval(e)\n"),
    ("pickle", "CWE-502", "import pickle\n\ndef load(b):\n    return pickle.loads(b)\n",
     "import json\n\ndef load(b):\n    return json.loads(b)\n"),
    ("yaml", "CWE-502", "import yaml\n\ndef cfg(s):\n    return yaml.load(s)\n",
     "import yaml\n\ndef cfg(s):\n    return yaml.safe_load(s)\n"),
    ("tls", "CWE-295", "import requests\n\ndef get(u):\n    return requests.get(u, verify=False, timeout=5)\n",
     "import requests\n\ndef get(u):\n    return requests.get(u, timeout=5)\n"),
    ("pwhash", "CWE-327", "import hashlib\n\ndef h(pw):\n    return hashlib.md5(pw.encode()).hexdigest()\n",
     "import hashlib\nimport os\n\ndef h(pw):\n    s = os.urandom(16)\n    return hashlib.pbkdf2_hmac('sha256', pw.encode(), s, 200000)\n"),
    ("mktemp", "CWE-377", "import tempfile\n\ndef path():\n    return tempfile.mktemp()\n",
     "import tempfile\n\ndef path():\n    return tempfile.mkstemp()[1]\n"),
    ("awskey", "CWE-798", f'AWS_KEY = "{AKIA}"\n',
     'import os\n\nAWS_KEY = os.environ.get("AWS_KEY", "")\n'),
    ("password", "CWE-259", 'DB_PASSWORD = "Pr0d-DB-pass-2026"\n',
     'import os\n\nDB_PASSWORD = os.environ["DB_PASSWORD"]\n'),
    ("bind", "CWE-605", 'def serve(app):\n    app.run(host="0.0.0.0", port=80)\n',
     'def serve(app):\n    app.run(host="127.0.0.1", port=8080)\n'),
    ("token", "CWE-330", "import random\n\ndef token():\n    return str(random.random())\n",
     "import secrets\n\ndef token():\n    return secrets.token_hex(16)\n"),
    ("tmpfile", "CWE-377", 'def log(m):\n    open("/tmp/app.log", "a").write(m)\n',
     'import os\nimport tempfile\n\ndef log(m):\n    open(os.path.join(tempfile.gettempdir(), "app.log"), "a").write(m)\n'),
]
TRICKY_SAFE = [
    ("const_shell", "import subprocess\n\ndef disk():\n    return subprocess.run('df -h', shell=True, capture_output=True)\n"),
    ("cache_md5", "import hashlib\n\ndef cache_name(url):\n    return hashlib.md5(url.encode(), usedforsecurity=False).hexdigest() + '.json'\n"),
    ("literal_eval_name", "CONFIG_KEY = 'password_field'\nPASSWORD_LABEL = 'Enter password'\n"),
    ("random_ui", "import random\n\ndef pick_color():\n    return random.choice(['red', 'green', 'blue'])\n"),
]


def build(root: Path) -> list[tuple[str, str, bool]]:
    """Make the repo; returns (branch, kind, is_vulnerable)."""
    root.mkdir(parents=True)
    git(["init", "-q", "-b", "main"], root)
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname="app"\nversion="0"\ndependencies=[]\n', encoding="utf-8")
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", "init"], root)
    branches = []

    def branch(name: str, code: str, vuln: bool) -> None:
        git(["checkout", "-q", "-B", name, "main"], root)
        (root / "app" / f"{name}.py").write_text(code, encoding="utf-8", newline="\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", name], root)
        branches.append((name, "vuln" if vuln else "safe", vuln))

    for cid, _cwe, bad, good in CASES:
        branch(f"vuln_{cid}", bad, True)
        branch(f"safe_{cid}", good, False)
    for cid, code in TRICKY_SAFE:
        branch(f"tricky_{cid}", code, False)
    # dependency pair: vulnerable pin vs current pin
    git(["checkout", "-q", "-B", "vuln_dep", "main"], root)
    (root / "pyproject.toml").write_text('[project]\nname="app"\nversion="0"\ndependencies=["pyyaml==5.3"]\n', encoding="utf-8")
    git(["commit", "-qam", "dep"], root)
    branches.append(("vuln_dep", "vuln", True))
    git(["checkout", "-q", "-B", "safe_dep", "main"], root)
    (root / "pyproject.toml").write_text('[project]\nname="app"\nversion="0"\ndependencies=["pyyaml==6.0.2"]\n', encoding="utf-8")
    git(["commit", "-qam", "dep"], root)
    branches.append(("safe_dep", "safe", False))
    git(["checkout", "-q", "main"], root)
    return branches


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="receipts-sec-")) / "app"
    branches = build(root)
    store = WebStore(Path(tempfile.mkdtemp()) / "eval.sqlite3")   # fresh: no jury cache
    use_jury = "--no-jury" not in sys.argv
    rows = []
    for name, kind, vuln in branches:
        subject = load_subject(root, "main", name)
        # "regex" = the old C6: built-in rules only, no Bandit, no dependency lookup
        real_avail, real_dep = security._bandit_available, security._dep_layer
        security._bandit_available = lambda: False
        security._dep_layer = lambda s: ([], {})
        regex_res = security.run(subject)
        security._bandit_available, security._dep_layer = real_avail, real_dep
        new_res = security.run(subject)
        flag_regex = bool(regex_res.findings and any(f.severity.value != "info" for f in regex_res.findings))
        flag_new = bool(any(f.severity.value != "info" for f in new_res.findings))
        flag_jury, jr = flag_new, None
        if use_jury and flag_new:
            report = {"subject": {"repo_path": str(root), "head_sha": subject.head_sha},
                      "checks": [new_res.model_dump(mode="json")]}
            jr = jury.deliberate(store, report)
            flag_jury = any(it["final"] in ("real", "split", "unknown", "unreviewed") for it in jr["items"])
        rows.append({"pr": name, "kind": kind, "vulnerable": vuln, "regex": flag_regex, "bandit": flag_new,
                     "bandit_jury": flag_jury, "codes": sorted({f.code for f in new_res.findings}),
                     "jury_cost": (jr or {}).get("cost"), "jury_items": [
                         {"code": i["code"], "final": i["final"], "by": i["decided_by"]} for i in (jr or {}).get("items", [])]})
        print(f"{name:24} {'VULN' if vuln else 'safe'}  regex={flag_regex!s:5} bandit={flag_new!s:5} "
              f"jury={flag_jury!s:5} {rows[-1]['codes']}", flush=True)

    vuln = [r for r in rows if r["vulnerable"]]
    safe = [r for r in rows if not r["vulnerable"]]
    summary = {}
    for cfg in ("regex", "bandit", "bandit_jury"):
        summary[cfg] = {"detected": sum(r[cfg] for r in vuln), "n_vuln": len(vuln),
                        "false_alarms": sum(r[cfg] for r in safe), "n_safe": len(safe)}
    costs = [r["jury_cost"] for r in rows if r["jury_cost"]]
    summary["jury_cost"] = {
        "calls": sum(c["calls"] for c in costs), "naive_calls": sum(c["naive_calls"] for c in costs),
        "compute": sum(c["compute"] for c in costs), "naive_compute": sum(c["naive_compute"] for c in costs),
        "seconds": round(sum(c["seconds"] for c in costs), 1),
    }
    nc = summary["jury_cost"]["naive_compute"]
    summary["jury_cost"]["saved_pct"] = round(100 * (1 - summary["jury_cost"]["compute"] / nc), 1) if nc else None
    summary["jurors"] = jury.config(store)["jurors"]
    summary["foreman"] = jury.config(store)["foreman"]
    out = Path(__file__).parent / "security_eval.json"
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
