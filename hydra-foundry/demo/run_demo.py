"""
End-to-end demo with full logging of every step.

First run  — ingests events, saves reference_time to data/demo_meta.json.
Second run — skips ingestion, uses stored data directly.

Run:
  cd hydra-foundry
  python demo/run_demo.py
"""

import sys
import os
import json
import shutil
import textwrap
from datetime import datetime, timedelta
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.schemas import RawEvent
from ingestion.enricher import enrich_segment, SYSTEM_PROMPT as ENRICHMENT_SYSTEM, USER_TEMPLATE as ENRICHMENT_USER_TEMPLATE
from ingestion.dual_writer import DualWriter
from retrieval.query_expander import expand_query, extract_temporal_intent
from retrieval.hybrid_search import hybrid_search
from retrieval.graph_search import graph_augmented_search
from retrieval.answer_generator import generate_answer
from storage.vector_store import VectorStore
from storage.graph_store import GraphStore
from storage.bm25_index import BM25Index
import config


# ── Colour helpers ─────────────────────────────────────────────────────────

BOLD   = "\033[1m"
GREEN  = "\033[92m"
CYAN   = "\033[96m"
YELLOW = "\033[93m"
MAGENTA= "\033[95m"
RED    = "\033[91m"
RESET  = "\033[0m"
DIM    = "\033[2m"
BLUE   = "\033[94m"

W = 70   # wrap width for long text blocks

def section(title: str):
    bar = "═" * W
    print(f"\n{BOLD}{bar}{RESET}")
    print(f"{BOLD}  {title}{RESET}")
    print(f"{BOLD}{bar}{RESET}\n")

def block(label: str, text: str, colour: str = DIM):
    """Print a labelled indented block."""
    print(f"{CYAN}{label}{RESET}")
    for line in text.strip().split("\n"):
        wrapped = textwrap.fill(line, width=W - 4, subsequent_indent="      ")
        print(f"  {colour}{wrapped}{RESET}")
    print()

def kv(key: str, value: str, colour: str = ""):
    print(f"  {BOLD}{key:<22}{RESET} {colour}{value}{RESET}")

def rule(char: str = "─"):
    print(f"{DIM}{char * W}{RESET}")


# ── Persistence helpers ────────────────────────────────────────────────────

META_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "demo_meta.json")

def _load_meta() -> Optional[dict]:
    if os.path.exists(META_PATH):
        with open(META_PATH) as f:
            return json.load(f)
    return None

def _save_meta(reference_time: datetime):
    os.makedirs(os.path.dirname(META_PATH), exist_ok=True)
    with open(META_PATH, "w") as f:
        json.dump({"reference_time": reference_time.isoformat()}, f)


def _build_events(ref: datetime) -> list[RawEvent]:
    """
    Build a set of events relative to ref (the "now" of the demo).

    Timeline:
      T-3h00  bob deploys reporting-service v1.2.0  (routine)
      T-2h30  etl-reporting-pipeline succeeds       (routine)
      T-1h30  payment-gateway starts returning 502s (failure)
      T-1h20  oncall begins investigating            (notable)
      T-1h05  payment-gateway incident resolved      (notable)
      T-0h45  alice deploys schema migration         (schema change)
      T-0h35  schema change recorded in catalog      (schema change)
      T-0h30  etl-feature-pipeline fails — cast error(failure)
      T-0h25  etl-feature-pipeline fails again       (failure)
      T-0h20  customer-dashboard stale data incident (critical)
      T-0h10  bob opens hotfix PR for schema compat  (notable)
    """
    sid = "session-demo"
    return [
        RawEvent(
            event_id="e1",
            session_id=sid,
            timestamp=ref - timedelta(hours=3),
            event_type="deploy",
            source="github",
            raw_text=(
                "Service reporting-service deployed version 1.2.0 by bob at "
                + (ref - timedelta(hours=3)).strftime("%H:%M") + ". "
                "Environment: production. Change: upgraded charting library to v4. "
                "No schema changes. All health checks passed."
            ),
        ),
        RawEvent(
            event_id="e2",
            session_id=sid,
            timestamp=ref - timedelta(hours=2, minutes=30),
            event_type="pipeline_run",
            source="foundry-pipelines",
            raw_text=(
                "Pipeline etl-reporting-pipeline SUCCESS at "
                + (ref - timedelta(hours=2, minutes=30)).strftime("%H:%M") + ". "
                "Duration: 34000ms. Input: raw-events-db. Output: reporting-summary. "
                "Rows written: 1204820."
            ),
        ),
        RawEvent(
            event_id="e3",
            session_id=sid,
            timestamp=ref - timedelta(hours=1, minutes=30),
            event_type="incident",
            source="monitoring",
            raw_text=(
                "payment-gateway is returning HTTP 502 errors at "
                + (ref - timedelta(hours=1, minutes=30)).strftime("%H:%M") + ". "
                "Error rate: 18%. Affected endpoints: /api/checkout, /api/confirm. "
                "Severity: high. Auto-paged oncall engineer carol."
            ),
        ),
        RawEvent(
            event_id="e4",
            session_id=sid,
            timestamp=ref - timedelta(hours=1, minutes=20),
            event_type="incident",
            source="monitoring",
            raw_text=(
                "carol investigating payment-gateway 502s at "
                + (ref - timedelta(hours=1, minutes=20)).strftime("%H:%M") + ". "
                "Root cause identified: upstream redis-cache cluster failover "
                "caused connection pool exhaustion in payment-gateway."
            ),
        ),
        RawEvent(
            event_id="e5",
            session_id=sid,
            timestamp=ref - timedelta(hours=1, minutes=5),
            event_type="incident",
            source="monitoring",
            raw_text=(
                "payment-gateway incident resolved at "
                + (ref - timedelta(hours=1, minutes=5)).strftime("%H:%M") + ". "
                "redis-cache failover completed, connection pool recovered. "
                "Error rate back to 0%. Incident duration: 25 minutes."
            ),
        ),
        RawEvent(
            event_id="e6",
            session_id=sid,
            timestamp=ref - timedelta(minutes=45),
            event_type="deploy",
            source="github",
            raw_text=(
                "Service user-db deployed version 2.4.1 by alice at "
                + (ref - timedelta(minutes=45)).strftime("%H:%M") + ". "
                "Environment: production. "
                "Change: migrated event_type column from varchar(255) to integer for performance. "
                "Ticket: ENG-2091."
            ),
            metadata={"service": "user-db", "version": "2.4.1", "user": "alice"},
        ),
        RawEvent(
            event_id="e7",
            session_id=sid,
            timestamp=ref - timedelta(minutes=35),
            event_type="schema_change",
            source="data-catalog",
            raw_text=(
                "Schema change recorded on dataset raw-events-db at "
                + (ref - timedelta(minutes=35)).strftime("%H:%M") + ": "
                "column event_type type changed from varchar(255) to integer. "
                "Changed by alice. Ticket: ENG-2091. "
                "Previous schema version: v3. New version: v4."
            ),
            metadata={"dataset": "raw-events-db", "user": "alice", "ticket": "ENG-2091"},
        ),
        RawEvent(
            event_id="e8",
            session_id=sid,
            timestamp=ref - timedelta(minutes=30),
            event_type="pipeline_run",
            source="foundry-pipelines",
            raw_text=(
                "Pipeline etl-feature-pipeline-v3 FAILED at "
                + (ref - timedelta(minutes=30)).strftime("%H:%M") + ". Duration: 45000ms. "
                "Triggered by scheduler. "
                "Input datasets: raw-events-db. Output datasets: customer-features. "
                "Error: ClassCastException: cannot cast java.lang.Integer to java.lang.String "
                "on column event_type at row 1042."
            ),
            metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed"},
        ),
        RawEvent(
            event_id="e9",
            session_id=sid,
            timestamp=ref - timedelta(minutes=25),
            event_type="pipeline_run",
            source="foundry-pipelines",
            raw_text=(
                "Pipeline etl-feature-pipeline-v3 FAILED again at "
                + (ref - timedelta(minutes=25)).strftime("%H:%M") + " (retry #1). "
                "Same ClassCastException on column event_type from raw-events-db. "
                "Retry scheduled in 15 minutes."
            ),
            metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed", "retry": 1},
        ),
        RawEvent(
            event_id="e10",
            session_id=sid,
            timestamp=ref - timedelta(minutes=20),
            event_type="incident",
            source="monitoring",
            raw_text=(
                "Incident INC-0441: customer-dashboard is showing data from 6+ hours ago at "
                + (ref - timedelta(minutes=20)).strftime("%H:%M") + ". "
                "Dashboard reads from customer-features dataset, which is produced by "
                "etl-feature-pipeline-v3. Pipeline has not completed successfully since alice's deploy. "
                "Severity: high. Reported by bob."
            ),
            metadata={"entity": "customer-dashboard", "severity": "high", "reporter": "bob"},
        ),
        RawEvent(
            event_id="e11",
            session_id=sid,
            timestamp=ref - timedelta(minutes=10),
            event_type="deploy",
            source="github",
            raw_text=(
                "bob opened PR #4412 at "
                + (ref - timedelta(minutes=10)).strftime("%H:%M") + ": "
                "hotfix for etl-feature-pipeline-v3 schema compatibility. "
                "Change: cast event_type column to string before processing "
                "to handle raw-events-db v4 schema. Ticket: ENG-2091."
            ),
            metadata={"pr": "4412", "user": "bob", "ticket": "ENG-2091"},
        ),
    ]


# ── Queries ────────────────────────────────────────────────────────────────

QUERIES = [
    # Standard queries
    "Why is the customer dashboard showing stale data?",
    "What did alice change recently?",
    "Which pipelines failed and what caused them?",
    # Temporal queries — these exercise the new filtering
    "What were the most significant things that happened in the past 1 hour?",
    "What happened in the past 2 hours?",
    # Out-of-scope query — nothing in our logs relates to this
    "What is the best recipe for chocolate chip cookies?",
]


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    meta = _load_meta()

    # Decide up front whether to wipe — before opening any store.
    # Opening ChromaDB acquires an internal SQLite lock; if we wipe
    # the directory while a client is open we get a readonly-database error.
    needs_ingest = True
    if meta and os.path.exists(config.SQLITE_DB_PATH):
        # Peek at SQLite directly without loading NetworkX to check chunk count
        import sqlite3 as _sqlite3
        try:
            _c = _sqlite3.connect(config.SQLITE_DB_PATH)
            row = _c.execute(
                "SELECT COUNT(DISTINCT chunk_id) FROM chunk_entities"
            ).fetchone()
            _c.close()
            if row and row[0] > 0:
                needs_ingest = False
        except Exception:
            pass

    if needs_ingest:
        # Wipe before opening any store
        for path in [config.CHROMA_PERSIST_PATH, config.SQLITE_DB_PATH]:
            if os.path.exists(path):
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
        if os.path.exists(META_PATH):
            os.remove(META_PATH)
        os.makedirs(config.CHROMA_PERSIST_PATH, exist_ok=True)
        os.makedirs(os.path.dirname(config.SQLITE_DB_PATH), exist_ok=True)

    # Now open the stores exactly once
    vector_store = VectorStore()
    graph_store  = GraphStore()
    bm25         = BM25Index()
    writer       = DualWriter(vector_store, graph_store, bm25)

    if not needs_ingest:
        reference_time = datetime.fromisoformat(meta["reference_time"])
        graph_stats = graph_store.stats()
        section("DEMO — REUSING PERSISTED DATA  (skipping ingestion)")
        print(
            f"  Found existing data from {reference_time.strftime('%Y-%m-%d %H:%M')} UTC.\n"
            f"  {GREEN}Chunks:{RESET}   {graph_stats['chunks']}\n"
            f"  {GREEN}Entities:{RESET} {graph_stats['entities']}\n"
            f"  {GREEN}Edges:{RESET}    {graph_stats['edges']}\n"
        )
        existing = vector_store.get_all_chunk_ids_and_texts()
        if existing:
            bm25.rebuild(existing)
            print(f"  {DIM}BM25 rebuilt with {len(existing)} chunks.{RESET}\n")
    else:
        reference_time = datetime.utcnow()
        events = _build_events(reference_time)

        section(f"PHASE 1 — INGESTION  ({len(events)} events)")
        print(
            "  Scenario: two separate incidents across a 3-hour window.\n"
            "  • T-3h  to T-1h:  bob deploys reporting-service; payment-gateway 502 incident\n"
            "  • T-45m to T-10m: alice's schema migration breaks etl-feature-pipeline-v3;\n"
            "                    customer-dashboard goes stale; bob opens hotfix PR\n"
        )

        session_buffer: list[RawEvent] = []

        for i, event in enumerate(events):
            rule("═")
            mins_ago = int((reference_time - event.timestamp).total_seconds() / 60)
            print(f"\n{YELLOW}{BOLD}  EVENT {i+1}/{len(events)}  [{event.event_type.upper()}]  "
                  f"T-{mins_ago}min{RESET}\n")

            block("RAW LOG:", event.raw_text, colour=YELLOW)

            context_window = session_buffer[-3:]
            context_str = "\n".join(
                f"    [{e.timestamp.strftime('%H:%M')}] [{e.event_type}] {e.raw_text}"
                for e in context_window
            ) or "    (no prior context)"

            user_msg = ENRICHMENT_USER_TEMPLATE.format(
                context=context_str,
                event_type=event.event_type,
                raw_text=event.raw_text,
            )

            print(f"{CYAN}ENRICHMENT PROMPT SENT TO LLM ({config.ENRICHMENT_MODEL}):{RESET}")
            print(f"  {DIM}[SYSTEM] {ENRICHMENT_SYSTEM[:120].strip()}...{RESET}")
            print(f"  {DIM}[USER]{RESET}")
            for line in user_msg.strip().split("\n"):
                print(f"    {DIM}{line}{RESET}")
            print()

            print(f"  {DIM}→ calling {config.ENRICHMENT_MODEL}...{RESET}")
            chunk = enrich_segment(event, context_window)
            session_buffer.append(event)

            print(f"\n{CYAN}LLM RESPONSE — what gets stored:{RESET}")
            sev_colour = RED if chunk.severity >= 0.7 else (YELLOW if chunk.severity >= 0.4 else GREEN)
            kv("  severity:", f"{chunk.severity:.2f}", colour=sev_colour)
            print()
            block("  enriched_text  (→ chunks_content embedding):", chunk.enriched_text, colour="")
            block("  inferred_context (→ chunks_latent embedding):", chunk.inferred_context, colour=MAGENTA)

            if chunk.entities:
                print(f"{CYAN}  entities extracted → written to SQLite + graph nodes:{RESET}")
                for e in chunk.entities:
                    kv(f"    {e.entity_id}", e.entity_type)

            if chunk.relationships:
                print(f"\n{CYAN}  relationships → written as graph edges (append-only):{RESET}")
                for r in chunk.relationships:
                    t_str = f"  (valid: {r.t_valid})" if r.t_valid else ""
                    print(f"    {GREEN}{r.from_entity_id}{RESET}"
                          f"  --{BOLD}{r.relation}{RESET}-->"
                          f"  {GREEN}{r.to_entity_id}{RESET}{DIM}{t_str}{RESET}")
                    print(f"      {DIM}context: \"{r.context[:80]}\"{RESET}")

            writer.write(chunk)
            print()

        stats = graph_store.stats()
        rule("═")
        print(f"\n{GREEN}{BOLD}  Ingestion complete.{RESET}")
        kv("Chunks stored:", str(stats["chunks"]))
        kv("Entities in graph:", str(stats["entities"]))
        kv("Edges in graph:", str(stats["edges"]))
        print(f"\n  {DIM}All entities:{RESET}")
        for entity in graph_store.get_all_entities():
            print(f"    {DIM}{entity['entity_id']:<45} ({entity['entity_type']}){RESET}")

        _save_meta(reference_time)
        print(f"\n  {DIM}Saved reference_time={reference_time.isoformat()} to {META_PATH}{RESET}")
        print(f"  {DIM}Next run will skip ingestion and reuse this data.{RESET}")

    # ══════════════════════════════════════════════════════════════════════
    #  PHASE 2 — QUERIES
    # ══════════════════════════════════════════════════════════════════════
    section("PHASE 2 — QUERIES")

    for qi, question in enumerate(QUERIES):
        rule("═")
        is_oos = question.startswith("What is the best recipe")
        tag = f"  {RED}[OUT-OF-SCOPE]{RESET}" if is_oos else ""
        print(f"\n{BOLD}{BLUE}  QUERY {qi+1}/{len(QUERIES)}{RESET}{tag}")
        print(f"\n  {BOLD}\"{question}\"{RESET}\n")

        # ── Temporal intent ────────────────────────────────────────────
        time_cutoff, severity_boost = extract_temporal_intent(
            question, reference_time=reference_time
        )
        if time_cutoff is not None or severity_boost:
            print(f"{CYAN}STEP 0 — TEMPORAL INTENT:{RESET}")
            cutoff_str = time_cutoff.strftime("%H:%M:%S UTC") if time_cutoff else "none"
            print(f"  {DIM}time_cutoff:     {cutoff_str}{RESET}")
            print(f"  {DIM}severity_boost:  {severity_boost}{RESET}\n")

        # ── 2a. Query expansion ────────────────────────────────────────
        print(f"{CYAN}STEP 1 — QUERY EXPANSION  ({config.QUERY_MODEL}):{RESET}")
        print(f"  {DIM}Original query sent to LLM with instruction to rephrase it 3 ways.{RESET}\n")
        queries = expand_query(question)
        for j, q in enumerate(queries):
            label = "original" if j == 0 else f"variant {j}"
            print(f"  {DIM}[{label}]{RESET} {q}")
        print()

        # ── 2b. Hybrid vector + BM25 search ───────────────────────────
        print(f"{CYAN}STEP 2 — HYBRID SEARCH (ChromaDB × 2 + BM25):{RESET}")
        if time_cutoff:
            mins = int((reference_time - time_cutoff).total_seconds() / 60)
            print(f"  {YELLOW}⏱  time filter active: only chunks from the past {mins} minutes{RESET}")
        if severity_boost:
            print(f"  {YELLOW}⬆  severity boost active: high-severity chunks ranked higher{RESET}")
        print(f"  {DIM}Each of the {len(queries)} queries is embedded and searched against:{RESET}")
        print(f"  {DIM}  • chunks_content  (enriched_text embeddings, weight={config.W_CONTENT}){RESET}")
        print(f"  {DIM}  • chunks_latent   (inferred_context embeddings, weight={config.W_LATENT}){RESET}")
        print(f"  {DIM}  • BM25 index      (exact token match, weight={config.W_BM25}){RESET}")
        print(f"  {DIM}Results merged via Reciprocal Rank Fusion.{RESET}\n")

        vector_results = hybrid_search(
            queries, vector_store, bm25,
            time_cutoff=time_cutoff,
            severity_boost=severity_boost,
        )
        if vector_results:
            print(f"  {GREEN}Top {min(3, len(vector_results))} vector results (threshold: raw_sim >= {config.MIN_COSINE_SIMILARITY}):{RESET}")
            for r in vector_results[:3]:
                raw_sim  = r.get("max_raw_similarity", 0.0)
                sev      = float(r.get("metadata", {}).get("severity", 0.0))
                sev_str  = f" | sev {sev:.2f}" if severity_boost else ""
                print(f"    {DIM}[rrf {r['score']:.3f} | raw_sim {raw_sim:.3f}{sev_str}] {r['text'][:80]}...{RESET}")
        else:
            print(f"  {RED}  No vector results passed the similarity threshold ({config.MIN_COSINE_SIMILARITY}).{RESET}")
            print(f"  {RED}  This query has no relevant data in the system.{RESET}")
        print()

        # ── 2c. Graph search ───────────────────────────────────────────
        print(f"{CYAN}STEP 3 — GRAPH SEARCH (SQLite entity lookup + NetworkX BFS):{RESET}")
        if time_cutoff:
            print(f"  {YELLOW}⏱  graph edges also filtered to the same time window{RESET}")
        print(f"  {DIM}LLM extracts entity names from query → SQLite fuzzy match → BFS depth {config.MAX_GRAPH_DEPTH}.{RESET}\n")

        graph_paths = graph_augmented_search(
            question, vector_results, graph_store, vector_store,
            time_cutoff=time_cutoff,
        )
        if graph_paths:
            print(f"  {GREEN}Graph paths found ({len(graph_paths)} total, showing top 6):{RESET}")
            for p in graph_paths[:6]:
                print(f"    {DIM}• {p['text']}{RESET}")
        else:
            print(f"  {DIM}  No graph paths found.{RESET}")
        print()

        # ── 2d. Show the full prompt sent to the answer LLM ───────────
        print(f"{CYAN}STEP 4 — FINAL PROMPT ASSEMBLED FOR {config.ANSWER_MODEL}:{RESET}")
        answer, full_prompt = generate_answer(question, vector_results, graph_paths)

        in_section = None
        for line in full_prompt.split("\n"):
            if line.startswith("[SYSTEM]"):
                in_section = "system"
                print(f"  {BOLD}[SYSTEM PROMPT]{RESET}")
                continue
            elif line.startswith("[USER]"):
                in_section = "user"
                print(f"\n  {BOLD}[USER MESSAGE — full context window sent to LLM]{RESET}")
                continue
            colour = DIM if in_section == "system" else ""
            print(f"  {colour}{line}{RESET}")
        print()

        # ── 2e. Final answer ───────────────────────────────────────────
        rule()
        print(f"{BOLD}{GREEN}  ANSWER:{RESET}\n")
        for line in answer.strip().split("\n"):
            wrapped = textwrap.fill(line, width=W - 4, initial_indent="  ", subsequent_indent="  ")
            print(wrapped)
        print()
        rule("═")
        print()

    print(f"\n{GREEN}{BOLD}  Demo complete.{RESET}")
    print(f"  To run the API server:  uvicorn api.main:app --reload\n")
    print(f"  To force a fresh ingest, delete: {META_PATH}\n")


if __name__ == "__main__":
    main()
