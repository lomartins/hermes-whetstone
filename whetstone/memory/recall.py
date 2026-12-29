"""Lexical retrieval and bounded personalized PageRank, with a shared ranker."""
from collections import defaultdict
from dataclasses import asdict, dataclass
from html import escape
import math
import re
import time

from .database import barrier
from .recall_log import record
from .store import key, new_id

MAX_VISITED, MAX_PUSHES, MAX_FANOUT = 128, 64, 32
MIN_CONFIDENCE = .25
OPEN, CLOSE = '<reference-data>\n', '\n</reference-data>'
HALF_DAYS = {'person':365,'project':90,'interest':120,'preference':180,'trait':365,
             'goal':90,'fact':180,'tool':120,'place':365,'topic':180}
STOP = frozenset('a an the is are what which how of in or and not to for with do does my me i o os as de da do das dos e em que para um uma'.split())


@dataclass
class RecallItem:
    node_id: str
    kind: str
    label: str
    body: str
    score: float
    path: list[str]
    sensitivity: str
    origin: str

    @property
    def id(self):
        return self.node_id


@dataclass
class Recall:
    recall_id: str
    mode: str
    items: list[RecallItem]
    truncated: bool
    latency_us: int
    pushes: int
    visited: int

    @property
    def text(self):
        return OPEN+'\n'.join(prefix(i.origin,i.kind)+escape(i.label,quote=False)+': '+escape(i.body,quote=False) for i in self.items)+CLOSE if self.items else ''

    def to_dict(self):
        return {**asdict(self),'text':self.text}


def prefix(origin, kind):
    return f'[inferred {kind}] ' if origin == 'inferred' else ''


def decay(node, stamp, now):
    if node['pinned'] or node['kind'] in ('decision','constraint'):
        return 1.
    return 2.0 ** (-max(0.,now-stamp)/(86400*HALF_DAYS.get(node['kind'],180)))


def seeds(db, query, private, limit, now):
    eligible = "n.status='active' AND n.confidence>=? AND (n.valid_to IS NULL OR n.valid_to>?)" + ('' if private else " AND n.sensitivity!='sensitive'")
    # Preserve the original indexed lexical plan for a homogeneous corpus.
    mixed = all(db.execute('SELECT 1 FROM nodes WHERE confirmed=? LIMIT 1', (tier,)).fetchone()
                for tier in (1, 0))
    tier_order = 'n.confirmed DESC,' if mixed else ''
    q = key(query[:4096])
    rows = db.execute(f'''SELECT n.* FROM nodes n WHERE {eligible} AND n.id IN (
        SELECT id FROM nodes WHERE label_key=? UNION SELECT node_id FROM aliases WHERE alias=?)
        ORDER BY {tier_order}n.confidence DESC,n.id LIMIT ?''',(MIN_CONFIDENCE,now,q,q,limit))
    nodes = {r['id']:r for r in rows}
    lexical = dict.fromkeys(nodes,1.)
    words = list(dict.fromkeys(re.findall(r'[^\W_]+',q)))[:32]
    words = [w for w in words if w not in STOP]
    if words:
        # Quote individual unicode words; untrusted input is never FTS syntax.
        expr = ' OR '.join('"'+w+'"' for w in words)
        rows = db.execute(f'''SELECT n.*,rank AS bm FROM node_fts JOIN nodes n ON n.rowid=node_fts.rowid
            WHERE node_fts MATCH ? AND rank MATCH 'bm25(6,1,4)' AND {eligible}
            ORDER BY {tier_order}rank LIMIT ?''',(expr,MIN_CONFIDENCE,now,limit))
        best = None
        for row in rows:
            bm = max(1e-15,-row['bm'])
            if best is None:
                best = bm
            n = row['id']
            nodes[n] = row
            lexical.setdefault(n,.82*bm/best)
    ordered = sorted(lexical,key=lambda n:(-nodes[n]['confirmed'],-lexical[n],n))[:limit]
    return {n:nodes[n] for n in ordered},{n:lexical[n] for n in ordered}


def spread(db, nodes, lexical, paths, private, now):
    """Reserve alpha per push, pass residual downstream; hubs retain extra mass.

    An outgoing row scan is itself bounded before filtering. At oversized hubs
    the index-ordered prefix is an approximation, explicitly marked truncated.
    Missing/decayed transition mass stays at the current node, so decay does
    not disappear even when there is only one neighbor.
    """
    total = sum(lexical.values())
    residual = {n:v/total for n,v in lexical.items()}
    scores, strongest = defaultdict(float), dict(residual)
    pushes, truncated = 0, False
    while residual and pushes < MAX_PUSHES:
        n = max(residual,key=residual.get)
        mass = residual.pop(n)
        if mass < .0005:
            scores[n] += mass
            break
        pushes += 1
        outgoing, effective = [], []
        origin = nodes[n]
        for endpoint,other,damping in [('src','dst',1.),('dst','src',.45)]:
            rows=db.execute(f"""SELECT e.weight,e.last_reinforced,n.* FROM
                (SELECT {other} AS neighbor,weight,last_reinforced FROM edges WHERE {endpoint}=?
                ORDER BY {other},rel LIMIT ?) e JOIN nodes n ON n.id=e.neighbor""",(n,MAX_FANOUT+1)).fetchall()
            if len(rows)>MAX_FANOUT:
                truncated=True
            for r in rows[:MAX_FANOUT]:
                if (r['status']!='active' or r['confidence']<MIN_CONFIDENCE or
                    (r['valid_to'] is not None and r['valid_to']<=now) or
                    (not private and r['sensitivity']=='sensitive')):
                    continue
                # Since each endpoint sees the same edge age, taking the max
                # chooses the longer half-life (including an infinite one).
                factor=max(decay(origin,r['last_reinforced'],now),decay(r,r['last_reinforced'],now))
                effective.append(damping*r['weight']*factor)
                outgoing.append(r)
        denominator = max(1.,sum(effective))*max(1.,math.log2(1+len(outgoing))/2.)
        retained = mass
        for r,w in zip(outgoing,effective):
            dst = r['id']
            if dst not in nodes and len(nodes)>=MAX_VISITED:
                truncated = True
                continue
            share = mass*.75*w/denominator
            if share<=0:
                continue
            retained -= share
            residual[dst] = residual.get(dst,0.)+share
            nodes[dst] = r
            if dst not in paths or (share>strongest.get(dst,0) and dst not in paths[n] and dst not in lexical):
                paths[dst] = paths[n]+[dst]
                strongest[dst] = share
        scores[n] += retained
    if pushes==MAX_PUSHES and residual:
        truncated=True
    for n,mass in residual.items():
        scores[n]+=mass
    return scores,pushes,truncated


def retrieve(graph, query, *, k=6, max_chars=1200, mode='graph', include_sensitive=False, session_id=None):
    if mode not in ('fts','graph') or k<0 or max_chars<0:
        raise ValueError('expected graph or fts, and non-negative budgets')
    start = time.perf_counter_ns()
    with barrier(graph.home), graph.transaction(immediate=False):
        db,now=graph.db,time.time()
        limit=max(12,2*k)
        nodes,lex=seeds(db,query,include_sensitive,min(limit,64) if mode=='graph' else limit,now)
        paths={n:[n] for n in nodes}
        scores,pushes,truncated={},0,False
        if mode=='graph' and nodes:
            scores,pushes,truncated=spread(db,nodes,lex,paths,include_sensitive,now)
        peak=max(scores.values(),default=1.) or 1.
        ranks={}
        for n,r in nodes.items():
            quality=(.65+.35*r['confidence'])*(.85+.15*decay(r,r['updated_at'],now))
            ranks[n]=quality*(lex.get(n,0.)+.75*scores.get(n,0.)/peak)
        floor = min((ranks[n] for n in nodes if nodes[n]['confirmed']), default=None)
        if floor is not None:
            for n in nodes:
                if not nodes[n]['confirmed']:
                    ranks[n] = .5 * floor * (ranks[n] / (1 + ranks[n]))
        items=[]
        remaining=max_chars-len(OPEN)-len(CLOSE)
        for n in sorted(ranks,key=lambda n:(-ranks[n],n)):
            if len(items)>=k:
                break
            r=nodes[n]
            room=remaining-len(prefix(r['origin'],r['kind']))-len(escape(r['label'],quote=False))-2-int(bool(items))
            if room<0:
                continue
            body=r['body'][:room]
            size=len(escape(body,quote=False))
            if size>room:
                lo,hi=0,len(body)
                while lo<hi:
                    mid=(lo+hi+1)//2
                    if len(escape(body[:mid],quote=False))<=room:
                        lo=mid
                    else:
                        hi=mid-1
                body=body[:lo]
                size=len(escape(body,quote=False))
            remaining=room-size
            items.append(RecallItem(n,r['kind'],r['label'],body,ranks[n],paths[n],r['sensitivity'],r['origin']))
        rid=new_id()
        record(graph,rid,query,now,session_id,mode,truncated,items,start)
    return Recall(rid,mode,items,truncated,(time.perf_counter_ns()-start)//1000,pushes,len(nodes))
