"""The thing being checked: a change from `base` to `head` in a local git repo.

Design notes
------------
* **Merge-base, not base tip.** A PR is reviewed against the commit it branched
  from. Diffing against the moving tip of `main` would attribute other people's
  merged work to this PR. `git merge-base base head` is what GitHub's "Files
  changed" tab shows, so Receipts sees the same diff the reviewer sees.
* **Renames are off** (`--no-renames`): a rename becomes delete + add. That keeps
  the revert step exact -- restore every old path, delete every new path --
  instead of relying on git's similarity heuristic.
* **Test ids come from the AST of the head tree**, not from a regex over the
  diff, so decorators, classes and multi-line signatures are handled.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from irtg.diff.parse import changed_line_map, is_test_path, split_source_and_test_patch
from irtg.receipts.models import SubjectSummary
from irtg.vcs import GitError, file_at_commit, git, git_text, is_repo


class SubjectError(ValueError):
    """The repository or refs given to Receipts cannot be used."""


@dataclass(slots=True)
class ChangedFile:
    path: str
    status: str                 # A, M, D (renames are split into D + A)

    @property
    def is_python(self) -> bool:
        return self.path.endswith(".py")

    @property
    def is_test(self) -> bool:
        return is_test_path(self.path)


@dataclass(slots=True)
class Subject:
    repo: Path
    base_ref: str
    head_ref: str
    base_sha: str
    head_sha: str
    merge_base: str
    patch: str
    source_patch: str
    test_patch: str
    files: list[ChangedFile] = field(default_factory=list)
    pr_test_ids: list[str] = field(default_factory=list)
    commit_messages: list[str] = field(default_factory=list)

    # ---------------------------------------------------------------- views
    @property
    def source_files(self) -> list[ChangedFile]:
        """Non-test Python files: the code the PR claims to fix."""
        return [f for f in self.files if f.is_python and not f.is_test]

    @property
    def test_files(self) -> list[ChangedFile]:
        return [f for f in self.files if f.is_test and f.is_python]

    @property
    def other_files(self) -> list[ChangedFile]:
        return [f for f in self.files if not f.is_python]

    @property
    def non_test_files(self) -> list[ChangedFile]:
        """Everything the revert step must undo (source, data files, configs)."""
        return [f for f in self.files if not f.is_test]

    def summary(self) -> SubjectSummary:
        return SubjectSummary(
            repo_path=str(self.repo),
            base_ref=self.base_ref,
            head_ref=self.head_ref,
            base_sha=self.base_sha,
            head_sha=self.head_sha,
            merge_base_sha=self.merge_base,
            source_files=[f.path for f in self.source_files],
            test_files=[f.path for f in self.test_files],
            other_files=[f.path for f in self.other_files],
            pr_test_ids=list(self.pr_test_ids),
        )

    def read(self, commit: str, path: str) -> str | None:
        return file_at_commit(self.repo, commit, path)


# ---------------------------------------------------------------------------
# construction
# ---------------------------------------------------------------------------


def _resolve(repo: Path, ref: str) -> str:
    try:
        return git_text(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo)
    except GitError as exc:
        raise SubjectError(f"cannot resolve ref {ref!r} in {repo}: {exc.stderr.strip()}") from exc


def load_subject(repo: Path | str, base: str, head: str = "HEAD") -> Subject:
    """Resolve refs, compute the merge-base diff and the PR's own test ids."""
    repo = Path(repo).resolve()
    if not is_repo(repo):
        raise SubjectError(f"{repo} is not a git repository")

    base_sha = _resolve(repo, base)
    head_sha = _resolve(repo, head)
    mb = git(["merge-base", base_sha, head_sha], repo, check=False)
    if mb.returncode != 0:
        raise SubjectError(f"{base} and {head} share no history (no merge-base)")
    merge_base = mb.stdout.decode().strip()

    diff_args = ["diff", "--no-renames", "--no-color", "--no-ext-diff", merge_base, head_sha]
    patch = git(diff_args, repo).stdout.decode("utf-8", "replace")
    name_status = git_text(
        ["diff", "--no-renames", "--name-status", merge_base, head_sha], repo
    )
    files: list[ChangedFile] = []
    for line in name_status.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            files.append(ChangedFile(path=parts[-1].strip(), status=parts[0].strip()[:1]))

    source_patch, test_patch = split_source_and_test_patch(patch)
    log_text = git_text(
        ["log", "--format=%B%x1e", f"{merge_base}..{head_sha}"], repo, check=False
    )
    messages = [m.strip() for m in log_text.split("\x1e") if m.strip()]

    subject = Subject(
        repo=repo,
        base_ref=base,
        head_ref=head,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base=merge_base,
        patch=patch,
        source_patch=source_patch,
        test_patch=test_patch,
        files=files,
        commit_messages=messages,
    )
    subject.pr_test_ids = pr_test_ids(subject)
    return subject


# ---------------------------------------------------------------------------
# PR test ids
# ---------------------------------------------------------------------------


def is_test_module(path: str) -> bool:
    """A file pytest would collect by default (`test_*.py` / `*_test.py`)."""
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


@dataclass(slots=True)
class CollectedTest:
    node_id: str
    name: str
    start: int
    end: int
    node: ast.FunctionDef | ast.AsyncFunctionDef


def collect_tests(path: str, source: str) -> list[CollectedTest]:
    """Every pytest-collectable test function in `source`, with its line span.

    The span starts at the first decorator: adding `@pytest.mark.skip` counts as
    touching the test.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[CollectedTest] = []

    def span(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int]:
        start = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
        return start, fn.end_lineno or fn.lineno

    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            s, e = span(node)
            out.append(CollectedTest(f"{path}::{node.name}", node.name, s, e, node))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and (
                    item.name.startswith("test")
                ):
                    s, e = span(item)
                    out.append(
                        CollectedTest(
                            f"{path}::{node.name}::{item.name}",
                            f"{node.name}.{item.name}",
                            s,
                            e,
                            item,
                        )
                    )
    return out


def pr_test_ids(subject: Subject) -> list[str]:
    """Test node ids the PR added or modified, in head-tree terms.

    A test counts when any added line falls inside it. When a test file changed
    but no test function overlaps the change (a fixture or helper was edited),
    every test in that file is included: they are the ones exercising it.
    """
    lines = changed_line_map(subject.test_patch, include_tests=True).post
    ids: list[str] = []
    for f in subject.test_files:
        if f.status == "D" or not is_test_module(f.path):
            continue
        source = subject.read(subject.head_sha, f.path)
        if source is None:
            continue
        funcs = collect_tests(f.path, source)
        touched = lines.get(f.path, set())
        if f.status == "A":
            selected = funcs
        else:
            selected = [fn for fn in funcs if any(fn.start <= ln <= fn.end for ln in touched)]
            if not selected and touched:
                selected = funcs
        ids.extend(fn.node_id for fn in selected)
    return list(dict.fromkeys(ids))
