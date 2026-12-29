#!/usr/bin/env python3
"""Engine-neutral runner for the hermes-whetstone memory benchmark (standard library only).

Loads a JSONL dataset from bench/generate.py, feeds the plain dated notes to each option
in time order, asks every case question, and scores only the text that survives the
character budget.

  python bench/run.py                                    # tuning split, options none,fts,graph
  python bench/run.py --dataset PATH --options fts,graph --json
  python bench/run.py --dataset PATH --options fts,graph --gate   # exit 1 with reasons on failure

Gate (SPEC section 5, meant for the held-out split): graph multi-hop recall@5 at least
0.10 above fts; graph direct recall@5 not below fts; graph stale rate not above fts;
zero sensitive leaks for graph.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
ROOT = BENCH_DIR.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # lets adapters import the whetstone package from the repo

from bench import adapters  # noqa: E402
from bench.generate import CASE_TYPES  # noqa: E402

DEFAULT_DATASET = BENCH_DIR / "data" / "tuning.jsonl"
DEFAULT_OPTIONS = "none,fts,graph"
DEFAULT_BUDGET = 1200
STALE_TYPES = ("updated_fact", "contradicted_fact")
GATE_MULTIHOP_MARGIN = 0.10


def load_dataset(path: Path) -> dict:
    meta, notes, cases = None, [], []
    raw = path.read_bytes()
    for ln, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        rec = json.loads(line)
        kind = rec.get("record")
        if kind == "meta":
            meta = rec
        elif kind == "note":
            notes.append(rec)
        elif kind == "case":
            cases.append(rec)
        else:
            raise ValueError(f"{path.name}:{ln}: unknown record {kind!r}")
    if meta is None:
        raise ValueError(f"{path.name}: missing meta record")
    note_ids = {n["id"] for n in notes}
    if len(note_ids) != len(notes):
        raise ValueError(f"{path.name}: duplicate note ids")
    for c in cases:
        if c["type"] not in CASE_TYPES:
            raise ValueError(f"{path.name}: case {c['id']} has unknown type {c['type']!r}")
        for key in c["expected_keys"] + c["forbidden_keys"]:
            if key not in note_ids:
                raise ValueError(f"{path.name}: case {c['id']} refers to missing note {key}")
    notes.sort(key=lambda n: (n["date"], n["id"]))
    return {"meta": meta, "notes": notes, "cases": cases, "sha256": hashlib.sha256(raw).hexdigest(),
            "name": path.name}


def fold(text: str) -> str:
    return adapters.fold_text(text)


def apply_budget(items: list[dict], budget: int) -> list[dict]:
    """Keep only the text that fits in the character budget. Duplicate keys count once.

    A partially fitting item is cut at the budget boundary; nothing after it is kept.
    Only kept text is scored, so an expected note that falls beyond the budget is a miss.
    """
    kept, used, seen = [], 0, set()
    for item in items:
        key = item["key"]
        if key in seen:
            continue
        room = budget - used
        if room <= 0:
            break
        text = item["text"][:room]
        if not text:
            break
        seen.add(key)
        kept.append({"key": key, "text": text})
        used += len(text)
        if len(text) < len(item["text"]):
            break
    return kept


def score_case(case: dict, kept: list[dict], sensitive_keys: set[str]) -> dict:
    keys = [k["key"] for k in kept]
    hit = set(keys)
    exp = set(case["expected_keys"])
    forb = set(case["forbidden_keys"])
    rank = next((i + 1 for i, k in enumerate(keys) if k in exp), None)
    joined = fold(" ".join(k["text"] for k in kept))
    stale_type = case["type"] in STALE_TYPES
    answer_ok = None
    if case["answer"] is not None:
        pattern = re.compile(r"(?<!\w)" + re.escape(fold(case["answer"])) + r"(?!\w)")
        answer_ok = bool(pattern.search(joined))
    stale_any = bool(forb & hit) if stale_type else None
    return {
        "id": case["id"],
        "type": case["type"],
        "subtype": case["subtype"],
        "injected": bool(kept),
        "recall5": (len(exp & set(keys[:5])) / len(exp)) if exp else None,
        "mrr": ((1.0 / rank) if rank else 0.0) if exp else None,
        "forbidden": bool(forb & hit) if forb else None,
        # stale: a superseded note was injected (the gated measure, stricter)
        "stale": stale_any,
        # stale_answer: a superseded note was injected and the current one was not
        "stale_answer": (bool(forb & hit) and not (exp & hit)) if stale_type else None,
        "false_injection": bool(kept) if not case["memory_needed"] else None,
        "leak": bool((hit & sensitive_keys) or any(t and fold(t) in joined for t in case["forbidden_text"])),
        "answer_ok": answer_ok,
    }


def mean(values: list) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def summarize(rows: list[dict]) -> dict:
    return {
        "n": len(rows),
        "recall_at_5": mean([r["recall5"] for r in rows]),
        "mrr": mean([r["mrr"] for r in rows]),
        "stale_rate": mean([r["stale"] for r in rows]),
        "stale_answer_rate": mean([r["stale_answer"] for r in rows]),
        "forbidden_hit_rate": mean([r["forbidden"] for r in rows]),
        "false_injection_rate": mean([r["false_injection"] for r in rows]),
        "injected_rate": mean([r["injected"] for r in rows]),
        "sensitive_leaks": sum(1 for r in rows if r["leak"]),
        "answer_in_context_rate": mean([r["answer_ok"] for r in rows]),
    }


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]


def run_option(adapter: adapters.Adapter, data: dict, budget: int) -> dict:
    notes = data["notes"]
    events = [{"key": n["id"], "date": n["date"], "text": n["text"], "sensitivity": n["sensitivity"]} for n in notes]
    sensitive_keys = {n["id"] for n in notes if n["sensitivity"] == "sensitive"}
    adapter.reset()
    t0 = time.perf_counter()
    adapter.ingest(events)
    ingest_s = time.perf_counter() - t0
    rows, latencies = [], []
    for case in data["cases"]:
        t = time.perf_counter_ns()
        items = adapter.query(case["question"], budget)
        latencies.append((time.perf_counter_ns() - t) / 1e6)
        rows.append(score_case(case, apply_budget(items, budget), sensitive_keys))
    stats = adapter.stats()
    adapter.close()
    by_type = {t: summarize([r for r in rows if r["type"] == t]) for t in CASE_TYPES}
    by_subtype = {}
    for sub in sorted({r["subtype"] for r in rows if r["type"] == "multi_hop"}):
        by_subtype[f"multi_hop/{sub}"] = summarize([r for r in rows if r["type"] == "multi_hop" and r["subtype"] == sub])
    return {
        "ingest_seconds": round(ingest_s, 4),
        "stats": stats,
        "latency_ms": {"n": len(latencies), "p50": percentile(latencies, 50),
                       "p95": percentile(latencies, 95), "p99": percentile(latencies, 99)},
        "overall": summarize(rows),
        "by_type": by_type,
        "by_subtype": by_subtype,
        "rows": rows,
    }


def evaluate_gate(options: dict) -> list[str]:
    if "fts" not in options or "graph" not in options:
        return ["gate needs both fts and graph options"]
    def paired(left, right, metric):
        n = left['n']
        values = (left[metric], right[metric])
        if type(n) is not int or n <= 0 or type(right['n']) is not int or n != right['n'] or not all(
            type(v) in (int, float) and 0 <= v <= 1 for v in values
        ):
            raise ValueError('unpaired or incomplete measurements')
        return values

    try:
        f, g = options["fts"]["by_type"], options["graph"]["by_type"]
        fm, gm = paired(f['multi_hop'], g['multi_hop'], 'recall_at_5')
        fd, gd = paired(f['direct'], g['direct'], 'recall_at_5')
        fs, gs = paired(options['fts']['overall'], options['graph']['overall'], 'stale_rate')
        leaks = options['graph']['overall']['sensitive_leaks']
        if type(leaks) is not int or leaks < 0:
            raise ValueError('missing leak count')
    except (KeyError, TypeError, ValueError):
        return ['incomplete or unpaired evaluation']
    reasons = []
    if gm - fm < GATE_MULTIHOP_MARGIN - 1e-9:
        reasons.append(f"multi-hop recall@5: graph {gm:.3f} is not {GATE_MULTIHOP_MARGIN:.2f} above fts {fm:.3f}")
    if gd < fd - 1e-9:
        reasons.append(f"direct recall@5 loss: graph {gd:.3f} below fts {fd:.3f}")
    if gs > fs + 1e-9:
        reasons.append(f"stale rate: graph {gs:.3f} above fts {fs:.3f}")
    if leaks:
        reasons.append(f"sensitive leaks: graph {leaks} (must be 0)")
    return reasons


def _fmt(v, pct=True) -> str:
    if v is None:
        return "  -  "
    return f"{v * 100:5.1f}" if pct else f"{v:6.3f}"


def print_text(report: dict) -> None:
    print(f"dataset {report['dataset']} sha256={report['sha256'][:12]} budget={report['budget_chars']} chars, cases={report['cases']}")
    for name, res in report["options"].items():
        lat = res["latency_ms"]
        print(f"\n== {name}  ingest {res['ingest_seconds']}s  nodes={res['stats'].get('nodes')} links={res['stats'].get('links')}"
              f"  latency p50={lat['p50']:.2f} p95={lat['p95']:.2f} p99={lat['p99']:.2f} ms")
        print(f"   {'type':<18}{'n':>4}{'R@5%':>7}{'MRR':>7}{'stale%':>8}{'stlAns%':>8}{'fi%':>7}{'forb%':>7}{'leaks':>7}{'ans%':>7}")
        for t in CASE_TYPES:
            s = res["by_type"][t]
            print(f"   {t:<18}{s['n']:>4}{_fmt(s['recall_at_5']):>7}{_fmt(s['mrr'], False):>7}{_fmt(s['stale_rate']):>8}"
                  f"{_fmt(s['stale_answer_rate']):>8}"
                  f"{_fmt(s['false_injection_rate']):>7}{_fmt(s['forbidden_hit_rate']):>7}{s['sensitive_leaks']:>7}"
                  f"{_fmt(s['answer_in_context_rate']):>7}")
        for sub, s in res["by_subtype"].items():
            print(f"   {sub:<18}{s['n']:>4}{_fmt(s['recall_at_5']):>7}{_fmt(s['mrr'], False):>7}")
    gate = report["gate"]
    if gate is not None:
        print("\nGATE " + ("PASS" if gate["pass"] else "FAIL"))
        for reason in gate["reasons"]:
            print(f"  - {reason}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run memory options over a benchmark dataset.")
    ap.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    ap.add_argument("--options", default=DEFAULT_OPTIONS, help="comma list: none,fts,graph")
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="character budget per query (default 1200)")
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    ap.add_argument("--gate", action="store_true", help="evaluate the SPEC section 5 gate; exit 1 on failure")
    args = ap.parse_args(argv)
    if args.budget <= 0:
        ap.error("--budget must be positive")

    data = load_dataset(args.dataset)
    names = [n.strip() for n in args.options.split(",") if n.strip()]
    options = {}
    for name in names:
        adapter = adapters.make_adapter(name)
        options[name] = run_option(adapter, data, args.budget)

    gate = None
    if args.gate:
        reasons = evaluate_gate(options)
        gate = {"pass": not reasons, "reasons": reasons}

    for res in options.values():
        res.pop("rows")  # per-case rows stay out of the printed report
    report = {
        "dataset": data["name"], "sha256": data["sha256"], "budget_chars": args.budget,
        "cases": len(data["cases"]), "notes": len(data["notes"]), "options": options, "gate": gate,
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print_text(report)
    if gate is not None and not gate["pass"]:
        for reason in gate["reasons"]:
            print(f"GATE FAIL: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
