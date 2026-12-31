CREATE TABLE IF NOT EXISTS memory(
    mid TEXT PRIMARY KEY NOT NULL,
    -- Python 3.12 str.isspace() 的全部 29 个码点，数据库不依赖外部 UDF。
    scope TEXT NOT NULL CHECK(length(trim(scope, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,
        8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    kind TEXT NOT NULL CHECK(kind IN ('decision','pitfall','fact','preference','handoff')),
    slot TEXT CHECK(slot IS NULL OR length(trim(slot, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,
        8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    created_at TEXT NOT NULL,
    archived_at TEXT,
    visibility TEXT NOT NULL DEFAULT 'shareable' CHECK(visibility IN ('shareable','private')),
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1)),
    meta_updated_at TEXT NOT NULL,
    meta_device TEXT NOT NULL,
    constraint_level TEXT NOT NULL DEFAULT 'none' CHECK(constraint_level IN ('none','core','redline')),
    state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','implemented','considering','deferred','rejected')),
    CHECK(kind IN ('fact','pitfall') OR slot IS NOT NULL)
) STRICT;

CREATE TABLE IF NOT EXISTS version(
    vid INTEGER PRIMARY KEY,
    mid TEXT NOT NULL REFERENCES memory(mid),
    rev INTEGER NOT NULL CHECK(rev >= 1),
    supersedes INTEGER UNIQUE REFERENCES version(vid),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL CHECK(json_valid(tags_json) AND json_type(tags_json)='array'),
    importance REAL NOT NULL CHECK(importance >= 0.0 AND importance <= 1.0),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    vuid TEXT NOT NULL UNIQUE,
    parent_vuid TEXT,
    origin_device TEXT NOT NULL,
    review_after TEXT,
    evidence_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_json) AND json_type(evidence_json)='array'),
    UNIQUE(mid, rev),
    CHECK((rev = 1) = (supersedes IS NULL)),
    CHECK((rev = 1) = (parent_vuid IS NULL)),
    CHECK(supersedes IS NULL OR supersedes <> vid),
    CHECK(parent_vuid IS NULL OR parent_vuid <> vuid)
) STRICT;

-- v4 shared objects
CREATE UNIQUE INDEX IF NOT EXISTS memory_active_slot
    ON memory(scope,kind,slot) WHERE archived_at IS NULL;
CREATE TABLE IF NOT EXISTS hub_meta(
    key TEXT PRIMARY KEY NOT NULL,
    int_val INTEGER,
    text_val TEXT
) STRICT;
INSERT OR IGNORE INTO hub_meta VALUES('change_seq', 0, NULL);
CREATE TABLE IF NOT EXISTS scope_meta(
    scope TEXT PRIMARY KEY NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    updated_device TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS sync_conflict(
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('version_fork','slot_collision')),
    entity_key TEXT NOT NULL,
    local_json TEXT NOT NULL,
    remote_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT CHECK(resolution IS NULL OR resolution IN (
        'keep_remote','keep_local','merged','archive_both'
    ))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS sync_conflict_open_fp
    ON sync_conflict(fingerprint) WHERE resolved_at IS NULL;

CREATE TRIGGER IF NOT EXISTS version_parent BEFORE INSERT ON version
WHEN NEW.supersedes IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM version WHERE vid=NEW.supersedes AND mid=NEW.mid AND rev+1=NEW.rev
        AND vuid=NEW.parent_vuid
)
BEGIN
    SELECT RAISE(ABORT, 'invalid version parent');
END;
CREATE TRIGGER IF NOT EXISTS version_immutable_update BEFORE UPDATE ON version
BEGIN
    SELECT RAISE(ABORT, 'immutable version');
END;
CREATE TRIGGER IF NOT EXISTS version_immutable_delete BEFORE DELETE ON version
BEGIN
    SELECT RAISE(ABORT, 'immutable version');
END;
CREATE VIEW IF NOT EXISTS current_version AS
    SELECT v.* FROM version v
    WHERE NOT EXISTS (SELECT 1 FROM version n WHERE n.supersedes = v.vid);

CREATE TRIGGER IF NOT EXISTS change_seq_memory_insert AFTER INSERT ON memory
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_memory_update AFTER UPDATE ON memory
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_memory_delete AFTER DELETE ON memory
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_version_insert AFTER INSERT ON version
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_version_update AFTER UPDATE ON version
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_version_delete AFTER DELETE ON version
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_scope_meta_insert AFTER INSERT ON scope_meta
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_scope_meta_update AFTER UPDATE ON scope_meta
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_scope_meta_delete AFTER DELETE ON scope_meta
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_sync_conflict_insert AFTER INSERT ON sync_conflict
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_sync_conflict_update AFTER UPDATE ON sync_conflict
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;
CREATE TRIGGER IF NOT EXISTS change_seq_sync_conflict_delete AFTER DELETE ON sync_conflict
BEGIN
    UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq';
END;

-- v5 indexes
CREATE INDEX IF NOT EXISTS scope_aliases ON scope_meta(updated_at,updated_device,scope)
    WHERE aliases_json <> '[]';
CREATE INDEX IF NOT EXISTS memory_scope ON memory(scope,kind);
-- v5 local
CREATE TABLE IF NOT EXISTS memory_usage(
    mid TEXT PRIMARY KEY REFERENCES memory(mid) ON DELETE CASCADE,
    last_recalled_at TEXT,
    recall_count INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE IF NOT EXISTS dedup_index(
    mid TEXT PRIMARY KEY REFERENCES memory(mid) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    title_fp TEXT NOT NULL,
    body_fp TEXT NOT NULL,
    norm_ver INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS dedup_title ON dedup_index(scope,kind,title_fp);
CREATE TRIGGER IF NOT EXISTS dedup_move AFTER UPDATE OF scope,kind ON memory
BEGIN
    UPDATE dedup_index SET scope=NEW.scope,kind=NEW.kind WHERE mid=NEW.mid;
END;
-- end v5 local

CREATE TABLE IF NOT EXISTS request_log(
    request_id TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE VIRTUAL TABLE IF NOT EXISTS fts_terms USING fts5(
    terms, singles, identifiers, tokenize='unicode61'
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_tri USING fts5(raw, tokenize='trigram');

CREATE TABLE IF NOT EXISTS md_state(
    mid TEXT PRIMARY KEY REFERENCES memory(mid),
    base_vid INTEGER NOT NULL REFERENCES version(vid),
    file_hash TEXT NOT NULL,
    header_vid INTEGER REFERENCES version(vid)
) STRICT;
CREATE TABLE IF NOT EXISTS md_outbox(
    mid TEXT PRIMARY KEY REFERENCES memory(mid),
    vid INTEGER NOT NULL REFERENCES version(vid),
    failures INTEGER NOT NULL DEFAULT 0 CHECK(failures >= 0)
) STRICT;
CREATE TABLE IF NOT EXISTS md_intent(
    mid TEXT PRIMARY KEY REFERENCES memory(mid),
    vid INTEGER NOT NULL REFERENCES version(vid),
    old_hash TEXT,
    new_hash TEXT NOT NULL,
    nonce TEXT NOT NULL,
    conflict_id INTEGER REFERENCES md_conflict(id),
    resolution TEXT CHECK((conflict_id IS NULL) = (resolution IS NULL)
                          AND resolution IN ('db','file'))
) STRICT;
CREATE TABLE IF NOT EXISTS md_conflict(
    id INTEGER PRIMARY KEY,
    mid TEXT NOT NULL REFERENCES memory(mid),
    base_vid INTEGER,
    db_vid INTEGER NOT NULL REFERENCES version(vid),
    file_hash TEXT,
    file_text TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS md_open ON md_conflict(mid) WHERE resolved_at IS NULL;

-- v6 changes
-- 分叉的 vuid 或槽位冲突的 mid 可能仅见于 sync_conflict，不能外键到当前主链。
CREATE TABLE memory_change(
    change_id TEXT PRIMARY KEY NOT NULL,
    mid TEXT NOT NULL,
    vuid TEXT NOT NULL,
    prev_meta_revision TEXT,
    next_meta_revision TEXT NOT NULL,
    before_json TEXT NOT NULL CHECK(json_valid(before_json) AND json_type(before_json)='object'),
    after_json TEXT NOT NULL CHECK(json_valid(after_json) AND json_type(after_json)='object'),
    operation TEXT NOT NULL,
    source_ref_json TEXT NOT NULL CHECK(json_valid(source_ref_json) AND json_type(source_ref_json)='object'),
    recorded_at TEXT NOT NULL,
    occurred_at TEXT,
    effective_at TEXT NOT NULL,
    origin_device TEXT NOT NULL,
    backfilled INTEGER NOT NULL DEFAULT 0 CHECK(backfilled IN (0,1))
) STRICT;
CREATE INDEX memory_change_mid_time ON memory_change(mid, recorded_at);
