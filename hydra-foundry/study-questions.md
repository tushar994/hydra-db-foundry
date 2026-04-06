# Architecture Study Questions

Answer these in your own words. The goal is to find gaps in your understanding,
not to reproduce exact definitions. Write as if explaining to a smart engineer
who hasn't read the paper.

---

## Ingestion Pipeline

1. Walk through exactly what happens from the moment a raw log event arrives
   to the moment it is fully stored. What are all the steps, in order?

- first we create the context window, which is the three logs before this log and the current log.
- then we enrich the text. we ask an LLM to create enriched text that has the specific entities being talked about, and so on. It also generates text that tells us the same log in business language and in language that tells exactly what this log does.
- we also ask the LLM to extract the entities and the relationships that this log updates. 
- we store the entities and the updated relationships in our sql db. we store the two enriched logs in our vector db. we also store the log itself in bm25 index.

> **Mostly correct.** Two small corrections:
>
> 1. The context window is the 3 events *before* the current event — the current event is passed separately as the thing to enrich. It is not part of its own context window.
>
> 2. The LLM produces five things from one call, not just enriched text and entities: `enriched_text`, `inferred_context`, `entities`, `relationships`, and `severity` (0.0–1.0). The severity score gets stored in ChromaDB metadata so temporal queries can boost high-severity chunks.
>
> Full order: (1) build sliding window from session buffer, (2) call enrichment LLM → get back enriched_text + inferred_context + entities + relationships + severity, (3) write chunk to ChromaDB (two collections), (4) write entities + edges to SQLite + NetworkX, (5) add original_text to BM25 index. Steps 3–5 happen inside `DualWriter.write()`.

2. What is the sliding window and why does it exist? What problem does it solve
   that you couldn't solve by just processing each event on its own?

- It allows the llm that is generating the enriched text to have enough context to resolve the entities needed. I feel like the context window doesnt entirely solve the problem tho. what if there was a log that referenced this entity a long time and none of the recent logs actually help there? Then how will the LLM resolve this?

> **Correct, and good instinct on the limitation.** The window is 3 prior events. Without it, a log that says "Pipeline failed again (retry #1)" gives the LLM nothing to work with — it can't tell which pipeline or what the original failure was. The prior events let it resolve "again" and "retry #1" back to `etl-feature-pipeline-v3`.
>
> Your limitation is real: if an event references something from hours ago, the 3-event window won't help. This is exactly why the knowledge graph exists as a complement — entities that appeared long ago are already stored as nodes, so graph traversal can still find them at query time even if they didn't make it into the enrichment context. The window is a best-effort heuristic, not a guarantee.

3. What are the two things the enrichment LLM produces, and what is the
   difference between them?

- it produces a log output that is enriched with all the entities and more specific language. It also spits out text that explains what the log means in business terms. 

> **Partially correct — missing the key distinction.** The question is specifically about `enriched_text` vs `inferred_context`, and the difference is *what kind of language each uses*:
>
> - `enriched_text` — a factual restatement with all vague references resolved. It answers "what literally happened?" Example: "Pipeline etl-feature-pipeline-v3 failed with ClassCastException on column event_type after alice changed raw-events-db schema from varchar to integer (ticket ENG-2091)." This is embedded in `chunks_content` and is good for technical queries using system vocabulary.
>
> - `inferred_context` — one sentence about the *implication*. It answers "what should an operator worry about?" Example: "This schema change will break any downstream pipeline that reads event_type as a string." This is embedded in `chunks_latent` and catches causal/business-language queries like "why is the dashboard stale?" even when the raw text never uses those words.
>
> The distinction matters because the two embeddings catch different kinds of queries. If you only stored one, you'd miss either the technical or the causal angle.

4. Why do we store `original_text` in BM25 rather than `enriched_text`?
- because we want to index on the original text in the BM25. we want to BM25 to give us exact word matches from the logs.

> **Correct.** The deeper reason: operators often search using the exact tokens from the raw logs — error codes like `ClassCastException`, column names like `event_type`, ticket IDs like `ENG-2091`. The enriched text has already paraphrased and resolved those references, so it may not contain the exact token anymore. BM25 on original_text lets a query like "ClassCastException event_type" find the right chunk even if the embedding model doesn't understand what a ClassCastException is.

5. What does entity resolution actually do? Give a concrete example from our
   demo scenario.

- for a log that references some entities, entity resolution tells us exactly what those entities are.

> **Too vague — you're missing the key part.** Entity resolution isn't just identifying entities; it's resolving *ambiguous references* (pronouns, shorthand, implicit names) to explicit canonical IDs. The raw log might say "it failed again" or "the pipeline" or "the service" — the enrichment LLM uses the context window to figure out that "it" = `etl-feature-pipeline-v3` and rewrites the enriched_text with the full name.
>
> Concrete example from our demo: event e4 says "Pipeline etl-feature-pipeline-v3 FAILED again (retry #1). Same ClassCastException on column event_type from raw-events-db." Without the prior context window (e3), you'd have no idea what "again" refers to or whether this is the same pipeline. The sliding window gives the LLM e3 — "etl-feature-pipeline-v3 FAILED at 14:15" — so it can resolve "again" and write an enriched_text that stands alone without ambiguity.
>
> The other side of entity resolution is normalization: the LLM assigns stable `type:name` IDs (e.g. `pipeline:etl-feature-pipeline-v3`, `user:alice`) so the graph can link events across sessions even when the raw text uses slightly different phrasing each time.

6. What is the "dual write" and why does atomicity matter here? What goes wrong
   if one write succeeds and the other fails?

- no clue.

> **Dual write** = every enriched chunk is written to three stores in one operation inside `DualWriter.write()`: ChromaDB (two collections), SQLite + NetworkX (graph), and BM25. They all need to reflect the same chunk.
>
> Atomicity matters because the three stores are queried together at retrieval time — vector results feed into graph search (Pass 2 uses chunk entity IDs to expand the graph). If they get out of sync:
>
> - **ChromaDB succeeds, SQLite fails**: The chunk is searchable by vector but its entities and edges are missing from the graph. Graph-augmented search can't expand context for that chunk. The system silently returns incomplete answers.
>
> - **SQLite succeeds, ChromaDB fails**: The entities and edges exist in the graph but the chunk is invisible to vector search. Graph Pass 1 might find those entities, but there's no vector result to ground them. You'll get orphan graph paths with no supporting text.
>
> - **Either fails, BM25 is out of sync**: BM25 is rebuilt in-memory from ChromaDB on startup, so if ChromaDB is consistent, BM25 will eventually be consistent after a restart. But mid-session, BM25 and ChromaDB can diverge.
>
> Our implementation doesn't have true atomicity (no distributed transaction across SQLite and ChromaDB) — it's best-effort sequential. This is one of the known gaps vs. production quality.

7. Why does the graph store use append-only inserts? What would go wrong if we
   just updated existing edges instead?

- because we don't want to lose previous context. 

> **Correct in spirit, but worth making concrete.** The whole point of the temporal knowledge graph is to answer questions like "what changed before this incident?" — which requires knowing the *history* of a relationship, not just its current state.
>
> Example: at T-45min, alice's deploy creates an edge `user:alice --DEPLOYED_BY--> service:user-db`. At T-10min, bob opens a hotfix PR creating `user:bob --MODIFIED_BY--> pipeline:etl-feature-pipeline-v3`. If you updated existing edges instead of appending, you'd overwrite alice's edge and lose the fact that she was the one who triggered the cascade.
>
> When you query "what changed before the incident?", the system does a temporal BFS on the graph filtered by `t_commit >= cutoff`. Append-only means every version of every relationship is queryable. Mutable edges would make the graph a snapshot of *now* instead of a timeline of *what happened when*.

---

## Vector Store

8. We store two embeddings per chunk. What are they, what text does each one
   embed, and what kind of query does each one catch?

- One is just an enriched log, the other is a condensed statement that captures what actually happened in business terms.

> **Correct but incomplete — name them and say what queries they catch:**
>
> - `chunks_content` embeds `enriched_text` — the entity-resolved factual restatement. Catches **technical queries** using system vocabulary: "ClassCastException event_type", "etl-feature-pipeline-v3 failed", "alice deploy user-db".
>
> - `chunks_latent` embeds `inferred_context` — the one-sentence implication. Catches **causal and business-language queries**: "why is the dashboard stale?", "what caused the data outage?", "what downstream impact did the schema change have?". These phrases would score low against the technical enriched_text but high against the implication sentence because both use the same conceptual vocabulary.

9. What is an embedding? What are the actual numbers and what does it mean for
   two embeddings to be "close"?
- the numbers represent a vector in high dimensional space, and two vectors that are close in this space are semtically similar,

> **Correct.** A few more details to solidify the mental model:
>
> The numbers are floats, typically 384–1536 of them depending on the model (our default `all-MiniLM-L6-v2` produces 384). Each number is a coordinate in that high-dimensional space. The model was trained so that text with similar meaning ends up at similar coordinates.
>
> "Close" is measured by **cosine similarity** — the cosine of the angle between the two vectors, not the Euclidean distance. This matters because it makes the similarity independent of how long the text was (longer text tends to produce larger magnitude vectors). Two vectors pointing in exactly the same direction → similarity = 1.0 (identical meaning). Perpendicular → 0.0 (unrelated). Opposite direction → -1.0 (rare in practice; would mean semantic opposites).

10. Why does ChromaDB require two separate collections in our implementation
    when ideally it should be one store? What is the consequence of this split?

- not sure.

> ChromaDB's data model is: one document = one embedding. There is no way to attach two different vectors to a single document. Since we want to embed both `enriched_text` and `inferred_context` for each chunk (because they catch different kinds of queries), we have to store the chunk twice — once in `chunks_content` with the enriched_text embedding, once in `chunks_latent` with the inferred_context embedding.
>
> **Consequences of the split:**
> 1. At search time, `hybrid_search` has to query both collections separately and merge the results via RRF. This doubles the number of ChromaDB calls per query.
> 2. The same chunk_id appears in both collections, so deduplication logic is needed during fusion — if the same chunk ranks highly in both, its RRF contributions add up correctly because we key everything by `chunk_id`.
> 3. Storage doubles for metadata and document text (not just vectors).
>
> Ideally ChromaDB would support multi-vector documents (like some newer vector databases do), and you'd store one document with two named embeddings. We split it as a workaround.

11. What is cosine similarity and how does ChromaDB use it at query time?
    What does a score of 1.0 mean? What does 0.0 mean?

- cosine similarity is a measure of the distance between two vectors in our embedding space. CromaDB uses it to pull the relevant vectors that are similar to our query. not sure. 

> **Small correction: it's not "distance", it's angle.** Cosine similarity = cos(θ) where θ is the angle between the two vectors. Distance (Euclidean) would be affected by vector magnitude. Cosine similarity is not — it only cares about direction.
>
> - **1.0** = angle of 0° = vectors point in exactly the same direction = semantically identical text.
> - **0.0** = angle of 90° = vectors are perpendicular = completely unrelated (the query and the document share no semantic space).
> - **−1.0** = angle of 180° = opposite directions = almost never happens with real text embeddings.
>
> How ChromaDB uses it: when you call `col.query(query_texts=["..."], n_results=10)`, ChromaDB embeds your query string using the same embedding function, then computes cosine similarity between the query vector and every stored vector, and returns the top-n by similarity. Because we set `metadata={"hnsw:space": "cosine"}` on each collection, it uses HNSW (Hierarchical Navigable Small World) — an approximate nearest-neighbor index that does this efficiently without scanning all vectors.
>
> ChromaDB returns `distances` not similarities — so in `_search()` we convert: `score = 1.0 - distance`.

12. Why does the vocabulary mismatch problem exist? Give a concrete example
    where a semantically relevant chunk would score low on cosine similarity
    against a query.

- not sure.

> Vocabulary mismatch happens because embeddings are learned from text co-occurrence patterns. Two phrases can mean the same thing operationally but live in very different regions of embedding space if they use different vocabulary.
>
> **Concrete example from our demo:**
>
> Chunk (enriched_text): *"Pipeline etl-feature-pipeline-v3 failed with ClassCastException: cannot cast java.lang.Integer to java.lang.String on column event_type after raw-events-db schema changed from varchar(255) to integer."*
>
> Query: *"Why is the customer dashboard showing old data?"*
>
> The query contains words like "dashboard", "showing", "old data". The chunk contains words like "ClassCastException", "cast", "Integer", "varchar". These word groups don't co-occur much in training data, so their embeddings point in very different directions → low cosine similarity → the chunk doesn't surface.
>
> This is exactly why `chunks_latent` exists. The `inferred_context` for that same chunk might be: *"This schema migration will cause all downstream pipelines reading event_type as a string to fail, eventually leaving customer-facing dashboards with stale data."* That sentence contains "dashboards" and "stale data" and would score much higher against the same query.
>
> The two-collection design is the direct answer to this problem.

---

## BM25

13. What is BM25 and what problem does it solve that dense embeddings cannot?

- BM25 allows you to serach for specific words that come in the logs, which are not in the inferred context or the enriched text. Since operators generally serach by these specific words, it helps find these words. Question, say we find a match from a query, what themn? do we find the relevant entities and vector embeddings for that query that was matched in bm25?

> **Partially correct, but the framing is off.** BM25 isn't about words that "aren't in the enriched text" — enriched text has plenty of words. The core problem BM25 solves is **exact token matching for strings that have no semantic meaning to an embedding model**.
>
> Error codes (`ClassCastException`), column names (`event_type`), ticket IDs (`ENG-2091`), version strings (`v2.4.1`) — an embedding model has no idea what these strings *mean*, so it can't place them anywhere useful in vector space. But BM25 doesn't need to understand them; it just looks for exact string matches. If you query "ENG-2091", BM25 finds every document containing that token regardless of what it means.
>
> Dense embeddings would fail here because "ENG-2091" and "etl-feature-pipeline-v3 schema migration ticket" are conceptually related but share zero tokens — their embedding vectors will be far apart.
>
> **Answering your question:** No, you don't go back and fetch embeddings for BM25 hits. BM25 returns `(chunk_id, score)` pairs. Those chunk_ids enter the RRF fusion alongside the vector results — they get an RRF score contribution of `W_BM25 * (bm25_score / max_bm25) * (1 / rank)`. After fusion, the top-scoring chunk_ids are returned with their stored text and metadata. BM25 just contributes a relevance signal; it doesn't trigger a separate embedding lookup.

14. What text gets stored in the BM25 index for each event, and when exactly
    does it get written?

- the log text exactly. it gets stored when the log comes in.

> **Correct.** To be precise: it's `original_text` (the raw log string before any enrichment), stored via `BM25Index.add_chunk(chunk_id, chunk.original_text)` inside `DualWriter.write()` — which is called after enrichment completes. So the exact moment is: event arrives → enrichment LLM call → DualWriter.write() → BM25 indexed.
>
> One important nuance: BM25 is an **in-memory index** (rank_bm25 library). It is not persisted to disk. On process restart, `BM25Index` starts empty and must be rebuilt. We do this in the demo and in the API startup by calling `bm25.rebuild(vector_store.get_all_chunk_ids_and_texts())` — which fetches all stored `original_text` values from ChromaDB metadata and re-indexes them.

15. Give an example of a query where BM25 would find the right chunk but
    cosine similarity would fail completely.

some query like when was the last time that the error BR_127 occurred.

> **Correct in principle.** An opaque error code like `BR_127` or `ClassCastException` is a perfect example — the embedding model has no idea what these strings mean, so it can't place them near any query that uses different vocabulary. BM25 just matches the token exactly.
>
> Another good example from our demo: `"ENG-2091"`. A query like "what happened with ticket ENG-2091?" would have cosine similarity near zero against any chunk (ticket IDs are meaningless tokens to an embedding model), but BM25 finds every event that mentions `ENG-2091` exactly — which is events e6, e7, and e11.
>
> A third type: version strings. Query: `"version 2.4.1 deploy"` — cosine similarity can't distinguish `v2.4.1` from `v2.4.0`, but BM25 matches exactly.

16. What are the three components BM25 uses to compute a score? Explain each
    one in plain English.

- frequency of the words being searched in how many docs it is.
- how rare the word is per doc
- not sure

> **You have the first two swapped and slightly wrong, and you're missing the third.** The three components are:
>
> 1. **Term Frequency (TF)** — how many times does the query term appear *in this specific document*? More occurrences → higher score. But BM25 applies saturation: going from 1 occurrence to 2 is a big boost; going from 10 to 11 barely matters. This prevents a document that repeats a word 50 times from dominating.
>
> 2. **Inverse Document Frequency (IDF)** — how rare is this term *across the entire corpus*? A term that appears in only 1 out of 100 documents is much more informative than one that appears in 90 out of 100. Common words like "the" or "pipeline" get low IDF; rare tokens like "ClassCastException" get high IDF. This is what makes exact error codes so powerful in BM25.
>
> 3. **Document length normalization** — shorter documents get a boost. If "ClassCastException" appears once in a 10-word log and once in a 500-word log, it's proportionally more significant in the short one. BM25 adjusts for this by comparing each document's length to the average document length in the corpus.
>
> Your first bullet was actually describing IDF (frequency across docs), and your second was closer to TF (per doc). You had them reversed. The missing one is length normalization.

17. What is the current bug in our implementation where BM25 can find the right
    chunk but the chunk still doesn't make it into the final results?

- no clue.

> The final filter in `hybrid_search.py` is:
> ```python
> if max_raw_sim.get(cid, 0.0) >= min_cosine_similarity
> ```
> `max_raw_sim` only gets populated from ChromaDB hits — content and latent searches. BM25 hits accumulate RRF scores but **never update `max_raw_sim`**.
>
> So: if a chunk is found by BM25 but scores below the cosine threshold in both ChromaDB collections (or isn't returned by ChromaDB at all), its `max_raw_sim` stays at 0.0 and it gets filtered out — even though BM25 thought it was relevant.
>
> This is the worst-case failure: the exact scenario where BM25 is supposed to shine (opaque error codes that embedding models score near-zero) is precisely where cosine similarity will also be near-zero, so `max_raw_sim` will be 0.0 and the chunk is dropped.
>
> The fix: BM25 hits should also be able to "vouch" for a chunk, either by setting a separate `max_bm25_score` gate or by making the filter `max_raw_sim >= threshold OR bm25 found it`.

---

## Knowledge Graph

18. What is stored in the SQLite database? Describe all three tables and what
    each one contains.

- entities
- relationships.
- not sure

> You named two of the three. The third is a junction table. All three:
>
> 1. **`entities`** — one row per unique entity. Columns: `entity_id` (e.g. `pipeline:etl-feature-pipeline-v3`), `entity_type` (e.g. `pipeline`), `display_name` (human-readable), `first_seen` (timestamp). Uses `INSERT OR IGNORE` so the same entity across multiple events only gets one row — it's a registry.
>
> 2. **`edges`** — one row per relationship, **append-only**. Columns: `edge_id` (UUID), `from_entity_id`, `to_entity_id`, `relation` (e.g. `FAILED_BECAUSE_OF`), `t_commit` (when ingested), `t_valid` (real-world time from the text, if any), `context` (the exact sentence that established the relationship), `chunk_id` (which chunk produced this edge). Multiple rows can exist for the same `(from, to, relation)` pair as new evidence arrives.
>
> 3. **`chunk_entities`** — junction table linking chunks to entities. Columns: `chunk_id`, `entity_id`. Used in Pass 2 of graph search: given a chunk_id from the vector results, look up which entities are mentioned in it, then BFS from those entities in NetworkX.

19. What is the difference between an entity and a relationship? Give three
    examples of each from our demo scenario.

- entities are subjects that exist
- relationships are relationships between entities.

> **Correct definitions, but you didn't give the examples the question asked for.** Worth being able to do this from memory:
>
> **Entities** (nodes — things that exist as named subjects):
> - `pipeline:etl-feature-pipeline-v3`
> - `user:alice`
> - `dataset:raw-events-db`
>
> **Relationships** (edges — typed, directional, timestamped connections between entities):
> - `user:alice --DEPLOYED_BY--> service:user-db` (alice deployed user-db)
> - `pipeline:etl-feature-pipeline-v3 --READS_FROM--> dataset:raw-events-db` (the pipeline reads from the dataset)
> - `pipeline:etl-feature-pipeline-v3 --FAILED_BECAUSE_OF--> dataset:raw-events-db` (the failure was caused by the schema change on that dataset)
>
> The key thing that makes relationships more than just edges: each one carries `t_commit`, `t_valid`, and `context` — so a relationship isn't just "A relates to B", it's "A related to B *in this way*, *at this time*, *because of this event*".

20. Why does the graph use NetworkX in memory in addition to SQLite on disk?
    Why not just query SQLite directly every time?

- no clue

> SQLite is a relational database — it's great at row lookups and joins, but graph traversal (BFS across multiple hops) is expensive and awkward in SQL. Each hop requires either a recursive CTE or a separate query. For a 2-hop BFS from one entity, you'd need something like:
> ```sql
> -- Hop 1: find direct neighbors
> SELECT to_entity_id FROM edges WHERE from_entity_id = 'user:alice'
> -- Hop 2: for each result, find their neighbors
> SELECT to_entity_id FROM edges WHERE from_entity_id IN (...)
> ```
> This gets messy fast, especially when you also want incoming edges (predecessors), deduplication, and path metadata all at once.
>
> NetworkX keeps the graph as an **adjacency list in memory** — BFS is O(V+E) with no query overhead per hop. You just call `graph.successors(node)` and `graph.predecessors(node)` and iterate.
>
> The division of responsibility is:
> - **SQLite** = durable persistence. Survives restarts. Source of truth.
> - **NetworkX** = fast runtime traversal. Loaded from SQLite at startup via `_load_into_networkx()`. Thrown away on shutdown.
>
> The downside: the whole graph lives in RAM. For millions of entities this would be a problem, but for our scale it's fine.

21. What does the temporal edge tuple `(relation, t_commit, t_valid, context)`
    mean? What is the difference between `t_commit` and `t_valid`?

- no clue

> Each field in the edge tuple:
> - **`relation`** — the type of relationship: `DEPENDS_ON`, `CAUSED_BY`, `DEPLOYED_BY`, etc.
> - **`t_commit`** — when this fact was *recorded into the system*. Set to `datetime.utcnow()` at ingest time. This is always precise.
> - **`t_valid`** — when this relationship was *actually true in the real world*, if the text says so. Extracted from the log text itself (e.g. "deployed at 14:00" → t_valid is 14:00). This can be null if the text doesn't specify a time.
> - **`context`** — the exact sentence from the log that established this relationship. Used to show evidence in answers.
>
> **The key distinction between t_commit and t_valid:**
>
> A log might be ingested at 14:03 but say "at 14:00, alice deployed user-db". The `t_commit` is 14:03 (when we processed it). The `t_valid` is 14:00 (when it actually happened).
>
> This distinction lets you answer two different temporal questions:
> - "What did we *know* by 14:01?" → filter by `t_commit <= 14:01` (the deploy isn't in yet)
> - "What *happened* before 14:01?" → filter by `t_valid <= 14:01` (the deploy is included)
>
> In our current implementation we only filter by `t_commit` at query time — `t_valid` is stored but not used for filtering. Properly using both is called **bitemporal querying** and is one of the gaps vs. the paper.

22. What is the entity canonicalization problem and why does it cause the graph
    to silently break over time?

- no clue

> **Canonicalization** is the problem that the same real-world entity can arrive under different names in different logs, and each variation becomes a separate node in the graph.
>
> Example: these all refer to the same pipeline:
> - `"etl-feature-pipeline-v3"` → entity ID `pipeline:etl-feature-pipeline-v3`
> - `"ETL Feature Pipeline"` → entity ID `pipeline:etl-feature-pipeline`
> - `"the feature pipeline"` → entity ID `pipeline:feature-pipeline`
>
> Each one becomes a separate node. Now when you BFS from `user:alice` looking for what she affected, you follow her edge to `pipeline:etl-feature-pipeline-v3` — but the incident that referenced `pipeline:feature-pipeline` is on a different node that's not connected. The graph is silently fragmented.
>
> **Why it's silent:** no error is thrown. The graph is internally consistent — it just doesn't reflect reality. Queries return partial results and you have no way of knowing what's missing.
>
> **Why it gets worse over time:** every new log is another opportunity for the LLM to normalize the entity ID slightly differently. After a week of ingestion, you might have 4 nodes that all mean the same pipeline, each with its own disconnected subgraph of edges.
>
> The fix is a **canonical entity registry** — a lookup table of known entity names and their canonical IDs, checked before inserting. Whenever the LLM extracts an entity, you fuzzy-match it against the registry. If it's close enough to an existing entity, use the existing ID. We have a partial version of this in `search_entities_by_name()` (SQLite LIKE query) but it's only used at query time, not at ingest time.

---

## Retrieval Pipeline

23. Why do we expand the query into multiple variants before searching? What
    failure mode does this address?

- we do this to make sure that different variations of the same query can capture more of the vectors in the vector db.

> **Correct in spirit, but name the failure mode explicitly.** The specific problem is **embedding sensitivity to phrasing**. A single query embedding is a single point in vector space. If the stored chunk used different vocabulary to describe the same thing, that single point might be far away — even though the meaning is identical.
>
> Example: query is *"why did the pipeline break?"*. A chunk describes *"ClassCastException causing non-zero exit code on etl-feature-pipeline-v3"*. These may be far apart in embedding space. But a variant like *"what caused etl pipeline failure?"* or *"pipeline error root cause"* might be much closer.
>
> By generating 3–4 variants and running all of them, we cast a wider net. Any variant that happens to use vocabulary closer to the stored chunk will surface it. The RRF fusion then combines all the ranked lists — a chunk that ranks highly on any variant gets a strong combined score.
>
> The specific failure mode without expansion: a relevant chunk that uses technical vocabulary is invisible to a natural-language query, and vice versa. Expansion partially bridges this gap without needing a better embedding model.

24. Walk through Reciprocal Rank Fusion. Given three ranked lists from three
    sources, how does RRF produce a single final ranking?

- no clue

> RRF doesn't care about the actual scores from each source — only the *rank*. This is useful because scores from different sources aren't comparable: a BM25 score of 4.2 and a cosine similarity of 0.73 mean nothing relative to each other.
>
> The formula for each source: `contribution = weight * (1 / rank)`. Then sum contributions across all sources for each chunk.
>
> Concrete example with our three sources (W_CONTENT=0.5, W_LATENT=0.3, W_BM25=0.2):
>
> Suppose chunk A appears:
> - Rank 1 in chunks_content → `0.5 * (1/1) = 0.500`
> - Rank 3 in chunks_latent  → `0.3 * (1/3) = 0.100`
> - Not found in BM25         → `0`
> - **Total: 0.600**
>
> Chunk B appears:
> - Rank 2 in chunks_content → `0.5 * (1/2) = 0.250`
> - Rank 1 in chunks_latent  → `0.3 * (1/1) = 0.300`
> - Rank 1 in BM25            → `0.2 * (1/1) = 0.200`
> - **Total: 0.750**
>
> Chunk B wins even though chunk A ranked higher in the vector store, because B appeared across all three sources. RRF rewards **consistent relevance across multiple signals** rather than a single strong signal.
>
> In our implementation (hybrid_search.py), BM25 hits are slightly different — we normalize the BM25 score before multiplying: `W_BM25 * (bm25_score / max_bm25) * (1 / rank)`. This means BM25 contributes both a rank signal and a score signal, which is a deviation from pure RRF.

25. The graph search has two passes. What does each pass do, and why do we
    need both rather than just one?

- one pass is by the entities extracted from the query. the second is from the matched vectors from the vector db.

> **Correct — good answer.** A bit more detail on why each pass is needed and why neither is sufficient alone:
>
> **Pass 1 — entity-anchored:** The LLM extracts entity names directly from the query text (e.g. "alice" from "what did alice deploy?"). These are looked up in SQLite via fuzzy LIKE match, then BFS runs from those entity IDs up to depth 2. This finds all relationships involving entities the user explicitly asked about — even if no vector chunk scored high enough to pass the threshold.
>
> **Pass 2 — chunk expansion:** For each top vector result, we look up which entities that chunk mentions (via `chunk_entities` table), then do a 1-hop BFS from those entities. This finds relationships that are *adjacent* to the most relevant chunks — not necessarily entities the user named, but entities that appear in the same context.
>
> **Why you need both:** Pass 1 alone fails if the user asks a vague question with no named entities ("what broke recently?"). Pass 2 alone fails if the query is very specific but the vector search missed the relevant chunk (low cosine similarity due to vocabulary mismatch). Together, they cover both the explicit and the implicit graph context.
>
> Pass 1 scores 1.0 (high confidence — user asked about this entity directly). Pass 2 scores `chunk_score * 0.8` (lower confidence — inferred from vector results).

26. Why does the minimum cosine similarity threshold exist? What goes wrong
    without it when the corpus is small?

- so that we dont return irrelevant data.

> **Correct but needs the specific mechanics of why small corpus makes it worse.**
>
> ChromaDB always returns exactly the `n_results` you ask for — it has no concept of "nothing relevant found". If you ask for 8 results from a 5-document corpus, it returns all 5, ranked by cosine similarity. The lowest-ranked one might have a similarity of 0.04 — completely unrelated — but it still comes back.
>
> Without the threshold: a query like "what is the best recipe for chocolate chip cookies?" gets fed into the embedding model, and ChromaDB dutifully returns the 5 closest chunks from our monitoring logs. The closest chunk might have similarity 0.08 — noise. That chunk then gets passed as context to the answer LLM, which tries to answer the cookie question using pipeline failure logs. The LLM either gets confused or hallucinates a connection that doesn't exist.
>
> With the threshold (`MIN_COSINE_SIMILARITY = 0.20`): we check `max_raw_sim[chunk_id] >= 0.20` across all queries and variants. If no chunk clears this bar, `vector_results` is empty. An empty vector results list means no context is assembled and no graph search runs (Pass 2 has nothing to expand from). The answer LLM correctly says "I don't have relevant information."
>
> The problem is more acute with a small corpus because the similarity scores are more spread out — with only 5–10 documents, even the "best match" for an irrelevant query can have a non-trivial score simply because it's the least-bad option in a small pool.

27. What is the difference between a bi-encoder and a cross-encoder? Why do
    we use a bi-encoder at retrieval time but the paper recommends a
    cross-encoder for reranking?

- no clue.

> **Bi-encoder:** encodes the query and each document *independently* into separate vectors, then compares them with cosine similarity. This is what we do — ChromaDB embeds the query, compares it against all pre-computed document embeddings. The key property: document embeddings can be **pre-computed and stored**. At query time you only need to embed the query (one call), then do fast vector comparisons. Scales to millions of documents.
>
> **Cross-encoder:** takes the query and a document *together* as a single input and outputs a single relevance score. Because both texts are processed jointly, the model can see interactions between every word in the query and every word in the document. Much more accurate — but you can't pre-compute anything. Every (query, document) pair requires a full forward pass through the model at query time.
>
> **Why bi-encoder for retrieval:** you're searching across potentially thousands of chunks. You can't run a cross-encoder over all of them — it would be too slow. Bi-encoder lets you pre-compute all document embeddings offline, then do a fast approximate nearest-neighbor search at query time.
>
> **Why cross-encoder for reranking:** after the bi-encoder has narrowed the candidates down to maybe 20 chunks, you run a cross-encoder over just those 20 (query, chunk) pairs to re-score them with higher accuracy. 20 cross-encoder calls is fast. This two-stage approach gives you the speed of bi-encoders and the accuracy of cross-encoders.
>
> We don't implement the reranking stage — after RRF fusion we pass the results directly to the answer LLM. This is one of the gaps vs. the paper.

---

## End to End

28. A query comes in: `"Did anything break after alice's deploy?"` — trace
    exactly what happens at every stage of the pipeline until an answer is
    produced. Be specific about which stores are touched and in what order.

- no clue

> **Step 1 — Temporal intent extraction** (`query_expander.py`): LLM call to parse time and significance. "after alice's deploy" has no explicit time window → `time_cutoff = None`, `severity_boost = False`. No time filtering will be applied.
>
> **Step 2 — Query expansion** (`query_expander.py`): LLM call generates 3 variants. Original + variants might be: ["Did anything break after alice's deploy?", "What failed following alice's deployment?", "Errors or incidents caused by alice's changes", "Pipeline failures after alice modified the schema"].
>
> **Step 3 — Hybrid search** (`hybrid_search.py`): For each of the 4 queries:
> - Query → **ChromaDB `chunks_content`** (cosine similarity on enriched_text) → top 8 hits
> - Query → **ChromaDB `chunks_latent`** (cosine similarity on inferred_context) → top 8 hits
> - Query → **BM25 in-memory index** (exact token match on original_text) → top 8 hits
>
> RRF fusion across all hits (12 queries × 3 sources = up to 36 ranked lists merged). Chunks that don't clear `max_raw_sim >= 0.20` are dropped. Result: ranked list of ~5–10 chunks. The pipeline failure chunks and the incident chunk will rank highly.
>
> **Step 4 — Graph search, Pass 1** (`graph_search.py`): LLM extracts entity names from the query → ["alice"]. `search_entities_by_name("alice")` → **SQLite LIKE query** → returns `user:alice`. BFS from `user:alice` in **NetworkX** (depth 2) finds: alice →DEPLOYED_BY→ service:user-db → service:user-db edges → pipeline:etl-feature-pipeline-v3 edges, etc.
>
> **Step 5 — Graph search, Pass 2** (`graph_search.py`): For each top vector chunk, `get_chunk_entities(chunk_id)` → **ChromaDB metadata lookup** → entity IDs. BFS from those entities in **NetworkX** (depth 1). Finds adjacent relationships: raw-events-db schema change, pipeline dependency edges.
>
> **Step 6 — Answer generation** (`answer_generator.py`): Assembles a prompt with: the original question + the top vector chunks (enriched_text) + the graph paths as structured context. Sends to `claude-sonnet-4-6`. The LLM synthesises: "Yes — alice's deploy changed the event_type column from varchar to integer in raw-events-db. This caused etl-feature-pipeline-v3 to fail with a ClassCastException, which in turn left customer-features stale and the customer-dashboard showing 6-hour-old data (INC-0441)."

29. What are the three most important differences between our implementation
    and what the paper actually describes? For each one, explain why we made
    that tradeoff.

- no clue

> **1. No cross-encoder reranking**
>
> The paper describes a two-stage retrieval: bi-encoder for recall (what we do), then a cross-encoder to rerank the top candidates before passing to the answer LLM. Cross-encoders are significantly more accurate at scoring (query, document) relevance because they see both together.
>
> *Why we skipped it:* adding a cross-encoder means downloading and running a second ML model (typically a BERT-family model). For an MVP, this adds significant complexity and latency. We pass the RRF-fused results directly to the answer LLM, which does its own implicit reranking based on what it chooses to use.
>
> **2. Hard temporal cutoff instead of decay**
>
> The paper treats time as a continuous decay factor — older evidence gets lower weight proportionally. Our implementation is binary: chunks before the cutoff datetime are completely excluded from vector search (`$gte` filter in ChromaDB), chunks after it are included with no temporal weighting.
>
> *Why we did this:* ChromaDB's `where` clause supports simple numeric comparisons but not arbitrary scoring functions. Implementing decay would require fetching all results, re-scoring them in Python, and then cutting off — which is slower and more complex. The hard cutoff is simpler and good enough for the demo.
>
> **3. No bitemporal querying (`t_valid` is unused at query time)**
>
> The paper distinguishes between *when a fact was recorded* (`t_commit`) and *when it was actually true* (`t_valid`). This lets you answer questions like "what was the system state at 14:00?" even if the logs describing that state weren't ingested until 14:05. We store `t_valid` on every edge but never filter by it — we only filter by `t_commit`.
>
> *Why we skipped it:* `t_valid` is extracted by the LLM as a natural language string (e.g. "deployed at 14:00"), not a parsed datetime. Using it for filtering would require normalising those strings to datetimes at ingest time, handling nulls, and adding a second ChromaDB metadata field. For the demo scenario where ingestion is near-real-time, the difference between `t_commit` and `t_valid` is small enough to ignore.

30. If you had one week to make this production-ready, what are the first
    three things you would fix and why?

- no clue

> **1. Fix the BM25 gate bug (Q17) — one day**
>
> Right now, BM25 hits are filtered out by the cosine similarity threshold even when BM25 is the right tool for the job. This is a silent correctness failure — exact error code queries return nothing when they should return precise results. The fix is small: track `max_bm25_score` separately and let a chunk pass if it clears *either* the cosine threshold or the BM25 threshold. This directly affects query quality for the most common operational queries (searching by ticket ID, error code, version number).
>
> **2. Entity canonicalization at ingest time (Q22) — two to three days**
>
> Every LLM call normalises entity names slightly differently. After a week of real ingestion, the graph will be fragmented into near-duplicate nodes and BFS will silently miss connections. Fix: before inserting a new entity, fuzzy-match it against existing entity IDs (edit distance or embedding similarity). If it's within threshold of an existing entity, use the existing ID. This is the highest-leverage fix for long-term graph quality — without it, every day of ingestion degrades the graph's usefulness.
>
> **3. SQLite outbox for atomic dual writes (Q6) — two days**
>
> Currently, if the process crashes between the ChromaDB write and the SQLite write, the stores permanently disagree and the system silently returns incomplete answers with no way to detect or repair the inconsistency. Adding an outbox table to SQLite (write intent + graph data atomically, then flush to ChromaDB, mark done) makes every write recoverable. On restart, replay any pending outbox entries before serving queries. This is the fix that turns the system from "probably works" to "reliably works" under any crash scenario.