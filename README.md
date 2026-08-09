<p align="center"><strong>English</strong> | <a href="README.zh-CN.md">简体中文</a></p>

# Agent Ledger

> Turn every AI-produced output into searchable, understandable, and traceable assets.
> Find files like browsing an archive — not like digging through folders.

**Agent Ledger** is a **local-first AI output asset management system**. It automatically
discovers sessions and produced files from AI tools on your machine
(CodeBuddy / Codex / Claude Code / Cursor / ChatGPT Desktop / Gemini / Grok), indexes them
into a unified ledger, and lets you retrieve "that analysis from last time" in plain language.

---

## 1. What it solves

When you work with local agents, output files (CSV / XLSX / JSON / scripts / logs) end up
scattered across many workdirs:

| Pain point | Symptom |
|------|------|
| **Can't find** | Can't locate "that analysis result from last time" across folders |
| **Can't understand** | `output_v3.xlsx` — no idea what's inside, its purpose, or whether it's final |
| **Redundant work** | Can't remember whether a task was already run, so it gets re-run |
| **Cluttered dirs** | Workdirs pile up with rounds of outputs, nowhere to start |

Agent Ledger turns scattered outputs into **searchable, understandable, traceable** asset
entries. Core capabilities:

- **Content-level summarization**: auto-reads CSV columns/rows, JSON structure, Excel sheets,
  script functions, and log summaries — producing a one-line summary + tags + suggested readable names
- **Session-first model**: each **conversation (session)** of an agent tool is a first-class
  entity; multiple sessions in the same directory never pollute each other
- **Task clustering**: conservatively clusters outputs across directories and sessions into a
  single "task"
- **Natural-language search**: `ledger find` matches file *content*, not just filenames
- **Archive & governance**: one-click archive of important tasks to `~/.ledger/vault/`,
  leaving a shortcut in place
- **Zero-intrusion**: read-only scanning by default; no files are moved or deleted

## 2. How it works: the data pipeline

```
capture ──→ understand ──→ organize ──→ search ──→ archive
```

| Stage | What it does | Key modules |
|------|--------|----------|
| **Capture** | Probes session directories of 7 agent tools, auto-registers working dirs; incrementally scans files and computes fingerprints | `agent_detect.py` `discover.py` `scanner.py` `fingerprint.py` |
| **Understand** | Parses 4 session formats (Claude Code / CodeBuddy / Codex / Grok), extracts user intent; summarizes output files with rule/LLM engines | `session_parser.py` `summarizer.py` |
| **Organize** | Uses sessions as the authoritative signal to conservatively cluster tasks; writes intent terms back into `source_hint` per session | `clustering.py` `link_sessions.py` |
| **Search** | Normalizes colloquial queries + LIKE/FTS5 combined search + field-weighted ranking; SimHash fingerprint detects duplicate tasks | `search.py` `similarity.py` |
| **Archive** | Moves important tasks into the vault asset library, leaving symlinks / .lnk / .url shortcuts | `archive.py` |

All data is stored locally in SQLite (`~/.ledger/ledger.db`); **no network calls, no file
content is uploaded**. When LLM summarization is enabled, only file samples (≤3KB per file)
are sent to your own OpenAI-compatible API.

## 3. Quickstart

Requires Python 3.10+.

```bash
# 1) Install
cd ledger
pip install -e .          # On Windows, if the `ledger` command is unavailable, use `python -m ledger.cli`

# 2) Initialize the database (defaults to ~/.ledger/ledger.db)
ledger init

# 3) Register your working directories (multiple supported, incl. network drives)
ledger add ~/agent-work/douyin-analysis
ledger add ~/agent-work/orders

# 4) Scan & index (incremental; run once after each session)
ledger scan

# 5) Find files in plain language
ledger find 抖音数据清洗结果

# 6) Browse the task timeline
ledger tasks
ledger task 3             # task details

# 7) Local web panel
ledger serve              # open http://127.0.0.1:8765
```

### Recommended workflow (with agents)

Run after every agent session:

```bash
ledger discover --yes   # ingest the session, auto-register workdirs that produced output
ledger scan             # index output files and cluster by session
ledger link --yes       # inject intent terms per session (e.g. "douyin/cleanup" becomes searchable)
ledger scan             # re-cluster using sessions as the primary signal
```

You can also skip `discover` and simply `ledger add <dir>` + `ledger scan`.

### More commands

```bash
ledger dirs                          # list managed directories
ledger unclassified                  # view unclassified files (weak-signal outputs)
ledger task rename 3 "New Title" --yes  # manual correction: rename a task
ledger task merge 3 4 --yes          # merge task 4 into task 3
ledger task split 3 12 13 --yes      # split: move files out of a task
ledger archive 3 --yes               # archive a task into the asset vault
ledger open 12                       # open an output file
ledger sessions list                 # list ingested sessions
ledger config set llm.api_key sk-xxx # optional: configure LLM-enhanced summaries
```

> Write operations (archive, merge/split/rename) require `--yes` or interactive confirmation;
> scan/search are read-only by default.

## 4. Project structure

```
agent-ledger/
├── README.md              # this file
├── ai-output-ledger-prd.md  # product requirements document (PRD)
├── ledger/                # core Python package (pip install -e .)
│   ├── ledger/            #   source: scan / cluster / search / archive / web modules
│   ├── tests/             #   test suite (QA scenario tests)
│   └── pyproject.toml     #   packaging config (CLI entry: ledger)
├── docs/                  # design docs, acceptance scripts
├── fixtures/              # demo data generators & 3-metric evaluation (generated outputs excluded)
└── output/                # algorithm spec, architecture review, etc.
```

## 5. Documentation index

| Doc | Location |
|------|------|
| User manual (full command reference / web panel / LLM config / Windows notes) | `ledger/README.md` |
| Product requirements document | `ai-output-ledger-prd.md` |
| Algorithm specification (technical text, incl. 7 modules & pipeline) | `output/algo-doc/` |
| Architecture review report | `output/arch-review/` |
| Design docs & acceptance notes | `docs/` |
| Demo data generation & evaluation | `fixtures/README.md` |

## 6. Testing

```bash
cd ledger
pip install -e ".[dev]"
pytest                 # currently 231 passed, 3 skipped
```

## 7. Data & privacy

- All data is stored locally: `~/.ledger/ledger.db` (SQLite) + `~/.ledger/vault/` (archive library)
- Fully local by default; no network calls, nothing is uploaded
- With LLM summarization enabled, only file samples (≤3KB) are sent to your configured API;
  the api_key lives only in local `config.json` (chmod 600)
- Read-only scanning by default; archiving is the only "move files" operation and requires explicit confirmation

## 8. License

[MIT](LICENSE)
