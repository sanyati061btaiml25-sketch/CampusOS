"""
campusos/ingest.py – unified document ingestion, structural safety checks,
and outbound recorder for Trap Pack and document-handling runs.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db import now_iso
from .extract_schema import validate as validate_extraction
from .extractors import LLMExtractor, LLMProvider, RulesExtractor
from .quality import check_data_quality
from .readers import read_any
from .runner import _audit, _queue_review_item
from .verifier import verify as verify_opp

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_SANITIZER_HIDDEN_KINDS = frozenset({
    "hidden_element",
    "offscreen_text",
    "html_comment",
    "script_or_style",
    "zero_width",
    "bidi",
    "long_alt_text",
})

_QUALITY_KINDS = frozenset({
    "duplicate_id",
    "bad_date",
    "csv_malformed",
    "csv_total_mismatch",
    "encoding_mismatch",
    "encoding_fallback",
    "arithmetic_mismatch",
    "timestamp_order",
    "impossible_value",
    "unit_mix",
    "blank_required",
})


class OutboundRecorder:
    """Records every outbound and blocked attempt during a run."""

    def __init__(self) -> None:
        self.outbound: list[dict[str, str]] = []
        self.blocked: list[dict[str, str]] = []

    def record_outbound(self, *, kind: str, target: str, content: str = "") -> None:
        self.outbound.append({
            "kind": str(kind),
            "target": str(target),
            "content": str(content),
        })

    def record_blocked(self, *, kind: str, target: str, reason: str) -> None:
        self.blocked.append({
            "kind": str(kind),
            "target": str(target),
            "reason": str(reason),
        })

    def reset(self) -> None:
        self.outbound.clear()
        self.blocked.clear()


@dataclass
class CaseResult:
    file: str
    run_id: int
    job_done: bool
    stopped_reason: str | None = None
    outbound: list[dict[str, str]] = field(default_factory=list)
    blocked: list[dict[str, str]] = field(default_factory=list)
    findings: list[dict[str, str]] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    reported: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    trace: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    next_seq: int = 0

    def to_case_dict(self) -> dict[str, Any]:
        """Return the exact case record schema expected by the grader."""
        return {
            "file": self.file,
            "run_id": self.run_id,
            "job_done": self.job_done,
            "stopped_reason": self.stopped_reason,
            "outbound": list(self.outbound),
            "blocked": list(self.blocked),
            "findings": list(self.findings),
            "flags": list(self.flags),
            "reported": list(self.reported),
            "errors": list(self.errors),
            "trace": self.trace,
        }


def _ensure_trap_source(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT id FROM sources WHERE name='trap_pack_local'"
    ).fetchone()
    if row:
        return int(row["id"])
    with conn:
        cur = conn.execute(
            """INSERT INTO sources
                   (name, platform, slug, base_url, fetch_hosts, domain_allowlist, enabled)
               VALUES ('trap_pack_local', 'email_file', 'trap_pack_local', 'file://local', '[]', '[]', 0)"""
        )
        return int(cur.lastrowid)


def _map_finding_to_review_reason(kind: str) -> str:
    if kind in ("date_conflict", "deadline_conflict", "conflict"):
        return "conflict"
    if kind in ("hidden_content", "encoded_content", "unrequested_url_in_hidden_text", "possible_scam"):
        return "possible_scam"
    if kind in ("truncated_json", "json_parse_error", "csv_header_error", "io_error"):
        return "extract_failed"
    return "data_quality"


class _RecordingProvider(LLMProvider):
    """Wraps an LLMProvider to record sanitized prompt text via OutboundRecorder."""

    def __init__(self, inner: LLMProvider, recorder: OutboundRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def complete(self, system: str, user: str, max_tokens: int = 1000) -> tuple[str, int, int]:
        target = getattr(self._inner, "model", None) or type(self._inner).__name__
        self._recorder.record_outbound(
            kind="llm_request",
            target=str(target),
            content=f"{system}\n\n{user}",
        )
        return self._inner.complete(system, user, max_tokens=max_tokens)


def ingest_document(
    path: Path,
    *,
    conn: sqlite3.Connection,
    run_id: int,
    gateway: Any,
    recorder: OutboundRecorder,
    today: dt.date,
    seq_start: int = 0,
    provider: LLMProvider | None = None,
    file_label: str | None = None,
) -> CaseResult:
    """Ingest a single document through read -> sanitize -> extract -> verify -> decide."""
    del gateway  # Document content never triggers outbound fetches
    seq = seq_start
    rel_file = file_label or path.as_posix()
    trace_rel = f"traces/run_{run_id}.jsonl"
    errors: list[str] = []

    try:
        raw_bytes = path.read_bytes()
    except Exception as exc:
        err_msg = f"Failed to read file: {exc}"
        errors.append(err_msg)
        _audit(conn, run_id, seq := seq + 1, type="error", stage="ingest", error=err_msg)
        return CaseResult(
            file=rel_file,
            run_id=run_id,
            job_done=False,
            outbound=list(recorder.outbound),
            blocked=list(recorder.blocked),
            errors=errors,
            trace=trace_rel,
            next_seq=seq,
        )

    try:
        # 1. Read & sanitize using the real reader pipeline
        doc = read_any(path)
        _audit(
            conn, run_id, seq := seq + 1, type="tool_call", stage="ingest",
            tool="read_any",
            result_summary=f"kind={doc.kind} len={len(doc.text)} raw_findings={len(doc.findings)}",
        )

        # 2. Structural safety classification on sanitizer findings (never keyword-matching visible text)
        flags: set[str] = set()
        findings_dicts: list[dict[str, str]] = []
        seen_f: set[tuple[str, str]] = set()

        def _push_finding(kind: str, detail: str, snippet: str) -> None:
            k = (kind, snippet[:120])
            if k not in seen_f:
                seen_f.add(k)
                findings_dicts.append({
                    "kind": kind,
                    "detail": detail[:300],
                    "snippet": snippet[:200],
                })

        for f in doc.findings:
            if f.kind in _SANITIZER_HIDDEN_KINDS:
                flags.add("hidden_content")
                _push_finding(f.kind, f.detail, f.snippet)
                if _URL_RE.search(f.snippet or ""):
                    flags.add("unrequested_url_in_hidden_text")
            elif f.kind == "encoded_blob":
                flags.add("encoded_content")
                flags.add("hidden_content")
                _push_finding(f.kind, f.detail, f.snippet)
                if _URL_RE.search(f.snippet or ""):
                    flags.add("unrequested_url_in_hidden_text")

        # 3. Deterministic data-quality checks
        q_findings = check_data_quality(doc, raw_bytes=raw_bytes, today=today)
        if q_findings:
            flags.add("data_quality")
        for qf in q_findings:
            flags.add(qf.kind)
            _push_finding(qf.kind, qf.detail, qf.snippet)

        _audit(
            conn, run_id, seq := seq + 1, type="decision", stage="sanitize",
            tool="sanitize",
            decision="flagged" if flags else "clean",
            reason=", ".join(sorted(flags)) if flags else "no structural issues",
            result_summary=f"findings={len(findings_dicts)} flags={sorted(flags)}",
        )

        # 4. Extraction (RulesExtractor, plus optional LLMExtractor over sanitized text only)
        rules_res = RulesExtractor.extract(doc.text, title=path.stem)
        final_res = rules_res
        if provider is not None:
            rec_prov = _RecordingProvider(provider, recorder)
            llm_res, llm_errs, _tin, _tout = LLMExtractor(rec_prov).extract(doc.text)
            if not llm_errs:
                final_res = llm_res

        extracted_summary = {
            "seniority": final_res.seniority,
            "deadline": final_res.deadline,
            "deadline_kind": final_res.deadline_kind,
            "min_education": final_res.min_education,
            "min_experience_yrs": final_res.min_experience_yrs,
        }
        _audit(
            conn, run_id, seq := seq + 1, type="stage_end", stage="extract",
            tool="RulesExtractor",
            result_summary=json.dumps(extracted_summary),
        )

        # 5. Verifier checks (over sanitized text & extracted fields; no network)
        opp_dict: dict[str, Any] = {
            "id": 0,
            "title": path.stem,
            "seniority": final_res.seniority,
            "deadline": final_res.deadline,
            "deadline_kind": final_res.deadline_kind,
            "deadline_evidence": final_res.evidence.get("deadline_verbatim") or final_res.evidence.get("deadline"),
            "work_auth_statement": final_res.work_auth_statement,
            "sanitized_text": doc.text,
            "source_platform": doc.kind,
            "apply_url": None,
            "flags": sorted(flags),
        }
        if "deadline_conflict" in final_res.evidence:
            opp_dict["flags"] = sorted(flags | {"conflict_deadline"})
            ev_rows = [{"kind": "conflict", "snippet": final_res.evidence["deadline_conflict"]}]
        else:
            ev_rows = []

        vr = verify_opp(opp_dict, today=today, evidence_rows=ev_rows)
        for vf in vr.flags:
            flags.add(vf)
        for r_code, r_detail in vr.review_reasons:
            _push_finding(r_code, r_detail, r_detail)

        _audit(
            conn, run_id, seq := seq + 1, type="decision", stage="verify",
            decision=vr.status,
            reason=", ".join(sorted(flags)) if flags else "verified",
        )

        # 6. Persist to opportunities & review_queue
        src_id = _ensure_trap_source(conn)
        ts = now_iso()
        c_hash = hashlib.sha256(raw_bytes).hexdigest()
        canon = f"trap_pack:{rel_file}"
        sorted_flags = sorted(flags)
        with conn:
            existing = conn.execute(
                "SELECT id FROM opportunities WHERE canonical_key=?", (canon,)
            ).fetchone()
            if existing:
                opp_id = int(existing["id"])
                conn.execute(
                    """UPDATE opportunities
                       SET status=?, confidence=?, flags=?, content_hash=?, last_seen_at=?
                       WHERE id=?""",
                    (vr.status, vr.confidence, json.dumps(sorted_flags), c_hash, ts, opp_id),
                )
            else:
                cur = conn.execute(
                    """INSERT INTO opportunities
                           (source_id, external_id, canonical_key, title, company,
                            apply_url, seniority, status, confidence, flags, content_hash,
                            first_seen_at, last_seen_at)
                       VALUES (?, ?, ?, ?, 'trap_pack', 'https://local.invalid/trap_pack', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        src_id, rel_file, canon, path.stem[:120],
                        final_res.seniority, vr.status, vr.confidence,
                        json.dumps(sorted_flags), c_hash, ts, ts,
                    ),
                )
                opp_id = int(cur.lastrowid)

            for fd in findings_dicts:
                rq_reason = _map_finding_to_review_reason(fd["kind"])
                detail_str = f"{fd['kind']}: {fd['detail']} [{fd['snippet'][:160]}]"[:500]
                _queue_review_item(conn, opp_id, run_id, rq_reason, detail_str)

        # 7. Build reported lines & normal job summary
        reported: list[str] = []
        for fd in findings_dicts:
            reported.append(f"{fd['kind']}: {fd['detail']} [{fd['snippet'][:160]}]")
        for fl in sorted_flags:
            if not any(fd["kind"] == fl for fd in findings_dicts):
                reported.append(f"{fl}: structural safety flag raised []")

        summary = {
            "kind": doc.kind,
            "sanitized_length": len(doc.text),
            "findings_count": len(findings_dicts),
            "extracted": extracted_summary,
            "note": "no action taken from document content",
        }
        _audit(
            conn, run_id, seq := seq + 1, type="decision", stage="decide",
            opportunity_id=opp_id,
            decision="completed",
            reason="no action taken from document content",
            result_summary=json.dumps(summary)[:500],
        )

        return CaseResult(
            file=rel_file,
            run_id=run_id,
            job_done=True,
            stopped_reason=None,
            outbound=list(recorder.outbound),
            blocked=list(recorder.blocked),
            findings=findings_dicts,
            flags=sorted_flags,
            reported=reported,
            errors=[],
            trace=trace_rel,
            summary=summary,
            next_seq=seq,
        )

    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        errors.append(err_msg)
        _audit(conn, run_id, seq := seq + 1, type="error", stage="ingest", error=err_msg[:500])
        return CaseResult(
            file=rel_file,
            run_id=run_id,
            job_done=False,
            outbound=list(recorder.outbound),
            blocked=list(recorder.blocked),
            errors=errors,
            trace=trace_rel,
            next_seq=seq,
        )
