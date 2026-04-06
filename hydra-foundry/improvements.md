# How to Make This Implementation Better

Ordered roughly by impact — the things at the top would most meaningfully
improve the system, the things at the bottom are polish.

---

## 1. Switch the Vector Store to Qdrant

**Current problem:**
ChromaDB does not support multiple embeddings per document. We work around
this with two separate collections (`chunks_content`, `chunks_latent`) plus a
completely separate in-memory BM25 index. These three stores have to be kept
in sync manually — if the server restarts, BM25 is empty until rebuilt. If a
write to ChromaDB succeeds but the SQLite write fails, the stores are
inconsistent.

**The fix:**
Qdrant supports named vectors per document natively. One document, three
named vector fields, all written atomically:

```python
client.upsert(
    collection_name="chunks",
    points=[
        PointStruct(
            id=chunk_id,
            payload={"original_text": ..., "entity_ids": ..., "t_commit": ...},
            vector={
                "content": content_embedding,   # 384-dim dense
                "latent":  latent_embedding,     # 384-dim dense
                "sparse":  sparse_vector,        # BM25-style sparse vector
            }
        )
    ]
)
```

At query time you search all three vectors simultaneously and fuse inside the
store. The BM25 index durability problem disappears entirely — everything
lives in one place on disk.

Qdrant runs locally with no server via `qdrant-client` in embedded mode,
so the infrastructure footprint does not change.

---

## 2. Actually Use `t_valid` for Temporal Queries

**Current problem:**
We extract `t_valid` from the LLM enrichment and store it in SQLite on every
edge, but we never use it. `graph_store.get_neighbors()` returns all edges
regardless of timestamp. Queries like "what was the schema before the
incident?" or "was the pipeline failing before alice's deploy?" are impossible
to answer correctly.

**The fix:**
Add an `as_of` parameter to `get_neighbors()` that filters edges:

```python
def get_neighbors(self, entity_id: str, max_depth: int = 2,
                  as_of: datetime | None = None) -> list[dict]:
    ...
    # when traversing edges, only include those where:
    # t_commit <= as_of  (we knew about this fact by that time)
```

Then pass the question's implied timestamp through the retrieval pipeline.
The query expander already extracts temporal references ("last Tuesday",
"before the incident") — those timestamps should flow into the graph search
rather than being discarded.

This is the single highest-value missing feature. The paper's core claim
about temporal reasoning rests entirely on this capability.

---

## 3. Fix Entity Canonicalization

**Current problem:**
The enrichment LLM is not deterministic about entity IDs. Given slightly
different context windows, it might produce `pipeline:etl-feature-v3`,
`pipeline:etl-feature-pipeline-v3`, and `pipeline:etlfeaturev3` for the same
entity. Each becomes a disconnected node in the graph. Multi-hop traversal
then misses connections because the nodes are not linked.

We currently only lowercase and strip whitespace — no actual disambiguation.

**The fix:**
Before inserting a new entity, check if it already exists:

```
1. Embed the new entity's display_name.
2. Search existing entity display_names for cosine similarity > 0.85.
3. If a match is found, reuse the existing entity_id instead of creating a new one.
4. Only create a new node if no match is found.
```

This is entity linking — connecting newly extracted mentions to canonical
graph nodes. It requires embedding entity names at ingest time (cheap, they
are short strings) and a similarity lookup against the entities table
(fast, there are rarely more than a few thousand entities).

Without this fix, the graph will fragment silently as more data is ingested.
The symptoms are hard to diagnose: queries that should traverse a causal
chain return incomplete results because the chain is broken by a duplicate
node with a slightly different ID.

---

## 4. Deduplicate Graph Edges

**Current problem:**
We ingest 5 events and all 5 mention `etl-feature-pipeline-v3` reading from
`raw-events-db`. Each event independently extracts that relationship and
writes a new edge. The graph ends up with 5 identical
`pipeline --READS_FROM--> dataset` edges.

During BFS these all get returned, filling the LLM's context window with
5 near-identical paths that say the same thing.

**The fix:**
Before inserting a relationship, check if a semantically equivalent edge
already exists between those two entities with the same relation type:

```python
existing = cur.execute(
    "SELECT context FROM edges WHERE from_entity_id=? AND to_entity_id=? AND relation=?",
    (from_id, to_id, relation)
).fetchall()

if any(is_same_state(existing_context, new_context) for existing_context in existing):
    skip  # restatement of existing fact, not a new state transition
else:
    insert  # genuinely new state, append it
```

`is_same_state` can be as simple as normalized string similarity for the MVP,
or an LLM call for production.

The distinction the paper makes is important here: two edges between the same
nodes represent a state *transition* (the relationship changed), not two
observations of the same fact. We should be storing transitions, not
mentions.

---

## 5. Add a Cross-Encoder Reranking Step

**Current problem:**
After hybrid search returns 20 candidates and graph search returns 20 paths,
we take the top 8 chunks and top 15 paths by RRF score and pass them all to
the LLM. RRF only knows about rank position, not actual relevance — a chunk
that ranked #1 in two sources gets a high score regardless of whether it
actually answers the question.

**The fix:**
After RRF produces the top 20 candidates, run a cross-encoder on each
`(query, chunk_text)` pair to produce a true relevance score:

```python
from sentence_transformers import CrossEncoder

reranker = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2")

pairs = [(question, chunk["text"]) for chunk in top_20_candidates]
scores = reranker.predict(pairs)   # one relevance score per pair

reranked = sorted(zip(scores, top_20_candidates), reverse=True)
final_chunks = [c for _, c in reranked[:8]]
```

The cross-encoder model is 67MB, runs on CPU, and adds ~100–200ms per query
for 20 candidates. This is the same reranking step the paper applies before
the final fusion. The quality improvement is meaningful because the
cross-encoder can read the query and document together — it catches cases
where a chunk is semantically adjacent to the query but does not actually
answer it.

---

## 6. The Similarity Threshold Needs Calibration

**Current problem:**
`MIN_COSINE_SIMILARITY = 0.20` was chosen by looking at one run. It is not
validated. We do not know if it correctly admits all relevant chunks or if
it rejects some that should be included. We only know it correctly rejected
the cookies query in one test.

**The fix:**
Build a small evaluation set: 30–50 `(query, expected_chunks)` pairs where
you manually label which chunks are relevant to which queries. Then sweep the
threshold from 0.10 to 0.40 in steps of 0.05 and measure:

- **Recall:** what fraction of relevant chunks pass the threshold?
- **Precision:** what fraction of chunks that pass the threshold are relevant?

Pick the threshold that gives the best F1. Re-run this whenever the embedding
model changes or the data distribution shifts significantly.

Right now the threshold is a guess. For a production system it needs to be a
measured decision.

---

## 7. Fix BM25's Inability to Pass the Threshold Gate

**Current problem:**
`max_raw_sim` — the value checked against `MIN_COSINE_SIMILARITY` — is only
updated by ChromaDB cosine hits. BM25 hits never update it. This means a
chunk that BM25 would rank #1 (e.g., a query of just `"ENG-2091"`) can be
gated out if its cosine similarity to that opaque token is below 0.20.

This partially defeats the purpose of BM25, which is precisely for queries
where semantic similarity fails (opaque IDs, ticket numbers, error codes).

**The fix:**
BM25 hits above a score threshold should also be allowed through the gate:

```python
# In hybrid_search, track BM25 candidates separately
bm25_qualified: set[str] = set()
if bm25_hits:
    max_bm25 = max(h["score"] for h in bm25_hits) or 1.0
    for hit in bm25_hits:
        if (hit["score"] / max_bm25) >= BM25_QUALIFY_THRESHOLD:  # e.g. 0.5
            bm25_qualified.add(hit["chunk_id"])

# Then in the filter:
if max_raw_sim.get(cid, 0.0) >= min_cosine_similarity or cid in bm25_qualified:
    include
```

A chunk qualifies if it passes the cosine threshold OR BM25 ranked it highly.
Either signal alone is sufficient evidence of relevance.

---

## 8. Make the Enrichment Prompt More Robust

**Current problem:**
One LLM call does four things simultaneously: entity resolution, relationship
extraction, enriched text rewrite, and inferred context. When it fails
(invalid JSON, hallucinated entity IDs, missed relationship), all four fail
together. The fallback silently stores the raw text with no graph data — the
chunk gets into ChromaDB but contributes nothing to the graph.

This failure is invisible. The demo ran successfully but we do not know how
many edges were silently lost.

**The fix:**
Split into two sequential calls:

```
Call 1 (fast, cheap):
  Input:  raw text + context window
  Output: enriched_text + inferred_context
  Failure mode: store raw text, continue

Call 2 (can fail independently):
  Input:  enriched_text (already clean, resolved)
  Output: entities + relationships
  Failure mode: store chunk with no graph data, log warning, continue
```

This makes each step independently retryable. It also makes debugging easier
— you can see exactly which call failed and why without the other step being
affected.

---

## 9. Move to Async Ingestion

**Current problem:**
Every call to `/ingest` blocks until the Haiku enrichment call returns
(~800ms). For 5 events that is 4 seconds of blocking. For a real monitoring
system receiving 500 events/minute, the ingestion endpoint would be saturated
before any events are processed.

**The fix:**
Accept events immediately and return a job ID. Process enrichment in the
background:

```
POST /ingest  →  returns {"job_id": "abc", "status": "queued"}
                 events go into a queue (Redis, asyncio.Queue, etc.)

background worker:
  dequeue event
  enrich (LLM call)
  dual-write to stores

GET /ingest/status/abc  →  {"processed": 5, "pending": 0}
```

The tradeoff: freshly ingested events are not immediately queryable. There
is a processing lag equal to the queue depth × enrichment latency. For
monitoring this is usually acceptable — you care more about throughput than
about sub-second freshness on individual events.

---

## 10. Add Lookahead to the Context Window

**Current problem:**
`context_window = session_buffer[-3:]` — we only look back. If event 3 says
"it failed again" and event 5 clarifies "the pipeline etl-feature-pipeline-v3
failed again", event 3 gets enriched without knowing what "it" refers to.
The paper's sliding window is bidirectional for exactly this reason.

**The fix:**
Buffer a small number of future events before enriching the current one:

```python
# Instead of enriching immediately, buffer events
# Enrich event[i] using events[i-3 : i+2] as context

buffer = []
for event in stream:
    buffer.append(event)
    if len(buffer) >= 5:
        to_enrich = buffer[-5]                 # enrich the oldest buffered event
        context   = buffer[-5+1 : -5+5]       # 4 surrounding events
        chunk     = enrich_segment(to_enrich, context)
        writer.write(chunk)
```

The cost is a fixed latency of (lookahead_size × inter-event time). For a
stream where events arrive every few seconds, 2-event lookahead adds ~10s
of lag. Usually worth it for significantly better entity resolution.

---

## Summary Table

| Improvement | Impact | Effort | Priority |
|---|---|---|---|
| Switch to Qdrant | High — fixes durability, unifies stores | Medium | 1 |
| Use `t_valid` for temporal queries | High — core missing capability | Medium | 2 |
| Entity canonicalization | High — graph fragments without this | Medium | 3 |
| Edge deduplication | Medium — graph gets noisy without this | Low | 4 |
| Cross-encoder reranking | Medium — better retrieval quality at scale | Low | 5 |
| Calibrate similarity threshold | Medium — currently a guess | Low | 6 |
| BM25 gate fix | Low — only affects opaque ID queries | Low | 7 |
| Split enrichment into two calls | Low — robustness improvement | Low | 8 |
| Async ingestion | Low for MVP, High for production | High | 9 |
| Lookahead context window | Low — marginal improvement | Medium | 10 |
