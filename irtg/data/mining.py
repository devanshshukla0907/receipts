"""Secondary dataset: mine a live repository for bug-fix commits.

SWE-bench is curated, and curation is itself a confound -- its instances were
selected partly because they *have* clean developer regression tests. A pipeline
tuned on it might be tuned on that selection. Mining a repository outside the
benchmark (httpx, fastapi) tests whether the result generalises.

A commit qualifies as an instance when it:

1. changes at least one non-test Python source file, **and**
2. adds or changes at least one test in the same commit -- that test is the
   ground truth, exactly as `test_patch` is in SWE-bench, **and**
3. reads like a fix rather than a feature or a refactor.

The commit is then split into a source patch (the fix) and a test patch (the
ground truth), with `base_commit` set to the commit's parent. That is the same
shape SWE-bench provides, so the rest of the pipeline needs no special case.

PyDriller is used when available; otherwise plain git log, which is enough for
this.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from irtg.config import get_settings
from irtg.data.swebench import write_jsonl
from irtg.diff.parse import is_test_path, parse_patch, split_source_and_test_patch
from irtg.log import get_logger
from irtg.models import BenchInstance
from irtg.vcs import commit_log, ensure_checkout, git_text

log = get_logger(__name__)

_FIX_PATTERN = re.compile(
    r"\b(fix(e[sd])?|bug|regression|crash|broken|incorrect|wrong|"
    r"raise[sd]?\s+(an?\s+)?\w*error|edge\s*case|off[- ]by[- ]one|"
    r"typeerror|valueerror|attributeerror|keyerror|indexerror)\b",
    re.IGNORECASE,
)
_EXCLUDE_PATTERN = re.compile(
    r"\b(merge|revert|bump|release|changelog|typo|docs?|documentation|"
    r"lint|format(ting)?|style|rename|refactor|deprecat|test[- ]only)\b",
    re.IGNORECASE,
)

#: A fix should be small enough that a single unit test can plausibly pin it down.
MAX_SOURCE_FILES = 3
MAX_CHURN = 150


def looks_like_fix(subject: str, body: str = "") -> bool:
    text = f"{subject}\n{body}"
    if _EXCLUDE_PATTERN.search(subject):
        return False
    return bool(_FIX_PATTERN.search(text))


def _node_ids_from_test_patch(test_patch: str) -> list[str]:
    """Recover pytest node ids for the tests the commit added.

    Only *added* test functions count: a modified existing test may already have
    been passing, which would make it useless as ground truth.
    """
    out: list[str] = []
    current_file = ""
    for line in test_patch.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
        elif line.startswith("+") and not line.startswith("+++"):
            match = re.match(r"\+\s*(?:async\s+)?def\s+(test_\w+)", line)
            if match and current_file:
                out.append(f"{current_file}::{match.group(1)}")
    return list(dict.fromkeys(out))


def _candidate_commits(
    repo_path: Path, *, max_commits: int, branch: str = "HEAD"
) -> Iterator[tuple[str, str, str]]:
    """(sha, subject, body) for plausible fix commits, newest first."""
    for record in commit_log(repo_path, limit=max_commits, before=branch):
        if looks_like_fix(record.subject, record.body):
            yield record.sha, record.subject, record.body


def _commit_patch(repo_path: Path, sha: str) -> str:
    return git_text(
        ["show", "--format=", "--unified=3", "--no-color", sha], repo_path, check=False
    )


def mine_repository(
    repo: str,
    *,
    limit: int = 20,
    max_commits: int = 600,
    branch: str = "HEAD",
    out: Path | str | None = None,
    use_pydriller: bool = True,
) -> list[BenchInstance]:
    """Mine `repo` into `BenchInstance`s, newest qualifying commits first."""
    settings = get_settings()
    repo_path = ensure_checkout(repo)
    # A blobless clone has no file contents until asked; mining needs them.
    git_text(["fetch", "--quiet", "origin", branch], repo_path, check=False)

    instances: list[BenchInstance] = []
    seen = 0

    if use_pydriller:
        try:
            instances = _mine_with_pydriller(repo, repo_path, limit=limit,
                                            max_commits=max_commits)
            if instances:
                if out:
                    write_jsonl(out, instances)
                return instances
        except ImportError:
            log.info("pydriller not installed; falling back to git log")
        except Exception as exc:  # noqa: BLE001
            log.warning("pydriller mining failed (%s); falling back to git log", exc)

    for sha, subject, _body in _candidate_commits(
        repo_path, max_commits=max_commits, branch=branch
    ):
        seen += 1
        instance = _build_instance(repo, repo_path, sha, subject)
        if instance is None:
            continue
        instances.append(instance)
        log.info("mined %s: %s", instance.instance_id, subject[:80])
        if len(instances) >= limit:
            break

    log.info("mined %d instance(s) from %d candidate commit(s) in %s",
             len(instances), seen, repo)
    if out:
        write_jsonl(out, instances)
    elif instances:
        write_jsonl(
            settings.dataset_cache_dir / f"mined-{repo.replace('/', '__')}.jsonl", instances
        )
    return instances


def _build_instance(
    repo: str, repo_path: Path, sha: str, subject: str
) -> BenchInstance | None:
    patch = _commit_patch(repo_path, sha)
    if not patch.strip():
        return None

    source_patch, test_patch = split_source_and_test_patch(patch)
    if not source_patch.strip() or not test_patch.strip():
        return None

    parsed = parse_patch(source_patch)
    python_files = [f for f in parsed.source_files if f.path.endswith(".py")]
    if not python_files or len(python_files) > MAX_SOURCE_FILES:
        return None
    if parsed.total_churn > MAX_CHURN:
        return None

    node_ids = _node_ids_from_test_patch(test_patch)
    if not node_ids:
        return None

    parent = git_text(["rev-parse", f"{sha}^"], repo_path, check=False)
    if not parent:
        return None

    return BenchInstance(
        instance_id=f"{repo.replace('/', '__')}-{sha[:10]}",
        repo=repo,
        base_commit=parent,
        patch=source_patch,
        test_patch=test_patch,
        problem_statement=(
            f"{subject}\n\n"
            "Mined from a fix commit in this repository. The developer's own test for "
            "this fix is held out as ground truth and is not present in the tree under "
            "test."
        ),
        fail_to_pass=node_ids,
        pass_to_pass=[],
        source=f"mined:{repo}",
        local_path=str(repo_path),
    )


def _mine_with_pydriller(
    repo: str, repo_path: Path, *, limit: int, max_commits: int
) -> list[BenchInstance]:
    """PyDriller path: richer per-file metadata, same output shape."""
    from pydriller import Repository  # type: ignore[import-not-found]

    instances: list[BenchInstance] = []
    scanned = 0
    for commit in Repository(str(repo_path), only_no_merge=True, order="reverse").traverse_commits():
        scanned += 1
        if scanned > max_commits or len(instances) >= limit:
            break
        if not looks_like_fix(commit.msg.splitlines()[0] if commit.msg else "", commit.msg or ""):
            continue

        touched = [m.new_path or m.old_path or "" for m in commit.modified_files]
        source_files = [
            p for p in touched if p.endswith(".py") and not is_test_path(p)
        ]
        test_files = [p for p in touched if p.endswith(".py") and is_test_path(p)]
        if not source_files or not test_files or len(source_files) > MAX_SOURCE_FILES:
            continue

        instance = _build_instance(repo, repo_path, commit.hash, commit.msg.splitlines()[0])
        if instance is None:
            continue
        instances.append(instance)
        log.info("mined %s (pydriller): %s", instance.instance_id,
                 commit.msg.splitlines()[0][:80])

    log.info("pydriller scanned %d commit(s), mined %d", scanned, len(instances))
    return instances


def summarise(instances: Sequence[BenchInstance]) -> dict[str, int]:
    return {
        "instances": len(instances),
        "with_ground_truth": sum(1 for i in instances if i.fail_to_pass),
        "mean_patch_lines": (
            round(sum(i.patch.count("\n") for i in instances) / len(instances))
            if instances
            else 0
        ),
    }
