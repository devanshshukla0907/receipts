"""Git plumbing shared by the RAG history channel and the execution sandbox.

Everything goes through `git` as a subprocess with **bytes** I/O. That is not
incidental: patches must reach git byte-for-byte, and Python's text mode rewrites
``\\n`` to ``\\r\\n`` on Windows, which makes `git apply` reject valid diffs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger

log = get_logger(__name__)

_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",     # never block a benchmark on a credential prompt
    "GIT_ASKPASS": "echo",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "IRTG",
    "GIT_AUTHOR_EMAIL": "irtg@localhost",
    "GIT_COMMITTER_NAME": "IRTG",
    "GIT_COMMITTER_EMAIL": "irtg@localhost",
    "LC_ALL": "C",
}

_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"


class GitError(RuntimeError):
    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        self.args_ = list(args)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()[:500]}")


def git(
    args: Sequence[str],
    cwd: Path | str | None = None,
    *,
    check: bool = True,
    input_bytes: bytes | None = None,
    timeout: float | None = 600.0,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run git with bytes I/O.

    `env_extra` is how credentials are passed (``GIT_CONFIG_*`` variables), so
    a token never appears in argv where other local users could read it.
    """
    env = {**os.environ, **_GIT_ENV, **(env_extra or {})}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        input=input_bytes,
        stdin=None if input_bytes is not None else subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr.decode("utf-8", "replace"))
    return proc


def git_text(args: Sequence[str], cwd: Path | str | None = None, *, check: bool = True) -> str:
    return git(args, cwd, check=check).stdout.decode("utf-8", "replace").strip()


def is_repo(path: Path | str) -> bool:
    path = Path(path)
    if not path.exists():
        return False
    return git(["rev-parse", "--git-dir"], path, check=False).returncode == 0


def has_commit(repo: Path | str, commit: str) -> bool:
    if not commit:
        return False
    return git(["cat-file", "-e", f"{commit}^{{commit}}"], repo, check=False).returncode == 0


# ---------------------------------------------------------------------------
# checkout management
# ---------------------------------------------------------------------------


def clone(url: str, dest: Path, *, blobless: bool = True) -> Path:
    """Clone bare-ish and without a working tree.

    `--filter=blob:none` keeps the clone small while still allowing any commit to
    be materialised later -- important when the benchmark spans twelve large
    repositories.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = ["clone", "--no-checkout", "--quiet"]
    if blobless:
        args.append("--filter=blob:none")
    args += [url, str(dest)]
    log.info("cloning %s -> %s", url, dest)
    git(args, timeout=3600.0)
    git(["config", "core.autocrlf", "false"], dest)
    git(["config", "gc.auto", "0"], dest)
    return dest


def ensure_checkout(
    repo: str,
    commit: str = "",
    *,
    local_path: Path | str | None = None,
    url: str | None = None,
) -> Path:
    """Return a local repository containing `commit`, cloning or fetching as needed."""
    settings = get_settings()
    if local_path:
        path = Path(local_path)
        if is_repo(path):
            if commit and not has_commit(path, commit):
                git(["fetch", "--quiet", "origin", commit], path, check=False)
            return path
        log.warning("local_path %s is not a git repo; falling back to clone", path)

    path = settings.repo_cache_dir / repo.replace("/", "__")
    if not is_repo(path):
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        clone(url or f"https://github.com/{repo}.git", path)

    if commit and not has_commit(path, commit):
        log.info("fetching %s from %s", commit[:8], repo)
        if git(["fetch", "--quiet", "origin", commit], path, check=False).returncode != 0:
            git(["fetch", "--quiet", "--tags", "origin"], path, check=False)
        if not has_commit(path, commit):
            raise GitError(["fetch", commit], 1, f"commit {commit} not reachable in {repo}")
    return path


def add_worktree(repo: Path | str, commit: str, dest: Path, *, force: bool = True) -> Path:
    """Materialise `commit` at `dest` as a detached worktree.

    Worktrees rather than clones: one shared object store, so the pre-change and
    post-change trees for an instance cost one checkout each instead of two
    clones, and teardown is a single command.
    """
    # Absolute paths are mandatory: git resolves a relative worktree path against
    # the *repository* directory, not the caller's cwd, which silently nests the
    # checkout inside the repo.
    repo = Path(repo).resolve()
    dest = Path(dest).resolve()
    if dest.exists():
        remove_worktree(repo, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = ["worktree", "add", "--detach", "--quiet"]
    if force:
        args.append("--force")
    args += [str(dest), commit]

    # Bounded retry. On Windows -- especially under OneDrive, Dropbox or an
    # antivirus scanner -- a directory that was just deleted can keep an open
    # handle for a moment, so `worktree add` succeeds while the directory is not
    # yet usable by a child process (WinError 267, "the directory name is
    # invalid"). Left unhandled this produced *wrong verdicts*, not errors.
    last: Exception | None = None
    for attempt in range(3):
        try:
            git(args, repo, timeout=1800.0)
        except GitError as exc:
            last = exc
        if _worktree_ready(dest):
            return dest
        log.warning(
            "worktree at %s not usable after attempt %d; retrying", dest, attempt + 1
        )
        time.sleep(0.5 * (attempt + 1))
        git(["worktree", "prune"], repo, check=False)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)

    raise GitError(
        args,
        getattr(last, "returncode", 1),
        f"worktree at {dest} was not usable after 3 attempts"
        + (f": {last.stderr}" if isinstance(last, GitError) else ""),
    )


def _worktree_ready(dest: Path) -> bool:
    """A worktree is usable only once its directory and .git marker are visible."""
    try:
        return dest.is_dir() and (dest / ".git").exists()
    except OSError:
        return False


def remove_worktree(repo: Path | str, dest: Path) -> None:
    repo = Path(repo).resolve()
    dest = Path(dest).resolve() if Path(dest).exists() else Path(dest).absolute()
    git(["worktree", "remove", "--force", str(dest)], repo, check=False)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    git(["worktree", "prune"], repo, check=False)


def prune_worktrees(repo: Path | str) -> None:
    git(["worktree", "prune"], repo, check=False)


# ---------------------------------------------------------------------------
# patching
# ---------------------------------------------------------------------------


def apply_patch(
    tree: Path | str,
    patch_text: str,
    *,
    reverse: bool = False,
    check_only: bool = False,
    tolerant: bool = True,
) -> tuple[bool, str]:
    """Apply a unified diff to a working tree. Returns (ok, message).

    Written to a temp file with ``newline=""`` rather than piped through stdin so
    the bytes git sees are exactly the bytes in the patch.
    """
    if not patch_text.strip():
        return True, "empty patch"

    tree = Path(tree)
    fd, tmp_name = tempfile.mkstemp(suffix=".diff", prefix="irtg-")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_text(patch_text if patch_text.endswith("\n") else patch_text + "\n",
                       encoding="utf-8", newline="")
        base = ["apply", "--whitespace=nowarn"]
        if reverse:
            base.append("--reverse")
        if check_only:
            base.append("--check")

        # (strategy label, extra flags). "exact" is the clean path; the rest are
        # progressively more tolerant and are worth reporting when they are used,
        # because a patch that only applies fuzzily may not mean what it says.
        attempts: list[tuple[str, list[str]]] = [("exact", [])]
        if tolerant and not check_only:
            attempts += [
                ("3way", ["--3way"]),
                ("reduced-context", ["-C1"]),
                ("unidiff-zero", ["--unidiff-zero"]),
            ]

        last = ""
        for label, flags in attempts:
            proc = git([*base, *flags, str(tmp)], tree, check=False)
            if proc.returncode == 0:
                return True, label
            last = proc.stderr.decode("utf-8", "replace").strip()
        return False, last
    finally:
        tmp.unlink(missing_ok=True)


def reset_tree(tree: Path | str, commit: str = "HEAD") -> None:
    """Return a worktree to a pristine state between runs."""
    git(["checkout", "--force", commit, "--", "."], tree, check=False)
    git(["reset", "--hard", "--quiet", commit], tree, check=False)
    git(["clean", "-qfdx"], tree, check=False)


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CommitRecord:
    sha: str
    author: str
    date: str
    subject: str
    body: str = ""
    files: list[str] = field(default_factory=list)
    diff: str = ""

    @property
    def message(self) -> str:
        return f"{self.subject}\n\n{self.body}".strip()

    @property
    def short(self) -> str:
        return self.sha[:8]


def commit_log(
    repo: Path | str,
    *,
    paths: Sequence[str] = (),
    limit: int = 20,
    before: str = "HEAD",
    include_diff: bool = False,
    diff_max_chars: int = 4000,
) -> list[CommitRecord]:
    """Commits touching `paths`, most recent first, strictly before `before`.

    The `before` bound matters: conditioning on commits that come *after* the fix
    would leak the answer into the history channel and invalidate the ablation.
    """
    # Metadata only. `--name-only` in the same call cannot be disambiguated from
    # the commit body, so file lists are fetched per commit below.
    fmt = _FIELD_SEP.join(["%H", "%an", "%aI", "%s", "%b"]) + _RECORD_SEP
    args = ["log", f"--max-count={limit}", f"--format={fmt}", "--no-merges", before]
    if paths:
        args += ["--", *paths]
    proc = git(args, repo, check=False)
    if proc.returncode != 0:
        log.debug("git log failed in %s: %s", repo, proc.stderr.decode("utf-8", "replace")[:200])
        return []

    out: list[CommitRecord] = []
    for block in proc.stdout.decode("utf-8", "replace").split(_RECORD_SEP):
        if not block.strip():
            continue
        parts = block.strip("\n").split(_FIELD_SEP)
        if len(parts) < 4:
            continue
        sha, author, date, subject = parts[0].strip(), parts[1], parts[2], parts[3]
        body = parts[4].strip() if len(parts) > 4 else ""
        record = CommitRecord(sha=sha, author=author, date=date, subject=subject, body=body)
        record.files = changed_files(repo, sha) if sha else []
        if include_diff and sha:
            record.diff = git_text(
                ["show", "--format=", "--unified=3", sha], repo, check=False
            )[:diff_max_chars]
        out.append(record)
    return out


def file_at_commit(repo: Path | str, commit: str, path: str) -> str | None:
    proc = git(["show", f"{commit}:{path}"], repo, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def changed_files(repo: Path | str, commit: str) -> list[str]:
    text = git_text(
        ["show", "--pretty=", "--name-only", commit], repo, check=False
    )
    return [ln.strip() for ln in text.splitlines() if ln.strip()]
