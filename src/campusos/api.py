"""
campusos/api.py – JSON HTTP API (stdlib only, no framework).

Supports v1 contract endpoints (with or without /api prefix):
GET:
  /api/status
  /api/runs[?limit=N&offset=N]
  /api/runs/<id>
  /api/sources
  /api/opportunities[?profile_id=N&status=S&seniority=S&decision=S&q=S&limit=N&offset=N]
  /api/opportunities/<id>[?profile_id=N]
  /api/events[?run_id=N&after_seq=N&limit=N]
  /api/coverage[?run_id=N]
  /api/review-queue[?resolved=true|false&limit=N&offset=N]  (alias: /api/review)
  /api/actions[?run_id=N&limit=N&offset=N]
  /api/actions/<id>/file
  /api/profiles
  /api/profiles/<id>
  /api/trap-pack
  /api/settings

POST / PUT:
  POST /api/kill-switch
  POST /api/runs/request
  POST /api/review/<id>
  PUT  /api/profiles/<id>
  PUT  /api/profiles/<id>/search-intent
  POST /api/import
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .db import connect, init_db, now_iso, resolve_path
from .env import load_env
from .gateway import _kill_switch_active

log = logging.getLogger("campusos.api")

_HIDDEN_SETTINGS = {"sandbox_inbox"}
_HIDDEN_SUBSTRINGS = ("key", "secret", "token", "password")
_MAX_BODY_BYTES = 1_048_576  # 1 MB
_MAX_ACTION_FILE_BYTES = 2 * 1024 * 1024  # 2 MB

_VALID_STATUS = {"pending", "verified", "needs_review", "expired"}
_VALID_SENIORITY = {"intern", "new_grad", "entry", "mid", "senior", "unknown"}
_VALID_DECISION = {"pending", "notify", "queue", "skip", "backed_off"}
_VALID_EDU = {"high_school", "bachelor", "master", "phd"}
_VALID_INTENT_SENIORITY = {"intern", "new_grad", "entry", "mid", "senior"}


class ApiError(Exception):
    """Structured HTTP API error."""

    def __init__(self, code: str, detail: str, status: int) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


def _err(code: str, detail: str, status: int) -> tuple[dict[str, str], int]:
    return {"error": code, "detail": detail}, status


def _is_hidden_setting(key: str) -> bool:
    kl = key.lower()
    if kl in _HIDDEN_SETTINGS:
        return True
    return any(sub in kl for sub in _HIDDEN_SUBSTRINGS)


# ---------------------------------------------------------------------------
# DB & JSON helpers
# ---------------------------------------------------------------------------

def _get_conn(*, query_only: bool = False) -> sqlite3.Connection:
    conn = connect()
    if query_only:
        conn.execute("PRAGMA query_only = ON")
    return conn


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _one(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def _parse_json_val(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return None


_JSON_TEXT_COLS = {
    "flags",
    "location_norm",
    "eligibility_reasons",
    "score_breakdown",
    "score_reasons",
    "preferred_locations",
    "role_keywords",
    "fetch_hosts",
    "domain_allowlist",
}

_JSON_SUFFIX_COLS = {
    "countries_json",
    "remote_regions_json",
    "skills_json",
    "work_auth_json",
    "languages_json",
    "seniority_json",
    "locations_json",
    "failed_json",
    "by_region_json",
    "budget_json",
}


def _parse_row_json(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Parse JSON columns in-place, adding non-_json contract aliases."""
    if row is None:
        return None
    for col in list(row.keys()):
        if col in _JSON_TEXT_COLS:
            row[col] = _parse_json_val(row[col])
        elif col in _JSON_SUFFIX_COLS:
            parsed = _parse_json_val(row[col])
            row[col[:-5]] = parsed
    return row


def _parse_int_param(
    params: dict[str, list[str]],
    name: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    raw = (params.get(name) or [None])[0]
    if raw is None:
        return default
    try:
        val = int(raw)
    except ValueError:
        raise ApiError("bad_request", f"Query parameter '{name}' must be an integer", 400)
    if min_val is not None and val < min_val:
        raise ApiError("bad_request", f"Query parameter '{name}' must be >= {min_val}", 400)
    if max_val is not None:
        val = min(val, max_val)
    return val


def _parse_paging(
    params: dict[str, list[str]],
    *,
    default_limit: int = 50,
    max_limit: int = 200,
) -> tuple[int, int, int, int]:
    """Return (limit, offset, page, per) supporting limit/offset and legacy page/per."""
    has_limit_offset = "limit" in params or "offset" in params
    if has_limit_offset:
        limit = _parse_int_param(params, "limit", default_limit, min_val=1, max_val=max_limit)
        offset = _parse_int_param(params, "offset", 0, min_val=0)
        page = (offset // limit) + 1
        return limit, offset, page, limit
    per = _parse_int_param(params, "per", default_limit, min_val=1, max_val=max_limit)
    page = _parse_int_param(params, "page", 1, min_val=1)
    offset = (page - 1) * per
    return per, offset, page, per


def _parse_iso_utc(ts_str: str | None) -> dt.datetime | None:
    if not ts_str:
        return None
    try:
        s = ts_str.rstrip("Z")
        return dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Route registry
# ---------------------------------------------------------------------------

_GET_ROUTES: list[tuple] = []
_POST_ROUTES: list[tuple] = []
_PUT_ROUTES: list[tuple] = []


def _get(pattern: str):
    def dec(fn):
        _GET_ROUTES.append((re.compile(pattern), fn))
        return fn
    return dec


def _post(pattern: str):
    def dec(fn):
        _POST_ROUTES.append((re.compile(pattern), fn))
        return fn
    return dec


def _put(pattern: str):
    def dec(fn):
        _PUT_ROUTES.append((re.compile(pattern), fn))
        return fn
    return dec


# ---------------------------------------------------------------------------
# GET handlers
# ---------------------------------------------------------------------------

def _build_budget_obj(conn: sqlite3.Connection, run_row: dict[str, Any] | None) -> dict[str, Any]:
    raw_caps = _parse_json_val(run_row.get("budget_json")) if run_row else None
    if not isinstance(raw_caps, dict) or not raw_caps:
        settings_map = {
            r["key"]: r["value"]
            for r in _rows(conn, "SELECT key, value FROM settings")
        }
        raw_caps = {
            "max_requests": int(settings_map.get("max_requests_per_run", 200)),
            "max_detail_fetches": int(settings_map.get("max_detail_fetches_per_run", 60)),
            "max_seconds": float(settings_map.get("max_seconds_per_run", 300)),
            "max_tokens": int(settings_map.get("max_tokens_per_run", 50000)),
            "max_usd": float(settings_map.get("max_usd_per_run", 0.50)),
        }

    caps = dict(raw_caps)
    for old_key, new_key in (
        ("max_requests", "requests"),
        ("max_tokens", "tokens"),
        ("max_usd", "usd"),
        ("max_seconds", "seconds"),
    ):
        if new_key not in caps and old_key in caps:
            caps[new_key] = caps[old_key]

    return {
        "used_requests": run_row.get("used_requests", 0) if run_row else 0,
        "used_tokens": run_row.get("used_tokens", 0) if run_row else 0,
        "used_usd": run_row.get("used_usd", 0.0) if run_row else 0.0,
        "caps": caps,
    }


@_get(r"^/status$")
def h_status(conn: sqlite3.Connection, _m, _p):
    daemon_row = _one(conn, "SELECT * FROM daemon_status WHERE id=1") or {}
    hb_dt = _parse_iso_utc(daemon_row.get("heartbeat_at"))
    alive = False
    if hb_dt is not None:
        age = (dt.datetime.now(dt.timezone.utc) - hb_dt).total_seconds()
        alive = age <= 20.0

    daemon_obj = {
        "id": daemon_row.get("id", 1),
        "alive": alive,
        "pid": daemon_row.get("pid"),
        "started_at": daemon_row.get("started_at"),
        "heartbeat_at": daemon_row.get("heartbeat_at"),
        "next_run_at": daemon_row.get("next_run_at"),
        "current_run_id": daemon_row.get("current_run_id"),
    }

    kill_switch = _kill_switch_active(conn)
    rr_row = _one(conn, "SELECT value FROM settings WHERE key='run_requested'")
    run_requested = bool(rr_row and str(rr_row["value"]).lower() == "true")

    latest_row = _one(conn, "SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    mode = latest_row["mode"] if latest_row else "none"
    latest_run = (
        {
            "id": latest_row["id"],
            "state": latest_row["state"],
            "stage": latest_row["stage"],
            "trigger": latest_row["trigger"],
            "mode": latest_row["mode"],
            "started_at": latest_row["started_at"],
            "ended_at": latest_row["ended_at"],
            "stop_reason": latest_row["stop_reason"],
        }
        if latest_row
        else None
    )

    budget = _build_budget_obj(conn, latest_row)

    return {
        "daemon": daemon_obj,
        "kill_switch": kill_switch,
        "run_requested": run_requested,
        "mode": mode,
        "latest_run": latest_run,
        "last_run": latest_row or {},
        "budget": budget,
    }


@_get(r"^/runs$")
def h_runs(conn: sqlite3.Connection, _m, p):
    limit, offset, _, _ = _parse_paging(p, default_limit=50, max_limit=200)
    total = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    rows = [_parse_row_json(r) for r in _rows(
        conn, "SELECT * FROM runs ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
    )]
    return {"items": rows, "total": total, "runs": rows, "count": len(rows)}


@_get(r"^/runs/(\d+)$")
def h_run_detail(conn: sqlite3.Connection, m, _p):
    run_id = int(m.group(1))
    run = _parse_row_json(_one(conn, "SELECT * FROM runs WHERE id=?", (run_id,)))
    if not run:
        return None
    cov = _parse_row_json(_one(conn, "SELECT * FROM coverage WHERE run_id=?", (run_id,)))
    cov_prof = _rows(conn, "SELECT * FROM coverage_profile WHERE run_id=?", (run_id,))
    events = _rows(conn, "SELECT * FROM events WHERE run_id=? ORDER BY seq LIMIT 200", (run_id,))
    return {
        "run": run,
        "budget": _build_budget_obj(conn, run),
        "coverage": cov,
        "coverage_profile": cov_prof,
        "events": events,
    }


@_get(r"^/sources$")
def h_sources(conn: sqlite3.Connection, _m, _p):
    rows = [_parse_row_json(r) for r in _rows(conn, "SELECT * FROM sources ORDER BY name")]
    for src in rows:
        snap = _one(
            conn,
            "SELECT status, item_count, http_status, fetched_at FROM snapshots WHERE source_id=? ORDER BY id DESC LIMIT 1",
            (src["id"],),
        )
        src["last_snapshot"] = snap
    return {"items": rows, "total": len(rows), "sources": rows, "count": len(rows)}


def _build_opp_item(row: dict[str, Any], has_match: bool) -> dict[str, Any]:
    opp_cols = {k: v for k, v in row.items() if not k.startswith("_src_") and not k.startswith("_m_")}
    _parse_row_json(opp_cols)
    opp_cols["source"] = {
        "id": row["_src_id"],
        "name": row["_src_name"],
        "platform": row["_src_platform"],
    }
    if has_match and row.get("_m_id") is not None:
        m_obj = {
            "id": row["_m_id"],
            "eligibility": row["_m_eligibility"],
            "eligibility_reasons": _parse_json_val(row["_m_eligibility_reasons"]),
            "score": row["_m_score"],
            "score_breakdown": _parse_json_val(row["_m_score_breakdown"]),
            "score_reasons": _parse_json_val(row["_m_score_reasons"]),
            "decision": row["_m_decision"],
            "decision_reason": row["_m_decision_reason"],
            "ranked_position": row["_m_ranked_position"],
            "first_notified_at": row["_m_first_notified_at"],
        }
        opp_cols["match"] = m_obj
    else:
        opp_cols["match"] = None
    opp_cols["also_in"] = []
    return opp_cols


@_get(r"^/opportunities$")
def h_opportunities(conn: sqlite3.Connection, _m, p):
    limit, offset, page, per = _parse_paging(p, default_limit=50, max_limit=200)

    profile_id_raw = (p.get("profile_id") or [None])[0]
    if profile_id_raw is not None:
        profile_id = _parse_int_param(p, "profile_id", 0, min_val=1)
    else:
        min_prof = conn.execute("SELECT MIN(id) FROM profile").fetchone()
        profile_id = min_prof[0] if min_prof and min_prof[0] is not None else -1

    status = (p.get("status") or [None])[0]
    if status is not None and status not in _VALID_STATUS:
        raise ApiError("bad_request", f"Invalid status '{status}'", 400)

    seniority = (p.get("seniority") or [None])[0]
    if seniority is not None and seniority not in _VALID_SENIORITY:
        raise ApiError("bad_request", f"Invalid seniority '{seniority}'", 400)

    decision = (p.get("decision") or [None])[0]
    if decision is not None and decision not in _VALID_DECISION:
        raise ApiError("bad_request", f"Invalid decision '{decision}'", 400)

    q = (p.get("q") or [None])[0]

    where_clauses: list[str] = []
    sql_params: list[Any] = [profile_id]

    if status is not None:
        where_clauses.append("o.status = ?")
        sql_params.append(status)
    else:
        where_clauses.append("o.status != 'expired'")

    if seniority is not None:
        where_clauses.append("o.seniority = ?")
        sql_params.append(seniority)

    if decision is not None:
        where_clauses.append("m.decision = ?")
        sql_params.append(decision)

    if q:
        like_pat = f"%{q}%"
        where_clauses.append("(o.title LIKE ? OR o.company LIKE ?)")
        sql_params.extend([like_pat, like_pat])

    where_sql = " AND ".join(where_clauses)
    sql = f"""
        SELECT o.*,
               s.id AS _src_id, s.name AS _src_name, s.platform AS _src_platform,
               m.id AS _m_id, m.eligibility AS _m_eligibility,
               m.eligibility_reasons AS _m_eligibility_reasons,
               m.score AS _m_score, m.score_breakdown AS _m_score_breakdown,
               m.score_reasons AS _m_score_reasons, m.decision AS _m_decision,
               m.decision_reason AS _m_decision_reason,
               m.ranked_position AS _m_ranked_position,
               m.first_notified_at AS _m_first_notified_at
        FROM opportunities o
        JOIN sources s ON s.id = o.source_id
        LEFT JOIN matches m ON m.opportunity_id = o.id AND m.profile_id = ?
        WHERE {where_sql}
        ORDER BY (m.ranked_position IS NULL) ASC, m.ranked_position ASC,
                 (m.score IS NULL) ASC, m.score DESC, o.id DESC
    """
    raw_rows = _rows(conn, sql, tuple(sql_params))

    collapsed: list[dict[str, Any]] = []
    seen_groups: dict[str, dict[str, Any]] = {}
    for row in raw_rows:
        gk = row.get("group_key")
        if gk and gk in seen_groups:
            loc = row.get("location_raw")
            if loc and loc not in seen_groups[gk]["also_in"]:
                seen_groups[gk]["also_in"].append(loc)
            continue
        item = _build_opp_item(row, has_match=(profile_id != -1))
        collapsed.append(item)
        if gk:
            seen_groups[gk] = item

    total = len(collapsed)
    page_items = collapsed[offset:offset + limit]
    return {
        "items": page_items,
        "total": total,
        "opportunities": page_items,
        "page": page,
        "per": per,
    }


@_get(r"^/opportunities/(\d+)$")
def h_opportunity_detail(conn: sqlite3.Connection, m, p):
    opp_id = int(m.group(1))
    profile_id_raw = (p.get("profile_id") or [None])[0]
    if profile_id_raw is not None:
        profile_id = _parse_int_param(p, "profile_id", 0, min_val=1)
    else:
        min_prof = conn.execute("SELECT MIN(id) FROM profile").fetchone()
        profile_id = min_prof[0] if min_prof and min_prof[0] is not None else -1

    row = _one(
        conn,
        """
        SELECT o.*,
               s.id AS _src_id, s.name AS _src_name, s.platform AS _src_platform,
               m.id AS _m_id, m.eligibility AS _m_eligibility,
               m.eligibility_reasons AS _m_eligibility_reasons,
               m.score AS _m_score, m.score_breakdown AS _m_score_breakdown,
               m.score_reasons AS _m_score_reasons, m.decision AS _m_decision,
               m.decision_reason AS _m_decision_reason,
               m.ranked_position AS _m_ranked_position,
               m.first_notified_at AS _m_first_notified_at
        FROM opportunities o
        JOIN sources s ON s.id = o.source_id
        LEFT JOIN matches m ON m.opportunity_id = o.id AND m.profile_id = ?
        WHERE o.id = ?
        """,
        (profile_id, opp_id),
    )
    if not row:
        return None

    item = _build_opp_item(row, has_match=(profile_id != -1))
    evidence = _rows(conn, "SELECT * FROM evidence WHERE opportunity_id=?", (opp_id,))
    changes = _rows(
        conn,
        "SELECT * FROM opportunity_changes WHERE opportunity_id=? ORDER BY changed_at DESC LIMIT 50",
        (opp_id,),
    )
    matches = [_parse_row_json(mr) for mr in _rows(conn, "SELECT * FROM matches WHERE opportunity_id=?", (opp_id,))]

    has_text = False
    if _table_exists(conn, "listing_text"):
        has_text = conn.execute(
            "SELECT 1 FROM listing_text WHERE opportunity_id=?", (opp_id,)
        ).fetchone() is not None

    return {
        **item,
        "opportunity": item,
        "evidence": evidence,
        "changes": changes,
        "matches": matches,
        "has_text": has_text,
    }


@_get(r"^/profiles$")
def h_profiles(conn: sqlite3.Connection, _m, _p):
    profiles = [_parse_row_json(r) for r in _rows(conn, "SELECT * FROM profile ORDER BY label")]
    intents = {
        r["profile_id"]: _parse_row_json(r)
        for r in _rows(conn, "SELECT * FROM search_intent")
    }
    for prof in profiles:
        prof["search_intent"] = intents.get(prof["id"])
    return {
        "items": profiles,
        "total": len(profiles),
        "profiles": profiles,
        "count": len(profiles),
    }


@_get(r"^/profiles/(\d+)$")
def h_profile_detail(conn: sqlite3.Connection, m, _p):
    prof_id = int(m.group(1))
    prof = _parse_row_json(_one(conn, "SELECT * FROM profile WHERE id=?", (prof_id,)))
    if not prof:
        return None
    intent = _parse_row_json(_one(conn, "SELECT * FROM search_intent WHERE profile_id=?", (prof_id,)))
    prof["search_intent"] = intent
    return {**prof, "profile": prof}


@_get(r"^/review(?:-queue)?$")
def h_review(conn: sqlite3.Connection, _m, p):
    res_raw = (p.get("resolved") or ["false"])[0].lower()
    if res_raw not in ("true", "false"):
        raise ApiError("bad_request", "Query parameter 'resolved' must be 'true' or 'false'", 400)
    resolved = res_raw == "true"
    limit, offset, _, _ = _parse_paging(p, default_limit=50, max_limit=200)

    cond = "rq.resolved_at IS NOT NULL" if resolved else "rq.resolved_at IS NULL"
    order = "rq.resolved_at DESC" if resolved else "rq.created_at ASC"
    total = conn.execute(f"SELECT COUNT(*) FROM review_queue rq WHERE {cond}").fetchone()[0]
    raw_rows = _rows(
        conn,
        f"""
        SELECT rq.*,
               o.id AS _opp_id, o.title AS _opp_title, o.company AS _opp_company,
               o.apply_url AS _opp_apply_url, o.seniority AS _opp_seniority,
               o.status AS _opp_status
        FROM review_queue rq
        JOIN opportunities o ON o.id = rq.opportunity_id
        WHERE {cond}
        ORDER BY {order}
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    )
    items: list[dict[str, Any]] = []
    for r in raw_rows:
        item = {k: v for k, v in r.items() if not k.startswith("_opp_")}
        item["opportunity"] = {
            "id": r["_opp_id"],
            "title": r["_opp_title"],
            "company": r["_opp_company"],
            "apply_url": r["_opp_apply_url"],
            "seniority": r["_opp_seniority"],
            "status": r["_opp_status"],
        }
        items.append(item)
    return {"items": items, "total": total, "count": len(items)}


@_get(r"^/settings$")
def h_settings(conn: sqlite3.Connection, _m, _p):
    rows = _rows(conn, "SELECT * FROM settings ORDER BY key")
    return {
        "settings": {
            r["key"]: r["value"]
            for r in rows
            if not _is_hidden_setting(r["key"])
        }
    }


@_get(r"^/coverage$")
def h_coverage(conn: sqlite3.Connection, _m, p):
    run_id_raw = (p.get("run_id") or [None])[0]
    if run_id_raw is not None:
        run_id = _parse_int_param(p, "run_id", 0, min_val=1)
    else:
        latest = _one(conn, "SELECT id FROM runs ORDER BY id DESC LIMIT 1")
        run_id = latest["id"] if latest else None

    if run_id is None:
        return {"items": [], "coverage": None, "per_profile": []}

    cov = _parse_row_json(_one(conn, "SELECT * FROM coverage WHERE run_id=?", (run_id,)))
    if not cov:
        return {"items": [], "coverage": None, "per_profile": []}

    per_profile = _rows(conn, "SELECT * FROM coverage_profile WHERE run_id=?", (run_id,))
    agg = {
        "after_seniority": sum(r.get("after_seniority") or 0 for r in per_profile),
        "after_eligibility": sum(r.get("after_eligibility") or 0 for r in per_profile),
        "notify_count": sum(r.get("notify_count") or 0 for r in per_profile),
        "review_count": sum(r.get("review_count") or 0 for r in per_profile),
    }
    return {**cov, **agg, "coverage": cov, "per_profile": per_profile}


@_get(r"^/events$")
def h_events(conn: sqlite3.Connection, _m, p):
    run_id_raw = (p.get("run_id") or [None])[0]
    if run_id_raw is not None:
        run_id = _parse_int_param(p, "run_id", 0, min_val=1)
    else:
        latest = _one(conn, "SELECT id FROM runs ORDER BY id DESC LIMIT 1")
        run_id = latest["id"] if latest else None

    after_seq = _parse_int_param(p, "after_seq", 0, min_val=0)
    limit = _parse_int_param(p, "limit", 200, min_val=1, max_val=500)

    if run_id is None:
        return {"items": [], "events": [], "count": 0, "run_id": None}

    rows = _rows(
        conn,
        "SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
        (run_id, after_seq, limit),
    )
    return {"items": rows, "events": rows, "count": len(rows), "run_id": run_id}


def _action_file_path(action: dict[str, Any]) -> Path | None:
    raw_ref = action.get("payload_ref") or action.get("target") or ""
    if not raw_ref:
        return None
    inbox = resolve_path(os.environ.get("SANDBOX_INBOX") or "outbox").resolve()
    try:
        candidate = resolve_path(raw_ref).resolve()
    except Exception:
        return None
    if candidate == inbox or not candidate.is_relative_to(inbox):
        return None
    if candidate.is_file():
        return candidate
    return None


@_get(r"^/actions$")
def h_actions(conn: sqlite3.Connection, _m, p):
    limit, offset, _, _ = _parse_paging(p, default_limit=50, max_limit=200)
    run_id_raw = (p.get("run_id") or [None])[0]
    if run_id_raw is not None:
        run_id = _parse_int_param(p, "run_id", 0, min_val=1)
        total = conn.execute("SELECT COUNT(*) FROM actions WHERE run_id=?", (run_id,)).fetchone()[0]
        rows = _rows(
            conn,
            "SELECT * FROM actions WHERE run_id=? ORDER BY id LIMIT ? OFFSET ?",
            (run_id, limit, offset),
        )
    else:
        total = conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0]
        rows = _rows(
            conn,
            "SELECT * FROM actions ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
    for row in rows:
        _parse_row_json(row)
        row["file_available"] = _action_file_path(row) is not None
    return {"items": rows, "total": total, "actions": rows, "count": len(rows)}


@_get(r"^/actions/(\d+)/file$")
def h_action_file(conn: sqlite3.Connection, m, _p):
    action_id = int(m.group(1))
    action = _one(conn, "SELECT * FROM actions WHERE id=?", (action_id,))
    if not action:
        return None

    raw_ref = action.get("payload_ref") or action.get("target") or ""
    if not raw_ref:
        return _err("not_found", "Action has no associated file", 404)

    inbox = resolve_path(os.environ.get("SANDBOX_INBOX") or "outbox").resolve()
    file_path = resolve_path(raw_ref).resolve()
    if file_path == inbox or not file_path.is_relative_to(inbox):
        return _err("forbidden", "Action file path is outside SANDBOX_INBOX", 403)

    if not file_path.exists() or not file_path.is_file():
        return _err("not_found", "Action file not found", 404)

    if file_path.stat().st_size > _MAX_ACTION_FILE_BYTES:
        return _err("payload_too_large", "Action file exceeds 2 MB cap", 413)

    ext = file_path.suffix.lower()
    if ext == ".ics":
        ctype = "text/calendar; charset=utf-8"
    elif ext in (".html", ".htm"):
        ctype = "text/html; charset=utf-8"
    elif ext in (".txt", ".md"):
        ctype = "text/plain; charset=utf-8"
    else:
        ctype = "application/octet-stream"

    extra_headers = {"X-Content-Type-Options": "nosniff"}
    if ext in (".html", ".htm"):
        extra_headers["Content-Security-Policy"] = "sandbox"

    return ("_RAW_FILE_", file_path.read_bytes(), ctype, extra_headers)


@_get(r"^/trap-pack$")
def h_trap_pack(_conn: sqlite3.Connection, _m, _p):
    results_path = resolve_path("tests/trap-pack/results.json")
    if not results_path.exists():
        return _err("not_found", "Trap Pack not run yet", 404)
    try:
        data = json.loads(results_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _err("internal", f"Invalid Trap Pack results JSON: {exc}", 500)

    required = {"generated_at", "passed", "total", "cases"}
    if not isinstance(data, dict) or not required.issubset(data.keys()):
        return _err("internal", "Trap Pack results missing required keys", 500)
    return data


# ---------------------------------------------------------------------------
# POST / PUT handlers
# ---------------------------------------------------------------------------

@_post(r"^/kill-switch$")
def h_kill_switch(conn: sqlite3.Connection, _m, body):
    if not isinstance(body, dict):
        return _err("bad_request", "Body must be a JSON object", 400)

    if "on" in body:
        if not isinstance(body["on"], bool):
            return _err("bad_request", "'on' must be a boolean", 400)
        is_on = body["on"]
    elif "value" in body:
        val_raw = body["value"]
        if not isinstance(val_raw, str) or val_raw.lower() not in ("true", "false"):
            return _err("bad_request", "'value' must be 'true' or 'false'", 400)
        is_on = val_raw.lower() == "true"
    else:
        return _err("bad_request", "Missing 'on' (bool) or 'value' ('true'|'false')", 400)

    new_str = "true" if is_on else "false"
    old_row = _one(conn, "SELECT value FROM settings WHERE key='kill_switch'")
    old_str = old_row["value"] if old_row else "false"

    ts = now_iso()
    with conn:
        conn.execute(
            "UPDATE settings SET value=?, updated_at=? WHERE key='kill_switch'",
            (new_str, ts),
        )

    kill_path = resolve_path(os.environ.get("KILL_FILE", "data/KILL"))
    try:
        if is_on:
            kill_path.parent.mkdir(parents=True, exist_ok=True)
            kill_path.touch()
        else:
            if kill_path.exists():
                kill_path.unlink()
    except OSError as exc:
        with conn:
            conn.execute(
                "UPDATE settings SET value=?, updated_at=? WHERE key='kill_switch'",
                (old_str, now_iso()),
            )
        return _err("internal", f"Failed to update KILL_FILE: {exc}", 500)

    return {"kill_switch": is_on, "value": new_str}


@_post(r"^/runs/request$")
def h_run_request(conn: sqlite3.Connection, _m, _body):
    ds = _one(conn, "SELECT current_run_id FROM daemon_status WHERE id=1")
    if ds and ds.get("current_run_id") is not None:
        return _err("conflict", "A run is already in progress", 409)

    if _kill_switch_active(conn):
        return _err("conflict", "Kill switch is active", 409)

    ts = now_iso()
    with conn:
        conn.execute(
            "UPDATE settings SET value='true', updated_at=? WHERE key='run_requested'",
            (ts,),
        )
    return {"requested": True, "run_requested": "true"}, 202


@_post(r"^/review/(\d+)$")
def h_review_resolve(conn: sqlite3.Connection, m, body):
    item_id = int(m.group(1))
    if not isinstance(body, dict):
        return _err("bad_request", "Body must be a JSON object", 400)
    resolution = body.get("resolution")
    if resolution not in ("accepted", "rejected", "ignored"):
        return _err("bad_request", "resolution must be accepted|rejected|ignored", 400)

    existing = _one(conn, "SELECT * FROM review_queue WHERE id=?", (item_id,))
    if not existing:
        return _err("not_found", f"Review item {item_id} not found", 404)
    if existing.get("resolved_at") is not None:
        return _err("conflict", f"Review item {item_id} is already resolved", 409)

    ts = now_iso()
    with conn:
        conn.execute(
            "UPDATE review_queue SET resolved_at=?, resolution=? WHERE id=?",
            (ts, resolution, item_id),
        )
    return _one(conn, "SELECT * FROM review_queue WHERE id=?", (item_id,))


@_put(r"^/profiles/(\d+)$")
def h_profile_update(conn: sqlite3.Connection, m, body):
    prof_id = int(m.group(1))
    if not isinstance(body, dict):
        return _err("bad_request", "Body must be a JSON object", 400)

    existing = _one(conn, "SELECT * FROM profile WHERE id=?", (prof_id,))
    if not existing:
        return _err("not_found", f"Profile {prof_id} not found", 404)

    allowed = {
        "education_level",
        "education_field",
        "currently_enrolled",
        "graduation_year",
        "experience_years",
        "skills",
        "work_auth",
        "preferred_locations",
        "languages",
    }
    unknown = set(body.keys()) - allowed
    if unknown:
        return _err("bad_request", f"Unknown profile fields: {sorted(unknown)}", 400)

    updates: dict[str, Any] = {}

    if "education_level" in body:
        val = body["education_level"]
        if not isinstance(val, str) or val not in _VALID_EDU:
            return _err("bad_request", "education_level must be high_school|bachelor|master|phd", 400)
        updates["education_level"] = val

    if "education_field" in body:
        val = body["education_field"]
        if val is not None and (not isinstance(val, str) or len(val) > 100):
            return _err("bad_request", "education_field must be a string <= 100 chars or null", 400)
        updates["education_field"] = val

    if "currently_enrolled" in body:
        val = body["currently_enrolled"]
        if not isinstance(val, bool) and val not in (0, 1):
            return _err("bad_request", "currently_enrolled must be a boolean", 400)
        updates["currently_enrolled"] = 1 if val else 0

    if "graduation_year" in body:
        val = body["graduation_year"]
        if val is not None:
            if isinstance(val, bool) or not isinstance(val, int) or not (1990 <= val <= 2100):
                return _err("bad_request", "graduation_year must be an integer 1990..2100 or null", 400)
        updates["graduation_year"] = val

    if "experience_years" in body:
        val = body["experience_years"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 <= val <= 60):
            return _err("bad_request", "experience_years must be a number 0..60", 400)
        updates["experience_years"] = float(val)

    if "skills" in body:
        val = body["skills"]
        if not isinstance(val, list) or len(val) > 50 or any(not isinstance(s, str) or len(s) > 40 for s in val):
            return _err("bad_request", "skills must be a list of <= 50 strings (each <= 40 chars)", 400)
        dumped = json.dumps(val)
        if len(dumped) > 2000:
            return _err("bad_request", "skills JSON exceeds 2000 chars", 400)
        updates["skills_json"] = dumped

    if "work_auth" in body:
        val = body["work_auth"]
        if not isinstance(val, dict):
            return _err("bad_request", "work_auth must be a JSON object", 400)
        updates["work_auth_json"] = json.dumps(val)

    if "preferred_locations" in body:
        val = body["preferred_locations"]
        if not isinstance(val, list):
            return _err("bad_request", "preferred_locations must be a JSON array", 400)
        updates["preferred_locations"] = json.dumps(val)

    if "languages" in body:
        val = body["languages"]
        if not isinstance(val, list):
            return _err("bad_request", "languages must be a JSON array", 400)
        updates["languages_json"] = json.dumps(val)

    updates["updated_at"] = now_iso()
    set_clause = ", ".join(f"{k}=?" for k in updates)
    params = tuple(updates.values()) + (prof_id,)
    with conn:
        conn.execute(f"UPDATE profile SET {set_clause} WHERE id=?", params)

    updated = _parse_row_json(_one(conn, "SELECT * FROM profile WHERE id=?", (prof_id,)))
    intent = _parse_row_json(_one(conn, "SELECT * FROM search_intent WHERE profile_id=?", (prof_id,)))
    if updated is not None:
        updated["search_intent"] = intent
    return updated


@_put(r"^/profiles/(\d+)/search-intent$")
def h_search_intent_update(conn: sqlite3.Connection, m, body):
    prof_id = int(m.group(1))
    if not isinstance(body, dict):
        return _err("bad_request", "Body must be a JSON object", 400)

    existing = _one(conn, "SELECT * FROM search_intent WHERE profile_id=?", (prof_id,))
    if not existing:
        return _err("not_found", f"Search intent for profile {prof_id} not found", 404)

    allowed = {
        "role_keywords",
        "seniority",
        "locations",
        "remote_ok",
        "deadline_horizon_days",
        "raw_input",
        "confirmed",
    }
    unknown = set(body.keys()) - allowed
    if unknown:
        return _err("bad_request", f"Unknown search_intent fields: {sorted(unknown)}", 400)

    updates: dict[str, Any] = {}

    if "role_keywords" in body:
        val = body["role_keywords"]
        if not isinstance(val, list) or len(val) > 30 or any(not isinstance(s, str) or len(s) > 40 for s in val):
            return _err("bad_request", "role_keywords must be a list of <= 30 strings (each <= 40 chars)", 400)
        updates["role_keywords"] = json.dumps(val)

    if "seniority" in body:
        val = body["seniority"]
        if (
            not isinstance(val, list)
            or len(val) == 0
            or any(not isinstance(s, str) or s not in _VALID_INTENT_SENIORITY for s in val)
        ):
            return _err("bad_request", "seniority must be a non-empty list of intern|new_grad|entry|mid|senior", 400)
        updates["seniority_json"] = json.dumps(val)

    if "locations" in body:
        val = body["locations"]
        if not isinstance(val, list) or any(not isinstance(s, str) for s in val):
            return _err("bad_request", "locations must be a list of strings", 400)
        updates["locations_json"] = json.dumps(val)

    if "remote_ok" in body:
        val = body["remote_ok"]
        if not isinstance(val, bool) and val not in (0, 1):
            return _err("bad_request", "remote_ok must be a boolean", 400)
        updates["remote_ok"] = 1 if val else 0

    if "deadline_horizon_days" in body:
        val = body["deadline_horizon_days"]
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 365):
            return _err("bad_request", "deadline_horizon_days must be an integer 1..365", 400)
        updates["deadline_horizon_days"] = val

    if "raw_input" in body:
        val = body["raw_input"]
        if val is not None and (not isinstance(val, str) or len(val) > 1000):
            return _err("bad_request", "raw_input must be a string <= 1000 chars or null", 400)
        updates["raw_input"] = val

    if "confirmed" in body:
        val = body["confirmed"]
        if not isinstance(val, bool):
            return _err("bad_request", "confirmed must be a boolean", 400)
        if val:
            updates["confirmed_at"] = now_iso()

    if updates:
        set_clause = ", ".join(f"{k}=?" for k in updates)
        params = tuple(updates.values()) + (prof_id,)
        with conn:
            conn.execute(f"UPDATE search_intent SET {set_clause} WHERE profile_id=?", params)

    return _parse_row_json(_one(conn, "SELECT * FROM search_intent WHERE profile_id=?", (prof_id,)))


@_post(r"^/import$")
def h_import(_conn: sqlite3.Connection, _m, body):
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict) and isinstance(body.get("opportunities"), list):
        items = body["opportunities"]
    else:
        return _err("bad_request", "Body must be a JSON array or {'opportunities': [...]}", 400)

    if any(not isinstance(item, dict) for item in items):
        return _err("bad_request", "All imported items must be JSON objects", 400)

    if len(items) > 500:
        return _err("payload_too_large", "Import cannot exceed 500 items", 413)

    ts_slug = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    rel_path = f"data/imports/import_{ts_slug}.json"
    dest = resolve_path(rel_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "status": "stored_pending_ingest",
        "count": len(items),
        "file": rel_path,
    }, 202


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------

def _cors_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": os.environ.get("API_CORS_ORIGIN", "*"),
        "Access-Control-Allow-Methods": "GET, POST, PUT, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }


def _strip_api_prefix(path: str) -> str:
    """Accept /api/... and /... equally."""
    if path.startswith("/api"):
        path = path[4:]
    return path.rstrip("/") or "/"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send_cors(self) -> None:
        for k, v in _cors_headers().items():
            self.send_header(k, v)

    def _send_json(self, body: Any, code: int = 200) -> None:
        data = json.dumps(body, default=str).encode("utf-8")
        self.send_response(code)
        self._send_cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_raw(self, data: bytes, ctype: str, extra_headers: dict[str, str]) -> None:
        self.send_response(200)
        self._send_cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in extra_headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> Any:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(
                "unsupported_media_type",
                "Content-Type must be application/json",
                415,
            )
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise ApiError("bad_request", "Invalid Content-Length header", 400)
        if length < 0:
            raise ApiError("bad_request", "Invalid Content-Length header", 400)
        if length > _MAX_BODY_BYTES:
            raise ApiError("payload_too_large", "Request body exceeds 1 MB", 413)
        raw = self.rfile.read(length) if length else b""
        if len(raw) > _MAX_BODY_BYTES:
            raise ApiError("payload_too_large", "Request body exceeds 1 MB", 413)
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise ApiError("bad_request", "Invalid JSON body", 400)

    def do_OPTIONS(self):  # noqa: N802  – preflight
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = _strip_api_prefix(parsed.path)
        params = parse_qs(parsed.query)
        conn = _get_conn(query_only=True)
        try:
            for pat, handler in _GET_ROUTES:
                m = pat.match(path)
                if m:
                    result = handler(conn, m, params)
                    if result is None:
                        self._send_json({"error": "not_found", "detail": "Resource not found"}, 404)
                    elif isinstance(result, tuple) and len(result) == 4 and result[0] == "_RAW_FILE_":
                        self._send_raw(result[1], result[2], result[3])
                    elif isinstance(result, tuple):
                        self._send_json(result[0], result[1])
                    else:
                        self._send_json(result)
                    return
            self._send_json({"error": "not_found", "detail": f"Unknown route: {path}"}, 404)
        except ApiError as exc:
            self._send_json({"error": exc.code, "detail": exc.detail}, exc.status)
        except Exception as exc:
            log.exception("GET %s", self.path)
            self._send_json({"error": "internal", "detail": str(exc)}, 500)
        finally:
            conn.close()

    def _handle_write(self, routes: list[tuple]):
        path = _strip_api_prefix(urlparse(self.path).path)
        try:
            body = self._read_json_body()
        except ApiError as exc:
            self._send_json({"error": exc.code, "detail": exc.detail}, exc.status)
            return

        conn = _get_conn(query_only=False)
        try:
            for pat, handler in routes:
                m = pat.match(path)
                if m:
                    result = handler(conn, m, body)
                    if result is None:
                        self._send_json({"error": "not_found", "detail": "Resource not found"}, 404)
                    elif isinstance(result, tuple):
                        self._send_json(result[0], result[1])
                    else:
                        self._send_json(result)
                    return
            self._send_json({"error": "not_found", "detail": f"Unknown route: {path}"}, 404)
        except ApiError as exc:
            self._send_json({"error": exc.code, "detail": exc.detail}, exc.status)
        except Exception as exc:
            log.exception("%s %s", self.command, self.path)
            self._send_json({"error": "internal", "detail": str(exc)}, 500)
        finally:
            conn.close()

    def do_POST(self):  # noqa: N802
        self._handle_write(_POST_ROUTES)

    def do_PUT(self):  # noqa: N802
        self._handle_write(_PUT_ROUTES)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    load_env()
    parser = argparse.ArgumentParser(description="CampusOS API")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=None, help="Path to SQLite database (sets CAMPUSOS_DB)")
    args = parser.parse_args()

    if args.db:
        os.environ["CAMPUSOS_DB"] = args.db

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    resolved_db = resolve_path(os.environ.get("CAMPUSOS_DB") or "data/campusos.db")
    log.info("Using database: %s", resolved_db)

    conn = _get_conn()
    init_db(conn)
    conn.close()

    log.info(
        "API listening on http://%s:%d  (GET + POST + PUT, /api prefix optional)",
        args.host,
        args.port,
    )
    ThreadingHTTPServer((args.host, args.port), _Handler).serve_forever()


if __name__ == "__main__":
    main()
