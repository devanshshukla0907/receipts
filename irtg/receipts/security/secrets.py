"""Secret detection: provider patterns, entropy, history and staged scans, masking.

* Provider patterns: the C6 ``SECRET_RULES`` plus every ``*.secret*`` rule in the
  YAML rule packs (AWS, GCP/Gemini, GitHub, GitLab, Slack, Stripe, OpenAI, ...).
* Entropy: quoted literals and assignment values of 20+ characters from a
  key-like charset whose Shannon entropy is high. Lockfiles, test files, UUIDs,
  bare hex hashes, integrity hashes, URLs and base64 images are skipped.
* History: every commit in ``base..head`` is scanned, so a secret added in one
  commit and deleted in a later one is still reported with its commit.
* Masking: ``mask`` shows the first and last 4 characters only; ``redact``
  masks every secret found in a piece of text. Reports and LLM prompts go
  through ``redact``.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath

from irtg.diff.parse import is_test_path
from irtg.vcs import git_text

MIN_LENGTH = 20
ENTROPY_THRESHOLD = 4.0          # bits per character; random base62 of length 20+ is ~4.1-5.9
KEYWORD_THRESHOLD = 3.5          # lower bar when the name says key/secret/token/password

LOCKFILES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock", "uv.lock",
    "cargo.lock", "go.sum", "composer.lock", "gemfile.lock", "npm-shrinkwrap.json", "flake.lock",
})
_SKIP_SUFFIX = (".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".min.js", ".map", ".lock")

_LITERAL = re.compile(r"""(['"`])([^'"`\s]{20,})\1""")                  # 20 = MIN_LENGTH
_ASSIGN = re.compile(r"""[\w.-]+["']?\s*[:=]\s*([A-Za-z0-9+/=_.~-]{20,})\s*[,;]?\s*$""")
_CHARSET = re.compile(r"^[A-Za-z0-9+/=_.~-]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX = re.compile(r"^[0-9a-fA-F]+$")
_KEYWORD = re.compile(r"(?i)(key|secret|token|passw|pwd|auth|cred|bearer)")
_GENERIC_VALUE = re.compile(
    r"(?i)\b(api[_-]?key|secret|passw(?:or)?d|token)\b\s*[:=]\s*['\"]([^'\"\s]{8,})['\"]")


@dataclass(frozen=True, slots=True)
class Pattern:
    id: str
    title: str
    regex: re.Pattern[str]
    files: re.Pattern[str] | None = None
    unless: re.Pattern[str] | None = None


@dataclass(frozen=True, slots=True)
class SecretHit:
    rule_id: str          # "C6.secret", "C8.generic.secret.gitlab-pat" or "C6.secret_entropy"
    title: str
    path: str
    line: int
    masked: str           # the secret, masked
    kind: str             # "pattern" | "entropy"
    commit: str = ""      # set by the history / staged scans

    def __str__(self) -> str:
        at = f" (commit {self.commit[:12]})" if self.commit else ""
        return f"{self.path}:{self.line}  {self.title}  {self.masked}{at}"


# ---------------------------------------------------------------- masking
def mask(value: str) -> str:
    """``AKIA****WXYZ``: first and last 4 characters. Short values keep less."""
    if len(value) >= 16:
        return f"{value[:4]}****{value[-4:]}"
    if len(value) >= 8:
        return f"{value[:2]}****"
    return "****"


@cache
def patterns() -> tuple[Pattern, ...]:
    from irtg.receipts.checks.security_scan import SECRET_RULES
    from irtg.receipts.security import rulepack
    from irtg.receipts.security.model import Language

    out = [Pattern(code, msg.removeprefix("Looks like ").rstrip("."), rx)
           for code, rx, msg in SECRET_RULES if code == "C6.secret"]
    for r in rulepack.load():
        if r.id.split(".")[1] in ("secret", "secrets") and Language.GENERIC in r.languages:
            out.append(Pattern(f"C8.{r.id}", r.title, re.compile(r.pattern),
                               re.compile(r.files) if r.files else None,
                               re.compile(r.unless) if r.unless else None))
    return tuple(out)


def _spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for p in patterns() for m in p.regex.finditer(text) if m.end() > m.start()]
    spans += [m.span(2) for m in _GENERIC_VALUE.finditer(text)]
    spans += [s for _, s in _entropy_tokens(text)]
    merged: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def redact(text: str) -> str:
    """Mask every secret (pattern or high-entropy token) in `text`."""
    if not text:
        return text
    for a, b in reversed(_spans(text)):
        text = text[:a] + mask(text[a:b]) + text[b:]
    return text


# ---------------------------------------------------------------- entropy
def shannon(s: str) -> float:
    if not s:
        return 0.0
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def skip_path(path: str) -> bool:
    """Files where long random strings are normal: lockfiles, tests, images, minified code."""
    name = PurePosixPath(path).name.lower()
    return name in LOCKFILES or name.endswith(_SKIP_SUFFIX) or is_test_path(path)


def _looks_random(token: str, keyword: bool) -> bool:
    if len(token) < MIN_LENGTH or not _CHARSET.match(token):
        return False
    if _UUID.match(token) or (_HEX.match(token) and len(token) in (32, 40, 64, 128)):
        return False                                       # UUIDs, md5/sha1/sha256/sha512 hashes
    if token.startswith(("sha256-", "sha384-", "sha512-")) or token.count("/") > 2 or token.count(".") > 2:
        return False                                       # integrity hashes, paths, dotted names
    if not (re.search(r"\d", token) and re.search(r"[A-Za-z]", token)):
        return False
    return shannon(token) >= (KEYWORD_THRESHOLD if keyword else ENTROPY_THRESHOLD)


def _entropy_tokens(line: str) -> list[tuple[str, tuple[int, int]]]:
    if "data:image" in line or "://" in line:
        return []
    keyword = bool(_KEYWORD.search(line))
    found = [(m.group(2), m.span(2)) for m in _LITERAL.finditer(line)]
    if not found and (m := _ASSIGN.search(line)):
        found = [(m.group(1), m.span(1))]
    return [(t, s) for t, s in found if _looks_random(t, keyword)]


# ---------------------------------------------------------------- scanning
def scan_lines(path: str, lines: Iterable[tuple[int, str]], *, entropy: bool = True) -> list[SecretHit]:
    """Provider patterns on every line; entropy on lines no pattern matched (outside skipped files)."""
    out: list[SecretHit] = []
    check_entropy = entropy and not skip_path(path)
    applicable = [p for p in patterns() if not (p.files and not p.files.search(path))]
    for number, text in lines:
        matched = False
        for p in applicable:
            m = p.regex.search(text)
            if m and not (p.unless and p.unless.search(text)):
                out.append(SecretHit(p.id, p.title, path, number, mask(m.group(0)), "pattern"))
                matched = True
        if not matched and check_entropy:
            for token, _ in _entropy_tokens(text):
                out.append(SecretHit("C6.secret_entropy", "High-entropy string", path, number,
                                     mask(token), "entropy"))
    return out


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def scan_patch(patch: str, commit: str = "") -> list[SecretHit]:
    """Scan the added lines of a unified diff (as printed by git with -U0 or more context).

    A line starting with ``\\x00`` followed by a sha switches the current commit
    (the format ``scan_range`` asks git log for).
    """
    out: list[SecretHit] = []
    path: str | None = None
    number = 0
    added: list[tuple[int, str]] = []

    def flush() -> None:
        if path and added:
            out.extend(SecretHit(h.rule_id, h.title, h.path, h.line, h.masked, h.kind, commit)
                       for h in scan_lines(path, added))
        added.clear()

    for raw in patch.splitlines():
        if raw.startswith("\x00"):
            flush()
            commit, path = raw[1:].strip(), None
        elif raw.startswith("diff --git "):
            flush()
            path = None
        elif raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
        elif m := _HUNK.match(raw):
            number = int(m.group(1))
        elif path and raw.startswith("+"):
            added.append((number, raw[1:]))
            number += 1
        elif path and raw.startswith(" "):
            number += 1
    flush()
    return out


def scan_range(repo: Path | str, base: str, head: str = "HEAD") -> list[SecretHit]:
    """Every commit in base..head, oldest first; each hit names the commit that added it."""
    patch = git_text(["log", "--reverse", "--no-merges", "--format=%x00%H", "-p", "-U0", "--no-color",
                      "--no-ext-diff", "--no-renames", f"{base}..{head}"], repo)
    return scan_patch(patch)


def scan_staged(repo: Path | str) -> list[SecretHit]:
    """The changes staged for the next commit (what a pre-commit hook sees)."""
    patch = git_text(["diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--no-renames"], repo)
    return scan_patch(patch)


__all__ = ["ENTROPY_THRESHOLD", "MIN_LENGTH", "Pattern", "SecretHit", "mask", "patterns", "redact",
           "scan_lines", "scan_patch", "scan_range", "scan_staged", "shannon", "skip_path"]
