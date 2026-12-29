"""Private, transactional memory graph. Each Memory owns one SQLite connection."""
import json
import sqlite3
import time
import unicodedata
import uuid

from . import audit
from ..home import data_home
from .database import barrier, connect, private_directory, transaction
from .schema import SCHEMA, RECALL_SCHEMA


def key(text):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD', text.casefold())
                            if not unicodedata.combining(c)).split())


def new_id():
    return uuid.uuid4().hex


class OwnerCapability:
    """Identity token created and retained by trusted host code, never a tool argument.

    This separates model input from host intent; it cannot authenticate the local
    CLI or defend against Python code or another process running as the same user.
    """
    __slots__ = ()


class Memory:
    def __init__(self, home=None, *, owner_capability=None):
        if owner_capability is not None and type(owner_capability) is not OwnerCapability:
            raise ValueError('expected an owner capability object')
        self._owner = owner_capability
        self.home = data_home(home)
        private_directory(self.home)
        self.path = self.home/'engram.sqlite3'
        self._purging = False
        with barrier(self.home, exclusive=True):
            self.db = connect(self.path,SCHEMA,3)
            try:
                self.db.create_function('purge_allowed',0,lambda:int(self._purging))
                self.logs = connect(self.home/'recalls.db',RECALL_SCHEMA,1)
            except BaseException:
                self.db.close()
                raise

    def _actor(self, actor):
        if self._owner is not None and actor is self._owner:
            return 'owner'
        if type(actor) is not str or not actor.strip() or actor.strip().casefold() == 'owner':
            raise ValueError('owner authority requires the host capability')
        return actor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.logs.close()
        self.db.close()

    def transaction(self, immediate=True):
        return transaction(self.db,immediate)

    def _private_read(self, include_sensitive, actor):
        if include_sensitive and (self._owner is None or actor is not self._owner):
            raise ValueError('private history requires the host owner capability')

    @staticmethod
    def _hidden(node):
        return node['sensitivity'] == 'sensitive' or node['status'] in ('retracted','superseded')

    def show(self, node_id, *, include_sensitive=False, actor=None):
        self._private_read(include_sensitive, actor)
        node = self._node(node_id)
        if not include_sensitive and self._hidden(node):
            return {k:node[k] for k in ('id','kind','origin','status','sensitivity')} | {'redacted':True}
        return node

    def _node(self, node_id):
        row = self.db.execute('SELECT * FROM nodes WHERE id=?', (node_id,)).fetchone()
        if row is None:
            raise ValueError('unknown node')
        return dict(row)

    def _active(self, node_id):
        node = self._node(node_id)
        if node['status'] != 'active' or (node['valid_to'] is not None and node['valid_to'] <= time.time()):
            raise ValueError('node is not active')
        return node

    def _evidence(self, typ, target, evidence):
        if evidence is None:
            return None
        data = {'source_ref': evidence} if isinstance(evidence, str) else evidence
        ref = data.get('source_ref')
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError('evidence requires source_ref')
        ident = new_id()
        cursor = self.db.execute('''INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(target_type,target_id,source_ref) DO NOTHING''',
            (ident, typ, target, data.get('source_type','explicit'), ref, data.get('observed_at',time.time()),
             data.get('extractor','manual'), data.get('polarity',1)))
        return ident if cursor.rowcount else None

    def _insert_node(self, kind, label, body, sensitivity, confidence, pinned, aliases, actor, valid_to):
        if not label.strip():
            raise ValueError('label must not be blank')
        if isinstance(aliases, str):
            aliases = [aliases]
        aliases = list(aliases)
        ident, now = new_id(), time.time()
        status = 'proposed' if (pinned or kind in ('decision','constraint')) and actor!='owner' else 'active'
        if not 0 <= confidence <= 1:
            raise ValueError('confidence must be between 0 and 1')
        if actor != 'owner':
            confidence = min(.6, confidence)
        self.db.execute('INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (ident, kind, label, body, sensitivity, confidence, status, int(pinned), now, valid_to,
                         now, now, None, key(label), audit.pack(aliases), 'owner' if actor=='owner' else 'inferred', int(actor=='owner')))
        self.db.executemany('INSERT OR IGNORE INTO aliases VALUES(?,?)', ((key(a),ident) for a in aliases))
        return ident

    def add_node(self, kind, label, body='', *, sensitivity='normal', confidence=0.6, evidence=None,
                 actor, reason, pinned=False, aliases=(), valid_to=None):
        actor = self._actor(actor)
        with self.transaction():
            n = self._insert_node(kind,label,body,sensitivity,confidence,pinned,aliases,actor,valid_to)
            self._evidence('node', n, evidence)
            audit.append(self.db,'add',n,[n],None,self._node(n),actor,reason)
        return n

    def link(self, src, dst, rel, *, evidence=None, actor, reason):
        actor = self._actor(actor)
        if not rel.strip():
            raise ValueError('relation must not be blank')
        with self.transaction():
            self._authorize(self._active(src), actor)
            self._authorize(self._active(dst), actor)
            edge = self.db.execute('SELECT * FROM edges WHERE src=? AND dst=? AND rel=?',(src,dst,rel)).fetchone()
            ident = edge['id'] if edge else new_id()
            ev = self._evidence('edge', ident, evidence)
            if edge and not ev:
                return
            if edge:
                self.db.execute('UPDATE edges SET weight=weight+0.25*(1-weight),last_reinforced=?,evidence_count=evidence_count+1 WHERE id=?', (time.time(),ident))
            else:
                self.db.execute('INSERT INTO edges VALUES(?,?,?,?,?,?,?)', (ident,src,dst,rel,0.5,time.time(),int(ev is not None)))
            after = dict(self.db.execute('SELECT * FROM edges WHERE id=?',(ident,)).fetchone())
            audit.append(self.db,'link',ident,[src,dst],dict(edge) if edge else None,{'edge':after,'evidence_id':ev},actor,reason)

    @staticmethod
    def _authorize(node, actor):
        if (node['confirmed'] or node['pinned'] or node['kind'] in ('decision','constraint')) and actor!='owner':
            raise ValueError('only the owner may edit an authoritative node')

    def confirm(self, node_id, *, actor, reason):
        actor = self._actor(actor)
        if actor!='owner':
            raise ValueError('owner confirmation required')
        with self.transaction():
            old = self._node(node_id)
            if old['status']!='proposed':
                raise ValueError('node is not proposed')
            self.db.execute("UPDATE nodes SET status='active',confirmed=1,updated_at=? WHERE id=?",(time.time(),node_id))
            audit.append(self.db,'confirm',node_id,[node_id],old,self._node(node_id),actor,reason)

    def _hide(self, n, status, successor=None):
        now = time.time()
        self.db.execute('UPDATE nodes SET status=?,valid_to=?,updated_at=?,superseded_by=? WHERE id=?', (status,now,now,successor,n))

    def correct(self, node_id, body, *, actor, reason):
        actor = self._actor(actor)
        with self.transaction():
            old = self._active(node_id)
            self._authorize(old,actor)
            n = self._insert_node(old['kind'],old['label'],body,old['sensitivity'],old['confidence'],old['pinned'],json.loads(old['aliases']),actor,old['valid_to'])
            # Keep edge IDs and their evidence stable across the correction. Both
            # assignments use the original row, including self-loops.
            now = time.time()
            self.db.execute("""UPDATE edges SET src=CASE WHEN src=:old THEN :new ELSE src END,
                dst=CASE WHEN dst=:old THEN :new ELSE dst END
                WHERE (src=:old OR dst=:old) AND EXISTS (SELECT 1 FROM nodes p
                WHERE p.id=CASE WHEN src=:old THEN dst ELSE src END AND p.status='active'
                AND (p.valid_to IS NULL OR p.valid_to>:now))""",{'old':node_id,'new':n,'now':now})
            self.db.execute('DELETE FROM aliases WHERE node_id=?',(node_id,))
            self.db.execute("UPDATE nodes SET aliases='[]' WHERE id=?",(node_id,))
            self._hide(node_id,'superseded',n)
            audit.append(self.db,'correct',node_id,[node_id,n],old,{'old':self._node(node_id),'new':self._node(n)},actor,reason)
        return n

    def retract(self, node_id, *, actor, reason):
        actor = self._actor(actor)
        with self.transaction():
            old = self._active(node_id)
            self._authorize(old,actor)
            self._hide(node_id,'retracted')
            audit.append(self.db,'retract',node_id,[node_id],old,self._node(node_id),actor,reason)

    def recall(self, query, *, k=6, max_chars=1200, mode='fts', include_sensitive=False, session_id=None, actor=None):
        self._private_read(include_sensitive, actor)
        from .recall import retrieve
        return retrieve(self, query, k=k, max_chars=max_chars, mode=mode,
                        include_sensitive=include_sensitive, session_id=session_id)

    def why(self, session_id=None, recall_id=None, node_id=None, *, include_sensitive=False, actor=None):
        self._private_read(include_sensitive, actor)
        from .recall_log import explain
        return explain(self,session_id,recall_id,node_id,include_sensitive)

    def mark_used(self, recall_id, node_id):
        # Pure annotation: deliberately no connection to the graph writer.
        if not self.logs.execute('UPDATE recall_items SET used=1 WHERE recall_id=? AND node_id=?',(recall_id,node_id)).rowcount:
            raise ValueError('unknown recall item')

    def purge(self, node_id, *, actor, reason):
        actor = self._actor(actor)
        if not actor or not reason:
            raise ValueError('actor and reason are required')
        with barrier(self.home,exclusive=True):
            with self.transaction():
                already = self.db.execute("SELECT 1 FROM event_headers WHERE action='purge' AND target=?",(node_id,)).fetchone()
                versions = []
                if not already:
                    self._node(node_id)
                    versions = [r[0] for r in self.db.execute("""WITH RECURSIVE chain(id) AS (
                        VALUES(?) UNION SELECT n.id FROM nodes n JOIN chain ON n.superseded_by=chain.id
                        UNION SELECT n.superseded_by FROM nodes n JOIN chain ON n.id=chain.id
                        WHERE n.superseded_by IS NOT NULL) SELECT id FROM chain""", (node_id,))]
                    for ident in versions:
                        self._authorize(self._node(ident), actor)
                    # Commit erasure of history first: a crash can lose a log,
                    # but cannot leave a live log pointing to a purged node.
                    self.logs.execute("""DELETE FROM recalls WHERE id IN (SELECT i.recall_id FROM recall_items i,
                        json_each(i.path_json) p WHERE p.value IN (SELECT value FROM json_each(?)))""", (audit.pack(versions),))
                    for ident in versions:
                        self._erase_node(ident)
            for db in (self.db,self.logs):
                if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                    raise RuntimeError('logical purge committed; checkpoint blocked; retry purge after readers close')

        return len(versions)

    def _erase_node(self,node_id):
        edges=[r[0] for r in self.db.execute('SELECT id FROM edges WHERE src=? OR dst=?',(node_id,node_id))]
        scope=[node_id,*edges]
        self.db.execute('DELETE FROM evidence WHERE target_id IN (SELECT value FROM json_each(?))',(audit.pack(scope),))
        self.db.execute('DELETE FROM nodes WHERE id=?',(node_id,))
        self._purging=True
        try:
            self.db.execute("""DELETE FROM event_payloads WHERE seq IN (SELECT h.seq FROM event_headers h,json_each(h.scope) s
                WHERE s.value=? OR h.target IN (SELECT value FROM json_each(?)))""",(node_id,audit.pack(edges)))
        finally:
            self._purging=False
        # Even the caller's reason and actor can repeat the erased text.
        audit.append(self.db,'purge',node_id,scope,None,None,'redacted','content erased')

    def stats(self):
        counts={t:self.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('nodes','edges','evidence','events')}
        counts.update({t:self.logs.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('recalls','recall_items')})
        return counts

    def log(self, *, include_sensitive=False, actor=None):
        self._private_read(include_sensitive, actor)
        if include_sensitive:
            return [dict(r) for r in self.db.execute('SELECT * FROM events ORDER BY seq')]
        rows = self.db.execute("""SELECT e.*, EXISTS(SELECT 1 FROM json_each(e.scope) s
            JOIN nodes n ON n.id=s.value WHERE n.sensitivity='sensitive'
            OR n.status IN ('retracted','superseded')) AS hidden FROM events e ORDER BY seq""")
        return [({'seq':r['seq'], 'target':r['target'], 'action':r['action'], 'redacted':True}
                 if r['hidden'] else {k:r[k] for k in r.keys() if k!='hidden'}) for r in rows]

    def verify(self):
        with barrier(self.home), self.transaction():
            try:
                errors = audit.check(self.db)
            except (ValueError,TypeError,sqlite3.DatabaseError):
                errors = ['malformed event chain or payload']
            if self.logs.execute('PRAGMA foreign_key_check').fetchone():
                errors.append('orphan recall item')
            for (node_id,) in self.logs.execute('SELECT node_id FROM recall_items UNION SELECT j.value FROM recall_items i,json_each(i.path_json) j'):
                if not self.db.execute('SELECT 1 FROM nodes WHERE id=?',(node_id,)).fetchone():
                    errors.append('orphan recall path')
                    break
            if self.db.execute('PRAGMA foreign_key_check').fetchone():
                errors.append('orphan reference')
            if self.db.execute('''SELECT 1 FROM evidence e WHERE (target_type='node' AND NOT EXISTS
                (SELECT 1 FROM nodes WHERE id=e.target_id)) OR (target_type='edge' AND NOT EXISTS
                (SELECT 1 FROM edges WHERE id=e.target_id)) LIMIT 1''').fetchone():
                errors.append('orphan evidence')
            if self.db.execute('SELECT 1 FROM edges WHERE NOT(weight>0 AND weight<=1) LIMIT 1').fetchone():
                errors.append('invalid weight')
            try:
                self.db.execute("INSERT INTO node_fts(node_fts,rank) VALUES('integrity-check',1)")
            except sqlite3.DatabaseError:
                errors.append('FTS drift')
        return {'ok':not errors,'errors':errors}
