import anthropic
import json
import re
from datetime import datetime, timedelta
from typing import Optional
import config

client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

SYSTEM_PROMPT = """You are helping retrieve information from an operational monitoring database
that stores pipeline runs, schema changes, deployments, and incidents.

Given a natural language query, generate 3 alternative phrasings that capture the same
intent but use different vocabulary. Focus on:
- Technical synonyms ("broke" → "failed", "returned errors", "non-zero exit code")
- Temporal restatements ("last week" → "past 7 days", "recent")
- Causal restatements ("why is X slow" → "what changed before X degraded", "root cause of X")

Return ONLY a JSON array of exactly 3 strings. No markdown, no explanation."""


def expand_query(query: str) -> list[str]:
    """Returns [original, variant1, variant2, variant3]."""
    try:
        response = client.messages.create(
            model=config.QUERY_MODEL,
            max_tokens=256,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": query}],
        )
        raw = response.content[0].text.strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        variants = json.loads(raw)
        if isinstance(variants, list):
            return [query] + variants[:3]
    except Exception:
        pass
    return [query]


INTENT_PROMPT = """Analyse this monitoring query and return a JSON object with two fields:

1. "minutes_ago": integer or null
   Extract how far back the user is asking about.
   Examples:
     "past 1 hour"      → 60
     "last 2 hours"     → 120
     "past 30 minutes"  → 30
     "recent"           → 30
     "today"            → 480
     "what happened"    → null  (no time constraint)

2. "significance_boost": true or false
   True if the query asks for importance ranking:
   "most significant", "most important", "critical", "biggest", "worst"

Return ONLY valid JSON, no explanation.
Query: {query}"""


def extract_temporal_intent(
    query: str,
    reference_time: Optional[datetime] = None,
) -> tuple[Optional[datetime], bool]:
    """
    Returns (time_cutoff, significance_boost).
    time_cutoff is None if the query has no time constraint.
    reference_time defaults to utcnow() if not provided.
    """
    if reference_time is None:
        reference_time = datetime.utcnow()

    try:
        response = client.messages.create(
            model=config.QUERY_MODEL,
            max_tokens=64,
            messages=[{
                "role": "user",
                "content": INTENT_PROMPT.format(query=query),
            }],
        )
        raw = response.content[0].text.strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        data = json.loads(raw)

        minutes_ago        = data.get("minutes_ago")
        significance_boost = bool(data.get("significance_boost", False))

        cutoff = (reference_time - timedelta(minutes=int(minutes_ago))
                  if minutes_ago is not None else None)

        return cutoff, significance_boost
    except Exception:
        return None, False
