"""Chunk -> embed -> upsert into a persistent Chroma collection."""

import glob
import hashlib
import logging
import os
import threading

import chromadb
import numpy as np
from google import genai
from google.genai import types

from app.config import get_settings
from app.errors import RetrievalError
from app.llm.gemini_client import get_client, is_retryable, retry_delay_hint
from app.rag import bm25
from app.util.retry import retry_call

log = logging.getLogger("agentdesk.rag")

# Cosine distance keeps the relevance threshold in app/config.py interpretable:
# 0 is identical, 1 is orthogonal. The default L2 space would make it depend on
# embedding magnitude, which is not a property we want a threshold to track.
COLLECTION_CONFIG = {"hnsw": {"space": "cosine"}}


def chunk_text(text: str, chunk_size: int | None = None, overlap: int | None = None) -> list[str]:
    """Fixed-width overlapping windows over the raw text."""
    settings = get_settings()
    chunk_size = settings.chunk_size if chunk_size is None else chunk_size
    overlap = settings.chunk_overlap if overlap is None else overlap
    if not text:
        return []
    step = max(chunk_size - overlap, 1)
    chunks = [text[start : start + chunk_size] for start in range(0, len(text), step)]
    return [c.strip() for c in chunks if c.strip()]


def embed_texts(
    texts: list[str],
    client: "genai.Client | None" = None,
    task_type: str = "RETRIEVAL_DOCUMENT",
) -> list[list[float]]:
    """Embed in batches - one request per 10k texts is neither polite nor allowed.

    `task_type` selects Gemini's asymmetric embedding mode: documents are embedded
    for `RETRIEVAL_DOCUMENT`, queries for `RETRIEVAL_QUERY` - matching either as
    the corpus grows finds closer neighbours than embedding both the same way.
    """
    if not texts:
        return []
    settings = get_settings()
    client = client or get_client()
    vectors: list[list[float]] = []
    for start in range(0, len(texts), settings.embed_batch_size):
        batch = texts[start : start + settings.embed_batch_size]
        resp = retry_call(
            lambda b=batch: client.models.embed_content(
                model=settings.embed_model,
                contents=b,
                config=types.EmbedContentConfig(taskType=task_type),
            ),
            attempts=settings.llm_max_attempts,
            base_delay=settings.llm_backoff_base,
            retryable=is_retryable,
            delay_hint=retry_delay_hint,
            description="gemini.embed_content",
        )
        vectors.extend(e.values for e in resp.embeddings)
    return vectors


def _cache_key(model: str, task_type: str, text: str) -> str:
    # Same key scheme as eval/run_retrieval_eval.py, so the two caches can share vectors.
    return hashlib.sha256(f"{model}|{task_type}|{text}".encode()).hexdigest()[:24]


def _load_cache(path: str) -> dict[str, np.ndarray]:
    if not path or not os.path.exists(path):
        return {}
    try:
        data = np.load(path)
        return dict(zip(data["keys"].tolist(), data["vecs"], strict=True))
    except Exception as exc:  # a corrupt cache must never block ingest
        log.warning("ignoring unreadable embedding cache %s: %s", path, exc)
        return {}


def _save_cache(path: str, cache: dict[str, np.ndarray]) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        keys = sorted(cache)
        vecs = np.stack([np.asarray(cache[k], dtype=np.float16) for k in keys])
        tmp = f"{path}.tmp.npz"
        np.savez_compressed(tmp, keys=np.array(keys), vecs=vecs)
        os.replace(tmp, path)
    except OSError as exc:  # read-only image or full disk: the vectors are still in Chroma
        log.warning("could not write embedding cache %s: %s", path, exc)


def embed_documents(docs: list[str]) -> list[list[float]]:
    """Embed corpus chunks, reusing the checked-in vector cache where it has them.

    The cache (AGENTDESK_EMBED_CACHE) ships with the repo, so a cold start
    re-indexes the corpus without any Gemini call. Booting used to embed every
    chunk, so an exhausted embedding quota kept the API from starting at all.
    Only chunks whose text changed are sent to Gemini, and they are added to
    the cache for the next run. An empty AGENTDESK_EMBED_CACHE disables it.
    """
    settings = get_settings()
    path = settings.embed_cache_path
    if not path:
        return embed_texts(docs)

    cache = _load_cache(path)
    keys = [_cache_key(settings.embed_model, "RETRIEVAL_DOCUMENT", d) for d in docs]
    missing = [i for i, k in enumerate(keys) if k not in cache]
    log.info("embedding cache: %d/%d chunks cached", len(docs) - len(missing), len(docs))
    if missing:
        fresh = embed_texts([docs[i] for i in missing])
        for i, vec in zip(missing, fresh, strict=True):
            cache[keys[i]] = np.asarray(vec, dtype=np.float16)
        _save_cache(path, cache)
    return [np.asarray(cache[k], dtype=np.float32).tolist() for k in keys]


_clients: dict[str, chromadb.ClientAPI] = {}
_clients_lock = threading.Lock()


def _get_persistent_client(chroma_dir: str) -> chromadb.ClientAPI:
    """One PersistentClient per directory, reused across calls.

    The MCP server runs tool calls for concurrent subtasks in a thread pool
    (see app/mcp/server.py); constructing a fresh chromadb.PersistentClient per
    call races on the same on-disk index and corrupts the Rust binding state
    ("'RustBindingsAPI' object has no attribute 'bindings'"). Caching by path
    keeps client construction single-threaded while still letting tests point
    at a throwaway directory per case.
    """
    client = _clients.get(chroma_dir)
    if client is not None:
        return client
    with _clients_lock:
        client = _clients.get(chroma_dir)
        if client is None:
            client = chromadb.PersistentClient(path=chroma_dir)
            _clients[chroma_dir] = client
        return client


def get_chroma_collection():
    settings = get_settings()
    try:
        client = _get_persistent_client(settings.chroma_dir)
        return client.get_or_create_collection(
            settings.collection_name, configuration=COLLECTION_CONFIG
        )
    except Exception as exc:
        raise RetrievalError(
            f"Could not open the Chroma collection '{settings.collection_name}' at "
            f"{settings.chroma_dir}: {exc}"
        ) from exc


def ingest_docs(docs_dir: str = "data/sample_docs") -> int:
    """Re-ingest every markdown file in docs_dir. Returns the chunk count written.

    Each file's existing chunks are deleted first, so shrinking or deleting
    content in a source doc does not leave orphaned chunks retrievable forever.
    """
    collection = get_chroma_collection()
    files = sorted(glob.glob(os.path.join(docs_dir, "*.md")))
    ids, docs, metadatas = [], [], []

    for path in files:
        fname = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        collection.delete(where={"source_file": fname})
        for i, chunk in enumerate(chunk_text(text)):
            ids.append(f"{fname}#{i}")
            docs.append(chunk)
            metadatas.append({"source_file": fname, "chunk_index": i})

    if not ids:
        log.warning("no markdown files found in %s", docs_dir)
        return 0

    log.info("indexing %d chunks from %d files", len(ids), len(files))
    collection.upsert(
        ids=ids, documents=docs, metadatas=metadatas, embeddings=embed_documents(docs)
    )
    settings = get_settings()
    bm25.invalidate((settings.chroma_dir, settings.collection_name))
    return len(ids)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    count = ingest_docs()
    print(
        f"Ingested {count} chunks into Chroma collection "
        f"'{settings.collection_name}' at {settings.chroma_dir}"
    )
