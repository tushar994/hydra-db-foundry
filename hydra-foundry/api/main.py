from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from contextlib import asynccontextmanager

from models.schemas import RawEvent
from ingestion.enricher import enrich_segment
from ingestion.dual_writer import DualWriter
from retrieval.query_expander import expand_query, extract_temporal_intent
from retrieval.hybrid_search import hybrid_search
from retrieval.graph_search import graph_augmented_search
from retrieval.answer_generator import generate_answer
from storage.vector_store import VectorStore
from storage.graph_store import GraphStore
from storage.bm25_index import BM25Index


# ── App state ─────────────────────────────────────────────────────────────

vector_store: VectorStore
graph_store:  GraphStore
bm25:         BM25Index
writer:       DualWriter
session_buffers: dict[str, list[RawEvent]] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    global vector_store, graph_store, bm25, writer
    vector_store = VectorStore()
    graph_store  = GraphStore()
    bm25         = BM25Index()

    # Rebuild BM25 from persisted vector store data
    existing = vector_store.get_all_chunk_ids_and_texts()
    if existing:
        bm25.rebuild(existing)
        print(f"[startup] BM25 rebuilt with {len(existing)} chunks")

    writer = DualWriter(vector_store, graph_store, bm25)
    print(f"[startup] Graph: {graph_store.stats()}")
    yield


app = FastAPI(title="HydraDB-Foundry", lifespan=lifespan)


# ── Request models ─────────────────────────────────────────────────────────

class IngestRequest(BaseModel):
    events: list[RawEvent]

class QueryRequest(BaseModel):
    question: str


# ── Endpoints ──────────────────────────────────────────────────────────────

@app.post("/ingest")
def ingest(req: IngestRequest):
    written = []
    for event in req.events:
        buf = session_buffers.setdefault(event.session_id, [])
        context_window = buf[-3:]  # last 3 events as sliding window context
        buf.append(event)

        chunk = enrich_segment(event, context_window)
        writer.write(chunk)
        written.append({
            "chunk_id":  chunk.chunk_id,
            "entities":  [e.entity_id for e in chunk.entities],
            "edges":     len(chunk.relationships),
        })

    return {
        "status":          "ok",
        "chunks_written":  len(written),
        "details":         written,
        "graph_stats":     graph_store.stats(),
    }


@app.post("/query")
def query(req: QueryRequest):
    if not req.question.strip():
        raise HTTPException(status_code=400, detail="Question cannot be empty")

    time_cutoff, severity_boost = extract_temporal_intent(req.question)
    queries        = expand_query(req.question)
    vector_results = hybrid_search(queries, vector_store, bm25,
                                   time_cutoff=time_cutoff, severity_boost=severity_boost)
    graph_paths    = graph_augmented_search(req.question, vector_results, graph_store, vector_store,
                                            time_cutoff=time_cutoff)
    answer, _      = generate_answer(req.question, vector_results, graph_paths)

    return {
        "answer":            answer,
        "expanded_queries":  queries,
        "time_cutoff":       time_cutoff.isoformat() if time_cutoff else None,
        "severity_boost":    severity_boost,
        "supporting_chunks": vector_results[:5],
        "graph_paths":       [p["text"] for p in graph_paths[:8]],
    }


@app.get("/graph/entities")
def list_entities():
    return graph_store.get_all_entities()


@app.get("/graph/stats")
def stats():
    return graph_store.stats()
