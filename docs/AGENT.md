# CampusOS – Architecture (AGENT.md)

## Overview

CampusOS is an **autonomous opportunity-finding agent** entered in the **Open Track** (`.agentware.toml`: `track = "open"`). It watches public job boards, deduplicates listings by content hash, verifies listings, matches and scores them against profiles, routes ambiguous items for review, checks notify links, and writes local digest and calendar reminder files.

**It never auto-applies.**

- **Models used:** None by default (`llm_provider=none`; deterministic rules-based extraction via `RulesExtractor`). An optional tool-less LLM provider (`LLMExtractor` via `Gateway.post_json`) can be enabled in settings/env (`settings.llm_model`, no hard-coded default).
- **AI tools used to build it:** Claude and Gemini coding/agentic assistants were used for implementation, code review, and test authoring; all behavior is verified by deterministic `pytest` suites and the Trap Pack grader.
- **API & Dashboard:** Stdlib HTTP JSON API (`src/campusos/api.py`) and React/Vite TypeScript dashboard (`frontend/`).

---

## Scoring Weights (`src/campusos/matcher.py`)

Eligible matches are scored on a `0.0–1.0` scale using `SCORE_WEIGHTS` in `src/campusos/matcher.py` (summing to `1.0`):

| Signal | Constant | Weight |
|---|---|---|
| Skills overlap | `W_SKILLS` | `0.35` |
| Role keyword match | `W_ROLE_KEYWORDS` | `0.20` |
| Seniority fit | `W_SENIORITY_FIT` | `0.15` |
| Location / remote fit | `W_LOCATION_FIT` | `0.10` |
| Deadline urgency / presence | `W_DEADLINE` | `0.10` |
| Source & extraction confidence | `W_CONFIDENCE` | `0.10` |

---

## Pipeline Stages

```
scheduler tick  (daemon.py – every interval_s seconds)
    └─ runner.execute_run()
           │
           ├─ plan    Load settings, check kill switch (DB) + kill file (disk)   ✅
           │          Pick due sources (last_ok_at NULL or overdue)
           │
           ├─ fetch   gateway.fetch() per source                                  ✅
           │          • Host allowlist enforced before any network call
           │          • Circuit breaker (closed → open → half_open)
           │          • Retry up to retry_max times with robots_delay_s delay
           │          • Writes one snapshots row per attempt
           │
           ├─ parse   Platform-specific normaliser                                ✅
           │          • greenhouse: unwrap {"jobs":[...]}
           │          • lever:      top-level list of postings
           │          • himalayas:  {"jobs":[...]}
           │          • Trims titles, validates apply URLs (http/https only)
           │          • Builds content_hash = SHA-256(normalised fields)
           │
           ├─ upsert  Content-hash dedup per canonical_key                       ✅
           │          • new      → INSERT opportunities
           │          • changed  → UPDATE + write opportunity_changes row
           │          • unchanged→ UPDATE last_seen_at only
           │
           ├─ prefilter Filter by keywords, seniority, locations, skip cached    ✅
           │          • Reads profile search_intent, token match
           │          • Respects max_extractions_per_run cap
           │
           ├─ detail  Detail text fetching via Gateway                          ✅
           │          • Greenhouse detail endpoint or list payload
           │          • Runs sanitize_html, flags hidden_content
           │          • Stores sanitised text in listing_text
           │
           ├─ extract Rules-first + optional tool-less LLM extractor            ✅
           │          • RulesExtractor (regex + skills vocab) runs first
           │          • LLMExtractor called only if rules leave unknowns (requires settings.llm_model; no hard-coded default)
           │          • Schema validation with verbatim evidence requirement
           │          • Caches results in extractions by (opp_id, content_hash)
           │
           ├─ verify  Deterministic verification (verifier.py)                  ✅
           │          • Deadline evidence check, expiry, conflict handling
           │          • Domain mismatch propagation + scam signal rules
           │          • Informational hidden_content flagging + confidence
           │          • Queues review items idempotently
           │
           ├─ match   Deterministic eligibility + 0–1 scoring (matcher.py)      ✅
           │          • Hard filters: seniority, experience, education, grad window,
           │            location/remote scope, work authorisation
           │          • Weighted 0–1 score when eligible (skills, role, seniority,
           │            location, deadline, confidence); unknown stays unknown
           │          • Skips re-evaluation when content_hash & profile hash match
           │
           ├─ rank    Per-profile deterministic ranking + group_key dedupe      ✅
           │
           ├─ decide  notify / queue / skip / backed_off per match              ✅
           │          • Respects notify_threshold (0.55) and max_notify_per_run (10)
           │          • Backs off already-notified items unless key fields changed
           │
           ├─ link_check HEAD (fallback GET, 10 s timeout) via Gateway            ✅
           │          • Verifies apply_url for items decided 'notify'
           │          • 404/410/failure → 'queue' + review reason 'link_broken'
           │          • Cached in replay mode; skipped in mock mode
           │
           ├─ act     Sandbox outbox actions (digest + .ics)                    ✅
           │          • Writes digest_<run>_<profile>.html/.txt + .ics to SANDBOX_INBOX
           │          • Sets matches.first_notified_at after digest write
           │
           └─ done    Finalise run row, write coverage + coverage_profile       ✅
                      Clear daemon_status.current_run_id, append audit events
```

---

## Key Design Decisions

| Decision | Reason |
|---|---|
| SQLite + WAL | Single-file, zero-config; WAL allows concurrent reads during writes |
| Content-hash dedup | Boards like Databricks refresh 100+ jobs as "updated this week"; timestamp-based dedup would re-process everything |
| Rules first, LLM only for ambiguous | Deterministic, auditable, cheap; LLM only called when rule output is `unknown` |
| One `matches` row per (opp, profile) | Re-evaluating everything per run would grow O(listings × profiles × runs) |
| Circuit breaker in DB | Survives restarts; dashboard can inspect and reset state |
| Partial unique indexes for actions | SQLite NULLs are distinct, so `UNIQUE(run_id)` would not prevent duplicate digests |
| stdlib-only HTTP + no framework | Zero extra dependencies; judges can audit the whole transport layer |

---

## State Machine

```
runs.state:   running → done
                      → stopped   (kill_switch, kill_file, budget cap)
                      → failed    (unhandled exception)

runs.stage:   plan → fetch → parse → upsert → prefilter → detail → extract → verify → match → rank → decide → link_check → act → done
```

---

## Sources (10 seeded, 8 enabled)

| Name | Platform | Trust tier | Enabled |
|---|---|---|---|
| greenhouse_coinbase | greenhouse | 1 | ✅ |
| greenhouse_stripe | greenhouse | 1 | ✅ |
| greenhouse_databricks | greenhouse | 1 | ✅ |
| greenhouse_pinterest | greenhouse | 1 | ✅ |
| greenhouse_airbnb | greenhouse | 1 | ✅ |
| greenhouse_groww | greenhouse | 1 | ✅ |
| lever_meesho | lever | 1 | ✅ |
| himalayas | himalayas | 2 | ✅ |
| ashby_plaid | ashby | 1 | disabled |
| remotive | remotive | 2 | disabled |

---

## Profiles (Synthetic Seeds)

| Label | Field | Seniority target |
|---|---|---|
| profile_a_tech | Computer Science | intern |
| profile_b_finance | Commerce | intern / new_grad / entry |
| profile_c_analyst | Business Analytics | mid / senior |
