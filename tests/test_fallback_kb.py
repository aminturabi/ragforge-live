"""Tests for the bundled-KB fallback in RAGService.query.

When the primary vector store is unreachable (e.g. the Supabase project
is paused, so its host no longer resolves), queries for the portfolio
collection must still be answered from the KB file shipped in the repo
instead of failing with a 500. No network, Supabase, or LLM is needed:
every component is faked except the fallback path itself.
"""

import pytest

from core.service import PORTFOLIO_COLLECTION, RAGService

VOCAB = ["receipt", "project", "cgpa", "education", "mardan"]


class FakeEmbeddings:
    """Deterministic bag-of-words embeddings over a small vocab."""

    def embed(self, text):
        lowered = text.lower()
        return [float(lowered.count(word)) for word in VOCAB]

    def embed_many(self, texts):
        return [self.embed(text) for text in texts]


class FakeChunker:
    def chunk(self, text):
        return [part.strip() for part in text.split("\n\n") if part.strip()]


class FailingRetriever:
    def retrieve(self, collection_name, query, top_k=4):
        raise RuntimeError("Supabase request failed (unreachable): [Errno -2] Name or service not known")


class WorkingRetriever:
    def __init__(self):
        self.calls = []

    def retrieve(self, collection_name, query, top_k=4):
        self.calls.append((collection_name, query))
        return ["primary chunk about the query"]


class FakeReranker:
    def rerank(self, query, candidates, top_k):
        return candidates[:top_k]


class FakeLLM:
    def generate(self, question, context_chunks, model_name=None, api_key=None, history=None):
        return "ANSWER: " + " | ".join(context_chunks)


class FakeFormatter:
    def format(self, answer, context_chunks):
        return {"answer": answer, "context": context_chunks}


def _service(retriever):
    return RAGService(
        loader=None,
        chunker=FakeChunker(),
        embeddings=FakeEmbeddings(),
        vectorstore=None,
        retriever=retriever,
        reranker=FakeReranker(),
        llm=FakeLLM(),
        formatter=FakeFormatter(),
    )


def test_query_falls_back_to_bundled_kb_when_retriever_fails():
    service = _service(FailingRetriever())
    result = service.query(PORTFOLIO_COLLECTION, "What projects has Amin built?")
    assert "ReceiptLens" in result["answer"]


def test_fallback_answer_has_corrected_cgpa():
    service = _service(FailingRetriever())
    result = service.query(PORTFOLIO_COLLECTION, "What is Amin's CGPA?")
    assert "3.29" in result["answer"]
    assert "3.31" not in result["answer"]


def test_query_does_not_fall_back_for_other_collections():
    service = _service(FailingRetriever())
    with pytest.raises(RuntimeError):
        service.query("col_other_customer", "What projects has Amin built?")


def test_query_uses_primary_retriever_when_it_works():
    retriever = WorkingRetriever()
    service = _service(retriever)
    result = service.query(PORTFOLIO_COLLECTION, "What projects has Amin built?")
    assert "primary chunk" in result["answer"]
    assert len(retriever.calls) == 1
    # Fallback KB was never loaded.
    assert service._fallback_index is None
