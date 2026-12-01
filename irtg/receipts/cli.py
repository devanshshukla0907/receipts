"""`receipts` command line.

    receipts check --base origin/main --head HEAD
    receipts check --base main --format markdown --output receipts.md
    receipts explain
    receipts secrets                      # pre-commit hook: staged changes
    receipts secrets --base origin/main   # every commit in the range

Exit codes: 0 unless the verdict is listed in ``--fail-on`` (default:
``contradicted``), in which case 1 contradicted, 2 unproven, 3 inconclusive.
The default fails the build only on observed evidence against the PR, so a
genuine newcomer who did not write a test is asked for one, not blocked.
"""

from __future__ import annotations

import sys
from enum import StrEnum
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from irtg.receipts.engine import Options, check_refs
from irtg.receipts.models import TOOL_VERSION, Verdict
from irtg.receipts.render import print_terminal, to_json, to_markdown
from irtg.receipts.runner import RunConfig
from irtg.receipts.subject import SubjectError
from irtg.receipts.verdict import RULES, exit_code

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Receipts: execution evidence for pull requests. Is this fix real?",
)
console = Console(stderr=True)


class OutputFormat(StrEnum):
    terminal = "terminal"
    markdown = "markdown"
    json = "json"


class Backend(StrEnum):
    subprocess = "subprocess"
    docker = "docker"


def _parse_fail_on(raw: str) -> set[Verdict]:
    if raw.strip().lower() in ("", "none", "never"):
        return set()
    out: set[Verdict] = set()
    for part in raw.split(","):
        try:
            out.add(Verdict(part.strip().lower()))
        except ValueError as exc:
            valid = ", ".join(v.value for v in Verdict)
            raise typer.BadParameter(f"unknown verdict {part!r}; choose from {valid}") from exc
    return out


@app.command()
def check(
    base: str = typer.Option(..., "--base", "-b", help="Branch/commit the PR targets."),
    head: str = typer.Option("HEAD", "--head", help="PR branch/commit."),
    repo: Path = typer.Option(Path("."), "--repo", "-r", help="Path to the git repository."),
    title: str = typer.Option("", "--title", help="PR title (for claim parsing only)."),
    body: str = typer.Option("", "--body", help="PR description (for claim parsing only)."),
    body_file: Path | None = typer.Option(None, "--body-file", help="Read the PR body from a file."),
    fmt: OutputFormat = typer.Option(OutputFormat.terminal, "--format", "-f"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Write the report here."),
    fail_on: str = typer.Option(
        "contradicted", "--fail-on", help="Comma-separated verdicts that fail the build, or 'none'."
    ),
    backend: Backend = typer.Option(Backend.subprocess, "--backend"),
    timeout: int = typer.Option(300, "--timeout", help="Seconds per pytest run."),
    python: str | None = typer.Option(None, "--python", help="Interpreter for test runs."),
    static_only: bool = typer.Option(False, "--static-only", help="Only C3/C4; run no tests."),
    max_regression_files: int = typer.Option(10, "--max-regression-files"),
    regression_budget: int = typer.Option(
        300, "--regression-budget", help="Total seconds C2 may spend on related tests."
    ),
    keep: bool = typer.Option(False, "--keep", help="Keep worktrees for debugging."),
) -> None:
    """Check the change from BASE to HEAD and print a verdict with its evidence."""
    fail_set = _parse_fail_on(fail_on)
    if body_file is not None:
        body = body_file.read_text(encoding="utf-8", errors="replace")
    options = Options(
        run=RunConfig(backend=backend.value, timeout=timeout, python=python, keep=keep),
        title=title,
        body=body,
        static_only=static_only,
        max_regression_files=max_regression_files,
        regression_budget_seconds=regression_budget,
    )
    try:
        report = check_refs(str(repo), base, head, options)
    except SubjectError as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        raise typer.Exit(4) from exc

    if fmt is OutputFormat.terminal and output is None:
        print_terminal(report, Console())
    else:
        # `--format terminal --output x` writes markdown: terminal colour codes
        # have no place in a file.
        text = to_json(report) if fmt is OutputFormat.json else to_markdown(report)
        if output is not None:
            output.write_text(text, encoding="utf-8")
            console.print(f"report written to {escape(str(output))}: {report.verdict.label}")
        else:
            sys.stdout.write(text)
    raise typer.Exit(exit_code(report.verdict, fail_set))


@app.command()
def explain() -> None:
    """Print the verdict rules, in the order they are applied."""
    out = Console()
    out.print("[bold]Receipts verdict rules (first match wins)[/]\n")
    for rule in RULES:
        out.print(f"  {rule.number}. [bold]{rule.verdict.label}[/]: {escape(rule.description)}")
    out.print("\nExit codes with --fail-on: contradicted=1, unproven=2, inconclusive=3.")


@app.command()
def demo(
    path: Path | None = typer.Option(
        None, "--path", help="Where to build the demo repo (default: a temp dir)."
    ),
) -> None:
    """Build a small real git repo with 10 kinds of PR and check every one."""
    import tempfile

    from rich.table import Table

    from irtg.receipts.demo import DESCRIPTIONS, SCENARIOS, build
    from irtg.receipts.render import _VERDICT_STYLE

    out = Console()
    root = build((path or Path(tempfile.mkdtemp(prefix="receipts-demo-"))) / "calc")
    out.print(f"[bold]Demo repo:[/] {escape(str(root))}")
    out.print("main has a real bug: clamp(x, lo, hi) ignores hi. Each branch is one PR.\n")

    table = Table(show_header=True, header_style="bold", title="Receipts on 10 PRs")
    table.add_column("PR branch")
    table.add_column("What the PR does")
    table.add_column("Verdict")
    table.add_column("C1 C2 C3 C4")
    table.add_column("Why", overflow="fold", max_width=60)
    for name in SCENARIOS:
        out.print(f"  checking [cyan]{name}[/] ...")
        r = check_refs(str(root), "main", name, Options(run=RunConfig(timeout=120)))
        statuses = {c.check_id: c.status.value for c in r.checks}
        table.add_row(
            name,
            DESCRIPTIONS.get(name, ""),
            f"[{_VERDICT_STYLE[r.verdict]}]{r.verdict.label}[/]",
            " ".join(statuses.get(k, "-") for k in ("C1", "C2", "C3", "C4")),
            escape(r.rule.reason[:200]),
        )
    out.print()
    out.print(table)
    out.print(
        f"\nTry one yourself:  receipts check --repo {escape(str(root))} --base main "
        "--head genuine"
    )


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind. Keep localhost."),
    port: int = typer.Option(8000, "--port"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Default: IRTG_DATA_DIR"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the browser."),
) -> None:
    """Start the web app (FastAPI) at http://HOST:PORT."""
    import os
    import threading
    import webbrowser

    import uvicorn

    from irtg.web.app import create_app

    if host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("IRTG_WEB_TOKEN"):
        console.print(
            "[red]Refusing to bind to a non-local address without IRTG_WEB_TOKEN.[/] "
            "The app can run PR code; anyone who can reach it could make it do so."
        )
        raise typer.Exit(2)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}"
    console.print(f"Receipts web app on [bold]{url}[/]  (API docs: {url}/docs)")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(data_dir), host=host, port=port, log_level="warning")


@app.command()
def secrets(
    repo: Path = typer.Option(Path("."), "--repo", "-r", help="Path to the git repository."),
    base: str | None = typer.Option(
        None, "--base", "-b", help="Scan every commit in BASE..HEAD instead of the staged changes."),
    head: str = typer.Option("HEAD", "--head", help="Last commit of the range (with --base)."),
    entropy: bool = typer.Option(True, "--entropy/--no-entropy", help="Also flag high-entropy strings."),
) -> None:
    """Scan staged changes (pre-commit hook) or a commit range for secrets. Exit 1 if any found."""
    from irtg.receipts.security import secrets as sec
    from irtg.vcs import GitError

    try:
        hits = sec.scan_range(repo, base, head) if base else sec.scan_staged(repo)
    except GitError as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        raise typer.Exit(4) from exc
    if not entropy:
        hits = [h for h in hits if h.kind != "entropy"]
    if not hits:
        console.print("[green]No secrets found.[/]")
        raise typer.Exit(0)
    console.print(f"[red bold]{len(hits)} possible secret(s) found:[/]")
    for h in hits:
        console.print(f"  {escape(str(h))}")
    console.print("Remove them, rotate any real credential, and load it from the environment.")
    raise typer.Exit(1)


@app.command()
def version() -> None:
    """Print the Receipts version."""
    Console().print(TOOL_VERSION)


if __name__ == "__main__":
    app()
