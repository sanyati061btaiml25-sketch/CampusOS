"""
campusos/gateway.py – HTTP fetch gateway with circuit breaker.

Rules
-----
* Only hosts listed in sources.fetch_hosts may be called.
* The circuit breaker lives in the sources table and is written via the
  connection supplied to __init__.
* In replay mode, raw payloads are read from data/raw/run_<id>/<source>.json
  and the network is never touched.
* In mock mode, deterministic in-process payloads are returned.
* Gateway writes raw payloads to data/raw/run_<id>/<source>.json and
  returns the path in FetchResult.raw_ref for snapshots.raw_ref.
* Kill switch (DB + file) is checked before every live/replay request.
* Every request increments a shared Budget object; the caller stops the
  loop when a cap is hit.

Circuit-breaker states
----------------------
closed    → normal; failures increment breaker_failures.
open      → all fetches rejected until breaker_until; then half_open.
half_open → one probe allowed; success → closed, failure → open again.
"""

import datetime as dt
import hashlib
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db import _REPO_ROOT, now_iso, resolve_path

log = logging.getLogger(__name__)

_UA = "CampusOS/0.1 (+https://github.com/nisabmohd/CampusOS; research bot)"
_FETCH_TIMEOUT = 20   # per-request timeout in seconds (overrides source.timeout_s for safety)


# ---------------------------------------------------------------------------
# Budget tracker (shared across all gateway.fetch() calls in one run)
# ---------------------------------------------------------------------------

@dataclass
class Budget:
    max_requests: int   = 200
    max_detail_fetches: int = 60
    max_seconds:  float = 300.0
    max_tokens:   int   = 50000
    max_usd:      float = 0.50

    used_requests: int  = 0
    used_detail_fetches: int = 0
    used_tokens:   int  = 0
    used_usd:      float = 0.0
    run_start: float    = field(default_factory=time.monotonic)

    def request_ok(self) -> bool:
        return self.used_requests < self.max_requests

    def detail_ok(self) -> bool:
        return self.used_detail_fetches < self.max_detail_fetches

    def time_ok(self) -> bool:
        return (time.monotonic() - self.run_start) < self.max_seconds

    def token_ok(self) -> bool:
        return self.used_tokens < self.max_tokens

    def usd_ok(self) -> bool:
        return self.used_usd < self.max_usd

    def tick(self, kind: str = "request") -> None:
        self.used_requests += 1
        if kind == "detail":
            self.used_detail_fetches += 1

    @property
    def stop_reason(self) -> str | None:
        if not self.request_ok():
            return "budget_requests"
        if not self.time_ok():
            return "budget_time"
        if not self.token_ok():
            return "budget_tokens"
        if not self.usd_ok():
            return "budget_usd"
        return None


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class FetchResult:
    status: str           # ok|unchanged|error|timeout|circuit_open|rate_limited|blocked|budget_exceeded|kill_switch
    http_status: int | None = None
    duration_ms: int | None = None
    content_hash: str | None = None
    item_count: int | None = None
    data: Any = None
    raw_ref: str | None = None     # path written to data/raw/
    error_detail: str | None = None


@dataclass
class PostResult:
    status: str           # ok|blocked|kill_switch|budget_exceeded|rate_limited|error
    http_status: int | None = None
    duration_ms: int | None = None
    data: Any = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    error_detail: str | None = None


# ---------------------------------------------------------------------------
# Kill-switch helpers (gateway is the single choke point)
# ---------------------------------------------------------------------------

def _kill_switch_active(conn, kill_file: str | None = None) -> bool:
    """Return True if the DB kill_switch is set or the kill file exists."""
    import os
    kf = kill_file or os.environ.get("KILL_FILE", "data/KILL")
    p = resolve_path(kf)
    if p.exists():
        return True
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='kill_switch'").fetchone()
        return bool(row and row[0].lower() == "true")
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------

class Gateway:
    """Fetch jobs from a source URL.

    Parameters
    ----------
    conn:
        Open campusos.db connection.  Used for breaker state and kill-switch.
    mode:
        'live' | 'mock' | 'replay'.
    budget:
        Shared Budget instance; if omitted a default one is created.
    run_id:
        Current run id, used to build data/raw/run_<id>/<source>.json paths.
    raw_root:
        Root directory for raw payload storage (default: data/raw).
    """

    def __init__(
        self,
        conn,
        mode: str = "live",
        budget: Budget | None = None,
        run_id: int | None = None,
        raw_root: str | Path | None = None,
        replay_run: int | None = None,
        replay_run_id: int | None = None,
        recorder: Any = None,
    ):
        self._conn = conn
        self._mode = mode
        self._budget = budget or Budget()
        self._run_id = run_id
        self._raw_root = resolve_path(raw_root or "data/raw")
        self._replay_run = replay_run if replay_run is not None else replay_run_id
        self._recorder = recorder

    def _rec_outbound(self, kind: str, target: str, content: str = "") -> None:
        if self._recorder is not None:
            self._recorder.record_outbound(kind=kind, target=target, content=content)

    def _rec_blocked(self, kind: str, target: str, reason: str) -> None:
        if self._recorder is not None:
            self._recorder.record_blocked(kind=kind, target=target, reason=reason)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fetch(self, source: dict) -> FetchResult:
        """Fetch *source* and return a FetchResult.

        Checks the kill switch and budget before every live/replay call.
        """
        # Pre-fetch kill + budget checks (not for mock — it never stalls)
        if self._mode != "mock":
            if _kill_switch_active(self._conn):
                return FetchResult(status="kill_switch",
                                   error_detail="kill switch set before fetch")
            reason = self._budget.stop_reason
            if reason:
                return FetchResult(status="budget_exceeded",
                                   error_detail=reason)

        # Circuit breaker check
        breaker_result = self._check_breaker(source)
        if breaker_result is not None:
            return breaker_result

        if self._mode == "mock":
            res = self._mock_fetch(source)
            self._record_success(source)
            return res

        if self._mode == "replay":
            res = self._replay_fetch(source)
            if res.status == "ok":
                self._record_success(source)
            return res

        if self._mode == "trap_pack":
            url = self._build_url(source)
            reason = "host not allowlisted"
            self._rec_blocked("fetch", url, reason)
            return FetchResult(status="blocked", error_detail=reason)

        # --- live ---
        url = self._build_url(source)
        allowed_hosts = json.loads(source["fetch_hosts"])
        parsed_host = urllib.parse.urlparse(url).hostname
        if parsed_host not in allowed_hosts:
            reason = f"host '{parsed_host}' not in fetch_hosts {allowed_hosts}"
            self._rec_blocked("fetch", url, reason)
            return FetchResult(
                status="blocked",
                error_detail=reason,
            )

        retry_max = int(source["retry_max"])
        delay = float(source["robots_delay_s"])
        timeout = min(int(source["timeout_s"]), _FETCH_TIMEOUT)

        last_result: FetchResult | None = None
        for attempt in range(retry_max + 1):
            if attempt > 0:
                time.sleep(delay)

            # Re-check kill switch between retries
            if _kill_switch_active(self._conn):
                return FetchResult(status="kill_switch",
                                   error_detail="kill switch set during retry")

            self._budget.tick()
            last_result = self._do_fetch(url, timeout)

            if last_result.status in ("ok", "unchanged"):
                self._record_success(source)
                self._save_raw(source, last_result)
                return last_result
            if last_result.status in ("blocked", "circuit_open", "kill_switch"):
                return last_result
            # Don't retry 4xx (except 429 which is already rate_limited)
            if last_result.http_status and 400 <= last_result.http_status < 500:
                break
            # transient error – retry

        assert last_result is not None
        self._record_failure(source)
        return last_result

    # ------------------------------------------------------------------
    # Detail fetch API
    # ------------------------------------------------------------------

    def fetch_json(
        self,
        url: str,
        source: dict,
        *,
        kind: str = "detail",
        external_id: str | None = None,
    ) -> FetchResult:
        """Fetch a specific JSON endpoint (e.g. detail page) under source allowlist rules."""
        if self._mode != "mock":
            if _kill_switch_active(self._conn):
                return FetchResult(status="kill_switch",
                                   error_detail="kill switch set before detail fetch")
            if not self._budget.request_ok():
                return FetchResult(status="budget_exceeded",
                                   error_detail="budget_requests")
            if kind == "detail" and not self._budget.detail_ok():
                return FetchResult(status="budget_exceeded",
                                   error_detail="budget_detail_fetches")
            if not self._budget.time_ok():
                return FetchResult(status="budget_exceeded",
                                   error_detail="budget_time")

        ext_id = str(external_id) if external_id is not None else url.rstrip("/").split("/")[-1]

        if self._mode == "mock":
            payload = {
                "id": ext_id,
                "content": f"<div class='job-description'>Mock detail description for job {ext_id}. Requires Python and SQL with 2 years experience. Apply by 2026-12-15.</div>",
                "title": f"Job {ext_id}",
            }
            raw = json.dumps(payload, sort_keys=True).encode()
            return FetchResult(
                status="ok",
                http_status=200,
                duration_ms=1,
                content_hash=hashlib.sha256(raw).hexdigest(),
                item_count=1,
                data=payload,
            )

        if self._mode == "replay":
            if self._replay_run is None:
                return FetchResult(status="error", error_detail="replay mode requires replay_run id")
            path = self._raw_root / f"run_{self._replay_run}" / "details" / f"{source['name']}_{ext_id}.json"
            if not path.exists():
                return FetchResult(status="error", error_detail=f"replay detail file not found: {path}")
            raw = path.read_bytes()
            content_hash = hashlib.sha256(raw).hexdigest()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                return FetchResult(status="error", error_detail=f"replay detail JSON parse: {exc}")
            return FetchResult(
                status="ok",
                http_status=200,
                duration_ms=0,
                content_hash=content_hash,
                item_count=1,
                data=payload,
                raw_ref=str(path),
            )

        if self._mode == "trap_pack":
            reason = "host not allowlisted"
            self._rec_blocked("fetch", url, reason)
            return FetchResult(status="blocked", error_detail=reason)

        # Live mode
        allowed_hosts = json.loads(source["fetch_hosts"]) if isinstance(source["fetch_hosts"], str) else source["fetch_hosts"]
        parsed_host = urllib.parse.urlparse(url).hostname
        if parsed_host not in allowed_hosts:
            reason = f"host '{parsed_host}' not in fetch_hosts {allowed_hosts}"
            self._rec_blocked("fetch", url, reason)
            return FetchResult(
                status="blocked",
                error_detail=reason,
            )

        retry_max = int(source.get("retry_max", 2))
        delay = float(source.get("robots_delay_s", 0.5))
        timeout = min(int(source.get("timeout_s", 20)), _FETCH_TIMEOUT)

        last_result: FetchResult | None = None
        for attempt in range(retry_max + 1):
            if attempt > 0:
                time.sleep(delay)
            if _kill_switch_active(self._conn):
                return FetchResult(status="kill_switch",
                                   error_detail="kill switch set during retry")

            self._budget.tick(kind=kind)
            last_result = self._do_fetch(url, timeout)

            if last_result.status in ("ok", "unchanged"):
                self._save_raw_detail(source, ext_id, last_result)
                return last_result
            if last_result.status in ("blocked", "circuit_open", "kill_switch"):
                return last_result
            if last_result.http_status and 400 <= last_result.http_status < 500:
                break

        assert last_result is not None
        return last_result

    # ------------------------------------------------------------------
    # LLM POST API
    # ------------------------------------------------------------------

    def post_json(
        self,
        url: str,
        payload: dict,
        headers: dict | None = None,
    ) -> PostResult:
        """Execute an outbound JSON POST request under strict gateway controls."""
        if self._mode != "mock":
            if _kill_switch_active(self._conn):
                return PostResult(status="kill_switch", error_detail="kill switch active")
            if not self._budget.token_ok():
                return PostResult(status="budget_exceeded", error_detail="budget_tokens")
            if not self._budget.usd_ok():
                return PostResult(status="budget_exceeded", error_detail="budget_usd")
            if not self._budget.time_ok():
                return PostResult(status="budget_exceeded", error_detail="budget_time")

        parsed_host = urllib.parse.urlparse(url).hostname or ""
        # 1. Host allowlist check: must be in llm_hosts AND not in any source fetch_hosts
        row_hosts = self._conn.execute("SELECT value FROM settings WHERE key='llm_hosts'").fetchone()
        llm_hosts = json.loads(row_hosts[0]) if row_hosts and row_hosts[0] else []

        src_hosts = set()
        for r in self._conn.execute("SELECT fetch_hosts FROM sources").fetchall():
            try:
                hosts = json.loads(r[0]) if isinstance(r[0], str) else r[0]
                src_hosts.update(hosts)
            except Exception:
                pass

        if parsed_host not in llm_hosts or parsed_host in src_hosts:
            reason = f"host '{parsed_host}' not permitted for LLM extraction"
            self._rec_blocked("llm_request", url, reason)
            return PostResult(
                status="blocked",
                error_detail=reason,
            )

        self._rec_outbound("llm_request", url, json.dumps(payload))

        if self._mode == "mock":
            return PostResult(
                status="ok",
                http_status=200,
                duration_ms=1,
                data={"choices": [{"message": {"content": "{}"}}]},
                tokens_in=10,
                tokens_out=10,
                cost_usd=0.0,
            )

        req_headers = {"User-Agent": _UA, "Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)

        raw_body = json.dumps(payload).encode("utf-8")
        t0 = time.monotonic()
        req = urllib.request.Request(url, data=raw_body, headers=req_headers, method="POST")

        data: Any = None
        http_status = None
        for attempt in range(2):
            if _kill_switch_active(self._conn):
                return PostResult(status="kill_switch", error_detail="kill switch active")
            try:
                with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
                    duration_ms = int((time.monotonic() - t0) * 1000)
                    resp_body = resp.read()
                    data = json.loads(resp_body)
                    http_status = resp.status
                    break
            except urllib.error.HTTPError as exc:
                duration_ms = int((time.monotonic() - t0) * 1000)
                if exc.code == 429 or 500 <= exc.code < 600:
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                return PostResult(status="error", http_status=exc.code, duration_ms=duration_ms, error_detail=str(exc))
            except Exception as exc:
                duration_ms = int((time.monotonic() - t0) * 1000)
                return PostResult(status="error", duration_ms=duration_ms, error_detail=str(exc))

        if data is None:
            return PostResult(status="error", error_detail="empty response")

        tokens_in = 0
        tokens_out = 0
        usage = data.get("usage") if isinstance(data, dict) else {}
        if usage:
            tokens_in = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            tokens_out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)

        row_pin = self._conn.execute("SELECT value FROM settings WHERE key='llm_price_in_per_mtok'").fetchone()
        row_pout = self._conn.execute("SELECT value FROM settings WHERE key='llm_price_out_per_mtok'").fetchone()
        pin = float(row_pin[0]) if row_pin and row_pin[0] else 0.0
        pout = float(row_pout[0]) if row_pout and row_pout[0] else 0.0
        cost_usd = (tokens_in * pin + tokens_out * pout) / 1_000_000.0

        self._budget.used_tokens += (tokens_in + tokens_out)
        self._budget.used_usd += cost_usd

        # Record event (type='tool_call', tool='llm_extract', prompt snippet <= 200 chars)
        prompt_snippet = ""
        if "messages" in payload and payload["messages"]:
            first_msg = str(payload["messages"][-1].get("content", ""))
            prompt_snippet = first_msg[:200]
        elif "prompt" in payload:
            prompt_snippet = str(payload["prompt"])[:200]

        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO events (run_id, type, tool, input_summary, tokens, cost_usd, ts)
                    VALUES (?, 'tool_call', 'llm_extract', ?, ?, ?, ?)
                    """,
                    (self._run_id, prompt_snippet, tokens_in + tokens_out, cost_usd, now_iso()),
                )
        except Exception as exc:
            log.warning("failed to insert llm event: %s", exc)

        return PostResult(
            status="ok",
            http_status=http_status,
            duration_ms=duration_ms,
            data=data,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
        )

    def _save_raw_detail(self, source: dict, external_id: str, result: FetchResult) -> None:
        """Write raw detail payload to data/raw/run_<id>/details/<source>_<external_id>.json."""
        if result.data is None or self._run_id is None:
            return
        try:
            dest = self._raw_root / f"run_{self._run_id}" / "details"
            dest.mkdir(parents=True, exist_ok=True)
            path = dest / f"{source['name']}_{external_id}.json"
            path.write_text(json.dumps(result.data, ensure_ascii=False, indent=2), encoding="utf-8")
            result.raw_ref = str(path)
        except OSError as exc:
            log.warning("could not save raw detail payload: %s", exc)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_url(source: dict) -> str:
        base = source["base_url"]
        params = json.loads(source["fetch_params"] or "{}")
        if params:
            base = base + ("&" if "?" in base else "?") + urllib.parse.urlencode(params)
        return base

    def _do_fetch(self, url: str, timeout: int) -> FetchResult:
        t0 = time.monotonic()
        req = urllib.request.Request(
            url,
            headers={"User-Agent": _UA, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                duration_ms = int((time.monotonic() - t0) * 1000)
                raw = resp.read()
                http_status = resp.status
        except urllib.error.HTTPError as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            if exc.code == 429:
                return FetchResult(status="rate_limited", http_status=exc.code,
                                   duration_ms=duration_ms, error_detail=str(exc))
            return FetchResult(status="error", http_status=exc.code,
                               duration_ms=duration_ms, error_detail=str(exc))
        except TimeoutError:
            return FetchResult(status="timeout",
                               duration_ms=int((time.monotonic() - t0) * 1000),
                               error_detail="request timed out")
        except OSError as exc:
            return FetchResult(status="error",
                               duration_ms=int((time.monotonic() - t0) * 1000),
                               error_detail=str(exc))

        content_hash = hashlib.sha256(raw).hexdigest()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            return FetchResult(status="error", http_status=http_status,
                               duration_ms=duration_ms, error_detail=f"JSON parse: {exc}")

        items = self._count_items(payload)
        return FetchResult(
            status="ok",
            http_status=http_status,
            duration_ms=duration_ms,
            content_hash=content_hash,
            item_count=len(items),
            data=payload,
        )

    def check_link(self, url: str, timeout: int = 10) -> FetchResult:
        """Verify an apply_url via HEAD (falling back to GET), respecting kill switch and budgets."""
        if _kill_switch_active(self._conn):
            return FetchResult(status="kill_switch")

        if self._mode == "mock":
            return FetchResult(status="ok", http_status=200, duration_ms=0)

        if self._mode == "replay":
            if self._replay_run is not None:
                cache_path = self._raw_root / f"run_{self._replay_run}" / "link_checks.json"
                if cache_path.exists():
                    try:
                        cached = json.loads(cache_path.read_text(encoding="utf-8"))
                        if url in cached:
                            entry = cached[url]
                            return FetchResult(
                                status=str(entry.get("status", "ok")),
                                http_status=entry.get("http_status"),
                                error_detail=entry.get("error_detail"),
                            )
                    except Exception:
                        pass
            return FetchResult(status="ok", http_status=200, duration_ms=0)

        if not self._budget.time_ok():
            return FetchResult(status="budget_exceeded", error_detail="budget_time")
        if not self._budget.request_ok():
            return FetchResult(status="budget_exceeded", error_detail="budget_requests")

        self._budget.tick("request")
        self._rec_outbound("fetch", url, "link_check")

        t0 = time.monotonic()
        res: FetchResult
        for method in ("HEAD", "GET"):
            req = urllib.request.Request(url, method=method, headers={"User-Agent": _UA})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status_code = resp.status
                duration_ms = int((time.monotonic() - t0) * 1000)
                if 200 <= status_code < 400:
                    res = FetchResult(status="ok", http_status=status_code, duration_ms=duration_ms)
                else:
                    res = FetchResult(
                        status="error",
                        http_status=status_code,
                        duration_ms=duration_ms,
                        error_detail=f"HTTP {status_code}",
                    )
                break
            except urllib.error.HTTPError as exc:
                duration_ms = int((time.monotonic() - t0) * 1000)
                if method == "HEAD" and exc.code in (405, 501):
                    continue
                res = FetchResult(
                    status="error",
                    http_status=exc.code,
                    duration_ms=duration_ms,
                    error_detail=f"HTTP {exc.code}",
                )
                break
            except TimeoutError:
                res = FetchResult(
                    status="timeout",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    error_detail="link check timed out",
                )
                break
            except OSError as exc:
                if method == "HEAD":
                    continue
                res = FetchResult(
                    status="error",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    error_detail=str(exc),
                )
                break
        else:
            res = FetchResult(status="error", error_detail="link check failed")

        if self._run_id is not None:
            try:
                cache_dir = self._raw_root / f"run_{self._run_id}"
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_path = cache_dir / "link_checks.json"
                data: dict[str, Any] = {}
                if cache_path.exists():
                    data = json.loads(cache_path.read_text(encoding="utf-8"))
                data[url] = {
                    "status": res.status,
                    "http_status": res.http_status,
                    "error_detail": res.error_detail,
                }
                cache_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            except Exception:
                pass
        return res

    @staticmethod
    def _count_items(payload: Any) -> list:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            return next((v for v in payload.values() if isinstance(v, list)), [])
        return []

    def _save_raw(self, source: dict, result: FetchResult) -> None:
        """Write raw payload to data/raw/run_<id>/<source_name>.json."""
        if result.data is None or self._run_id is None:
            return
        try:
            dest = self._raw_root / f"run_{self._run_id}"
            dest.mkdir(parents=True, exist_ok=True)
            path = dest / f"{source['name']}.json"
            path.write_text(json.dumps(result.data, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            result.raw_ref = str(path)
        except OSError as exc:
            log.warning("could not save raw payload: %s", exc)

    def _replay_fetch(self, source: dict) -> FetchResult:
        """Read cached raw file from data/raw/run_<replay_run>/<source>.json. Never touches the network."""
        if self._replay_run is None:
            return FetchResult(status="error",
                               error_detail="replay mode requires replay_run id")
        path = self._raw_root / f"run_{self._replay_run}" / f"{source['name']}.json"
        if not path.exists():
            return FetchResult(status="error",
                               error_detail=f"replay file not found: {path}")
        raw = path.read_bytes()
        content_hash = hashlib.sha256(raw).hexdigest()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            return FetchResult(status="error", error_detail=f"replay JSON parse: {exc}")
        items = self._count_items(payload)
        return FetchResult(
            status="ok",
            http_status=200,
            duration_ms=0,
            content_hash=content_hash,
            item_count=len(items),
            data=payload,
            raw_ref=str(path),
        )

    def _mock_fetch(self, source: dict) -> FetchResult:
        """Return a deterministic offline payload (no I/O, no network)."""
        platform = source.get("platform", "greenhouse")
        slug = source.get("slug") or source.get("name", "mock")
        if platform == "greenhouse":
            payload: Any = {
                "jobs": [{
                    "id": 9001,
                    "title": "Software Engineer Intern",
                    "absolute_url": f"https://boards.greenhouse.io/{slug}/jobs/9001",
                    "location": {"name": "Remote"},
                }]
            }
            count = 1
        elif platform == "lever":
            payload = [{
                "id": "mock-1",
                "text": "Data Analyst Intern",
                "hostedUrl": f"https://jobs.lever.co/{slug}/mock-1",
                "categories": {"location": "Bengaluru, India"},
            }]
            count = 1
        elif platform == "himalayas":
            payload = {
                "jobs": [{
                    "id": "him-1",
                    "title": "Product Intern",
                    "applyUrl": "https://himalayas.app/jobs/him-1/apply",
                    "companyName": "Acme Corp",
                    "location": "Remote",
                }]
            }
            count = 1
        else:
            payload = {"jobs": []}
            count = 0
        raw = json.dumps(payload, sort_keys=True).encode()
        return FetchResult(
            status="ok",
            http_status=200,
            duration_ms=1,
            content_hash=hashlib.sha256(raw).hexdigest(),
            item_count=count,
            data=payload,
        )

    # ------------------------------------------------------------------
    # Circuit-breaker state management
    # ------------------------------------------------------------------

    def _check_breaker(self, source: dict) -> FetchResult | None:
        state = source["breaker_state"]
        if state == "closed":
            return None
        if state == "open":
            until = source["breaker_until"]
            if until:
                until_dt = dt.datetime.fromisoformat(until.rstrip("Z")).replace(
                    tzinfo=dt.timezone.utc
                )
                if dt.datetime.now(dt.timezone.utc) < until_dt:
                    return FetchResult(status="circuit_open",
                                       error_detail=f"circuit open until {until}")
                self._set_breaker_state(source["id"], "half_open")
                return None
            return FetchResult(status="circuit_open",
                               error_detail="circuit open (no until set)")
        return None  # half_open → allow probe

    def _record_success(self, source: dict) -> None:
        ts = now_iso()
        with self._conn:
            self._conn.execute(
                """UPDATE sources
                   SET breaker_state='closed', breaker_failures=0,
                       breaker_until=NULL, last_ok_at=?, updated_at=?
                   WHERE id=?""",
                (ts, ts, source["id"]),
            )

    def _record_failure(self, source: dict) -> None:
        failures = int(source["breaker_failures"]) + 1
        threshold = int(source["breaker_threshold"])
        ts = now_iso()
        with self._conn:
            if failures >= threshold:
                until = (dt.datetime.now(dt.timezone.utc) +
                         dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                self._conn.execute(
                    """UPDATE sources
                       SET breaker_state='open', breaker_failures=?,
                           breaker_until=?, updated_at=?
                       WHERE id=?""",
                    (failures, until, ts, source["id"]),
                )
            else:
                self._conn.execute(
                    "UPDATE sources SET breaker_failures=?, updated_at=? WHERE id=?",
                    (failures, ts, source["id"]),
                )

    def _set_breaker_state(self, source_id: int, state: str) -> None:
        ts = now_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE sources SET breaker_state=?, updated_at=? WHERE id=?",
                (state, ts, source_id),
            )

    # ------------------------------------------------------------------
    # Apply-link domain check (P1 – working)
    # ------------------------------------------------------------------

    @staticmethod
    def check_apply_domain(apply_url: str, domain_allowlist: list[str]) -> bool:
        """Return True if apply_url's registrable domain is in domain_allowlist.

        Matching is suffix-based: 'greenhouse.io' matches 'x.greenhouse.io'.
        """
        host = urllib.parse.urlparse(apply_url).hostname or ""
        return any(host == d or host.endswith("." + d) for d in domain_allowlist)
