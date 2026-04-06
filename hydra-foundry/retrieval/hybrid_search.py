from collections import defaultdict
from datetime import datetime
from typing import Optional
from storage.vector_store import VectorStore
from storage.bm25_index import BM25Index
import config


def hybrid_search(
    queries: list[str],
    vector_store: VectorStore,
    bm25: BM25Index,
    n_per_query: int = config.N_PER_QUERY,
    min_cosine_similarity: float = config.MIN_COSINE_SIMILARITY,
    time_cutoff: Optional[datetime] = None,
    severity_boost: bool = False,
) -> list[dict]:
    """
    Run all expanded queries against:
      - chunks_content (dense, semantic)
      - chunks_latent  (dense, inferred meaning)
      - BM25           (sparse, exact tokens)

    Merge via Reciprocal Rank Fusion (RRF).

    Only chunks that pass the min_cosine_similarity threshold on at least
    one query variant are eligible — this filters out irrelevant queries
    that have no genuinely similar documents in the store.

    Returns a ranked list of {chunk_id, score, text, metadata}.
    """
    rrf_scores: dict[str, float] = defaultdict(float)
    chunk_text: dict[str, str]   = {}
    chunk_meta: dict[str, dict]  = {}
    # Track the highest raw cosine similarity seen per chunk across all queries
    max_raw_sim: dict[str, float] = defaultdict(float)

    for query in queries:
        content_hits = vector_store.search_content(query, n=n_per_query, time_cutoff=time_cutoff)
        latent_hits  = vector_store.search_latent(query,  n=n_per_query, time_cutoff=time_cutoff)
        bm25_hits    = bm25.search(query, n=n_per_query)

        for rank, hit in enumerate(content_hits):
            cid = hit["chunk_id"]
            max_raw_sim[cid] = max(max_raw_sim[cid], hit["score"])
            rrf_scores[cid] += config.W_CONTENT * (1.0 / (rank + 1))
            chunk_text[cid]  = hit["text"]
            chunk_meta[cid]  = hit.get("metadata", {})

        for rank, hit in enumerate(latent_hits):
            cid = hit["chunk_id"]
            max_raw_sim[cid] = max(max_raw_sim[cid], hit["score"])
            rrf_scores[cid] += config.W_LATENT * (1.0 / (rank + 1))
            if cid not in chunk_text:
                chunk_text[cid] = hit["text"]

        if bm25_hits:
            max_bm25 = max(h["score"] for h in bm25_hits) or 1.0
            for rank, hit in enumerate(bm25_hits):
                cid = hit["chunk_id"]
                rrf_scores[cid] += config.W_BM25 * (hit["score"] / max_bm25) * (1.0 / (rank + 1))

    # Apply severity boost: multiply RRF score by (1 + severity) so that
    # high-severity chunks surface first when the query asks for significance.
    if severity_boost:
        for cid in rrf_scores:
            severity = float(chunk_meta.get(cid, {}).get("severity", 0.5))
            rrf_scores[cid] *= (1.0 + severity)

    ranked = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)

    return [
        {
            "chunk_id": cid,
            "score":    score,
            "text":     chunk_text.get(cid, ""),
            "metadata": chunk_meta.get(cid, {}),
            "max_raw_similarity": max_raw_sim.get(cid, 0.0),
        }
        for cid, score in ranked[:20]
        # Only include chunks that are genuinely similar to the query.
        # This is the gate that prevents irrelevant queries from getting
        # any context at all.
        if max_raw_sim.get(cid, 0.0) >= min_cosine_similarity
    ]
