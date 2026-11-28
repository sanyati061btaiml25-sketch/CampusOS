"""
src/campusos/prefilter.py – Deterministic, free prefilter for opportunities.

Classifies titles into seniority / employment types and selects candidate
opportunities based on user profile search intents.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Title classification rules table
# Evaluated in top-to-bottom order.
# (words_pattern, seniority, employment_type, confidence, roman_pattern)
# ---------------------------------------------------------------------------
TITLE_RULES: list[tuple[str, str, str, float, str | None]] = [
    # 1. Internships / co-op (highest priority for student matching)
    (r"\b(?:intern|internship|co-?op)\b", "intern", "internship", 0.90, None),
    # 2. New grad / campus roles
    (r"\b(?:new[\s-]grad|graduate|university[\s-]grad|campus)\b", "new_grad", "full_time", 0.85, None),
    # 3. Senior / Staff / Lead / Principal / Exec / Level III / IV
    (r"\b(?:senior|sr\.?|staff|principal|lead|head|manager|director|vp)\b", "senior", "full_time", 0.85, r"\b(?:III|IV)\b"),
    # 4. Mid level / Level II
    (r"\b(?:mid(?:[\s-]level)?)\b", "mid", "full_time", 0.75, r"\bII\b"),
    # 5. Entry level / Junior / Level I
    (r"\b(?:junior|jr\.?|associate|entry(?:[\s-]level)?)\b", "entry", "full_time", 0.80, r"\bI\b"),
]


def classify_title(title: str) -> dict[str, Any]:
    """Classify listing title into seniority, employment_type, and confidence."""
    if not title:
        return {"seniority": "unknown", "employment_type": "unknown", "confidence": 0.5}

    clean_title = title.strip()

    for pattern, seniority, emp_type, conf, roman in TITLE_RULES:
        if pattern and re.search(pattern, clean_title, re.IGNORECASE):
            return {
                "seniority": seniority,
                "employment_type": emp_type,
                "confidence": conf,
            }
        if roman and re.search(roman, clean_title):
            return {
                "seniority": seniority,
                "employment_type": emp_type,
                "confidence": conf,
            }

    # Check for secondary employment type cues if seniority is unknown
    emp_type = "unknown"
    if re.search(r"\b(?:part[\s-]time)\b", clean_title, re.IGNORECASE):
        emp_type = "part_time"
    elif re.search(r"\b(?:contract|contractor)\b", clean_title, re.IGNORECASE):
        emp_type = "contract"
    elif re.search(r"\b(?:full[\s-]time)\b", clean_title, re.IGNORECASE):
        emp_type = "full_time"

    return {
        "seniority": "unknown",
        "employment_type": emp_type,
        "confidence": 0.5,
    }


@dataclass
class Candidate:
    opportunity_id: int
    title: str
    company: str
    location_raw: str | None
    content_hash: str
    seniority: str
    reasons: list[str] = field(default_factory=list)
    profile_ids: list[int] = field(default_factory=list)


def _matches_role_keywords(title: str, keywords: list[str]) -> str | None:
    """Return matched keyword if title matches at least one keyword token, else None."""
    for kw in keywords:
        kw = kw.strip()
        if not kw:
            continue
        # Token match: word boundaries, no substrings inside other words
        pattern = r"\b" + re.escape(kw) + r"\b"
        if re.search(pattern, title, re.IGNORECASE):
            return kw
    return None


def _matches_location(
    location_raw: str | None,
    wanted_locations: list[str],
    remote_ok: bool,
    opp_remote_ok: int = 0,
) -> str | None:
    """Check if location matches wanted locations or remote criteria."""
    loc_str = (location_raw or "").strip()

    # Remote detection
    is_remote = False
    if opp_remote_ok == 1:
        is_remote = True
    elif loc_str and re.search(r"\b(?:remote|anywhere|virtual|wfh|work from home)\b", loc_str, re.IGNORECASE):
        is_remote = True

    if remote_ok and is_remote:
        return "remote"

    # Match against wanted locations
    for wanted in wanted_locations:
        wanted_clean = wanted.strip()
        if not wanted_clean:
            continue
        if wanted_clean.lower() == "remote" and is_remote:
            return "Remote"
        pattern = r"\b" + re.escape(wanted_clean) + r"\b"
        if re.search(pattern, loc_str, re.IGNORECASE):
            return wanted_clean

    return None


def candidates(
    conn: sqlite3.Connection,
    profile_id: int | None = None,
) -> list[Candidate]:
    """Find candidate opportunities matching profile search intents.

    Skips expired listings and listings with existing valid extractions for the current content_hash.
    Unions candidates across profiles, ordered newest first, capped at max_extractions_per_run.
    """
    # 1. Fetch settings
    row_cap = conn.execute(
        "SELECT value FROM settings WHERE key='max_extractions_per_run'"
    ).fetchone()
    cap = int(row_cap[0]) if row_cap and row_cap[0] else 40

    # 2. Fetch search intents
    query_intent = (
        "SELECT si.profile_id, si.role_keywords, si.seniority_json, si.locations_json, si.remote_ok "
        "FROM search_intent si "
        "JOIN profile p ON p.id = si.profile_id "
    )
    params: list[Any] = []
    if profile_id is not None:
        query_intent += "WHERE si.profile_id = ? "
        params.append(profile_id)

    intents = conn.execute(query_intent, params).fetchall()
    if not intents:
        return []

    parsed_intents = []
    for row in intents:
        p_id = row[0]
        keywords = json.loads(row[1]) if isinstance(row[1], str) else (row[1] or [])
        seniorities = json.loads(row[2]) if isinstance(row[2], str) else (row[2] or [])
        locations = json.loads(row[3]) if isinstance(row[3], str) else (row[3] or [])
        rem_ok = bool(row[4])
        parsed_intents.append((p_id, keywords, set(seniorities), locations, rem_ok))

    # 3. Fetch active opportunities that do not have a valid extraction for current content_hash
    opp_rows = conn.execute(
        """
        SELECT o.id, o.title, o.company, o.location_raw, o.content_hash, o.remote_ok, o.status,
               o.first_seen_at
        FROM opportunities o
        WHERE o.status != 'expired'
          AND NOT EXISTS (
              SELECT 1 FROM extractions e
              WHERE e.opportunity_id = o.id
                AND e.content_hash = o.content_hash
                AND e.valid = 1
          )
        ORDER BY o.first_seen_at DESC, o.id DESC
        """
    ).fetchall()

    candidate_map: dict[int, Candidate] = {}

    for opp in opp_rows:
        opp_id = opp[0]
        title = opp[1] or ""
        company = opp[2] or ""
        location_raw = opp[3]
        content_hash = opp[4]
        opp_rem_ok = opp[5] or 0

        title_cls = classify_title(title)
        title_sen = title_cls["seniority"]

        # Check against each profile intent
        matched_profiles = []
        all_reasons = []

        for p_id, keywords, wanted_sen, locations, rem_ok in parsed_intents:
            # Condition 1: Title matches at least one role keyword
            matched_kw = _matches_role_keywords(title, keywords)
            if not matched_kw:
                continue

            # Condition 2: Title seniority is in wanted list OR is unknown
            if title_sen != "unknown" and title_sen not in wanted_sen:
                continue

            # Condition 3: Location matches wanted location or remote_ok matches remote
            matched_loc = _matches_location(location_raw, locations, rem_ok, opp_rem_ok)
            if not matched_loc:
                continue

            matched_profiles.append(p_id)
            reasons = [
                f"keyword:{matched_kw}",
                f"seniority:{title_sen}",
                f"location:{matched_loc}",
            ]
            for r in reasons:
                if r not in all_reasons:
                    all_reasons.append(r)

        if matched_profiles:
            candidate_map[opp_id] = Candidate(
                opportunity_id=opp_id,
                title=title,
                company=company,
                location_raw=location_raw,
                content_hash=content_hash,
                seniority=title_sen,
                reasons=all_reasons,
                profile_ids=matched_profiles,
            )

            if len(candidate_map) >= cap:
                break

    return list(candidate_map.values())
