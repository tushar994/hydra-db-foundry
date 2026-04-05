from rank_bm25 import BM25Okapi


class BM25Index:
    """
    In-memory BM25 over raw event text.
    Catches exact token matches (pipeline IDs, usernames, error codes)
    that dense embeddings miss.

    Limitation: rebuilt from scratch on server restart — the VectorStore's
    get_all_chunk_ids_and_texts() is used to repopulate at startup.
    """

    def __init__(self):
        self.corpus_ids:  list[str]       = []
        self.corpus_docs: list[list[str]] = []
        self._index: BM25Okapi | None     = None

    def add(self, chunk_id: str, text: str):
        tokens = self._tokenize(text)
        self.corpus_ids.append(chunk_id)
        self.corpus_docs.append(tokens)
        self._index = BM25Okapi(self.corpus_docs)

    def rebuild(self, items: list[tuple[str, str]]):
        """Bulk-load from (chunk_id, text) pairs. Used at startup."""
        self.corpus_ids  = []
        self.corpus_docs = []
        for chunk_id, text in items:
            self.corpus_ids.append(chunk_id)
            self.corpus_docs.append(self._tokenize(text))
        if self.corpus_docs:
            self._index = BM25Okapi(self.corpus_docs)

    def search(self, query: str, n: int = 10) -> list[dict]:
        if self._index is None or not self.corpus_ids:
            return []
        scores = self._index.get_scores(self._tokenize(query))
        ranked = sorted(
            zip(self.corpus_ids, scores),
            key=lambda x: x[1],
            reverse=True,
        )[:n]
        return [
            {"chunk_id": cid, "score": float(score)}
            for cid, score in ranked
            if score > 0
        ]

    def _tokenize(self, text: str) -> list[str]:
        return text.lower().split()
