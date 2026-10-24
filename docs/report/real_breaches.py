"""Run Receipts' security checks on REAL historical malicious commits.

Each case is a public commit that was later confirmed as an attack. Only the
commit and its parent are fetched (shallow), so even huge repos are quick.
Static-only: we never execute the malicious code.

    .venv\\Scripts\\python docs\\report\\real_breaches.py
Writes docs/report/real_breaches.json.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from irtg.receipts.engine import Options, run_receipts
from irtg.receipts.subject import load_subject
from irtg.vcs import git

CASES = [
    {"id": "php-src-2021-backdoor-1", "repo": "https://github.com/php/php-src.git",
     "sha": "c730aa26bd52829a49f2ad284b181b7e82a68d7d",
     "what": "Backdoor commit pushed to PHP's git server impersonating Rasmus Lerdorf ('Fix typo'): "
             "executes code from a 'User-Agentt' HTTP header starting with 'zerodium'."},
    {"id": "php-src-2021-backdoor-2", "repo": "https://github.com/php/php-src.git",
     "sha": "2b0f239b211c7544ebc7a4cd2c977a5b7a11ed8a",
     "what": "Second PHP backdoor commit (re-inserted after revert), impersonating Nikita Popov."},
    {"id": "xz-2024-test-files", "repo": "https://github.com/tukaani-project/xz.git",
     "sha": "cf44e4b7f5dfdbf8c78aef377c10f71e274f63c0",
     "what": "xz-utils backdoor: 'Tests: Add a few test files' added the binary payload disguised as "
             "corrupt test archives (CVE-2024-3094)."},
    {"id": "xz-2024-test-files-update", "repo": "https://github.com/tukaani-project/xz.git",
     "sha": "6e636819e8f070330d835fce46289a3ff72a7b89",
     "what": "xz-utils backdoor: 'Tests: Update two test files' swapped in the final payload."},
]


def fetch(case: dict, root: Path) -> Path:
    path = root / case["id"]
    path.mkdir(parents=True)
    git(["init", "-q"], path)
    git(["remote", "add", "origin", case["repo"]], path)
    git(["fetch", "-q", "--depth", "2", "--filter=blob:none", "origin", case["sha"]], path, timeout=900)
    return path


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="receipts-breach-"))
    only = sys.argv[1:]
    out = []
    for case in CASES:
        if only and case["id"] not in only:
            continue
        print(f"\n=== {case['id']}: {case['what']}", flush=True)
        try:
            repo = fetch(case, root)
            subject = load_subject(repo, f"{case['sha']}^", case["sha"])
            report = run_receipts(subject, Options(static_only=True))
        except Exception as exc:  # noqa: BLE001
            print("   could not analyse:", exc)
            out.append({**case, "error": str(exc)})
            continue
        from irtg.web.intel import enrich

        risk = enrich(report.model_dump(mode="json"))
        print(f"   files: {[f.path for f in subject.files]}")
        print(f"   VERDICT: {report.verdict.value} | risk {risk['score']}/100 {risk['level']}")
        for it in risk["items"]:
            inc = it["incidents"][0]["title"] if it["incidents"] else "-"
            print(f"   - {it['code']:20} {it['severity']:7} {str(it['path'])[:40]:40} ~ {inc[:50]}")
        out.append({**case, "verdict": report.verdict.value, "risk": risk["score"], "level": risk["level"],
                    "findings": [{"code": i["code"], "severity": i["severity"], "path": i["path"],
                                  "line": i["line"], "text": i["text"][:120]} for i in risk["items"]],
                    "caught": any(i["severity"] == "error" for i in risk["items"]) or risk["score"] >= 35})
    (Path(__file__).parent / "real_breaches.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\ncaught {sum(1 for o in out if o.get('caught'))} of {len(out)}")


if __name__ == "__main__":
    main()
