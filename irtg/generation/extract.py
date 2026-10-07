"""Turn model text into a validated, runnable test module.

Every generated test passes through `validate_test_code` before it is allowed
near the sandbox. Two reasons: a module that does not parse wastes a worktree
checkout, and `compile_rate` is itself a reported metric in the ablation, so it
has to be measured consistently rather than inferred from execution failures.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path

from irtg.log import get_logger
from irtg.models import BenchInstance, ChangeSummary, ParsedDiff

log = get_logger(__name__)

_FENCE = re.compile(r"```(?:python|py)?\s*\n(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE)
_RATIONALE = re.compile(r"RATIONALE\s*:\s*(.+?)(?:\n\s*\n|\Z)", re.DOTALL | re.IGNORECASE)
_MAIN_GUARD = re.compile(r"\nif\s+__name__\s*==\s*[\"']__main__[\"']\s*:.*\Z", re.DOTALL)
_SECTION = re.compile(r"^([A-Z]+)\s*:\s*(.*)$")

_NONDETERMINISM = "unseeded randomness makes the pre/post verdict non-reproducible"
_NO_NETWORK = "network access is not available in the sandbox"

_FORBIDDEN_CALLS = {
    "time.sleep": "sleeps make the pre/post comparison timing-dependent",
    "random.random": _NONDETERMINISM,
    "random.choice": _NONDETERMINISM,
    "random.choices": _NONDETERMINISM,
    "random.randint": _NONDETERMINISM,
    "random.randrange": _NONDETERMINISM,
    "random.shuffle": _NONDETERMINISM,
    "random.sample": _NONDETERMINISM,
    "random.uniform": _NONDETERMINISM,
    "os.urandom": _NONDETERMINISM,
    "uuid.uuid4": _NONDETERMINISM,
    "datetime.now": "wall-clock reads make the test time-dependent",
    "datetime.today": "wall-clock reads make the test time-dependent",
    "datetime.datetime.now": "wall-clock reads make the test time-dependent",
    "time.time": "wall-clock reads make the test time-dependent",
    "requests.get": _NO_NETWORK,
    "requests.post": _NO_NETWORK,
    "httpx.get": _NO_NETWORK,
    "httpx.post": _NO_NETWORK,
    "urllib.request.urlopen": _NO_NETWORK,
    "socket.socket": _NO_NETWORK,
    "socket.create_connection": _NO_NETWORK,
}


# ---------------------------------------------------------------------------
# text -> parts
# ---------------------------------------------------------------------------


def extract_code_block(text: str) -> str:
    """Pull the test module out of a model response."""
    if not text:
        return ""
    blocks = [b.strip() for b in _FENCE.findall(text) if b.strip()]
    for block in blocks:
        if _parses(block):
            return block
    if blocks:
        return blocks[0]
    # Unfenced response: accept it only if the whole thing is valid Python.
    stripped = text.strip()
    return stripped if _parses(stripped) else ""


def extract_rationale(text: str, code: str = "") -> str:
    """The model's explanation of why the test fails without the fix.

    Three sources, in order of preference. Coder models frequently ignore the
    "RATIONALE:" instruction and put their reasoning in the test's docstring
    instead, so the docstring is used rather than showing a reviewer nothing.
    """
    match = _RATIONALE.search(text or "")
    if match:
        return " ".join(match.group(1).split())[:600]

    tail = (text or "").rsplit("```", 1)[-1].strip()
    if tail and "def test" not in tail:
        cleaned = " ".join(tail.split())[:600]
        if len(cleaned) > 20:
            return cleaned

    return _first_docstring(code or extract_code_block(text or ""))


def _first_docstring(code: str) -> str:
    """The docstring of the first test function, if it has one."""
    if not code:
        return ""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            doc = ast.get_docstring(node)
            if doc:
                return " ".join(doc.split())[:600]
    return ""


def _parses(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def parse_change_summary(text: str, *, model: str = "") -> ChangeSummary:
    """Parse the labelled-section format produced by the reasoning prompt."""
    summary = ChangeSummary(model=model, raw=text or "")
    if not text:
        return summary

    current: str | None = None
    triggers: list[str] = []
    buffers: dict[str, list[str]] = {}

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        match = _SECTION.match(line.strip())
        if match and match.group(1) in {
            "SUMMARY", "BUGGY", "FIXED", "TRIGGERS", "SYMBOLS", "IMPORTS",
        }:
            current = match.group(1)
            rest = match.group(2).strip()
            if current == "TRIGGERS":
                if rest:
                    triggers.append(rest)
            else:
                buffers.setdefault(current, []).append(rest)
            continue
        if current == "TRIGGERS":
            item = line.strip().lstrip("-*• ").strip()
            if item:
                triggers.append(item)
        elif current and line.strip():
            buffers.setdefault(current, []).append(line.strip())

    def joined(key: str) -> str:
        return " ".join(p for p in buffers.get(key, []) if p).strip()

    def split_list(key: str) -> list[str]:
        raw = joined(key)
        if not raw or raw.lower() in {"none", "n/a", "-"}:
            return []
        return [p.strip() for p in re.split(r"[,;]", raw) if p.strip()]

    summary.summary = joined("SUMMARY")
    summary.buggy_behaviour = joined("BUGGY")
    summary.fixed_behaviour = joined("FIXED")
    summary.trigger_conditions = [t for t in triggers if t][:6]
    summary.target_symbols = split_list("SYMBOLS")[:10]
    summary.suggested_imports = split_list("IMPORTS")[:10]
    return summary


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def sanitise_test_code(code: str) -> str:
    """Remove the things models habitually add that break a test run."""
    if not code:
        return ""
    cleaned = code.strip()
    cleaned = cleaned.removeprefix("```python").removeprefix("```py").removeprefix("```")
    cleaned = cleaned.removesuffix("```").strip()
    cleaned = _MAIN_GUARD.sub("", cleaned).rstrip()
    lines = [ln for ln in cleaned.splitlines() if not ln.strip().startswith("%")]
    cleaned = "\n".join(lines).rstrip()

    tree = None
    try:
        tree = ast.parse(cleaned)
    except SyntaxError:
        return cleaned + "\n"

    # Add `import pytest` when pytest is referenced but not imported.
    uses_pytest = any(
        isinstance(node, ast.Attribute | ast.Name)
        and getattr(node, "id", getattr(getattr(node, "value", None), "id", None)) == "pytest"
        for node in ast.walk(tree)
    )
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    if uses_pytest and "pytest" not in imported:
        cleaned = "import pytest\n\n" + cleaned
    return cleaned.rstrip() + "\n"


def collect_test_functions(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            names.append(node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef) and sub.name.startswith(
                    "test"
                ):
                    names.append(f"{node.name}::{sub.name}")
    return names


def has_real_assertion(code: str) -> bool:
    """Reject `assert True` / `assert result` -- they cannot reveal a fault."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            target = node.test
            if isinstance(target, ast.Constant):
                continue                      # assert True / assert 1
            if isinstance(target, ast.Name):
                continue                      # assert result
            return True
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call):
                    func = call.func
                    name = getattr(func, "attr", getattr(func, "id", ""))
                    if name == "raises":      # pytest.raises(...) is a real oracle
                        return True
    return False


def find_forbidden(code: str) -> list[str]:
    """Non-determinism and network use, by dotted call name."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted_name(node.func)
        if dotted in _FORBIDDEN_CALLS:
            found.append(f"{dotted} ({_FORBIDDEN_CALLS[dotted]})")
    return sorted(set(found))


def _dotted_name(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def validate_test_code(code: str) -> tuple[bool, str, list[str]]:
    """Return (ok, error, test_names). `ok` means: worth spending a sandbox run on."""
    if not code or not code.strip():
        return False, "empty test module", []
    try:
        ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc.msg} (line {exc.lineno})", []

    names = collect_test_functions(code)
    if not names:
        return False, "no test_* function defined", []
    if not has_real_assertion(code):
        return False, "no meaningful assertion (needs an exact value or pytest.raises)", names
    forbidden = find_forbidden(code)
    if forbidden:
        return False, "non-deterministic or networked call: " + "; ".join(forbidden), names
    return True, "", names


# ---------------------------------------------------------------------------
# placement
# ---------------------------------------------------------------------------

_CANDIDATE_TEST_DIRS = ("tests", "test", "testing")


def choose_test_path(
    repo_root: Path | str, instance: BenchInstance, *, suffix: str = ""
) -> str:
    """Where to write the generated test inside the checkout.

    Preference for the project's own test directory is not cosmetic: that is where
    `conftest.py` fixtures, path setup and pytest configuration actually apply.
    """
    root = Path(repo_root)
    slug = re.sub(r"[^a-z0-9]+", "_", instance.instance_id.lower()).strip("_")[:48]
    filename = f"test_irtg_{slug}{('_' + suffix) if suffix else ''}.py"
    for candidate in _CANDIDATE_TEST_DIRS:
        directory = root / candidate
        if directory.is_dir():
            return f"{candidate}/{filename}"
    return filename


def guess_module_paths(parsed: ParsedDiff) -> list[str]:
    out: list[str] = []
    for f in parsed.source_files:
        if f.path.endswith(".py"):
            out.append(f.path[:-3].replace("/", ".").removesuffix(".__init__"))
    return out


def describe_tests(codes: Sequence[str]) -> list[str]:
    """Short descriptions of already-generated tests, for the `avoid` prompt slot."""
    out: list[str] = []
    for code in codes:
        names = collect_test_functions(code)
        first_assert = ""
        for line in code.splitlines():
            if line.strip().startswith("assert "):
                first_assert = line.strip()[:120]
                break
        out.append(f"{', '.join(names) or 'unnamed'}: {first_assert}".strip())
    return out
