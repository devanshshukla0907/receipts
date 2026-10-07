"""Self-contained fixture instances.

These exist for one reason: to prove the *harness* is sound without a network,
an API key, or a 2 GB Docker image. Each fixture is a real git repository with a
real bug, a real fix, and the developer's real regression test, so the
pre/post-change execution path, the fault-revealing determination, mutation
scoring and every gate run exactly as they do on SWE-bench.

If `irtg demo` reports a fixture as fault-revealing, the machinery works. If it
does not, no SWE-bench number from this tool can be trusted.
"""

from __future__ import annotations

import difflib
import os
import subprocess
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import BenchInstance

log = get_logger(__name__)

FIXTURE_REPO = "irtg-fixtures/toybox"
_PKG = "toybox"


# ---------------------------------------------------------------------------
# the buggy tree
# ---------------------------------------------------------------------------

_BUGGY: dict[str, str] = {
    "pyproject.toml": """\
[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[project]
name = "toybox"
version = "0.1.0"
requires-python = ">=3.9"

[tool.setuptools.packages.find]
include = ["toybox*"]
""",
    f"{_PKG}/__init__.py": '''\
"""toybox -- a deliberately small library with deliberately real bugs."""

from toybox.chunking import chunk, window
from toybox.naming import normalise_name, slugify
from toybox.ranges import clamp, inclusive_range

__all__ = [
    "chunk",
    "window",
    "normalise_name",
    "slugify",
    "clamp",
    "inclusive_range",
]
''',
    f"{_PKG}/chunking.py": '''\
"""Sequence splitting helpers."""

from __future__ import annotations

from typing import Sequence, TypeVar

T = TypeVar("T")


def chunk(seq: Sequence[T], size: int) -> list[Sequence[T]]:
    """Split ``seq`` into consecutive chunks of at most ``size`` items.

    The final chunk may be shorter than ``size`` when the sequence does not
    divide evenly.
    """
    if size <= 0:
        raise ValueError("size must be a positive integer")
    chunks: list[Sequence[T]] = []
    for start in range(0, len(seq) - size + 1, size):
        chunks.append(seq[start : start + size])
    return chunks


def window(seq: Sequence[T], size: int) -> list[Sequence[T]]:
    """Every contiguous sub-sequence of length ``size``."""
    if size <= 0:
        raise ValueError("size must be a positive integer")
    if size > len(seq):
        return []
    return [seq[i : i + size] for i in range(len(seq) - size + 1)]
''',
    f"{_PKG}/naming.py": '''\
"""Name normalisation helpers."""

from __future__ import annotations

import re

_NON_SLUG = re.compile(r"[^a-z0-9]+")


def normalise_name(name: str) -> str:
    """Collapse whitespace and case so two spellings of a name compare equal."""
    return " ".join(name.split()).lower()


def slugify(name: str) -> str:
    """URL-safe form of ``name``."""
    return _NON_SLUG.sub("-", normalise_name(name)).strip("-")
''',
    f"{_PKG}/ranges.py": '''\
"""Numeric range helpers."""

from __future__ import annotations


def clamp(value: float, low: float, high: float) -> float:
    """Restrict ``value`` to the inclusive interval [low, high]."""
    if low > high:
        raise ValueError("low must not exceed high")
    return max(low, min(high, value))


def inclusive_range(start: int, stop: int, step: int = 1) -> list[int]:
    """Like ``range`` but including ``stop`` when it lands on a step."""
    if step <= 0:
        raise ValueError("step must be a positive integer")
    return list(range(start, stop + 1, step))
''',
    "tests/__init__.py": "",
    "tests/test_chunking.py": '''\
from toybox.chunking import chunk, window


def test_chunk_splits_evenly():
    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]


def test_window_slides():
    assert window([1, 2, 3], 2) == [[1, 2], [2, 3]]
''',
    "tests/test_naming.py": '''\
from toybox.naming import normalise_name, slugify


def test_normalise_collapses_whitespace():
    assert normalise_name("  Ada   Lovelace ") == "ada lovelace"


def test_slugify():
    assert slugify("Ada Lovelace!") == "ada-lovelace"
''',
}


# ---------------------------------------------------------------------------
# fixture 1 -- off-by-one: the remainder chunk is silently dropped
# ---------------------------------------------------------------------------

_FIX_CHUNKING = _BUGGY[f"{_PKG}/chunking.py"].replace(
    "    for start in range(0, len(seq) - size + 1, size):",
    "    for start in range(0, len(seq), size):",
)

_GOLD_TEST_CHUNKING = '''\
from toybox.chunking import chunk


def test_chunk_keeps_short_final_chunk():
    assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_chunk_shorter_than_size():
    assert chunk([1], 3) == [[1]]
'''


# ---------------------------------------------------------------------------
# fixture 2 -- None handling: normalise_name explodes on a missing value
# ---------------------------------------------------------------------------

_FIX_NAMING = _BUGGY[f"{_PKG}/naming.py"].replace(
    '''    """Collapse whitespace and case so two spellings of a name compare equal."""
    return " ".join(name.split()).lower()''',
    '''    """Collapse whitespace and case so two spellings of a name compare equal."""
    if name is None:
        return ""
    return " ".join(name.split()).lower()''',
)

_GOLD_TEST_NAMING = '''\
from toybox.naming import normalise_name, slugify


def test_normalise_name_accepts_none():
    assert normalise_name(None) == ""


def test_slugify_accepts_none():
    assert slugify(None) == ""
'''


# ---------------------------------------------------------------------------
# patch construction
# ---------------------------------------------------------------------------


def _unified(path: str, old: str | None, new: str | None) -> str:
    """Build a git-appliable unified diff for one file."""
    old_lines = (old or "").splitlines(keepends=True)
    new_lines = (new or "").splitlines(keepends=True)
    from_file = "/dev/null" if old is None else f"a/{path}"
    to_file = "/dev/null" if new is None else f"b/{path}"
    body = "".join(
        difflib.unified_diff(old_lines, new_lines, fromfile=from_file, tofile=to_file, n=3)
    )
    if not body:
        return ""
    header = f"diff --git a/{path} b/{path}\n"
    if old is None:
        header += "new file mode 100644\n"
    elif new is None:
        header += "deleted file mode 100644\n"
    if not body.endswith("\n"):
        body += "\n"
    return header + body


def make_patch(changes: dict[str, tuple[str | None, str | None]]) -> str:
    """changes: path -> (old_content, new_content). None means absent."""
    return "".join(_unified(p, old, new) for p, (old, new) in sorted(changes.items()))


# ---------------------------------------------------------------------------
# git repo materialisation
# ---------------------------------------------------------------------------


def _chunking_v1() -> str:
    """chunking.py before window() existed -- same latent bug in chunk()."""
    full = _BUGGY[f"{_PKG}/chunking.py"]
    return full.split("def window(")[0].rstrip() + "\n"


def _init_v1() -> str:
    return '''\
"""toybox -- a deliberately small library with deliberately real bugs."""

from toybox.chunking import chunk

__all__ = ["chunk"]
'''


def _init_v2() -> str:
    return '''\
"""toybox -- a deliberately small library with deliberately real bugs."""

from toybox.chunking import chunk, window
from toybox.naming import normalise_name, slugify

__all__ = ["chunk", "window", "normalise_name", "slugify"]
'''


def _naming_v1() -> str:
    """naming.py before slugify() -- normalise_name already mishandles None."""
    return _BUGGY[f"{_PKG}/naming.py"].split("def slugify(")[0].rstrip() + "\n"


#: Commit history leading up to the buggy HEAD. Messages are written to look like
#: the real thing so the history channel (condition 3) and the bug-fix heuristic
#: in `irtg.rag.history` have something genuine to work with.
_HISTORY_STEPS: list[tuple[str, dict[str, str]]] = [
    (
        "initial import: sequence chunking helper",
        {
            "pyproject.toml": _BUGGY["pyproject.toml"],
            f"{_PKG}/__init__.py": _init_v1(),
            f"{_PKG}/chunking.py": _chunking_v1(),
            "tests/__init__.py": "",
            "tests/test_chunking.py": (
                "from toybox.chunking import chunk\n\n\n"
                "def test_chunk_splits_evenly():\n"
                "    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]\n"
            ),
        },
    ),
    (
        "chunking: add window(); fix crash when size exceeds the sequence length",
        {
            f"{_PKG}/chunking.py": _BUGGY[f"{_PKG}/chunking.py"],
            "tests/test_chunking.py": _BUGGY["tests/test_chunking.py"],
        },
    ),
    (
        "naming: add normalise_name for comparing user-supplied names",
        {
            f"{_PKG}/naming.py": _naming_v1(),
            f"{_PKG}/__init__.py": _init_v2(),
        },
    ),
    (
        "naming: add slugify; fix inconsistent casing between the two helpers",
        {
            f"{_PKG}/naming.py": _BUGGY[f"{_PKG}/naming.py"],
            "tests/test_naming.py": _BUGGY["tests/test_naming.py"],
        },
    ),
    (
        "ranges: add clamp and inclusive_range; fix off-by-one at the upper bound",
        {
            f"{_PKG}/ranges.py": _BUGGY[f"{_PKG}/ranges.py"],
            f"{_PKG}/__init__.py": _BUGGY[f"{_PKG}/__init__.py"],
        },
    ),
]


def _git(args: list[str], cwd: Path) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "IRTG Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@irtg.local",
        "GIT_COMMITTER_NAME": "IRTG Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@irtg.local",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def build_fixture_repo(dest: Path | None = None, *, force: bool = False) -> tuple[Path, str]:
    """Materialise the buggy tree as a real git repo. Returns (path, commit sha).

    Idempotent: an existing, valid checkout is reused so `irtg demo` is fast.
    """
    settings = get_settings()
    path = Path(dest) if dest else settings.repo_cache_dir / "irtg-fixtures__toybox"
    marker = path / ".git"

    if marker.exists() and not force:
        try:
            sha = _git(["rev-parse", "HEAD"], path)
            return path, sha
        except RuntimeError:  # pragma: no cover - corrupted cache
            log.warning("fixture repo at %s looks broken; rebuilding", path)

    if path.exists():
        import shutil

        shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)

    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "core.autocrlf", "false"], path)
    _git(["config", "user.name", "IRTG Fixture"], path)
    _git(["config", "user.email", "fixture@irtg.local"], path)

    def write(files: dict[str, str]) -> None:
        for rel, content in files.items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            # newline="" keeps LF endings on Windows so the diffs apply verbatim.
            target.write_text(content, encoding="utf-8", newline="")

    # Real history, so the history retrieval channel has something to retrieve.
    for message, files in _HISTORY_STEPS:
        write(files)
        _git(["add", "-A"], path)
        _git(["commit", "-q", "-m", message], path)

    write(_BUGGY)
    _git(["add", "-A"], path)
    if _git(["status", "--porcelain"], path):
        _git(["commit", "-q", "-m", "toybox 0.1.0 (contains two latent bugs)"], path)
    sha = _git(["rev-parse", "HEAD"], path)
    n_commits = _git(["rev-list", "--count", "HEAD"], path)
    log.info("built fixture repo at %s (%s, %s commits)", path, sha[:8], n_commits)
    return path, sha


# ---------------------------------------------------------------------------
# instances
# ---------------------------------------------------------------------------

_FIXTURE_SPECS: list[dict[str, object]] = [
    {
        "instance_id": "toybox__chunk-remainder-1",
        "changes": {f"{_PKG}/chunking.py": (_BUGGY[f"{_PKG}/chunking.py"], _FIX_CHUNKING)},
        "test_changes": {"tests/test_chunk_remainder.py": (None, _GOLD_TEST_CHUNKING)},
        "fail_to_pass": [
            "tests/test_chunk_remainder.py::test_chunk_keeps_short_final_chunk",
            "tests/test_chunk_remainder.py::test_chunk_shorter_than_size",
        ],
        "pass_to_pass": [
            "tests/test_chunking.py::test_chunk_splits_evenly",
            "tests/test_chunking.py::test_window_slides",
        ],
        "problem_statement": (
            "chunk() drops the final partial chunk\n\n"
            "chunk([1, 2, 3, 4, 5], 2) returns [[1, 2], [3, 4]] -- the trailing [5] is "
            "missing. Any sequence whose length is not an exact multiple of `size` loses "
            "its tail, so callers silently process fewer items than they passed in. "
            "chunk([1], 3) returns [] instead of [[1]]."
        ),
    },
    {
        "instance_id": "toybox__normalise-none-2",
        "changes": {f"{_PKG}/naming.py": (_BUGGY[f"{_PKG}/naming.py"], _FIX_NAMING)},
        "test_changes": {"tests/test_naming_none.py": (None, _GOLD_TEST_NAMING)},
        "fail_to_pass": [
            "tests/test_naming_none.py::test_normalise_name_accepts_none",
            "tests/test_naming_none.py::test_slugify_accepts_none",
        ],
        "pass_to_pass": [
            "tests/test_naming.py::test_normalise_collapses_whitespace",
            "tests/test_naming.py::test_slugify",
        ],
        "problem_statement": (
            "normalise_name() raises AttributeError on a missing name\n\n"
            "Records loaded from the database can have a NULL name, which reaches "
            "normalise_name() as None and raises "
            "AttributeError: 'NoneType' object has no attribute 'split'. "
            "An absent name should normalise to the empty string, and slugify() "
            "should inherit that behaviour."
        ),
    },
]


def fixture_instances(*, build: bool = True) -> list[BenchInstance]:
    """The offline instance set. Builds the git repo on first use."""
    if build:
        repo_path, sha = build_fixture_repo()
    else:
        settings = get_settings()
        repo_path, sha = settings.repo_cache_dir / "irtg-fixtures__toybox", ""

    out: list[BenchInstance] = []
    for spec in _FIXTURE_SPECS:
        out.append(
            BenchInstance(
                instance_id=str(spec["instance_id"]),
                repo=FIXTURE_REPO,
                base_commit=sha,
                patch=make_patch(spec["changes"]),  # type: ignore[arg-type]
                test_patch=make_patch(spec["test_changes"]),  # type: ignore[arg-type]
                problem_statement=str(spec["problem_statement"]),
                fail_to_pass=list(spec["fail_to_pass"]),  # type: ignore[arg-type]
                pass_to_pass=list(spec["pass_to_pass"]),  # type: ignore[arg-type]
                source="fixture",
                local_path=str(repo_path),
                install_command="",  # pure-python, importable from the repo root
                test_command="python -m pytest",
            )
        )
    return out


def fixture_instance(instance_id: str) -> BenchInstance:
    for inst in fixture_instances():
        if inst.instance_id == instance_id:
            return inst
    raise KeyError(instance_id)
