# Architecture Notes: Our Implementation vs. the Paper

## Section 1 — Where We Diverge from the Paper and Why

### 1. Vector Store: Two Collections Instead of One Multi-Field Store

**Paper:** A single self-hosted vector store with a Multi-Field Hybrid Schema — every memory block has three named vector fields stored together in one document: `v_content`, `v_sparse`, and `v_latent`.

**Ours:** Two separate ChromaDB collections (`chunks_content`, `chunks_latent`) plus a completely separate in-memory `rank_bm25` index.

**Why:** ChromaDB does not support multiple embeddings per document. It is a one-embedding-per-document store. To get the three-field structure the paper describes, you need a store that supports named vectors natively — Qdrant does this well. We chose ChromaDB because it requires zero infrastructure (runs locally, no server) and is the fastest way to get something running. The tradeoff is that our three signals live in three separate systems and have to be merged externally via RRF, rather than being fused internally by the store.

The practical consequence is that our BM25 index is lost on restart (it lives in RAM), while the paper's `v_sparse` field is durable. We mitigate this by rebuilding BM25 from ChromaDB contents at startup, but it is still a weaker implementation.

---

### 2. Preference Mapping Became Relationship Extraction

**Paper:** The enrichment step has two distinct sub-operations:
- `T_res` — Entity Resolution: resolve pronouns and vague references to explicit entities
- `P_map` — Preference Mapping: extract persistent user constraints and preferences that will influence future behaviour (e.g., "user avoids SaaS", "user prefers open-source tooling")

**Ours:** One LLM call that does entity resolution plus relationship extraction. We have no preference mapping at all.

**Why:** The paper is built for conversational agent memory, where a user's preferences are a primary signal ("I hate React", "I prefer async APIs"). Our domain is operational monitoring — pipelines, datasets, schema changes. There are no user preferences to extract. The meaningful signal is instead the causal and structural relationships between entities: which pipeline reads from which dataset, which user modified which schema. So we adapted `P_map` into relationship extraction, which is a fundamentally different operation. It produces graph edges rather than preference nodes.

This is the most significant domain adaptation in the entire implementation and it works well. The relationship types we use (`DEPENDS_ON`, `SCHEMA_CHANGED_BY`, `FAILED_BECAUSE_OF`) are a direct translation of the paper's typed edge concept into an operational monitoring vocabulary.

---

### 3. Bio-Mimetic Memory Consolidation — Skipped Entirely

**Paper:** Section 2.4 describes a memory decay engine inspired by the Ebbinghaus Forgetting Curve. Each memory node gets a Retention Score `R(m, t)` that decays exponentially with time and is boosted by retrieval frequency. Memories below a threshold move to lower-priority storage tiers and are eventually evicted.

**Ours:** Every chunk is stored forever with no eviction.

**Why:** For a monitoring system, eviction is dangerous. A deployment from three months ago may be the root cause of today's incident. Losing it would silently break root cause analysis in ways that are hard to detect. The paper's forgetting curve is valuable for conversational memory where old preferences become stale, but for an audit-style system it would be a liability. In a production system you would instead archive to cold storage (S3, Parquet) rather than evict — preserving data while keeping the hot-path stores lean.

---

### 4. Triple-Tier Reranking — Simplified to RRF

**Paper:** The final context assembly uses cross-encoders to rerank all three candidate streams independently before fusing them. A cross-encoder takes a `(query, candidate)` pair and produces a relevance score that is much more accurate than cosine similarity because it can attend to both the query and the document simultaneously.

**Ours:** Reciprocal Rank Fusion (RRF) — a rank-based merging formula with no learned reranking model.

**Why:** Cross-encoders require loading a second model at inference time (e.g., `cross-encoder/ms-marco-MiniLM-L-6-v2`), which adds ~200ms per query and non-trivial memory. RRF is fast, requires no additional model, and performs surprisingly well in practice. For an MVP with 5–1000 documents, the difference is minor. At production scale with 100k+ documents where ranking quality matters much more, the cross-encoder becomes worth it.

---

### 5. `t_valid` Is Stored But Never Used

**Paper:** The temporal validity field `t_valid` is a first-class query primitive. The core data structure `ΔState(u, v) = SortByTime(E(u,v)) | t ≤ t_now` lets you ask "what was the state of this relationship at time T?" by filtering edges. This is what enables queries like "where did Alice live in 2022?" or "what was the schema before this incident?"

**Ours:** We extract `t_valid` from the LLM enrichment and store it in SQLite, but our BFS traversal in `graph_store.get_neighbors()` returns all edges regardless of timestamp and never filters by `t_valid`. There is no `as_of` parameter anywhere in our retrieval pipeline.

**Why:** Time was the constraint. Properly implementing temporal filtering requires passing an `as_of` timestamp through the entire retrieval pipeline — the query expander, the graph search, and the answer generator prompt. It is a non-trivial change. For the current demo scenario where everything happens in the same session, it doesn't affect correctness. But for a real production system with months of history, this is a critical gap — queries like "what was the pipeline doing last Tuesday?" would not work correctly.

---

### 6. Context Window Is Lookback-Only

**Paper:** The sliding window `W_i = [s_{i-h_prev}, ..., s_i, ..., s_{i+h_next}]` includes both a lookback horizon and a lookahead horizon. This means enrichment can resolve forward references — if event 5 names an entity that event 3 referred to vaguely, event 3 can be enriched using that future context.

**Ours:** `context_window = session_buffer[-3:]` — we look back at the 3 previous events only, no lookahead.

**Why:** Lookahead requires buffering: you receive event 3, hold it, receive events 4 and 5, then enrich event 3 with all of them. This means you cannot write event 3 to the store until you have seen events 4 and 5, introducing latency. For a real-time monitoring pipeline this tradeoff matters. Lookback-only is simpler, lower-latency, and sufficient for the demo where events are processed in order with full context available.

---

### 7. Duplicate Edges in the Graph

**Paper:** Each edge represents a state transition — a genuinely new fact about a relationship. The append-only model means you accumulate a versioned changelog of how a relationship evolved. Two edges on the same pair of nodes means the relationship changed state twice.

**Ours:** Each chunk independently extracts relationships. If three separate log events all establish that `pipeline:etl-feature-pipeline-v3 --READS_FROM--> dataset:raw-events-db`, we write three separate edges to the graph with the same semantic content. The graph accumulates mentions, not state transitions.

**Why:** Deduplicating correctly requires a retrieval step during ingestion — before inserting an edge, query the graph for existing edges between those two entities with the same relation type, determine if this is a new state or a restatement of existing state, and only insert if it is genuinely new. This is expensive (an LLM call or a semantic similarity check per relationship per chunk) and was cut for the MVP. The consequence is a noisier graph with redundant edges, which wastes context window space but does not cause incorrect answers.

---

## Section 2 — How Our Architecture Can Be Improved

### 1. Switch the Vector Store to Qdrant

This single change would let us implement the paper's architecture faithfully. Qdrant supports named vectors per document natively — you store `v_content`, `v_latent`, and a sparse vector for BM25 in one document, query all three simultaneously, and fuse within the store. It also persists everything to disk properly, runs locally without a server via `qdrant-client` in embedded mode, and scales to millions of vectors without infrastructure changes.

The BM25 index becoming in-memory is the most fragile part of our current setup. Qdrant's sparse vector support fixes this permanently.

---

### 2. Implement `t_valid` Temporal Filtering

This is the highest-value missing feature. Adding an `as_of: datetime` parameter to `graph_store.get_neighbors()` — which filters to only return edges where `t_valid` covers that timestamp — would unlock temporal queries that are currently impossible. Combined with passing the current timestamp through the retrieval pipeline, this enables:

- "What was the schema of raw-events-db last Tuesday?"
- "Was this pipeline failing before alice's deployment?"
- "What changed in the 30 minutes before this incident?"

The paper's core claim about temporal reasoning superiority rests entirely on this capability. Without it, we are storing temporal metadata but not using it.

---

### 3. Entity Canonicalization During Ingestion

The LLM is not deterministic about entity IDs. Across 5 events it produced `pipeline:etl-feature-pipeline-v3` consistently, but with more varied input it would produce `pipeline:etl_feature_v3`, `pipeline:etl-feature`, and `pipeline:etlfeaturepipelinev3` for the same entity. Each of these becomes a separate disconnected node in the graph.

The fix: before inserting a new entity, embed its display name and run a similarity search against existing entity display names. If a match above a threshold (e.g., 0.85) is found, reuse the existing entity ID rather than creating a new one. This is essentially entity linking — connecting newly extracted mentions to canonical entities. Without it, the graph fragments over time and multi-hop traversal misses connections.

---

### 4. Add Cross-Encoder Reranking on Graph Paths

Our BFS returns every path within depth 2 regardless of relevance to the query. For the dashboard query we got 11 paths, some directly relevant (`pipeline --FAILED_BECAUSE_OF--> dataset`) and some less so (`schema --PRODUCED_BY--> ticket`). They all get passed to the LLM equally.

A cross-encoder takes each `(query, path_text)` pair and scores it — this would let us rank paths by actual relevance to the question and cut the bottom half before assembling the context window. The model is small (`cross-encoder/ms-marco-MiniLM-L-6-v2` is 67MB), runs on CPU, and would meaningfully reduce context noise in the final prompt.

---

### 5. Deduplicate Graph Edges at Write Time

Before inserting a relationship extracted from a new chunk, check if an identical or near-identical edge already exists between those two entities with the same relation type. If the edge represents the same state (not a new state transition), skip the insert. This keeps the graph clean and prevents the context window from being filled with 5 near-identical paths all saying "pipeline reads from dataset."

The simplest implementation: before inserting, query SQLite for `WHERE from_entity_id = ? AND to_entity_id = ? AND relation = ?`, check if the context is semantically equivalent to an existing edge, and skip if so. The expensive version uses an LLM to judge equivalence. The cheap version uses exact string match on a normalized context field.

---

### 6. Make the Enrichment Step More Robust

Currently one LLM call does four things: entity resolution, relationship extraction, enriched text, and inferred context. When it fails (bad JSON, hallucinated IDs, missed relationships), all four fail together. The fallback is to store the raw text with no graph data, silently losing all structural information.

Splitting into two calls — one for enriched text + entity resolution, one for relationship extraction — makes each step independently retryable and easier to debug. It also lets you run relationship extraction asynchronously without blocking the write path.

---

### 7. Async Ingestion Queue

Every ingested event blocks the `/ingest` endpoint for ~1s waiting for the Haiku enrichment call. For a real monitoring system receiving thousands of events per minute, this is a hard bottleneck. The fix is a queue (Redis + Celery, or even a simple `asyncio.Queue`): the endpoint accepts events immediately and returns, a background worker processes them through the enrichment pipeline and writes to the stores. The tradeoff is that freshly ingested events are not immediately queryable — there is a processing lag.

---

### 8. Calibrate the Similarity Threshold with Real Data

The `MIN_COSINE_SIMILARITY = 0.20` threshold was chosen by inspection of one run. It needs to be validated against a representative set of queries — both relevant and irrelevant — to find the value that correctly admits relevant chunks and rejects irrelevant ones without either over-filtering or under-filtering. The right approach is to build a small labelled evaluation set (50 query-document pairs with binary relevance labels) and tune the threshold against it.

---

## Summary Table

| Aspect | Paper | Our Implementation | Gap Severity |
|---|---|---|---|
| Vector store structure | Single store, 3 named vectors per doc | 2 ChromaDB collections + in-memory BM25 | Medium — BM25 not durable |
| Preference mapping | Extract user preferences | Extract operational relationships | Low — intentional domain adaptation |
| Memory decay | Retention score with time-frequency decay | No eviction | Low — inappropriate for monitoring anyway |
| Reranking | Cross-encoder on all three streams | RRF only | Medium — affects quality at scale |
| Temporal filtering | `t_valid` used for ΔState queries | Stored but unused | High — core paper capability missing |
| Context window | Lookback + lookahead | Lookback only | Low — acceptable for ordered streams |
| Edge deduplication | State transitions only | All mentions | Medium — graph gets noisy over time |
| Entity canonicalization | Implied stable IDs | Lowercasing only | High — graph fragments over time |
