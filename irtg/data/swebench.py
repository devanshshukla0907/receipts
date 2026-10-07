"""SWE-bench Lite / Verified loader.

Why this dataset rather than mining commits ourselves: for ~300 real GitHub
issues it already ships the four things a fault-revealing-test study needs and
that are expensive to reconstruct correctly:

1. the repository at the pre-fix commit (`base_commit`),
2. the gold source patch that fixed it (`patch`),
3. the developer's own regression test (`test_patch`) -- our human baseline,
4. `FAIL_TO_PASS` / `PASS_TO_PASS` -- the exact ground truth for
   "fails before, passes after", which is our definition of fault-revealing.

Harness note: SWE-bench's own harness builds a per-instance Docker image from
`environment_setup_commit` + `version`. We keep those fields and hand them to
`irtg.execution.sandbox`, which mirrors the same idea (pre/post trees created
with `git worktree`, tests run in an isolated interpreter) without taking on the
full 2k-image build. `SWEBENCH_ENV_HINTS` records the per-repo install command
so the sandbox does not have to guess.
"""

from __future__ import annotations

import ast
import json
import random
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import BenchInstance

log = get_logger(__name__)

SWEBENCH_LITE = "princeton-nlp/SWE-bench_Lite"
SWEBENCH_VERIFIED = "princeton-nlp/SWE-bench_Verified"
SWEBENCH_FULL = "princeton-nlp/SWE-bench"

DATASET_ALIASES: dict[str, str] = {
    "lite": SWEBENCH_LITE,
    "swebench_lite": SWEBENCH_LITE,
    "verified": SWEBENCH_VERIFIED,
    "swebench_verified": SWEBENCH_VERIFIED,
    "full": SWEBENCH_FULL,
    "swebench": SWEBENCH_FULL,
}

#: The twelve repositories SWE-bench Lite draws from.
SWEBENCH_REPOS: tuple[str, ...] = (
    "astropy/astropy",
    "django/django",
    "matplotlib/matplotlib",
    "mwaskom/seaborn",
    "pallets/flask",
    "psf/requests",
    "pydata/xarray",
    "pylint-dev/pylint",
    "pytest-dev/pytest",
    "scikit-learn/scikit-learn",
    "sphinx-doc/sphinx",
    "sympy/sympy",
)

#: Install command per repo, mirroring SWE-bench's environment specs.
SWEBENCH_ENV_HINTS: dict[str, str] = {
    "astropy/astropy": "python -m pip install -e .[test] --no-build-isolation",
    "django/django": "python -m pip install -e .",
    "matplotlib/matplotlib": "python -m pip install -e . --no-build-isolation",
    "mwaskom/seaborn": "python -m pip install -e .[dev]",
    "pallets/flask": "python -m pip install -e .",
    "psf/requests": "python -m pip install -e .",
    "pydata/xarray": "python -m pip install -e .",
    "pylint-dev/pylint": "python -m pip install -e .",
    "pytest-dev/pytest": "python -m pip install -e .",
    "scikit-learn/scikit-learn": "python -m pip install -e . --no-build-isolation",
    "sphinx-doc/sphinx": "python -m pip install -e .[test]",
    "sympy/sympy": "python -m pip install -e .",
}

_REQUIRED_FIELDS = ("instance_id", "repo", "base_commit", "patch")


# ---------------------------------------------------------------------------
# field coercion
# ---------------------------------------------------------------------------


def _as_list(value: Any) -> list[str]:
    """FAIL_TO_PASS / PASS_TO_PASS arrive as a JSON (sometimes Python-literal) string."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        for parser in (json.loads, ast.literal_eval):
            try:
                parsed = parser(text)
            except (ValueError, SyntaxError):
                continue
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
            if isinstance(parsed, str):
                return [parsed]
        return [text]
    return [str(value)]


def row_to_instance(row: dict[str, Any], *, source: str = "swebench_lite") -> BenchInstance:
    """Convert one dataset row into our `BenchInstance`."""
    missing = [f for f in _REQUIRED_FIELDS if not row.get(f)]
    if missing:
        raise ValueError(f"dataset row missing required field(s): {missing}")
    return BenchInstance(
        instance_id=str(row["instance_id"]),
        repo=str(row["repo"]),
        base_commit=str(row["base_commit"]),
        patch=str(row.get("patch") or ""),
        test_patch=str(row.get("test_patch") or ""),
        problem_statement=str(row.get("problem_statement") or ""),
        hints_text=str(row.get("hints_text") or ""),
        fail_to_pass=_as_list(row.get("FAIL_TO_PASS") or row.get("fail_to_pass")),
        pass_to_pass=_as_list(row.get("PASS_TO_PASS") or row.get("pass_to_pass")),
        environment_setup_commit=(
            str(row["environment_setup_commit"]) if row.get("environment_setup_commit") else None
        ),
        version=str(row["version"]) if row.get("version") else None,
        source=source,
    )


def install_command(repo: str) -> str:
    return SWEBENCH_ENV_HINTS.get(repo, "python -m pip install -e .")


# ---------------------------------------------------------------------------
# jsonl cache
# ---------------------------------------------------------------------------


def write_jsonl(path: Path | str, instances: Iterable[BenchInstance]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8") as fh:
        for inst in instances:
            fh.write(inst.model_dump_json() + "\n")
            n += 1
    log.info("wrote %d instance(s) to %s", n, path)
    return n


def read_jsonl(path: Path | str) -> list[BenchInstance]:
    """Read either our own dumps or a raw SWE-bench jsonl export."""
    path = Path(path)
    out: list[BenchInstance] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            try:
                out.append(
                    BenchInstance.model_validate(row)
                    if "fail_to_pass" in row or "source" in row
                    else row_to_instance(row)
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("%s:%d skipped (%s)", path.name, lineno, exc)
    return out


def _cache_path(dataset: str, split: str) -> Path:
    settings = get_settings()
    safe = dataset.replace("/", "__")
    return settings.dataset_cache_dir / f"{safe}.{split}.jsonl"


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------


def _load_from_hub(dataset: str, split: str) -> list[BenchInstance]:
    try:
        from datasets import load_dataset  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - env dependent
        raise RuntimeError(
            "the `datasets` package is required to pull SWE-bench from the Hub.\n"
            '  pip install -e ".[dataset]"\n'
            "Alternatively drop a jsonl export at "
            f"{_cache_path(dataset, split)} and it will be used instead."
        ) from exc
    log.info("loading %s [%s] from the Hugging Face Hub", dataset, split)
    ds = load_dataset(dataset, split=split)
    source = "swebench_verified" if "Verified" in dataset else "swebench_lite"
    out: list[BenchInstance] = []
    for row in ds:
        try:
            out.append(row_to_instance(dict(row), source=source))
        except Exception as exc:  # noqa: BLE001
            log.warning("skipping malformed row (%s)", exc)
    return out


def load_swebench(
    dataset: str = "lite",
    split: str = "test",
    *,
    limit: int | None = None,
    repos: Sequence[str] | None = None,
    instance_ids: Sequence[str] | None = None,
    shuffle: bool = False,
    seed: int | None = None,
    use_cache: bool = True,
    refresh: bool = False,
    persist: bool = True,
) -> list[BenchInstance]:
    """Load benchmark instances, preferring the local jsonl cache.

    The cache exists so a benchmark sweep is reproducible and so the Hub is hit
    once, not once per condition.
    """
    resolved = DATASET_ALIASES.get(dataset.lower(), dataset)
    cache = _cache_path(resolved, split)

    instances: list[BenchInstance]
    if use_cache and cache.exists() and not refresh:
        instances = read_jsonl(cache)
        log.info("loaded %d instance(s) from cache %s", len(instances), cache)
    else:
        instances = _load_from_hub(resolved, split)
        if persist:
            write_jsonl(cache, instances)

    if repos:
        wanted = set(repos)
        instances = [i for i in instances if i.repo in wanted]
    if instance_ids:
        keep = set(instance_ids)
        instances = [i for i in instances if i.instance_id in keep]

    # Stable, stratified-ish ordering: deterministic by default so that a
    # `--limit 50` run is the *same* 50 instances across all three conditions.
    instances.sort(key=lambda i: i.instance_id)
    if shuffle:
        rng = random.Random(seed if seed is not None else get_settings().seed)
        rng.shuffle(instances)
    if limit is not None:
        instances = instances[:limit]

    if not instances:
        log.warning("no instances selected (dataset=%s repos=%s)", resolved, repos)
    return instances


def load_instances(
    source: str = "lite",
    *,
    limit: int | None = None,
    repos: Sequence[str] | None = None,
    instance_ids: Sequence[str] | None = None,
    shuffle: bool = False,
    seed: int | None = None,
) -> list[BenchInstance]:
    """Unified entry point across dataset sources.

    `source` is one of the SWE-bench aliases, a path to a jsonl file, or
    "fixtures" for the offline self-check instances.
    """
    if source == "fixtures":
        from irtg.data.fixtures import fixture_instances

        out = fixture_instances()
    elif source.endswith((".jsonl", ".json")):
        out = read_jsonl(source)
    else:
        return load_swebench(
            source,
            limit=limit,
            repos=repos,
            instance_ids=instance_ids,
            shuffle=shuffle,
            seed=seed,
        )

    if repos:
        out = [i for i in out if i.repo in set(repos)]
    if instance_ids:
        out = [i for i in out if i.instance_id in set(instance_ids)]
    if shuffle:
        random.Random(seed if seed is not None else get_settings().seed).shuffle(out)
    return out[:limit] if limit is not None else out


def repo_distribution(instances: Sequence[BenchInstance]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for inst in instances:
        counts[inst.repo] = counts.get(inst.repo, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def iter_batches(
    instances: Sequence[BenchInstance], size: int
) -> Iterator[list[BenchInstance]]:
    for start in range(0, len(instances), size):
        yield list(instances[start : start + size])
