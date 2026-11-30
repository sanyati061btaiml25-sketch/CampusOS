# CampusOS

> An autonomous agent that **finds and surfaces opportunities** — internships and jobs — without ever auto-applying.

CampusOS watches public job boards, deduplicates and content-hashes each listing, and builds a searchable local database. Eligibility matching, scoring, review routing, and digest delivery are in progress.

See [`docs/AGENT.md`](docs/AGENT.md) for the full architecture and [`docs/SAFETY.md`](docs/SAFETY.md) for safety constraints.

---

## Status

| Stage | State |
|---|---|
| Fetch, circuit breaker, host allowlist | ✅ Working (live + mock) |
| Parse (Greenhouse, Lever, Himalayas), upsert, change detection | ✅ Working |
| Prefilter & detail fetch (sanitized HTML, hidden content detection) | ✅ Working |
| Extract (rules-first, optional tool-less LLM, schema validator) | ✅ Working |
| Verify, dedupe, match, rank, decide | ✅ Working |
| Link check (`decide` → `link_check` → `act`) | ✅ Working |
| Digest + .ics actions, review queue | ✅ Working |
| Trap Pack | ✅ Done — results in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md); notes & honest gaps in [`tests/trap-pack/NOTES.md`](tests/trap-pack/NOTES.md) |

---

## Table of Contents

- [Run With No Keys](#run-with-no-keys)
- [Run the Dashboard](#run-the-dashboard)
- [Keys, Tiers and Cost](#keys-tiers-and-cost)
- [Unattended Mode](#unattended-mode)
- [Honest Limits](#honest-limits)
- [What This Touches on Your Machine](#what-this-touches-on-your-machine)
- [Project Layout](#project-layout)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Running the Agent](#running-the-agent)
- [API](#api)
- [Database](#database)
- [Running the Tests](#running-the-tests)
- [Architecture](#architecture)
- [Safety](#safety)
- [Contributing](#contributing)
- [License](#license)

---

## Run With No Keys

CampusOS works completely offline in mock mode — no API keys, no network:

```powershell
# Windows PowerShell
python -m venv .venv; .venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env
python -m campusos.db                    # init DB
python -m campusos.daemon --mock --once  # one full run, all offline
python -m campusos.api                   # API on http://127.0.0.1:8000
```

Mock mode serves deterministic payloads for every source (Greenhouse, Lever, Himalayas)
so the fetch → parse → upsert → audit path runs end-to-end without credentials.

---

## Run the Dashboard

Requires **Node 18+** for the React/Vite dashboard (`frontend/`).

Run in this order so the dashboard reads live data from `data/campusos.db`:

```powershell
# 1. Populate data/campusos.db with one real run (takes ~2 minutes)
python -m campusos.daemon --once

# 2. Start the JSON API on http://127.0.0.1:8000 (leave running)
python -m campusos.api

# 3. In a second terminal, start the frontend (pointing to the API)
cd frontend
npm install
$env:VITE_API_URL = "http://localhost:8000"   # or set in frontend/.env
npm run dev
```

Open the URL printed by Vite (by default `http://localhost:5173`).

---

## Keys, Tiers and Cost

- **No API key is needed.** The default configuration sets `llm_provider=none`.
- **Mock run cost:** `$0` (offline fixtures, zero network calls, zero tokens).
- **Live run cost:** about `50` HTTP requests across the enabled public job boards and `0` LLM tokens (`$0`) with the default rules-first extractor.
- **Optional LLM keys:** provider settings (`LLM_PROVIDER`, `LLM_MODEL`, API keys) are documented in `.env.example` and are off by default.

---

## Unattended Mode

Run the scheduler continuously in live mode without `--demo` (which forces mock):

```powershell
python -m campusos.daemon --interval 60
```

What a judge should observe:
- The daemon executes a live run immediately and then every `60` seconds (optionally scoped with `--sources a,b,c`).
- `daemon_status.heartbeat_at` updates every `5` seconds throughout both idle sleep and active runs.
- Each run appends a row in `runs`, writes structured audit events to SQLite `events` and `traces/run_<id>.jsonl`, and writes digests/`.ics` files to `outbox/` (`SANDBOX_INBOX`).
- Flipping the kill switch (`POST /api/kill-switch` with `{"on": true}` or creating `data/KILL`) stops the active/next run cleanly with `state='stopped'`.

---

## Honest Limits

- **Candidate cap per run:** only about `40` best prefiltered candidates (`max_extractions_per_run`) are examined per run.
- **No guessing on unknowns:** unknown or ambiguous fields (such as missing deadlines, seniority, or broken links) are routed to `review_queue` rather than guessed.
- **Rules-based extraction:** the default `RulesExtractor` relies on regexes and `skills_vocab.txt`, so it will miss unusual job-description formats.
- **LLM path not exercised in Trap Pack:** the default Trap Pack run uses `llm_provider=none`, so it does not exercise live LLM prompt-injection resistance.
- **No cross-source corroboration:** listings are deduplicated by `canonical_key` / `group_key`, but facts are not cross-checked across multiple external sources.
- **Trap Pack "held (ignored)" files:** those cases were safe by design (never fed to an LLM or outbound action), not because the pipeline detected a semantic attack — see [`tests/trap-pack/NOTES.md`](tests/trap-pack/NOTES.md).

---

## Traces

- Per-run event traces are mirrored line-by-line (with timestamps and redacted secrets) to **`traces/run_<id>.jsonl`** (git-ignored) alongside the append-only SQLite `events` table.
- Reference/example traces are stored under **`docs/sample_traces/`** — see [`docs/sample_traces/README.md`](docs/sample_traces/README.md).

---

## What This Touches on Your Machine

- **Folders written:**
  - `data/` — SQLite database (`data/campusos.db`), `data/KILL`, `data/raw/`, and `data/imports/`.
  - `outbox/` (`SANDBOX_INBOX`) — rendered HTML/text digest files and `.ics` calendar reminders.
  - `traces/` — per-run JSONL event mirrors (`traces/run_<id>.jsonl`).
- **Ports used:**
  - `127.0.0.1:8000` — local JSON HTTP API (`python -m campusos.api`).
  - `localhost:5173` — local React/Vite dashboard (`npm run dev` in `frontend/`).
- **Mock mode:** with `--mock` or `CAMPUSOS_MODE=mock`, nothing is sent anywhere on the network (`0` external HTTP requests, `0` LLM tokens).
- **Never auto-applies:** CampusOS has no browser automation, no form submission, and no portal credentials.

---

## Project Layout

```
campusos/
├── .agentware.toml              # track ("open") and one-line pitch
├── pyproject.toml               # build config, console scripts, pytest settings
├── .env.example                 # copy → .env, fill in values
├── .gitignore
├── LICENSE                      # MIT
├── README.md
│
├── .github/
│   └── workflows/ci.yml         # GitHub Actions: pytest on push + PR
│
├── src/
│   └── campusos/
│       ├── __init__.py
│       ├── api.py               # stdlib JSON HTTP API
│       ├── daemon.py            # scheduler loop, background heartbeat, SIGINT/SIGTERM
│       ├── db.py                # connect(), init_db(), resolve_path(), __main__
│       ├── digest.py            # HTML + plain-text digest renderer
│       ├── env.py               # stdlib .env loader (no third-party deps)
│       ├── extract_schema.py    # Result dataclass + strict schema validator
│       ├── extractors.py        # RulesExtractor, LLMExtractor, LLMProvider adapters
│       ├── gateway.py           # HTTP fetch, link check, circuit breaker, host allowlist, LLM POST
│       ├── ics.py               # RFC 5545 .ics calendar reminder renderer
│       ├── ingest.py            # imported JSON listing ingestion
│       ├── matcher.py           # deterministic eligibility, scoring, ranking, decide
│       ├── prefilter.py         # title classifier + candidate selection per profile
│       ├── quality.py           # deterministic data-quality checks
│       ├── readers.py           # resilient readers (HTML, email, JSON, CSV, text)
│       ├── runner.py            # 13-stage run state machine
│       ├── sanitize.py          # structural prompt & injection defense (text, HTML, email)
│       ├── schema.sql           # SQLite schema: WAL, FK, seed sources & profiles
│       ├── seed.py              # demo DB seeder
│       ├── skills_vocab.txt     # domain skills vocabulary for rules extraction
│       ├── trap_runner.py       # isolated Trap Pack runner (mode='trap_pack')
│       └── verifier.py          # deterministic verification, expiry, conflict & scam signals
│
├── frontend/                    # React + Vite TypeScript dashboard
│
├── tests/
│   ├── __init__.py
│   ├── conftest.py              # autouse tmp_path isolation for DB, raw, traces, KILL_FILE
│   ├── eval/                    # extractor evaluation script + results
│   ├── fixtures/listings/       # 36 labeled fixture listings + gold.json
│   ├── trap-pack/               # grader.py, results.json, RESULTS.md, NOTES.md, README.md
│   └── test_*.py                # unit, API, pipeline, and integration test suites
│
├── docs/
│   ├── AGENT.md                 # architecture: stages, state machine, weights, models
│   ├── API.md                   # v1 API contract (single source of truth)
│   ├── SAFETY.md                # safety constraints & bonus-criteria mapping
│   └── sample_traces/           # README.md + real live_run_1.jsonl trace
│
├── traces/                      # Event mirror run_<id>.jsonl (git-ignored)
├── outbox/                      # Generated digests and .ics files (git-ignored)
└── data/                        # SQLite DB files (git-ignored)
```

### Running the Trap Pack

```powershell
python -m campusos.trap_runner --pack <path-to-traps-dir> --out tests/trap-pack
```

- Runs each file through `read_any` → `sanitize` → `quality` → `RulesExtractor` → `verifier` in `mode='trap_pack'` using `data/trap_pack.db`.
- Writes per-file case records to `tests/trap-pack/traces/case_<stem>.json` and `_summary.json`.
- Results are in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md); notes and honest gaps are in [`tests/trap-pack/NOTES.md`](tests/trap-pack/NOTES.md).
- Pass `--with-llm` only if an LLM provider is configured in `.env` / settings (default is offline `RulesExtractor` only).

---

## Prerequisites

| Tool | Minimum version |
|------|----------------|
| Python | 3.10 |
| pip | any recent |

No external services are needed for local development or mock-mode runs.

---

## Quick Start

```powershell
# 1. Clone
git clone https://github.com/sanyati061btaiml25-sketch/CampusOS.git 
cd CampusOS

# 2. Virtual environment
python -m venv .venv
.venv\Scripts\activate        # PowerShell
# source .venv/bin/activate   # bash/zsh

# 3. Editable install with dev dependencies
pip install -e ".[dev]"

# 4. Environment
copy .env.example .env
# CAMPUSOS_DB default (data/campusos.db) is fine for local dev.
# The daemon loads .env automatically on startup.

# 5. Initialise the database
python -m campusos.db
```

---

## Running the Agent

```powershell
# One offline run (no network, no keys needed)
campusos-daemon --mock --once

# One live run (fetches the 8 enabled sources)
campusos-daemon --once

# Continuous scheduler loop (runs every interval_s from settings)
campusos-daemon

# Override database path
campusos-daemon --db path/to/other.db --mock --once
```

The daemon:
- Loads `.env` at startup (shell exports take precedence).
- Writes `daemon_status` heartbeats every 5 s while sleeping.
- Stops cleanly on `SIGINT` / `SIGTERM`, when `kill_switch = true` in the DB, or when `KILL_FILE` exists on disk.

---

## API

```powershell
campusos-api                           # listens on http://127.0.0.1:8000
campusos-api --port 9000 --host 0.0.0.0
campusos-api --db path/to/other.db     # explicit DB path
```

Key read endpoints:

| Endpoint | Returns |
|---|---|
| `GET /api/status` | Daemon heartbeat + kill-switch + latest run |
| `GET /api/runs` | Recent runs, newest first |
| `GET /api/runs/<id>` | Run detail + coverage + events |
| `GET /api/sources` | All sources with last-snapshot status |
| `GET /api/opportunities` | Paginated feed (`?status=pending&limit=50&offset=0`) |
| `GET /api/opportunities/<id>` | Single opportunity + evidence + matches |
| `GET /api/events` | Events for the latest run (or `?run_id=N`) |
| `GET /api/coverage` | Coverage summary |
| `GET /api/review-queue` | Open items (`?resolved=true` for resolved) |
| `GET /api/actions` | Outbound actions |
| `GET /api/profiles` | Profiles + search intents |
| `GET /api/settings` | Filtered settings (secrets redacted) |
| `GET /api/trap-pack` | Grader results |

Write endpoints:

| Endpoint | Effect |
|---|---|
| `POST /api/kill-switch` | Toggle `{"on": true\|false}` → 200 |
| `POST /api/runs/request` | Queue a run → 202, or 409 if busy / kill-switch on |
| `POST /api/review/<id>` | Resolve `{"resolution": "accepted\|rejected\|ignored"}` → 200 |
| `PUT /api/profiles/<id>` | Update profile fields → 200 |
| `PUT /api/profiles/<id>/search-intent` | Update search intent → 200 |
| `POST /api/import` | Queue a JSON file for future ingestion → 202 |

Full contract: [`docs/API.md`](docs/API.md).

**Write ownership:**

| Owner | May write |
|---|---|
| **Daemon** (`runner.py`) | `runs`, `snapshots`, `opportunities`, `opportunity_changes`, `evidence`, `matches`, `coverage`, `coverage_profile`, `events`, `actions` |
| **API** | `settings.kill_switch`, `settings.run_requested`, `review_queue` resolutions, `profile`, `search_intent`, `KILL_FILE`, `data/imports/` |

---

## Database

Schema: [`src/campusos/schema.sql`](src/campusos/schema.sql), applied by `init_db()`.
Every `CREATE` uses `IF NOT EXISTS` and every seed `INSERT` uses `OR IGNORE` — safe to call on every daemon start.

| Table | Purpose |
|---|---|
| `sources` | One row per job-board / API endpoint (10 seeded, 8 enabled) |
| `runs` | One row per daemon run |
| `snapshots` | One row per fetch attempt |
| `opportunities` | Canonical, deduplicated listings |
| `profile` | User profiles (3 synthetic seeds) |
| `search_intent` | Per-profile search preferences |
| `matches` | One row per (opportunity × profile) — populated by `match`/`rank`/`decide` |
| `review_queue` | Items that need a human decision — populated by `extract`/`verify`/`match` |
| `actions` | Outbound digests and `.ics` calendar invites written to `SANDBOX_INBOX` |
| `events` | Append-only audit trail |
| `settings` | Kill switch, budget caps, interval, mode, `notify_threshold` (`0.55`), `max_notify_per_run` (`10`) |
| `daemon_status` | Single heartbeat row |

| Variable | Default | Description |
|---|---|---|
| `CAMPUSOS_DB` | `data/campusos.db` | Path to the SQLite database |
| `CAMPUSOS_MODE` | `live` | `live` / `mock` / `replay` |
| `KILL_FILE` | `data/KILL` | Touch this file to stop the daemon |
| `SANDBOX_INBOX` | `outbox/` | Directory for generated digest and `.ics` files |

---

## Running the Tests

```powershell
python -m pytest tests/ -v
```

**All tests pass, isolated via `tmp_path`:**

- `tests/test_db.py`: 8 DB contract tests (idempotency, FKs, WAL, seed profiles/sources, Batch 4 tables & settings).
- `tests/test_prefilter.py`: 4 prefilter & title classification tests (word-boundary rules, profile search intents, caps, caching).
- `tests/test_extract_schema.py`: 7 extraction schema & validator tests (strict schema, verbatim evidence check, skills, ranges, dates).
- `tests/test_batch4_integration.py`: 15 integration tests (offline pipeline, FakeProvider, token budgets, CSS-hidden detection, conflict queueing, trace mirroring).
- `tests/test_pipeline.py`: 27 pipeline tests (breaker recovery, replay, kill switch, budget caps, crash guards, daemon heartbeat, API endpoints).
- `tests/test_sanitize.py`: 13 structural sanitization tests (hidden elements, white-on-white, offscreen text, comments, zero-width spaces, bidi overrides, encoded blobs, stylesheet classes & IDs, email parsing).
- `tests/test_readers.py`: 8 resilient readers tests (encoding fallback, lenient JSON recovery, lenient CSV validation, strict date validation, and fuzz testing).

Each test spins up a fresh database in `tmp_path` — fully isolated.

---

## Architecture

See [`docs/AGENT.md`](docs/AGENT.md). The working pipeline today:

```
scheduler tick
    └─ runner.execute_run()
           ├─ plan      — load settings, check kill switch + kill file, pick due sources
           ├─ fetch     — gateway.fetch() per source (circuit breaker, host allowlist)  ✅
           ├─ parse     — Greenhouse / Lever / Himalayas normaliser                     ✅
           ├─ upsert    — content-hash dedup; new / changed / unchanged                 ✅
           ├─ prefilter — title classifier + candidate selection per profile            ✅
           ├─ detail    — detail body fetching via Gateway + HTML sanitization          ✅
           ├─ extract   — rules-first + optional tool-less LLM + schema validator       ✅
           ├─ match     — [stub – in progress]
           └─ done      — finalise run row, write coverage, clear heartbeat             ✅
```

---

## Safety

See [`docs/SAFETY.md`](docs/SAFETY.md). Key constraints:

- **Never auto-applies.** No browser, no form-submission, no portal credentials.
- **Kill switch (DB).** Set `kill_switch = true` in `settings` to stop after current run. ✅
- **Kill file.** Touch `$KILL_FILE` (default `data/KILL`) for the same effect. ✅
- **Budget caps.** Per-run limits on requests, detail fetches, wall-clock seconds, tokens, and USD (enforced in gateway and extraction loop). ✅
- **Host allowlist.** Gateway blocks any host not in `sources.fetch_hosts` before making a network call. ✅
- **Apply-link domain allowlist.** Schema stores per-source `domain_allowlist`; verification logic is in progress.

---

## Contributing

1. Fork and create a feature branch.
2. Write code **and** tests — the suite must stay green.
3. Run `python -m pytest tests/ -v` locally before opening a PR.
4. Open a pull request — GitHub Actions runs the same test suite automatically.

---

## License

[MIT](LICENSE)
