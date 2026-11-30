"""Report renderers: markdown (PR comments, job summaries), terminal, JSON.

The markdown form is written for the person reading a PR: verdict and reason
first, then one line per check, then the evidence in collapsible sections so a
long report never buries the answer.
"""

from __future__ import annotations

import re

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from irtg.receipts.models import CheckStatus, ReceiptsReport, Verdict

#: Hidden marker so a bot can find and update its previous comment.
COMMENT_MARKER = "<!-- receipts-report -->"

_STATUS_TEXT = {
    CheckStatus.PASS: "pass",
    CheckStatus.WARN: "warn",
    CheckStatus.FAIL: "FAIL",
    CheckStatus.UNPROVEN: "unproven",
    CheckStatus.SKIPPED: "skipped",
    CheckStatus.ERROR: "error",
}

_STATUS_STYLE = {
    CheckStatus.PASS: "green",
    CheckStatus.WARN: "yellow",
    CheckStatus.FAIL: "bold red",
    CheckStatus.UNPROVEN: "magenta",
    CheckStatus.SKIPPED: "dim",
    CheckStatus.ERROR: "red",
}

_VERDICT_STYLE = {
    Verdict.VERIFIED: "bold green",
    Verdict.VERIFIED_WITH_WARNINGS: "bold yellow",
    Verdict.UNPROVEN: "bold magenta",
    Verdict.CONTRADICTED: "bold red",
    Verdict.INCONCLUSIVE: "bold red",
    Verdict.NOT_APPLICABLE: "dim",
}

_WHAT_NEXT = {
    Verdict.VERIFIED: "The PR's tests demonstrate the change. Review the code as usual.",
    Verdict.VERIFIED_WITH_WARNINGS: "The fix is demonstrated, but read the warnings below.",
    Verdict.UNPROVEN: "Ask for a test that fails without this change and passes with it.",
    Verdict.CONTRADICTED: "Something observable is wrong. See the failing evidence below.",
    Verdict.INCONCLUSIVE: "Receipts could not run everything it needed. This says nothing "
    "about the PR; fix the environment and re-run.",
    Verdict.NOT_APPLICABLE: "No Python code to verify.",
}


def _md_escape(text: str) -> str:
    """Neutralise PR-controlled text before it lands in a public comment.

    Test names and error messages come from the PR, so they could otherwise
    break out of code spans, inject HTML, or @-mention people.
    """
    return (
        text.replace("\n", " ")
        .replace("|", "\\|")
        .replace("`", "'")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("@", "@\u200b")
    )


MAX_MD_RISKS = 40          # keeps a PR comment well under GitHub's 65k-character limit


def _fence(code: str, lang: str = "") -> str:
    """A code fence that PR content cannot close early (longer than any backtick run in it)."""
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{code}\n{ticks}"


def _lang(path: str | None) -> str:
    ext = (path or "").rsplit(".", 1)[-1].lower()
    return {"py": "python", "js": "javascript", "ts": "typescript", "java": "java", "yml": "yaml",
            "yaml": "yaml", "toml": "toml", "php": "php", "go": "go", "rb": "ruby"}.get(ext, "")


def security_markdown(report: ReceiptsReport, *, blob_base: str | None = None) -> list[str]:
    """'Security risks by category': every finding with its file:line and the code itself."""
    from irtg.receipts.evidence import security_evidence

    ev = security_evidence(report.model_dump(mode="json"), base=blob_base)
    if not ev["total"]:
        return []
    out = [f"### Security risks by category ({ev['total']}: {ev['errors']} blocking, "
           f"{ev['warnings']} to review)", "", "| Category | Blocking | To review |", "|---|---|---|"]
    out += [f"| {g['label']} | {g['errors']} | {g['warnings']} |" for g in ev["categories"]]
    out.append("")
    shown = 0
    for g in ev["categories"]:
        out += [f"<details{' open' if g['errors'] else ''}><summary><b>{g['label']}</b> ({g['count']})"
                "</summary>", "", f"_{g['description']}_", ""]
        for it in g["items"]:
            if shown >= MAX_MD_RISKS:
                break
            shown += 1
            where = _md_escape(it["path"] or "") + (f":{it['line']}" if it["line"] else "")
            loc = f"[`{where}`]({it['link']})" if it["link"] else f"`{where}`"
            tags = " ".join(f"`{c}`" for c in it["codes"]) + (f" {it['cwe']}" if it["cwe"] else "")
            sev = "**blocking**" if it["severity"] == "error" else "review"
            out.append(f"- {sev} {loc} {tags}: {_md_escape(it['message'])}")
            if it["snippet"]:
                body = "\n".join(f"{s['n']:>4}{'>' if s['hit'] else ' '} {s['code']}" for s in it["snippet"])
                out += ["", _fence(body, _lang(it["path"])), ""]
            if it["trace"]:
                steps = " → ".join(f"line {t['line']} ({_md_escape(t['note'])})" for t in it["trace"])
                out.append(f"  - Data flow: {steps}")
            if it["fix"]:
                out.append(f"  - Fix: {_md_escape(it['fix'])}")
        out += ["", "</details>", ""]
    if shown < ev["total"]:
        out += [f"_{ev['total'] - shown} more risk(s) in the full report._", ""]
    return out


def to_markdown(report: ReceiptsReport, *, blob_base: str | None = None) -> str:
    """Markdown report. ``blob_base`` (``https://github.com/o/r/blob/<sha>``) turns every
    security finding's file:line into a permalink."""
    s = report.subject
    lines = [
        COMMENT_MARKER,
        f"## Receipts: {report.verdict.label}",
        "",
        f"**Why:** {_md_escape(report.rule.reason)}",
        "",
        f"**What next:** {_WHAT_NEXT[report.verdict]}",
        "",
    ]
    if report.claims.issue_refs or report.claims.conventional_type:
        said = []
        if report.claims.issue_refs:
            said.append("fixes " + ", ".join(f"#{n}" for n in report.claims.issue_refs))
        if report.claims.conventional_type:
            said.append(f"type `{report.claims.conventional_type}`")
        lines += [f"_The PR says:_ {'; '.join(said)}", ""]

    lines += ["| Check | Result | Summary |", "|---|---|---|"]
    for c in report.checks:
        lines.append(f"| {c.check_id} {c.name} | {_STATUS_TEXT[c.status]} | {_md_escape(c.summary)} |")
    lines.append("")
    lines += security_markdown(report, blob_base=blob_base)

    for c in report.checks:
        if not c.findings and not any(c.outcomes.values()):
            continue
        lines.append(f"<details><summary>{c.check_id} evidence</summary>")
        lines.append("")
        for f in c.findings:
            where = _md_escape(f.path or "") + (f":{f.line}" if f.line else "")
            loc = f" (`{where}`)" if f.path else ""
            lines.append(f"- **{f.severity.value}** `{f.code}` {_md_escape(f.message)}{loc}")
            if f.detail:
                lines.append(f"  - `{_md_escape(f.detail)[:300]}`")
        for label, outs in c.outcomes.items():
            if not outs:
                continue
            lines.append(f"- on **{label}**:")
            for o in outs:
                msg = f" - {_md_escape(o.message)[:200]}" if o.message else ""
                lines.append(f"  - `{_md_escape(o.node_id)}`: {o.outcome}{msg}")
        lines += ["", "</details>", ""]

    lines += [
        f"<sub>Diff {s.merge_base_sha[:10]}..{s.head_sha[:10]} | "
        f"{len(s.source_files)} source, {len(s.test_files)} test file(s) | "
        f"rule {report.rule.rule} | {report.duration_seconds:.1f}s on {report.backend} | "
        f"receipts {report.tool_version}. Verdicts come from executed tests and fixed "
        "rules, not a model.</sub>",
    ]
    return "\n".join(lines) + "\n"


def to_json(report: ReceiptsReport) -> str:
    return report.model_dump_json(indent=2)


def print_terminal(report: ReceiptsReport, console: Console | None = None) -> None:
    console = console or Console()
    style = _VERDICT_STYLE[report.verdict]
    console.print(f"\n[{style}]Receipts: {report.verdict.label}[/]")
    console.print(f"[bold]Why:[/] {escape(report.rule.reason)}")
    console.print(f"[bold]Next:[/] {escape(_WHAT_NEXT[report.verdict])}\n")

    table = Table(show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Result")
    table.add_column("Summary", overflow="fold")
    for c in report.checks:
        table.add_row(
            f"{c.check_id} {escape(c.name)}",
            f"[{_STATUS_STYLE[c.status]}]{_STATUS_TEXT[c.status]}[/]",
            escape(c.summary),
        )
    console.print(table)

    for c in report.checks:
        for f in c.findings:
            loc = f" {f.path}:{f.line}" if f.path and f.line else (f" {f.path}" if f.path else "")
            console.print(
                f"  [{_STATUS_STYLE[c.status]}]{c.check_id}[/] {escape(f.code)}{escape(loc)}: "
                f"{escape(f.message)}"
            )
    s = report.subject
    console.print(
        f"\n[dim]{s.merge_base_sha[:10]}..{s.head_sha[:10]}  rule {report.rule.rule}  "
        f"{report.duration_seconds:.1f}s  backend={report.backend}[/]"
    )
