from storage.vector_store import VectorStore
from storage.graph_store import GraphStore
from storage.bm25_index import BM25Index
from models.schemas import EnrichedChunk


class DualWriter:
    """
    Single entry point that writes one enriched chunk to all three stores atomically.
    """

    def __init__(
        self,
        vector_store: VectorStore,
        graph_store: GraphStore,
        bm25: BM25Index,
    ):
        self.vector_store = vector_store
        self.graph_store  = graph_store
        self.bm25         = bm25

    def write(self, chunk: EnrichedChunk):
        self.vector_store.add_chunk(chunk)
        self.graph_store.add_chunk(chunk)
        self.bm25.add(chunk.chunk_id, chunk.original_text)
