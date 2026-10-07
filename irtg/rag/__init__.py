"""Retrieval-augmented context: chunk embedding, vector storage, retrieval.

The three-way ablation in `irtg.models.Condition` is implemented here:
`llm_only` returns an empty bundle, `rag_code` fills the code channel, and
`rag_code_history` adds the git-history channel.
"""

from irtg.rag.embed import Embedder, cosine, get_embedder, is_semantic
from irtg.rag.history import mine_history_chunks
from irtg.rag.retrieve import (
    build_code_index,
    build_history_index,
    build_query,
    render_context,
    retrieve,
)
from irtg.rag.store import ChunkIndex, clear_vector_store, collection_name

__all__ = [
    "ChunkIndex",
    "Embedder",
    "build_code_index",
    "build_history_index",
    "build_query",
    "clear_vector_store",
    "collection_name",
    "cosine",
    "get_embedder",
    "is_semantic",
    "mine_history_chunks",
    "render_context",
    "retrieve",
]
