# Hydra DB: Explainer & Foundry Monitoring Connection

## What Is Hydra DB?

Hydra DB is a **persistent memory layer for LLM agents**. It replaces standard RAG (Retrieval-Augmented Generation) — which stores facts as isolated text chunks in a vector database — with a system that is simultaneously:

- **Semantic** — vector embeddings for fuzzy similarity search
- **Relational** — a knowledge graph with typed, directed edges
- **Temporal** — append-only, git-style versioned state transitions

### The Core Problem It Solves

Standard RAG treats memory as a flat pile of text chunks. You embed them, you search by cosine similarity. Two critical failure modes:

**1. Semantic Fragmentation**
A user's dietary preference, their reason for changing it, their job history, and their medical context might each be in separate chunks with no embedding-level proximity to each other. But for a health monitoring agent, the *connection* between those facts is the answer — not any individual fact in isolation.

**2. Temporal Stagnation**
Vector stores cannot distinguish between "I live in NYC" (2022) and "I live in London" (2024). They either retrieve both (confusing), overwrite the old one (losing history), or surface the wrong one depending on which chunk scores higher. There is no concept of "which is current?"

Hydra DB's answer: treat memory as an **ontological substrate** — a typed graph of entities and relationships — layered on top of a vector store, with every state change recorded as a new immutable edge rather than an overwrite.

---

## The Full Architecture

### Ingestion Pipeline

```
Raw Conversation / Event Stream
[s1, s2, s3, ... sN]   (session segments)
        │
        ▼
┌───────────────────────────────────────────┐
│   SLIDING WINDOW ENRICHMENT  f_θ(si | Wi) │
│                                           │
│  Wi = context window around segment si    │
│       (looks back h_prev, forward h_next) │
│                                           │
│  Two operations on each segment:          │
│  1. Entity Resolution (T_res)             │
│     "he" → "Alice"                        │
│     "the project" → "project-phoenix-v2"  │
│     "that framework" → "React"            │
│  2. Preference Mapping (P_map)            │
│     Extract implicit constraints &        │
│     decision signals from context         │
│                                           │
│  Output: self-contained enriched chunk c'i│
│  "The user (Marine Biologist) moved       │
│   to the office."                         │
└───────────────────────────────────────────┘
        │
        ▼
┌───────────────────────────────────────────┐
│   DUAL WRITE  (atomic, every chunk)       │
└──────────────┬────────────────────────────┘
               │
      ┌────────┴──────────┐
      ▼                   ▼
┌──────────────┐   ┌──────────────────────────────────────┐
│ VECTOR STORE │   │   TEMPORAL KNOWLEDGE GRAPH           │
│              │   │   (Append-Only Multigraph G)          │
│ Per chunk,   │   │                                      │
│ 3 vectors:   │   │  Each relationship is an EDGE tuple: │
│              │   │  e_k = (relation, t_commit,           │
│ v_content    │   │         t_valid, context_meta)        │
│  (raw text   │   │                                      │
│   embedding) │   │  Example:                            │
│              │   │  Alice ──LIVES_IN──> London           │
│ v_sparse     │   │    committed: 2024-03-01              │
│  (BM25 for   │   │    valid_from: "since Meta job"       │
│   exact IDs, │   │                                      │
│   usernames) │   │  Old edges NEVER deleted.            │
│              │   │  New state = new edge appended.      │
│ v_latent     │   │  Identical semantics to git commits. │
│  (inferred   │   │                                      │
│   semantics/ │   │  Node types:                         │
│   context    │   │    Person, Service, Dataset,         │
│   from the   │   │    Decision, Preference, Event       │
│   enrichment)│   │                                      │
└──────┬───────┘   │  Edge types:                         │
       │           │    LIVES_IN, DEPENDS_ON, PREFERS,    │
       │           │    CAUSED_BY, MODIFIED_BY,           │
       │           │    BLOCKED_BY, WORKS_AT, REJECTED    │
       └─────┬─────┴──────────────────────────────────────┘
             │
             │  Each chunk is pre-linked to its entity refs
             │  at ingest time — not extracted at query time
             ▼
┌───────────────────────────────────┐
│   ENTITY INDEX                    │
│   chunk_id → [entity_ids]         │
│   Built during ingestion          │
└───────────────────────────────────┘
```

### Retrieval Pipeline

```
User Query  q
"Why is the auth service slow since last week?"
        │
        ▼
┌───────────────────────────────────────────┐
│  ADAPTIVE QUERY EXPANSION  Φ(q)           │
│  LLM generates N reformulations:          │
│  q1: "auth service latency increase"      │
│  q2: "authentication errors last 7 days"  │
│  q3: "auth-service dependencies changed"  │
│  All run in PARALLEL against retrieval    │
└───────────────┬───────────────────────────┘
                │
      ┌─────────┴─────────┐
      ▼                   ▼
┌──────────────┐   ┌──────────────────────────────┐
│ HYBRID       │   │  GRAPH ENTITY SEARCH          │
│ VECTOR SEARCH│   │                               │
│              │   │  Extract entities from q:     │
│  Score =     │   │  → "auth-service"             │
│  x·sim(q,    │   │                               │
│    v_content)│   │  Bounded path traversal:      │
│  +y·sim(q,   │   │  auth-service                 │
│    v_latent) │   │    ──DEPENDS_ON──> user-db    │
│  +α·BM25(q,  │   │    ──MODIFIED_BY──> migration │
│    v_sparse) │   │    ──CAUSED_BY──> alice        │
│              │   │    ──schema-change-ticket      │
│  C_vs        │   │                               │
│  candidates  │   │  C_graph candidates           │
└──────┬───────┘   └──────────────┬───────────────┘
       │                          │
       ▼                          │
┌───────────────────────────────┐ │
│  CHUNK-LEVEL GRAPH EXPANSION  │ │
│                               │ │
│  For each chunk in C_vs:      │ │
│  → look up its entity refs    │ │
│  → explore graph neighbors    │ │
│    up to depth n              │ │
│  → surface related context    │ │
│    that wasn't in vector hit  │ │
│                               │ │
│  C_expansion candidates       │ │
└──────┬────────────────────────┘ │
       │                          │
       ▼                          │
┌───────────────────────────────────────────┐
│  TRIPLE-TIER RERANKING + FUSION           │
│                                           │
│  Stream 1: Vector chunks  C_vs            │
│    score = γ·semantic + (1-γ)·lexical     │
│    then: β·raw_score + (1-β)·rerank_score │
│                                           │
│  Stream 2: Expansion chunks C_expansion   │
│    merged onto their parent C_vs chunks   │
│                                           │
│  Stream 3: Graph paths C_graph            │
│    cross-encoder reranked                 │
│                                           │
│  C_final = TopK1(C_vs ⊕ C_expansion)     │
│          ∪ TopK2(C_graph)                 │
└───────────────────┬───────────────────────┘
                    ▼
          ┌──────────────────┐
          │  RETRIEVED       │
          │  CONTEXT WINDOW  │
          │  (temporal +     │
          │   relational +   │
          │   semantic)      │
          └────────┬─────────┘
                   ▼
            LLM generates answer
```

### The Temporal Graph in Detail

The key data structure is the **temporal multigraph**. Every relationship is not a single edge but a time-ordered sequence of edges:

```
E(u, v) = set of all edges between entities u and v

Each edge e_k in E(u, v):
  r_k        — semantic relation type (located_in, prefers, works_at)
  t_commit   — when this fact was ingested (wall clock)
  t_valid    — when this fact is true in the real world ("in 2022", "since March")
  C_meta     — context: sentiment, reasoning, situational factors
```

Current state of a relationship = the most recent edge where `t_valid <= now`.

This means you can query:
- "Where does Alice live **now**?" → latest `LIVES_IN` edge
- "Where did Alice live **in 2022**?" → filter edges where `t_valid` covers 2022
- "**Why** did Alice move?" → the `C_meta` field on the transition edge

---

## How This Enables Palantir Foundry-Style Monitoring

### What Foundry Does

Foundry ingests operational data from an enterprise: pipeline runs, dataset updates, user actions, schema changes, service health, audit logs. It lets analysts and operators query across all of it to understand what is happening and why.

The fundamental challenge is identical to what Hydra DB solves in conversation memory:

| Memory problem | Monitoring problem |
|---|---|
| "He moved to London" — who is "he"? | "The pipeline failed" — which pipeline? Which run? |
| User preference changed — old or new? | Dataset schema changed — old schema or new? |
| Why did the user switch jobs? | Why did this service start throwing 503s? |
| Relate dietary preference to medical history | Relate a dashboard error to an upstream schema change |

### The Mapping

| Hydra DB Concept | Foundry Monitoring Equivalent |
|---|---|
| Conversation session | A pipeline run, a deploy event, a batch of logs |
| Entity nodes | Services, datasets, pipelines, users, schemas, tickets |
| `DEPENDS_ON` edge | Dataset lineage, pipeline dependency |
| `MODIFIED_BY` edge | Schema change, config update |
| `CAUSED_BY` edge | Root cause link |
| `BLOCKED_BY` edge | Incident blocker |
| Temporal append-only | Schema v3 replaces v2 — both preserved with timestamps |
| Entity resolution | "the pipeline" in a log → `etl-customer-churn-v4` |
| Multi-hop traversal | Root cause analysis |
| Preference accumulation | Pattern inference: "Friday deploys cause downstream failures" |

### Root Cause Analysis: A Concrete Example

Alert fires: *"customer-dashboard is showing stale data."*

**Standard monitoring (today):**
- Dashboard dataset hasn't updated in 6 hours
- Manual log grep to find failed pipeline run
- Manual Slack search for recent deploys
- 2+ hours of detective work

**With Hydra DB applied to Foundry:**

Query: *"Why is customer-dashboard stale?"*

Graph traversal:
```
customer-dashboard
  ──READS_FROM──> customer-features-dataset
  ──PRODUCED_BY──> feature-pipeline-v3
  ──DEPENDS_ON──> raw-events-db
  ──SCHEMA_CHANGED_BY──> migration-PR-447  (t_valid: 2024-03-20T14:32Z)
  ──MERGED_BY──> alice
  ──CAUSED_BY──> ticket-ENG-2091
```

The system surfaces: *"The pipeline broke because migration PR-447 changed the `event_type` column from varchar to int 6 hours ago, which feature-pipeline-v3 has not been updated to handle."*

Zero manual tracing.

### What Becomes Possible

1. **Temporal causality queries** — "What changed in the 2 hours before this incident?" → filter all `MODIFIED_BY` and `DEPLOYED` edges in time window, traverse to affected downstream nodes

2. **Impact analysis** — "If I change this schema, what breaks?" → reverse traversal of `DEPENDS_ON` edges to find all downstream consumers

3. **Pattern inference** — "Why does this pipeline fail every Friday?" → graph-derived conclusion from edge pattern: `user:bob ──DEPLOYS──> service-X ──CAUSES_FAILURE──> pipeline-Y` appears on Fridays in the temporal record

4. **Knowledge updates with history** — Dataset gets re-partitioned. Old schema edge stays. New schema edge added. Agent can answer both "what is the current schema?" and "what was the schema when this run failed 3 weeks ago?"

5. **Natural language ops** — Instead of writing SQL against log tables, an operator asks: "Has the auth service ever been slow before, and what was the cause?" The agent traverses the temporal graph across all historical incidents and synthesizes a response.

### The Fundamental Shift

| Current monitoring | Hydra-style monitoring |
|---|---|
| Alert when metric > threshold | Understand *why* a threshold was crossed |
| Dashboard shows current state | Temporal graph shows the *changelog* of your system |
| Logs are a flat text dump | Logs are structured entity-relationship events |
| Root cause = manual investigation | Root cause = multi-hop graph traversal |
| "Something is broken" | "Here is the exact causal chain, with timestamps and owners" |

The key insight: **Foundry already has all the raw data.** Pipeline lineage, dataset dependencies, user actions, schema versions — it's all there. What Hydra DB adds is the memory architecture that lets an LLM agent reason over that data relationally and temporally, rather than treating it as a flat search problem.
