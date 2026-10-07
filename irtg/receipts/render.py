"""Report renderers: markdown (PR comments, job summaries), terminal, JSON.

The markdown form is written for the person reading a PR: verdict and reason
first, then one line per check, then the evidence in collapsible sections so a
long report never buries the answer.
"""

from __future__ import annotations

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


def to_markdown(report: ReceiptsReport) -> str:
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
