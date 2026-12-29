"""Memory-system adapters for the benchmark (standard library only).

Contract every adapter implements, now and for future systems:

  reset()                    start from an empty memory (a new store)
  ingest(events)             plain dated notes, already in time order, each as
                             {"key", "date", "text", "sensitivity"}
  query(text, budget_chars)  ranked [{"key": note key, "text": injected text}], best first.
                             May return more than fits; bench/run.py trims to the budget
                             itself and scores only what survives.
  stats() -> dict            counters only
  close()                    release resources

An adapter sees notes and questions. It never sees case types, answers, expected or
forbidden keys. Its only structural work is its own: Whetstone's graph mode derives
edges from co-mentioned multi-word capitalised terms (see extract_terms), a rule
every graph-style adapter may use or replace. Nothing is given to any option as a
ready-made graph.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path

# Two or more capitalised words in a row ("Inês Vidal", "Heron Ledger", "Monday Sync").
TERM_RE = re.compile(r"\b[A-Z][\w'-]*(?: [A-Z][\w'-]*)+")
LEADING_STOP = {"The", "A", "O", "Update", "Correction", "Atualização", "Correção", "Entre", "From", "Which", "What", "Qual"}


def fold_text(text: str) -> str:
    stripped = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return stripped.casefold()


def extract_terms(text: str) -> list[str]:
    """Co-mention terms: accent-folded multi-word capitalised phrases, leading stopwords removed."""
    terms = set()
    for match in TERM_RE.finditer(text):
        words = match.group(0).split(" ")
        while words and words[0] in LEADING_STOP:
            words = words[1:]
        if len(words) >= 2:
            terms.add(fold_text(" ".join(words)))
    return sorted(terms)


def scratch_dir() -> Path:
    base = Path(os.environ.get("TMPDIR") or (Path.home() / ".hermes" / "cache" / "scratch"))
    base.mkdir(parents=True, exist_ok=True)
    return base


class Adapter:
    name = "base"

    def reset(self) -> None:
        raise NotImplementedError

    def ingest(self, events: list[dict]) -> None:
        raise NotImplementedError

    def query(self, text: str, budget_chars: int) -> list[dict]:
        raise NotImplementedError

    def stats(self) -> dict:
        return {}

    def close(self) -> None:
        pass


class NoneAdapter(Adapter):
    """No memory at all: the floor. Injects nothing."""

    name = "none"

    def reset(self) -> None:
        self._n = 0

    def ingest(self, events: list[dict]) -> None:
        self._n = len(events)

    def query(self, text: str, budget_chars: int) -> list[dict]:
        return []

    def stats(self) -> dict:
        return {"nodes": 0, "links": 0, "disk_bytes": 0}


class MemoryAdapter(Adapter):
    """hermes-whetstone in one of its recall modes: 'fts' (BM25 + exact match) or 'graph' (spreading)."""

    def __init__(self, mode: str) -> None:
        if mode not in ("fts", "graph"):
            raise ValueError(f"unknown memory mode: {mode!r}")
        self.mode = mode
        self.name = mode
        self._dir: Path | None = None
        self._g = None

    def reset(self) -> None:
        from whetstone.memory import Memory  # imported lazily: tests inject a fake module

        self.close()
        self._dir = Path(tempfile.mkdtemp(prefix="bench-whetstone-", dir=str(scratch_dir())))
        self._g = Memory(home=self._dir)
        self._key_of: dict[str, str] = {}
        self._last_with_term: dict[str, str] = {}
        self._nodes = 0
        self._links = 0

    def ingest(self, events: list[dict]) -> None:
        g = self._g
        for ev in events:
            node = g.add_node(
                "fact", ev["key"], ev["text"], sensitivity=ev["sensitivity"], confidence=0.9,
                actor="bench", reason="benchmark ingest",
            )
            self._key_of[node] = ev["key"]
            self._nodes += 1
            for term in extract_terms(ev["text"]):
                prev = self._last_with_term.get(term)
                if prev is not None:
                    g.link(prev, node, "shares_term", actor="bench", reason="benchmark co-mention")
                    self._links += 1
                self._last_with_term[term] = node

    def query(self, text: str, budget_chars: int) -> list[dict]:
        rec = self._g.recall(text, k=50, max_chars=budget_chars, mode=self.mode, include_sensitive=False)
        return [{"key": self._key_of.get(item.node_id, item.node_id), "text": item.body} for item in rec.items]

    def stats(self) -> dict:
        disk = sum(p.stat().st_size for p in self._dir.rglob("*") if p.is_file()) if self._dir else 0
        return {"nodes": self._nodes, "links": self._links, "disk_bytes": disk}

    def close(self) -> None:
        if self._g is not None:
            closer = getattr(self._g, "close", None)
            if callable(closer):
                closer()
            self._g = None
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None


ADAPTERS = {
    "none": NoneAdapter,
    "fts": lambda: MemoryAdapter("fts"),
    "graph": lambda: MemoryAdapter("graph"),
}


def make_adapter(name: str) -> Adapter:
    if name not in ADAPTERS:
        raise KeyError(f"unknown option {name!r}; known: {', '.join(sorted(ADAPTERS))}")
    return ADAPTERS[name]()
