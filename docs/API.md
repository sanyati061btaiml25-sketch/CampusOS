# CampusOS HTTP API – v1 Reference

> **Single source of truth.** The backend (`src/campusos/api.py`) is authoritative.
> The frontend (`frontend/src/services/api.ts`) calls these endpoints.

---

## Running the server

```bash
campusos-api                        # default: 127.0.0.1:8000, data/campusos.db
campusos-api --port 8080 --db path/to/campusos.db
python -m campusos.api --host 0.0.0.0 --port 8000
```

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `CAMPUSOS_DB` | `data/campusos.db` | SQLite database path |
| `KILL_FILE` | `data/KILL` | File whose existence activates the kill-switch |
| `SANDBOX_INBOX` | `outbox/` | Root directory for action files |
| `API_CORS_ORIGIN` | `*` | Value of `Access-Control-Allow-Origin` header |

---

## Cross-cutting behaviour

### Error format

All errors return JSON `{"error": "<code>", "detail": "<human text>"}`.

| Code | HTTP status | Meaning |
|---|---|---|
| `not_found` | 404 | Resource not found |
| `bad_request` | 400 | Invalid parameter or body |
| `conflict` | 409 | State conflict (already running, already resolved…) |
| `forbidden` | 403 | Disallowed path traversal |
| `unsupported_media_type` | 415 | POST/PUT without `Content-Type: application/json` |
| `payload_too_large` | 413 | Body > 1 MB, or import list > 500 items |
| `internal` | 500 | Unexpected server error |

Bad query parameters (non-integer `limit`, negative `offset`, unknown enum value) return **400**, never 500.

### Paging

All list endpoints accept `limit` (default 50, max 200) and `offset` (default 0).
Legacy `page`/`per` parameters are also accepted and translated.

List responses return **both** the new keys and the legacy key:

```jsonc
{
  "items": [...],   // ← v1 contract key
  "total": 42,
  "runs": [...]     // ← legacy key (same data)
}
```

### JSON columns

`*_json` columns (e.g. `countries_json`) and known JSON text columns are parsed
into real arrays/objects in every response.  
The contract name drops the `_json` suffix (e.g. `countries`, `skills`, `remote_regions`).  
If a stored value is not valid JSON the field is returned as `null`; the server never crashes.

### Security

- Binds `127.0.0.1` by default.
- POST/PUT require `Content-Type: application/json` → 415 otherwise.
- Request bodies > 1 MB → 413.
- Settings keys containing `key`, `secret`, `token`, or `password` are redacted from `GET /api/settings`.
- `GET` handlers open the database as `query_only`.
- `OPTIONS` returns 204 with CORS headers.

---

## Endpoints

| Method & Path | Status | Notes |
|---|---|---|
| `GET /api/status` | implemented | Daemon heartbeat, kill switch, latest run, budget |
| `GET /api/runs` | implemented | Paginated runs list |
| `GET /api/runs/:id` | implemented | Run detail + coverage + events |
| `GET /api/sources` | implemented | Sources + latest snapshot status |
| `GET /api/opportunities` | implemented | Filtered, grouped, paginated opportunities |
| `GET /api/opportunities/:id` | implemented | Opportunity detail + evidence + changes + matches |
| `GET /api/events` | implemented | Events for latest or specified run |
| `GET /api/coverage` | implemented | Coverage summary + per-profile breakdown |
| `GET /api/review-queue` (alias `/api/review`) | implemented | Open or resolved review-queue items |
| `GET /api/actions` | implemented | Outbound actions with `file_available` |
| `GET /api/actions/:id/file` | implemented | Streams action file inside `SANDBOX_INBOX` |
| `GET /api/profiles` | implemented | Profiles with embedded `search_intent` |
| `GET /api/profiles/:id` | implemented | Single profile with embedded `search_intent` |
| `GET /api/trap-pack` | implemented (result data: planned) | Reads `tests/trap-pack/results.json`; runner is planned |
| `GET /api/settings` | implemented | Filtered settings (secrets redacted) |
| `POST /api/kill-switch` | implemented | Updates `settings.kill_switch` and `KILL_FILE` |
| `POST /api/runs/request` | implemented | Sets `settings.run_requested='true'` |
| `POST /api/review/:id` | implemented | Resolves a `review_queue` row |
| `PUT /api/profiles/:id` | implemented | Updates mutable profile fields |
| `PUT /api/profiles/:id/search-intent` | implemented | Updates `search_intent` fields |
| `POST /api/import` | implemented (ingestion: planned) | Stores file in `data/imports/`; ingestion pipeline planned |

### GET /api/status

System health snapshot.

**Response**
```jsonc
{
  "daemon": {
    "alive": false,         // true if heartbeat_at < 20 s ago
    "pid": null,
    "started_at": null,
    "heartbeat_at": null,
    "next_run_at": null,
    "current_run_id": null
  },
  "kill_switch": false,
  "run_requested": false,
  "mode": "mock",           // mode of the latest run
  "latest_run": { ... },
  "last_run": { ... },      // legacy alias
  "budget": {
    "used_requests": 3,
    "used_tokens": 0,
    "used_usd": 0.0,
    "caps": { "max_requests": 200, "max_seconds": 300, ... }
  }
}
```

---

### GET /api/runs

List pipeline runs, newest first.

**Query params:** `limit`, `offset`

**Response**
```jsonc
{ "items": [...], "total": 1, "runs": [...], "count": 1 }
```

---

### GET /api/runs/:id

Single run with its coverage and events.

**Response**
```jsonc
{ "run": {...}, "coverage": {...}, "coverage_profile": [...], "events": [...] }
```

404 if not found.

---

### GET /api/sources

All configured sources with their latest snapshot status.

**Response**
```jsonc
{ "items": [...], "total": N, "sources": [...], "count": N }
```

Each source includes a `last_snapshot` object (or `null`).

---

### GET /api/opportunities

Paginated list of non-expired opportunities.

**Query params:** `profile_id`, `status`, `seniority`, `decision`, `q`, `limit`, `offset`

Valid `status` values: `pending`, `verified`, `needs_review`, `expired`  
Valid `seniority` values: `intern`, `new_grad`, `entry`, `mid`, `senior`, `unknown`  
Valid `decision` values: `pending`, `notify`, `queue`, `skip`, `backed_off`

**Response**
```jsonc
{
  "items": [
    {
      "id": 1,
      "title": "...",
      "company": "...",
      "source": { "id": 1, "name": "greenhouse_coinbase", "platform": "greenhouse" },
      "match": null,          // present if profile_id supplied
      "also_in": [],          // other locations for the same group_key
      "countries": ["US"],    // parsed from countries_json
      ...
    }
  ],
  "total": 2,
  "opportunities": [...],    // legacy alias
  "page": 1,
  "per": 50
}
```

Unknown enum values for `status`, `seniority`, or `decision` return **400**.

---

### GET /api/opportunities/:id

Single opportunity detail.

**Query params:** `profile_id`

**Response** – opportunity object plus:
```jsonc
{
  "opportunity": { ... },   // same as root-level keys
  "evidence": [...],
  "changes": [...],
  "matches": [...],
  "has_text": false
}
```

---

### GET /api/events

Events for the latest run (or a specific `run_id`).

**Query params:** `run_id`, `after_seq` (default 0), `limit` (default 200, max 500)

**Response**
```jsonc
{ "items": [...], "events": [...], "count": N, "run_id": 1 }
```

If no runs exist: `run_id` is `null` and `items` is `[]` — **not** an error.

---

### GET /api/coverage

Coverage summary for the latest run (or a specific `run_id`).

**Query params:** `run_id`

**Response** – coverage row + `per_profile` array.

---

### GET /api/review-queue

Alias: `GET /api/review`

**Query params:** `resolved` (`true`|`false`, default `false`), `limit`, `offset`

**Response**
```jsonc
{
  "items": [
    {
      "id": 1,
      "opportunity_id": 5,
      "reason": "seniority_ambiguous",
      "resolved_at": null,
      "resolution": null,
      "opportunity": {
        "id": 5,
        "title": "...",
        "company": "...",
        "apply_url": "...",
        "seniority": "...",
        "status": "..."
      }
    }
  ],
  "total": 1,
  "count": 1
}
```

---

### GET /api/actions

**Query params:** `run_id`, `limit`, `offset`

**Response** – includes `file_available: true|false` per action.
```jsonc
{ "items": [...], "total": N, "actions": [...], "count": N }
```

---

### GET /api/actions/:id/file

Stream the file associated with an action (`.ics`, `.html`, `.txt`, `.md`).

- **200** – file bytes with appropriate `Content-Type`
- **403** – path is outside `SANDBOX_INBOX`
- **404** – action not found, or action has no file, or file missing on disk
- **413** – file > 2 MB

HTML files get `Content-Security-Policy: sandbox`.

---

### GET /api/profiles

All profiles with embedded `search_intent`.

**Response**
```jsonc
{ "items": [...], "total": N, "profiles": [...], "count": N }
```

---

### GET /api/profiles/:id

Single profile with embedded `search_intent`.

**Response** – profile row plus `profile` alias key.

404 if not found.

---

### GET /api/trap-pack

Trap Pack grader results.

- **404** – `tests/trap-pack/results.json` does not exist yet ("Trap Pack not run yet")
- **500** – file exists but is not valid JSON / missing required keys
- **200** – returns the results object

---

### GET /api/settings

Filtered settings (secrets redacted).

**Response**
```jsonc
{ "settings": { "run_interval_seconds": "3600", ... } }
```

Keys whose name contains `key`, `secret`, `token`, or `password` are omitted.

---

### POST /api/kill-switch

Toggle the kill-switch.  
**Body:** `{"on": true}` or `{"value": "true"|"false"}`

| Condition | Status |
|---|---|
| Success | **200** |
| Missing / invalid `on`/`value` | **400** |

**Response**
```jsonc
{ "kill_switch": true, "value": "true" }
```

---

### POST /api/runs/request

Request a new pipeline run.

| Condition | Status |
|---|---|
| Accepted | **202** |
| Run already in progress (`daemon_status.current_run_id` set) | **409** |
| Kill switch is active | **409** |

**Response (202)**
```jsonc
{ "requested": true, "run_requested": "true" }
```

---

### POST /api/review/:id

Resolve a review-queue item.

**Body:** `{"resolution": "accepted"|"rejected"|"ignored"}`

| Condition | Status |
|---|---|
| Resolved successfully | **200** |
| Item not found | **404** |
| Item already resolved | **409** |
| Invalid resolution value | **400** |

**Response (200)** – updated `review_queue` row.

---

### PUT /api/profiles/:id

Update mutable profile fields.

**Allowed fields:** `education_level`, `education_field`, `currently_enrolled`,
`graduation_year`, `experience_years`, `skills`, `work_auth`, `preferred_locations`, `languages`

Unknown fields → **400**.  `label` is not writable via this endpoint.

**Validation:**
- `education_level`: `high_school | bachelor | master | phd`
- `education_field`: string ≤ 100 chars or `null`
- `graduation_year`: integer 1990–2100 or `null`
- `experience_years`: number 0–60
- `skills`: list of ≤ 50 strings (each ≤ 40 chars)

**Response (200)** – updated profile row with embedded `search_intent`.

---

### PUT /api/profiles/:id/search-intent

Update a profile's search intent.

**Allowed fields:** `role_keywords`, `seniority`, `locations`, `remote_ok`,
`deadline_horizon_days`, `raw_input`, `confirmed`

- `confirmed: true` stamps `confirmed_at` with the current timestamp.
- **404** if no `search_intent` row exists for this profile.

**Response (200)** – updated `search_intent` row.

---

### POST /api/import

Queue a JSON file of opportunity items for future ingestion.

**Body:** a JSON array `[{...}, ...]` or `{"opportunities": [...]}`.

> [!NOTE]
> This endpoint **only writes to `data/imports/`** — it does **not** insert into
> `opportunities` or any other table. The ingestion pipeline (sanitiser → extractor → verifier)
> is planned and will process the queued file on the next run.

| Condition | Status |
|---|---|
| Stored | **202** |
| Body > 1 MB | **413** |
| List > 500 items | **413** |
| Non-list / non-dict body | **400** |

**Response (202)**
```jsonc
{ "status": "stored_pending_ingest", "count": 3, "file": "data/imports/import_20240101T000000_000000Z.json" }
```

---

## Write ownership

The API may **only** write to:

| Target | Endpoint |
|---|---|
| `settings.kill_switch` | `POST /api/kill-switch` |
| `settings.run_requested` | `POST /api/runs/request` |
| `review_queue` resolution columns | `POST /api/review/:id` |
| `profile` row | `PUT /api/profiles/:id` |
| `search_intent` row | `PUT /api/profiles/:id/search-intent` |
| `KILL_FILE` | `POST /api/kill-switch` |
| `data/imports/*.json` | `POST /api/import` |

The API **never** inserts or updates `opportunities`, `matches`, `events`, `actions`,
`runs`, `snapshots`, `evidence`, or `coverage`.
