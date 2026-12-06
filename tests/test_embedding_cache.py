"""The checked-in document-vector cache lets a cold start index without Gemini."""

import glob

import pytest

import app.rag.ingest as ingest_module
from app.config import get_settings
from tests.doubles import fake_embed_texts


@pytest.fixture
def counting_embed(monkeypatch):
    calls: list[list[str]] = []

    def embed(texts, client=None, task_type=None):
        calls.append(list(texts))
        return fake_embed_texts(texts, client=client, task_type=task_type)

    monkeypatch.setattr("app.rag.ingest.embed_texts", embed)
    return calls


def test_only_uncached_chunks_are_embedded_and_then_cached(tmp_path, monkeypatch, counting_embed):
    monkeypatch.setenv("AGENTDESK_EMBED_CACHE", str(tmp_path / "cache.npz"))

    first = ingest_module.embed_documents(["alpha", "beta"])
    assert counting_embed == [["alpha", "beta"]]

    second = ingest_module.embed_documents(["alpha", "beta", "gamma"])
    assert counting_embed[1:] == [["gamma"]]  # only the new chunk hits the API
    assert len(second) == 3
    for got, want in zip(second[:2], first, strict=True):
        assert got == pytest.approx(want, abs=1e-2)  # float16 storage

    ingest_module.embed_documents(["gamma", "alpha"])
    assert len(counting_embed) == 2  # fully cached: no call at all


def test_unreadable_cache_falls_back_to_embedding(tmp_path, monkeypatch, counting_embed):
    bad = tmp_path / "cache.npz"
    bad.write_bytes(b"not an npz")
    monkeypatch.setenv("AGENTDESK_EMBED_CACHE", str(bad))
    assert len(ingest_module.embed_documents(["alpha"])) == 1
    assert counting_embed == [["alpha"]]


def test_shipped_cache_covers_the_whole_sample_corpus(monkeypatch):
    """If this fails, docs or chunking changed: run `python -m scripts.ingest_docs`
    once with a working GEMINI_API_KEY and commit data/embeddings/."""
    monkeypatch.delenv("AGENTDESK_EMBED_CACHE", raising=False)
    settings = get_settings()
    cache = ingest_module._load_cache(settings.embed_cache_path)
    assert cache, f"missing {settings.embed_cache_path}"
    for path in sorted(glob.glob("data/sample_docs/*.md")):
        with open(path, encoding="utf-8") as f:
            for chunk in ingest_module.chunk_text(f.read()):
                key = ingest_module._cache_key(settings.embed_model, "RETRIEVAL_DOCUMENT", chunk)
                assert key in cache, f"{path} has an uncached chunk"
