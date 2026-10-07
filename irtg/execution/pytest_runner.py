"""Run pytest in a tree and turn its output into an `ExecutionResult`.

The parsing is deliberately conservative. A misread outcome here does not produce
a slightly wrong number, it produces a *wrong verdict*: "fails before, passes
after" is the entire claim of this project, so an import error misread as an
assertion failure would manufacture a fault-revealing test out of nothing.

Hence: pytest's documented exit codes are the primary signal, the summary counts
are secondary, and anything ambiguous becomes `ERROR` rather than a guess.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import ExecStatus, ExecutionResult

log = get_logger(__name__)

# pytest's documented exit codes
EXIT_OK = 0
EXIT_TESTS_FAILED = 1
EXIT_INTERRUPTED = 2
EXIT_INTERNAL_ERROR = 3
EXIT_USAGE_ERROR = 4
EXIT_NO_TESTS_COLLECTED = 5

_COUNT = re.compile(
    r"(?<![\w.])(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)"
)
_ERROR_LINE = re.compile(r"^E\s{2,}(.+)$", re.MULTILINE)
_COLLECT_MARKERS = (
    "ERROR collecting",
    "ImportError while importing test module",
    "errors during collection",
    "INTERNALERROR",
)

_TAIL = 4000

#: pytest plugins that make a run non-reproducible or add noise we do not want
#: in a pre/post comparison.
_DISABLED_PLUGINS = ("randomly", "cacheprovider", "xdist", "sugar", "cov")

_BASE_ARGS = (
    "-p", "no:randomly",
    "-p", "no:cacheprovider",
    "--no-header",
    "-q",
    "--tb=short",
    "-o", "addopts=",          # ignore the project's own addopts (coverage, -n auto, ...)
)


def base_env(tree: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A quiet, deterministic, offline-ish environment for a test run."""
    env = dict(os.environ)
    env.update(
        {
            "PYTHONHASHSEED": "0",              # dict/set ordering must not vary
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONWARNINGS": "ignore",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "120",
            "TZ": "UTC",
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
            "MPLBACKEND": "Agg",                # matplotlib must not open a window
            "IRTG_SANDBOX": "1",
        }
    )
    # Make the tree importable without requiring an editable install. `src/` is
    # included because the src layout is common (flask, werkzeug, attrs, ...) and
    # without it every import of the package under test fails.
    roots = [str(tree)]
    src = tree / "src"
    if src.is_dir():
        roots.append(str(src))
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*roots, existing] if existing else roots)
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def build_command(
    targets: Sequence[str],
    *,
    python: str | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    cmd = [python or sys.executable, "-m", "pytest", *_BASE_ARGS]
    for plugin in _DISABLED_PLUGINS:
        if plugin not in ("randomly", "cacheprovider"):
            cmd += ["-p", f"no:{plugin}"]
    cmd += list(extra_args)
    cmd += list(targets)
    return cmd


def parse_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for number, label in _COUNT.findall(text):
        key = "errors" if label.startswith("error") else label
        counts[key] = counts.get(key, 0) + int(number)
    return counts


def failure_signature(text: str) -> str:
    """The first `E   ...` line: the assertion or exception that decided the run."""
    match = _ERROR_LINE.search(text)
    if match:
        return " ".join(match.group(1).split())[:300]
    for marker in _COLLECT_MARKERS:
        if marker in text:
            return marker
    return ""


def classify(returncode: int, output: str, counts: Mapping[str, int]) -> ExecStatus:
    """Map (exit code, output, counts) to a single status.

    Collection problems are checked before anything else: a test module that never
    ran must never be reported as a failing test, or it would look fault-revealing
    while proving nothing.
    """
    if returncode == EXIT_NO_TESTS_COLLECTED:
        return ExecStatus.COLLECTION_ERROR
    if any(marker in output for marker in _COLLECT_MARKERS):
        return ExecStatus.COLLECTION_ERROR
    if returncode in (EXIT_INTERNAL_ERROR, EXIT_USAGE_ERROR):
        return ExecStatus.ERROR
    if returncode == EXIT_INTERRUPTED:
        return ExecStatus.ERROR

    errors = counts.get("errors", 0)
    failed = counts.get("failed", 0)
    passed = counts.get("passed", 0)
    skipped = counts.get("skipped", 0)

    if errors:
        return ExecStatus.ERROR
    if failed:
        return ExecStatus.FAILED
    if returncode == EXIT_OK:
        if passed:
            return ExecStatus.PASSED
        if skipped:
            return ExecStatus.SKIPPED          # skipped proves nothing either way
        return ExecStatus.COLLECTION_ERROR
    if returncode == EXIT_TESTS_FAILED:
        # Exit 1 with no parsed failure count: trust the exit code, report FAILED.
        return ExecStatus.FAILED
    return ExecStatus.ERROR


def run_pytest(
    tree: Path | str,
    targets: Sequence[str],
    *,
    timeout: int | None = None,
    python: str | None = None,
    extra_args: Sequence[str] = (),
    env_extra: Mapping[str, str] | None = None,
    backend: str = "subprocess",
) -> ExecutionResult:
    """Run pytest on `targets` inside `tree`."""
    settings = get_settings()
    tree = Path(tree)
    timeout = timeout or settings.test_timeout_seconds

    # A vanished working tree is an infrastructure failure. Reporting it as a test
    # outcome would silently turn "nothing ran" into "the test failed", which reads
    # as a real result.
    if not tree.is_dir():
        log.error("cannot run tests: %s is not a directory", tree)
        return ExecutionResult(
            status=ExecStatus.ERROR,
            failure_signature=f"working tree missing: {tree}",
            backend=backend,
        )

    cmd = build_command(targets, python=python, extra_args=extra_args)
    env = base_env(tree, env_extra)

    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(tree),
            # Never inherit the caller's stdin. A test (or code under test) that
            # reads from stdin -- prompts, `input()`, pagers -- would otherwise
            # block until the timeout whenever the caller has a console or pipe
            # attached, turning a pass/fail into a TIMEOUT.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        duration = round(time.perf_counter() - started, 3)
        log.warning("pytest timed out after %ss in %s", timeout, tree)
        return ExecutionResult(
            status=ExecStatus.TIMEOUT,
            exit_code=None,
            duration_seconds=duration,
            stdout_tail=_decode(exc.stdout)[-_TAIL:],
            stderr_tail=_decode(exc.stderr)[-_TAIL:],
            failure_signature=f"timeout after {timeout}s",
            backend=backend,
        )
    except OSError as exc:
        # Covers FileNotFoundError (no pytest) and NotADirectoryError / WinError 267
        # (the tree disappeared between the check above and the spawn).
        log.error("could not start pytest in %s: %s", tree, exc)
        return ExecutionResult(
            status=ExecStatus.ERROR,
            duration_seconds=round(time.perf_counter() - started, 3),
            stderr_tail=str(exc),
            failure_signature=f"could not start pytest: {type(exc).__name__}: {exc}",
            backend=backend,
        )

    duration = round(time.perf_counter() - started, 3)
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    combined = stdout + "\n" + stderr
    counts = parse_counts(combined)
    status = classify(proc.returncode, combined, counts)

    return ExecutionResult(
        status=status,
        exit_code=proc.returncode,
        duration_seconds=duration,
        n_passed=counts.get("passed", 0),
        n_failed=counts.get("failed", 0),
        n_errors=counts.get("errors", 0),
        n_skipped=counts.get("skipped", 0),
        stdout_tail=stdout[-_TAIL:],
        stderr_tail=stderr[-_TAIL:],
        failure_signature=failure_signature(combined) if not status.is_pass else "",
        backend=backend,
    )


def run_pytest_docker(
    tree: Path | str,
    targets: Sequence[str],
    *,
    image: str | None = None,
    timeout: int | None = None,
    extra_args: Sequence[str] = (),
    python_bin: str | None = None,
    workdir: str | None = None,
) -> ExecutionResult:
    """Run the same pytest invocation inside a container.

    Two modes, same code path:

    * a generic image (`python:3.11-slim`) for pure-python trees, and
    * a SWE-bench per-instance image, where `python_bin` points at the prepared
      conda environment and `workdir` at the repository the image was built
      around. The tree is mounted over that path, so the image supplies the
      environment and we supply the source and the generated test.

    The tree is mounted read-write because the test file has to be written into
    it; the network is off unless explicitly enabled.
    """
    settings = get_settings()
    tree = Path(tree).resolve()
    image = image or settings.sandbox_image
    timeout = timeout or settings.test_timeout_seconds
    python_bin = python_bin or settings.sandbox_container_python
    workdir = workdir or settings.sandbox_container_workdir

    if shutil.which("docker") is None:
        return ExecutionResult(
            status=ExecStatus.ERROR,
            failure_signature="docker not found on PATH",
            backend="docker",
        )

    quoted = " ".join(shlex.quote(part) for part in [*_BASE_ARGS, *extra_args, *targets])
    inner = f"{shlex.quote(python_bin)} -m pytest {quoted}"
    python_path = workdir
    if (tree / "src").is_dir():
        python_path = f"{workdir}/src:{workdir}"
    cmd = [
        "docker", "run", "--rm",
        "--network", "none" if not settings.sandbox_network else "bridge",
        "--memory", settings.sandbox_memory, "--cpus", settings.sandbox_cpus,
        "-v", f"{tree}:{workdir}",
        "-w", workdir,
        "-e", "PYTHONHASHSEED=0",
        "-e", f"PYTHONPATH={python_path}",
        "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "TZ=UTC",
        image,
        "sh", "-c", inner,
    ]

    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout + 60, check=False
        )
    except subprocess.TimeoutExpired:
        return ExecutionResult(
            status=ExecStatus.TIMEOUT,
            duration_seconds=round(time.perf_counter() - started, 3),
            failure_signature=f"container timeout after {timeout}s",
            backend="docker",
        )

    stdout, stderr = _decode(proc.stdout), _decode(proc.stderr)
    combined = stdout + "\n" + stderr

    # Infrastructure failures must never be read as test outcomes. `docker run`
    # exits 1 when the daemon is unreachable or the image is missing, which would
    # otherwise classify as FAILED -- making every instance in a sweep look like
    # "fails on both trees" while nothing was ever executed.
    infra = _docker_infra_error(combined)
    if infra:
        log.error("docker could not run the test: %s", infra)
        return ExecutionResult(
            status=ExecStatus.ERROR,
            exit_code=proc.returncode,
            duration_seconds=round(time.perf_counter() - started, 3),
            stdout_tail=stdout[-_TAIL:],
            stderr_tail=stderr[-_TAIL:],
            failure_signature=f"docker infrastructure error: {infra}",
            backend="docker",
        )

    counts = parse_counts(combined)
    status = classify(proc.returncode, combined, counts)
    return ExecutionResult(
        status=status,
        exit_code=proc.returncode,
        duration_seconds=round(time.perf_counter() - started, 3),
        n_passed=counts.get("passed", 0),
        n_failed=counts.get("failed", 0),
        n_errors=counts.get("errors", 0),
        n_skipped=counts.get("skipped", 0),
        stdout_tail=stdout[-_TAIL:],
        stderr_tail=stderr[-_TAIL:],
        failure_signature=failure_signature(combined) if not status.is_pass else "",
        backend="docker",
    )


#: Substrings that mean docker itself failed, not that a test failed.
_DOCKER_INFRA_MARKERS = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error during connect",
    "is the docker daemon running",
    "unable to find image",
    "no such image",
    "pull access denied",
    "manifest unknown",
    "permission denied while trying to connect",
    "docker: invalid reference format",
    "oci runtime create failed",
    "error response from daemon",
)


def _docker_infra_error(output: str) -> str:
    lowered = output.lower()
    for marker in _DOCKER_INFRA_MARKERS:
        if marker in lowered:
            for line in output.splitlines():
                if marker in line.lower():
                    return " ".join(line.split())[:200]
            return marker
    return ""


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return raw.decode("utf-8", "replace")
