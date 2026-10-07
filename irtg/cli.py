"""Command line interface.

    irtg demo                      offline end-to-end self-check (no keys needed)
    irtg doctor                    report which backends are actually configured
    irtg dataset pull              fetch and cache SWE-bench Lite
    irtg index REPO                build the RAG index for a checkout
    irtg run INSTANCE_ID           one instance, one condition
    irtg bench                     the 3-condition ablation sweep
    irtg report RUN_ID             render a finished sweep as markdown
    irtg triage                    screen instances before spending budget
    irtg mine REPO                 mine a live repo into benchmark instances
    irtg pr REPO PR_NUMBER         analyse a real pull request
    irtg serve                     webhook + reporting API
    irtg dashboard                 Streamlit dashboard
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from irtg import __version__
from irtg.config import get_settings
from irtg.log import setup_logging
from irtg.models import Condition

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Intelligent Regression Test Generation: provably fault-revealing tests from diffs.",
)
dataset_app = typer.Typer(no_args_is_help=True, help="Dataset commands.")
app.add_typer(dataset_app, name="dataset")

console = Console()


def _conditions(value: str | None) -> list[Condition]:
    if not value or value.lower() == "all":
        return list(Condition)
    out: list[Condition] = []
    for raw in value.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(Condition(raw))
        except ValueError:
            valid = ", ".join(str(c) for c in Condition)
            raise typer.BadParameter(f"unknown condition {raw!r}; expected one of {valid}") from None
    return out


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Warnings only.")] = False,
) -> None:
    setup_logging("DEBUG" if verbose else ("WARNING" if quiet else "INFO"))


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"irtg {__version__}")


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@app.command()
def doctor() -> None:
    """Report exactly which backends are live and which are falling back.

    Run this before trusting any number: a sweep with no Jev key and recorded
    completions is a harness check, not a measurement.
    """
    from irtg.chunking import treesitter_available
    from irtg.execution.coverage import coverage_available
    from irtg.generation.llm import get_llm_client
    from irtg.jev import get_jev_client
    from irtg.rag.embed import get_embedder, is_semantic

    settings = get_settings()
    table = Table("Component", "Status", "Detail", title="irtg doctor")

    llm = get_llm_client()
    backend = getattr(llm, "backend", "unknown")
    if backend == "bedrock":
        models = f"{settings.bedrock_reasoning_model} / {settings.bedrock_codegen_model}"
    else:
        models = f"{settings.reasoning_model} / {settings.codegen_model}"
    table.add_row(
        "Generation",
        "live" if backend in ("groq", "bedrock")
        else ("recorded" if backend == "scripted" else "MISSING"),
        f"{backend}: {models}",
    )

    jev = get_jev_client()
    if jev.available:
        decision_status, decision_detail = "live (Jev)", f"{jev.transport}: {settings.jev_model}"
    elif jev.transport == "llm_adapter":
        decision_status = "llm adapter"
        decision_detail = (
            f"typed questions answered by {settings.bedrock_reasoning_model}"
            if settings.has_bedrock
            else "typed questions answered by a chat model"
        )
    else:
        decision_status, decision_detail = "heuristic", "labelled local rules"
    table.add_row("Decisions", decision_status, decision_detail)

    embedder = get_embedder()
    table.add_row(
        "Embeddings",
        "semantic" if is_semantic(embedder) else "lexical",
        f"{embedder.name} (dim={embedder.dim})",
    )

    try:
        from irtg.rag.store import ChunkIndex

        index = ChunkIndex("irtg/doctor", "probe")
        vector_status, vector_detail = "ok", index.backend_name
    except Exception as exc:  # noqa: BLE001
        vector_status, vector_detail = "error", str(exc)[:80]
    table.add_row("Vector store", vector_status, vector_detail)

    table.add_row(
        "AST chunking",
        "tree-sitter" if treesitter_available() else "stdlib ast",
        "python grammar",
    )
    table.add_row("Sandbox", "ok", f"{settings.sandbox_backend} (image {settings.sandbox_image})")
    table.add_row("Coverage", "ok" if coverage_available() else "missing", "coverage.py")

    try:
        from langgraph.graph import StateGraph  # noqa: F401

        table.add_row("Orchestration", "langgraph", "stateful graph")
    except ImportError:
        table.add_row("Orchestration", "sequential", "langgraph not installed")

    for label, module, extra in (
        ("Dataset (HF)", "datasets", "dataset"),
        ("Mining", "pydriller", "dataset"),
        ("Mutation (mutmut)", "mutmut", "mutation"),
        ("Dashboard", "streamlit", "dashboard"),
        ("Jev SDK", "typesafe_sdk", "jev"),
    ):
        try:
            __import__(module)
            table.add_row(label, "ok", module)
        except ImportError:
            # escape() so rich does not eat the extras marker as markup
            table.add_row(label, "missing", escape(f'pip install -e ".[{extra}]"'))

    console.print(table)
    console.print(f"\nData directory:  [bold]{settings.data_dir.resolve()}[/bold]")
    console.print(f"Worktrees:       [bold]{settings.worktree_dir.resolve()}[/bold]")

    synced = settings.synced_paths()
    if "worktree_dir" in synced:
        console.print(
            "\n[red]Worktrees are inside a cloud-synced folder. The sync client will "
            "lock and dehydrate files mid-run, which surfaces as import errors that "
            "look exactly like failing tests. Set IRTG_WORKTREE_DIR to local "
            "scratch space.[/red]"
        )
    elif synced:
        console.print(
            f"\n[yellow]Inside a cloud-synced folder: {', '.join(synced)}. Harmless "
            "for data, but keep worktrees out of it (they already are).[/yellow]"
        )

    if backend == "scripted":
        console.print(
            "\n[yellow]Generation is replaying recorded completions. Results verify "
            "the harness and do not measure a model.[/yellow]"
        )
    if not jev.available:
        console.print(
            "[yellow]Jev is not configured. Typed decisions are recorded as "
            f"{jev.expected_source.value!r} and must be reported as such.[/yellow]"
        )


# ---------------------------------------------------------------------------
# demo
# ---------------------------------------------------------------------------


@app.command()
def demo(
    condition: Annotated[str, typer.Option(help="Condition to run.")] = "rag_code_history",
    keep: Annotated[bool, typer.Option(help="Keep the worktrees for inspection.")] = False,
) -> None:
    """Offline end-to-end self-check on the built-in fixtures.

    Proves the harness: real git repo, real bug, real pre/post execution. If the
    fixtures do not come out fault-revealing, no SWE-bench number from this tool
    can be trusted.
    """
    from irtg.data import load_instances
    from irtg.pipeline import run_pipeline

    conditions = _conditions(condition)
    instances = load_instances("fixtures")
    console.print(f"[bold]{len(instances)}[/bold] fixture instance(s), "
                  f"condition(s): {', '.join(str(c) for c in conditions)}\n")

    table = Table("Instance", "Test", "pre", "post", "Fault-revealing", "Mut", "Cov",
                  "Gate", "Class", "Score")
    ok = True
    for instance in instances:
        for cond in conditions:
            result = run_pipeline(
                instance, cond, run_id="demo", compare_gold=True, keep_worktrees=keep
            )
            if result.error:
                ok = False
                console.print(f"[red]{instance.instance_id}: {result.error}[/red]")
            for report in result.tests:
                table.add_row(
                    instance.instance_id,
                    report.test.test_name or report.test.test_id[:8],
                    str(report.verdict.pre.status),
                    str(report.verdict.post.status),
                    "yes" if report.verdict.is_fault_revealing else "no",
                    f"{report.mutation.score:.2f}" if report.mutation.ran else "--",
                    f"{report.coverage.changed_line_rate:.0%}" if report.coverage.ran else "--",
                    str(report.flakiness_gate.decision),
                    str(report.fault_class.label),
                    f"{report.score.total:.2f}",
                )
            if not result.any_fault_revealing:
                ok = False

    console.print(table)
    if ok:
        console.print(
            "\n[green]Harness verified: every fixture produced at least one "
            "fault-revealing test.[/green]"
        )
    else:
        console.print("\n[red]Harness check FAILED -- see the rows above.[/red]")
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# dataset
# ---------------------------------------------------------------------------


@dataset_app.command("pull")
def dataset_pull(
    name: Annotated[str, typer.Argument(help="lite | verified | full")] = "lite",
    limit: Annotated[int | None, typer.Option(help="Cap the number of instances.")] = None,
    refresh: Annotated[bool, typer.Option(help="Ignore the local cache.")] = False,
) -> None:
    """Fetch SWE-bench from the Hub and cache it as jsonl."""
    from irtg.data.swebench import load_swebench, repo_distribution

    instances = load_swebench(name, limit=limit, refresh=refresh)
    console.print(f"[bold]{len(instances)}[/bold] instance(s) cached")
    table = Table("Repository", "Instances")
    for repo, count in repo_distribution(instances).items():
        table.add_row(repo, str(count))
    console.print(table)


@dataset_app.command("list")
def dataset_list(
    source: Annotated[str, typer.Option(help="lite | fixtures | path.jsonl")] = "lite",
    limit: Annotated[int, typer.Option()] = 20,
) -> None:
    """List instances from a dataset source."""
    from irtg.data import load_instances

    table = Table("Instance", "Repository", "Base commit", "FAIL_TO_PASS")
    for instance in load_instances(source, limit=limit):
        table.add_row(
            instance.instance_id, instance.repo, instance.base_commit[:10],
            str(len(instance.fail_to_pass)),
        )
    console.print(table)


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------


@app.command()
def index(
    repo_path: Annotated[Path, typer.Argument(help="Path to a checkout.")],
    repo: Annotated[str, typer.Option(help="owner/name for the collection id.")] = "",
    commit: Annotated[str, typer.Option(help="Commit id for the collection id.")] = "",
    rebuild: Annotated[bool, typer.Option(help="Clear the vector store first.")] = False,
    include_tests: Annotated[bool, typer.Option(help="Index test files too.")] = False,
) -> None:
    """Chunk a checkout with tree-sitter and index it."""
    from irtg.rag import clear_vector_store
    from irtg.rag.retrieve import build_code_index
    from irtg.vcs import git_text, is_repo

    if rebuild:
        clear_vector_store()
    name = repo or repo_path.resolve().name
    sha = commit or (git_text(["rev-parse", "HEAD"], repo_path) if is_repo(repo_path) else "head")
    built = build_code_index(
        repo_path, name, sha, include_tests=include_tests, force=True
    )
    console.print(
        f"indexed [bold]{built.count()}[/bold] chunk(s) into {built.collection} "
        f"({built.backend_name}, {built.embedder.name})"
    )


# ---------------------------------------------------------------------------
# run one instance
# ---------------------------------------------------------------------------


@app.command()
def run(
    instance_id: Annotated[str, typer.Argument(help="Instance id, or 'fixture' for the first fixture.")],
    source: Annotated[str, typer.Option(help="Dataset source.")] = "lite",
    condition: Annotated[str, typer.Option(help="Condition.")] = "rag_code_history",
    run_id: Annotated[str, typer.Option()] = "adhoc",
    gold: Annotated[bool, typer.Option(help="Also run the developer's own test.")] = False,
    mutation: Annotated[bool, typer.Option(help="Run mutation scoring.")] = True,
    coverage: Annotated[bool, typer.Option(help="Measure changed-line coverage.")] = True,
    flakiness: Annotated[bool, typer.Option(help="Rerun tests for the gate.")] = True,
    install: Annotated[bool, typer.Option(help="Run the repo's install command.")] = False,
    keep: Annotated[bool, typer.Option(help="Keep worktrees.")] = False,
    save: Annotated[bool, typer.Option(help="Persist to SQLite.")] = True,
    output_json: Annotated[Path | None, typer.Option("--json", help="Write the result as JSON.")] = None,
) -> None:
    """Run the full pipeline for one instance."""
    from irtg.data import load_instances
    from irtg.db import get_store
    from irtg.pipeline import run_pipeline

    if source == "fixtures" and instance_id in ("fixture", "first"):
        instances = load_instances("fixtures")[:1]
    else:
        instances = load_instances(source, instance_ids=[instance_id])
    if not instances:
        console.print(f"[red]instance {instance_id!r} not found in {source}[/red]")
        raise typer.Exit(1)

    instance = instances[0]
    conditions = _conditions(condition)
    results = []
    for cond in conditions:
        result = run_pipeline(
            instance,
            cond,
            run_id=run_id,
            compare_gold=gold,
            run_mutation=mutation,
            run_coverage=coverage,
            run_flakiness=flakiness,
            install_repo=install,
            keep_worktrees=keep,
        )
        results.append(result)
        if save:
            store = get_store()
            store.upsert_instance(instance)
            store.save_result(result)
        _print_result(result)

    if output_json:
        output_json.write_text(
            json.dumps([r.model_dump(mode="json") for r in results], indent=2),
            encoding="utf-8",
        )
        console.print(f"wrote {output_json}")


def _print_result(result) -> None:  # noqa: ANN001
    console.print(
        f"\n[bold]{result.instance_id}[/bold] [{result.condition.label}] "
        + (f"[red]{result.error}[/red]" if result.error else "")
    )
    table = Table("Test", "pre", "post", "FR", "Accepted", "Mut", "Cov", "Gate", "Class", "Score")
    for report in result.tests:
        table.add_row(
            report.test.test_name or report.test.test_id[:8],
            str(report.verdict.pre.status),
            str(report.verdict.post.status),
            "yes" if report.verdict.is_fault_revealing else "no",
            "yes" if report.accepted else "no",
            f"{report.mutation.score:.2f}" if report.mutation.ran else "--",
            f"{report.coverage.changed_line_rate:.0%}" if report.coverage.ran else "--",
            str(report.flakiness_gate.decision),
            str(report.fault_class.label),
            f"{report.score.total:.2f}",
        )
    console.print(table)
    for report in result.tests:
        for reason in report.review_reasons:
            console.print(f"  [yellow]review[/yellow] "
                          f"{report.test.test_name or report.test.test_id[:8]}: {reason}")


# ---------------------------------------------------------------------------
# benchmark
# ---------------------------------------------------------------------------


@app.command()
def bench(
    source: Annotated[str, typer.Option(help="lite | verified | fixtures | path.jsonl")] = "lite",
    limit: Annotated[int | None, typer.Option(help="Number of instances.")] = None,
    repos: Annotated[str | None, typer.Option(help="Comma-separated repo filter.")] = None,
    conditions: Annotated[str, typer.Option(help="Comma-separated, or 'all'.")] = "all",
    run_id: Annotated[str | None, typer.Option(help="Reuse an id to resume.")] = None,
    resume: Annotated[bool, typer.Option(help="Skip completed cells.")] = True,
    use_triage: Annotated[bool, typer.Option(help="Screen instances with Jev first.")] = False,
    gold: Annotated[bool, typer.Option(help="Run the gold test as a baseline.")] = True,
    mutation: Annotated[bool, typer.Option()] = True,
    coverage: Annotated[bool, typer.Option()] = True,
    flakiness: Annotated[bool, typer.Option()] = True,
    install: Annotated[bool, typer.Option(help="Install each repo in its worktrees.")] = False,
    shuffle: Annotated[bool, typer.Option(help="Sample instead of taking the first N.")] = False,
    stop_after_errors: Annotated[int | None, typer.Option(help="Abort after N consecutive errors.")] = None,
    out: Annotated[Path | None, typer.Option(help="Write the markdown report here.")] = None,
) -> None:
    """Run the three-condition ablation sweep."""
    from irtg.bench import render_benchmark_report, run_benchmark
    from irtg.data import load_instances
    from irtg.db import get_store

    instances = load_instances(
        source,
        limit=limit,
        repos=[r.strip() for r in repos.split(",")] if repos else None,
        shuffle=shuffle,
    )
    if not instances:
        console.print("[red]no instances selected[/red]")
        raise typer.Exit(1)

    report = run_benchmark(
        instances,
        conditions=_conditions(conditions),
        run_id=run_id,
        dataset=source,
        resume=resume,
        use_triage=use_triage,
        stop_after_errors=stop_after_errors,
        compare_gold=gold,
        run_mutation=mutation,
        run_coverage=coverage,
        run_flakiness=flakiness,
        install_repo=install,
    )

    results = get_store().load_results(report.run_id)
    markdown = render_benchmark_report(report, results)
    console.print(markdown)
    target = out or (get_settings().data_dir / f"report-{report.run_id}.md")
    target.write_text(markdown, encoding="utf-8")
    console.print(f"\nreport written to [bold]{target}[/bold]")


@app.command("report")
def report_cmd(
    run_id: Annotated[str, typer.Argument(help="Run id, or 'latest'.")] = "latest",
    out: Annotated[Path | None, typer.Option()] = None,
) -> None:
    """Render a completed sweep as markdown."""
    from irtg.bench import render_benchmark_report
    from irtg.db import get_store
    from irtg.models import BenchmarkReport

    store = get_store()
    runs = store.list_runs()
    if not runs:
        console.print("[red]no runs recorded[/red]")
        raise typer.Exit(1)
    if run_id == "latest":
        run_id = runs[0]["run_id"]

    row = next((r for r in runs if r["run_id"] == run_id), None)
    if row is None:
        console.print(f"[red]run {run_id!r} not found[/red]")
        raise typer.Exit(1)

    results = store.load_results(run_id)
    report = BenchmarkReport(
        run_id=run_id,
        dataset=row["dataset"],
        n_instances=row["n_instances"],
        jev_enabled=bool(row["jev_enabled"]),
        groq_enabled=bool(row["groq_enabled"]),
        generation_backend=row["generation_backend"] if "generation_backend" in row.keys() else "",
        decision_backend=row["decision_backend"] if "decision_backend" in row.keys() else "",
        conditions=store.load_metrics(run_id),
        notes=json.loads(row["notes"] or "[]"),
    )
    markdown = render_benchmark_report(report, results)
    if out:
        out.write_text(markdown, encoding="utf-8")
        console.print(f"wrote {out}")
    else:
        console.print(markdown)


@app.command()
def runs() -> None:
    """List recorded benchmark runs."""
    from irtg.db import get_store

    table = Table("Run", "Dataset", "Instances", "Jev", "Groq", "Started", "Finished")
    for row in get_store().list_runs():
        table.add_row(
            row["run_id"], row["dataset"], str(row["n_instances"]),
            "yes" if row["jev_enabled"] else "no",
            "yes" if row["groq_enabled"] else "no",
            (row["started_at"] or "")[:19], (row["finished_at"] or "-")[:19],
        )
    console.print(table)


# ---------------------------------------------------------------------------
# triage / mining
# ---------------------------------------------------------------------------


@app.command("triage")
def triage_cmd(
    source: Annotated[str, typer.Option("--source", help="Dataset source.")] = "lite",
    limit: Annotated[int | None, typer.Option()] = 24,
) -> None:
    """Screen instances for suitability before spending generation budget."""
    from irtg.data import load_instances
    from irtg.jev import triage

    instances = load_instances(source, limit=limit)
    report = triage(instances)
    table = Table("Instance", "Keep", "Behavioural", "Unit-testable", "Self-contained",
                  "Difficulty", "Reason")
    for verdict in report.verdicts:
        table.add_row(
            verdict.instance_id,
            "yes" if verdict.keep else "no",
            f"{verdict.behavioural:.2f}",
            f"{verdict.unit_testable:.2f}",
            f"{verdict.self_contained:.2f}",
            f"{verdict.difficulty:.2f}",
            verdict.reason or "-",
        )
    console.print(table)
    console.print(f"kept {len(report.kept)}/{len(report.verdicts)} (source: {report.source})")


@app.command()
def mine(
    repo: Annotated[str, typer.Argument(help="owner/name, e.g. encode/httpx")],
    limit: Annotated[int, typer.Option(help="Max instances to mine.")] = 20,
    max_commits: Annotated[int, typer.Option(help="How far back to walk.")] = 600,
    out: Annotated[Path | None, typer.Option(help="jsonl output path.")] = None,
) -> None:
    """Mine bug-fix commits from a live repository into benchmark instances."""
    from irtg.data.mining import mine_repository

    instances = mine_repository(repo, limit=limit, max_commits=max_commits, out=out)
    table = Table("Instance", "Base commit", "FAIL_TO_PASS", "Files")
    for instance in instances:
        table.add_row(
            instance.instance_id, instance.base_commit[:10],
            str(len(instance.fail_to_pass)),
            str(instance.patch.count("diff --git")),
        )
    console.print(table)
    console.print(f"mined [bold]{len(instances)}[/bold] instance(s) from {repo}")


# ---------------------------------------------------------------------------
# github / serving
# ---------------------------------------------------------------------------


@app.command()
def pr(
    repo: Annotated[str, typer.Argument(help="owner/name")],
    number: Annotated[int, typer.Argument(help="Pull request number")],
    condition: Annotated[str, typer.Option()] = "rag_code_history",
    post: Annotated[bool, typer.Option(help="Post the comment to GitHub.")] = False,
) -> None:
    """Analyse a real pull request and render (optionally post) the comment."""
    from irtg.api.github_bot import analyse_pull_request

    outcome = analyse_pull_request(
        repo, number, condition=Condition(condition), post=post
    )
    console.print(outcome.comment)
    if outcome.comment_url:
        console.print(f"\nposted: {outcome.comment_url}")


@app.command()
def serve(
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8000,
    reload: Annotated[bool, typer.Option()] = False,
) -> None:
    """Start the webhook receiver and reporting API."""
    import uvicorn

    console.print(f"serving on http://{host}:{port} (docs at /docs)")
    uvicorn.run("irtg.api.main:app", host=host, port=port, reload=reload)


@app.command()
def dashboard(
    port: Annotated[int, typer.Option()] = 8501,
    headless: Annotated[bool, typer.Option(help="Do not open a browser.")] = False,
) -> None:
    """Launch the Streamlit results dashboard."""
    import subprocess

    target = Path(__file__).parent.parent / "dashboard" / "app.py"
    if not target.exists():
        console.print(f"[red]dashboard not found at {target}[/red]")
        raise typer.Exit(1)
    cmd = [
        sys.executable, "-m", "streamlit", "run", str(target),
        "--server.port", str(port),
    ]
    if headless:
        cmd += ["--server.headless", "true"]
    console.print(f"dashboard on http://localhost:{port}")
    subprocess.run(cmd, check=False)


@app.command("score")
def score_cmd(
    run_id: Annotated[str, typer.Argument(help="Run id, or 'latest'.")] = "latest",
    json_out: Annotated[
        Path | None, typer.Option("--json", help="Write JSON here.")
    ] = None,
) -> None:
    """Per-repository scorecard: can IRTG produce usable tests for this codebase?"""
    from irtg.bench.scorecard import WEIGHTS, all_scorecards, gold_map_from_results
    from irtg.db import get_store

    store = get_store()
    runs_list = store.list_runs()
    if not runs_list:
        console.print("[red]no runs recorded[/red]")
        raise typer.Exit(1)
    if run_id == "latest":
        run_id = runs_list[0]["run_id"]

    results = store.load_results(run_id)
    if not results:
        console.print(f"[red]no results for run {run_id!r}[/red]")
        raise typer.Exit(1)

    cards = all_scorecards(results, gold_fault_revealing=gold_map_from_results(results))
    table = Table(
        "Repository", "Grade", "Score", "Yield", "Oracle", "Reach", "Reliab.",
        "Harness", "Confidence",
        title=f"IRTG scorecard — {run_id}",
    )
    for card in cards:
        table.add_row(
            card.repo,
            card.grade,
            f"{card.composite:.2f}",
            f"{card.yield_score:.2f}",
            f"{card.oracle_strength:.2f}",
            f"{card.reach:.2f}",
            f"{card.reliability:.2f}",
            f"{card.harness_fidelity:.2f}" + ("" if card.harness_measured else "*"),
            card.confidence,
        )
    console.print(table)
    console.print(
        "weights: "
        + ", ".join(f"{k} {v:.0%}" for k, v in WEIGHTS.items())
        + "   (* = not measured, scored neutral)"
    )

    for card in cards:
        console.print(f"\n[bold]{card.repo}[/bold] — {card.verdict}")
        console.print(f"  next step: {card.advice()}")
        for warning in card.warnings:
            console.print(f"  [yellow]warning:[/yellow] {warning}")

    if json_out:
        json_out.write_text(
            json.dumps([c.__dict__ for c in cards], indent=2, default=str),
            encoding="utf-8",
        )
        console.print(f"\nwrote {json_out}")


@app.command("cost")
def cost_cmd(
    run_id: Annotated[str, typer.Argument(help="Run id, or 'latest'.")] = "latest",
    project_to: Annotated[int, typer.Option(help="Project the cost to N changes.")] = 300,
) -> None:
    """Measured compute for a run, plus an estimated bill and a projection."""
    from irtg.bench.cost import build_cost_report
    from irtg.db import get_store

    store = get_store()
    runs_list = store.list_runs()
    if not runs_list:
        console.print("[red]no runs recorded[/red]")
        raise typer.Exit(1)
    if run_id == "latest":
        run_id = runs_list[0]["run_id"]

    report = build_cost_report(
        store.load_results(run_id), store.decision_stats(run_id)
    )
    table = Table("Measure", "Value", title=f"Compute — {run_id}")
    for label, value in (
        ("changes", report.n_instances),
        ("pipeline runs (change x config)", report.n_cells),
        ("generated tests", report.n_tests),
        ("generative calls", report.llm_calls),
        ("tokens in / out", f"{report.prompt_tokens:,} / {report.completion_tokens:,}"),
        ("decision calls", report.decision_calls),
        ("typed questions", report.decision_questions),
        ("mean decision latency", f"{report.mean_decision_latency_ms:.0f} ms"),
        ("sandbox test runs", report.sandbox_runs),
        ("wall time", f"{report.wall_seconds / 60:.1f} min"),
        ("estimated cost (USD)", f"${report.generation_usd:.4f}"),
        ("estimated per change", f"${report.usd_per_instance:.4f}"),
    ):
        table.add_row(label, str(value))
    console.print(table)
    console.print(
        "[dim]Counts and seconds are measured. Dollar figures are estimates from a "
        "hardcoded price table in irtg/bench/cost.py.[/dim]"
    )

    projection = report.projected(project_to)
    if projection:
        console.print(f"\nProjected to {project_to} changes x 3 configurations:")
        console.print(f"  {projection}")

    savings = report.decision_savings_with_jev()
    if savings:
        console.print(
            f"\nTyped decisions ran on a chat model: "
            f"{savings['measured_latency_s']:.0f}s measured vs "
            f"{savings['jev_projected_latency_s']:.0f}s projected on Jev "
            f"({savings['latency_speedup']:.1f}x)."
        )


if __name__ == "__main__":
    app()
