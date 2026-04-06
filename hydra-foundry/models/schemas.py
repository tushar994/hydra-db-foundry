from pydantic import BaseModel, field_serializer
from typing import Optional
from datetime import datetime


class RawEvent(BaseModel):
    event_id:   str
    session_id: str
    timestamp:  datetime
    event_type: str       # "pipeline_run", "schema_change", "deploy", "incident"
    source:     str
    raw_text:   str
    metadata:   dict = {}

    @field_serializer("timestamp")
    def serialize_timestamp(self, v: datetime) -> str:
        return v.isoformat()


class ExtractedEntity(BaseModel):
    entity_id:    str   # e.g. "pipeline:etl-feature-v3"
    entity_type:  str   # "pipeline", "dataset", "service", "user", "ticket"
    display_name: str


class ExtractedRelationship(BaseModel):
    from_entity_id: str
    relation:       str   # DEPENDS_ON, MODIFIED_BY, CAUSED_BY, PRODUCED_BY, etc.
    to_entity_id:   str
    t_valid:        Optional[str] = None   # natural language time ref from text
    context:        str                    # sentence that established this


class EnrichedChunk(BaseModel):
    chunk_id:         str
    session_id:       str
    t_commit:         datetime
    original_text:    str
    enriched_text:    str        # entity-resolved, self-contained
    inferred_context: str        # latent implication (embedded separately)
    severity:         float = 0.5  # 0.0 (routine) → 1.0 (critical incident)
    entities:         list[ExtractedEntity]
    relationships:    list[ExtractedRelationship]

    @field_serializer("t_commit")
    def serialize_t_commit(self, v: datetime) -> str:
        return v.isoformat()
