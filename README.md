# hydra-foundry

An operational intelligence system for data platforms. Ingests raw operational events — deploys, schema changes, pipeline runs, incidents — enriches them with LLM-extracted structure, and answers natural-language questions about what happened and why.

## How It Works

Each event flows through a three-stage pipeline:

**1. Enrichment** — Claude Haiku reads the raw log and produces two representations:
- `enriched_text`: a cleaned, factual summary (stored as a dense vector in ChromaDB)
- `inferred_context`: a latent interpretation of what the event *implies* for the system (stored as a separate embedding)

It also extracts named entities (services, users, datasets, pipelines, tickets) and the relationships between them, which are written as nodes and edges into a SQLite knowledge graph.

**2. Hybrid Retrieval** — When a question arrives, the system expands it into multiple variants (Claude Haiku), then searches across three parallel indexes:
- `chunks_content` vectors (weight 0.5)
- `chunks_latent` vectors (weight 0.3)
- BM25 full-text index (weight 0.2) — catches exact token matches like pipeline IDs and error codes that dense embeddings miss

Results are fused via Reciprocal Rank Fusion, then augmented with a graph BFS traversal (depth 2) to surface causal paths between entities.

**3. Synthesis** — Claude Sonnet receives the retrieved event chunks and graph paths and writes a grounded, causal answer. It is instructed to walk through causal chains explicitly and cite specific entities and timestamps.

```
raw event log
      │
      ▼
  Claude Haiku ──► enriched_text ──► ChromaDB (content vectors)
                ──► inferred_context ──► ChromaDB (latent vectors)
                ──► entities + relationships ──► SQLite graph
      │
  (query time)
      │
      ▼
  query expansion (Haiku) ──► hybrid search (ChromaDB × 2 + BM25)
                           ──► graph BFS (SQLite + NetworkX)
                                        │
                                        ▼
                               Claude Sonnet ──► answer
```

## Storage

| Store | Contents | Purpose |
|---|---|---|
| ChromaDB (`chunks_content`) | enriched_text embeddings | Semantic similarity on factual summaries |
| ChromaDB (`chunks_latent`) | inferred_context embeddings | Similarity on implied meaning / risk |
| SQLite (`entities`, `edges`) | knowledge graph | Causal chain traversal |
| In-memory BM25 | raw event text | Exact token matching (IDs, error codes) |

## Setup

```bash
cd hydra-foundry
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# add your ANTHROPIC_API_KEY to .env
```

Requirements: `anthropic`, `chromadb`, `rank-bm25`, `networkx`, `fastapi`, `uvicorn`, `pydantic`, `python-dotenv`

## Models

| Role | Model |
|---|---|
| Enrichment & query expansion | `claude-haiku-4-5-20251001` |
| Final answer synthesis | `claude-sonnet-4-6` |

## Demo Walkthrough

The demo below ingests 5 events from a real incident scenario — alice deploys a schema migration that breaks a downstream pipeline and causes the customer dashboard to go stale — then runs 4 natural-language queries against the system.

### Phase 1 — Ingestion

Each event is processed individually. The system shows the raw log, the exact prompt sent to the LLM, and what gets written to storage.

**Event 1: Deploy** (`14:00`)
```
RAW LOG:
  Service user-db deployed version 2.4.1 by alice at 14:00.
  Environment: production. Change: migrated event_type column
  from varchar(255) to integer for performance. Ticket: ENG-2091.

LLM RESPONSE — what gets stored:

  enriched_text  (→ chunks_content embedding):
  Service user-db version 2.4.1 was deployed to production by alice
  at 14:00. The deployment modified the event_type column schema
  from varchar(255) to integer to improve performance.
  This change is tracked under ticket ENG-2091.

  inferred_context (→ chunks_latent embedding):
  A schema migration on a production database service could break
  downstream queries or applications expecting string event types,
  requiring immediate validation of dependent consumers
  and potential rollback readiness.

  entities extracted → written to SQLite + graph nodes:
      service:user-db     service
      user:alice          user
      ticket:eng-2091     ticket

  relationships → written as graph edges (append-only):
    service:user-db   --DEPLOYED_BY-->   user:alice
      context: "deployed by alice"
    service:user-db   --SCHEMA_CHANGED_BY-->   ticket:eng-2091
      context: "migrated event_type column from varchar(255) to integer. Ticket: ENG-2091"
```

**Event 3: Pipeline failure** (`14:15`)
```
RAW LOG:
  Pipeline etl-feature-pipeline-v3 FAILED at 14:15. Duration: 45000ms.
  Triggered by scheduler. Input datasets: raw-events-db.
  Output datasets: customer-features.
  Error: ClassCastException: cannot cast java.lang.Integer to
  java.lang.String on column event_type at row 1042.

  inferred_context (→ chunks_latent embedding):
  The pipeline is incompatible with the schema change deployed 20
  minutes earlier (event_type column migrated from varchar to integer);
  the ETL code still expects string values and will continue failing on
  all retry attempts until the pipeline logic is updated.
```

**Event 5: Incident** (`14:25`)
```
RAW LOG:
  Incident INC-0441: customer-dashboard is showing data from 6+ hours ago.
  Dashboard reads from customer-features dataset, which is produced by
  etl-feature-pipeline-v3. Pipeline has not completed successfully since
  14:00. Severity: high. Reported by bob at 14:25.
```

**Ingestion summary:**
```
  Chunks stored:          4
  Entities in graph:      11
  Edges in graph:         18

  All entities:
    service:user-db                               (service)
    user:alice                                    (user)
    ticket:eng-2091                               (ticket)
    dataset:raw-events-db                         (dataset)
    schema:raw-events-db-v4                       (schema)
    schema:raw-events-db-v3                       (schema)
    pipeline:etl-feature-pipeline-v3              (pipeline)
    dataset:customer-features                     (dataset)
    incident:inc-0441                             (incident)
    service:customer-dashboard                    (service)
    user:bob                                      (user)
```

---

### Phase 2 — Queries

#### Query 1: "Why is the customer dashboard showing stale data?"

**Step 1 — Query expansion:**
```
  [original]  Why is the customer dashboard showing stale data?
  [variant 1]  What is causing the customer dashboard to display outdated information?
  [variant 2]  When did the customer dashboard stop refreshing with current data?
  [variant 3]  What recent changes preceded the customer dashboard displaying cached or delayed data?
```

**Step 2 — Hybrid search results:**
```
  Top 3 vector results (threshold: raw_sim >= 0.2):
    [rrf 4.000 | raw_sim 0.676] Incident INC-0441 reported at 14:25: the customer-dashboard...
    [rrf 1.459 | raw_sim 0.350] Service user-db version 2.4.1 was deployed to production by alice...
    [rrf 0.952 | raw_sim 0.308] Schema change recorded on dataset raw-events-db at 14:10...
```

**Step 3 — Graph paths found:**
```
  • pipeline:etl-feature-pipeline-v3 --READS_FROM--> dataset:raw-events-db
  • pipeline:etl-feature-pipeline-v3 --FAILED_BECAUSE_OF--> dataset:raw-events-db
    | "ClassCastException: cannot cast java.lang.Integer to java.lang.String"
  • dataset:raw-events-db --SCHEMA_CHANGED_BY--> user:alice
  • service:customer-dashboard --READS_FROM--> dataset:customer-features
  • pipeline:etl-feature-pipeline-v3 --PRODUCED_BY--> dataset:customer-features
```

**Answer (Claude Sonnet):**
```
## Root Cause Analysis: Customer Dashboard Stale Data

The causal chain is as follows:

1. 14:00 — Alice deployed user-db version 2.4.1 (ticket ENG-2091), which changed
   the event_type column in raw-events-db from varchar(255) to integer.
2. 14:10 — The schema change was recorded on raw-events-db (v3 → v4).
3. 14:00 onwards — etl-feature-pipeline-v3, which reads from raw-events-db, began
   failing with ClassCastException: cannot cast java.lang.Integer to java.lang.String
   on column event_type. The pipeline expects event_type to be a string.
4. As a result — etl-feature-pipeline-v3 has not successfully produced any updates
   to the customer-features dataset since 14:00.
5. 14:25 — Incident INC-0441 raised: customer-dashboard reads from customer-features,
   which has not been refreshed, causing it to display data that is 6+ hours stale.

## Recommended Action

The pipeline etl-feature-pipeline-v3 must be updated to handle event_type as an
integer (or a compatibility fix applied to raw-events-db), coordinated with Alice
and tracked under ENG-2091. Once the pipeline completes successfully, customer-features
will refresh and the dashboard will display current data.
```

---

#### Query 2: "What did alice change recently?"

```
## Answer

Alice made two related changes on 2026-04-05 under ticket ENG-2091:

1. 14:00 — Deployed user-db version 2.4.1 to production, which included a schema
   migration of the event_type column from varchar(255) to integer for performance.
2. 14:10 — A schema change was formally recorded on dataset raw-events-db: column
   event_type changed from varchar(255) to integer (schema version v3 → v4).

These changes are causally linked to Incident INC-0441, where etl-feature-pipeline-v3
began failing with a ClassCastException on the event_type column, ultimately causing
customer-dashboard to display stale data.
```

---

## Architecture Notes

- **Dual embeddings per event**: The `inferred_context` embedding captures latent risk and implication, not just facts. This lets the system retrieve events that are *semantically relevant* to a query even when the surface text doesn't match — e.g., finding a deploy as the upstream cause of an unrelated-looking pipeline failure.
- **BM25 as a recall safety net**: Dense vectors struggle with exact IDs (pipeline names, error codes, ticket numbers). BM25 catches these cases and its results are fused into the final ranking.
- **Graph for causality**: Vector search finds relevant events; the knowledge graph traversal surfaces *why* they're connected. The two are complementary — neither alone gives you both recall and causal reasoning.
- **Append-only edges**: Graph edges record `t_commit` (when the fact was written) and `t_valid` (when it was true), enabling point-in-time queries.

## Demo

you can checkout ![output logs](/output.md) to see the logs of the demo.