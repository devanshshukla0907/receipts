"""Retrieval: build the query from the diff, fetch context, return a bundle.

The query is constructed from the diff rather than from the problem statement
alone, because the diff is the one input guaranteed to exist in the PR-bot path
(an issue description is not).

Note what is *excluded* from retrieval: the files the diff itself changed. Their
source is always supplied to the generator separately as the anchor context, so
letting them also win the retrieval slots would inflate the RAG conditions with
context the LLM-only condition effectively already has.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from irtg.chunking import chunk_repo
from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    ChangeSummary,
    Condition,
    ParsedDiff,
    RetrievalBundle,
)
from irtg.rag.embed import Embedder, get_embedder, is_semantic
from irtg.rag.history import mine_history_chunks
from irtg.rag.store import ChunkIndex

log = get_logger(__name__)

_QUERY_MAX_CHARS = 4000


# ---------------------------------------------------------------------------
# indexing
# ---------------------------------------------------------------------------


def build_code_index(
    repo_path: Path | str,
    repo: str,
    commit: str,
    *,
    embedder: Embedder | None = None,
    include_tests: bool = False,
    max_files: int | None = None,
    force: bool = False,
) -> ChunkIndex:
    """Index (or reuse) the code channel for a repo at a commit."""
    settings = get_settings()
    index = ChunkIndex(repo, commit, channel="code", embedder=embedder)
    if index.count() and not force:
        log.debug("reusing code index %s (%d chunks)", index.collection, index.count())
        return index
    chunks = chunk_repo(
        repo_path,
        repo=repo,
        commit=commit,
        include_tests=include_tests,
        max_files=max_files if max_files is not None else settings.index_max_files,
    )
    index.add(chunks)
    return index


def build_history_index(
    repo_path: Path | str,
    repo: str,
    commit: str,
    *,
    paths: Sequence[str],
    embedder: Embedder | None = None,
    force: bool = False,
) -> ChunkIndex:
    """Index the history channel for the files a diff touches."""
    index = ChunkIndex(repo, commit, channel="history", embedder=embedder)
    if index.count() and not force:
        return index
    chunks = mine_history_chunks(repo_path, repo, paths=list(paths), before=commit)
    index.add(chunks)
    return index


# ---------------------------------------------------------------------------
# query construction
# ---------------------------------------------------------------------------


def build_query(
    instance: BenchInstance,
    parsed: ParsedDiff,
    *,
    summary: ChangeSummary | None = None,
    anchors: Sequence[str] = (),
) -> str:
    """Compose the retrieval query.

    Ordered by signal strength: changed symbol names first (the strongest cue for
    both lexical and semantic backends), then the changed code itself, then the
    issue text, which is the noisiest part.
    """
    parts: list[str] = []

    symbols = list(
        dict.fromkeys(
            s.qualname for s in parsed.changed_symbols if not s.qualname.startswith("<")
        )
    )[:12]
    if symbols:
        parts.append("changed symbols: " + ", ".join(symbols))
    paths = [f.path for f in parsed.source_files]
    if paths:
        parts.append("changed files: " + ", ".join(paths[:8]))

    if summary:
        if summary.summary:
            parts.append(f"change: {summary.summary}")
        if summary.trigger_conditions:
            parts.append("triggers: " + "; ".join(summary.trigger_conditions[:6]))

    for anchor in list(anchors)[:3]:
        parts.append(anchor)

    if instance.problem_statement:
        parts.append("issue: " + instance.problem_statement[:1200])

    query = "\n".join(parts)
    return query[:_QUERY_MAX_CHARS]


# ---------------------------------------------------------------------------
# retrieval
# ---------------------------------------------------------------------------


def retrieve(
    instance: BenchInstance,
    repo_path: Path | str,
    condition: Condition,
    parsed: ParsedDiff,
    *,
    summary: ChangeSummary | None = None,
    anchors: Sequence[str] = (),
    embedder: Embedder | None = None,
    top_k: int | None = None,
    history_k: int | None = None,
    index_force: bool = False,
) -> RetrievalBundle:
    """Retrieve context for one (instance, condition).

    Condition 1 (`llm_only`) returns an empty bundle -- deliberately, so the
    baseline arm shares every other code path with the RAG arms and the only
    difference measured is the retrieved context.
    """
    settings = get_settings()
    bundle = RetrievalBundle(condition=condition)
    if not condition.uses_rag:
        return bundle

    embedder = embedder or get_embedder()
    query = build_query(instance, parsed, summary=summary, anchors=anchors)
    bundle.query = query
    changed_paths = [f.path for f in parsed.source_files]

    code_index = build_code_index(
        repo_path, instance.repo, instance.base_commit, embedder=embedder, force=index_force
    )
    bundle.code_chunks = code_index.search(
        query,
        top_k or settings.retrieval_top_k,
        exclude_paths=changed_paths,
    )

    if condition.uses_history:
        history_index = build_history_index(
            repo_path,
            instance.repo,
            instance.base_commit,
            paths=changed_paths,
            embedder=embedder,
            force=index_force,
        )
        bundle.history_chunks = history_index.search(
            query, history_k or settings.retrieval_history_top_k
        )

    log.info(
        "retrieved %d code + %d history chunk(s) for %s [%s, embedder=%s%s]",
        len(bundle.code_chunks),
        len(bundle.history_chunks),
        instance.instance_id,
        condition,
        embedder.name,
        "" if is_semantic(embedder) else ", lexical-only",
    )
    return bundle


def render_context(
    bundle: RetrievalBundle,
    *,
    max_chars: int = 9000,
    only_kept: bool = True,
) -> str:
    """Render retrieved context for a prompt, budgeted, best-ranked first."""
    code = bundle.kept_code if only_kept else bundle.code_chunks
    history = bundle.kept_history if only_kept else bundle.history_chunks
    if not code and not history:
        return ""

    blocks: list[str] = []
    used = 0

    def add(title: str, body: str) -> bool:
        nonlocal used
        block = f"### {title}\n```python\n{body}\n```"
        if used + len(block) > max_chars:
            return False
        blocks.append(block)
        used += len(block)
        return True

    if code:
        blocks.append("## Repository context (retrieved)")
        for item in code:
            if not add(item.chunk.header, item.chunk.text):
                break

    if history:
        remaining = max_chars - used
        if remaining > 600:
            blocks.append("## Related history (retrieved)")
            for item in history:
                block = f"### {item.chunk.qualname}\n{item.chunk.text}"
                if used + len(block) > max_chars:
                    break
                blocks.append(block)
                used += len(block)

    return "\n\n".join(blocks)
