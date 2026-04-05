CREATE TABLE IF NOT EXISTS entities (
    entity_id    TEXT PRIMARY KEY,
    entity_type  TEXT NOT NULL,
    display_name TEXT NOT NULL,
    first_seen   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edges (
    edge_id        TEXT PRIMARY KEY,
    from_entity_id TEXT NOT NULL,
    to_entity_id   TEXT NOT NULL,
    relation       TEXT NOT NULL,
    t_commit       TEXT NOT NULL,
    t_valid        TEXT,
    context        TEXT NOT NULL,
    chunk_id       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunk_entities (
    chunk_id  TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    PRIMARY KEY (chunk_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_from ON edges(from_entity_id);
CREATE INDEX IF NOT EXISTS idx_edges_to   ON edges(to_entity_id);
CREATE INDEX IF NOT EXISTS idx_edges_time ON edges(t_commit);
CREATE INDEX IF NOT EXISTS idx_entity_name ON entities(display_name);
