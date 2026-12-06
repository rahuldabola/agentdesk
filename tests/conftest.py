"""Shared fixtures. Every test in this suite runs offline and costs nothing.

The only things mocked are the true edges of the system: the Gemini generation
API, the Gemini embeddings API, and outbound HTTP. Chroma, LangGraph, and the
MCP client/server protocol all run for real - see tests/doubles.py.
"""

import pytest

import app.graph as graph_module
import app.llm.gemini_client as gemini_client
import app.mcp.shared as shared_mcp
import app.persistence as persistence
from tests.doubles import fake_embed_texts, flatten_exception, in_memory_mcp_session

__all__ = ["fake_embed_texts", "flatten_exception", "in_memory_mcp_session"]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr("app.rag.ingest.embed_texts", fake_embed_texts)
    monkeypatch.setattr("app.rag.retriever.embed_texts", fake_embed_texts)
    return fake_embed_texts


@pytest.fixture
def isolated_chroma(tmp_path, monkeypatch):
    """Point the whole app at a throwaway Chroma directory and collection."""
    monkeypatch.setenv("AGENTDESK_CHROMA_DIR", str(tmp_path / "chroma"))
    monkeypatch.setenv("AGENTDESK_COLLECTION", "agentdesk-test")
    # Real cached vectors would mix with fake test embeddings of another dimension.
    monkeypatch.setenv("AGENTDESK_EMBED_CACHE", "")
    return tmp_path


@pytest.fixture
def no_network(monkeypatch):
    """Fail loudly if a test reaches for the network by accident."""

    def _boom(*args, **kwargs):
        raise AssertionError("a test attempted a real HTTP request")

    monkeypatch.setattr("app.mcp.tools.requests.get", _boom)
    monkeypatch.setattr("app.mcp.tools.requests.post", _boom)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def in_memory_runs(monkeypatch):
    """Checkpoints and the run index live in-process and die with the test."""
    monkeypatch.setenv("AGENTDESK_RUNS_DB", "memory")
    persistence.reset_persistence()
    yield
    persistence.reset_persistence()


@pytest.fixture(autouse=True)
def fresh_mcp_session(monkeypatch):
    """The warm MCP session is process-wide; never let one outlive its test."""
    monkeypatch.setenv("AGENTDESK_MCP_PREWARM", "0")
    shared_mcp.reset_shared_session()
    yield
    shared_mcp.reset_shared_session()


@pytest.fixture(autouse=True)
def reset_compiled_graph():
    """A compiled graph binds its nodes by reference; never share one across tests."""
    graph_module.reset_graph()
    yield
    graph_module.reset_graph()


@pytest.fixture(autouse=True)
def reset_llm_client():
    """The Gemini client is cached; drop it between tests."""
    gemini_client.reset_client()
    yield
    gemini_client.reset_client()


@pytest.fixture
def real_mcp_session(monkeypatch):
    """Make the Researcher talk to the real MCP server without spawning a process."""
    monkeypatch.setattr("app.agents.researcher.mcp_session", in_memory_mcp_session)
    return in_memory_mcp_session


@pytest.fixture(autouse=True)
def _researcher_extras_off(monkeypatch):
    """Page fetching and query rewriting reach the network / the LLM.

    Off by default so existing tests stay hermetic; the tests that cover them
    switch them on and stub the edge they touch.
    """
    monkeypatch.setenv("AGENTDESK_FETCH_PAGES", "0")
    monkeypatch.setenv("AGENTDESK_QUERY_REWRITE", "0")
    monkeypatch.setenv("AGENTDESK_WIKIPEDIA_FALLBACK", "0")
