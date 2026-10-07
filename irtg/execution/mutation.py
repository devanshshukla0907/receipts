"""Mutation testing, focused on the code the diff changed.

Why not just run mutmut over the repository: mutmut mutates everything it can
reach, which on a repo the size of django is tens of thousands of mutants and
hours of runtime per instance. Worse, it answers the wrong question. We are not
asking "how good is this project's test suite", we are asking "how much of *the
changed behaviour* does this one generated test actually pin down". So the mutants
are generated inside the symbols the diff touched, and nowhere else.

A mutant is **killed** if the generated test fails on it and **survives** if the
test still passes. A test that only asserts the one literal value in the issue
will kill few mutants; a test that pins the boundary down will kill many. That
difference is what the mutation score measures here.

Mutants are applied to the *fixed* tree, since that is the tree where the test is
expected to pass -- a surviving mutant there is a real gap in the test's oracle.

`mutmut` remains available as a cross-check backend (`backend="mutmut"`).
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import ExecStatus, GeneratedTest, MutationResult

log = get_logger(__name__)

MAX_MUTANTS = 24


@dataclass(slots=True)
class Mutant:
    path: str            # repo-relative file
    line: int
    operator: str        # e.g. "comparison:Lt->LtE"
    before: str
    after: str
    source: str          # full mutated file content

    @property
    def label(self) -> str:
        return f"{self.path}:{self.line} {self.operator} ({self.before} -> {self.after})"


# ---------------------------------------------------------------------------
# mutation operators
# ---------------------------------------------------------------------------

_CMP_SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_BIN_SWAP: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.FloorDiv,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Mult,
    ast.Mod: ast.Mult,
}

_BOOL_SWAP: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Ids of docstring constants, which must not be mutated.

    A mutated docstring is unkillable by construction, so counting it as a
    surviving mutant would penalise every test equally and drag the score toward
    noise.
    """
    out: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        body = getattr(node, "body", [])
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            out.add(id(body[0].value))
    return out


class _Mutator(ast.NodeTransformer):
    """Applies exactly one mutation, identified by its index in a pre-count pass."""

    def __init__(
        self,
        target_index: int,
        line_range: tuple[int, int] | None,
        docstrings: set[int] | None = None,
    ) -> None:
        self.target_index = target_index
        self.line_range = line_range
        self.docstrings = docstrings or set()
        self.counter = -1
        self.applied: tuple[str, str, str, int] | None = None

    def _in_range(self, node: ast.AST) -> bool:
        if self.line_range is None:
            return True
        line = getattr(node, "lineno", None)
        if line is None:
            return False
        return self.line_range[0] <= line <= self.line_range[1]

    def _take(self, node: ast.AST) -> bool:
        """Is this the mutation site we were asked for?"""
        if not self._in_range(node):
            return False
        self.counter += 1
        return self.counter == self.target_index

    # ---------------------------------------------------------------- operators
    def visit_Compare(self, node: ast.Compare) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        for idx, op in enumerate(node.ops):
            replacement = _CMP_SWAP.get(type(op))
            if replacement is None:
                continue
            if self._take(node):
                node.ops[idx] = replacement()
                self.applied = (
                    f"comparison:{type(op).__name__}->{replacement.__name__}",
                    type(op).__name__,
                    replacement.__name__,
                    getattr(node, "lineno", 0),
                )
                break
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        replacement = _BIN_SWAP.get(type(node.op))
        if replacement is not None and self._take(node):
            original = type(node.op).__name__
            node.op = replacement()
            self.applied = (
                f"arithmetic:{original}->{replacement.__name__}",
                original,
                replacement.__name__,
                getattr(node, "lineno", 0),
            )
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        replacement = _BOOL_SWAP.get(type(node.op))
        if replacement is not None and self._take(node):
            original = type(node.op).__name__
            node.op = replacement()
            self.applied = (
                f"logic:{original}->{replacement.__name__}",
                original,
                replacement.__name__,
                getattr(node, "lineno", 0),
            )
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:  # noqa: N802
        if id(node) in self.docstrings:
            return node
        value = node.value
        if isinstance(value, bool):
            if self._take(node):
                node.value = not value
                self.applied = ("constant:bool", str(value), str(not value),
                                getattr(node, "lineno", 0))
            return node
        if isinstance(value, int) and not isinstance(value, bool):
            if self._take(node):
                node.value = value + 1
                self.applied = ("constant:int+1", str(value), str(value + 1),
                                getattr(node, "lineno", 0))
            return node
        if isinstance(value, str) and value:
            if self._take(node):
                node.value = ""
                self.applied = ("constant:str->empty", repr(value)[:20], "''",
                                getattr(node, "lineno", 0))
            return node
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        if node.value is not None and not isinstance(
            node.value, ast.Constant
        ) and self._take(node):
            self.applied = ("return:->None", "value", "None", getattr(node, "lineno", 0))
            return ast.Return(value=ast.Constant(value=None))
        return node


def _parse_with_docstrings(source: str) -> tuple[ast.Module, set[int]]:
    tree = ast.parse(source)
    return tree, _docstring_nodes(tree)


def _count_sites(source: str, line_range: tuple[int, int] | None) -> int:
    """Count mutation sites on the *original* source.

    Counting must not run over `ast.unparse` output: unparsing renumbers lines,
    which would silently shift the line-range filter and mutate code outside the
    changed symbol.
    """
    tree, docstrings = _parse_with_docstrings(source)
    counter = _Mutator(target_index=-1, line_range=line_range, docstrings=docstrings)
    counter.visit(tree)
    return counter.counter + 1


def generate_mutants(
    source: str,
    path: str,
    *,
    line_range: tuple[int, int] | None = None,
    limit: int = MAX_MUTANTS,
) -> list[Mutant]:
    """Enumerate single-point mutants inside `line_range` of `source`."""
    try:
        ast.parse(source)
    except SyntaxError as exc:
        log.warning("cannot mutate %s (%s)", path, exc)
        return []

    total = _count_sites(source, line_range)
    if total <= 0:
        return []

    mutants: list[Mutant] = []
    for index in range(min(total, limit)):
        try:
            tree, docstrings = _parse_with_docstrings(source)
        except SyntaxError:
            break
        mutator = _Mutator(target_index=index, line_range=line_range, docstrings=docstrings)
        mutated = mutator.visit(tree)
        if mutator.applied is None:
            continue
        ast.fix_missing_locations(mutated)
        try:
            text = ast.unparse(mutated)
        except Exception as exc:  # noqa: BLE001
            log.debug("could not unparse mutant %d of %s (%s)", index, path, exc)
            continue
        operator, before, after, line = mutator.applied
        mutants.append(
            Mutant(path=path, line=line, operator=operator, before=before, after=after,
                   source=text)
        )
    log.info("generated %d mutant(s) for %s%s", len(mutants), path,
             f" lines {line_range[0]}-{line_range[1]}" if line_range else "")
    return mutants


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------


def score_test(
    sandbox: object,
    test: GeneratedTest,
    *,
    targets: Sequence[tuple[str, tuple[int, int] | None]],
    limit: int = MAX_MUTANTS,
) -> MutationResult:
    """Run `test` against mutants of the changed code in the fixed tree.

    `sandbox` is an `InstanceSandbox`; passed structurally to avoid a circular
    import. `targets` is a list of (repo-relative path, optional line range),
    normally the symbols the diff touched.
    """
    trees = sandbox.prepare()  # type: ignore[attr-defined]
    tree_root: Path = trees.post
    result = MutationResult(backend="irtg-ast")

    if not test.syntax_ok:
        result.note = "test did not validate; mutation testing skipped"
        return result

    all_mutants: list[Mutant] = []
    for rel_path, line_range in targets:
        source_file = tree_root / rel_path
        if not source_file.exists() or not rel_path.endswith(".py"):
            continue
        source = source_file.read_text(encoding="utf-8", errors="replace")
        all_mutants.extend(
            generate_mutants(source, rel_path, line_range=line_range, limit=limit)
        )
    if not all_mutants:
        result.note = "no mutants could be generated for the changed code"
        return result

    all_mutants = all_mutants[:limit]
    result.total = len(all_mutants)
    result.ran = True

    originals: dict[str, str] = {}
    try:
        for mutant in all_mutants:
            target = tree_root / mutant.path
            if mutant.path not in originals:
                originals[mutant.path] = target.read_text(encoding="utf-8", errors="replace")
            target.write_text(mutant.source, encoding="utf-8", newline="")
            outcome = sandbox.run_test(tree_root, test)  # type: ignore[attr-defined]
            target.write_text(originals[mutant.path], encoding="utf-8", newline="")

            if outcome.status is ExecStatus.TIMEOUT:
                result.timeout += 1
            elif outcome.status.is_fail:
                result.killed += 1
            elif outcome.status.is_pass:
                result.survived += 1
            else:
                # Skipped/not-run outcomes say nothing about the test's oracle.
                result.skipped += 1
            log.debug(
                "mutant %s -> %s", mutant.label, "killed" if outcome.status.is_fail else "survived"
            )
    finally:
        for rel_path, original in originals.items():
            (tree_root / rel_path).write_text(original, encoding="utf-8", newline="")

    log.info(
        "mutation score for %s: %.2f (%d killed / %d survived / %d timeout of %d)",
        test.test_name or test.test_id[:8],
        result.score,
        result.killed,
        result.survived,
        result.timeout,
        result.total,
    )
    return result


# ---------------------------------------------------------------------------
# mutmut cross-check backend
# ---------------------------------------------------------------------------


def score_with_mutmut(
    tree: Path | str,
    paths_to_mutate: Sequence[str],
    test_path: str,
    *,
    timeout: int | None = None,
) -> MutationResult:
    """Cross-check the internal engine against mutmut on the same files."""
    settings = get_settings()
    result = MutationResult(backend="mutmut")
    if shutil.which("mutmut") is None:
        result.note = 'mutmut is not installed: pip install -e ".[mutation]"'
        return result

    cmd = [
        "mutmut", "run",
        "--paths-to-mutate", ",".join(paths_to_mutate),
        "--tests-dir", str(Path(test_path).parent or "."),
        "--runner", f"python -m pytest -q -p no:cacheprovider {test_path}",
        "--no-progress",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(tree),
            capture_output=True,
            timeout=timeout or settings.mutation_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result.note = "mutmut timed out"
        return result

    output = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    result.ran = True

    # mutmut reports either emoji counters (🎉 killed, 🙁 survived, 🫥 skipped,
    # ⏰ timeout, 🤔 suspicious) or plain "label: n" lines, depending on version.
    emoji_fields = {
        "🎉": "killed",
        "🙁": "survived",
        "⏰": "timeout",
        "🤔": "suspicious",
        "🫥": "skipped",
    }
    for emoji, field in emoji_fields.items():
        match = re.search(rf"{re.escape(emoji)}\s*(\d+)", output)
        if match:
            setattr(result, field, int(match.group(1)))
    for field in ("killed", "survived", "timeout", "suspicious", "skipped"):
        if getattr(result, field):
            continue
        match = re.search(rf"\b{field}\b[^0-9]{{0,12}}(\d+)", output, re.IGNORECASE)
        if match:
            setattr(result, field, int(match.group(1)))

    result.total = result.killed + result.survived + result.timeout + result.suspicious
    if not result.total:
        result.note = f"could not parse mutmut output (exit {proc.returncode})"
    return result
