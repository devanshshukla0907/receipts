"""Best-effort test environments for arbitrary Python repositories.

Receipts has to run a stranger's test suite, which means installing that
project's test dependencies. There is no universal recipe, so this tries the
common conventions in order and keeps going when one fails:

1. a fresh virtualenv per repository (``uv venv`` when uv is installed -- it
   is 10-100x faster than pip and caches wheels across repos -- else ``python
   -m venv``), plus ``pytest``;
2. the project itself with the first test-ish extra that exists
   (``.[test]``, ``.[tests]``, ``.[testing]``, ``.[dev]``), else plain ``.``;
3. PEP 735 dependency groups ``test``/``tests``/``dev`` (uv only);
4. requirement files whose name mentions test or dev.

The project is installed *non-editable* from the **base** commit by default:
that is code the maintainers already accepted, so a PR cannot change what gets
installed (``setup.py`` runs at install time). At test time the head/reverted
trees are put first on ``PYTHONPATH``, so the PR's code -- not the installed
copy -- is what the tests import.

Environments are cached by a hash of the dependency files, so the second PR on a
repository starts in seconds.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from irtg.log import get_logger
from irtg.vcs import add_worktree, file_at_commit, git_text, remove_worktree

log = get_logger(__name__)

DEP_FILES = ("pyproject.toml", "setup.py", "setup.cfg")
TEST_EXTRAS = ("test", "tests", "testing", "dev")
INSTALL_TIMEOUT = 900


@dataclass(slots=True)
class EnvResult:
    python: str
    reused: bool
    steps: list[dict[str, object]] = field(default_factory=list)
    ok: bool = True

    def as_dict(self) -> dict[str, object]:
        return {"python": self.python, "reused": self.reused, "ok": self.ok, "steps": self.steps}


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _dep_listing(repo: Path, commit: str) -> list[str]:
    names = git_text(["ls-tree", "-r", "--name-only", commit], repo).splitlines()
    out = [n for n in names if n in DEP_FILES]
    for n in names:
        base = PurePosixPath(n).name.lower()
        if base.endswith((".txt", ".in")) and "requirement" in base and (
            "test" in base or "dev" in base
        ) and n.count("/") <= 1:
            out.append(n)
        elif n.lower() in ("requirements/test.txt", "requirements/tests.txt",
                           "requirements/dev.txt", "requirements/testing.txt"):
            out.append(n)
    return sorted(set(out))


def env_key(repo: Path, commit: str) -> str:
    h = hashlib.sha256(sys.version.encode())
    for name in _dep_listing(repo, commit):
        h.update(name.encode())
        h.update((file_at_commit(repo, commit, name) or "").encode())
    return h.hexdigest()[:16]


def _run(cmd: list[str], cwd: Path | None, timeout: int = INSTALL_TIMEOUT) -> tuple[bool, str, float]:
    started = time.perf_counter()
    env = {**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONUTF8": "1",
           "UV_NO_PROGRESS": "1"}
    env.pop("VIRTUAL_ENV", None)
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                              timeout=timeout, env=env, check=False, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s", time.perf_counter() - started
    except OSError as exc:
        return False, str(exc), time.perf_counter() - started
    out = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace").strip()
    return proc.returncode == 0, out[-1500:], time.perf_counter() - started


def _extras(pyproject: str | None, setup_cfg: str | None, setup_py: str | None) -> list[str]:
    found: list[str] = []
    if pyproject:
        try:
            data = tomllib.loads(pyproject)
        except tomllib.TOMLDecodeError:
            data = {}
        found += list(data.get("project", {}).get("optional-dependencies", {}))
        found += list(data.get("tool", {}).get("poetry", {}).get("extras", {}))
    if setup_cfg and "[options.extras_require]" in setup_cfg:
        section = setup_cfg.split("[options.extras_require]", 1)[1].split("\n[", 1)[0]
        found += [ln.split("=")[0].strip() for ln in section.splitlines() if "=" in ln]
    if setup_py:
        found += [e for e in TEST_EXTRAS if f"'{e}'" in setup_py or f'"{e}"' in setup_py]
    return [e for e in TEST_EXTRAS if e in found]


def _groups(pyproject: str | None) -> list[str]:
    if not pyproject:
        return []
    try:
        groups = tomllib.loads(pyproject).get("dependency-groups", {})
    except tomllib.TOMLDecodeError:
        return []
    return [g for g in TEST_EXTRAS if g in groups]


def ensure_env(
    envs_dir: Path,
    repo: Path,
    commit: str,
    *,
    slug: str,
    log_step: Callable[[str, str], None] = lambda level, msg: None,
) -> EnvResult:
    """Return a Python interpreter with the project's test dependencies installed."""
    key = env_key(repo, commit)
    venv = envs_dir / f"{slug}-{key}"
    python = _venv_python(venv)
    marker = venv / ".receipts-ready"
    if marker.exists() and python.exists():
        log_step("ok", f"Reusing cached test environment ({venv.name})")
        return EnvResult(python=str(python), reused=True)

    shutil.rmtree(venv, ignore_errors=True)
    venv.parent.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    result = EnvResult(python=str(python), reused=False)

    def step(label: str, cmd: list[str], cwd: Path | None = None, required: bool = False) -> bool:
        log_step("info", f"{label} ...")
        ok, out, seconds = _run(cmd, cwd)
        result.steps.append({"label": label, "ok": ok, "seconds": round(seconds, 1),
                             "output": "" if ok else out[-600:]})
        last_line = out.strip().splitlines()[-1][:200] if out.strip() else ""
        log_step("ok" if ok else ("error" if required else "warn"),
                 f"{label}: {'done' if ok else 'failed'} in {seconds:.0f}s"
                 + ("" if ok else f" ({last_line})"))
        if required and not ok:
            result.ok = False
        return ok

    if uv:
        made = step("Create virtualenv (uv)", [uv, "venv", "--quiet", "--python", sys.executable,
                                                str(venv)], required=True)
        pip = [uv, "pip", "install", "--python", str(python)]
    else:
        made = step("Create virtualenv", [sys.executable, "-m", "venv", str(venv)], required=True)
        pip = [str(python), "-m", "pip", "install", "--quiet"]
    if not made:
        return result
    if not step("Install pytest", [*pip, "pytest"], required=True):
        return result

    tree = envs_dir / "_src" / f"{slug}-{key}"
    try:
        add_worktree(repo, commit, tree)
        pyproject = file_at_commit(repo, commit, "pyproject.toml")
        setup_cfg = file_at_commit(repo, commit, "setup.cfg")
        setup_py = file_at_commit(repo, commit, "setup.py")
        if pyproject or setup_cfg or setup_py:
            installed = False
            for extra in _extras(pyproject, setup_cfg, setup_py):
                if step(f"Install project with [{extra}] extra", [*pip, f".[{extra}]"], tree):
                    installed = True
                    break
            if not installed:
                step("Install project", [*pip, "."], tree)
            if uv:
                for group in _groups(pyproject):
                    step(f"Install dependency group '{group}'", [*pip, "--group", group], tree)
        for req in _dep_listing(repo, commit):
            if req in DEP_FILES:
                continue
            step(f"Install {req}", [*pip, "-r", req], tree)
        if not any(s["ok"] for s in result.steps[2:]) and len(result.steps) > 2:
            log_step("warn", "No project dependencies could be installed; tests may fail to "
                     "import. The verdict will say Inconclusive rather than guess.")
    finally:
        remove_worktree(repo, tree)
    marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return result
