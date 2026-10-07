"""Feature 1: the live GitHub PR bot.

Given a pull request, fetch its diff, run the pipeline against the PR's base
commit, and post the result as a single comment that it updates in place on later
pushes rather than stacking new ones.

The only real difference from the benchmark path is where the "fix" comes from: on
a PR, the diff *is* the change under test, and the base commit is the pre-change
tree. There is no gold test and no FAIL_TO_PASS list, so the fault-revealing
determination is the only ground truth available -- which is precisely why it is
the metric this project is built around.

Posting is off unless `IRTG_GITHUB_POST_COMMENTS=true` **and** `--post` is passed.
Writing to someone's pull request is not a side effect to enable by accident.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from irtg.bench.report import comment_marker, render_pr_comment
from irtg.config import get_settings
from irtg.db import get_store
from irtg.log import get_logger
from irtg.models import BenchInstance, Condition, InstanceResult
from irtg.pipeline import run_pipeline

log = get_logger(__name__)


@dataclass(slots=True)
class PRAnalysis:
    repo: str
    pr_number: int
    head_sha: str = ""
    base_sha: str = ""
    comment: str = ""
    comment_url: str = ""
    result: InstanceResult | None = None
    posted: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.result is not None and not self.result.error


# ---------------------------------------------------------------------------
# github access
# ---------------------------------------------------------------------------


def _client() -> Any:
    settings = get_settings()
    if not settings.github_token:
        raise RuntimeError("IRTG_GITHUB_TOKEN is not set")
    try:
        from github import Auth, Github
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("PyGithub is required for the PR bot") from exc
    return Github(auth=Auth.Token(settings.github_token))


def fetch_pull_request(repo: str, number: int) -> dict[str, Any]:
    """Diff, base commit and metadata for a pull request."""
    import httpx

    settings = get_settings()
    headers = {"Accept": "application/vnd.github+json"}
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"

    url = f"https://api.github.com/repos/{repo}/pulls/{number}"
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        meta = client.get(url, headers=headers)
        meta.raise_for_status()
        payload = meta.json()
        diff = client.get(
            url, headers={**headers, "Accept": "application/vnd.github.v3.diff"}
        )
        diff.raise_for_status()

    return {
        "title": payload.get("title") or "",
        "body": payload.get("body") or "",
        "head_sha": (payload.get("head") or {}).get("sha") or "",
        "base_sha": (payload.get("base") or {}).get("sha") or "",
        "diff": diff.text,
        "draft": bool(payload.get("draft")),
        "state": payload.get("state") or "",
    }


def instance_from_pull_request(
    repo: str, number: int, payload: dict[str, Any]
) -> BenchInstance:
    """Represent a PR as a `BenchInstance` so the pipeline is unchanged.

    `base_sha` is the pre-change tree and the PR diff is the fix. `test_patch` is
    empty and `fail_to_pass` is empty: on a live PR there is no ground truth to
    compare against, only the pre/post execution evidence.
    """
    problem = payload["title"]
    if payload.get("body"):
        problem += "\n\n" + payload["body"][:4000]
    return BenchInstance(
        instance_id=f"{repo.replace('/', '__')}-pr{number}",
        repo=repo,
        base_commit=payload["base_sha"],
        patch=payload["diff"],
        test_patch="",
        problem_statement=problem,
        source=f"pr:{repo}#{number}",
    )


# ---------------------------------------------------------------------------
# commenting
# ---------------------------------------------------------------------------


def upsert_comment(repo: str, number: int, body: str) -> str:
    """Post the comment, replacing IRTG's previous one if there is one."""
    client = _client()
    repository = client.get_repo(repo)
    issue = repository.get_issue(number=number)
    marker = comment_marker()

    for comment in issue.get_comments():
        if marker in (comment.body or ""):
            comment.edit(body)
            log.info("updated existing IRTG comment on %s#%d", repo, number)
            return comment.html_url

    created = issue.create_comment(body)
    log.info("posted IRTG comment on %s#%d", repo, number)
    return created.html_url


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def analyse_pull_request(
    repo: str,
    number: int,
    *,
    condition: Condition = Condition.RAG_CODE_HISTORY,
    post: bool = False,
    run_id: str = "",
    payload: dict[str, Any] | None = None,
    **pipeline_options: Any,
) -> PRAnalysis:
    """Run the pipeline against a pull request and render the comment."""
    settings = get_settings()
    analysis = PRAnalysis(repo=repo, pr_number=number)

    try:
        data = payload or fetch_pull_request(repo, number)
    except Exception as exc:  # noqa: BLE001
        analysis.notes.append(f"could not fetch the pull request: {exc}")
        analysis.comment = (
            f"{comment_marker()}\n## IRTG\n\nCould not fetch this pull request: {exc}\n"
        )
        return analysis

    analysis.head_sha = data.get("head_sha", "")
    analysis.base_sha = data.get("base_sha", "")

    instance = instance_from_pull_request(repo, number, data)
    # Mutation and coverage are the expensive steps; a PR comment wants to be fast,
    # and the fault-revealing verdict plus the gates carry the useful signal.
    options = {
        "run_mutation": False,
        "run_coverage": True,
        "run_flakiness": True,
        "check_regressions": False,
        "compare_gold": False,
        **pipeline_options,
    }
    result = run_pipeline(
        instance, condition, run_id=run_id or f"pr-{repo.replace('/', '__')}-{number}",
        **options,
    )
    analysis.result = result
    analysis.comment = render_pr_comment(result, repo=repo, pr_number=number)

    store = get_store()
    store.upsert_instance(instance)
    store.save_result(result)

    if post:
        if not settings.github_post_comments:
            analysis.notes.append(
                "posting refused: IRTG_GITHUB_POST_COMMENTS is not enabled"
            )
            log.warning(analysis.notes[-1])
        else:
            try:
                analysis.comment_url = upsert_comment(repo, number, analysis.comment)
                analysis.posted = True
            except Exception as exc:  # noqa: BLE001
                analysis.notes.append(f"could not post the comment: {exc}")
                log.error(analysis.notes[-1])

    store.record_pr_run(
        repo,
        number,
        analysis.head_sha,
        run_id=result.run_id,
        comment_url=analysis.comment_url,
        payload={
            "condition": str(condition),
            "tests": len(result.tests),
            "fault_revealing": sum(1 for t in result.tests if t.verdict.is_fault_revealing),
            "notes": analysis.notes,
        },
    )
    return analysis


def analyse_local_diff(
    repo_path: Path | str,
    diff_text: str,
    *,
    base_commit: str = "HEAD",
    condition: Condition = Condition.RAG_CODE_HISTORY,
    problem_statement: str = "",
    **pipeline_options: Any,
) -> InstanceResult:
    """The same analysis for an uncommitted local diff -- useful in CI pre-merge."""
    from irtg.vcs import git_text

    repo_path = Path(repo_path)
    sha = git_text(["rev-parse", base_commit], repo_path, check=False) or base_commit
    instance = BenchInstance(
        instance_id=f"local-{repo_path.name}-{sha[:8]}",
        repo=f"local/{repo_path.name}",
        base_commit=sha,
        patch=diff_text,
        problem_statement=problem_statement or "Local diff under test.",
        source="local",
        local_path=str(repo_path),
    )
    return run_pipeline(instance, condition, run_id="local", **pipeline_options)
