import chromadb
from chromadb.utils import embedding_functions
from models.schemas import EnrichedChunk
import config


def _make_ef():
    """
    Use OpenAI embeddings if key is set, otherwise fall back to
    chromadb's built-in sentence-transformers (all-MiniLM-L6-v2).
    """
    if config.ANTHROPIC_API_KEY and False:   # placeholder — swap to OPENAI_API_KEY if desired
        pass
    return embedding_functions.DefaultEmbeddingFunction()


class VectorStore:
    """
    Two collections:
      chunks_content — embedding of enriched_text  (semantic similarity)
      chunks_latent  — embedding of inferred_context (bridges vocabulary gap)
    """

    def __init__(self, persist_path: str = config.CHROMA_PERSIST_PATH):
        self.client = chromadb.PersistentClient(path=persist_path)
        ef = _make_ef()

        self.content_col = self.client.get_or_create_collection(
            name="chunks_content",
            embedding_function=ef,
            metadata={"hnsw:space": "cosine"},
        )
        self.latent_col = self.client.get_or_create_collection(
            name="chunks_latent",
            embedding_function=ef,
            metadata={"hnsw:space": "cosine"},
        )

    # ── writes ────────────────────────────────────────────────────────────

    def add_chunk(self, chunk: EnrichedChunk):
        meta = {
            "session_id": chunk.session_id,
            "t_commit":   chunk.t_commit.isoformat(),
            "entity_ids": ",".join(e.entity_id for e in chunk.entities),
            "original_text": chunk.original_text[:500],  # truncate for metadata limit
        }

        self.content_col.add(
            ids=[chunk.chunk_id],
            documents=[chunk.enriched_text],
            metadatas=[meta],
        )
        self.latent_col.add(
            ids=[chunk.chunk_id],
            documents=[chunk.inferred_context],
            metadatas=[meta],
        )

    # ── reads ─────────────────────────────────────────────────────────────

    def search_content(self, query: str, n: int = 10) -> list[dict]:
        return self._search(self.content_col, query, n)

    def search_latent(self, query: str, n: int = 10) -> list[dict]:
        return self._search(self.latent_col, query, n)

    def get_chunk_entities(self, chunk_id: str) -> list[str]:
        result = self.content_col.get(ids=[chunk_id])
        if not result["metadatas"]:
            return []
        raw = result["metadatas"][0].get("entity_ids", "")
        return [e for e in raw.split(",") if e]

    def get_all_chunk_ids_and_texts(self) -> list[tuple[str, str]]:
        """Used to rebuild BM25 index on startup."""
        result = self.content_col.get()
        if not result["ids"]:
            return []
        return [
            (cid, meta.get("original_text", doc))
            for cid, doc, meta in zip(
                result["ids"], result["documents"], result["metadatas"]
            )
        ]

    # ── internal ──────────────────────────────────────────────────────────

    def _search(self, col, query: str, n: int) -> list[dict]:
        count = col.count()
        if count == 0:
            return []
        n = min(n, count)
        results = col.query(query_texts=[query], n_results=n)
        out = []
        for i, doc_id in enumerate(results["ids"][0]):
            distance = results["distances"][0][i]
            out.append({
                "chunk_id": doc_id,
                "text":     results["documents"][0][i],
                "score":    1.0 - distance,   # cosine distance → similarity
                "metadata": results["metadatas"][0][i],
            })
        return out
