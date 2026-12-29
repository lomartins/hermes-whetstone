"""Small in-memory stand-in for the memory API used by bench/adapters.py (tests only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Item:
    node_id: str
    label: str
    body: str
    score: float
    path: list = field(default_factory=list)
    sensitivity: str = "normal"


@dataclass
class Recall:
    recall_id: str
    mode: str
    items: list
    truncated: bool


class Memory:
    """Word-overlap ranking. Graph mode also lifts direct neighbours of matching nodes."""

    def __init__(self, home=None):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.nodes: dict[str, dict] = {}
        self.edges: list[tuple[str, str, str]] = []
        self.recall_calls: list[tuple[str, str, bool]] = []
        self.add_calls: list[dict] = []

    def add_node(self, kind, label, body="", *, sensitivity="normal", confidence=0.6, evidence=None, actor, reason):
        node_id = f"n{len(self.nodes) + 1}"
        self.nodes[node_id] = {"kind": kind, "label": label, "body": body, "sensitivity": sensitivity}
        self.add_calls.append({"kind": kind, "label": label, "sensitivity": sensitivity,
                               "confidence": confidence, "actor": actor, "reason": reason})
        return node_id

    def link(self, src, dst, rel, *, evidence=None, actor, reason):
        assert src in self.nodes and dst in self.nodes, "link endpoints must exist"
        self.edges.append((src, dst, rel))

    def recall(self, query, *, k=6, max_chars=1200, mode="graph", include_sensitive=False, session_id=None):
        self.recall_calls.append((query, mode, include_sensitive))
        words = set(query.casefold().split())
        base = {}
        for node_id, node in self.nodes.items():
            if node["sensitivity"] == "sensitive" and not include_sensitive:
                continue
            base[node_id] = float(len(words & set(node["body"].casefold().split())))
        scores = dict(base)
        if mode == "graph":
            for src, dst, _ in self.edges:
                for seed, other in ((src, dst), (dst, src)):
                    if base.get(seed, 0) <= 0 or other not in base:
                        continue  # neighbour must exist and not be filtered out as sensitive
                    scores[other] = max(scores.get(other, 0.0), 0.5)
        ranked = sorted((nid for nid, s in scores.items() if s > 0), key=lambda nid: (-scores[nid], nid))
        items = []
        for nid in ranked[:k]:
            node = self.nodes[nid]
            items.append(Item(nid, node["label"], node["body"][:max_chars], scores[nid], [], node["sensitivity"]))
        return Recall("r-test", mode, items, False)

    def close(self):
        pass
