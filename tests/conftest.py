"""Test configuration.

Every test runs against a temporary data directory so the suite never touches a
real benchmark database, vector store or repository cache.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    root = tmp_path_factory.mktemp("irtg-test-home")
    cassettes = Path(__file__).resolve().parents[1] / "fixtures" / "cassettes"
    env = {
        "IRTG_DATA_DIR": str(root),
        "IRTG_DB_PATH": str(root / "irtg.sqlite3"),
        "IRTG_CHROMA_DIR": str(root / "chroma"),
        "IRTG_REPO_CACHE_DIR": str(root / "repos"),
        "IRTG_WORKTREE_DIR": str(root / "worktrees"),
        "IRTG_DATASET_CACHE_DIR": str(root / "datasets"),
        "IRTG_CASSETTE_DIR": str(cassettes),
        # Deterministic, offline defaults. Every credential is blanked and the LLM
        # decision adapter is disabled, so a populated `.env` can never turn the
        # test suite into a billable, non-deterministic run against real APIs.
        "IRTG_EMBEDDING_BACKEND": "hash",
        "IRTG_VECTOR_BACKEND": "numpy",
        "IRTG_LLM_BACKEND": "scripted",
        "IRTG_GROQ_API_KEY": "",
        "IRTG_BEDROCK_API_KEY": "",
        "IRTG_TYPESAFE_API_KEY": "",
        "IRTG_JINA_API_KEY": "",
        "IRTG_DECISION_BACKEND": "heuristic",
        "IRTG_ALLOW_LLM_DECISION_ADAPTER": "false",
        "IRTG_JEV_ALLOW_HEURISTIC_FALLBACK": "true",
        "IRTG_FLAKINESS_RERUNS": "2",
        "IRTG_MAX_TESTS_PER_INSTANCE": "3",
        "IRTG_LOG_LEVEL": "WARNING",
    }
    previous = {k: os.environ.get(k) for k in env}
    os.environ.update(env)

    from irtg.config import reset_settings_cache
    from irtg.db import reset_store

    reset_settings_cache()
    reset_store()
    yield
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    reset_settings_cache()
    reset_store()


@pytest.fixture(scope="session")
def fixture_instances():  # noqa: ANN201
    from irtg.data import load_instances

    return load_instances("fixtures")


@pytest.fixture(scope="session")
def chunk_instance(fixture_instances):  # noqa: ANN001, ANN201
    """The off-by-one fixture: chunk() drops its final partial chunk."""
    return next(i for i in fixture_instances if "chunk-remainder" in i.instance_id)


@pytest.fixture(scope="session")
def none_instance(fixture_instances):  # noqa: ANN001, ANN201
    """The None-handling fixture: normalise_name(None) raises."""
    return next(i for i in fixture_instances if "normalise-none" in i.instance_id)


@pytest.fixture(scope="session")
def fixture_repo(chunk_instance) -> Path:  # noqa: ANN001
    return Path(chunk_instance.local_path)
