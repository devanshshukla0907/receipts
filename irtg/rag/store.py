"""Vector store.

ChromaDB is the primary backend. A numpy backend with the same interface exists
because the benchmark must stay runnable when Chroma cannot be installed, and
because for a single repository (a few thousand chunks) exact cosine search is
both faster and more accurate than ANN -- there is no reason to let an index
approximation confound a retrieval ablation.
"""

from __future__ import annotations

import json
import re
import shutil
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.models import ChunkKind, CodeChunk, RetrievedChunk
from irtg.rag.embed import Embedder, get_embedder

log = get_logger(__name__)

_NAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_META_KEYS = ("repo", "commit", "path", "qualname", "kind", "start_line", "end_line",
              "channel", "language")


def collection_name(repo: str, commit: str = "", channel: str = "code") -> str:
    """Chroma-safe collection id: 3-512 chars, alphanumeric edges."""
    base = f"{channel}-{repo}-{commit[:8] or 'head'}"
    safe = _NAME_SAFE.sub("-", base).strip("-._")
    if len(safe) < 3:
        safe = f"col-{safe}"
    return safe[:500]


def embedding_text(chunk: CodeChunk) -> str:
    """What we actually embed: location + name + body.

    The path and qualified name are prepended deliberately -- for a diff-driven
    query, the name of the changed symbol is the single strongest signal, and
    every backend (semantic or lexical) benefits from seeing it.
    """
    head = f"{chunk.path}::{chunk.qualname}" if chunk.qualname else chunk.path
    return f"{head}\n{chunk.text}"


def _to_metadata(chunk: CodeChunk) -> dict[str, Any]:
    return {
        "repo": chunk.repo,
        "commit": chunk.commit,
        "path": chunk.path,
        "qualname": chunk.qualname,
        "kind": str(chunk.kind),
        "start_line": int(chunk.start_line),
        "end_line": int(chunk.end_line),
        "channel": chunk.channel,
        "language": chunk.language,
    }


def _from_record(chunk_id: str, document: str, meta: dict[str, Any]) -> CodeChunk:
    # `document` carries the "path::qualname\n" header added by embedding_text.
    text = document.split("\n", 1)[1] if "\n" in document else document
    try:
        kind = ChunkKind(str(meta.get("kind", "function")))
    except ValueError:
        kind = ChunkKind.FUNCTION
    return CodeChunk(
        chunk_id=chunk_id,
        repo=str(meta.get("repo", "")),
        commit=str(meta.get("commit", "")),
        path=str(meta.get("path", "")),
        qualname=str(meta.get("qualname", "")),
        kind=kind,
        start_line=int(meta.get("start_line", 0) or 0),
        end_line=int(meta.get("end_line", 0) or 0),
        text=text,
        language=str(meta.get("language", "python")),
        channel=str(meta.get("channel", "code")),
    )


# ---------------------------------------------------------------------------
# backends
# ---------------------------------------------------------------------------


class VectorBackend(ABC):
    name: str

    @abstractmethod
    def upsert(
        self,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[dict[str, Any]],
    ) -> None: ...

    @abstractmethod
    def query(
        self, embedding: Sequence[float], k: int, where: dict[str, Any] | None = None
    ) -> list[tuple[str, str, dict[str, Any], float]]:
        """Return (id, document, metadata, similarity) ordered by similarity desc."""

    @abstractmethod
    def count(self) -> int: ...

    def close(self) -> None:  # pragma: no cover - optional
        return None


class NumpyBackend(VectorBackend):
    """Exact cosine search over an in-memory matrix, persisted as npz+json."""

    name = "numpy"

    def __init__(self, path: Path, dim: int) -> None:
        self.path = path
        self.dim = dim
        self._ids: list[str] = []
        self._docs: list[str] = []
        self._meta: list[dict[str, Any]] = []
        self._matrix = np.zeros((0, dim), dtype=np.float32)
        self._index: dict[str, int] = {}
        self._load()

    # ------------------------------------------------------------- persistence
    @property
    def _vec_file(self) -> Path:
        return self.path.with_suffix(".npz")

    @property
    def _meta_file(self) -> Path:
        return self.path.with_suffix(".json")

    def _load(self) -> None:
        if not (self._vec_file.exists() and self._meta_file.exists()):
            return
        try:
            with np.load(self._vec_file) as data:
                matrix = data["vectors"].astype(np.float32)
            payload = json.loads(self._meta_file.read_text(encoding="utf-8"))
            if matrix.shape[0] != len(payload["ids"]) or matrix.shape[1] != self.dim:
                log.warning("stale vector cache at %s; rebuilding", self.path)
                return
            self._matrix = matrix
            self._ids = list(payload["ids"])
            self._docs = list(payload["documents"])
            self._meta = list(payload["metadatas"])
            self._index = {cid: i for i, cid in enumerate(self._ids)}
            log.debug("loaded %d vector(s) from %s", len(self._ids), self.path)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not load vector cache %s (%s)", self.path, exc)

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self._vec_file, vectors=self._matrix)
        self._meta_file.write_text(
            json.dumps({"ids": self._ids, "documents": self._docs, "metadatas": self._meta}),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------- api
    def upsert(
        self,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[dict[str, Any]],
    ) -> None:
        if not ids:
            return
        new_rows: list[np.ndarray] = []
        for cid, vec, doc, meta in zip(ids, embeddings, documents, metadatas, strict=True):
            arr = np.asarray(vec, dtype=np.float32)
            if cid in self._index:
                self._matrix[self._index[cid]] = arr
                pos = self._index[cid]
                self._docs[pos] = doc
                self._meta[pos] = meta
                continue
            self._index[cid] = len(self._ids)
            self._ids.append(cid)
            self._docs.append(doc)
            self._meta.append(meta)
            new_rows.append(arr)
        if new_rows:
            self._matrix = np.vstack([self._matrix, np.vstack(new_rows)])
        self._persist()

    def query(
        self, embedding: Sequence[float], k: int, where: dict[str, Any] | None = None
    ) -> list[tuple[str, str, dict[str, Any], float]]:
        if not self._ids:
            return []
        q = np.asarray(embedding, dtype=np.float32)
        qn = float(np.linalg.norm(q))
        if qn:
            q = q / qn
        norms = np.linalg.norm(self._matrix, axis=1)
        norms[norms == 0] = 1.0
        sims = (self._matrix @ q) / norms

        candidates = range(len(self._ids))
        if where:
            candidates = [
                i for i in candidates
                if all(str(self._meta[i].get(key)) == str(val) for key, val in where.items())
            ]
            if not candidates:
                return []
        order = sorted(candidates, key=lambda i: -float(sims[i]))[:k]
        return [(self._ids[i], self._docs[i], self._meta[i], float(sims[i])) for i in order]

    def count(self) -> int:
        return len(self._ids)


class ChromaBackend(VectorBackend):
    """Persistent ChromaDB collection. Embeddings are always supplied by us."""

    name = "chroma"

    def __init__(self, directory: Path, collection: str) -> None:
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        directory.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(
            path=str(directory),
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
        )
        try:
            self._collection = self._client.get_or_create_collection(
                name=collection,
                metadata={"hnsw:space": "cosine"},
                embedding_function=None,
            )
        except TypeError:  # pragma: no cover - older/newer signature
            self._collection = self._client.get_or_create_collection(
                name=collection, metadata={"hnsw:space": "cosine"}
            )

    def upsert(
        self,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[dict[str, Any]],
    ) -> None:
        if not ids:
            return
        self._collection.upsert(
            ids=list(ids),
            embeddings=[list(map(float, e)) for e in embeddings],
            documents=list(documents),
            metadatas=[dict(m) for m in metadatas],
        )

    def query(
        self, embedding: Sequence[float], k: int, where: dict[str, Any] | None = None
    ) -> list[tuple[str, str, dict[str, Any], float]]:
        if self.count() == 0:
            return []
        result = self._collection.query(
            query_embeddings=[list(map(float, embedding))],
            n_results=min(k, max(self.count(), 1)),
            where=where or None,
            include=["documents", "metadatas", "distances"],
        )
        ids = (result.get("ids") or [[]])[0]
        docs = (result.get("documents") or [[]])[0]
        metas = (result.get("metadatas") or [[]])[0]
        dists = (result.get("distances") or [[]])[0]
        out: list[tuple[str, str, dict[str, Any], float]] = []
        for cid, doc, meta, dist in zip(ids, docs, metas, dists, strict=False):
            out.append((str(cid), str(doc or ""), dict(meta or {}), 1.0 - float(dist)))
        return out

    def count(self) -> int:
        try:
            return int(self._collection.count())
        except Exception:  # noqa: BLE001 - pragma: no cover
            return 0


def _make_backend(collection: str, dim: int) -> VectorBackend:
    settings = get_settings()
    choice = settings.vector_backend
    if choice in ("auto", "chroma"):
        try:
            backend = ChromaBackend(settings.chroma_dir, collection)
            log.debug("vector backend: chroma (%s)", collection)
            return backend
        except Exception as exc:  # noqa: BLE001
            if choice == "chroma":
                raise
            log.info("chromadb unavailable (%s); using exact numpy search", exc)
    return NumpyBackend(settings.chroma_dir / "numpy" / collection, dim)


# ---------------------------------------------------------------------------
# public index
# ---------------------------------------------------------------------------


class ChunkIndex:
    """A single repo+commit+channel index of `CodeChunk`s."""

    def __init__(
        self,
        repo: str,
        commit: str = "",
        *,
        channel: str = "code",
        embedder: Embedder | None = None,
    ) -> None:
        self.repo = repo
        self.commit = commit
        self.channel = channel
        self.embedder = embedder or get_embedder()
        self.collection = collection_name(repo, commit, channel)
        self._backend = _make_backend(self.collection, self.embedder.dim)

    # ------------------------------------------------------------------- write
    def add(self, chunks: Sequence[CodeChunk], *, batch_size: int = 256) -> int:
        """Embed and upsert. Returns the number of chunks written."""
        chunks = [c for c in chunks if c.text.strip()]
        if not chunks:
            return 0
        written = 0
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            texts = [embedding_text(c) for c in batch]
            vectors = self.embedder.embed_documents(texts)
            self._backend.upsert(
                ids=[c.chunk_id for c in batch],
                embeddings=vectors,
                documents=texts,
                metadatas=[_to_metadata(c) for c in batch],
            )
            written += len(batch)
        log.info("indexed %d chunk(s) into %s [%s]", written, self.collection,
                 self._backend.name)
        return written

    # -------------------------------------------------------------------- read
    def search(
        self,
        query: str,
        k: int | None = None,
        *,
        where: dict[str, Any] | None = None,
        exclude_paths: Sequence[str] = (),
        exclude_chunk_ids: Sequence[str] = (),
    ) -> list[RetrievedChunk]:
        """Nearest chunks to `query`.

        `exclude_paths` exists so retrieval cannot hand the generator the very
        file the diff changed as if it were independent context. Over-fetching
        by `retrieval_candidate_multiplier` keeps `k` results after exclusion.
        """
        settings = get_settings()
        k = k or settings.retrieval_top_k
        if self.count() == 0:
            return []
        vector = self.embedder.embed_query(query)
        fetch = max(k * settings.retrieval_candidate_multiplier, k)
        rows = self._backend.query(vector, fetch, where=where)

        skip_paths = {p.replace("\\", "/") for p in exclude_paths}
        skip_ids = set(exclude_chunk_ids)
        out: list[RetrievedChunk] = []
        for cid, doc, meta, score in rows:
            if cid in skip_ids:
                continue
            if str(meta.get("path", "")).replace("\\", "/") in skip_paths:
                continue
            out.append(
                RetrievedChunk(
                    chunk=_from_record(cid, doc, meta),
                    vector_score=round(score, 6),
                    rank=len(out),
                )
            )
            if len(out) >= k:
                break
        return out

    def count(self) -> int:
        return self._backend.count()

    @property
    def backend_name(self) -> str:
        return self._backend.name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"ChunkIndex(collection={self.collection!r}, backend={self.backend_name}, "
            f"embedder={self.embedder.name}, n={self.count()})"
        )


def clear_vector_store() -> None:
    """Drop every index. Used by `irtg index --rebuild` and the test suite."""
    directory = get_settings().chroma_dir
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)
        log.info("cleared vector store at %s", directory)
    directory.mkdir(parents=True, exist_ok=True)
