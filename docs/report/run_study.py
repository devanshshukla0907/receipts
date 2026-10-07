"""Empirical study: run Receipts on labelled pallets/click PRs via the local web API.

Labels come from the maintainers: merged, or closed with "[rejected AI]" in the title.
Results are appended to study_results.jsonl one PR at a time (resumable).

    .venv\\Scripts\\receipts serve --no-open      # in another terminal
    .venv\\Scripts\\python docs\\report\\run_study.py
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

OUT = Path(__file__).parent / "study_results.jsonl"
API = httpx.Client(base_url="http://127.0.0.1:8000", headers={"X-Receipts": "1"}, timeout=60)


def label(p: dict) -> str | None:
    t = p["title"].lower()
    if t.strip() == "spam":
        return None
    if p["state"] == "merged":
        return "merged"
    if "[rejected ai]" in t:
        return "rejected_ai"
    return None


def main() -> None:
    done = {json.loads(ln)["pr"] for ln in OUT.read_text().splitlines()} if OUT.exists() else set()
    pulls = []
    for page in range(1, 5):
        pulls += API.get("/api/github/repos/pallets/click/pulls",
                         params={"state": "closed", "page": page}).json()["pulls"]
    todo = [(p, label(p)) for p in pulls if label(p) and p["number"] not in done and p["number"] > 3000]
    print(f"{len(todo)} PRs to analyse ({len(done)} already done)", flush=True)
    for p, lab in todo:
        a = API.post("/api/analyses", json={"source": "github", "repo": "pallets/click",
                                            "pr_number": p["number"]}).json()
        while True:
            row = API.get(f"/api/analyses/{a['id']}").json()
            if row["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(3)
        rep = row.get("report") or {}
        checks = {c["check_id"]: c for c in rep.get("checks", [])}
        c1 = checks.get("C1", {})
        rec = {
            "pr": p["number"], "label": lab, "title": p["title"], "author": p["author"],
            "association": p.get("author_association"), "url": p["html_url"],
            "analysis_id": a["id"], "status": row["status"], "verdict": row.get("verdict"),
            "rule": (rep.get("rule") or {}).get("rule"),
            "reason": (rep.get("rule") or {}).get("reason"), "error": row.get("error"),
            "seconds": round((row.get("finished_at") or time.time()) - row["created_at"]),
            "checks": {k: v["status"] for k, v in checks.items()},
            "c1_facts": c1.get("facts", {}),
            "n_source": len((rep.get("subject") or {}).get("source_files", [])),
            "n_test_files": len((rep.get("subject") or {}).get("test_files", [])),
            "n_pr_tests": len((rep.get("subject") or {}).get("pr_test_ids", [])),
            "findings": sorted({f["code"] for c in checks.values() for f in c.get("findings", [])}),
            "ai_provider": (row.get("ai") or {}).get("provider"),
        }
        with OUT.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        print(f"#{rec['pr']} {lab:12} {rec['verdict']} {rec['seconds']}s", flush=True)


if __name__ == "__main__":
    main()
