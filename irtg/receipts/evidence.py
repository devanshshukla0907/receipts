"""Point every security finding at the code that caused it.

For each C6/C7/C8 finding this module produces:

* its **category** (``security.categories``), so a report can say "SQL injection: 2";
* the **file and line** in the PR head. Findings that only know the file (a vulnerable
  dependency in ``pyproject.toml``) are located by searching for the matched text;
* a **code window**: the flagged line plus a few lines around it, numbered, read from git
  at the head commit, with the flagged line marked;
* the **data-flow trace** for taint findings (input on line 3 -> query on line 8);
* a **permalink** to that exact line on GitHub, pinned to the commit SHA, when known.

Findings on the same line in the same category (Bandit B608 and the SQL rule, say) are
merged into one entry that lists every check that flagged it.

PR content is untrusted: invisible bidi / zero-width characters are rendered as visible
``<U+202E>`` markers so the evidence cannot itself be visually spoofed (Trojan Source),
and lines are length-capped. Escaping for HTML/Markdown is the renderer's job.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from irtg.receipts.security.categories import BY_KEY, ORDER, categorize
from irtg.vcs import file_at_commit

SECURITY_CHECKS = ("C6", "C7", "C8")
WINDOW = 3                  # lines shown before and after the flagged line
MAX_LINE_CHARS = 240
_RANK = {"error": 0, "warning": 1, "info": 2}
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def _visible(text: str) -> str:
    text = _INVISIBLE.sub(lambda m: f"<U+{ord(m.group(0)):04X}>", text.rstrip("\r\n"))
    return text if len(text) <= MAX_LINE_CHARS else text[:MAX_LINE_CHARS] + " …"


def _detail(finding: dict[str, Any]) -> dict[str, Any]:
    try:
        d = json.loads(finding.get("detail") or "{}")
        return d if isinstance(d, dict) else {"text": str(d)}
    except ValueError:
        return {"text": finding.get("detail") or ""}


def blob_url(repo_full_name: str | None, sha: str | None) -> str | None:
    """``https://github.com/<owner>/<repo>/blob/<sha>`` or None when not a GitHub repo."""
    if not repo_full_name or not sha or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo_full_name):
        return None
    return f"https://github.com/{repo_full_name}/blob/{sha}"


def link(base: str | None, path: str | None, line: int | None = None) -> str | None:
    if not base or not path:
        return None
    return f"{base}/{quote(path, safe='/')}" + (f"#L{line}" if line else "")


def code_window(source: str, line: int, around: int = WINDOW) -> list[dict[str, Any]]:
    """Numbered lines around ``line`` (1-based); the flagged one has ``hit: True``."""
    lines = source.splitlines()
    if not 1 <= line <= len(lines):
        return []
    lo, hi = max(1, line - around), min(len(lines), line + around)
    return [{"n": n, "code": _visible(lines[n - 1]), "hit": n == line} for n in range(lo, hi + 1)]


def locate(source: str, needle: str) -> int | None:
    """First line containing ``needle`` (whitespace-trimmed); used when a finding has no line."""
    needle = (needle or "").strip()[:80]
    if len(needle) < 3:
        return None
    for n, text in enumerate(source.splitlines(), 1):
        if needle in text:
            return n
    return None


def _finding_item(check_id: str, f: dict[str, Any], source: str | None, base: str | None) -> dict[str, Any]:
    d = _detail(f)
    cat = categorize(f["code"], d.get("cwe"))
    line = f.get("line")
    if not line and source and d.get("text"):
        line = locate(source, str(d["text"]))
    trace = [{"line": s.get("line"), "code": _visible(str(s.get("code", ""))), "note": s.get("note", ""),
              "link": link(base, f.get("path"), s.get("line"))}
             for s in d.get("trace") or [] if isinstance(s, dict)]
    return {
        "check": check_id, "code": f["code"], "codes": [f["code"]], "category": cat.key,
        "category_label": cat.label, "cwe": d.get("cwe") or "", "severity": f["severity"],
        "message": f["message"], "path": f.get("path"), "line": line,
        "link": link(base, f.get("path"), line),
        "snippet": code_window(source, int(line)) if source and line else [],
        "trace": trace, "fix": d.get("fix", ""), "confidence": d.get("confidence", ""),
        "text": _visible(str(d.get("text", ""))),
    }


def collect(report: dict[str, Any], *, base: str | None = None) -> list[dict[str, Any]]:
    """One evidence item per (non-info) C6/C7/C8 finding, in report order."""
    subject = report.get("subject") or {}
    repo, sha = subject.get("repo_path", "."), subject.get("head_sha", "HEAD")
    sources: dict[str, str | None] = {}
    out = []
    for c in report.get("checks", []):
        if c["check_id"] not in SECURITY_CHECKS:
            continue
        for f in c.get("findings", []):
            if f["severity"] == "info":
                continue
            path = f.get("path")
            if path and path not in sources:
                try:
                    sources[path] = file_at_commit(repo, sha, path)
                except Exception:  # noqa: BLE001 - evidence must never break a report
                    sources[path] = None
            out.append(_finding_item(c["check_id"], f, sources.get(path) if path else None, base))
    return out


def group(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge same-line duplicates, then group by category in display order."""
    merged: dict[tuple, dict[str, Any]] = {}
    for it in items:
        # Same line + same category = one problem seen by several checks (Bandit B608 and the
        # SQL rule). Dependencies are the exception: two packages on one line are two problems.
        distinct = it["text"] if it["category"] == "dependencies" else ""
        key = (it["category"], it["path"], it["line"], distinct) if it["line"] else (id(it),)
        have = merged.get(key)
        if have is None:
            merged[key] = {**it, "codes": list(it["codes"]), "also": []}
            continue
        if it["code"] not in have["codes"]:
            have["codes"].append(it["code"])
            have["also"].append(it["message"])
        if _RANK[it["severity"]] < _RANK[have["severity"]]:
            have["severity"], have["message"] = it["severity"], it["message"]
        for k in ("cwe", "fix", "trace", "snippet"):
            have[k] = have[k] or it[k]
    cats: dict[str, dict[str, Any]] = {}
    for it in merged.values():
        cat = BY_KEY[it["category"]]
        g = cats.setdefault(cat.key, {"key": cat.key, "label": cat.label, "description": cat.description,
                                      "count": 0, "errors": 0, "warnings": 0, "items": []})
        g["count"] += 1
        g["errors" if it["severity"] == "error" else "warnings"] += 1
        g["items"].append(it)
    for g in cats.values():
        g["items"].sort(key=lambda i: (_RANK[i["severity"]], i["path"] or "", i["line"] or 0))
    ordered = sorted(cats.values(), key=lambda g: ORDER[g["key"]])
    return {"total": sum(g["count"] for g in ordered), "errors": sum(g["errors"] for g in ordered),
            "warnings": sum(g["warnings"] for g in ordered), "categories": ordered}


def security_evidence(report: dict[str, Any], *, base: str | None = None) -> dict[str, Any]:
    """Categorised, code-located security findings for a report (``report.model_dump(mode="json")``)."""
    return {**group(collect(report, base=base)), "blob_url": base}


__all__ = ["blob_url", "code_window", "collect", "group", "link", "locate", "security_evidence"]
