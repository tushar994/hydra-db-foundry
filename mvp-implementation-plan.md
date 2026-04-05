# HydraDB-Foundry MVP: Implementation Plan

## What We Are Building

A Foundry-style operational monitoring system backed by a simplified Hydra DB architecture. Operators can ingest pipeline runs, schema changes, deploys, and service events — then query in natural language to get temporally and causally aware answers.

**Example queries the finished MVP handles:**
- "Why is the customer dashboard showing stale data?"
- "What changed in the 2 hours before the auth service started failing?"
- "Has pipeline X ever failed before, and what caused it?"
- "What downstream datasets are affected if I modify this schema?"
- "Who last touched the raw-events-db and when?"

---

## Tech Stack

| Component | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | Ecosystem fit |
| Vector store | **ChromaDB** (local) | Embeds, stores, and queries in one library. No external server needed for MVP. Supports multiple embedding fields per document. |
| Embeddings | **OpenAI `text-embedding-3-small`** | 1536 dims, cheap ($0.02/1M tokens), good quality. Can swap for local `all-MiniLM-L6-v2` via sentence-transformers if you want zero API cost. |
| Sparse search | **rank_bm25** | Pure Python BM25. Handles exact token matches (pipeline IDs, usernames, error codes) that dense embeddings miss. |
| Knowledge graph | **SQLite** (persisted) + **NetworkX** (in-memory traversal) | SQLite for durability across restarts. NetworkX loaded at startup for fast BFS/DFS traversal. Simple, no infra. |
| LLM | **Anthropic Claude** (`claude-haiku-4-5` for enrichment, `claude-sonnet-4-6` for query/answer) | Haiku is fast and cheap for the high-volume enrichment step. Sonnet for quality on the final answer. |
| API | **FastAPI** | Simple, async, auto-docs |
| Data format | Pydantic models throughout | Validates all I/O between stages |

---

## Repository Structure

```
hydra-foundry/
├── ingestion/
│   ├── enricher.py          # Sliding window enrichment (LLM call)
│   ├── dual_writer.py       # Writes to vector store + graph simultaneously
│   └── event_parser.py      # Converts raw log/event JSON into segments
├── storage/
│   ├── vector_store.py      # ChromaDB wrapper (3 collections)
│   ├── graph_store.py       # SQLite schema + NetworkX loader
│   └── entity_index.py      # chunk_id → [entity_ids] mapping
├── retrieval/
│   ├── query_expander.py    # LLM-based multi-query generation
│   ├── hybrid_search.py     # Dense + sparse vector search
│   ├── graph_search.py      # Entity extraction + path traversal
│   ├── graph_expander.py    # Chunk-level neighborhood expansion
│   └── reranker.py          # Score fusion + final context assembly
├── api/
│   └── main.py              # FastAPI endpoints: /ingest, /query
├── models/
│   └── schemas.py           # Pydantic models for all data types
├── demo/
│   └── seed_data.py         # Fake Foundry events to demo the system
└── config.py                # API keys, model names, tuning params
```

---

## Data Models

Define these first. Everything else flows from them.

```python
# models/schemas.py

from pydantic import BaseModel
from typing import Optional
from datetime import datetime

# ── RAW INPUT ──────────────────────────────────────────────────────────────

class RawEvent(BaseModel):
    """
    Any event that gets ingested into the system.
    Maps to a "conversation segment" in the paper.
    """
    event_id: str
    session_id: str           # groups related events (e.g., one pipeline run)
    timestamp: datetime
    event_type: str           # "pipeline_run", "schema_change", "deploy", "incident"
    source: str               # which service/system emitted this
    raw_text: str             # human-readable description of the event
    metadata: dict            # arbitrary key-value (exit_code, duration_ms, user, etc.)

# ── ENRICHED CHUNK ─────────────────────────────────────────────────────────

class ExtractedEntity(BaseModel):
    entity_id: str            # stable identifier, e.g. "service:auth-service"
    entity_type: str          # "service", "dataset", "pipeline", "user", "schema", "ticket"
    display_name: str

class ExtractedRelationship(BaseModel):
    from_entity_id: str
    relation: str             # "DEPENDS_ON", "MODIFIED_BY", "CAUSED_BY", "PRODUCED_BY", etc.
    to_entity_id: str
    t_valid: Optional[str]    # natural language time reference extracted from text
    context: str              # the sentence/phrase that established this relationship

class EnrichedChunk(BaseModel):
    chunk_id: str
    session_id: str
    t_commit: datetime        # wall clock when ingested
    original_text: str
    enriched_text: str        # entity-resolved, self-contained version
    entities: list[ExtractedEntity]
    relationships: list[ExtractedRelationship]
    inferred_context: str     # latent meaning / implications (for v_latent embedding)

# ── GRAPH EDGE ─────────────────────────────────────────────────────────────

class GraphEdge(BaseModel):
    edge_id: str
    from_entity_id: str
    from_entity_type: str
    to_entity_id: str
    to_entity_type: str
    relation: str
    t_commit: datetime
    t_valid: Optional[str]
    context: str
    chunk_id: str             # back-reference to source chunk
```

---

## Stage 1: Ingestion — Event Parser

Convert raw operational events into segments that can be enriched.

For a Foundry MVP, we define a few canonical event types and what their `raw_text` looks like:

```python
# ingestion/event_parser.py

TEMPLATES = {
    "pipeline_run": (
        "Pipeline '{pipeline_name}' (run_id: {run_id}) {status} at {timestamp}. "
        "Duration: {duration_ms}ms. Triggered by: {triggered_by}. "
        "Input datasets: {input_datasets}. Output datasets: {output_datasets}. "
        "{error_message}"
    ),
    "schema_change": (
        "Schema change on dataset '{dataset_name}': {change_description}. "
        "Changed by: {changed_by} at {timestamp}. "
        "Ticket: {ticket_id}. Previous schema version: {prev_version}."
    ),
    "deploy": (
        "Service '{service_name}' deployed version {version} by {deployed_by} at {timestamp}. "
        "Environment: {environment}. Change: {change_summary}."
    ),
    "incident": (
        "Incident on '{affected_entity}': {description}. "
        "Severity: {severity}. Started: {started_at}. "
        "Reported by: {reported_by}."
    ),
}
```

These structured templates give the enrichment LLM clean, entity-rich text to work with. Real Foundry would parse actual log lines — same idea.

---

## Stage 2: Ingestion — Sliding Window Enrichment

This is the most important step. It resolves entities and extracts the graph structure.

### How it works

For each incoming event segment `s_i`, we look at the surrounding `h_prev=3` and `h_next=1` events from the same session to build context window `W_i`. Then we call a fast LLM (Haiku) to:

1. Resolve any vague references to explicit entity IDs
2. Extract all entity-relationship triples from the text
3. Write an "inferred context" sentence capturing the latent implication

### The Enrichment Prompt

```python
# ingestion/enricher.py

ENRICHMENT_SYSTEM_PROMPT = """
You are a knowledge extraction engine for an operational monitoring system.
You will receive a current event and its surrounding context.

Your job is to:
1. Rewrite the current event as a self-contained statement — resolve any pronouns
   or vague references ("the pipeline", "it", "the dataset") into their explicit names
   using the context window.
2. Extract all entities mentioned: services, datasets, pipelines, users, schemas, tickets.
   Assign each a stable snake_case ID prefixed by type (e.g. service:auth-service,
   dataset:customer-features, user:alice, pipeline:etl-churn-v3).
3. Extract all relationships between entities as typed triples.
   Use ONLY these relation types:
   DEPENDS_ON, MODIFIED_BY, CAUSED_BY, PRODUCED_BY, TRIGGERED_BY,
   DEPLOYED_BY, READS_FROM, BLOCKED_BY, OWNS, SCHEMA_CHANGED_BY
4. Write one "inferred_context" sentence capturing the deeper implication of this event
   (e.g., not just "pipeline failed" but "etl-churn-v3 is likely failing because its
   input dataset customer-features had its schema changed 10 minutes ago by alice").

Respond ONLY with valid JSON matching this schema:
{
  "enriched_text": "...",
  "entities": [{"entity_id": "...", "entity_type": "...", "display_name": "..."}],
  "relationships": [
    {
      "from_entity_id": "...",
      "relation": "...",
      "to_entity_id": "...",
      "t_valid": "...",   // null if not stated
      "context": "..."    // the phrase that establishes this
    }
  ],
  "inferred_context": "..."
}
"""

ENRICHMENT_USER_TEMPLATE = """
CONTEXT WINDOW (surrounding events for reference):
{context_window}

CURRENT EVENT TO ENRICH:
{current_segment}
"""
```

### The LLM Call

```python
import anthropic
import json
from models.schemas import RawEvent, EnrichedChunk, ExtractedEntity, ExtractedRelationship
from datetime import datetime
import uuid

client = anthropic.Anthropic()

def enrich_segment(
    current_event: RawEvent,
    context_window: list[RawEvent]
) -> EnrichedChunk:
    context_str = "\n---\n".join([
        f"[{e.timestamp}] {e.event_type}: {e.raw_text}"
        for e in context_window
    ])

    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=1024,
        system=ENRICHMENT_SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": ENRICHMENT_USER_TEMPLATE.format(
                context_window=context_str,
                current_segment=current_event.raw_text
            )
        }]
    )

    data = json.loads(response.content[0].text)

    return EnrichedChunk(
        chunk_id=str(uuid.uuid4()),
        session_id=current_event.session_id,
        t_commit=datetime.utcnow(),
        original_text=current_event.raw_text,
        enriched_text=data["enriched_text"],
        entities=[ExtractedEntity(**e) for e in data["entities"]],
        relationships=[ExtractedRelationship(**r) for r in data["relationships"]],
        inferred_context=data["inferred_context"]
    )
```

---

## Stage 3: Storage — Vector Store (ChromaDB)

We maintain **two ChromaDB collections** (simplification from the paper's three vectors):

- `chunks_content` — embedding of `enriched_text` (semantic similarity)
- `chunks_latent` — embedding of `inferred_context` (bridges vocabulary gap)

We keep BM25 as a separate in-memory index over `original_text` for sparse search.

### Why Two Separate Embeddings Matter

When an operator asks "Why is the app behaving strangely?" — this is abstract intent. The relevant chunk contains "Error 503: Service Unavailable". These two strings are far apart in embedding space because they share no vocabulary.

But the `inferred_context` for that chunk says: "auth-service is returning HTTP 503 errors which would cause app-level strange behavior to end users." That string DOES match "app behaving strangely."

The `v_latent` embedding pre-computes this bridge at ingest time.

```python
# storage/vector_store.py

import chromadb
from chromadb.utils import embedding_functions
from models.schemas import EnrichedChunk

OPENAI_EF = embedding_functions.OpenAIEmbeddingFunction(
    api_key="YOUR_KEY",
    model_name="text-embedding-3-small"
)

class VectorStore:
    def __init__(self, persist_path: str = "./chroma_db"):
        self.client = chromadb.PersistentClient(path=persist_path)

        # Collection 1: raw/enriched text content
        self.content_col = self.client.get_or_create_collection(
            name="chunks_content",
            embedding_function=OPENAI_EF,
            metadata={"hnsw:space": "cosine"}
        )

        # Collection 2: inferred/latent context
        self.latent_col = self.client.get_or_create_collection(
            name="chunks_latent",
            embedding_function=OPENAI_EF,
            metadata={"hnsw:space": "cosine"}
        )

    def add_chunk(self, chunk: EnrichedChunk):
        meta = {
            "session_id": chunk.session_id,
            "t_commit": chunk.t_commit.isoformat(),
            "entity_ids": ",".join([e.entity_id for e in chunk.entities]),
        }

        # Write enriched text → content collection
        self.content_col.add(
            ids=[chunk.chunk_id],
            documents=[chunk.enriched_text],
            metadatas=[meta]
        )

        # Write inferred context → latent collection
        self.latent_col.add(
            ids=[chunk.chunk_id],
            documents=[chunk.inferred_context],
            metadatas=[meta]
        )

    def search_content(self, query: str, n: int = 10) -> list[dict]:
        results = self.content_col.query(query_texts=[query], n_results=n)
        return self._format(results)

    def search_latent(self, query: str, n: int = 10) -> list[dict]:
        results = self.latent_col.query(query_texts=[query], n_results=n)
        return self._format(results)

    def get_chunk_entities(self, chunk_id: str) -> list[str]:
        result = self.content_col.get(ids=[chunk_id])
        if not result["metadatas"]:
            return []
        return result["metadatas"][0].get("entity_ids", "").split(",")

    def _format(self, results) -> list[dict]:
        out = []
        for i, doc_id in enumerate(results["ids"][0]):
            out.append({
                "chunk_id": doc_id,
                "text": results["documents"][0][i],
                "score": 1 - results["distances"][0][i],  # cosine → similarity
                "metadata": results["metadatas"][0][i]
            })
        return out
```

### BM25 Index

```python
# storage/bm25_index.py
from rank_bm25 import BM25Okapi
import pickle, os

class BM25Index:
    """
    In-memory BM25 over raw event text.
    Catches exact matches on IDs, error codes, usernames
    that dense embeddings miss.
    """
    def __init__(self):
        self.corpus_ids: list[str] = []
        self.corpus_docs: list[list[str]] = []
        self.index: BM25Okapi | None = None

    def add(self, chunk_id: str, text: str):
        tokens = text.lower().split()
        self.corpus_ids.append(chunk_id)
        self.corpus_docs.append(tokens)
        self.index = BM25Okapi(self.corpus_docs)  # rebuild (fine for MVP)

    def search(self, query: str, n: int = 10) -> list[dict]:
        if self.index is None:
            return []
        tokens = query.lower().split()
        scores = self.index.get_scores(tokens)
        ranked = sorted(
            zip(self.corpus_ids, scores),
            key=lambda x: x[1],
            reverse=True
        )[:n]
        return [{"chunk_id": cid, "score": score} for cid, score in ranked if score > 0]
```

---

## Stage 4: Storage — Temporal Knowledge Graph

SQLite schema. Append-only: we ONLY INSERT, never UPDATE or DELETE.

```sql
-- Run once at startup

CREATE TABLE IF NOT EXISTS entities (
    entity_id     TEXT PRIMARY KEY,
    entity_type   TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    first_seen    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edges (
    edge_id         TEXT PRIMARY KEY,
    from_entity_id  TEXT NOT NULL,
    to_entity_id    TEXT NOT NULL,
    relation        TEXT NOT NULL,
    t_commit        TEXT NOT NULL,   -- ISO8601, when we ingested this
    t_valid         TEXT,            -- natural language validity from source text
    context         TEXT NOT NULL,   -- the sentence that established this edge
    chunk_id        TEXT NOT NULL,   -- back-reference to source chunk
    FOREIGN KEY (from_entity_id) REFERENCES entities(entity_id),
    FOREIGN KEY (to_entity_id)   REFERENCES entities(entity_id)
);

CREATE TABLE IF NOT EXISTS chunk_entities (
    chunk_id    TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    PRIMARY KEY (chunk_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_from ON edges(from_entity_id);
CREATE INDEX IF NOT EXISTS idx_edges_to   ON edges(to_entity_id);
CREATE INDEX IF NOT EXISTS idx_edges_time ON edges(t_commit);
```

```python
# storage/graph_store.py

import sqlite3
import networkx as nx
from models.schemas import EnrichedChunk, GraphEdge
from datetime import datetime
import uuid

class GraphStore:
    def __init__(self, db_path: str = "./graph.db"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_schema()
        self.graph = self._load_into_networkx()

    def _init_schema(self):
        with open("storage/schema.sql") as f:
            self.conn.executescript(f.read())
        self.conn.commit()

    def add_chunk(self, chunk: EnrichedChunk):
        cur = self.conn.cursor()
        now = datetime.utcnow().isoformat()

        # Upsert entities (entity_id is stable, may already exist)
        for entity in chunk.entities:
            cur.execute("""
                INSERT OR IGNORE INTO entities (entity_id, entity_type, display_name, first_seen)
                VALUES (?, ?, ?, ?)
            """, (entity.entity_id, entity.entity_type, entity.display_name, now))

            # Add to NetworkX (no-op if already exists)
            if not self.graph.has_node(entity.entity_id):
                self.graph.add_node(
                    entity.entity_id,
                    entity_type=entity.entity_type,
                    display_name=entity.display_name
                )

        # Insert chunk-entity links
        for entity in chunk.entities:
            cur.execute("""
                INSERT OR IGNORE INTO chunk_entities (chunk_id, entity_id)
                VALUES (?, ?)
            """, (chunk.chunk_id, entity.entity_id))

        # Insert edges (APPEND ONLY)
        for rel in chunk.relationships:
            edge_id = str(uuid.uuid4())
            cur.execute("""
                INSERT INTO edges
                  (edge_id, from_entity_id, to_entity_id, relation,
                   t_commit, t_valid, context, chunk_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                edge_id,
                rel.from_entity_id,
                rel.to_entity_id,
                rel.relation,
                now,
                rel.t_valid,
                rel.context,
                chunk.chunk_id
            ))

            # Add to NetworkX multigraph
            self.graph.add_edge(
                rel.from_entity_id,
                rel.to_entity_id,
                key=edge_id,
                relation=rel.relation,
                t_commit=now,
                t_valid=rel.t_valid,
                context=rel.context
            )

        self.conn.commit()

    def get_neighbors(self, entity_id: str, max_depth: int = 2) -> list[dict]:
        """
        BFS from entity_id up to max_depth hops.
        Returns all paths as structured strings.
        """
        if not self.graph.has_node(entity_id):
            return []

        paths = []
        visited = set()
        queue = [(entity_id, [], 0)]

        while queue:
            current, path_so_far, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            if current in visited:
                continue
            visited.add(current)

            for neighbor in self.graph.neighbors(current):
                edges = self.graph[current][neighbor]
                for edge_key, edge_data in edges.items():
                    path_str = " → ".join(path_so_far + [
                        f"{current} --{edge_data['relation']}--> {neighbor}",
                        f"(context: {edge_data['context'][:80]})",
                        f"(at: {edge_data['t_commit'][:10]})"
                    ])
                    paths.append({
                        "path": path_str,
                        "from": current,
                        "to": neighbor,
                        "relation": edge_data["relation"],
                        "context": edge_data["context"],
                        "t_commit": edge_data["t_commit"]
                    })
                    queue.append((neighbor, path_so_far + [current], depth + 1))

        return paths

    def _load_into_networkx(self) -> nx.MultiDiGraph:
        """Load all persisted edges into NetworkX at startup."""
        G = nx.MultiDiGraph()
        cur = self.conn.cursor()

        for row in cur.execute("SELECT entity_id, entity_type, display_name FROM entities"):
            G.add_node(row[0], entity_type=row[1], display_name=row[2])

        for row in cur.execute("""
            SELECT edge_id, from_entity_id, to_entity_id, relation,
                   t_commit, t_valid, context
            FROM edges
        """):
            G.add_edge(row[1], row[2], key=row[0],
                      relation=row[3], t_commit=row[4],
                      t_valid=row[5], context=row[6])
        return G
```

---

## Stage 5: The Dual Writer

Ties ingestion together. One call writes to both stores atomically.

```python
# ingestion/dual_writer.py

from storage.vector_store import VectorStore
from storage.graph_store import GraphStore
from storage.bm25_index import BM25Index
from models.schemas import EnrichedChunk

class DualWriter:
    def __init__(self, vector_store: VectorStore, graph_store: GraphStore, bm25: BM25Index):
        self.vector_store = vector_store
        self.graph_store = graph_store
        self.bm25 = bm25

    def write(self, chunk: EnrichedChunk):
        # 1. Write vectors
        self.vector_store.add_chunk(chunk)

        # 2. Write graph edges + entities
        self.graph_store.add_chunk(chunk)

        # 3. Add to BM25 index
        self.bm25.add(chunk.chunk_id, chunk.original_text)
```

---

## Stage 6: Retrieval — Query Expansion

```python
# retrieval/query_expander.py

import anthropic, json

client = anthropic.Anthropic()

EXPANSION_PROMPT = """
You are helping retrieve information from an operational monitoring database.
Given a natural language query about system behavior, generate 3 alternative
phrasings that capture the same intent but use different vocabulary.

Focus on:
- Technical synonyms (e.g., "broke" → "failed", "threw errors", "returned non-zero exit")
- Temporal restatements (e.g., "last week" → "past 7 days", "previous sprint")
- Causal restatements (e.g., "why is X slow" → "what changed before X degraded")

Return ONLY a JSON array of 3 strings. No other text.
"""

def expand_query(query: str) -> list[str]:
    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=256,
        system=EXPANSION_PROMPT,
        messages=[{"role": "user", "content": query}]
    )
    variants = json.loads(response.content[0].text)
    return [query] + variants  # original + 3 variants = 4 total
```

---

## Stage 7: Retrieval — Hybrid Search + Graph Fusion

```python
# retrieval/hybrid_search.py

from storage.vector_store import VectorStore
from storage.bm25_index import BM25Index
from collections import defaultdict

def hybrid_search(
    queries: list[str],
    vector_store: VectorStore,
    bm25: BM25Index,
    n_per_query: int = 8,
    # Weight parameters (tune these)
    w_content: float = 0.5,
    w_latent: float = 0.3,
    w_bm25: float = 0.2,
) -> list[dict]:
    """
    Run all expanded queries against content + latent vector collections
    and BM25. Merge via Reciprocal Rank Fusion (RRF).
    """
    # Accumulate scores per chunk_id
    chunk_scores = defaultdict(float)
    chunk_texts = {}

    for query in queries:
        content_results = vector_store.search_content(query, n=n_per_query)
        latent_results = vector_store.search_latent(query, n=n_per_query)
        bm25_results = bm25.search(query, n=n_per_query)

        for rank, result in enumerate(content_results):
            cid = result["chunk_id"]
            chunk_scores[cid] += w_content * (1 / (rank + 1))  # RRF
            chunk_texts[cid] = result["text"]

        for rank, result in enumerate(latent_results):
            cid = result["chunk_id"]
            chunk_scores[cid] += w_latent * (1 / (rank + 1))
            # text already captured from content search

        for rank, result in enumerate(bm25_results):
            cid = result["chunk_id"]
            chunk_scores[cid] += w_bm25 * (1 / (rank + 1))

    # Sort by fused score
    ranked = sorted(chunk_scores.items(), key=lambda x: x[1], reverse=True)

    return [
        {"chunk_id": cid, "score": score, "text": chunk_texts.get(cid, "")}
        for cid, score in ranked[:20]
    ]
```

```python
# retrieval/graph_search.py

import anthropic, json
from storage.graph_store import GraphStore
from storage.vector_store import VectorStore

client = anthropic.Anthropic()

ENTITY_EXTRACT_PROMPT = """
Extract all entity IDs from this query that refer to specific services, datasets,
pipelines, users, or tickets in the system.
Return a JSON array of snake_case IDs prefixed by type.
Examples: ["service:auth-service", "dataset:customer-features", "user:alice"]
If no specific entities, return [].
Query: {query}
"""

def extract_query_entities(query: str) -> list[str]:
    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=128,
        messages=[{"role": "user", "content": ENTITY_EXTRACT_PROMPT.format(query=query)}]
    )
    return json.loads(response.content[0].text)


def graph_augmented_search(
    query: str,
    vector_results: list[dict],
    graph_store: GraphStore,
    vector_store: VectorStore,
    max_depth: int = 2
) -> list[dict]:
    """
    Two passes:
    1. Entity-anchored: extract entities from query, traverse their graph neighborhoods
    2. Chunk-level expansion: for each top vector result, expand via its entity refs
    """
    graph_contexts = []

    # Pass 1: query entity anchoring
    query_entities = extract_query_entities(query)
    for entity_id in query_entities:
        paths = graph_store.get_neighbors(entity_id, max_depth=max_depth)
        for path in paths:
            graph_contexts.append({
                "type": "entity_path",
                "text": path["path"],
                "entity": entity_id,
                "score": 1.0  # entity match is high confidence
            })

    # Pass 2: chunk-level expansion
    for chunk_result in vector_results[:10]:  # top 10 vector results
        chunk_entities = vector_store.get_chunk_entities(chunk_result["chunk_id"])
        for entity_id in chunk_entities:
            if not entity_id:
                continue
            paths = graph_store.get_neighbors(entity_id, max_depth=1)  # shallower
            for path in paths:
                graph_contexts.append({
                    "type": "chunk_expansion",
                    "text": path["path"],
                    "source_chunk": chunk_result["chunk_id"],
                    "score": chunk_result["score"] * 0.8  # slightly discounted
                })

    # Deduplicate by path text
    seen = set()
    unique = []
    for ctx in graph_contexts:
        if ctx["text"] not in seen:
            seen.add(ctx["text"])
            unique.append(ctx)

    return sorted(unique, key=lambda x: x["score"], reverse=True)[:15]
```

---

## Stage 8: Answer Generation

```python
# retrieval/answer_generator.py

import anthropic

client = anthropic.Anthropic()

ANSWER_SYSTEM = """
You are an operational intelligence assistant for a data platform (similar to Palantir Foundry).
You have access to a retrieved context window containing:
- Relevant event chunks (pipeline runs, schema changes, deploys, incidents)
- Graph paths showing causal relationships between entities, with timestamps

Rules:
- Answer based ONLY on the provided context. Do not fabricate.
- When the context contains temporal information, reason over it explicitly.
- When causal chains are available in the graph paths, walk through them in your answer.
- If the context is insufficient, say "I don't have enough information about this."
- Be specific: name the exact entities, timestamps, and relationships you are using.
"""

ANSWER_USER = """
Question: {question}
Question timestamp: {question_time}

--- RETRIEVED EVENT CHUNKS ---
{chunks_context}

--- GRAPH RELATIONSHIP PATHS ---
{graph_context}

Answer the question using the above context. Think through the causal chain if relevant.
"""

def generate_answer(
    question: str,
    vector_chunks: list[dict],
    graph_paths: list[dict],
    question_time: str
) -> str:
    chunks_str = "\n\n".join([
        f"[Chunk {i+1} | score: {c['score']:.2f}]\n{c['text']}"
        for i, c in enumerate(vector_chunks[:8])
    ])

    graph_str = "\n".join([
        f"• {p['text']}"
        for p in graph_paths[:12]
    ])

    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1024,
        system=ANSWER_SYSTEM,
        messages=[{
            "role": "user",
            "content": ANSWER_USER.format(
                question=question,
                question_time=question_time,
                chunks_context=chunks_str,
                graph_context=graph_str
            )
        }]
    )

    return response.content[0].text
```

---

## Stage 9: The API

```python
# api/main.py

from fastapi import FastAPI
from pydantic import BaseModel
from datetime import datetime
from ingestion.enricher import enrich_segment
from ingestion.dual_writer import DualWriter
from retrieval.query_expander import expand_query
from retrieval.hybrid_search import hybrid_search
from retrieval.graph_search import graph_augmented_search
from retrieval.answer_generator import generate_answer
from storage.vector_store import VectorStore
from storage.graph_store import GraphStore
from storage.bm25_index import BM25Index
from models.schemas import RawEvent

app = FastAPI(title="HydraDB-Foundry")

# Initialize storage (singletons)
vector_store = VectorStore()
graph_store = GraphStore()
bm25_index = BM25Index()
writer = DualWriter(vector_store, graph_store, bm25_index)

# Session buffer for sliding window context
session_buffers: dict[str, list[RawEvent]] = {}

class IngestRequest(BaseModel):
    events: list[RawEvent]

class QueryRequest(BaseModel):
    question: str

@app.post("/ingest")
def ingest(req: IngestRequest):
    enriched_count = 0
    for event in req.events:
        # Maintain per-session buffer for sliding window
        buf = session_buffers.setdefault(event.session_id, [])
        buf.append(event)

        # Context window: 3 previous events from same session
        context_window = buf[max(0, len(buf)-4):-1]

        chunk = enrich_segment(event, context_window)
        writer.write(chunk)
        enriched_count += 1

    return {"status": "ok", "chunks_written": enriched_count}

@app.post("/query")
def query(req: QueryRequest):
    # 1. Expand query
    queries = expand_query(req.question)

    # 2. Hybrid vector + BM25 search across all variants
    vector_results = hybrid_search(queries, vector_store, bm25_index)

    # 3. Graph augmentation
    graph_paths = graph_augmented_search(
        req.question, vector_results, graph_store, vector_store
    )

    # 4. Generate answer
    answer = generate_answer(
        req.question,
        vector_results,
        graph_paths,
        question_time=datetime.utcnow().isoformat()
    )

    return {
        "answer": answer,
        "supporting_chunks": vector_results[:5],
        "graph_paths": graph_paths[:5]
    }
```

---

## Stage 10: Demo Seed Data

This lets you test the system without waiting for real events.

```python
# demo/seed_data.py
"""
Simulates a realistic incident:
1. Alice merges a schema change PR
2. The feature pipeline starts failing 10 minutes later
3. The customer dashboard goes stale
4. An incident is filed

After seeding, query: "Why is the customer dashboard showing stale data?"
Expected: system traces dashboard → feature pipeline → schema change → alice
"""

from models.schemas import RawEvent
from datetime import datetime, timedelta
import requests

BASE_TIME = datetime(2024, 3, 20, 14, 0, 0)

EVENTS = [
    RawEvent(
        event_id="e1",
        session_id="session-march-20",
        timestamp=BASE_TIME,
        event_type="deploy",
        source="github",
        raw_text="Service user-db deployed version 2.4.1 by alice at 14:00. Environment: production. Change: migrated event_type column from varchar(255) to integer for performance.",
        metadata={"service": "user-db", "version": "2.4.1", "user": "alice"}
    ),
    RawEvent(
        event_id="e2",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=10),
        event_type="schema_change",
        source="data-catalog",
        raw_text="Schema change on dataset raw-events-db: column event_type type changed from varchar to int. Changed by alice at 14:10. Ticket: ENG-2091. Previous schema version: v3.",
        metadata={"dataset": "raw-events-db", "user": "alice", "ticket": "ENG-2091"}
    ),
    RawEvent(
        event_id="e3",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=15),
        event_type="pipeline_run",
        source="foundry-pipelines",
        raw_text="Pipeline etl-feature-pipeline-v3 FAILED at 14:15. Duration: 45000ms. Triggered by: scheduler. Input datasets: raw-events-db. Output datasets: customer-features. Error: ClassCastException: cannot cast Integer to String on column event_type.",
        metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed", "error": "ClassCastException"}
    ),
    RawEvent(
        event_id="e4",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=20),
        event_type="pipeline_run",
        source="foundry-pipelines",
        raw_text="Pipeline etl-feature-pipeline-v3 FAILED again at 14:20. Same ClassCastException on event_type column from raw-events-db.",
        metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed"}
    ),
    RawEvent(
        event_id="e5",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=25),
        event_type="incident",
        source="monitoring",
        raw_text="Incident on customer-dashboard: dashboard showing data from 6 hours ago, not updating. Severity: high. Started: 14:20. Reported by: bob. customer-dashboard reads from customer-features dataset which is produced by etl-feature-pipeline-v3.",
        metadata={"entity": "customer-dashboard", "severity": "high", "reporter": "bob"}
    ),
]

if __name__ == "__main__":
    resp = requests.post("http://localhost:8000/ingest", json={
        "events": [e.model_dump(mode="json") for e in EVENTS]
    })
    print(resp.json())
```

---

## Build Order

Build and test each stage before moving to the next.

```
Week 1
  Day 1-2:  Data models + SQLite schema + GraphStore
            Test: manually insert edges, verify append-only, verify BFS traversal
  Day 3:    VectorStore + BM25Index
            Test: add 5 chunks, search returns them in plausible order
  Day 4:    Enricher (LLM call) + DualWriter
            Test: feed 1 raw event, verify chunk appears in both stores
  Day 5:    Seed data script + /ingest endpoint
            Test: seed 5 demo events, inspect ChromaDB and SQLite manually

Week 2
  Day 1:    Query expander
            Test: 5 queries, verify 4 variants each are reasonable
  Day 2:    Hybrid search (dense + latent + BM25 fusion)
            Test: query "why did the pipeline fail", verify relevant chunks ranked first
  Day 3:    Graph search (entity anchoring + chunk expansion)
            Test: query for "alice", verify all her edges surface
  Day 4:    Answer generator
            Test: full end-to-end query on seeded data, verify causal chain in answer
  Day 5:    /query endpoint, cleanup, README
```

---

## Cost Estimate (OpenAI + Anthropic)

| Operation | Model | Tokens | Cost per call |
|---|---|---|---|
| Enrich one event | claude-haiku-4-5 | ~800 in, ~400 out | ~$0.0003 |
| Query expansion | claude-haiku-4-5 | ~200 in, ~150 out | ~$0.0001 |
| Final answer | claude-sonnet-4-6 | ~3000 in, ~500 out | ~$0.02 |
| Embed one chunk (×2) | text-embedding-3-small | ~200 tokens | ~$0.000004 |

For the demo with 100 events: enrichment ≈ $0.03, queries ≈ $0.02 each.

To go fully free/local: swap OpenAI embeddings for `sentence-transformers/all-MiniLM-L6-v2` (runs on CPU), and use Ollama with `llama3` for the LLM calls. Slower but $0.

---

## What The MVP Does Not Include (and Why)

| Feature | Skipped because |
|---|---|
| Bio-mimetic memory decay (section 2.4) | Requires tuning λ and σ; adds complexity with no MVP benefit |
| Cross-encoder reranking | Needs a separate reranker model; RRF fusion is good enough for MVP |
| Tiered storage | Only matters at scale (millions of chunks); SQLite handles MVP fine |
| Multi-field BM25 per entity type | rank_bm25 over raw text is sufficient |
| Real-time streaming ingestion | Batch /ingest endpoint is simpler; Kafka/Kinesis is a phase 2 concern |
