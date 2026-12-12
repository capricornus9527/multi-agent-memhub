CREATE TABLE IF NOT EXISTS memory(
    mid TEXT PRIMARY KEY NOT NULL,
    -- Python 3.12 str.isspace() 的全部 29 个码点，数据库不依赖外部 UDF。
    scope TEXT NOT NULL CHECK(length(trim(scope, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,
        8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    kind TEXT NOT NULL CHECK(kind IN ('decision','pitfall','fact','preference','handoff')),
    slot TEXT CHECK(slot IS NULL OR length(trim(slot, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,
        8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    created_at TEXT NOT NULL,
    UNIQUE(scope, kind, slot),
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
    UNIQUE(mid, rev),
    CHECK((rev = 1) = (supersedes IS NULL)),
    CHECK(supersedes IS NULL OR supersedes <> vid)
) STRICT;

CREATE TRIGGER IF NOT EXISTS version_parent BEFORE INSERT ON version
WHEN NEW.supersedes IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM version WHERE vid=NEW.supersedes AND mid=NEW.mid AND rev+1=NEW.rev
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
PRAGMA user_version=3;
