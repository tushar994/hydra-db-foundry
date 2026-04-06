import sqlite3
import uuid
import os
import networkx as nx
from datetime import datetime
from models.schemas import EnrichedChunk
import config


class GraphStore:
    """
    SQLite for persistence + NetworkX MultiDiGraph for fast in-memory traversal.
    Append-only: we only INSERT, never UPDATE or DELETE edges.
    """

    def __init__(self, db_path: str = config.SQLITE_DB_PATH):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()
        self.graph: nx.MultiDiGraph = self._load_into_networkx()

    # ── setup ─────────────────────────────────────────────────────────────

    def _init_schema(self):
        schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_path) as f:
            self.conn.executescript(f.read())
        self.conn.commit()

    # ── writes ────────────────────────────────────────────────────────────

    def add_chunk(self, chunk: EnrichedChunk):
        cur  = self.conn.cursor()
        now  = datetime.utcnow().isoformat()

        # Upsert entities
        for entity in chunk.entities:
            cur.execute(
                "INSERT OR IGNORE INTO entities (entity_id, entity_type, display_name, first_seen) "
                "VALUES (?, ?, ?, ?)",
                (entity.entity_id, entity.entity_type, entity.display_name, now),
            )
            if not self.graph.has_node(entity.entity_id):
                self.graph.add_node(
                    entity.entity_id,
                    entity_type=entity.entity_type,
                    display_name=entity.display_name,
                )

        # Chunk-entity links
        for entity in chunk.entities:
            cur.execute(
                "INSERT OR IGNORE INTO chunk_entities (chunk_id, entity_id) VALUES (?, ?)",
                (chunk.chunk_id, entity.entity_id),
            )

        # Append edges
        for rel in chunk.relationships:
            # Skip self-loops or edges with unknown entities
            if rel.from_entity_id == rel.to_entity_id:
                continue
            edge_id = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO edges "
                "(edge_id, from_entity_id, to_entity_id, relation, t_commit, t_valid, context, chunk_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    edge_id,
                    rel.from_entity_id,
                    rel.to_entity_id,
                    rel.relation,
                    now,
                    rel.t_valid,
                    rel.context,
                    chunk.chunk_id,
                ),
            )
            self.graph.add_edge(
                rel.from_entity_id,
                rel.to_entity_id,
                key=edge_id,
                relation=rel.relation,
                t_commit=now,
                t_valid=rel.t_valid,
                context=rel.context,
            )

        self.conn.commit()

    # ── reads ─────────────────────────────────────────────────────────────

    def get_neighbors(
        self,
        entity_id: str,
        max_depth: int = 2,
        time_cutoff: "datetime | None" = None,
    ) -> list[dict]:
        """BFS from entity_id. Returns path dicts, deduped.
        If time_cutoff is given, only edges with t_commit >= cutoff are returned.
        """
        from datetime import datetime as _dt
        if not self.graph.has_node(entity_id):
            return []

        cutoff_str = time_cutoff.isoformat() if time_cutoff is not None else None

        results = []
        visited_edges: set[str] = set()
        queue = [(entity_id, 0)]
        visited_nodes: set[str] = set()

        while queue:
            current, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            if current in visited_nodes:
                continue
            visited_nodes.add(current)

            # Outgoing edges
            for neighbor in self.graph.successors(current):
                for edge_key, edge_data in self.graph[current][neighbor].items():
                    if cutoff_str and edge_data.get("t_commit", "") < cutoff_str:
                        continue
                    sig = f"{current}-{edge_data['relation']}-{neighbor}"
                    if sig in visited_edges:
                        continue
                    visited_edges.add(sig)

                    results.append({
                        "path":     f"{current} --{edge_data['relation']}--> {neighbor}",
                        "from":     current,
                        "to":       neighbor,
                        "relation": edge_data["relation"],
                        "context":  edge_data["context"],
                        "t_commit": edge_data["t_commit"],
                        "t_valid":  edge_data.get("t_valid"),
                    })
                    queue.append((neighbor, depth + 1))

            # Also traverse incoming edges so we find upstream causes
            for predecessor in self.graph.predecessors(current):
                for edge_key, edge_data in self.graph[predecessor][current].items():
                    if cutoff_str and edge_data.get("t_commit", "") < cutoff_str:
                        continue
                    sig = f"{predecessor}-{edge_data['relation']}-{current}"
                    if sig in visited_edges:
                        continue
                    visited_edges.add(sig)

                    results.append({
                        "path":     f"{predecessor} --{edge_data['relation']}--> {current}",
                        "from":     predecessor,
                        "to":       current,
                        "relation": edge_data["relation"],
                        "context":  edge_data["context"],
                        "t_commit": edge_data["t_commit"],
                        "t_valid":  edge_data.get("t_valid"),
                    })
                    queue.append((predecessor, depth + 1))

        return results

    def search_entities_by_name(self, name: str) -> list[str]:
        """
        Fuzzy text search against entity display names and IDs.
        Used to map query keywords → entity_ids without relying on LLM hallucination.
        """
        cur = self.conn.cursor()
        pattern = f"%{name.lower()}%"
        rows = cur.execute(
            "SELECT entity_id FROM entities "
            "WHERE LOWER(display_name) LIKE ? OR LOWER(entity_id) LIKE ? "
            "LIMIT 5",
            (pattern, pattern),
        ).fetchall()
        return [r["entity_id"] for r in rows]

    def get_all_entities(self) -> list[dict]:
        cur = self.conn.cursor()
        rows = cur.execute("SELECT entity_id, entity_type, display_name FROM entities").fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        cur = self.conn.cursor()
        return {
            "entities": cur.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
            "edges":    cur.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
            "chunks":   cur.execute("SELECT COUNT(DISTINCT chunk_id) FROM chunk_entities").fetchone()[0],
        }

    # ── internal ──────────────────────────────────────────────────────────

    def _load_into_networkx(self) -> nx.MultiDiGraph:
        G   = nx.MultiDiGraph()
        cur = self.conn.cursor()

        for row in cur.execute("SELECT entity_id, entity_type, display_name FROM entities"):
            G.add_node(row["entity_id"], entity_type=row["entity_type"], display_name=row["display_name"])

        for row in cur.execute(
            "SELECT edge_id, from_entity_id, to_entity_id, relation, t_commit, t_valid, context FROM edges"
        ):
            G.add_edge(
                row["from_entity_id"],
                row["to_entity_id"],
                key=row["edge_id"],
                relation=row["relation"],
                t_commit=row["t_commit"],
                t_valid=row["t_valid"],
                context=row["context"],
            )
        return G
