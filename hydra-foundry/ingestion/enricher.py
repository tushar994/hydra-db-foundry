import anthropic
import json
import uuid
import re
from datetime import datetime
from models.schemas import RawEvent, EnrichedChunk, ExtractedEntity, ExtractedRelationship
import config

client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

SYSTEM_PROMPT = """You are a knowledge extraction engine for an operational monitoring system.
You will receive a current operational event and surrounding context events.

Your job:
1. Write enriched_text: rewrite the current event as a fully self-contained statement.
   Resolve any vague references ("the pipeline", "it", "the service") to explicit names
   using the context window. Keep it factual and concise.

2. Write inferred_context: one sentence capturing the deeper implication — not what
   happened literally, but what it means for the system (e.g. downstream effects,
   likely root cause, what an operator should worry about).

3. Extract entities: every specific service, dataset, pipeline, user, ticket, or schema
   mentioned. Assign a stable snake_case ID prefixed by type:
   Examples: pipeline:etl-feature-v3, dataset:raw-events-db, user:alice,
             service:auth-service, ticket:eng-2091

4. Extract relationships as typed triples. Use ONLY these relation types:
   DEPENDS_ON, MODIFIED_BY, CAUSED_BY, PRODUCED_BY, TRIGGERED_BY,
   DEPLOYED_BY, READS_FROM, BLOCKED_BY, SCHEMA_CHANGED_BY, FAILED_BECAUSE_OF

   For each relationship include the exact phrase from the text that establishes it.

5. Assign a severity score from 0.0 to 1.0:
   0.0–0.2  routine success (pipeline ran ok, successful deploy with no issues)
   0.3–0.5  notable change (schema change, deploy, config update)
   0.6–0.8  failure or error (pipeline failed, service errors)
   0.9–1.0  critical incident (data loss risk, high-severity outage, cascading failure)

Return ONLY valid JSON — no markdown, no explanation, no code fences:
{
  "enriched_text": "...",
  "inferred_context": "...",
  "severity": 0.7,
  "entities": [
    {"entity_id": "type:name", "entity_type": "type", "display_name": "Human Name"}
  ],
  "relationships": [
    {
      "from_entity_id": "...",
      "relation": "...",
      "to_entity_id": "...",
      "t_valid": null,
      "context": "exact phrase establishing this relationship"
    }
  ]
}"""

USER_TEMPLATE = """CONTEXT WINDOW (surrounding events — use for resolving references):
{context}

CURRENT EVENT TO ENRICH:
[{event_type}] {raw_text}"""


def _normalize_entity_id(eid: str) -> str:
    """Lowercase and normalize whitespace in entity IDs."""
    return eid.strip().lower().replace(" ", "-")


def enrich_segment(
    event: RawEvent,
    context_window: list[RawEvent],
    max_retries: int = 2,
) -> EnrichedChunk:
    context_str = "\n".join(
        f"  [{e.timestamp.strftime('%H:%M')}] [{e.event_type}] {e.raw_text}"
        for e in context_window
    ) or "  (no prior context)"

    user_msg = USER_TEMPLATE.format(
        context=context_str,
        event_type=event.event_type,
        raw_text=event.raw_text,
    )

    last_error = None
    for attempt in range(max_retries + 1):
        try:
            response = client.messages.create(
                model=config.ENRICHMENT_MODEL,
                max_tokens=1024,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_msg}],
            )
            raw = response.content[0].text.strip()

            # Strip markdown code fences if the model wraps in them
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)

            data = json.loads(raw)

            # Normalize entity IDs for consistency
            id_map: dict[str, str] = {}
            entities = []
            for e in data.get("entities", []):
                original = e["entity_id"]
                normalized = _normalize_entity_id(original)
                id_map[original] = normalized
                entities.append(ExtractedEntity(
                    entity_id=normalized,
                    entity_type=e["entity_type"].lower(),
                    display_name=e["display_name"],
                ))

            relationships = []
            for r in data.get("relationships", []):
                from_id = id_map.get(r["from_entity_id"], _normalize_entity_id(r["from_entity_id"]))
                to_id   = id_map.get(r["to_entity_id"],   _normalize_entity_id(r["to_entity_id"]))
                if from_id == to_id:
                    continue
                relationships.append(ExtractedRelationship(
                    from_entity_id=from_id,
                    relation=r["relation"].upper(),
                    to_entity_id=to_id,
                    t_valid=r.get("t_valid"),
                    context=r.get("context", ""),
                ))

            severity = float(data.get("severity", 0.5))
            severity = max(0.0, min(1.0, severity))  # clamp to [0, 1]

            return EnrichedChunk(
                chunk_id=str(uuid.uuid4()),
                session_id=event.session_id,
                t_commit=datetime.utcnow(),
                original_text=event.raw_text,
                enriched_text=data["enriched_text"],
                inferred_context=data["inferred_context"],
                severity=severity,
                entities=entities,
                relationships=relationships,
            )

        except (json.JSONDecodeError, KeyError) as e:
            last_error = e
            continue

    # Fallback: minimal chunk with no graph data if all retries fail
    print(f"  [enricher] WARNING: JSON parse failed after {max_retries+1} attempts: {last_error}")
    return EnrichedChunk(
        chunk_id=str(uuid.uuid4()),
        session_id=event.session_id,
        t_commit=datetime.utcnow(),
        original_text=event.raw_text,
        enriched_text=event.raw_text,
        inferred_context=event.raw_text,
        entities=[],
        relationships=[],
    )
