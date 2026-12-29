"""Immutable event headers commit to detachable payloads.

The chain covers the prior hash, sequence, timestamp, action, opaque target and
node scope, and SHA-256 of canonical JSON [random salt,actor,before,after,reason]. A purge
removes payloads and their salts scoped to the node but leaves their digests in the chain. The
verifier permits missing payloads only with a later purge in the same scope.
This detects inconsistencies, not a complete rewrite by the database owner;
there is no external trust anchor. Digests are not encryption.
"""
import hashlib
import json
import secrets
import time


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(pack(value).encode()).hexdigest()


def append(db, action, target, scope, before, after, actor, reason):
    if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
        raise ValueError('actor and reason are required')
    tip = db.execute('SELECT seq,hash FROM event_headers ORDER BY seq DESC LIMIT 1').fetchone()
    seq, prev = (tip[0]+1, tip[1]) if tip else (1, '0'*64)
    salt = secrets.token_hex(32)
    payload = [salt, actor, before, after, reason]
    header = [seq, time.time(), action, target, sorted(set(scope)), digest(payload), prev]
    db.execute('INSERT INTO event_headers VALUES(?,?,?,?,?,?,?,?)',
               (*header[:4], pack(header[4]), *header[5:], digest(header)))
    db.execute('INSERT INTO event_payloads VALUES(?,?,?,?,?,?)', (seq, actor, pack(before), pack(after), reason, salt))
    return seq


def check(db):
    errors = []
    purges = {r[0]:r[1] for r in db.execute("SELECT j.value,max(h.seq) FROM event_headers h,json_each(h.scope) j WHERE action='purge' GROUP BY j.value")}
    prev = '0'*64
    for seq, r in enumerate(db.execute('SELECT * FROM events ORDER BY seq'), 1):
        scope = json.loads(r['scope'])
        header = [r['seq'], r['ts'], r['action'], r['target'], scope, r['payload_digest'], prev]
        if r['seq'] != seq or r['prev_hash'] != prev or r['hash'] != digest(header):
            errors.append(f'event {seq}: chain mismatch')
        if r['actor'] is None:
            if not any(purges.get(n, 0) > seq for n in [*scope,r['target']]):
                errors.append(f'event {seq}: payload missing')
        elif digest([r['salt'],r['actor'], json.loads(r['before_json']), json.loads(r['after_json']), r['reason']]) != r['payload_digest']:
            errors.append(f'event {seq}: payload mismatch')
        prev = r['hash']
    return errors
