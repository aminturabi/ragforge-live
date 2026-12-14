"""Application service coordinating the RAG flow."""

import logging
import math
import os
import uuid

from core.contracts import (
    ChunkingStrategy,
    DocumentLoader,
    EmbeddingModel,
    LLMProvider,
    OutputFormatter,
    Reranker,
    Retriever,
    VectorStoreBackend,
)
from core.exceptions import DocumentLoadError

logger = logging.getLogger(__name__)

# Collection served by the "Ask about Amin" portfolio chatbot widget.
PORTFOLIO_COLLECTION = "col_3f83e42b_amin-portfolio-kbtxt"

# Bundled copy of the portfolio knowledge base, shipped in the repo so the
# chatbot keeps answering when the Supabase vector store is unreachable
# (e.g. the Supabase project is paused). Override with FALLBACK_KB_PATH.
_DEFAULT_FALLBACK_KB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "website-chatbot",
    "kb",
    "amin-portfolio-kb.txt",
)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


class RAGService:
    """Use-case service for indexing and querying documents."""

    def __init__(
        self,
        loader: DocumentLoader,
        chunker: ChunkingStrategy,
        embeddings: EmbeddingModel,
        vectorstore: VectorStoreBackend,
        retriever: Retriever,
        reranker: Reranker,
        llm: LLMProvider,
        formatter: OutputFormatter,
    ) -> None:
        self.loader = loader
        self.chunker = chunker
        self.embeddings = embeddings
        self.vectorstore = vectorstore
        self.retriever = retriever
        self.reranker = reranker
        self.llm = llm
        self.formatter = formatter
        self._fallback_index: tuple[list[str], list[list[float]]] | None = None

    @staticmethod
    def build_collection_name(filename: str, file_id: str) -> str:
        clean_base = "".join(ch for ch in filename if ch.isalnum() or ch in ["_", "-"])
        return f"col_{file_id[:8]}_{clean_base[:30]}"

    def index_document(self, file_path: str, original_filename: str) -> dict:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        text = self.loader.load(file_path)
        if not text.strip():
            raise DocumentLoadError("No extractable text found in this document.")

        chunks = self.chunker.chunk(text)
        if not chunks:
            raise DocumentLoadError("Document was too short or could not be chunked.")

        file_id = str(uuid.uuid4())
        collection_name = self.build_collection_name(original_filename, file_id)
        embeddings = self.embeddings.embed_many(chunks)
        ids = [f"{file_id}_chunk_{idx}" for idx in range(len(chunks))]
        self.vectorstore.add_documents(collection_name, chunks, embeddings, ids)

        logger.info("Indexed document %s into %s (%d chunks)", original_filename, collection_name, len(chunks))
        return {
            "filename": original_filename,
            "collection_name": collection_name,
            "chunks_count": len(chunks),
        }

    def _fallback_candidates(self, query: str, top_k: int) -> list[str]:
        """Retrieve from the bundled portfolio KB file (local embeddings).

        Used only when the primary vector store is unreachable. The KB is
        chunked and embedded once per service instance and cached.
        """
        kb_path = os.environ.get("FALLBACK_KB_PATH") or _DEFAULT_FALLBACK_KB
        if self._fallback_index is None:
            with open(kb_path, encoding="utf-8") as handle:
                text = handle.read()
            chunks = self.chunker.chunk(text)
            if not chunks:
                return []
            self._fallback_index = (chunks, self.embeddings.embed_many(chunks))
        chunks, embeddings = self._fallback_index
        query_embedding = self.embeddings.embed(query)
        ranked = sorted(
            range(len(chunks)),
            key=lambda idx: _cosine(query_embedding, embeddings[idx]),
            reverse=True,
        )
        return [chunks[idx] for idx in ranked[:top_k]]

    def query(
        self,
        collection_name: str,
        query: str,
        top_k: int = 4,
        api_key: str | None = None,
        history: list[dict] | None = None,
    ) -> dict:
        try:
            candidates = self.retriever.retrieve(collection_name=collection_name, query=query, top_k=top_k)
        except Exception:
            # Primary store unreachable (e.g. Supabase project paused, so
            # its host no longer resolves). Fall back to the bundled
            # portfolio KB instead of returning a 500 to the widget.
            logger.warning(
                "Primary retrieval failed for %s; trying bundled KB fallback",
                collection_name,
                exc_info=True,
            )
            if collection_name != PORTFOLIO_COLLECTION:
                raise
            try:
                candidates = self._fallback_candidates(query, top_k)
            except Exception:
                logger.exception("Bundled KB fallback also failed for %s", collection_name)
                raise
        if not candidates:
            return self.formatter.format(
                "I couldn't retrieve any relevant information from the document to answer your question.", []
            )

        reranked = self.reranker.rerank(query=query, candidates=candidates, top_k=top_k)
        try:
            answer = self.llm.generate(
                question=query, context_chunks=reranked, api_key=api_key, history=history
            )
        except TypeError:
            answer = self.llm.generate(question=query, context_chunks=reranked, api_key=api_key)
        return self.formatter.format(answer, reranked)

    def list_collections(self) -> list[str]:
        return self.vectorstore.list_collections()

    def clear_collection(self, collection_name: str) -> bool:
        return self.vectorstore.delete_collection(collection_name)
