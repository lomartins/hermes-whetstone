"""Private SQLite schema. FTS indexes the same rows used by both recall modes."""

KINDS = ('person','project','interest','preference','trait','decision','goal','fact','constraint','tool','place','topic')
SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE nodes (
 id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL CHECK(kind IN {KINDS}),
 label TEXT NOT NULL, body TEXT NOT NULL, sensitivity TEXT NOT NULL CHECK(sensitivity IN ('normal','personal','sensitive')),
 confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1), status TEXT NOT NULL CHECK(status IN ('active','proposed','superseded','retracted')),
 pinned INTEGER NOT NULL DEFAULT 0, valid_from REAL NOT NULL, valid_to REAL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, superseded_by TEXT REFERENCES nodes(id) ON DELETE SET NULL,
 label_key TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
 origin TEXT NOT NULL CHECK(origin IN ('owner','inferred')), confirmed INTEGER NOT NULL CHECK(confirmed IN (0,1)));
CREATE INDEX node_confirmed ON nodes(confirmed);
CREATE INDEX node_label ON nodes(label_key);
CREATE TABLE aliases (alias TEXT NOT NULL, node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE, PRIMARY KEY(alias,node_id));
CREATE VIRTUAL TABLE node_fts USING fts5(label,body,aliases,content='nodes',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
INSERT INTO node_fts(node_fts, rank) VALUES('secure-delete', 1);
CREATE TRIGGER node_insert AFTER INSERT ON nodes BEGIN
 INSERT INTO node_fts(rowid,label,body,aliases) VALUES(new.rowid,new.label,new.body,new.aliases); END;
CREATE TRIGGER node_delete AFTER DELETE ON nodes BEGIN
 INSERT INTO node_fts(node_fts,rowid,label,body,aliases) VALUES('delete',old.rowid,old.label,old.body,old.aliases); END;
CREATE TRIGGER node_update AFTER UPDATE OF label,body,aliases ON nodes BEGIN
 INSERT INTO node_fts(node_fts,rowid,label,body,aliases) VALUES('delete',old.rowid,old.label,old.body,old.aliases);
 INSERT INTO node_fts(rowid,label,body,aliases) VALUES(new.rowid,new.label,new.body,new.aliases); END;
CREATE TABLE edges (id TEXT UNIQUE NOT NULL,src TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
 dst TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,rel TEXT NOT NULL,weight REAL NOT NULL CHECK(weight>0 AND weight<=1),
 last_reinforced REAL NOT NULL,evidence_count INTEGER NOT NULL,PRIMARY KEY(src,dst,rel));
CREATE INDEX edge_dst ON edges(dst,src,rel);
CREATE TABLE evidence (id TEXT PRIMARY KEY,target_type TEXT NOT NULL CHECK(target_type IN ('node','edge')),target_id TEXT NOT NULL,
 source_type TEXT NOT NULL,source_ref TEXT NOT NULL,observed_at REAL NOT NULL,extractor TEXT NOT NULL,polarity INTEGER NOT NULL,
 UNIQUE(target_type,target_id,source_ref));
CREATE TABLE event_headers (seq INTEGER PRIMARY KEY,ts REAL NOT NULL,action TEXT NOT NULL,target TEXT NOT NULL,
 scope TEXT NOT NULL,payload_digest TEXT NOT NULL,prev_hash TEXT NOT NULL,hash TEXT NOT NULL);
CREATE TABLE event_payloads (seq INTEGER PRIMARY KEY REFERENCES event_headers(seq),actor TEXT NOT NULL,
 before_json TEXT NOT NULL,after_json TEXT NOT NULL,reason TEXT NOT NULL,salt TEXT NOT NULL);
CREATE VIEW events AS SELECT h.*,p.actor,p.before_json,p.after_json,p.reason,p.salt FROM event_headers h LEFT JOIN event_payloads p USING(seq);
CREATE TRIGGER append_in_order BEFORE INSERT ON event_headers
 WHEN new.seq != (SELECT coalesce(max(seq),0)+1 FROM event_headers)
 BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER immutable_update BEFORE UPDATE ON event_headers BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER immutable_delete BEFORE DELETE ON event_headers BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER event_update INSTEAD OF UPDATE ON events BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER event_delete INSTEAD OF DELETE ON events BEGIN SELECT RAISE(ABORT,'events are append-only'); END;
CREATE TRIGGER payload_replace BEFORE INSERT ON event_payloads WHEN EXISTS(SELECT 1 FROM event_payloads WHERE seq=new.seq)
 BEGIN SELECT RAISE(ABORT,'immutable event payload'); END;
CREATE TRIGGER payload_update BEFORE UPDATE ON event_payloads BEGIN SELECT RAISE(ABORT,'immutable event payload'); END;
CREATE TRIGGER payload_delete BEFORE DELETE ON event_payloads WHEN NOT purge_allowed() BEGIN SELECT RAISE(ABORT,'purge required'); END;
PRAGMA user_version=3;
COMMIT;
"""

RECALL_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE recalls (id TEXT PRIMARY KEY,ts REAL NOT NULL,session_id TEXT,query_hash TEXT NOT NULL,mode TEXT NOT NULL,
 latency_us INTEGER NOT NULL,truncated INTEGER NOT NULL);
CREATE INDEX recall_session ON recalls(session_id,ts);
CREATE TABLE recall_items (recall_id TEXT NOT NULL REFERENCES recalls(id) ON DELETE CASCADE,node_id TEXT NOT NULL,
 score REAL NOT NULL,rank INTEGER NOT NULL,path_json TEXT NOT NULL,injected INTEGER NOT NULL,used INTEGER NOT NULL,body_chars INTEGER NOT NULL,evidence_json TEXT NOT NULL,
 PRIMARY KEY(recall_id,node_id));
PRAGMA user_version=1;
COMMIT;
"""
