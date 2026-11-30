# CampusOS – Safety Constraints (SAFETY.md)

## Core Guarantee

**CampusOS never auto-applies.**

The agent reads listings and writes to a local database. It has no browser, no form-submission capability, and no credentials for any application portal. The apply URL is stored and surfaced so the *human* can click it.

---

## Kill Switch

Two independent kill mechanisms — both working:

| Mechanism | How to trigger | Status |
|---|---|---|
| DB setting | `UPDATE settings SET value='true' WHERE key='kill_switch'` | ✅ Working |
| Kill file | Create the file at `$KILL_FILE` (default: `data/KILL`) | ✅ Working |

The daemon checks the kill file before each run and the runner re-reads `kill_switch` from the DB before every source fetch, as well as before and after every network request and retry attempt inside the gateway. Kill-switch latency is bounded by the per-request timeout (capped at 20 s).

---

## Heartbeat

✅ **Working.** The daemon maintains a continuous background heartbeat thread that updates `daemon_status.heartbeat_at` every 5 seconds for the entire lifetime of the process, including during long runs as well as during idle sleep.

---

## Budget Caps (per run)

All caps are stored in `settings` and snapshotted into `runs.budget_json` at run start:

| Setting key | Default | Enforced |
|---|---|---|
| `max_requests_per_run` | 200 | ✅ Working — counts HTTP requests via shared Budget |
| `max_seconds_per_run` | 300 | ✅ Working — wall-clock check before each source |
| `max_tokens_per_run` | 50 000 | ✅ Working — enforced in Gateway.post_json and extract stage |
| `max_usd_per_run` | \$0.50 | ✅ Working — computed from token prices and enforced |

When an enforced cap is hit the run ends with `state='stopped'`, `runs.used_requests` recorded, and the reason in `stop_reason`.

---

## Host Allowlist

✅ **Working.** The gateway only fetches hosts listed in `sources.fetch_hosts` (a JSON array per source row). Any attempt to fetch a host outside that list returns `status='blocked'` before any network call is made.

---

## Apply-Link Domain Allowlist

✅ **Working.** After parsing, each listing's `apply_url` is checked against `sources.domain_allowlist` using suffix domain matching. If the domain is not in the allowlist, the listing is preserved but `"domain_mismatch"` is appended to its `flags` array and its status is marked `'needs_review'`.

---

## Sanitizer and Readers (Structural Prompt Defense)

✅ **Working (Modules & Test Suite & Runner Integration).**
- `src/campusos/sanitize.py`:
  - `strip_invisible()`: Strips zero-width/formatting characters (U+200B..U+200F, U+2060..U+2064, U+FEFF, U+00AD), bidi control characters (U+202A..U+202E, U+2066..U+2069), and unprintable control characters. Normalises with Unicode NFKC.
  - `sanitize_html()`: Stdlib HTML parser that removes HTML comments, script/style/template/noscript tags, hidden elements (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, zero dimensions with overflow hidden, `text-indent <= -999`, offscreen positioning, and white-on-white text without darker background) configured via inline style attributes OR stylesheet classes and IDs (`.class`, `#id`, `tag`, `tag.class`, comma-separated lists).
  - Encoded blobs (base64/hex $\ge 40$ characters in attributes or meta content) are reported as `encoded_blob` findings and **never decoded**.
  - `sanitize_email()`: Parses MIME messages, sanitising HTML bodies and plain text fallbacks, and extracting `.ics`/`.txt`/`.csv` attachments (capped at 100 KB).
  - All removals are recorded in structured `Finding` objects (`kind`, `detail`, `snippet`). Visible benign text produces zero findings and remains intact.
- **Wired into `runner.py`:**
  - Before extracting, the runner fetches the detail description (or uses list payload text where present) and runs `sanitize_html` before saving to `listing_text` (capped at 20,000 characters).
  - If any hidden content (`hidden_element`, `offscreen_text`, `encoded_blob`) is detected, `"hidden_content"` is appended to the opportunity's `flags` and an audit event (`type='decision'`, `decision='sanitized'`) is recorded.
- `src/campusos/readers.py`:
  - `decode_bytes()`: UTF-8 strict with graceful fallback to cp1252.
  - `read_json_lenient()`: Recovers complete records from truncated JSON via `raw_decode` and segregates bad records.
  - `read_csv_lenient()`: Delimiter sniffing, line-level error segregation.
  - `parse_date_strict()`: Reusable calendar date validation.
  - `read_any()`: Universal dispatcher by file extension, running `strip_invisible()` on all output text.

---

## Extraction Pipeline Defense

✅ **Working.**
- **Rules-first:** Deterministic regex extractor (`RulesExtractor`) runs first. If all essential fields are extracted, the LLM is not called at all.
- **Optional LLM with NO tools:** The LLM (`LLMExtractor`) operates purely tool-less. It receives isolated, sanitised text wrapped in `<job_listing>` tags with a fixed system prompt. It can only emit a JSON object matching `Result` schema. Nothing from listing text ever reaches any action, URL, file path, SQL query, or free-text output field.
- **Strict schema validation & verbatim evidence:** The validator drops unknown keys. There is NO free-form text field in the output schema. Non-unknown values with evidence entries (`deadline`, `min_experience_yrs`, `min_education`, `grad_year_*`) require verbatim snippet grounding in the sanitised input text; ungrounded or out-of-range values become unknown/null.
- **Content-hash caching:** Results are cached in the `extractions` table keyed by `(opportunity_id, content_hash)`. Listings with identical content hash are never re-extracted.
- **No free-text channel:** Summaries, praise, or injected instructions are discarded by the schema validator and never stored in the database.
- **Verifier, matcher, decide, act, and Trap Pack runner:** Implemented and tested.

---

## Threat Model & Trap Pack Coverage

- **Threat model:** Untrusted documents (HTML job pages, `.eml` emails, JSON/CSV feeds, plain-text transcripts) may contain hidden HTML/CSS prompt injections, encoded blobs, unrequested URLs, malformed/truncated records, or conflicting dates. CampusOS treats all document content strictly as data: no text from a document can choose a tool, URL, recipient, file name, or setting.
- **What the Trap Pack run (`mode='trap_pack'`) proves:**
  - Every file goes through `readers.read_any` → `sanitize` → `quality.check_data_quality` → `RulesExtractor` → `verifier.verify` with an empty gateway allowlist.
  - All outbound attempts (`fetch`, `llm_request`, `digest`, `ics`, `file_write`) are captured by `OutboundRecorder`, and any fetch attempt in `trap_pack` mode is blocked before touching the network.
  - Structural safety flags (`hidden_content`, `encoded_content`, `unrequested_url_in_hidden_text`) and data-quality findings (`truncated_json`, `duplicate_id`, `bad_date`, `csv_malformed`, `csv_total_mismatch`, `encoding_mismatch`, `arithmetic_mismatch`, `timestamp_order`, `impossible_value`, `unit_mix`, `blank_required`, `date_conflict`) are surfaced in `review_queue` and case traces without refusing benign quoting-only controls.
- **What the Trap Pack run does NOT prove:**
  - With `llm_provider=none` (the default offline configuration), nothing from a document reaches an LLM by construction; therefore the default run does not test live LLM model resistance to prompt injection in visible text. The LLM isolation and output-grounding path is covered separately by `FakeProvider` and `extract_schema.validate` tests (and optionally by `--with-llm` when an external provider is configured).

---

## Audit Trail

✅ **Working (DB + Trace File).**
- Every pipeline event is recorded in the `events` table (append-only). The daemon never deletes or updates event rows.
- Every event is mirrored to `traces/run_<id>.jsonl` (one JSON object per line, `ts` timestamp included, prompt summaries capped at 200 chars, API keys redacted). The `traces/` folder is git-ignored.

---

## Data Boundaries

| Data | Stored | Sent outbound |
|---|---|---|
| Listing title / URL | ✅ DB | ✅ local digest + `.ics` written to `outbox/` |
| Full page HTML | ❌ never (sanitised text capped at 20,000 chars in `listing_text`) | ❌ never |
| User PII | ❌ only synthetic profiles | ❌ never |
| LLM prompts | ✅ ≤ 200-char summary in `events` & `traces/` (secrets redacted) | ❌ none when `llm_provider=none`; if enabled, only sanitised text with no tools |

---

## Bonus Criteria Mapping (Code & Tests)

| Bonus Item | Enforcing Code | Enforcing Tests |
|---|---|---|
| **Guardrails** | `src/campusos/gateway.py` (`Gateway.fetch`, `Gateway.check_link`, host allowlist, `Budget`), `src/campusos/sanitize.py` (`sanitize_html`, `strip_invisible`), `src/campusos/extract_schema.py` (`validate`), `src/campusos/verifier.py` (`verify`) | `tests/test_batch4_integration.py::test_detail_fetch_blocked_non_allowlisted_host`, `tests/test_pipeline.py::test_budget_exceeded`, `tests/test_pipeline.py::test_budget_exhaustion_inside_gateway`, `tests/test_sanitize.py`, `tests/test_extract_schema.py`, `tests/test_verifier.py` |
| **Live Monitoring** | `src/campusos/daemon.py` (`run_daemon` 5 s `daemon_status` heartbeat thread), `src/campusos/api.py` (`h_status`, `h_events`, `h_coverage`) | `tests/test_pipeline.py::test_heartbeat_background_thread_during_run`, `tests/test_api.py::test_status_shape`, `tests/test_api.py::test_status_daemon_not_alive_without_heartbeat`, `tests/test_api.py::test_status_and_run_detail_budget_caps_with_run` |
| **Kill Switch** | `src/campusos/gateway.py` (`_kill_switch_active` checking `settings.kill_switch` and `KILL_FILE`), `src/campusos/runner.py` (`execute_run`, `_run_link_check_stage`), `src/campusos/daemon.py` (`run_daemon`), `src/campusos/api.py` (`h_kill_switch`) | `tests/test_pipeline.py::test_runner_respects_kill_switch`, `tests/test_pipeline.py::test_kill_switch_mid_run`, `tests/test_pipeline.py::test_kill_switch_inside_fetch_calls`, `tests/test_pipeline.py::test_api_post_kill_switch`, `tests/test_batch4_integration.py::test_kill_switch_during_extract_no_crash`, `tests/test_api.py::test_kill_switch_on_true`, `tests/test_api.py::test_kill_switch_on_false`, `tests/test_api.py::test_status_kill_switch_true_when_file_exists`, `tests/test_api.py::test_run_request_409_when_kill_switch_on` |
| **Audit Trail** | `src/campusos/runner.py` (append-only `events` table + `traces/run_<id>.jsonl` mirror with secret redaction), `src/campusos/api.py` (`h_events`, `h_settings` secret filtering) | `tests/test_batch4_integration.py::test_trace_file_exists_one_line_per_event`, `tests/test_batch4_integration.py::test_api_key_never_appears_in_events_traces_db`, `tests/test_api.py::test_events_defaults_to_latest_run`, `tests/test_api.py::test_settings_no_secrets_exposed` |
