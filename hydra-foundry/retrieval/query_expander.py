import anthropic
import json
import re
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
