"""Recall history lives in a different WAL. Store IDs, not a second copy of memory."""
import hashlib
import json
import time

from .audit import pack
from .database import barrier, transaction


def evidence_ids(db,path):
    targets = list(path)
    for a,b in zip(path,path[1:]):
        targets.extend(r[0] for r in db.execute('SELECT id FROM edges WHERE (src=? AND dst=?) OR (src=? AND dst=?)',(a,b,b,a)))
    marks = ','.join('?' for _ in targets)
    return [r[0] for r in db.execute('SELECT id FROM evidence WHERE target_id IN ('+marks+')',targets)]


def record(graph,rid,query,now,session,mode,truncated,items,start):
    rows=[(rid,i.id,i.score,rank,pack(i.path),len(i.body),pack(evidence_ids(graph.db,i.path)))
          for rank,i in enumerate(items,1)]
    with transaction(graph.logs):
        us=(time.perf_counter_ns()-start)//1000
        graph.logs.execute('INSERT INTO recalls VALUES(?,?,?,?,?,?,?)',
                           (rid,now,session,hashlib.sha256(query.encode()).hexdigest(),mode,us,int(truncated)))
        graph.logs.executemany('INSERT INTO recall_items VALUES(?,?,?,?,?,0,0,?,?)',rows)


def explain(graph,session_id,recall_id,node_id,include_sensitive):
    filters,args=[],[]
    for col,value in [('r.session_id',session_id),('r.id',recall_id),('i.node_id',node_id)]:
        if value is not None:
            filters.append(col+'=?')
            args.append(value)
    where=' WHERE '+' AND '.join(filters) if filters else ''
    items=[]
    with barrier(graph.home), graph.transaction(immediate=False):
        for row in graph.logs.execute('''SELECT r.session_id,i.* FROM recalls r
            JOIN recall_items i ON i.recall_id=r.id'''+where+' ORDER BY r.ts,i.rank',args):
            item=dict(row)
            item['path']=json.loads(item.pop('path_json'))
            if not include_sensitive:
                item.pop('session_id')  # Arbitrary host text, not safe metadata.
                if any(graph._hidden(graph._node(ident)) for ident in item['path']):
                    items.append({'recall_id':item['recall_id'], 'node_id':item['node_id'],
                                  'rank':item['rank'], 'redacted':True})
                    continue
            n=graph._node(item['node_id'])
            item['origin'],item['kind']=n['origin'],n['kind']
            item['label'],item['body']=n['label'],n['body'][:item.pop('body_chars')]
            item['evidence']=[dict(e) for e in graph.db.execute('''SELECT * FROM evidence WHERE id IN
                (SELECT value FROM json_each(?))''',(item.pop('evidence_json'),))]
            items.append(item)
    return {'items':items,'notice':'Memory supplied is not proof of influence.'}
