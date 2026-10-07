"""Central configuration.

All settings are read from the environment (prefix ``IRTG_``) or a ``.env``
file. Every external dependency is optional: absent credentials degrade to a
local, clearly-labelled fallback so the pipeline stays runnable and testable
offline.
"""

from __future__ import annotations

import functools
import tempfile
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EmbeddingBackend = Literal["hash", "sentence_transformers", "jina"]
SandboxBackend = Literal["subprocess", "docker"]
VectorBackend = Literal["auto", "chroma", "numpy"]
LLMBackend = Literal["auto", "groq", "bedrock", "scripted"]
DecisionBackend = Literal["auto", "jev", "llm_adapter", "heuristic"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="IRTG_",
        env_file=(".env",),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------------------------------------------------------------- generative
    llm_backend: LLMBackend = "auto"
    groq_api_key: str | None = None
    reasoning_model: str = "llama-3.3-70b-versatile"
    codegen_model: str = "qwen-2.5-coder-32b"

    # AWS Bedrock (alternative host for the same two model roles). Uses the
    # Converse API, which is uniform across providers, with a long-term Bedrock
    # API key as a bearer token.
    bedrock_api_key: str | None = None
    bedrock_region: str = "us-east-1"
    bedrock_reasoning_model: str = "us.meta.llama3-3-70b-instruct-v1:0"
    bedrock_codegen_model: str = "qwen.qwen3-coder-30b-a3b-v1:0"
    bedrock_decision_model: str = "qwen.qwen3-32b-v1:0"
    bedrock_timeout_seconds: float = 120.0
    generation_temperature: float = 0.2
    generation_max_tokens: int = 2048
    generation_retries: int = 3
    repair_attempts: int = 1
    cassette_dir: Path = Path("fixtures/cassettes")

    # ----------------------------------------------------------------- decision
    decision_backend: DecisionBackend = "auto"
    typesafe_api_key: str | None = None
    jev_model: str = "jev-latest"
    jev_base_url: str = "https://api.typesafe.ai/v1"
    jev_timeout_seconds: float = 30.0
    jev_allow_heuristic_fallback: bool = True
    #: Answer the same typed questions with a chat model when Jev is unavailable.
    #: Better than the keyword heuristics, and still not Jev: results are recorded
    #: as DecisionSource.LLM_ADAPTER, never as DecisionSource.JEV.
    allow_llm_decision_adapter: bool = True

    # --------------------------------------------------------------- embeddings
    embedding_backend: EmbeddingBackend = "hash"
    embedding_model: str = "jinaai/jina-embeddings-v2-base-code"
    embedding_dim: int = 768
    jina_api_key: str | None = None

    # ------------------------------------------------------------------ storage
    data_dir: Path = Path(".irtg")
    db_path: Path = Path(".irtg/irtg.sqlite3")
    chroma_dir: Path = Path(".irtg/chroma")
    repo_cache_dir: Path = Path(".irtg/repos")
    #: Worktrees default to local scratch space, NOT the project directory.
    #: They are created and destroyed constantly, and when the project lives in a
    #: synced folder (OneDrive, Dropbox, Google Drive) the sync client holds handles
    #: and dehydrates files mid-run. That produced intermittent
    #: `ModuleNotFoundError` inside the sandbox, which looks exactly like a failing
    #: test -- i.e. silently wrong measurements rather than errors.
    worktree_dir: Path = Path(tempfile.gettempdir()) / "irtg-worktrees"
    dataset_cache_dir: Path = Path(".irtg/datasets")

    # ------------------------------------------------------------------ sandbox
    sandbox_backend: SandboxBackend = "subprocess"
    sandbox_image: str = "python:3.11-slim"
    #: SWE-bench publishes a pre-built image per instance, with the repository and
    #: its *contemporary* dependency versions already installed. Using them is the
    #: only way to get faithful numbers on the full benchmark: resolving a 2021
    #: project's pins against today's PyPI produces ImportErrors that have nothing
    #: to do with the generated test.
    sandbox_use_instance_image: bool = False
    sandbox_image_template: str = "swebench/sweb.eval.x86_64.{instance_id}:latest"
    sandbox_instance_python: str = "/opt/miniconda3/envs/testbed/bin/python"
    sandbox_instance_workdir: str = "/testbed"
    sandbox_container_python: str = "python"
    sandbox_container_workdir: str = "/work"
    sandbox_memory: str = "2g"
    sandbox_cpus: str = "2"
    test_timeout_seconds: int = 120
    mutation_timeout_seconds: int = 600
    #: Mutants per test. Each one is a full pytest run, so this is the main knob
    #: on sweep wall time.
    mutation_max_mutants: int = 24
    sandbox_network: bool = False

    # -------------------------------------------------------------------- rag
    vector_backend: VectorBackend = "auto"
    chunk_max_lines: int = 120
    retrieval_top_k: int = 12
    retrieval_history_top_k: int = 5
    retrieval_candidate_multiplier: int = 3
    index_max_files: int | None = None

    # -------------------------------------------------------------------- gates
    flakiness_reruns: int = 5
    relevance_keep_threshold: float = 0.55
    human_review_confidence_threshold: float = 0.65
    max_tests_per_instance: int = 3

    # ------------------------------------------------------------------- github
    github_token: str | None = None
    github_webhook_secret: str | None = None
    github_post_comments: bool = False

    # ------------------------------------------------------------------ runtime
    log_level: str = "INFO"
    seed: int = 20260922

    @field_validator("data_dir", "db_path", "chroma_dir", "repo_cache_dir", "worktree_dir",
                     "dataset_cache_dir", "cassette_dir", mode="before")
    @classmethod
    def _expand(cls, v: object) -> object:
        if isinstance(v, str):
            return Path(v).expanduser()
        return v

    # ------------------------------------------------------------------ helpers
    @property
    def has_groq(self) -> bool:
        return bool(self.groq_api_key)

    @property
    def has_bedrock(self) -> bool:
        return bool(self.bedrock_api_key)

    @property
    def has_generation(self) -> bool:
        return self.has_groq or self.has_bedrock

    @property
    def has_jev(self) -> bool:
        return bool(self.typesafe_api_key)

    #: Folder names that indicate a cloud-sync client is watching the directory.
    #: ClassVar, so pydantic treats it as a constant rather than a settings field.
    SYNC_MARKERS: ClassVar[tuple[str, ...]] = (
        "onedrive", "dropbox", "google drive", "googledrive", "icloud",
        "box sync", "creative cloud",
    )

    def synced_paths(self) -> dict[str, Path]:
        """Configured paths that sit inside a cloud-synced folder.

        Sync clients lock and dehydrate files, which inside a test sandbox surfaces
        as import errors indistinguishable from a failing test. Worth warning about
        loudly rather than debugging twice.
        """
        out: dict[str, Path] = {}
        for name, path in (
            ("data_dir", self.data_dir),
            ("worktree_dir", self.worktree_dir),
            ("repo_cache_dir", self.repo_cache_dir),
        ):
            lowered = str(Path(path).resolve()).lower()
            if any(marker in lowered for marker in self.SYNC_MARKERS):
                out[name] = Path(path)
        return out

    def ensure_dirs(self) -> None:
        for p in (
            self.data_dir,
            self.db_path.parent,
            self.chroma_dir,
            self.repo_cache_dir,
            self.worktree_dir,
            self.dataset_cache_dir,
        ):
            Path(p).mkdir(parents=True, exist_ok=True)


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    settings = Settings()
    settings.ensure_dirs()
    return settings


def reset_settings_cache() -> None:
    """Drop the cached singleton (used by tests that patch the environment)."""
    get_settings.cache_clear()


# Convenience default used as a Field default in a few dataclass-ish places.
SETTINGS_FIELD = Field(default_factory=get_settings, exclude=True)
