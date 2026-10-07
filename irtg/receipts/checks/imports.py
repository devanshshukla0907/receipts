"""C4 Phantom imports: does every *new* import in the source resolve somewhere?

AI-generated PRs regularly import modules that do not exist (a plausible
`utils.retry` in a repo that has none, or a package nobody installs). That code
cannot run, and it is invisible in review because it looks normal.

Only imports on lines the PR added are checked, so pre-existing oddities in the
file are never blamed on the PR. Each new import is resolved in this order:

1. Python standard library (`sys.stdlib_module_names`).
2. The repository itself at head (top-level modules, `src/` layout, siblings of
   the importing file, and relative imports).
3. Dependencies the project declares (pyproject, requirements*.txt, setup.cfg,
   setup.py).
4. Installed in the environment Receipts runs in -> resolves, but is flagged as
   an *undeclared* dependency (WARN).

Anything left is a phantom (FAIL), unless it sits inside ``try: ... except
ImportError`` -- the standard optional-dependency idiom -- which is only noted.
"""

from __future__ import annotations

import ast
import configparser
import functools
import importlib.metadata
import importlib.util
import re
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath

from irtg.diff.parse import changed_line_map
from irtg.receipts.models import CheckResult, CheckStatus, Finding, Severity
from irtg.receipts.subject import Subject
from irtg.vcs import git_text

CHECK_ID = "C4"
NAME = "Imports: every new import resolves"

#: Distribution name -> import name, for the well-known packages where they differ.
_DIST_ALIASES = {
    "pyyaml": {"yaml"},
    "pillow": {"PIL"},
    "beautifulsoup4": {"bs4"},
    "scikit_learn": {"sklearn"},
    "python_dateutil": {"dateutil"},
    "opencv_python": {"cv2"},
    "opencv_python_headless": {"cv2"},
    "attrs": {"attr", "attrs"},
    "protobuf": {"google"},
    "gitpython": {"git"},
    "pygithub": {"github"},
    "python_dotenv": {"dotenv"},
    "pyjwt": {"jwt"},
    "pymysql": {"pymysql"},
    "psycopg2_binary": {"psycopg2"},
    "msgpack_python": {"msgpack"},
    "tree_sitter_python": {"tree_sitter_python"},
    "setuptools": {"setuptools", "pkg_resources"},
}

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_SETUP_PY_LIST = re.compile(r"(?:install_requires|extras_require|tests_require)\s*=\s*[\[{]", re.S)
_QUOTED = re.compile(r"['\"]([A-Za-z0-9][A-Za-z0-9._-]*)")


def normalise(name: str) -> str:
    return re.sub(r"[-.]+", "_", name).lower()


# ---------------------------------------------------------------------------
# declared dependencies
# ---------------------------------------------------------------------------


def _req_names(lines: list[str]) -> set[str]:
    out: set[str] = set()
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "git+", "http")):
            continue
        m = _REQ_NAME.match(line)
        if m:
            out.add(normalise(m.group(1)))
    return out


def declared_dependencies(subject: Subject) -> tuple[set[str], bool]:
    """(normalised distribution names, whether any dependency metadata exists)."""
    head = subject.head_sha
    listing = _listing(subject)
    names: set[str] = set()
    found = False

    pyproject = subject.read(head, "pyproject.toml")
    if pyproject:
        try:
            data = tomllib.loads(pyproject)
        except tomllib.TOMLDecodeError:
            data = {}
        project = data.get("project", {})
        reqs = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            reqs.extend(extra)
        for group in data.get("dependency-groups", {}).values():
            reqs.extend(r for r in group if isinstance(r, str))
        poetry = data.get("tool", {}).get("poetry", {})
        reqs.extend(poetry.get("dependencies", {}).keys())
        for grp in poetry.get("group", {}).values():
            reqs.extend(grp.get("dependencies", {}).keys())
        if reqs or "project" in data or poetry:
            found = True
        names |= _req_names([r for r in reqs if isinstance(r, str)])

    for path in listing:
        name = PurePosixPath(path).name
        if name.startswith("requirements") and name.endswith((".txt", ".in")):
            found = True
            names |= _req_names((subject.read(head, path) or "").splitlines())

    setup_cfg = subject.read(head, "setup.cfg")
    if setup_cfg:
        parser = configparser.ConfigParser()
        try:
            parser.read_string(setup_cfg)
            if parser.has_option("options", "install_requires"):
                found = True
                names |= _req_names(parser.get("options", "install_requires").splitlines())
            if parser.has_section("options.extras_require"):
                for _, value in parser.items("options.extras_require"):
                    names |= _req_names(value.splitlines())
        except configparser.Error:
            pass

    setup_py = subject.read(head, "setup.py")
    if setup_py and _SETUP_PY_LIST.search(setup_py):
        found = True
        # Deliberately regex, not exec: setup.py is untrusted PR content.
        for block in re.findall(r"(?:install_requires|extras_require|tests_require)\s*=\s*([\[{].*?[\]}])", setup_py, re.S):
            names |= {normalise(n) for n in _QUOTED.findall(block)}

    return names, found


@functools.cache
def _installed_owners() -> dict[str, frozenset[str]]:
    """import name -> owning distributions, for the current environment.

    Scanning every installed distribution's metadata takes seconds in a large
    environment, so it is done at most once per process and only when a cheaper
    resolution step has already failed.
    """
    try:
        mapping = importlib.metadata.packages_distributions()
    except Exception:  # noqa: BLE001 - broken metadata must not break the check
        return {}
    return {normalise(k): frozenset(normalise(o) for o in v) for k, v in mapping.items()}


def is_declared(top: str, dists: set[str]) -> bool:
    """Whether import name `top` is provided by one of the declared distributions."""
    name = normalise(top)
    if name in dists:
        return True
    if any(name in {normalise(a) for a in _DIST_ALIASES.get(d, ())} for d in dists):
        return True
    return bool(_installed_owners().get(name, frozenset()) & dists)


# ---------------------------------------------------------------------------
# repository modules
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=64)
def _ls_tree(repo: str, sha: str) -> tuple[str, ...]:
    return tuple(git_text(["ls-tree", "-r", "--name-only", sha], repo).splitlines())


def _listing(subject: Subject) -> tuple[str, ...]:
    return _ls_tree(str(subject.repo), subject.head_sha)


def _module_exists(paths: set[str], dotted: str, roots: list[str]) -> bool:
    rel = dotted.replace(".", "/")
    for root in roots:
        prefix = f"{root}/" if root else ""
        if f"{prefix}{rel}.py" in paths or f"{prefix}{rel}.pyi" in paths:
            return True
        if any(p.startswith(f"{prefix}{rel}/") for p in paths):
            return True
    return False


# ---------------------------------------------------------------------------
# import extraction
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class NewImport:
    module: str          # absolute dotted name, or the relative target
    level: int
    line: int
    guarded: bool
    text: str


_GUARD_EXC = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def _guarded(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    cur = node
    while cur in parents:
        parent = parents[cur]
        if isinstance(parent, ast.Try) and cur in parent.body:
            for handler in parent.handlers:
                if handler.type is None:
                    return True
                types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
                if any(isinstance(t, ast.Name) and t.id in _GUARD_EXC for t in types):
                    return True
        cur = parent
    return False


def new_imports(source: str, added: set[int]) -> list[NewImport]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    out: list[NewImport] = []
    lines = source.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        if not any(ln in added for ln in span):
            continue
        guarded = _guarded(node, parents)
        text = lines[node.lineno - 1].strip() if node.lineno <= len(lines) else ""
        if isinstance(node, ast.Import):
            out.extend(NewImport(a.name, 0, node.lineno, guarded, text) for a in node.names)
        elif node.module:
            out.append(NewImport(node.module, node.level, node.lineno, guarded, text))
        elif node.level:
            # `from . import x`: x may be a module or a name in __init__; each
            # alias is checked as a module and only flagged if neither exists.
            out.extend(
                NewImport(a.name, node.level, node.lineno, guarded, text)
                for a in node.names
                if a.name != "*"
            )
    return out


def _stdlib_resolves(dotted: str) -> bool:
    top = dotted.split(".", 1)[0]
    if top not in sys.stdlib_module_names and top not in sys.builtin_module_names:
        return False
    if "." not in dotted:
        return True
    try:
        return importlib.util.find_spec(dotted) is not None
    except (ImportError, ValueError):
        return False


def _installed(top: str) -> bool:
    try:
        return importlib.util.find_spec(top) is not None
    except (ImportError, ValueError):
        return False


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def run(subject: Subject) -> CheckResult:
    started = time.perf_counter()
    files = [f for f in subject.source_files if f.status != "D"]
    if not files:
        return CheckResult(
            check_id=CHECK_ID,
            name=NAME,
            status=CheckStatus.SKIPPED,
            summary="No Python source added or changed.",
        )

    added_lines = changed_line_map(subject.source_patch).post
    paths = set(_listing(subject))
    declared, has_metadata = declared_dependencies(subject)

    phantoms: list[Finding] = []
    warnings: list[Finding] = []
    notes: list[Finding] = []
    checked = 0

    for f in files:
        source = subject.read(subject.head_sha, f.path) or ""
        pkg_dir = str(PurePosixPath(f.path).parent)
        pkg_dir = "" if pkg_dir == "." else pkg_dir
        for imp in new_imports(source, added_lines.get(f.path, set())):
            checked += 1
            where = {"path": f.path, "line": imp.line, "detail": imp.text}

            if imp.level:
                base = PurePosixPath(pkg_dir)
                for _ in range(imp.level - 1):
                    base = base.parent
                root = "" if str(base) == "." else str(base)
                if _module_exists(paths, imp.module, [root]):
                    continue
                if not imp.module or imp.text.startswith("from . import") or imp.text.startswith(
                    "from .. import"
                ):
                    # Could be a name defined in the package __init__.
                    continue
                target = "." * imp.level + imp.module
                (notes if imp.guarded else phantoms).append(
                    Finding(
                        code="C4.phantom",
                        message=f"Relative import {target!r} does not exist in the repository.",
                        severity=Severity.INFO if imp.guarded else Severity.ERROR,
                        **where,
                    )
                )
                continue

            top = imp.module.split(".", 1)[0]
            if _stdlib_resolves(imp.module):
                continue
            if top in sys.stdlib_module_names:
                (notes if imp.guarded else phantoms).append(
                    Finding(
                        code="C4.phantom",
                        message=f"{imp.module!r} is not part of the standard library "
                        f"module {top!r}.",
                        severity=Severity.INFO if imp.guarded else Severity.ERROR,
                        **where,
                    )
                )
                continue

            roots = ["", "src", "lib", pkg_dir]
            if _module_exists(paths, top, roots):
                if _module_exists(paths, imp.module, roots) or "." not in imp.module:
                    continue
                (notes if imp.guarded else phantoms).append(
                    Finding(
                        code="C4.phantom",
                        message=f"{imp.module!r} does not exist in the repository "
                        f"(package {top!r} does, but not this module).",
                        severity=Severity.INFO if imp.guarded else Severity.ERROR,
                        **where,
                    )
                )
                continue

            if is_declared(top, declared):
                continue

            if _installed(top):
                if has_metadata:
                    warnings.append(
                        Finding(
                            code="C4.undeclared",
                            message=f"{top!r} is installed here but not declared as a "
                            "project dependency.",
                            severity=Severity.WARNING,
                            **where,
                        )
                    )
                continue

            if imp.guarded:
                notes.append(
                    Finding(
                        code="C4.optional",
                        message=f"Optional import {top!r} is guarded by try/except ImportError.",
                        **where,
                    )
                )
                continue
            phantoms.append(
                Finding(
                    code="C4.phantom",
                    message=f"{top!r} is not in the standard library, the repository, the "
                    "declared dependencies, or the environment.",
                    severity=Severity.ERROR,
                    **where,
                )
            )

    duration = round(time.perf_counter() - started, 3)
    facts: dict[str, str | int | float | bool | None] = {
        "imports_checked": checked,
        "phantoms": len(phantoms),
        "undeclared": len(warnings),
        "dependency_metadata": has_metadata,
    }
    findings = phantoms + warnings + notes
    if phantoms:
        status = CheckStatus.FAIL
        summary = f"{len(phantoms)} new import(s) do not resolve anywhere."
    elif warnings:
        status = CheckStatus.WARN
        summary = f"{len(warnings)} new import(s) rely on undeclared dependencies."
    elif checked:
        status = CheckStatus.PASS
        summary = f"All {checked} new import(s) resolve."
    else:
        status = CheckStatus.PASS
        summary = "The PR adds no new imports."
    return CheckResult(
        check_id=CHECK_ID,
        name=NAME,
        status=status,
        summary=summary,
        findings=findings,
        duration_seconds=duration,
        facts=facts,
    )
