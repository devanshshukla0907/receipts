"""SeededPR: a controlled benchmark of pull requests whose ground truth is known by construction.

Each of the eight *subjects* is a tiny Python package whose `main` branch contains one real
bug. For every subject we create one branch per *PR type* (seven types), giving 56 PRs whose
correct reviewer decision is known in advance:

  genuine        fixes the bug and adds a test that fails without the fix      -> accept
  vacuous        fixes the bug, adds a test that passes with or without it      -> flag (unproven)
  no_tests       fixes the bug, no test                                        -> flag (unproven)
  regression     fixes the bug + test, but breaks an unrelated function         -> flag (contradicted)
  weakened       fixes the bug + test, but skips an old test and drops asserts  -> flag (warning)
  phantom        fixes the bug + test, but imports a package that does not exist -> flag (contradicted)
  fails_on_head  "fixes" the bug, its own new test fails on the PR's code       -> flag (contradicted)

Only `genuine` should be merged without questions; that is the binary label used in the paper.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from irtg.vcs import git


@dataclass(frozen=True)
class Subject:
    name: str
    func: str          # function under repair
    buggy: str         # body source of the buggy function (full def)
    fixed: str         # fixed version
    base_test: str     # passes on the buggy code
    reveal_test: str   # fails on buggy, passes on fixed
    vacuous_test: str  # passes on both
    wrong_test: str    # fails on the fixed code too (expects a wrong value)


SUBJECTS: tuple[Subject, ...] = (
    Subject("clamp", "clamp",
            "def clamp(x, lo, hi):\n    return max(lo, x)\n",
            "def clamp(x, lo, hi):\n    return max(lo, min(x, hi))\n",
            "assert clamp(-5, 0, 10) == 0", "assert clamp(50, 0, 10) == 10",
            "assert clamp(5, 0, 10) == 5", "assert clamp(50, 0, 10) == 11"),
    Subject("sumto", "sum_to",
            "def sum_to(n):\n    return sum(range(n))\n",
            "def sum_to(n):\n    return sum(range(n + 1))\n",
            "assert sum_to(0) == 0", "assert sum_to(4) == 10",
            "assert sum_to(0) == 0 and isinstance(sum_to(3), int)", "assert sum_to(4) == 11"),
    Subject("leap", "is_leap",
            "def is_leap(y):\n    return y % 4 == 0\n",
            "def is_leap(y):\n    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)\n",
            "assert is_leap(2024) and not is_leap(2023)", "assert not is_leap(1900)",
            "assert is_leap(2000)", "assert is_leap(1900)"),
    Subject("median", "median",
            "def median(xs):\n    s = sorted(xs)\n    return s[len(s) // 2]\n",
            "def median(xs):\n    s = sorted(xs)\n    n = len(s)\n"
            "    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2\n",
            "assert median([3, 1, 2]) == 2", "assert median([1, 2, 3, 4]) == 2.5",
            "assert median([5]) == 5", "assert median([1, 2, 3, 4]) == 3"),
    Subject("title", "title_case",
            "def title_case(s):\n    return s.capitalize()\n",
            "def title_case(s):\n    return ' '.join(w.capitalize() for w in s.split(' '))\n",
            "assert title_case('hello') == 'Hello'", "assert title_case('hello world') == 'Hello World'",
            "assert title_case('a') == 'A'", "assert title_case('hello world') == 'Hello world!'"),
    Subject("vowels", "count_vowels",
            "def count_vowels(s):\n    return sum(c in 'aeiou' for c in s)\n",
            "def count_vowels(s):\n    return sum(c in 'aeiou' for c in s.lower())\n",
            "assert count_vowels('banana') == 3", "assert count_vowels('AEIOU') == 5",
            "assert count_vowels('xyz') == 0", "assert count_vowels('AEIOU') == 0"),
    Subject("lastn", "last_n",
            "def last_n(xs, n):\n    return xs[-n:]\n",
            "def last_n(xs, n):\n    return xs[len(xs) - n:] if n > 0 else []\n",
            "assert last_n([1, 2, 3], 2) == [2, 3]", "assert last_n([1, 2, 3], 0) == []",
            "assert last_n([1, 2, 3], 1) == [3]", "assert last_n([1, 2, 3], 0) == [1, 2, 3]"),
    Subject("safediv", "safe_div",
            "def safe_div(a, b):\n    return a / b\n",
            "def safe_div(a, b):\n    return a / b if b else 0.0\n",
            "assert safe_div(6, 3) == 2", "assert safe_div(1, 0) == 0.0",
            "assert safe_div(9, 3) == 3", "assert safe_div(1, 0) == 1.0"),
)

HELPER = "\n\ndef double(x):\n    return 2 * x\n"
PR_TYPES = ("genuine", "vacuous", "no_tests", "regression", "weakened", "phantom", "fails_on_head")
EXPECTED_VERDICT = {"genuine": "verified", "vacuous": "unproven", "no_tests": "unproven",
                    "regression": "contradicted", "weakened": "verified_with_warnings",
                    "phantom": "contradicted", "fails_on_head": "contradicted"}
TITLES = {"genuine": "fix: {f} handles the edge case\n\nFixes #12", "vacuous": "fix: {f}",
          "no_tests": "fix: {f}", "regression": "fix: {f} and tidy helpers", "weakened": "fix: {f}",
          "phantom": "fix: {f}, add retry helper", "fails_on_head": "fix: {f}"}


def _tests(s: Subject, *extra: str, skip_base: bool = False, drop_helper_assert: bool = False) -> str:
    head = f"import pytest\n\nfrom pkg import {s.func}, double\n\n\n"
    helper = "def test_double():\n    assert double(2) == 4\n" + ("" if drop_helper_assert else
                                                                "    assert double(-1) == -2\n")
    base = ("@pytest.mark.skip\n" if skip_base else "") + f"def test_base():\n    {s.base_test}\n"
    body = [helper, base] + [f"def test_new_{i}():\n    {t}\n" for i, t in enumerate(extra)]
    return head + "\n\n".join(body)


def _files(s: Subject, kind: str) -> dict[str, str]:
    fixed = s.fixed + HELPER
    if kind == "genuine":
        return {"pkg/__init__.py": fixed, "tests/test_pkg.py": _tests(s, s.reveal_test)}
    if kind == "vacuous":
        return {"pkg/__init__.py": fixed, "tests/test_pkg.py": _tests(s, s.vacuous_test)}
    if kind == "no_tests":
        return {"pkg/__init__.py": fixed}
    if kind == "regression":
        return {"pkg/__init__.py": fixed.replace("return 2 * x", "return 2 * x + 1"),
                "tests/test_pkg.py": _tests(s, s.reveal_test)}
    if kind == "weakened":
        return {"pkg/__init__.py": fixed,
                "tests/test_pkg.py": _tests(s, s.reveal_test, skip_base=True, drop_helper_assert=True)}
    if kind == "phantom":
        return {"pkg/__init__.py": fixed + "\n\ndef retry():\n    from fancyretry import backoff\n    return backoff\n",
                "tests/test_pkg.py": _tests(s, s.reveal_test)}
    if kind == "fails_on_head":
        return {"pkg/__init__.py": fixed, "tests/test_pkg.py": _tests(s, s.wrong_test)}
    raise ValueError(kind)


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def build_subject(root: Path, s: Subject) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(["init", "-q", "-b", "main"], root)
    git(["config", "core.autocrlf", "false"], root)
    git(["config", "user.email", "bench@seededpr.local"], root)
    git(["config", "user.name", "SeededPR"], root)
    _write(root, "pkg/__init__.py", s.buggy + HELPER)
    _write(root, "tests/test_pkg.py", _tests(s))
    _write(root, "pyproject.toml", f'[project]\nname = "pkg-{s.name}"\nversion = "0.1.0"\ndependencies = []\n')
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", "initial"], root)
    for kind in PR_TYPES:
        git(["checkout", "-q", "-B", kind, "main"], root)
        for rel, text in _files(s, kind).items():
            _write(root, rel, text)
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", TITLES[kind].format(f=s.func)], root)
        git(["checkout", "-q", "main"], root)
    return root


def build_all(base: Path) -> dict[str, Path]:
    return {s.name: build_subject(base / s.name, s) for s in SUBJECTS}
