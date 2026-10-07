"""The history retrieval channel (condition 3 of the ablation).

Hypothesis being tested: past commits touching the same code carry information a
snapshot of the code does not -- how this function has broken before, what the
maintainers wrote tests for, which edge cases recur. If that is true, condition 3
should beat condition 2 on fault-revealing rate. If it is not, the ablation says
so, which is equally publishable.

Leakage control: every commit is taken strictly *before* the instance's
`base_commit`, and the gold fix and its test are excluded by construction. A
history channel that could see the fix would make the whole benchmark
meaningless.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import ChunkKind, CodeChunk
from irtg.vcs import CommitRecord, commit_log

log = get_logger(__name__)

_BUGFIX_HINTS = (
    "fix", "bug", "regress", "crash", "error", "raise", "incorrect", "wrong",
    "edge case", "off-by-one", "none", "null", "boundary", "overflow", "fail",
)


def looks_like_bugfix(record: CommitRecord) -> bool:
    text = f"{record.subject}\n{record.body}".lower()
    return any(hint in text for hint in _BUGFIX_HINTS)


def commit_to_chunk(
    record: CommitRecord, *, repo: str, paths: Sequence[str] = (), include_diff: bool = True
) -> CodeChunk:
    """Render a commit as an embeddable, quotable context chunk."""
    touched = [f for f in record.files if not paths or f in set(paths)] or record.files
    lines = [
        f"commit {record.short} ({record.date[:10]})",
        f"subject: {record.subject}",
    ]
    if record.body:
        lines.append(f"message: {record.body[:800]}")
    if touched:
        lines.append("files: " + ", ".join(touched[:8]))
    if include_diff and record.diff:
        lines.append("diff:\n" + record.diff)
    return CodeChunk(
        repo=repo,
        commit=record.sha,
        path=touched[0] if touched else "<history>",
        qualname=f"commit:{record.short}",
        kind=ChunkKind.COMMIT,
        start_line=0,
        end_line=0,
        text="\n".join(lines),
        language="text",
        channel="history",
    )


def mine_history_chunks(
    repo_path: Path | str,
    repo: str,
    *,
    paths: Sequence[str],
    before: str,
    limit: int | None = None,
    prefer_bugfixes: bool = True,
    include_diff: bool = True,
) -> list[CodeChunk]:
    """History chunks for the files a diff touches, oldest exclusions applied.

    `before` must be the instance's `base_commit`; `{before}~1` is used so the
    fix commit itself can never appear.
    """
    settings = get_settings()
    limit = limit or max(settings.retrieval_history_top_k * 4, 20)
    if not paths:
        return []

    # `~1` excludes base_commit itself; fall back to base_commit for a root commit.
    bound = f"{before}~1" if before else "HEAD"
    records = commit_log(
        repo_path, paths=list(paths), limit=limit, before=bound, include_diff=include_diff
    )
    if not records and before:
        records = commit_log(
            repo_path, paths=list(paths), limit=limit, before=before, include_diff=include_diff
        )
        records = [r for r in records if r.sha != before]

    if prefer_bugfixes:
        # Stable partition: bug-fix-looking commits first, recency preserved inside
        # each group. Nothing is dropped -- relevance filtering is Jev's job.
        records = [r for r in records if looks_like_bugfix(r)] + [
            r for r in records if not looks_like_bugfix(r)
        ]

    chunks = [commit_to_chunk(r, repo=repo, paths=paths, include_diff=include_diff)
              for r in records]
    log.info("mined %d history chunk(s) for %s before %s", len(chunks), repo, bound[:12])
    return chunks
