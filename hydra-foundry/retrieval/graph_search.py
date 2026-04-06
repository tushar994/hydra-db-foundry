import anthropic
import json
import re
from datetime import datetime
from typing import Optional
from storage.graph_store import GraphStore
from storage.vector_store import VectorStore
import config

client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

ENTITY_EXTRACT_PROMPT = """Extract specific named entities from this operational monitoring query.
Return a JSON array of keyword strings (just the names, NOT the type-prefixed IDs).
Examples: ["auth-service", "alice", "customer-dashboard", "etl-feature-pipeline"]
If no specific entities are mentioned, return [].
Query: {query}"""


def _extract_keywords_from_query(query: str) -> list[str]:
    """Ask the LLM to pull out entity names from the query."""
    try:
        response = client.messages.create(
            model=config.QUERY_MODEL,
            max_tokens=128,
            messages=[{
                "role": "user",
                "content": ENTITY_EXTRACT_PROMPT.format(query=query),
            }],
        )
        raw = response.content[0].text.strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        result = json.loads(raw)
        return result if isinstance(result, list) else []
    except Exception:
        return []


def graph_augmented_search(
    query: str,
    vector_results: list[dict],
    graph_store: GraphStore,
    vector_store: VectorStore,
    max_depth: int = config.MAX_GRAPH_DEPTH,
    time_cutoff: Optional[datetime] = None,
) -> list[dict]:
    """
    Two passes:
    1. Entity-anchored: extract entity names from query → SQLite fuzzy match →
       BFS on the graph from matched entities.
    2. Chunk-level expansion: for each top vector result, expand via its entity refs
       with 1-hop BFS.
    """
    graph_contexts: list[dict] = []
    seen_paths: set[str]       = set()

    def add_paths(paths: list[dict], score_base: float, path_type: str):
        for p in paths:
            key = p["path"]
            if key in seen_paths:
                continue
            seen_paths.add(key)
            graph_contexts.append({
                "type":    path_type,
                "text":    _format_path(p),
                "score":   score_base,
                "context": p["context"],
            })

    # Pass 1: anchor on entities mentioned in the query
    keywords = _extract_keywords_from_query(query)
    for keyword in keywords:
        entity_ids = graph_store.search_entities_by_name(keyword)
        for entity_id in entity_ids:
            paths = graph_store.get_neighbors(entity_id, max_depth=max_depth, time_cutoff=time_cutoff)
            add_paths(paths, score_base=1.0, path_type="entity_anchor")

    # Pass 2: expand each top vector chunk's entity neighbourhood (1 hop)
    for chunk in vector_results[:10]:
        chunk_entity_ids = vector_store.get_chunk_entities(chunk["chunk_id"])
        for entity_id in chunk_entity_ids:
            if not entity_id:
                continue
            paths = graph_store.get_neighbors(entity_id, max_depth=1, time_cutoff=time_cutoff)
            add_paths(paths, score_base=chunk["score"] * 0.8, path_type="chunk_expansion")

    return sorted(graph_contexts, key=lambda x: x["score"], reverse=True)[:20]


def _format_path(p: dict) -> str:
    t_str = f" (at: {p['t_commit'][:10]})" if p.get("t_commit") else ""
    ctx   = f" | \"{p['context'][:80]}\"" if p.get("context") else ""
    return f"{p['path']}{t_str}{ctx}"
