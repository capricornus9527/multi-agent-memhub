CREATE TABLE IF NOT EXISTS archive_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS conversations(
    cid TEXT PRIMARY KEY, platform TEXT NOT NULL, surface TEXT NOT NULL,
    external_id TEXT NOT NULL, account_sig TEXT NOT NULL, scope TEXT, cwd TEXT,
    origin_kind TEXT NOT NULL CHECK(origin_kind IN ('user','subagent','machine','relay','unknown')),
    title_raw TEXT NOT NULL, title_display TEXT NOT NULL, title_locked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','archived','hidden_deleted','source_unavailable')),
    miss_count INTEGER NOT NULL DEFAULT 0, archived_at TEXT, content_hash TEXT NOT NULL,
    model_observed TEXT, meta_json TEXT NOT NULL,
    UNIQUE(platform,surface,account_sig,external_id)
);
CREATE INDEX IF NOT EXISTS by_activity ON conversations(origin_kind,updated_at DESC,cid);
CREATE INDEX IF NOT EXISTS by_project ON conversations(scope,cwd,updated_at DESC);

CREATE TABLE IF NOT EXISTS turns(
    tid INTEGER PRIMARY KEY, cid TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
    seq INTEGER NOT NULL, role TEXT NOT NULL, created_at TEXT NOT NULL,
    text_body TEXT NOT NULL, tool_summary TEXT, snippet_hash TEXT NOT NULL, UNIQUE(cid,seq)
);
CREATE TABLE IF NOT EXISTS chapters(
    chid INTEGER PRIMARY KEY, cid TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
    seq INTEGER NOT NULL, start_seq INTEGER NOT NULL, end_seq INTEGER NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT NOT NULL, heading TEXT NOT NULL,
    summary TEXT, keywords_json TEXT NOT NULL DEFAULT '[]', generated_by TEXT NOT NULL DEFAULT 'local',
    UNIQUE(cid,seq), CHECK(start_seq>0 AND end_seq>=start_seq)
);
CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts_terms USING fts5(terms,singles,identifiers);
CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts_tri USING fts5(body,tokenize='trigram');
INSERT INTO archive_fts_terms(archive_fts_terms,rank) VALUES('secure-delete',1);
INSERT INTO archive_fts_tri(archive_fts_tri,rank) VALUES('secure-delete',1);
CREATE TRIGGER IF NOT EXISTS remove_chapter_index AFTER DELETE ON chapters BEGIN
    DELETE FROM archive_fts_terms WHERE rowid=old.chid;
    DELETE FROM archive_fts_tri WHERE rowid=old.chid;
END;

CREATE TABLE IF NOT EXISTS tombstones(
    tid INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('hidden_session','purged_range','retracted_belief')),
    target_key TEXT NOT NULL, fingerprint TEXT NOT NULL, reason TEXT NOT NULL,
    created_at TEXT NOT NULL, device_id TEXT NOT NULL, UNIQUE(kind,target_key,fingerprint)
);
CREATE INDEX IF NOT EXISTS suppressed ON tombstones(target_key,kind);
CREATE TABLE IF NOT EXISTS dormant_associations(
    aid INTEGER PRIMARY KEY, source_cid TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
    target_scope TEXT, trigger_tags_json TEXT, insight TEXT, prior_limit TEXT,
    status TEXT NOT NULL CHECK(status IN ('active','surfaced','dismissed')), created_at TEXT NOT NULL
);
PRAGMA user_version=1;
