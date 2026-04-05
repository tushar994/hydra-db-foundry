"""
End-to-end demo with full logging of every step.

Run:
  cd hydra-foundry
  python demo/run_demo.py
"""

import sys
import os
import shutil
import textwrap
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.schemas import RawEvent
from ingestion.enricher import enrich_segment, SYSTEM_PROMPT as ENRICHMENT_SYSTEM, USER_TEMPLATE as ENRICHMENT_USER_TEMPLATE
from ingestion.dual_writer import DualWriter
from retrieval.query_expander import expand_query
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


# ── Seed events ────────────────────────────────────────────────────────────

BASE_TIME = datetime(2024, 3, 20, 14, 0, 0)

EVENTS = [
    RawEvent(
        event_id="e1",
        session_id="session-march-20",
        timestamp=BASE_TIME,
        event_type="deploy",
        source="github",
        raw_text=(
            "Service user-db deployed version 2.4.1 by alice at 14:00. "
            "Environment: production. "
            "Change: migrated event_type column from varchar(255) to integer for performance. "
            "Ticket: ENG-2091."
        ),
        metadata={"service": "user-db", "version": "2.4.1", "user": "alice"},
    ),
    RawEvent(
        event_id="e2",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=10),
        event_type="schema_change",
        source="data-catalog",
        raw_text=(
            "Schema change recorded on dataset raw-events-db: "
            "column event_type type changed from varchar(255) to integer. "
            "Changed by alice at 14:10. "
            "Ticket: ENG-2091. Previous schema version: v3. New version: v4."
        ),
        metadata={"dataset": "raw-events-db", "user": "alice", "ticket": "ENG-2091"},
    ),
    RawEvent(
        event_id="e3",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=15),
        event_type="pipeline_run",
        source="foundry-pipelines",
        raw_text=(
            "Pipeline etl-feature-pipeline-v3 FAILED at 14:15. Duration: 45000ms. "
            "Triggered by scheduler. "
            "Input datasets: raw-events-db. Output datasets: customer-features. "
            "Error: ClassCastException: cannot cast java.lang.Integer to java.lang.String "
            "on column event_type at row 1042."
        ),
        metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed"},
    ),
    RawEvent(
        event_id="e4",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=20),
        event_type="pipeline_run",
        source="foundry-pipelines",
        raw_text=(
            "Pipeline etl-feature-pipeline-v3 FAILED again at 14:20 (retry #1). "
            "Same ClassCastException on column event_type from raw-events-db. "
            "Retry scheduled in 15 minutes."
        ),
        metadata={"pipeline": "etl-feature-pipeline-v3", "status": "failed", "retry": 1},
    ),
    RawEvent(
        event_id="e5",
        session_id="session-march-20",
        timestamp=BASE_TIME + timedelta(minutes=25),
        event_type="incident",
        source="monitoring",
        raw_text=(
            "Incident INC-0441: customer-dashboard is showing data from 6+ hours ago. "
            "Dashboard reads from customer-features dataset, which is produced by "
            "etl-feature-pipeline-v3. Pipeline has not completed successfully since 14:00. "
            "Severity: high. Reported by bob at 14:25."
        ),
        metadata={"entity": "customer-dashboard", "severity": "high", "reporter": "bob"},
    ),
]

QUERIES = [
    "Why is the customer dashboard showing stale data?",
    "What did alice change recently?",
    "Which pipelines failed and what caused them?",
    # Out-of-scope query — nothing in our logs relates to this
    "What is the best recipe for chocolate chip cookies?",
]


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    # Wipe for clean run
    for path in [config.CHROMA_PERSIST_PATH, config.SQLITE_DB_PATH]:
        if os.path.exists(path):
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
    os.makedirs(config.CHROMA_PERSIST_PATH, exist_ok=True)
    os.makedirs(os.path.dirname(config.SQLITE_DB_PATH), exist_ok=True)
    print(f"{DIM}Wiped existing data for clean run.{RESET}")

    vector_store   = VectorStore()
    graph_store    = GraphStore()
    bm25           = BM25Index()
    writer         = DualWriter(vector_store, graph_store, bm25)
    session_buffer: list[RawEvent] = []

    # ══════════════════════════════════════════════════════════════════════
    #  PHASE 1 — INGESTION
    # ══════════════════════════════════════════════════════════════════════
    section("PHASE 1 — INGESTION  (5 events)")
    print(
        "  Scenario: alice deploys a schema migration on raw-events-db\n"
        "  → etl-feature-pipeline-v3 starts failing with a ClassCastException\n"
        "  → customer-dashboard goes stale because customer-features stops updating\n"
    )

    for i, event in enumerate(EVENTS):
        rule("═")
        print(f"\n{YELLOW}{BOLD}  EVENT {i+1}/{len(EVENTS)}  [{event.event_type.upper()}]  {event.timestamp.strftime('%H:%M')}{RESET}\n")

        # ── 1a. Print the raw log ──────────────────────────────────────
        block("RAW LOG:", event.raw_text, colour=YELLOW)

        # ── 1b. Build and print the enrichment prompt ──────────────────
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

        # ── 1c. Call the LLM and print what came back ──────────────────
        print(f"  {DIM}→ calling {config.ENRICHMENT_MODEL}...{RESET}")
        chunk = enrich_segment(event, context_window)
        session_buffer.append(event)

        print(f"\n{CYAN}LLM RESPONSE — what gets stored:{RESET}")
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

    # ══════════════════════════════════════════════════════════════════════
    #  PHASE 2 — QUERIES
    # ══════════════════════════════════════════════════════════════════════
    section("PHASE 2 — QUERIES")

    for qi, question in enumerate(QUERIES):
        rule("═")
        is_oos = qi == len(QUERIES) - 1   # last query is out-of-scope
        tag = f"  {RED}[OUT-OF-SCOPE]{RESET}" if is_oos else ""
        print(f"\n{BOLD}{BLUE}  QUERY {qi+1}/{len(QUERIES)}{RESET}{tag}")
        print(f"\n  {BOLD}\"{question}\"{RESET}\n")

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
        print(f"  {DIM}Each of the {len(queries)} queries is embedded and searched against:{RESET}")
        print(f"  {DIM}  • chunks_content  (enriched_text embeddings, weight={config.W_CONTENT}){RESET}")
        print(f"  {DIM}  • chunks_latent   (inferred_context embeddings, weight={config.W_LATENT}){RESET}")
        print(f"  {DIM}  • BM25 index      (exact token match, weight={config.W_BM25}){RESET}")
        print(f"  {DIM}Results merged via Reciprocal Rank Fusion.{RESET}\n")

        vector_results = hybrid_search(queries, vector_store, bm25)
        if vector_results:
            print(f"  {GREEN}Top {min(3, len(vector_results))} vector results (threshold: raw_sim >= {config.MIN_COSINE_SIMILARITY}):{RESET}")
            for r in vector_results[:3]:
                raw_sim = r.get("max_raw_similarity", 0.0)
                print(f"    {DIM}[rrf {r['score']:.3f} | raw_sim {raw_sim:.3f}] {r['text'][:90]}...{RESET}")
        else:
            print(f"  {RED}  No vector results passed the similarity threshold ({config.MIN_COSINE_SIMILARITY}).{RESET}")
            print(f"  {RED}  This query has no relevant data in the system.{RESET}")
        print()

        # ── 2c. Graph search ───────────────────────────────────────────
        print(f"{CYAN}STEP 3 — GRAPH SEARCH (SQLite entity lookup + NetworkX BFS):{RESET}")
        print(f"  {DIM}LLM extracts entity names from query → SQLite fuzzy match → BFS depth {config.MAX_GRAPH_DEPTH}.{RESET}\n")

        graph_paths = graph_augmented_search(question, vector_results, graph_store, vector_store)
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

        # Print the prompt with clear section markers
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


if __name__ == "__main__":
    main()
