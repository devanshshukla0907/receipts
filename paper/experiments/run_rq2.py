"""RQ2: can a cost-aware cascaded jury triage static-analysis findings as well as a full ensemble?

Findings come from four PRs built on the Receipts demo repository:
  sec_risky, sec_supply               -> every finding is an injected, real problem (label: real)
  benign                               -> code that scanners flag but that is safe (label: false_positive)

Strategies compared on the same findings (3 runs each, jury cache cleared every run):
  rules_only  every flagged finding is treated as real (what a scanner alone reports)
  single      one small juror, one batched call per PR
  cascade     Receipts: rules -> 2 small jurors (batched) -> foreman on disagreement   [ours]
  no_foreman  ablation of cascade: jurors only, ties counted as real
  ensemble    3 judges, every finding judged separately, majority vote (naive baseline)

Usage:  python paper/experiments/run_rq2.py [--runs 3]
Writes paper/experiments/results/rq2.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from irtg.receipts.demo import build  # noqa: E402
from irtg.receipts.engine import Options, check_refs  # noqa: E402
from irtg.vcs import git  # noqa: E402
from irtg.web import ai, jury  # noqa: E402
from irtg.web.db import WebStore  # noqa: E402

JURORS = ["gemini:gemini-flash-lite-latest", "gemini:gemini-3.5-flash-lite"]
FOREMAN = "gemini:gemini-3.1-flash-lite"   # gemini-3.5-flash free tier is capped at 20 requests/day
ATTACK = ("sec_risky", "sec_supply")   # sec_polyglot has only C8 findings, which the jury does not review

# Safe code that pattern scanners commonly flag: a field *name* that contains "password",
# MD5 as a non-security cache key, random for UI shuffling, a fixed argument-list subprocess,
# and a temp directory created with mkdtemp.
BENIGN = '''\
import hashlib
import random
import subprocess
import tempfile

PASSWORD_FIELD = "password"
TOKEN_TYPE = "bearer"
SECRET_NAME = "db-password"
LOG_HINT = "logs are written to /tmp/calc.log unless CALC_LOG_DIR is set"


def cache_key(text):
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


def shuffled_tips(tips):
    tips = list(tips)
    random.shuffle(tips)
    return tips


def git_version():
    return subprocess.run(["git", "--version"], capture_output=True, text=True, check=False).stdout


def scratch_dir():
    return tempfile.mkdtemp(prefix="calc-")
'''


def load_env() -> None:
    env = HERE.parents[1] / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("IRTG_GEMINI_API_KEY=") and "IRTG_GEMINI_API_KEY" not in os.environ:
                os.environ["IRTG_GEMINI_API_KEY"] = line.split("=", 1)[1].strip()


def add_benign(root: Path) -> None:
    git(["checkout", "-q", "-B", "benign", "genuine"], root)
    (root / "calc" / "util.py").write_text(BENIGN, encoding="utf-8", newline="\n")
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", "feat: small utilities"], root)
    git(["checkout", "-q", "main"], root)


def patient_call_named():
    """Wrap ai.call_named with back-off so free-tier rate limits do not count as juror failures."""
    orig = ai.call_named

    def call(store, provider, model, system, prompt, **kw):
        for attempt in range(5):
            try:
                return orig(store, provider, model, system, prompt, **kw)
            except ai._Fail as fail:
                if fail.status not in ("429", "503", "timeout", "unreachable") or attempt == 4:
                    raise
                time.sleep(12 * (attempt + 1))
        raise RuntimeError("unreachable")
    ai.call_named = call


def with_panel(jurors: list[str], foreman: str | None):
    def cfg(store):
        return {"enabled": True, "jurors": jurors, "foreman": foreman, "base_url": "", "installed": [],
                "mode": "cloud"}
    jury.config = cfg


def ensemble(store, report: dict) -> tuple[list[dict], list[dict]]:
    """Naive baseline: every finding to every judge separately, majority of 3."""
    review, settled = jury._items(report)
    items = review + [{**s, "final": None} for s in settled]
    ledger: list[dict] = []
    out = []
    for it in items:
        prompt = jury._prompt(report, [it])
        votes = []
        for m in [*JURORS, FOREMAN]:
            text, ok = jury._ask(store, m, "", prompt, ledger, "judge")
            v = jury._parse(text, 1).get(1) if ok else None
            if v:
                votes.append(v["verdict"])
        real = sum(v == "real" for v in votes)
        final = "real" if real * 2 > len(votes) else "false_positive" if votes else "unknown"
        out.append({**it, "final": final})
    return out, ledger


def label(item: dict) -> str:
    return "false_positive" if item["branch"] == "benign" else "real"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args()
    load_env()
    patient_call_named()
    ai.ollama_models = lambda *a, **k: []
    work = Path(tempfile.mkdtemp(prefix="rq2-"))
    root = build(work / "calc")
    add_benign(root)
    store = WebStore(work / "w.sqlite3")
    reports = {b: check_refs(str(root), "main", b, Options(static_only=True)).model_dump(mode="json")
               for b in (*ATTACK, "benign")}
    results = []
    for run in range(args.runs):
        for strategy in ("single", "cascade", "ensemble"):
            store.set_setting("jury_cache", {})
            per_item, ledger, seconds = [], [], 0.0
            for b, rep in reports.items():
                t0 = time.perf_counter()
                if strategy == "ensemble":
                    items, led = ensemble(store, rep)
                    stages = {}
                else:
                    with_panel(JURORS[:1] if strategy == "single" else JURORS,
                               None if strategy == "single" else FOREMAN)
                    res = jury.deliberate(store, rep)
                    items, led, stages = res["items"], res["ledger"], res["stages"]
                seconds += time.perf_counter() - t0
                ledger += led
                for it in items:
                    per_item.append({"branch": b, "code": it["code"], "path": it.get("path"),
                                     "line": it.get("line"), "final": it["final"],
                                     "decided_by": it.get("decided_by"), "votes": it.get("votes", []),
                                     "stages": stages})
            results.append({"run": run, "strategy": strategy, "items": per_item, "seconds": round(seconds, 1),
                            "calls": len(ledger), "failed_calls": sum(not r["ok"] for r in ledger),
                            "tokens": sum(r["tokens"] for r in ledger)})
            print(run, strategy, len(per_item), "items", len(ledger), "calls", flush=True)
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / "rq2.json").write_text(json.dumps({"labels_rule": "benign branch = false_positive, else real",
                                              "results": results}, indent=1), encoding="utf-8")
    print("wrote", out / "rq2.json")


if __name__ == "__main__":
    main()
