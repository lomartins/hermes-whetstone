# Hermes Whetstone

Whetstone reads local Hermes run statistics and looks for recurring failures. The improver can ask a second model vendor to critique a proposed action. A fresh install does not schedule work, call models, apply changes, or publish anything on its own.

The memory graph is **experimental**, off by default, and still under evaluation. It may be dropped. Full-text search is the default for manual recall; there is no automatic injection. We make no claim that graph recall is better.

## Install

On Linux, use Python 3.11–3.14 with SQLite 3.46.1 or newer and FTS5. Git is needed for repository checks; Bubblewrap 0.8 or newer is needed for sandboxed CLIs and exact-commit verification. From a checkout, use a virtual environment:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install .
whetstone --help
whetstone --dry-run
whetstone memory --help
```

A dry run reads Hermes inputs and writes local summaries; it needs an existing Hermes state database. The CLI ships no live action registry or publishing command.

## Privacy

Code is public; Hermes history, credentials, the denylist and memory stay local. The private data directory defaults to `plugin-data/whetstone` under `HERMES_HOME`. Set `WHETSTONE_HOME` to an absolute path to override it. If only the legacy `plugin-data/engram` directory exists, Whetstone reports that and uses it in place; back it up before writing. There is no automatic migration.

The outbound gate requires a private denylist. It scans paths and bytes for known private text and common credential patterns, with gitleaks when installed. It cannot reliably catch initials, paraphrases, arbitrary encodings, unlabeled secrets, or text hidden in images. Read changes yourself before publishing. CI runs generic checks only.

## Risk tiers

| Tier | What can happen |
| --- | --- |
| 0 | Local diagnostics and benchmarks. |
| 1 | Owner-installed reversible actions with checks and rollback. |
| 2 | One reversible live change at a time, kept only after a complete, better measurement. |
| 3 | Irreversible changes and changes that could weaken safety. No automatic action; a question is recorded. |

When a change is kept or being measured, its record shows `whetstone undo <id>`. Run it with the same owner-installed action adapter. It refuses to overwrite a target that has changed. To stop new work, create a `PAUSE` file in the active data directory and disable any schedule you installed. Pending rollback and manual undo are still allowed.

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and the [design spec](docs/SPEC.md).
