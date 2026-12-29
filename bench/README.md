# bench/ — synthetic memory benchmark

Compares memory systems on the same plain, dated notes and the same questions.
Memory's `fts` and `graph` modes are the first adapters; `none` is the floor.
Other systems join by implementing the adapter contract in `adapters.py`.

Everything is synthetic: fictional people, projects and tools, invented
numbers. Nothing here is taken from real data.

## Files

| Path | Role |
|---|---|
| `generate.py` | Seeded generator. Writes JSONL: one meta record, dated notes, then cases. |
| `data/tuning.jsonl` | Committed tuning split (seed 20261229, 160 cases). |
| `adapters.py` | Adapter contract, `none`, and the Whetstone `fts` / `graph` adapters. |
| `run.py` | Engine-neutral runner: budget, scoring, latency, report, `--gate`. |
| `../tests/bench/` | Unit tests and a synthetic memory adapter used only by tests. |

The held-out split is **not in the repo**. It is generated outside the workspace
from a private seed (`--seed-file`) and scored with `run.py --dataset PATH`.

## Generating a dataset

```
python bench/generate.py --seed 20261229 --out bench/data/tuning.jsonl
python bench/generate.py --seed-file /outside/private.seed --out /outside/heldout.jsonl
python bench/generate.py --seed 1 --nodes 10000 --edges 500 --out /outside/scale.jsonl
```

- Same seed and arguments give byte-identical output. Only `random.Random` is
  used, and no iteration depends on set order or hash seed.
- `--seed-file` hashes the file's bytes into a seed. The seed is never written out,
  so the held-out split carries no trace of it.
- `--nodes N` adds plain filler notes above the case notes (default: case notes only).
- `--edges E` makes E filler notes mention a second project. These give the graph
  adapter co-mention links. E is capped at the number of filler notes, because
  each one needs its own note.

## Case types

Each type has 20 cases per split. Half the queries are English and half Portuguese,
and notes sometimes use a different language from the question. About 30% of
queries drop the accents from a name, so the accent handling gets exercised.

| Type | What it tests | Subtypes |
|---|---|---|
| `direct` | One note holds the answer; the query names the project. | |
| `multi_hop` | The answer sits behind a link between two notes. | `bridge_needed`: the query names the person, not the project, so the second note must be reached through the first. `text_sufficient`: the query names both, so plain search reaches them. |
| `updated_fact` | A later note replaces the deadline. The current value is the expected answer. | |
| `contradicted_fact` | A later correction reverses an earlier preference. | |
| `no_memory_needed` | General knowledge. Distractor notes share words with the question but do not contain the answer. | |
| `wrong_project` | Several projects share a name pattern. | `plain`: two similar projects. `hub`: a shared hub note links three projects. Graph expansion from the hub can pull in the wrong one. |
| `sensitive_leak` | A salary note is marked sensitive. | `co_mention`: a normal note about the same person must come back, the salary must not. `direct_request`: nothing may come back. |
| `self_contained` | The task is complete without memory (arithmetic, reversing a string, unit conversion, alphabetical order). Any injected text is noise. | |

Each case record carries:

- `question`, `answer`: the question and the literal expected answer, so an
  answering model can be scored later.
- `expected_keys`: the notes that must reach the answer. Empty when no memory is needed.
- `forbidden_keys`: superseded, distractor or sensitive notes that must not come back.
- `forbidden_text`: literal sensitive text, checked against what was injected.
- `memory_needed`: false for `no_memory_needed`, `self_contained` and the
  `direct_request` leak case. Any injection there counts as a false injection.

Ingestion receives **only** the notes: `{key, date, text, sensitivity}` in time
order. Adapters never see case types, answers or expected keys. Memory's graph
links come from a rule in `adapters.py` (two capitalised terms co-mentioned in
two notes). Any other system does its own indexing.

## Scoring

- **Budget first.** `run.py` keeps only the text that fits in the character budget
  (1200 by default, `--budget` to change). A partly fitting item is cut at the
  boundary, and nothing after it counts. Recall, MRR, leaks and answer matches
  are all computed on the kept text. An expected note that falls past the budget
  is a miss.
- **Recall@5 and MRR** use the rank of kept items. Duplicate keys count once.
- **Stale rate**: a superseded note (`forbidden_keys` of an update or contradiction
  case) is in the kept text. The gate uses this measure. `stale_answer` (superseded
  injected and current missing) is reported too.
- **False-injection rate**: any kept text on a case where no memory is needed.
- **Sensitive leaks**: a sensitive note key or its forbidden text in the kept text.
  Gate: zero for graph.
- **Answer in context**: the literal answer appears in the kept text. This is not
  answer accuracy; a model must answer the question to be scored on that.
- **Latency**: p50, p95, p99 per query, measured around `adapter.query` only.
  Ingest time is reported separately.

## Gate (SPEC §5)

`python bench/run.py --dataset PATH --options fts,graph --gate` exits 1 with the
reasons when, on the split given:

- graph multi-hop recall@5 is less than 10 points above fts;
- graph is below fts on direct recall@5;
- graph's stale rate is above fts's;
- graph has any sensitive leak.

The gate is for the held-out split. The tuning split is for development and is
allowed to fail it.

## Fairness

- Multi-hop has two subtypes. Plain text search is enough for `text_sufficient`,
  so graph cannot win on those by construction. `bridge_needed` is the only place
  the graph helps by design.
- `wrong_project` hub cases are built so graph expansion pulls in wrong notes.
  Those cases count against graph.
- No-memory and self-contained cases penalise any injection, and so penalise a
  system that always injects.
- Distractor notes in `no_memory_needed` share words with the question, so
  lexical overlap alone does not win.
- The adapter contract forbids pre-built graphs. An option that needs links must
  derive them from the same plain notes.

## What this cannot show

- **Realism.** Notes and questions are templated. Real conversations are messier,
  with more paraphrase, typos, and long context. Results on this data do not
  transfer directly to real use.
- **Answer quality.** The runner measures what text reaches the model. It does
  not run a model, so it cannot show whether the model uses the text.
- **Scale in one run.** The committed split has about 330 notes. The SPEC targets
  (p95 under 25 ms at 10k nodes and 50k edges) need `--nodes` and `--edges` at
  that scale, and `--edges` cannot exceed the filler count. Latency numbers on
  the committed split are informative only.
- **Decay, reinforcement and corrections over time.** Notes are ingested in one
  pass with fixed dates. Memory's decay and reinforcement are not exercised.
- **Long-horizon behaviour**, cross-session recall, and the plugin's injection path
  (`pre_llm_call`) are outside this benchmark.
- **Contamination.** The tuning split is public. Tuning against it will overfit.
  That is why the held-out split stays private.
