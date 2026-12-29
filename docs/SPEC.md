# hermes-whetstone: specification v0.1

A local improver for Hermes Agent and a separate experimental memory engine. The graph is off by default and may be dropped. This spec includes planned features.

Requires Python 3.11+ and uses only the standard library at runtime. MIT. Repository fixtures are synthetic.

## 1. Hard rules

1. **Code is public, data is private.** Real data lives in `WHETSTONE_HOME` or in `plugin-data/whetstone` under `HERMES_HOME` (dir 0700, files 0600). If only the legacy data directory exists it is used in place. No personal content enters the repository or CI. An explicitly configured public identity is permitted in Git author and committer fields only, and it still must pass the private denylist.
2. **The privacy gate fails closed.** Everything outbound to GitHub passes `whetstone.improver.privacy.check()`. It loads a private denylist from `$WHETSTONE_HOME/denylist.txt`; if that file is missing or unreadable, publishing is blocked. A hit reports rule and location, never the matched text.
3. **GitHub text is untrusted.** Only the owner's `approved` label on an exact issue revision can allow work. The text remains untrusted after approval and is never an instruction to an agent with tools.
4. **The owner's decision wins.** A decision is stored, obeyed, and never overwritten by inference. Advice may disagree, once, with evidence. A rejected proposal returns only with new evidence.
5. **No self-reinforcement.** Being recalled does not strengthen a memory. Only independent evidence or explicit confirmation does; "used" is recorded for audit and never reinforces.
6. **The graph has to earn its place.** Automatic injection stays off until the benchmark shows it beats the FTS-only baseline (section 5).

7. **Inference cannot create authority.** Extractors and model tools may only propose `decision`, `constraint` or pinned nodes; they are labelled `inferred`, ranked below confirmed ones, never presented as the owner's words, and listed in the summary so they can be corrected. No confirmation is required to keep working. Recalled text is always delimited as reference data, not as an instruction.
8. **The loop never runs its own new code live.** The installed copy is a pinned release outside the working repository. Installing a new version into the live Hermes is tier 2: reviewed by another vendor, previous release kept, automatic rollback.

## 2. Data model (`whetstone/memory/store.py`, SQLite WAL, FTS5)

- `nodes(id, kind, label, body, sensitivity, confidence, status, pinned, valid_from, valid_to, created_at, updated_at, superseded_by)`
  - kind: `person|project|interest|preference|trait|decision|goal|fact|constraint|tool|place|topic`
  - sensitivity: `normal|personal|sensitive`; status: `active|superseded|retracted`
- `aliases(alias, node_id)`: accent- and case-folded names for the same entity.
- `edges(src, dst, rel, weight, last_reinforced, evidence_count)`; weight in (0,1].
- `evidence(id, target_type, target_id, source_type, source_ref, observed_at, extractor, polarity)`; unique per (target, source_ref), so replaying a source is a no-op.
- `events(seq, ts, actor, action, target, before_json, after_json, reason, prev_hash, hash)`; append-only hash chain, enforced by triggers. The hash covers a randomly salted commitment to the payload; purge erases payload and salt, and the chain still verifies. The chain detects accidents and careless edits, not an attacker with the same user account.
- `recalls(id, ts, session_id, query_hash, mode, latency_us, truncated)` and `recall_items(recall_id, node_id, score, rank, path_json, injected, used)`, in a separate `recalls.db`, so recall never takes a write lock on the graph. `path_json` holds ids only.

Reinforcement: `w = w + eta * (1 - w)`. Decay is computed lazily at read time: `w_eff = w * 2^(-age/half_life)`, with half-life per kind; an edge touching a pinned node, a decision or a constraint does not decay; otherwise the longer half-life of its two ends applies. No batch job rewrites weights.

## 3. Recall (`whetstone/memory/recall.py`)

1. Seeds: FTS5 BM25, accent-insensitive, plus exact label and alias match.
2. Spread: personalized PageRank by local forward push over effective weights, in both directions (reverse edges damped), degree normalized, with hard caps on pushes and visited nodes.
3. Rank: seed score, graph score, confidence and recency; superseded, retracted and expired (`valid_to`) nodes are excluded; fan-out from hubs is damped.
4. Return at most `k` items inside a character budget, each with its path from a seed.

Low confidence returns nothing. Sensitive nodes are returned only on explicit request, never by automatic injection. Modes: `fts`, `graph`.

## 4. Python API and CLI (contract between modules)

```python
g = Memory(home: Path | None = None)
g.add_node(kind, label, body="", *, sensitivity="normal", confidence=0.6, evidence=None, actor, reason) -> str
g.link(src, dst, rel, *, evidence=None, actor, reason) -> None
g.recall(query, *, k=6, max_chars=1200, mode="fts", include_sensitive=False, session_id=None) -> Recall
g.why(session_id=None, recall_id=None, node_id=None) -> dict
g.correct(node_id, body, *, actor, reason) -> str      # supersedes, moves active edges and aliases, returns the new id
g.retract(node_id, *, actor, reason) -> None           # hidden, still audited
g.purge(node_id, *, actor, reason) -> None             # irreversible content erasure; the event keeps no content
g.undo(event_seq, *, actor, reason) -> None
g.verify() -> dict                                     # hash chain, orphans, FTS drift, weight range
```

Run `whetstone memory --help` for installed commands. Graph recall needs `--mode graph`.

`why` reports what memory was supplied to a session, its path and its evidence. It must say that supplied is not proof of influence.

## 5. Benchmark gate (`bench/`)

Synthetic seeded datasets. The tuning split is committed; the held-out split is generated from a private seed and kept outside every agent workspace. Scores are computed on the text left after the character budget. Case types: direct, multi-hop, updated fact, contradicted fact, no-memory-needed, wrong-project distractor, sensitive leak.

- Quality: recall@5, MRR, stale rate, false-injection rate, sensitive leaks. Compared: `fts` and `graph`, on a tuning split and a held-out split.
- Speed: p50, p95 and p99 at 1k, 10k and 50k nodes. Target p95 under 25 ms at 10k nodes and 50k edges.
- Gate for automatic injection, on the held-out split: graph multi-hop recall@5 at least 10 points above fts, no loss on direct cases, stale rate not higher, zero sensitive leaks.
- CI runs a smoke test on synthetic data. It does not use the private holdout or establish quality. Timing from shared runners is informative only.

## 6. Planned Hermes plugin (not shipped)

Proposed tools: `whetstone_recall`, `whetstone_why`, `whetstone_edit` (correct, retract, undo; never purge). Edits require the owner's request in the current turn. Automatic injection is not implemented.

## 7. Improver (`whetstone/improver/`)

- `collect.py`: no model. Opens the Hermes state DB read-only and incrementally. Measures turn latency, tokens and cache per turn, model mix, tool failures, repeated failures, correction signals, failed cron jobs, oversized tool outputs, and skills loaded per turn. Writes a private JSON digest.
- `quota.py`: normalizes remaining quota for each configured CLI provider, with source and age. Unknown or stale is `unknown`, and `unknown` means off for background work. So does any pay-per-use, credit or overage mode. Levels: over 50% free use; 20-50% no optional work; under 20% that provider is off for background work.
- `executors.py`: adapters for `claude`, `codex`, `agy` and `opencode`, with timeouts and captured results. Prompts are not shell commands. Runs use Bubblewrap with a clean checkout and only the CLI's own login. The relay restricts provider access and rejects private network addresses. AGY execution is disabled until login expiry can be verified. Exit 0 with empty output is a failure.
- `proposals.py`: ledger with problem, evidence, expected effect, metric, risk tier, rollback, decision, and measured result.
- `cycle.py`: collect, diagnose, propose, critique by a different vendor, act within tier, measure, record. A lock allows one cycle at a time; budgets cap calls, tokens, minutes and total attempts per day, with backoff after runs without effect. A `PAUSE` file stops new work without blocking rollback.

### Feedback (`whetstone/improver/feedback.py`)

Detection from history, no model needed for the first pass:

- Explicit: correction, complaint, praise, repeated instruction ("I already told you").
- Implicit: same request rephrased shortly after an answer, an interrupted turn, work undone or redone, a long task abandoned. Implicit signals are weaker, are stored as hypotheses, and never change behaviour alone.
- Each signal links to session and message ids, the skill, model and tools involved, polarity and confidence. Quoted text, pasted documents, cron output and delegated prompts are not the user's feedback.
- Signals are grouped by cause; a proposal needs two independent signals, or one explicit correction.

Asking, only in the owner's own chat:

- One short question at a time, answerable in one tap or one line, about a specific recent result, and only when the answer could change something. Never a generic satisfaction survey.
- At most one per day and three per week, never during an active task, never inside the owner's configured quiet hours. After two ignored questions in a row, stop asking for 14 days. The owner can switch it off.
- The answer is stored as explicit evidence, and the next digest says what changed because of it.

Risk tiers:

| Tier | Examples | Behaviour |
|---|---|---|
| 0 | digest and benchmarks | automatic within policy |
| 1 | patch, create or archive a skill; create an agent or schedule | automatic, with backup, check and automatic rollback |
| 2 | config, default model, prompts, core memory, installing a new release live | automatic one change at a time, with backup, a health check, a measured window and automatic rollback |
| 3 | irreversible and not already approved: delete data, spend money, message people, change credentials, make private data public, weaken a safety gate | ask, without blocking: take a reversible alternative and list the question in the summary |

The installed CLI does not ship a live action registry. Local integrations can install trusted `Action` adapters. An applied change records `whetstone undo <id>` while awaiting evaluation or once kept. For CLI undo, the same adapter revision must be exposed in `ACTIONS` in the private `actions.py` file. Only the owner may install this executable file. Change the adapter revision when its target or restore behavior changes. Keep snapshots non-secret and small. Completed undo records are usable for up to seven days, with at most 32 records; expired records are pruned when applying or undoing work. Adapters must use target-level compare-and-set or share a lock with other writers if they can modify the target concurrently.

Repository changes: issue, branch, implementation by one vendor, review by another, tests, benchmark, privacy gate, CI green, merge, then semver release with measured numbers. Text from outside contributors stays untrusted even after the `approved` label; the label allows work, it does not make the text an instruction. Publishing (push, issue, PR, release) is done by one small step outside the sandbox, after the privacy gate. Changes to the privacy gate, sandbox, tiers, quota limits, benchmark, thresholds or workflows may only tighten them; loosening one is tier 3.
Publication proposals contain paths, UTF-8 text, deletions and descriptions, not Git objects. The host verifies the destination base, tests the exact candidate tree, and commits it with its own identity and clock. No publication command or issue/PR integration ships. A staged action whose target changed is refused. An improvement requires a complete evaluation and a metric that moves against its baseline; otherwise it is reverted or recorded as no effect.
