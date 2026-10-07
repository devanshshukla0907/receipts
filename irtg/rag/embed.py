"""Embedding backends.

Three, all behind one `Embedder` protocol:

* ``jina``                 -- jina-embeddings-v2-base-code via the Jina API.
                              Code-native and the intended production backend.
* ``sentence_transformers``-- the same model (or any ST model) run locally.
* ``hash``                 -- a deterministic lexical embedding: identifier-aware
                              tokenisation, feature hashing, sublinear tf, L2
                              normalisation. No network, no model download, no
                              GPU. It is a *weak lexical baseline*, not a
                              semantic model, and is labelled as such everywhere
                              it appears so no result is ever silently
                              attributed to a real code embedder.

The default is ``hash`` so the pipeline is runnable and testable out of the box;
benchmark runs should set ``IRTG_EMBEDDING_BACKEND=jina``.
"""

from __future__ import annotations

import functools
import hashlib
import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import numpy as np

from irtg.config import Settings, get_settings
from irtg.log import get_logger

log = get_logger(__name__)

JINA_ENDPOINT = "https://api.jina.ai/v1/embeddings"
_BATCH = 64


@runtime_checkable
class Embedder(Protocol):
    """Minimal contract the vector store depends on."""

    name: str
    dim: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


# ---------------------------------------------------------------------------
# tokenisation shared by the lexical backend
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+|[^\sA-Za-z0-9_]")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_PY_STOP = frozenset(
    """
    self cls def class return if else elif for while in is not and or none true false
    import from as pass raise try except finally with lambda yield assert global
    nonlocal del async await print str int float bool list dict set tuple object
    the a an of to it this that value values type types
    """.split()
)


def code_tokens(text: str) -> list[str]:
    """Identifier-aware tokenisation: `parse_dateTime` -> parse, date, time."""
    out: list[str] = []
    for raw in _TOKEN.findall(text):
        if not raw or not raw[0].isalpha() and not raw[0] == "_":
            continue
        for part in _CAMEL.split(raw):
            for piece in part.split("_"):
                piece = piece.lower()
                if len(piece) > 1 and piece not in _PY_STOP:
                    out.append(piece)
    return out


# ---------------------------------------------------------------------------
# hash (lexical) backend
# ---------------------------------------------------------------------------


class HashEmbedder:
    """Feature-hashing bag-of-identifiers. Deterministic and offline.

    Honest about what it is: lexical overlap, not semantics. Two functions that
    do the same thing with different names will not be neighbours here.
    """

    name = "hash-lexical-v1"
    semantic = False

    def __init__(self, dim: int = 768) -> None:
        self.dim = dim

    def _vector(self, text: str) -> list[float]:
        vec = np.zeros(self.dim, dtype=np.float32)
        tokens = code_tokens(text)
        if not tokens:
            return vec.tolist()
        counts = Counter(tokens)
        # bigrams capture a little word order, which matters for code
        counts.update(f"{a}~{b}" for a, b in zip(tokens, tokens[1:], strict=False))
        for token, count in counts.items():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[idx] += sign * (1.0 + math.log(count))
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec /= norm
        return vec.tolist()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


# ---------------------------------------------------------------------------
# sentence-transformers backend
# ---------------------------------------------------------------------------


class SentenceTransformerEmbedder:
    """Local execution of a HF embedding model (e.g. jina-embeddings-v2-base-code)."""

    semantic = True

    def __init__(self, model_name: str) -> None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional
            raise RuntimeError(
                'sentence-transformers is not installed: pip install -e ".[embeddings]"'
            ) from exc
        log.info("loading local embedding model %s", model_name)
        self._model = SentenceTransformer(model_name, trust_remote_code=True)
        self.name = f"st:{model_name}"
        self.dim = int(self._model.get_sentence_embedding_dimension())

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = self._model.encode(
            list(texts), batch_size=16, normalize_embeddings=True, show_progress_bar=False
        )
        return [list(map(float, v)) for v in vectors]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


# ---------------------------------------------------------------------------
# jina api backend
# ---------------------------------------------------------------------------


class JinaEmbedder:
    """jina-embeddings-v2-base-code through the hosted API."""

    semantic = True

    def __init__(self, model_name: str, api_key: str, dim: int = 768) -> None:
        if not api_key:
            raise RuntimeError("IRTG_JINA_API_KEY is required for the jina backend")
        self._model_name = model_name.split("/")[-1]
        self._api_key = api_key
        self.name = f"jina:{self._model_name}"
        self.dim = dim

    def _post(self, texts: Sequence[str], task: str) -> list[list[float]]:
        import httpx
        from tenacity import retry, stop_after_attempt, wait_exponential

        @retry(stop=stop_after_attempt(4), wait=wait_exponential(min=1, max=20), reraise=True)
        def _call(batch: Sequence[str]) -> list[list[float]]:
            response = httpx.post(
                JINA_ENDPOINT,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self._model_name,
                    "task": task,
                    "input": [{"text": t} for t in batch],
                },
                timeout=60.0,
            )
            response.raise_for_status()
            payload = response.json()
            rows = sorted(payload["data"], key=lambda d: d.get("index", 0))
            return [list(map(float, r["embedding"])) for r in rows]

        out: list[list[float]] = []
        for start in range(0, len(texts), _BATCH):
            out.extend(_call(texts[start : start + _BATCH]))
        return out

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._post(texts, "retrieval.passage")

    def embed_query(self, text: str) -> list[float]:
        return self._post([text], "retrieval.query")[0]


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------


def build_embedder(settings: Settings | None = None) -> Embedder:
    settings = settings or get_settings()
    backend = settings.embedding_backend

    if backend == "jina":
        try:
            return JinaEmbedder(settings.embedding_model, settings.jina_api_key or "",
                                dim=settings.embedding_dim)
        except RuntimeError as exc:
            log.warning("jina backend unavailable (%s); using the lexical fallback", exc)
            return HashEmbedder(settings.embedding_dim)

    if backend == "sentence_transformers":
        try:
            return SentenceTransformerEmbedder(settings.embedding_model)
        except RuntimeError as exc:
            log.warning("local embedder unavailable (%s); using the lexical fallback", exc)
            return HashEmbedder(settings.embedding_dim)

    return HashEmbedder(settings.embedding_dim)


@functools.lru_cache(maxsize=4)
def get_embedder(backend: str | None = None, model: str | None = None) -> Embedder:
    """Cached embedder. Args participate in the cache key only."""
    settings = get_settings()
    if backend or model:
        settings = settings.model_copy(
            update={
                "embedding_backend": backend or settings.embedding_backend,
                "embedding_model": model or settings.embedding_model,
            }
        )
    embedder = build_embedder(settings)
    log.info("embedder: %s (dim=%d)", embedder.name, embedder.dim)
    return embedder


def is_semantic(embedder: Embedder) -> bool:
    """Whether the backend is a real code embedder -- reported alongside results."""
    return bool(getattr(embedder, "semantic", False))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    va, vb = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    return float(np.dot(va, vb) / denom) if denom else 0.0
