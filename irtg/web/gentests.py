"""AI-generated tests for PRs that do not prove their own fix.

When a PR has no tests, or its tests pass even with the change removed, we ask
the AI chain to write small pytest tests for the change, then **run them** on the
PR (head) and on the PR with its change removed (reverted). Only execution
decides what a generated test means:

* passes on head, fails on reverted  -> proves the change alters behaviour
* passes on both                     -> passes either way (proves nothing)
* fails on head                      -> the test or the change is wrong

Generated tests are supplementary evidence and are shown separately. They never
change the PR's own verdict, because the PR author did not write them.
"""

from __future__ import annotations

import ast
import re
import time
from collections.abc import Callable
from typing import Any

from irtg.receipts.checks.regression import module_name
from irtg.receipts.runner import RunConfig, Workspace
from irtg.receipts.subject import Subject, collect_tests, load_subject
from irtg.web import ai
from irtg.web.db import WebStore

SYSTEM = (
    "You write pytest regression tests for a code change. Reply with exactly ONE ```python "
    "code block and nothing else. Rules: 2 to 4 test functions named test_receipts_*; each "
    "test must FAIL on the code BEFORE the change and PASS on the code AFTER it, by asserting "
    "the new behaviour shown in the diff; import the changed module using the import path "
    "given; use only the standard library, pytest and the project itself; no network, no "
    "sleeping, write files only under pytest's tmp_path; keep each test short and deterministic."
)

_CODE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S)


def extract_code(text: str) -> str:
    m = _CODE.search(text or "")
    return (m.group(1) if m else text or "").strip() + "\n"


def _prompt(subject: Subject, feedback: str) -> str:
    parts = []
    for f in [x for x in subject.source_files if x.status != "D"][:3]:
        src = subject.read(subject.head_sha, f.path) or ""
        mod = module_name(f.path) or f.path
        parts.append(f"FILE AFTER THE CHANGE: {f.path}  (import path: `{mod}`)\n```python\n"
                     f"{src[:5000]}\n```")
    out = "\n\n".join(parts) + "\n\nTHE CHANGE (unified diff):\n```diff\n" + subject.source_patch[:5000] + "\n```"
    if feedback:
        out += ("\n\nYour previous tests did not work when run on the code AFTER the change:\n"
                f"{feedback[:1500]}\nFix them. They must pass after the change.")
    return out


def _classify(head: str, reverted: str) -> str:
    if head == "passed" and reverted in ("failed", "error"):
        return "proves_change"
    if head == "passed" and reverted == "passed":
        return "passes_either_way"
    if head in ("failed", "error"):
        return "fails_on_pr"
    return "not_run"


KIND_TEXT = {
    "proves_change": "Proves the change: fails without it, passes with it",
    "passes_either_way": "Passes either way: proves nothing about the change",
    "fails_on_pr": "Fails on the PR's code: the test or the change is wrong",
    "not_run": "Did not run",
}


def generate(
    store: WebStore,
    report: dict[str, Any],
    *,
    python: str | None,
    timeout: int = 180,
    rounds: int = 3,
    sandboxed: bool = False,
    sandbox_env: str | None = None,
    log: Callable[[str, str], None] = lambda level, msg: None,
) -> dict[str, Any]:
    s = report["subject"]
    subject = load_subject(s["repo_path"], s["merge_base_sha"], s["head_sha"])
    started = time.perf_counter()
    result: dict[str, Any] = {"ok": False, "rounds": [], "tests": [], "attempts": [],
                              "created_at": time.time()}
    if not subject.source_files:
        result["summary"] = "No Python source changed, so there is nothing to test."
        return result

    feedback = ""
    run_cfg = RunConfig(python=python, timeout=timeout, backend="sandbox" if sandboxed else "subprocess",
                        sandbox_env=sandbox_env)
    with Workspace(subject, run_cfg) as ws:
        head_tree = ws.tree("head")
        rel = "tests/test_receipts_generated.py" if (head_tree / "tests").is_dir() \
            else "test_receipts_generated.py"
        for n in range(1, rounds + 1):
            log("info", f"Round {n}: asking the AI to write tests for the change")
            ans = ai.complete(store, SYSTEM, _prompt(subject, feedback), max_tokens=1600)
            result["attempts"] += [a.as_dict() for a in ans.attempts]
            if not ans.ok:
                result["summary"] = "No AI provider answered, so no tests were generated."
                log("warn", result["summary"])
                break
            code = extract_code(ans.text)
            result.update(provider=ans.provider, model=ans.model, code=code, path=rel)
            try:
                ast.parse(code)
            except SyntaxError as exc:
                feedback = f"SyntaxError: {exc}"
                result["rounds"].append({"round": n, "error": feedback})
                log("warn", f"Round {n}: the AI's code does not parse ({exc.msg}); retrying")
                continue
            ids = [t.node_id for t in collect_tests(rel, code)]
            if not ids:
                feedback = "No test functions named test_* were found."
                result["rounds"].append({"round": n, "error": feedback})
                log("warn", f"Round {n}: no test functions found; retrying")
                continue
            for label in ("head", "reverted"):
                path = ws.tree(label) / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(code, encoding="utf-8", newline="\n")
            log("info", f"Round {n}: running {len(ids)} AI test(s) on the PR and with the change removed")
            head = ws.run("head", [rel], f"gen-head-{n}")
            rev = ws.run("reverted", [rel], f"gen-rev-{n}")
            if head.infra_error or rev.infra_error:
                result["summary"] = f"Could not run the generated tests: {head.infra_error or rev.infra_error}"
                log("error", result["summary"])
                break
            h = {o.node_id: o for o in head.outcomes(ids)}
            r = {o.node_id: o for o in rev.outcomes(ids)}
            tests = []
            for i in ids:
                kind = _classify(h[i].outcome, r[i].outcome)
                tests.append({"node_id": i, "head": h[i].outcome, "reverted": r[i].outcome,
                              "head_message": h[i].message[:300], "reverted_message": r[i].message[:300],
                              "kind": kind, "meaning": KIND_TEXT[kind]})
            result["tests"] = tests
            result["rounds"].append({"round": n, "tests": len(ids),
                                     "proves": sum(t["kind"] == "proves_change" for t in tests)})
            broken = [t for t in tests if t["kind"] == "fails_on_pr"]
            if broken and len(broken) == len(tests) and n < rounds:
                feedback = "\n".join(f"{t['node_id']}: {t['head']} - {t['head_message']}" for t in broken)
                log("warn", f"Round {n}: all {len(tests)} AI tests fail on the PR code; asking for a fix")
                continue
            break

    tests = result["tests"]
    proves = sum(t["kind"] == "proves_change" for t in tests)
    either = sum(t["kind"] == "passes_either_way" for t in tests)
    broken = sum(t["kind"] == "fails_on_pr" for t in tests)
    result["counts"] = {"proves_change": proves, "passes_either_way": either, "fails_on_pr": broken,
                        "total": len(tests)}
    result["seconds"] = round(time.perf_counter() - started, 1)
    if tests:
        result["ok"] = True
        if proves:
            result["summary"] = (f"{proves} of {len(tests)} AI-written test(s) fail without the change and "
                                 "pass with it: the change really alters behaviour in the way the tests check.")
        elif either:
            result["summary"] = (f"None of the {len(tests)} AI-written test(s) distinguish the change: "
                                 "they pass with or without it. No behaviour change was demonstrated.")
        else:
            result["summary"] = (f"All {len(tests)} AI-written test(s) fail on the PR's code. Either the "
                                 "change does not do what the diff suggests, or the AI misunderstood it.")
        log("ok" if proves else "warn", result["summary"])
    return result
