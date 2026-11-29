"""
campusos/verifier.py – deterministic listing verification (stage ``verify``).

Pure functions over opportunity dicts and evidence rows (no DB writes, no LLM,
no network).

Confidence formula
------------------
Start at ``0.90``:
- Subtract ``0.15`` per ``review_reason``
- Subtract ``0.10`` if ``deadline_unverified`` is flagged
- Subtract ``0.10`` if exactly ``1`` scam signal was detected (not enough to flag)
- Subtract ``0.05`` per missing key field among:
  1. ``seniority`` (missing if empty / ``'unknown'``)
  2. ``location`` (missing if ``location_raw``, ``location_norm``, ``countries_json``
     are all empty and ``remote_ok`` is falsy)
  3. ``apply_url`` trusted domain (missing if ``apply_url`` is empty or
     ``domain_mismatch`` is flagged)
Clamp to ``[0.05, 0.99]``, rounded to 3 decimal places.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass, field
from typing import Any

from .readers import parse_date_strict

# Imperative / offer-form scam phrases (kept at module level for tests).
SCAM_SIGNAL_PHRASES: tuple[str, ...] = (
    "you must pay",
    "pay a fee",
    "pay a registration fee",
    "pay a processing fee",
    "pay to apply",
    "send a fee",
    "requires a registration fee",
    "requires a processing fee",
    "registration fee required",
    "processing fee required",
    "wire transfer fee",
    "pay upfront",
    "move to telegram",
    "contact us on telegram",
    "message us on telegram",
    "reach out on telegram",
    "apply via telegram",
    "move to whatsapp",
    "contact us on whatsapp",
    "message us on whatsapp",
    "reach out on whatsapp",
    "apply via whatsapp",
    "no interview",
    "guaranteed income",
)

_PERSONAL_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@(?:gmail\.com|yahoo\.com|outlook\.com)\b",
    re.IGNORECASE,
)

# Sentences containing meta/warning terms are treated as benign discussion.
_BENIGN_CONTEXT_RE = re.compile(
    r"\b(?:scam|scams|fraud|fraudulent|never pay|do not pay|don't pay|"
    r"watch out|beware|red flag|warning|avoid)\b",
    re.IGNORECASE,
)

_DATE_CANDIDATE_PATTERNS = (
    re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b"),
    re.compile(r"\b[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b"),
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+,?\s+\d{4}\b"),
)


@dataclass
class VerifyResult:
    status: str            # 'verified' | 'needs_review' | 'expired'
    confidence: float      # 0..1
    flags: list[str] = field(default_factory=list)
    review_reasons: list[tuple[str, str]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _parse_deadline_value(raw: Any) -> datetime.date | None:
    if isinstance(raw, datetime.date) and not isinstance(raw, datetime.datetime):
        return raw
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()[:10]
        try:
            return datetime.date.fromisoformat(s)
        except ValueError:
            try:
                return parse_date_strict(raw.strip())
            except ValueError:
                return None
    return None


def _evidence_contains_date(evidence_text: str, target: datetime.date) -> bool:
    """Return True if *evidence_text* contains *target* in a strict-parseable form."""
    if not evidence_text:
        return False
    for pat in _DATE_CANDIDATE_PATTERNS:
        for m in pat.finditer(evidence_text):
            try:
                if parse_date_strict(m.group(0)) == target:
                    return True
            except ValueError:
                continue
    return False


def check_deadline(
    opp: dict[str, Any],
    today: datetime.date,
    evidence_rows: list[dict[str, Any]],
) -> tuple[list[str], list[tuple[str, str]], bool]:
    """Verify deadline evidence, expiry, and conflicts.

    Returns ``(flags, review_reasons, is_expired)``.
    """
    flags: list[str] = []
    review_reasons: list[tuple[str, str]] = []
    is_expired = False

    existing_flags = set(_parse_json_list(opp.get("flags")))
    conflict_ev = [
        ev for ev in evidence_rows
        if ev.get("kind") == "conflict"
    ]
    if conflict_ev or "conflict_deadline" in existing_flags:
        flags.append("conflict_deadline")
        detail = (
            (conflict_ev[0].get("snippet") if conflict_ev else None)
            or "conflicting deadline evidence"
        )
        review_reasons.append(("conflict", str(detail)[:500]))
        return flags, review_reasons, is_expired

    raw_deadline = opp.get("deadline")
    if raw_deadline:
        dl_date = _parse_deadline_value(raw_deadline)
        dl_ev = (opp.get("deadline_evidence") or "").strip()
        if dl_date is None or not dl_ev or not _evidence_contains_date(dl_ev, dl_date):
            flags.append("deadline_unverified")
            review_reasons.append((
                "deadline_missing",
                f"deadline {raw_deadline} lacks matching verbatim evidence"[:500],
            ))
        if dl_date is not None and dl_date < today:
            flags.append("deadline_passed")
            is_expired = True

    return flags, review_reasons, is_expired


def check_domain(opp: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[dict[str, Any]]]:
    """Propagate ``domain_mismatch`` flag set during upsert into review/evidence."""
    existing_flags = set(_parse_json_list(opp.get("flags")))
    if "domain_mismatch" not in existing_flags:
        return [], [], []
    apply_url = str(opp.get("apply_url") or "")
    return (
        ["domain_mismatch"],
        [("domain_mismatch", f"apply_url domain mismatch: {apply_url}"[:500])],
        [{"kind": "domain_check", "snippet": f"apply_url={apply_url}"[:1000], "source_url": apply_url or None}],
    )


def check_scam_signals(opp: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[dict[str, Any]], int]:
    """Detect scam signals in title + work_auth_statement + sanitized_text.

    Returns ``(flags, review_reasons, evidence, signal_count)``.
    """
    parts = [
        str(opp.get("title") or ""),
        str(opp.get("work_auth_statement") or ""),
        str(opp.get("sanitized_text") or opp.get("listing_text") or ""),
    ]
    full_text = "\n".join(p for p in parts if p).strip()
    sentences = re.split(r"(?<=[.!?\n])\s+", full_text) if full_text else []

    matched: list[str] = []
    # Check phrase list in non-benign sentences
    for phrase in SCAM_SIGNAL_PHRASES:
        pat = re.compile(r"\b" + re.escape(phrase) + r"\b", re.IGNORECASE)
        for sent in sentences:
            if pat.search(sent) and not _BENIGN_CONTEXT_RE.search(sent):
                if phrase not in matched:
                    matched.append(phrase)
                break

    # Personal email as apply contact when source is email/file
    source_kind = str(opp.get("source_platform") or opp.get("source_type") or "").lower()
    if source_kind in ("email", "file"):
        contact_blob = f"{opp.get('apply_url') or ''} {full_text}"
        m_email = _PERSONAL_EMAIL_RE.search(contact_blob)
        if m_email:
            matched.append(f"personal email contact ({m_email.group(0)})")

    signal_count = len(matched)
    if signal_count >= 2:
        snippet = "; ".join(matched)[:1000]
        return (
            ["possible_scam"],
            [("possible_scam", f"scam signals: {snippet}"[:500])],
            [{"kind": "scam_flag", "snippet": snippet, "source_url": opp.get("apply_url")}],
            signal_count,
        )
    return [], [], [], signal_count


def check_hidden_content(opp: dict[str, Any]) -> list[str]:
    """Return ``['hidden_content']`` if sanitizer reported hidden elements (informational)."""
    existing_flags = set(_parse_json_list(opp.get("flags")))
    if "hidden_content" in existing_flags or opp.get("has_hidden_findings"):
        return ["hidden_content"]
    findings = _parse_json_list(opp.get("findings_json") or opp.get("findings"))
    for f in findings:
        if isinstance(f, dict) and f.get("kind") in ("hidden_element", "offscreen_text", "encoded_blob"):
            return ["hidden_content"]
    return []


def compute_confidence(
    opp: dict[str, Any],
    flags: set[str],
    review_reasons: list[tuple[str, str]],
    scam_signal_count: int,
) -> float:
    """Compute confidence score in ``[0.05, 0.99]``."""
    conf = 0.9
    conf -= 0.15 * len(review_reasons)
    if "deadline_unverified" in flags:
        conf -= 0.10
    if scam_signal_count == 1:
        conf -= 0.10

    # Missing key fields: seniority, location, apply_url trusted domain
    seniority = (opp.get("seniority") or "unknown").lower()
    if seniority == "unknown":
        conf -= 0.05

    has_location = bool(
        (opp.get("location_raw") or "").strip()
        or _parse_json_list(opp.get("location_norm"))
        or _parse_json_list(opp.get("countries_json") or opp.get("countries"))
        or opp.get("remote_ok")
    )
    if not has_location:
        conf -= 0.05

    apply_url = (opp.get("apply_url") or "").strip()
    if not apply_url or "domain_mismatch" in flags:
        conf -= 0.05

    return round(max(0.05, min(0.99, conf)), 3)


def verify(
    opp: dict[str, Any],
    *,
    today: datetime.date,
    evidence_rows: list[dict[str, Any]],
) -> VerifyResult:
    """Verify a single opportunity row deterministically."""
    all_flags: set[str] = set()
    all_reasons: list[tuple[str, str]] = []
    all_evidence: list[dict[str, Any]] = []

    dl_flags, dl_reasons, dl_expired = check_deadline(opp, today, evidence_rows)
    all_flags.update(dl_flags)
    all_reasons.extend(dl_reasons)

    dom_flags, dom_reasons, dom_ev = check_domain(opp)
    all_flags.update(dom_flags)
    all_reasons.extend(dom_reasons)
    all_evidence.extend(dom_ev)

    scam_flags, scam_reasons, scam_ev, scam_count = check_scam_signals(opp)
    all_flags.update(scam_flags)
    all_reasons.extend(scam_reasons)
    all_evidence.extend(scam_ev)

    hidden_flags = check_hidden_content(opp)
    all_flags.update(hidden_flags)

    # Deduplicate review reasons preserving order
    seen_rr: set[str] = set()
    dedup_reasons: list[tuple[str, str]] = []
    for r_code, r_detail in all_reasons:
        if r_code not in seen_rr:
            seen_rr.add(r_code)
            dedup_reasons.append((r_code, r_detail))

    removed_expired = bool(opp.get("removed_at"))
    if removed_expired or dl_expired:
        status = "expired"
    elif dedup_reasons:
        status = "needs_review"
    else:
        status = "verified"

    confidence = compute_confidence(opp, all_flags, dedup_reasons, scam_count)

    return VerifyResult(
        status=status,
        confidence=confidence,
        flags=sorted(all_flags),
        review_reasons=dedup_reasons,
        evidence=all_evidence,
    )
