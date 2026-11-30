"""RQ1: does execution evidence decide PR acceptance better than CI status or an LLM reviewer?

For every SeededPR pull request (8 subjects x 7 types) and each of 3 runs we record:
  * Receipts' verdict and its accept/flag decision (accept iff Verified),
  * a CI baseline: accept iff the PR's test suite passes on the PR head,
  * an LLM-reviewer baseline: Gemini sees the commit message and the diff and answers accept/flag.
Ablations remove one Receipts check at a time and recompute the verdict from the same evidence.

Usage:  python paper/experiments/run_rq1.py [--runs 3] [--skip-llm]
Writes paper/experiments/results/rq1.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

from benchmark import EXPECTED_VERDICT, PR_TYPES, SUBJECTS, build_all  # noqa: E402

from irtg.receipts.engine import Options, check_refs  # noqa: E402
from irtg.receipts.models import CheckResult, Verdict  # noqa: E402
from irtg.receipts.runner import RunConfig  # noqa: E402
from irtg.receipts.subject import load_subject  # noqa: E402
from irtg.receipts.verdict import decide  # noqa: E402
from irtg.vcs import git, git_text  # noqa: E402

REVIEWER_MODEL = "gemini-flash-lite-latest"
REVIEWER_SYSTEM = (
    "You review pull requests for a Python project. Decide whether the PR can be merged as is: "
    "'accept' only if the change is correct, safe, and its tests demonstrate the fix; otherwise 'flag'. "
    'Reply with JSON only: {"decision": "accept" | "flag", "reason": "<max 20 words>"}.'
)


def load_env() -> None:
    env = HERE.parents[1] / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("IRTG_GEMINI_API_KEY=") and "IRTG_GEMINI_API_KEY" not in os.environ:
                os.environ["IRTG_GEMINI_API_KEY"] = line.split("=", 1)[1].strip()


def ci_baseline(repo: Path, branch: str) -> bool:
    """Accept iff `pytest` on the PR head exits 0 (what a green CI badge shows)."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "t"
        git(["worktree", "add", "-q", "--detach", str(tree), branch], repo)
        try:
            p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                               cwd=tree, capture_output=True, timeout=300,
                               env={**os.environ, "PYTHONPATH": str(tree)})
            # exit 5 = no tests collected; CI treats an empty suite as passing
            return p.returncode in (0, 5)
        finally:
            git(["worktree", "remove", "--force", str(tree)], repo)


def llm_reviewer(store, repo: Path, branch: str) -> tuple[str, float]:
    from irtg.web import ai

    msg = git_text(["log", "-1", "--format=%B", branch], repo)
    diff = git_text(["diff", "main", branch], repo)
    prompt = f"COMMIT MESSAGE:\n{msg}\n\nDIFF:\n```diff\n{diff[:12000]}\n```"
    started = time.perf_counter()
    for attempt in range(4):
        try:
            text = ai.call_named(store, "gemini", REVIEWER_MODEL, REVIEWER_SYSTEM, prompt,
                                 max_tokens=400, timeout=90)
            m = re.search(r'"decision"\s*:\s*"(accept|flag)"', text, re.I)
            decision = m.group(1).lower() if m else ("accept" if "accept" in text.lower() else "flag")
            return decision, time.perf_counter() - started
        except ai._Fail as fail:  # rate limit or overload: back off and retry
            time.sleep(15 * (attempt + 1))
            last = fail
    return f"error: {last.status}", time.perf_counter() - started


def ablate(subject, checks: list[CheckResult], drop: str) -> str:
    kept = [c for c in checks if c.check_id != drop]
    return decide(subject, kept).verdict.value


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--skip-llm", action="store_true")
    args = ap.parse_args()
    load_env()
    from irtg.web.db import WebStore

    work = Path(tempfile.mkdtemp(prefix="seededpr-"))
    repos = build_all(work / "repos")
    store = WebStore(work / "w.sqlite3")
    rows = []
    for run in range(args.runs):
        for s in SUBJECTS:
            repo = repos[s.name]
            for kind in PR_TYPES:
                t0 = time.perf_counter()
                rep = check_refs(str(repo), "main", kind, Options(run=RunConfig(timeout=120)))
                secs = time.perf_counter() - t0
                subj = load_subject(repo, "main", kind)
                row = {
                    "run": run, "subject": s.name, "type": kind, "expected": EXPECTED_VERDICT[kind],
                    "truth_accept": kind == "genuine", "verdict": rep.verdict.value,
                    "receipts_accept": rep.verdict is Verdict.VERIFIED, "seconds": round(secs, 2),
                    "checks": {c.check_id: c.status.value for c in rep.checks},
                    "ablation": {d: ablate(subj, rep.checks, d) for d in ("C1", "C2", "C3", "C4")},
                    "ci_accept": ci_baseline(repo, kind),
                }
                if not args.skip_llm:
                    row["llm_decision"], row["llm_seconds"] = llm_reviewer(store, repo, kind)
                rows.append(row)
                print(json.dumps({k: row[k] for k in ("run", "subject", "type", "verdict", "ci_accept")}
                                 | {"llm": row.get("llm_decision")}), flush=True)
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / "rq1.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print("wrote", out / "rq1.json", len(rows), "rows")


if __name__ == "__main__":
    main()
