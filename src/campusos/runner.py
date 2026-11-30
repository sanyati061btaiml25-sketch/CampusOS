"""
campusos/runner.py – run state machine.

Stages
------
plan     → load settings, check kill switch + kill file, pick due sources.
fetch    → gateway.fetch() per source; write snapshot row.
parse    → normalise payload into opportunity dicts.
upsert   → content-hash dedup; new / changed / unchanged.
match    → [stub – in progress].
done     → finalise run row, write coverage, clear heartbeat.

Write ownership
---------------
The runner is the ONLY writer of run data.  One connection per run.
"""

import datetime as dt
import hashlib
import html
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db import _REPO_ROOT, connect, init_db, now_iso, resolve_path
from .digest import render_digest
from .extractors import (
    AnthropicProvider,
    LLMProvider,
    OpenAICompatProvider,
    extract_listing,
)
from .gateway import Budget, FetchResult, Gateway, _kill_switch_active
from .ics import build_ics
from .matcher import check_eligibility, decide, rank_profile_matches, score as score_match
from .prefilter import candidates
from .sanitize import sanitize_html
from .verifier import verify as verify_opp

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _audit(conn: sqlite3.Connection, run_id: int, seq: int, **kwargs) -> None:
    """Append one row to events and mirror to traces/run_<id>.jsonl (never raises)."""
    ts = now_iso()
    try:
        with conn:
            conn.execute(
                """INSERT INTO events (run_id, seq, type, stage, tool,
                       input_summary, result_summary, decision, reason, error,
                       cost_usd, tokens, opportunity_id, ts)
                   VALUES (:run_id,:seq,:type,:stage,:tool,
                       :input_summary,:result_summary,:decision,:reason,:error,
                       :cost_usd,:tokens,:opportunity_id,:ts)""",
                {
                    "run_id": run_id, "seq": seq,
                    "type": kwargs.get("type", "tool_call"),
                    "stage": kwargs.get("stage"),
                    "tool": kwargs.get("tool"),
                    "input_summary": str(kwargs.get("input_summary", ""))[:500],
                    "result_summary": str(kwargs.get("result_summary", ""))[:500],
                    "decision": kwargs.get("decision"),
                    "reason": kwargs.get("reason"),
                    "error": str(kwargs.get("error", ""))[:500] if kwargs.get("error") else None,
                    "cost_usd": kwargs.get("cost_usd", 0.0),
                    "tokens": kwargs.get("tokens", 0),
                    "opportunity_id": kwargs.get("opportunity_id"),
                    "ts": ts,
                },
            )
    except Exception as exc:
        log.warning("audit write failed: %s", exc)

    # Mirror to traces/run_<id>.jsonl
    try:
        traces_dir = _REPO_ROOT / "traces"
        traces_dir.mkdir(parents=True, exist_ok=True)
        trace_file = traces_dir / f"run_{run_id}.jsonl"

        inp_summary = str(kwargs.get("input_summary", ""))[:200]
        # Remove any accidental API keys from input/result
        for env_k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY"):
            val = os.environ.get(env_k)
            if val and len(val) > 5:
                inp_summary = inp_summary.replace(val, "[REDACTED]")

        event_dict = {
            "run_id": run_id,
            "seq": seq,
            "ts": ts,
            "type": kwargs.get("type", "tool_call"),
            "stage": kwargs.get("stage"),
            "tool": kwargs.get("tool"),
            "input_summary": inp_summary,
            "result_summary": str(kwargs.get("result_summary", ""))[:500],
            "decision": kwargs.get("decision"),
            "reason": kwargs.get("reason"),
            "error": str(kwargs.get("error", ""))[:500] if kwargs.get("error") else None,
            "cost_usd": kwargs.get("cost_usd", 0.0),
            "tokens": kwargs.get("tokens", 0),
            "opportunity_id": kwargs.get("opportunity_id"),
        }
        with open(trace_file, "a", encoding="utf-8") as tf:
            tf.write(json.dumps(event_dict, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("trace mirror failed: %s", exc)


# ---------------------------------------------------------------------------
# Platform parsers
# ---------------------------------------------------------------------------

def _norm_text(s: str | None, maxlen: int = 300) -> str:
    return (s or "").strip()[:maxlen]


def _content_hash(d: dict) -> str:
    return hashlib.sha256(
        json.dumps(d, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _parse_greenhouse(jobs: list[dict], source_name: str) -> list[dict]:
    out = []
    for job in jobs:
        job_id = str(job.get("id", ""))
        title = _norm_text(job.get("title", ""), 300)
        company = _norm_text(
            job.get("company", {}).get("name", "")
            if isinstance(job.get("company"), dict)
            else source_name.replace("greenhouse_", "").title(),
            200,
        )
        apply_url = job.get("absolute_url") or job.get("apply_url") or ""
        if not apply_url.startswith(("http://", "https://")):
            continue
        location_raw = _norm_text(
            (job.get("location") or {}).get("name", "")
            if isinstance(job.get("location"), dict)
            else str(job.get("location", "")),
            1000,
        )
        content = {"title": title, "company": company,
                   "apply_url": apply_url, "location_raw": location_raw,
                   "external_id": job_id}
        out.append({
            "external_id": job_id,
            "canonical_key": f"{source_name}:{job_id}",
            "title": title, "company": company,
            "apply_url": apply_url, "location_raw": location_raw,
            "content_hash": _content_hash(content),
        })
    return out


def _parse_lever(postings: list[dict], source_name: str) -> list[dict]:
    out = []
    for p in postings:
        pid = str(p.get("id", ""))
        title = _norm_text(p.get("text", ""), 300)
        company = source_name.replace("lever_", "").title()
        apply_url = p.get("applyUrl") or p.get("hostedUrl") or ""
        if not apply_url.startswith(("http://", "https://")):
            continue
        loc_raw = _norm_text(
            (p.get("categories") or {}).get("location", "")
            if isinstance(p.get("categories"), dict)
            else "",
            1000,
        )
        content = {"title": title, "company": company,
                   "apply_url": apply_url, "location_raw": loc_raw, "external_id": pid}
        out.append({
            "external_id": pid, "canonical_key": f"{source_name}:{pid}",
            "title": title, "company": company,
            "apply_url": apply_url, "location_raw": loc_raw,
            "content_hash": _content_hash(content),
        })
    return out


def _parse_himalayas(jobs: list[dict] | dict, source_name: str) -> list[dict]:
    if isinstance(jobs, dict):
        jobs = jobs.get("jobs", [])
    out = []
    for job in jobs:
        # Real Himalayas payload uses: id/guid, title, applyUrl/applicationLink, companyName, location
        jid = str(job.get("id") or job.get("guid") or job.get("slug", ""))
        title = _norm_text(job.get("title", ""), 300)
        company = _norm_text(
            job.get("companyName")
            or (job.get("company") or {}).get("name", "")
            if isinstance(job.get("company"), dict)
            else str(job.get("company", "")),
            200,
        )
        apply_url = (job.get("applyUrl") or job.get("applicationLink")
                     or job.get("url") or "")
        if not apply_url.startswith(("http://", "https://")):
            continue
        loc_raw = _norm_text(str(job.get("location", "") or ""), 1000)
        content = {"title": title, "company": company,
                   "apply_url": apply_url, "location_raw": loc_raw, "external_id": jid}
        out.append({
            "external_id": jid, "canonical_key": f"{source_name}:{jid}",
            "title": title, "company": company,
            "apply_url": apply_url, "location_raw": loc_raw,
            "content_hash": _content_hash(content),
        })
    return out


_PARSERS = {
    "greenhouse": _parse_greenhouse,
    "lever":      _parse_lever,
    "himalayas":  _parse_himalayas,
}


def _extract_jobs_list(payload: Any, platform: str) -> list[dict]:
    if platform == "greenhouse":
        return payload.get("jobs", []) if isinstance(payload, dict) else (payload or [])
    if platform == "lever":
        return payload if isinstance(payload, list) else []
    if platform == "himalayas":
        return payload.get("jobs", []) if isinstance(payload, dict) else []
    return []


# ---------------------------------------------------------------------------
# Upsert
# ---------------------------------------------------------------------------

def _upsert_opportunity(
    conn: sqlite3.Connection,
    source_id: int,
    snapshot_id: int,
    opp: dict,
    run_id: int | None = None,
) -> tuple[str, int | None]:
    existing = conn.execute(
        "SELECT id, content_hash, removed_at, status FROM opportunities WHERE canonical_key=?",
        (opp["canonical_key"],),
    ).fetchone()
    ts = now_iso()
    status = opp.get("status", "pending")
    flags_json = json.dumps(opp.get("flags", []))

    if existing is None:
        cur = conn.execute(
            """INSERT INTO opportunities
                   (source_id, external_id, canonical_key, snapshot_id,
                    title, company, apply_url, location_raw, content_hash,
                    first_seen_at, last_seen_at, status, flags)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source_id, opp["external_id"], opp["canonical_key"], snapshot_id,
             opp["title"], opp["company"], opp["apply_url"],
             opp.get("location_raw", ""), opp["content_hash"], ts, ts,
             status, flags_json),
        )
        return "new", cur.lastrowid

    opp_id = existing["id"]
    reappeared = existing["removed_at"] is not None
    if reappeared:
        old_removed = existing["removed_at"]
        conn.execute(
            """UPDATE opportunities
               SET removed_at=NULL, status=?, last_seen_at=?
               WHERE id=?""",
            (status, ts, opp_id),
        )
        conn.execute(
            """INSERT INTO opportunity_changes
                   (opportunity_id, run_id, field, old_value, new_value, changed_at)
               VALUES (?, ?, 'removed_at', ?, NULL, ?)""",
            (opp_id, run_id, old_removed, ts),
        )

    if existing["content_hash"] == opp["content_hash"]:
        conn.execute("UPDATE opportunities SET last_seen_at=? WHERE id=?", (ts, opp_id))
        return "changed" if reappeared else "unchanged", opp_id

    # Changed — write opportunity_changes row
    conn.execute(
        """UPDATE opportunities
           SET snapshot_id=?, title=?, company=?, apply_url=?,
               location_raw=?, content_hash=?, last_seen_at=?, last_changed_at=?,
               status=?, flags=?
           WHERE id=?""",
        (snapshot_id, opp["title"], opp["company"], opp["apply_url"],
         opp.get("location_raw", ""), opp["content_hash"], ts, ts,
         status, flags_json, opp_id),
    )
    conn.execute(
        """INSERT INTO opportunity_changes
               (opportunity_id, run_id, field, old_value, new_value, changed_at)
           VALUES (?, ?, 'content_hash', ?, ?, ?)""",
        (opp_id, run_id, existing["content_hash"], opp["content_hash"], ts),
    )
    return "changed", opp_id


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

@dataclass
class RunResult:
    run_id: int
    state: str
    stop_reason: str | None = None
    sources_checked: int = 0
    sources_skipped: int = 0
    sources_failed:  int = 0
    listings_found:  int = 0
    listings_new:    int = 0
    listings_changed: int = 0
    listings_unchanged: int = 0
    errors: list[str] = field(default_factory=list)


def _queue_review_item(
    conn: sqlite3.Connection,
    opp_id: int,
    run_id: int,
    reason: str,
    detail: str,
) -> bool:
    """Idempotently queue a review item; do not re-queue resolved unless content_hash changed."""
    open_row = conn.execute(
        "SELECT id FROM review_queue WHERE opportunity_id=? AND reason=? AND resolved_at IS NULL",
        (opp_id, reason),
    ).fetchone()
    if open_row is not None:
        return False

    last_resolved = conn.execute(
        "SELECT MAX(resolved_at) AS res_at FROM review_queue WHERE opportunity_id=? AND reason=? AND resolved_at IS NOT NULL",
        (opp_id, reason),
    ).fetchone()
    if last_resolved and last_resolved["res_at"]:
        res_at = last_resolved["res_at"]
        changed_since = conn.execute(
            """SELECT 1 FROM opportunity_changes
               WHERE opportunity_id=? AND field='content_hash' AND changed_at > ?
               LIMIT 1""",
            (opp_id, res_at),
        ).fetchone()
        if not changed_since:
            opp_row = conn.execute(
                "SELECT last_changed_at FROM opportunities WHERE id=?", (opp_id,)
            ).fetchone()
            if not (opp_row and opp_row["last_changed_at"] and opp_row["last_changed_at"] > res_at):
                return False

    conn.execute(
        """INSERT OR IGNORE INTO review_queue (opportunity_id, run_id, reason, detail)
           VALUES (?, ?, ?, ?)""",
        (opp_id, run_id, reason, detail[:500]),
    )
    return True


def _insert_evidence_unique(
    conn: sqlite3.Connection,
    opp_id: int,
    ev: dict[str, Any],
) -> None:
    kind = ev.get("kind")
    snippet = (ev.get("snippet") or "")[:1000]
    source_url = ev.get("source_url")
    exists = conn.execute(
        "SELECT 1 FROM evidence WHERE opportunity_id=? AND kind=? AND COALESCE(snippet,'')=? LIMIT 1",
        (opp_id, kind, snippet),
    ).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO evidence (opportunity_id, kind, snippet, source_url) VALUES (?, ?, ?, ?)",
            (opp_id, kind, snippet, source_url),
        )


def _profile_version_hash(profile: dict[str, Any], intent: dict[str, Any]) -> str:
    payload = {
        "education_level": profile.get("education_level"),
        "education_field": profile.get("education_field"),
        "currently_enrolled": profile.get("currently_enrolled"),
        "graduation_year": profile.get("graduation_year"),
        "experience_years": profile.get("experience_years"),
        "skills_json": profile.get("skills_json"),
        "work_auth_json": profile.get("work_auth_json"),
        "preferred_locations": profile.get("preferred_locations"),
        "languages_json": profile.get("languages_json"),
        "role_keywords": intent.get("role_keywords"),
        "seniority_json": intent.get("seniority_json"),
        "locations_json": intent.get("locations_json"),
        "remote_ok": intent.get("remote_ok"),
        "deadline_horizon_days": intent.get("deadline_horizon_days"),
    }
    raw = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _sql_in_placeholders(ids: set[int]) -> tuple[str, list[int]]:
    ordered = sorted(ids)
    return ",".join("?" for _ in ordered), ordered


def _run_verify_stage(
    conn: sqlite3.Connection,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    *,
    today: dt.date,
    candidate_ids: set[int] | None = None,
) -> int:
    with conn:
        conn.execute("UPDATE runs SET stage='verify' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="verify")

    if candidate_ids is not None and len(candidate_ids) == 0:
        opp_rows = []
    elif candidate_ids is not None:
        ph, params = _sql_in_placeholders(candidate_ids)
        opp_rows = conn.execute(
            f"""SELECT o.*, s.platform AS source_platform,
                       lt.text AS sanitized_text, lt.findings_json AS findings_json
                FROM opportunities o
                JOIN sources s ON s.id = o.source_id
                LEFT JOIN listing_text lt ON lt.opportunity_id = o.id
                WHERE o.id IN ({ph})""",
            params,
        ).fetchall()
    else:
        opp_rows = conn.execute(
            """SELECT o.*, s.platform AS source_platform,
                      lt.text AS sanitized_text, lt.findings_json AS findings_json
               FROM opportunities o
               JOIN sources s ON s.id = o.source_id
               LEFT JOIN listing_text lt ON lt.opportunity_id = o.id"""
        ).fetchall()

    verified_c = review_c = expired_c = 0
    for row in opp_rows:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="verify")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="verify", reason=budget.stop_reason)
            break

        opp = dict(row)
        ev_rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM evidence WHERE opportunity_id=?", (opp["id"],)).fetchall()
        ]
        vr = verify_opp(opp, today=today, evidence_rows=ev_rows)

        with conn:
            if "conflict_deadline" in vr.flags:
                conn.execute(
                    "UPDATE opportunities SET status=?, confidence=?, flags=?, deadline=NULL WHERE id=?",
                    (vr.status, vr.confidence, json.dumps(vr.flags), opp["id"]),
                )
            else:
                conn.execute(
                    "UPDATE opportunities SET status=?, confidence=?, flags=? WHERE id=?",
                    (vr.status, vr.confidence, json.dumps(vr.flags), opp["id"]),
                )
            for ev in vr.evidence:
                _insert_evidence_unique(conn, opp["id"], ev)
            for r_code, r_detail in vr.review_reasons:
                _queue_review_item(conn, opp["id"], run_id, r_code, r_detail)

        if "hidden_content" in vr.flags:
            _audit(
                conn, run_id, seq := seq + 1, type="decision", stage="verify",
                opportunity_id=opp["id"], decision="flagged", reason="hidden_content",
            )

        if vr.status == "verified":
            verified_c += 1
        elif vr.status == "expired":
            expired_c += 1
        else:
            review_c += 1

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="verify",
        result_summary=f"verified={verified_c} needs_review={review_c} expired={expired_c}",
    )
    return seq


def _run_match_stage(
    conn: sqlite3.Connection,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    *,
    today: dt.date,
    candidate_ids: set[int] | None = None,
) -> int:
    with conn:
        conn.execute("UPDATE runs SET stage='match' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="match")

    profiles = [dict(r) for r in conn.execute("SELECT * FROM profile ORDER BY id").fetchall()]
    intents_by_pid = {
        r["profile_id"]: dict(r)
        for r in conn.execute("SELECT * FROM search_intent").fetchall()
    }
    if candidate_ids is not None and len(candidate_ids) == 0:
        opps = []
    elif candidate_ids is not None:
        ph, params = _sql_in_placeholders(candidate_ids)
        opps = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM opportunities WHERE removed_at IS NULL AND id IN ({ph})",
                params,
            ).fetchall()
        ]
    else:
        opps = [dict(r) for r in conn.execute("SELECT * FROM opportunities WHERE removed_at IS NULL").fetchall()]

    evaluated_c = unchanged_c = 0
    ts = now_iso()

    for opp in opps:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="match")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="match", reason=budget.stop_reason)
            break

        for prof in profiles:
            pid = prof["id"]
            intent = intents_by_pid.get(pid) or {}
            prof_ver = _profile_version_hash(prof, intent)

            existing = conn.execute(
                "SELECT id, evaluated_hash, evaluated_profile_version FROM matches WHERE opportunity_id=? AND profile_id=?",
                (opp["id"], pid),
            ).fetchone()
            if (
                existing
                and existing["evaluated_hash"] == opp["content_hash"]
                and existing["evaluated_profile_version"] == prof_ver
            ):
                unchanged_c += 1
                continue

            elig = check_eligibility(opp, prof, intent, today=today)
            sc = score_match(opp, prof, intent, today=today) if elig.result == "pass" else None

            with conn:
                conn.execute(
                    """INSERT INTO matches
                           (opportunity_id, profile_id, last_run_id,
                            evaluated_hash, evaluated_profile_version,
                            eligibility, eligibility_reasons,
                            score, score_breakdown, score_reasons, last_evaluated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(opportunity_id, profile_id) DO UPDATE SET
                           last_run_id=excluded.last_run_id,
                           evaluated_hash=excluded.evaluated_hash,
                           evaluated_profile_version=excluded.evaluated_profile_version,
                           eligibility=excluded.eligibility,
                           eligibility_reasons=excluded.eligibility_reasons,
                           score=excluded.score,
                           score_breakdown=excluded.score_breakdown,
                           score_reasons=excluded.score_reasons,
                           last_evaluated_at=excluded.last_evaluated_at""",
                    (
                        opp["id"], pid, run_id,
                        opp["content_hash"], prof_ver,
                        elig.result, json.dumps(elig.reasons),
                        sc.value if sc else None,
                        json.dumps(sc.breakdown if sc else {}),
                        json.dumps(sc.reasons if sc else []),
                        ts,
                    ),
                )
                for r_code, r_detail in elig.review_reasons:
                    _queue_review_item(conn, opp["id"], run_id, r_code, r_detail)
            evaluated_c += 1

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="match",
        result_summary=f"evaluated={evaluated_c} unchanged={unchanged_c}",
    )
    return seq


def _run_rank_stage(
    conn: sqlite3.Connection,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    *,
    candidate_ids: set[int] | None = None,
) -> int:
    with conn:
        conn.execute("UPDATE runs SET stage='rank' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="rank")

    profiles = [r["id"] for r in conn.execute("SELECT id FROM profile ORDER BY id").fetchall()]
    ranked_total = 0

    for pid in profiles:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="rank")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            break

        if candidate_ids is not None and len(candidate_ids) == 0:
            rows = []
        elif candidate_ids is not None:
            ph, params = _sql_in_placeholders(candidate_ids)
            rows = [
                dict(r)
                for r in conn.execute(
                    f"""SELECT m.opportunity_id, m.eligibility, m.score,
                               o.deadline, o.first_seen_at, o.group_key
                        FROM matches m
                        JOIN opportunities o ON o.id = m.opportunity_id
                        WHERE m.profile_id = ? AND o.removed_at IS NULL
                          AND o.status != 'expired' AND o.id IN ({ph})""",
                    [pid, *params],
                ).fetchall()
            ]
        else:
            rows = [
                dict(r)
                for r in conn.execute(
                    """SELECT m.opportunity_id, m.eligibility, m.score,
                              o.deadline, o.first_seen_at, o.group_key
                       FROM matches m
                       JOIN opportunities o ON o.id = m.opportunity_id
                       WHERE m.profile_id = ? AND o.removed_at IS NULL AND o.status != 'expired'""",
                    (pid,),
                ).fetchall()
            ]
        positions = rank_profile_matches(rows)
        with conn:
            conn.execute("UPDATE matches SET ranked_position=NULL WHERE profile_id=?", (pid,))
            for oid, pos in positions.items():
                conn.execute(
                    "UPDATE matches SET ranked_position=? WHERE opportunity_id=? AND profile_id=?",
                    (pos, oid, pid),
                )
        ranked_total += len(positions)

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="rank",
        result_summary=f"ranked={ranked_total}",
    )
    return seq


def _run_decide_stage(
    conn: sqlite3.Connection,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    *,
    candidate_ids: set[int] | None = None,
) -> int:
    with conn:
        conn.execute("UPDATE runs SET stage='decide' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="decide")

    notify_threshold = float(_setting(conn, "notify_threshold", "0.55"))
    max_notify = int(_setting(conn, "max_notify_per_run", "10"))
    profiles = [dict(r) for r in conn.execute("SELECT * FROM profile ORDER BY id").fetchall()]
    counts = {"notify": 0, "queue": 0, "skip": 0, "backed_off": 0}

    for prof in profiles:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="decide")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            break

        pid = prof["id"]
        if candidate_ids is not None and len(candidate_ids) == 0:
            rows = []
        elif candidate_ids is not None:
            ph, params = _sql_in_placeholders(candidate_ids)
            rows = [
                dict(r)
                for r in conn.execute(
                    f"""SELECT m.*, o.status AS opp_status, o.group_key AS opp_group_key,
                               o.content_hash AS opp_content_hash
                        FROM matches m
                        JOIN opportunities o ON o.id = m.opportunity_id
                        WHERE m.profile_id = ? AND o.removed_at IS NULL
                          AND o.status != 'expired' AND o.id IN ({ph})
                        ORDER BY (m.ranked_position IS NULL) ASC, m.ranked_position ASC, m.id ASC""",
                    [pid, *params],
                ).fetchall()
            ]
        else:
            rows = [
                dict(r)
                for r in conn.execute(
                    """SELECT m.*, o.status AS opp_status, o.group_key AS opp_group_key,
                              o.content_hash AS opp_content_hash
                       FROM matches m
                       JOIN opportunities o ON o.id = m.opportunity_id
                       WHERE m.profile_id = ? AND o.removed_at IS NULL AND o.status != 'expired'
                       ORDER BY (m.ranked_position IS NULL) ASC, m.ranked_position ASC, m.id ASC""",
                    (pid,),
                ).fetchall()
            ]
        notified_so_far = 0
        for m in rows:
            opp = {
                "id": m["opportunity_id"],
                "status": m["opp_status"],
                "group_key": m["opp_group_key"],
                "content_hash": m["opp_content_hash"],
            }
            changed_fields: list[str] = []
            if m.get("first_notified_at"):
                chg_rows = conn.execute(
                    "SELECT field FROM opportunity_changes WHERE opportunity_id=? AND changed_at > ?",
                    (m["opportunity_id"], m["first_notified_at"]),
                ).fetchall()
                changed_fields = [c["field"] for c in chg_rows]

            dec, reason = decide(
                m, opp, prof,
                notify_threshold=notify_threshold,
                max_notify_per_run=max_notify,
                notified_so_far=notified_so_far,
                changed_fields=changed_fields,
            )
            if dec == "notify":
                notified_so_far += 1
            counts[dec] = counts.get(dec, 0) + 1

            with conn:
                conn.execute(
                    "UPDATE matches SET decision=?, decision_reason=?, last_run_id=? WHERE id=?",
                    (dec, reason, run_id, m["id"]),
                )
            _audit(
                conn, run_id, seq := seq + 1, type="decision", stage="decide",
                opportunity_id=m["opportunity_id"], decision=dec, reason=reason,
            )

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="decide",
        result_summary=(
            f"notify={counts['notify']} queue={counts['queue']} "
            f"skip={counts['skip']} backed_off={counts['backed_off']}"
        ),
    )
    return seq


def _rel_inbox_path(file_path: Path) -> str:
    try:
        return file_path.resolve().relative_to(_REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return str(file_path)


def _run_act_stage(
    conn: sqlite3.Connection,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    cov_summary: dict[str, Any],
) -> int:
    with conn:
        conn.execute("UPDATE runs SET stage='act' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="act")

    inbox_cfg = os.environ.get("SANDBOX_INBOX") or _setting(conn, "sandbox_inbox") or "outbox"
    inbox = resolve_path(inbox_cfg)
    inbox.mkdir(parents=True, exist_ok=True)

    run_row = dict(conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())
    profiles = [dict(r) for r in conn.execute("SELECT * FROM profile ORDER BY id").fetchall()]
    ts = now_iso()
    sent_now = dt.datetime.now(dt.timezone.utc)
    actions_sent = actions_failed = 0

    for prof in profiles:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="act")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            break

        pid = prof["id"]
        notify_rows = [
            dict(r)
            for r in conn.execute(
                """SELECT m.id AS match_id, m.score, m.score_reasons, m.first_notified_at,
                          o.id AS opp_id, o.canonical_key, o.title, o.company,
                          o.location_raw, o.seniority, o.deadline, o.deadline_kind,
                          o.deadline_evidence, o.apply_url, o.flags, o.last_changed_at
                   FROM matches m
                   JOIN opportunities o ON o.id = m.opportunity_id
                   WHERE m.profile_id = ? AND m.decision = 'notify'
                   ORDER BY (m.ranked_position IS NULL) ASC, m.ranked_position ASC""",
                (pid,),
            ).fetchall()
        ]
        if not notify_rows:
            continue

        review_cnt = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE profile_id=? AND decision='queue'", (pid,)
        ).fetchone()[0]

        digest_items = []
        for nr in notify_rows:
            try:
                reasons = json.loads(nr["score_reasons"] or "[]")
            except Exception:
                reasons = []
            try:
                flags = json.loads(nr["flags"] or "[]")
            except Exception:
                flags = []
            digest_items.append({
                "title": nr["title"],
                "company": nr["company"],
                "location_raw": nr["location_raw"],
                "seniority": nr["seniority"],
                "score": nr["score"],
                "reasons": reasons,
                "deadline": nr["deadline"],
                "deadline_evidence": nr["deadline_evidence"],
                "apply_url": nr["apply_url"],
                "flags": flags,
                "is_new": nr["first_notified_at"] is None,
                "is_changed": nr["first_notified_at"] is not None,
            })

        html_file = inbox / f"digest_{run_id}_{pid}.html"
        txt_file = inbox / f"digest_{run_id}_{pid}.txt"
        rel_html = _rel_inbox_path(html_file)
        try:
            digest = render_digest(
                digest_items,
                profile_label=prof["label"],
                run=run_row,
                review_count=review_cnt,
                coverage=cov_summary,
            )
            html_file.write_text(digest.html, encoding="utf-8")
            txt_file.write_text(digest.text, encoding="utf-8")
            with conn:
                conn.execute(
                    """INSERT OR IGNORE INTO actions
                           (run_id, type, target, payload_ref, status, profile_id, sent_at)
                       VALUES (?, 'digest', ?, ?, 'sent', ?, ?)""",
                    (run_id, rel_html, rel_html, pid, ts),
                )
                for nr in notify_rows:
                    conn.execute(
                        "UPDATE matches SET first_notified_at=? WHERE id=?",
                        (ts, nr["match_id"]),
                    )
            actions_sent += 1
        except Exception as exc:
            actions_failed += 1
            with conn:
                conn.execute(
                    """INSERT OR IGNORE INTO actions
                           (run_id, type, target, payload_ref, status, error, profile_id)
                       VALUES (?, 'digest', ?, ?, 'failed', ?, ?)""",
                    (run_id, rel_html, rel_html, str(exc)[:500], pid),
                )
            _audit(conn, run_id, seq := seq + 1, type="error", stage="act", error=str(exc))

        # Write .ics for notify items with a fixed future deadline
        for nr in notify_rows:
            if not nr["deadline"] or nr["deadline_kind"] != "fixed":
                _audit(
                    conn, run_id, seq := seq + 1, type="action", stage="act",
                    tool="write_ics", opportunity_id=nr["opp_id"],
                    decision="skip", reason="no fixed deadline",
                )
                continue
            try:
                dl_date = dt.date.fromisoformat(str(nr["deadline"])[:10])
                if dl_date < sent_now.date():
                    _audit(
                        conn, run_id, seq := seq + 1, type="action", stage="act",
                        tool="write_ics", opportunity_id=nr["opp_id"],
                        decision="skip", reason="deadline in past",
                    )
                    continue
                ics_text = build_ics(
                    uid_key=f"{nr['canonical_key']}-{pid}",
                    title=nr["title"],
                    company=nr["company"],
                    deadline=dl_date,
                    apply_url=nr["apply_url"],
                    evidence=nr["deadline_evidence"],
                    profile_label=prof["label"],
                    now=sent_now,
                )
                ics_file = inbox / f"ics_{run_id}_{pid}_{nr['opp_id']}.ics"
                ics_file.write_text(ics_text, encoding="utf-8", newline="")
                rel_ics = _rel_inbox_path(ics_file)
                with conn:
                    existing_ics = conn.execute(
                        "SELECT id FROM actions WHERE opportunity_id=? AND profile_id=? AND type='ics'",
                        (nr["opp_id"], pid),
                    ).fetchone()
                    if existing_ics:
                        conn.execute(
                            """UPDATE actions
                               SET run_id=?, target=?, payload_ref=?, status='sent', error=NULL, sent_at=?
                               WHERE id=?""",
                            (run_id, rel_ics, rel_ics, ts, existing_ics["id"]),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO actions
                                   (run_id, type, target, payload_ref, status, opportunity_id, profile_id, sent_at)
                               VALUES (?, 'ics', ?, ?, 'sent', ?, ?, ?)""",
                            (run_id, rel_ics, rel_ics, nr["opp_id"], pid, ts),
                        )
                actions_sent += 1
            except Exception as exc:
                actions_failed += 1
                ics_rel = f"outbox/ics_{run_id}_{pid}_{nr['opp_id']}.ics"
                with conn:
                    existing_ics = conn.execute(
                        "SELECT id FROM actions WHERE opportunity_id=? AND profile_id=? AND type='ics'",
                        (nr["opp_id"], pid),
                    ).fetchone()
                    if existing_ics:
                        conn.execute(
                            "UPDATE actions SET run_id=?, status='failed', error=? WHERE id=?",
                            (run_id, str(exc)[:500], existing_ics["id"]),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO actions
                                   (run_id, type, target, payload_ref, status, error, opportunity_id, profile_id)
                               VALUES (?, 'ics', ?, ?, 'failed', ?, ?, ?)""",
                            (run_id, ics_rel, ics_rel, str(exc)[:500], nr["opp_id"], pid),
                        )
                _audit(conn, run_id, seq := seq + 1, type="error", stage="act",
                       opportunity_id=nr["opp_id"], error=str(exc))

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="act",
        result_summary=f"sent={actions_sent} failed={actions_failed}",
    )
    return seq


def _run_link_check_stage(
    conn: sqlite3.Connection,
    gw: Gateway,
    run_id: int,
    seq: int,
    result: RunResult,
    budget: Budget,
    *,
    candidate_ids: set[int] | None = None,
) -> int:
    """After decide and before act, verify apply_url on 'notify' matches."""
    if gw._mode == "mock":
        return seq

    with conn:
        conn.execute("UPDATE runs SET stage='link_check' WHERE id=?", (run_id,))
    _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="link_check")

    where_cand = ""
    params: tuple[Any, ...] = ()
    if candidate_ids is not None:
        if not candidate_ids:
            _audit(conn, run_id, seq := seq + 1, type="stage_end", stage="link_check", result_summary="checked=0")
            return seq
        ph, p = _sql_in_placeholders(candidate_ids)
        where_cand = f"AND o.id IN ({ph})"
        params = tuple(p)

    rows = conn.execute(
        f"""SELECT DISTINCT o.id AS opp_id, o.apply_url
            FROM matches m
            JOIN opportunities o ON o.id = m.opportunity_id
            WHERE m.decision = 'notify' {where_cand}""",
        params,
    ).fetchall()

    checked = broken = 0
    for row in rows:
        if _kill_switch_active(conn):
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="link_check")
            break
        if budget.stop_reason:
            result.stop_reason = budget.stop_reason
            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="link_check", reason=budget.stop_reason)
            break

        opp_id = int(row["opp_id"])
        apply_url = str(row["apply_url"])
        res = gw.check_link(apply_url, timeout=10)
        if res.status == "kill_switch":
            result.stop_reason = "kill_switch"
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="link_check", opportunity_id=opp_id)
            break
        if res.status == "budget_exceeded":
            result.stop_reason = res.error_detail or "budget_requests"
            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="link_check", reason=result.stop_reason)
            break

        checked += 1
        if res.status == "ok":
            with conn:
                conn.execute(
                    "INSERT INTO evidence (opportunity_id, kind, snippet, source_url) VALUES (?, 'link_check', ?, ?)",
                    (opp_id, f"HTTP {res.http_status or 200} OK", apply_url),
                )
        else:
            broken += 1
            detail = (res.error_detail or f"HTTP {res.http_status}")[:500]
            with conn:
                conn.execute(
                    "UPDATE matches SET decision='queue', decision_reason=? WHERE opportunity_id=? AND decision='notify'",
                    (f"link_broken: {detail}", opp_id),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO review_queue (opportunity_id, run_id, reason, detail) VALUES (?, ?, 'link_broken', ?)",
                    (opp_id, run_id, detail),
                )
                conn.execute(
                    "INSERT INTO evidence (opportunity_id, kind, snippet, source_url) VALUES (?, 'link_check', ?, ?)",
                    (opp_id, f"Broken link: {detail}"[:1000], apply_url),
                )
            _audit(
                conn, run_id, seq := seq + 1, type="decision", stage="link_check",
                opportunity_id=opp_id, decision="queue", reason="link_broken", result_summary=detail,
            )

    _audit(
        conn, run_id, seq := seq + 1, type="stage_end", stage="link_check",
        result_summary=f"checked={checked} broken={broken}",
    )
    return seq


def _compute_coverage_stats(conn: sqlite3.Connection) -> tuple[int, dict[str, int]]:
    rows = conn.execute(
        "SELECT canonical_key, group_key, countries_json, remote_ok FROM opportunities WHERE removed_at IS NULL AND status != 'expired'"
    ).fetchall()
    groups: set[str] = set()
    by_region: dict[str, int] = {}
    for r in rows:
        groups.add(r["group_key"] or r["canonical_key"])
        try:
            countries = json.loads(r["countries_json"] or "[]")
        except Exception:
            countries = []
        if countries:
            for c in countries:
                key = str(c).upper()
                by_region[key] = by_region.get(key, 0) + 1
        elif r["remote_ok"]:
            by_region["REMOTE"] = by_region.get("REMOTE", 0) + 1
        else:
            by_region["OTHER"] = by_region.get("OTHER", 0) + 1
    return len(groups), by_region


def _write_coverage_profiles(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    candidate_ids: set[int] | None = None,
) -> None:
    profiles = conn.execute("SELECT id FROM profile").fetchall()
    intents = {
        r["profile_id"]: r["seniority_json"]
        for r in conn.execute("SELECT profile_id, seniority_json FROM search_intent").fetchall()
    }
    if candidate_ids is not None and len(candidate_ids) == 0:
        opps = []
    elif candidate_ids is not None:
        ph, params = _sql_in_placeholders(candidate_ids)
        opps = conn.execute(
            f"SELECT seniority FROM opportunities WHERE removed_at IS NULL AND status != 'expired' AND id IN ({ph})",
            params,
        ).fetchall()
    else:
        opps = conn.execute(
            "SELECT seniority FROM opportunities WHERE removed_at IS NULL AND status != 'expired'"
        ).fetchall()
    for p in profiles:
        pid = p["id"]
        try:
            want_sens = {s.lower() for s in json.loads(intents.get(pid) or "[]")}
        except Exception:
            want_sens = set()
        after_sen = sum(
            1 for o in opps
            if not want_sens or (o["seniority"] or "unknown").lower() in want_sens
        )
        after_elig = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE profile_id=? AND eligibility='pass'", (pid,)
        ).fetchone()[0]
        notify_cnt = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE profile_id=? AND decision='notify'", (pid,)
        ).fetchone()[0]
        review_cnt = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE profile_id=? AND decision='queue'", (pid,)
        ).fetchone()[0]
        conn.execute(
            """INSERT OR REPLACE INTO coverage_profile
                   (run_id, profile_id, after_seniority, after_eligibility, notify_count, review_count)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (run_id, pid, after_sen, after_elig, notify_cnt, review_cnt),
        )


def _mark_stale_runs_failed(conn: sqlite3.Connection) -> None:
    """Mark any leftover 'running' rows from a previous crash as 'failed'."""
    ts = now_iso()
    with conn:
        conn.execute(
            """UPDATE runs
               SET state='failed', ended_at=?, stop_reason='crash',
                   stage='done'
               WHERE state='running'""",
            (ts,),
        )


def execute_run(
    db_path: str | Path | None = None,
    trigger: str = "scheduler",
    mode: str = "live",
    replay_run: int | None = None,
    replay_run_id: int | None = None,
    provider: LLMProvider | None = None,
    sources: list[str] | None = None,
) -> RunResult:
    """
    Execute the full pipeline and return a RunResult.

    Always creates a run row (even when kill_switch is already set).
    Wraps the body in try/except/finally — an unhandled crash sets state='failed'.
    """
    effective_replay_run = replay_run if replay_run is not None else replay_run_id

    if db_path is None:
        if mode == "mock" and "CAMPUSOS_DB" not in os.environ:
            db_path = "data/mock.db"

    conn = connect(db_path)
    init_db(conn)

    # Read settings
    kill_before = _kill_switch_active(conn)
    budget = Budget(
        max_requests=int(_setting(conn, "max_requests_per_run", "200")),
        max_detail_fetches=int(_setting(conn, "max_detail_fetches_per_run", "60")),
        max_seconds=float(_setting(conn, "max_seconds_per_run", "300")),
        max_tokens=int(_setting(conn, "max_tokens_per_run", "50000")),
        max_usd=float(_setting(conn, "max_usd_per_run", "0.50")),
    )
    force_all = _setting(conn, "force_all_sources_due", "false").lower() == "true"

    # Always create the run row
    with conn:
        cur = conn.execute(
            "INSERT INTO runs (trigger, state, stage, mode, budget_json) VALUES (?,?,?,?,?)",
            (trigger, "running", "plan", mode,
             json.dumps({
                 "max_requests": budget.max_requests,
                 "max_detail_fetches": budget.max_detail_fetches,
                 "max_seconds": budget.max_seconds,
                 "max_tokens": budget.max_tokens,
                 "max_usd": budget.max_usd,
             })),
        )
        run_id = cur.lastrowid
        conn.execute(
            "UPDATE daemon_status SET current_run_id=? WHERE id=1",
            (run_id,),
        )

    result = RunResult(run_id=run_id, state="running")
    seq = 0
    candidate_list: list[Any] = []
    candidate_opp_ids: set[int] = set()
    extracted_count: int = 0

    try:
        # Killed before we started
        if kill_before:
            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="plan",
                   result_summary="kill_switch set before run start")
            result.stop_reason = "kill_switch"
            result.state = "stopped"
            return result

        _audit(conn, run_id, seq := seq + 1, type="run_start", stage="plan",
               input_summary=f"trigger={trigger} mode={mode}")

        # Pick due sources — fixed query: half_open breakers whose until has passed are included
        if force_all:
            due_sources = conn.execute(
                """SELECT * FROM sources
                   WHERE enabled=1
                     AND (breaker_state != 'open'
                          OR (breaker_until IS NOT NULL
                              AND breaker_until <= strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
            ).fetchall()
        else:
            due_sources = conn.execute(
                """SELECT * FROM sources
                   WHERE enabled=1
                     AND (breaker_state != 'open'
                          OR (breaker_until IS NOT NULL
                              AND breaker_until <= strftime('%Y-%m-%dT%H:%M:%fZ','now')))
                     AND (last_ok_at IS NULL
                          OR (strftime('%s','now') - strftime('%s', last_ok_at)) >= interval_s)"""
            ).fetchall()

        if sources:
            allowed_names = {s.strip() for s in sources if s and s.strip()}
            due_sources = [s for s in due_sources if s["name"] in allowed_names]

        selected_names = [s["name"] for s in due_sources]
        log.info("[run %d] plan: %d sources due; selected=%s", run_id, len(due_sources), selected_names)
        _audit(conn, run_id, seq := seq + 1, type="stage_end", stage="plan",
               result_summary=f"{len(due_sources)} sources due: {','.join(selected_names)}")

        with conn:
            conn.execute("UPDATE runs SET stage='fetch' WHERE id=?", (run_id,))

        # Build gateway with shared budget
        gw = Gateway(conn, mode=mode, budget=budget, run_id=run_id, replay_run=effective_replay_run)

        for source in due_sources:
            sname = source["name"]
            platform = source["platform"]

            # Update daemon heartbeat before fetching each source
            try:
                with conn:
                    conn.execute(
                        "UPDATE daemon_status SET heartbeat_at=? WHERE id=1",
                        (now_iso(),),
                    )
            except Exception as exc:
                log.warning("heartbeat update failed: %s", exc)

            # Pre-source kill/budget check
            if _kill_switch_active(conn):
                result.stop_reason = "kill_switch"
                _audit(conn, run_id, seq := seq + 1, type="kill_switch",
                       stage="fetch", result_summary=f"stopped before {sname}")
                break
            if budget.stop_reason:
                result.stop_reason = budget.stop_reason
                _audit(conn, run_id, seq := seq + 1, type="budget_exceeded",
                       stage="fetch", reason=budget.stop_reason)
                break

            log.info("[run %d] fetch %s", run_id, sname)
            _audit(conn, run_id, seq := seq + 1, stage="fetch", tool="http_fetch",
                   input_summary=f"{sname} {source['base_url']}")

            fetch_result: FetchResult = gw.fetch(dict(source))
            result.sources_checked += 1

            if fetch_result.status in ("kill_switch", "budget_exceeded"):
                if fetch_result.status == "kill_switch":
                    result.stop_reason = "kill_switch"
                else:
                    result.stop_reason = fetch_result.error_detail or "budget_requests"
                _audit(conn, run_id, seq := seq + 1, type=fetch_result.status,
                       stage="fetch", reason=result.stop_reason)
                break

            # Write snapshot (including raw_ref)
            with conn:
                snap_cur = conn.execute(
                    """INSERT INTO snapshots
                           (source_id, run_id, content_hash, status, http_status,
                            duration_ms, item_count, raw_ref, error_detail)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (source["id"], run_id, fetch_result.content_hash,
                     fetch_result.status, fetch_result.http_status,
                     fetch_result.duration_ms, fetch_result.item_count,
                     fetch_result.raw_ref, fetch_result.error_detail),
                )
                snap_id = snap_cur.lastrowid

            if fetch_result.status not in ("ok",):
                if fetch_result.status == "circuit_open":
                    result.sources_skipped += 1
                else:
                    result.sources_failed += 1
                    result.errors.append(
                        f"{sname}: {fetch_result.status} – {fetch_result.error_detail}")
                _audit(conn, run_id, seq := seq + 1, stage="fetch", tool="http_fetch",
                       result_summary=f"{sname} {fetch_result.status}",
                       error=fetch_result.error_detail)
                continue

            _audit(conn, run_id, seq := seq + 1, stage="fetch", tool="http_fetch",
                   result_summary=(
                       f"{sname} ok items={fetch_result.item_count} "
                       f"hash={fetch_result.content_hash[:8] if fetch_result.content_hash else '?'}"
                   ))

            # --- PARSE ---
            raw_list = _extract_jobs_list(fetch_result.data, platform)
            parser = _PARSERS.get(platform)
            if parser is None:
                log.warning("[run %d] no parser for platform '%s'", run_id, platform)
                continue
            parsed = parser(raw_list, sname)
            result.listings_found += len(parsed)
            _audit(conn, run_id, seq := seq + 1, stage="parse",
                   result_summary=f"{sname} parsed {len(parsed)}")

            # --- DOMAIN CHECK (A7) ---
            allowlist = json.loads(source["domain_allowlist"] or "[]")
            for opp in parsed:
                flags = []
                status = "pending"
                if not Gateway.check_apply_domain(opp["apply_url"], allowlist):
                    flags.append("domain_mismatch")
                    status = "needs_review"
                opp["flags"] = flags
                opp["status"] = status

            # --- UPSERT (one transaction per source) ---
            new_c = changed_c = unchanged_c = 0
            with conn:
                for opp in parsed:
                    outcome, _ = _upsert_opportunity(conn, source["id"], snap_id, opp, run_id=run_id)
                    if outcome == "new":
                        new_c += 1
                    elif outcome == "changed":
                        changed_c += 1
                    else:
                        unchanged_c += 1

                # Expired / removed listings detection (A7)
                if len(parsed) > 0:
                    ts = now_iso()
                    seen_keys = {opp["canonical_key"] for opp in parsed}
                    active_opps = conn.execute(
                        "SELECT id, canonical_key FROM opportunities WHERE source_id=? AND removed_at IS NULL",
                        (source["id"],),
                    ).fetchall()
                    for old_opp in active_opps:
                        if old_opp["canonical_key"] not in seen_keys:
                            conn.execute(
                                """UPDATE opportunities
                                   SET removed_at=?, status='expired', last_changed_at=?
                                   WHERE id=?""",
                                (ts, ts, old_opp["id"]),
                            )
                            conn.execute(
                                """INSERT INTO opportunity_changes
                                       (opportunity_id, run_id, field, old_value, new_value, changed_at)
                                   VALUES (?, ?, 'removed_at', NULL, ?, ?)""",
                                (old_opp["id"], run_id, ts, ts),
                            )

            result.listings_new += new_c
            result.listings_changed += changed_c
            result.listings_unchanged += unchanged_c
            _audit(conn, run_id, seq := seq + 1, stage="upsert",
                   result_summary=f"{sname} new={new_c} changed={changed_c} unchanged={unchanged_c}")
            log.info("[run %d] %s → new=%d changed=%d unchanged=%d",
                     run_id, sname, new_c, changed_c, unchanged_c)

        # Check if fetch was interrupted by kill switch or budget
        if not result.stop_reason:
            if _kill_switch_active(conn):
                result.stop_reason = "kill_switch"
            elif budget.stop_reason:
                result.stop_reason = budget.stop_reason

        # ------------------------------------------------------------------
        # STAGE: PREFILTER
        # ------------------------------------------------------------------
        candidate_list = []
        if not result.stop_reason:
            with conn:
                conn.execute("UPDATE runs SET stage='prefilter' WHERE id=?", (run_id,))
            _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="prefilter")

            candidate_list = candidates(conn)

            _audit(
                conn, run_id, seq := seq + 1, type="stage_end", stage="prefilter",
                result_summary=f"candidates={len(candidate_list)} after_prefilter={len(candidate_list)}",
            )

        # ------------------------------------------------------------------
        # STAGE: DETAIL FETCH
        # ------------------------------------------------------------------
        detail_fetches_count = 0
        if not result.stop_reason and candidate_list:
            with conn:
                conn.execute("UPDATE runs SET stage='detail' WHERE id=?", (run_id,))
            _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="detail")

            for cand in candidate_list:
                if _kill_switch_active(conn):
                    result.stop_reason = "kill_switch"
                    _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="detail")
                    break
                if budget.stop_reason:
                    result.stop_reason = budget.stop_reason
                    _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="detail", reason=budget.stop_reason)
                    break

                # Check if listing_text already exists for this opp and current content_hash
                existing_lt = conn.execute(
                    "SELECT 1 FROM listing_text WHERE opportunity_id = ? AND content_hash = ?",
                    (cand.opportunity_id, cand.content_hash),
                ).fetchone()
                if existing_lt:
                    continue

                # Fetch detail description
                opp_row = conn.execute(
                    """
                    SELECT o.external_id, o.apply_url, s.platform, s.slug, s.name, s.fetch_hosts, s.domain_allowlist
                    FROM opportunities o
                    JOIN sources s ON s.id = o.source_id
                    WHERE o.id = ?
                    """,
                    (cand.opportunity_id,),
                ).fetchone()

                raw_desc = ""
                if opp_row:
                    platform = opp_row["platform"]
                    slug = opp_row["slug"]
                    ext_id = opp_row["external_id"]
                    source_dict = dict(opp_row)

                    if platform == "greenhouse":
                        detail_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{ext_id}"
                        detail_res = gw.fetch_json(detail_url, source_dict, kind="detail", external_id=ext_id)
                        detail_fetches_count += 1
                        if detail_res.status == "kill_switch":
                            result.stop_reason = "kill_switch"
                            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="detail")
                            break
                        if detail_res.status == "budget_exceeded":
                            result.stop_reason = detail_res.error_detail or "budget_requests"
                            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="detail", reason=result.stop_reason)
                            break
                        if detail_res.status == "ok" and detail_res.data:
                            content_val = detail_res.data.get("content") or ""
                            # Unescape once
                            raw_desc = html.unescape(content_val)
                    else:
                        # Lever or other sources
                        detail_url = opp_row["apply_url"]
                        detail_res = gw.fetch_json(detail_url, source_dict, kind="detail", external_id=ext_id)
                        detail_fetches_count += 1
                        if detail_res.status == "kill_switch":
                            result.stop_reason = "kill_switch"
                            _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="detail")
                            break
                        if detail_res.status == "budget_exceeded":
                            result.stop_reason = detail_res.error_detail or "budget_requests"
                            _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="detail", reason=result.stop_reason)
                            break
                        if detail_res.status == "ok" and detail_res.data:
                            raw_desc = str(detail_res.data.get("content") or detail_res.data.get("descriptionPlain") or "")

                # Sanitize HTML / text
                if raw_desc:
                    sanitized = sanitize_html(raw_desc)
                    clean_text = sanitized.text[:20000]
                    findings_data = [
                        {"kind": f.kind, "detail": f.detail, "snippet": f.snippet}
                        for f in sanitized.findings
                    ]

                    # Check for hidden content findings
                    has_hidden = any(f.kind in ("hidden_element", "offscreen_text", "encoded_blob") for f in sanitized.findings)
                    with conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO listing_text (opportunity_id, content_hash, text, findings_json, fetched_at)
                            VALUES (?, ?, ?, ?, (strftime('%Y-%m-%dT%H:%M:%fZ','now')))
                            """,
                            (cand.opportunity_id, cand.content_hash, clean_text, json.dumps(findings_data)),
                        )
                        if has_hidden:
                            cur_flags_row = conn.execute("SELECT flags FROM opportunities WHERE id=?", (cand.opportunity_id,)).fetchone()
                            cur_flags = json.loads(cur_flags_row[0]) if cur_flags_row and cur_flags_row[0] else []
                            if "hidden_content" not in cur_flags:
                                cur_flags.append("hidden_content")
                                conn.execute("UPDATE opportunities SET flags=? WHERE id=?", (json.dumps(cur_flags), cand.opportunity_id))
                            kinds_str = ",".join(sorted({f.kind for f in sanitized.findings if f.kind in ("hidden_element", "offscreen_text", "encoded_blob")}))
                            _audit(
                                conn, run_id, seq := seq + 1, type="decision", stage="detail",
                                decision="sanitized", reason=kinds_str, opportunity_id=cand.opportunity_id,
                            )

            _audit(
                conn, run_id, seq := seq + 1, type="stage_end", stage="detail",
                result_summary=f"detail_fetches={detail_fetches_count}",
            )

        # ------------------------------------------------------------------
        # STAGE: EXTRACT
        # ------------------------------------------------------------------
        extracted_count = 0
        rules_count = llm_count = cached_count = failed_count = 0
        if not result.stop_reason and candidate_list:
            with conn:
                conn.execute("UPDATE runs SET stage='extract' WHERE id=?", (run_id,))
            _audit(conn, run_id, seq := seq + 1, type="stage_start", stage="extract")

            active_provider: LLMProvider | None = None
            if mode != "mock":
                llm_prov_type = _setting(conn, "llm_provider", "none").lower()
                llm_model = _setting(conn, "llm_model", "")
                llm_base = _setting(conn, "llm_base_url", "")
                if llm_prov_type == "anthropic":
                    active_provider = AnthropicProvider(gw, model=llm_model, base_url=llm_base)
                elif llm_prov_type in ("openai", "openai_compat"):
                    active_provider = OpenAICompatProvider(gw, model=llm_model, base_url=llm_base)

            if provider is not None:
                active_provider = provider

            for cand in candidate_list:
                if _kill_switch_active(conn):
                    result.stop_reason = "kill_switch"
                    _audit(conn, run_id, seq := seq + 1, type="kill_switch", stage="extract")
                    break
                # Non-token budget stop (time/requests) stops the stage
                if budget.stop_reason and budget.stop_reason not in ("budget_tokens", "budget_usd"):
                    result.stop_reason = budget.stop_reason
                    _audit(conn, run_id, seq := seq + 1, type="budget_exceeded", stage="extract", reason=budget.stop_reason)
                    break

                did_extract = extract_listing(conn, gw, cand.opportunity_id, provider=active_provider)
                if did_extract:
                    extracted_count += 1
                    ext_row = conn.execute(
                        "SELECT method, valid FROM extractions WHERE opportunity_id=? AND content_hash=?",
                        (cand.opportunity_id, cand.content_hash),
                    ).fetchone()
                    if ext_row:
                        m, v = ext_row["method"], ext_row["valid"]
                        if v == 0:
                            failed_count += 1
                        elif m in ("llm", "merged"):
                            llm_count += 1
                        else:
                            rules_count += 1
                else:
                    cached_count += 1

            _audit(
                conn, run_id, seq := seq + 1, type="stage_end", stage="extract",
                result_summary=(
                    f"rules={rules_count} llm={llm_count} cached={cached_count} "
                    f"failed={failed_count} tokens={budget.used_tokens} cost={budget.used_usd:.4f}"
                ),
            )
            if budget.stop_reason and not result.stop_reason:
                result.stop_reason = budget.stop_reason

        # ------------------------------------------------------------------
        # STAGES: VERIFY -> MATCH -> RANK -> DECIDE -> ACT
        # ------------------------------------------------------------------
        # Scope verify/match/rank/decide/review_queue strictly to candidates
        # (selected by prefilter or having an extractions row).
        candidate_opp_ids = {c.opportunity_id for c in candidate_list}
        ext_opp_rows = conn.execute("SELECT DISTINCT opportunity_id FROM extractions").fetchall()
        candidate_opp_ids.update(r["opportunity_id"] for r in ext_opp_rows)

        today = dt.datetime.now(dt.timezone.utc).date()

        if not result.stop_reason:
            seq = _run_verify_stage(
                conn, run_id, seq, result, budget, today=today, candidate_ids=candidate_opp_ids
            )
        if not result.stop_reason:
            seq = _run_match_stage(
                conn, run_id, seq, result, budget, today=today, candidate_ids=candidate_opp_ids
            )
        if not result.stop_reason:
            seq = _run_rank_stage(
                conn, run_id, seq, result, budget, candidate_ids=candidate_opp_ids
            )
        if not result.stop_reason:
            seq = _run_decide_stage(
                conn, run_id, seq, result, budget, candidate_ids=candidate_opp_ids
            )
        if not result.stop_reason:
            seq = _run_link_check_stage(
                conn, gw, run_id, seq, result, budget, candidate_ids=candidate_opp_ids
            )

        after_dedup_count, by_region_map = _compute_coverage_stats(conn)
        if not result.stop_reason:
            cov_for_digest = {
                "sources_checked": result.sources_checked,
                "listings_found": result.listings_found,
                "after_dedup": after_dedup_count,
            }
            seq = _run_act_stage(conn, run_id, seq, result, budget, cov_for_digest)

        final_state = "stopped" if result.stop_reason else "done"
        result.state = final_state

    except Exception as exc:
        log.exception("[run %d] unhandled exception", run_id)
        result.state = "failed"
        result.stop_reason = "crash"
        _audit(conn, run_id, seq := seq + 1, type="error", stage="done",
               error=str(exc)[:500])

    finally:
        ts = now_iso()
        try:
            after_dedup_count, by_region_map = _compute_coverage_stats(conn)
            with conn:
                conn.execute(
                    """UPDATE runs
                       SET state=?, stage='done', ended_at=?, stop_reason=?,
                           used_requests=?, used_tokens=?, used_usd=?
                       WHERE id=?""",
                    (result.state, ts, result.stop_reason,
                     budget.used_requests, budget.used_tokens, budget.used_usd, run_id),
                )
                not_cov = (
                    "Only public ATS boards and the configured sources; "
                    "no LinkedIn/Naukri/Indeed; no login-gated pages."
                )
                conn.execute(
                    """INSERT OR REPLACE INTO coverage
                           (run_id, sources_checked, sources_skipped, sources_failed,
                            listings_found, listings_unchanged, after_dedup,
                            after_prefilter, after_extract,
                            by_region_json, not_covered_note)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (run_id, result.sources_checked, result.sources_skipped,
                     result.sources_failed, result.listings_found,
                     result.listings_unchanged,
                     after_dedup_count,
                     len(candidate_list), extracted_count,
                     json.dumps(by_region_map), not_cov),
                )
                _write_coverage_profiles(conn, run_id, candidate_ids=candidate_opp_ids)
                conn.execute(
                    "UPDATE daemon_status SET current_run_id=NULL WHERE id=1"
                )
                # Clear run_requested flag if this was a manual trigger
                if trigger == "manual":
                    conn.execute(
                        "UPDATE settings SET value='false' WHERE key='run_requested'"
                    )
        except Exception as fin_exc:
            log.error("[run %d] finalise failed: %s", run_id, fin_exc)

        _audit(conn, run_id, seq := seq + 1, type="run_end", stage="done",
               result_summary=(
                   f"state={result.state} sources={result.sources_checked} "
                   f"new={result.listings_new} changed={result.listings_changed}"
               ),
               reason=result.stop_reason)
        conn.close()

    log.info("[run %d] finished state=%s", run_id, result.state)
    return result
