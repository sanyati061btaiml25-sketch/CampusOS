"""
campusos/matcher.py – deterministic eligibility, scoring, ranking, and decision
logic (stages ``match``, ``rank``, and ``decide``).

Pure functions only (no DB writes, no LLM, no network).
Unknown is never a pass and never a fail.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass, field
from typing import Any

# Scoring weights (must sum to 1.0)
W_SKILLS = 0.35
W_ROLE_KEYWORDS = 0.20
W_SENIORITY_FIT = 0.15
W_LOCATION_FIT = 0.10
W_DEADLINE = 0.10
W_CONFIDENCE = 0.10

SCORE_WEIGHTS: dict[str, float] = {
    "skills": W_SKILLS,
    "role_keywords": W_ROLE_KEYWORDS,
    "seniority_fit": W_SENIORITY_FIT,
    "location_fit": W_LOCATION_FIT,
    "deadline": W_DEADLINE,
    "confidence": W_CONFIDENCE,
}

_EDU_RANK: dict[str, int] = {
    "high_school": 1,
    "bachelor": 2,
    "master": 3,
    "phd": 4,
}

_SENIORITY_ORDER: list[str] = ["intern", "new_grad", "entry", "mid", "senior"]

# Map common country/region names and ISO codes to canonical lowercase keys
_COUNTRY_ALIASES: dict[str, str] = {
    "in": "india",
    "ind": "india",
    "india": "india",
    "bengaluru": "india",
    "bangalore": "india",
    "mumbai": "india",
    "delhi": "india",
    "hyderabad": "india",
    "pune": "india",
    "sg": "singapore",
    "sgp": "singapore",
    "singapore": "singapore",
    "us": "us",
    "usa": "us",
    "united states": "us",
    "san francisco": "us",
    "new york": "us",
    "nyc": "us",
    "seattle": "us",
    "eu": "europe",
    "europe": "europe",
    "uk": "uk",
    "gb": "uk",
    "united kingdom": "uk",
    "london": "uk",
    "ca": "canada",
    "canada": "canada",
    "au": "australia",
    "australia": "australia",
    "de": "germany",
    "germany": "germany",
    "remote": "remote",
    "worldwide": "worldwide",
}


@dataclass
class Eligibility:
    result: str                      # 'pass' | 'fail' | 'unknown'
    reasons: list[str] = field(default_factory=list)
    review_reasons: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Score:
    value: float | None              # 0..1, None when eligibility is not 'pass'
    breakdown: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def _parse_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None]
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x is not None]
        except Exception:
            pass
    return []


def _parse_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _norm_place(raw: str) -> str:
    s = raw.strip().lower()
    return _COUNTRY_ALIASES.get(s, s)


def _parse_date(raw: Any) -> datetime.date | None:
    if isinstance(raw, datetime.date) and not isinstance(raw, datetime.datetime):
        return raw
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    return None


def _norm_work_auth(work_auth: dict[str, Any]) -> dict[str, Any]:
    return {_norm_place(k): v for k, v in work_auth.items()}


def check_eligibility(
    opp: dict[str, Any],
    profile: dict[str, Any],
    intent: dict[str, Any],
    *,
    today: datetime.date,
) -> Eligibility:
    """Evaluate hard eligibility filters for ``(opp, profile, intent)``."""
    del today  # expiry is already reflected in opp['status'] / opp['removed_at']
    fails: list[str] = []
    unknowns: list[str] = []
    review_reasons: list[tuple[str, str]] = []

    if opp.get("status") == "expired" or opp.get("removed_at"):
        fails.append("listing is expired")

    # 1. Seniority
    opp_sen = (opp.get("seniority") or "unknown").lower()
    intent_sens = [s.lower() for s in _parse_list(intent.get("seniority_json") or intent.get("seniority"))]
    if opp_sen == "unknown":
        unknowns.append("seniority is unknown")
        review_reasons.append(("seniority_ambiguous", "listing seniority is unknown"))
    elif intent_sens and opp_sen not in intent_sens:
        fails.append(f"seniority {opp_sen} not in your search: {', '.join(intent_sens)}")

    # 2. Experience
    min_exp = opp.get("min_experience_yrs")
    prof_exp = float(profile.get("experience_years") or 0)
    if min_exp is not None:
        if float(min_exp) > prof_exp + 1:
            fails.append(
                f"requires {float(min_exp):g} yrs experience (profile has {prof_exp:g})"
            )
    else:
        if opp_sen in ("mid", "senior"):
            review_reasons.append((
                "experience_check_needed",
                f"seniority is {opp_sen} with unspecified min_experience_yrs",
            ))

    # 3. Education
    min_edu = (opp.get("min_education") or "unknown").lower()
    prof_edu = (profile.get("education_level") or "bachelor").lower()
    if min_edu in _EDU_RANK and prof_edu in _EDU_RANK:
        if _EDU_RANK[min_edu] > _EDU_RANK[prof_edu]:
            fails.append(f"requires {min_edu} education (profile has {prof_edu})")

    # 4. Graduation window
    g_min = opp.get("grad_year_min")
    g_max = opp.get("grad_year_max")
    p_grad = profile.get("graduation_year")
    if g_min is not None or g_max is not None:
        if p_grad is not None:
            p_grad_i = int(p_grad)
            if (g_min is not None and p_grad_i < int(g_min)) or (
                g_max is not None and p_grad_i > int(g_max)
            ):
                fails.append(
                    f"graduation year {p_grad_i} outside window {g_min or '?'}..{g_max or '?'}"
                )
    else:
        if opp_sen in ("intern", "new_grad"):
            review_reasons.append((
                "graduation_window_missing",
                f"{opp_sen} listing has no graduation year window",
            ))

    # 5. Location / remote
    opp_countries = _parse_list(opp.get("countries_json") or opp.get("countries"))
    opp_locs = _parse_list(opp.get("location_norm"))
    loc_raw = (opp.get("location_raw") or "").strip()
    remote_ok_opp = bool(opp.get("remote_ok"))
    remote_scope = (opp.get("remote_scope") or "unknown").lower()
    remote_regions = _parse_list(opp.get("remote_regions_json") or opp.get("remote_regions"))

    pref_locs_raw = _parse_list(intent.get("locations_json") or intent.get("locations")) + _parse_list(
        profile.get("preferred_locations")
    )
    pref_locs_norm = {_norm_place(x) for x in pref_locs_raw}
    intent_remote_ok = bool(intent.get("remote_ok", 1))
    work_auth = _norm_work_auth(_parse_dict(profile.get("work_auth_json") or profile.get("work_auth")))

    opp_places_norm = {_norm_place(x) for x in opp_countries + opp_locs}
    if loc_raw:
        for token in re.split(r"[,;/\-–]+", loc_raw):
            tok = token.strip()
            if tok:
                opp_places_norm.add(_norm_place(tok))

    loc_matched = bool(opp_places_norm & pref_locs_norm)

    if remote_ok_opp or remote_scope in ("worldwide", "region_limited"):
        if remote_scope == "region_limited":
            reg_norm = {_norm_place(r) for r in remote_regions}
            # Must cover at least one country where profile has work auth (True or 'visa_needed')
            covered = any(
                work_auth.get(r) is True or work_auth.get(r) == "visa_needed"
                for r in reg_norm
            )
            if reg_norm and not covered:
                fails.append(f"Remote - {', '.join(remote_regions)} only")
        elif remote_scope == "worldwide":
            if not intent_remote_ok and not loc_matched:
                fails.append("remote worldwide listing but remote_ok is false")
        else:
            # remote_scope == 'unknown'
            if intent_remote_ok and not loc_matched:
                unknowns.append("remote_scope is unknown")
                review_reasons.append(("remote_scope_unclear", "remote listing has unknown remote_scope"))
    else:
        if not opp_countries and not opp_locs and not loc_raw:
            unknowns.append("location is unknown")
            review_reasons.append(("location_unclear", "listing has no location information"))
        elif pref_locs_norm and not loc_matched:
            fails.append(f"location {loc_raw or opp_locs or opp_countries} not in preferred locations")

    # 6. Work authorisation
    wa_stmt = (opp.get("work_auth_statement") or "unknown").lower()
    check_countries = list(opp_countries)
    if remote_scope == "region_limited":
        check_countries.extend(remote_regions)

    for country in check_countries:
        nc = _norm_place(country)
        auth_val = work_auth.get(nc)
        if auth_val is False:
            if wa_stmt != "sponsorship_available":
                fails.append(f"no work authorization for {country}")
        elif auth_val == "visa_needed":
            if wa_stmt == "must_be_authorized":
                fails.append(f"listing requires local authorization for {country}")
            else:
                unknowns.append(f"visa needed for {country}")
                review_reasons.append(("work_auth_unclear", f"visa needed for {country}"))

    if wa_stmt == "must_be_authorized" and not check_countries:
        # Check if profile has any false work_auth and no true match
        if work_auth and not any(v is True for k, v in work_auth.items() if k != "remote"):
            fails.append("listing requires local work authorization")

    # Deduplicate review_reasons
    seen_rr: set[str] = set()
    dedup_rr: list[tuple[str, str]] = []
    for code, detail in review_reasons:
        if code not in seen_rr:
            seen_rr.add(code)
            dedup_rr.append((code, detail[:500]))

    if fails:
        return Eligibility(result="fail", reasons=fails, review_reasons=dedup_rr)
    if unknowns:
        return Eligibility(result="unknown", reasons=unknowns, review_reasons=dedup_rr)
    return Eligibility(result="pass", reasons=["eligible"], review_reasons=dedup_rr)


def score(
    opp: dict[str, Any],
    profile: dict[str, Any],
    intent: dict[str, Any],
    *,
    today: datetime.date,
) -> Score:
    """Compute weighted score in ``[0, 1]`` for an eligible opportunity."""
    reasons: list[str] = []

    # 1. Skills (0.35)
    opp_skills = {s.lower() for s in _parse_list(opp.get("skills_json") or opp.get("skills"))}
    prof_skills = {s.lower() for s in _parse_list(profile.get("skills_json") or profile.get("skills"))}
    if not opp_skills:
        s_skills = 0.5
    else:
        overlap = opp_skills & prof_skills
        s_skills = len(overlap) / len(opp_skills)
        if overlap:
            reasons.append(
                f"covers {len(overlap)}/{len(opp_skills)} listing skills: {', '.join(sorted(overlap)[:4])}"
            )

    # 2. Role keywords (0.20)
    role_kws = _parse_list(intent.get("role_keywords"))
    title = str(opp.get("title") or "")
    matched_kws: list[str] = []
    for kw in role_kws:
        if kw and re.search(r"\b" + re.escape(kw) + r"\b", title, re.IGNORECASE):
            matched_kws.append(kw)
    s_role = (len(matched_kws) / len(role_kws)) if role_kws else 0.0
    if matched_kws:
        reasons.append(f"title mentions {', '.join(repr(k) for k in matched_kws[:3])}")

    # 3. Seniority fit (0.15)
    opp_sen = (opp.get("seniority") or "unknown").lower()
    intent_sens = [s.lower() for s in _parse_list(intent.get("seniority_json") or intent.get("seniority"))]
    if opp_sen in intent_sens:
        s_sen = 1.0
    elif opp_sen in _SENIORITY_ORDER and any(
        abs(_SENIORITY_ORDER.index(opp_sen) - _SENIORITY_ORDER.index(is_)) == 1
        for is_ in intent_sens
        if is_ in _SENIORITY_ORDER
    ):
        s_sen = 0.5
    else:
        s_sen = 0.0

    # 4. Location fit (0.10)
    opp_countries = _parse_list(opp.get("countries_json") or opp.get("countries"))
    opp_locs = _parse_list(opp.get("location_norm"))
    loc_raw = (opp.get("location_raw") or "").strip()
    pref_locs_raw = _parse_list(intent.get("locations_json") or intent.get("locations")) + _parse_list(
        profile.get("preferred_locations")
    )
    pref_locs_norm = {_norm_place(x) for x in pref_locs_raw}
    opp_places_norm = {_norm_place(x) for x in opp_countries + opp_locs}
    if loc_raw:
        for tok in re.split(r"[,;/\-–]+", loc_raw):
            if tok.strip():
                opp_places_norm.add(_norm_place(tok.strip()))
    remote_scope = (opp.get("remote_scope") or "unknown").lower()
    if opp_places_norm & pref_locs_norm:
        s_loc = 1.0
    elif opp.get("remote_ok") and remote_scope == "worldwide":
        s_loc = 0.8
    else:
        s_loc = 0.5

    # 5. Deadline (0.10)
    dl_kind = (opp.get("deadline_kind") or "unknown").lower()
    dl_date = _parse_date(opp.get("deadline"))
    if dl_date is not None and dl_date >= today:
        days = (dl_date - today).days
        if days >= 7:
            s_dl = 1.0
        elif days >= 1:
            s_dl = 0.7
        else:
            s_dl = 0.5
        reasons.append(f"deadline {dl_date.isoformat()} ({days} days)")
    elif dl_kind == "rolling":
        s_dl = 0.6
    else:
        s_dl = 0.4

    # 6. Confidence (0.10)
    s_conf = max(0.0, min(1.0, float(opp.get("confidence") or 0.5)))

    breakdown = {
        "skills": round(W_SKILLS * s_skills, 4),
        "role_keywords": round(W_ROLE_KEYWORDS * s_role, 4),
        "seniority_fit": round(W_SENIORITY_FIT * s_sen, 4),
        "location_fit": round(W_LOCATION_FIT * s_loc, 4),
        "deadline": round(W_DEADLINE * s_dl, 4),
        "confidence": round(W_CONFIDENCE * s_conf, 4),
    }
    total = round(max(0.0, min(1.0, sum(breakdown.values()))), 3)
    return Score(value=total, breakdown=breakdown, reasons=reasons[:5])


def rank_profile_matches(rows: list[dict[str, Any]]) -> dict[int, int]:
    """Return ``{opportunity_id: ranked_position}`` for passing matches of one profile.

    Deduplicates by ``group_key`` (keeping the best-ranked copy; other copies
    are omitted from the returned mapping so they get ``ranked_position=None``).
    """
    passing = [
        r for r in rows
        if r.get("eligibility") == "pass" and r.get("score") is not None
    ]

    def _sort_key(r: dict[str, Any]):
        sc = float(r["score"])
        dl = str(r.get("deadline") or "9999-12-31")
        fs = str(r.get("first_seen_at") or "9999-12-31")
        oid = int(r["opportunity_id"])
        return (-sc, dl, fs, oid)

    ordered = sorted(passing, key=_sort_key)

    seen_groups: set[str] = set()
    winners: list[dict[str, Any]] = []
    for r in ordered:
        gk = r.get("group_key")
        if gk:
            if gk in seen_groups:
                continue
            seen_groups.add(gk)
        winners.append(r)

    return {int(r["opportunity_id"]): idx + 1 for idx, r in enumerate(winners)}


def decide(
    match: dict[str, Any],
    opp: dict[str, Any],
    profile: dict[str, Any],
    *,
    notify_threshold: float = 0.55,
    max_notify_per_run: int = 10,
    notified_so_far: int = 0,
    changed_fields: list[str] | None = None,
) -> tuple[str, str]:
    """Return ``(decision, reason)`` for one ``(match, opp, profile)``."""
    del profile  # reserved for future per-profile overrides
    elig = match.get("eligibility", "unknown")

    if elig == "fail":
        reasons = _parse_list(match.get("eligibility_reasons"))
        return "skip", (reasons[0] if reasons else "eligibility failed")

    if elig == "unknown":
        reasons = _parse_list(match.get("eligibility_reasons"))
        return "queue", ("; ".join(reasons) if reasons else "eligibility unknown")

    if opp.get("status") == "needs_review":
        return "queue", "listing needs review"

    # Non-primary copy of a group_key
    if match.get("ranked_position") is None and opp.get("group_key"):
        return "skip", f"grouped under {opp['group_key']}"

    # Back-off / no spam
    first_notified = match.get("first_notified_at")
    relevant_changes = [
        f for f in (changed_fields or [])
        if f in ("deadline", "location_raw", "location_norm", "apply_url")
    ]
    changed_note: str | None = None
    if first_notified:
        if relevant_changes:
            changed_note = f"changed: {', '.join(sorted(set(relevant_changes)))}"
        else:
            return "backed_off", f"already notified on {str(first_notified)[:10]}"

    score_val = float(match.get("score") or 0.0)
    if score_val < notify_threshold:
        return "skip", f"score {score_val:.2f} below threshold {notify_threshold:.2f}"

    if notified_so_far >= max_notify_per_run:
        return "queue", "digest cap reached"

    return "notify", (changed_note or f"score {score_val:.2f} >= {notify_threshold:.2f}")
