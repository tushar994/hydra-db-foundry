import os
from dotenv import load_dotenv

load_dotenv()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

CHROMA_PERSIST_PATH = os.getenv("CHROMA_PERSIST_PATH", "./data/chroma_db")
SQLITE_DB_PATH     = os.getenv("SQLITE_DB_PATH", "./data/graph.db")

# Models
ENRICHMENT_MODEL = "claude-haiku-4-5-20251001"
QUERY_MODEL      = "claude-haiku-4-5-20251001"
ANSWER_MODEL     = "claude-sonnet-4-6"

# Retrieval weights (must sum to 1.0)
W_CONTENT = 0.5
W_LATENT  = 0.3
W_BM25    = 0.2

# How many results to fetch per query per source before fusion
N_PER_QUERY = 8

# Minimum cosine similarity a chunk must score against at least one query
# variant to be included in results at all. Prevents irrelevant queries from
# receiving any context. all-MiniLM-L6-v2 cosine similarities for genuinely
# related text typically exceed 0.25; unrelated text sits below 0.15.
MIN_COSINE_SIMILARITY = 0.20

# Graph traversal depth
MAX_GRAPH_DEPTH = 2
