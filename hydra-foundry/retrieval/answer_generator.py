import anthropic
from datetime import datetime
import config

client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

SYSTEM_PROMPT = """You are an operational intelligence assistant for a data platform.
You have access to a retrieved context window containing:
- Event chunks (pipeline runs, schema changes, deploys, incidents)
- Graph relationship paths showing causal links between entities, with timestamps

Rules:
- Answer based ONLY on the provided context. Do not fabricate facts.
- When causal chains are in the graph paths, walk through them explicitly in your answer.
- Be specific: name exact entities, timestamps, and relationships you are using.
- If context is insufficient, say so clearly — do not guess.
- Keep answers concise and actionable (3-8 sentences)."""

USER_TEMPLATE = """Question: {question}
Asked at: {question_time}

=== RETRIEVED EVENT CHUNKS ===
{chunks}

=== GRAPH RELATIONSHIP PATHS ===
{paths}

Answer the question using the above context. Walk through the causal chain if relevant."""


def generate_answer(
    question: str,
    vector_chunks: list[dict],
    graph_paths: list[dict],
) -> tuple[str, str]:
    """
    Returns (answer, full_prompt) so callers can inspect exactly what was sent to the LLM.
    """
    chunks_str = "\n\n".join(
        f"[Event {i+1} | relevance: {c['score']:.2f}]\n{c['text']}"
        for i, c in enumerate(vector_chunks[:8])
    ) or "(no relevant events found)"

    paths_str = "\n".join(
        f"  • {p['text']}"
        for p in graph_paths[:15]
    ) or "(no graph relationships found)"

    user_message = USER_TEMPLATE.format(
        question=question,
        question_time=datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        chunks=chunks_str,
        paths=paths_str,
    )

    response = client.messages.create(
        model=config.ANSWER_MODEL,
        max_tokens=1024,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )

    full_prompt = f"[SYSTEM]\n{SYSTEM_PROMPT}\n\n[USER]\n{user_message}"
    return response.content[0].text, full_prompt
