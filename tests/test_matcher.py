"""tests/test_matcher.py – unit tests for campusos.matcher (eligibility, score, rank)."""

from __future__ import annotations

import datetime as dt

from campusos.matcher import (
    SCORE_WEIGHTS,
    check_eligibility,
    rank_profile_matches,
    score,
)

TODAY = dt.date(2026, 11, 29)


def _profile(**overrides):
    p = {
        "id": 1,
        "label": "profile_a_tech",
        "education_level": "bachelor",
        "graduation_year": 2028,
        "experience_years": 0,
        "skills_json": '["Python","SQL","Git"]',
        "work_auth_json": '{"india":true,"singapore":"visa_needed","us":false,"remote":true}',
        "preferred_locations": '["India","Singapore","Remote"]',
    }
    p.update(overrides)
    return p


def _intent(**overrides):
    i = {
        "profile_id": 1,
        "role_keywords": '["software","backend","python"]',
        "seniority_json": '["intern"]',
        "locations_json": '["India","Singapore","Remote"]',
        "remote_ok": 1,
        "deadline_horizon_days": 90,
    }
    i.update(overrides)
    return i


def _opp(**overrides):
    o = {
        "id": 10,
        "title": "Software Engineer Intern",
        "company": "Acme",
        "status": "verified",
        "seniority": "intern",
        "min_education": "bachelor",
        "min_experience_yrs": 0,
        "grad_year_min": 2027,
        "grad_year_max": 2029,
        "countries_json": '["IN"]',
        "location_norm": '["Bengaluru"]',
        "location_raw": "Bengaluru, India",
        "remote_ok": 0,
        "remote_scope": "none",
        "remote_regions_json": "[]",
        "skills_json": '["Python","SQL"]',
        "work_auth_statement": "unknown",
        "deadline": "2026-12-20",
        "deadline_kind": "fixed",
        "confidence": 0.9,
        "removed_at": None,
    }
    o.update(overrides)
    return o


def test_eligibility_pass():
    res = check_eligibility(_opp(), _profile(), _intent(), today=TODAY)
    assert res.result == "pass"


def test_eligibility_seniority_fail_and_unknown():
    fail_res = check_eligibility(_opp(seniority="senior"), _profile(), _intent(), today=TODAY)
    assert fail_res.result == "fail"
    assert any("senior" in r for r in fail_res.reasons)

    unk_res = check_eligibility(_opp(seniority="unknown"), _profile(), _intent(), today=TODAY)
    assert unk_res.result == "unknown"
    assert any(rr[0] == "seniority_ambiguous" for rr in unk_res.review_reasons)


def test_eligibility_experience_plus_one_tolerance():
    # Profile has 0 yrs; min_experience_yrs=1.0 is within +1 tolerance -> pass
    ok_res = check_eligibility(_opp(min_experience_yrs=1.0), _profile(experience_years=0), _intent(), today=TODAY)
    assert ok_res.result == "pass"

    # min_experience_yrs=2.0 > 0+1 -> fail
    fail_res = check_eligibility(_opp(min_experience_yrs=2.0), _profile(experience_years=0), _intent(), today=TODAY)
    assert fail_res.result == "fail"


def test_eligibility_education_and_grad_window():
    edu_fail = check_eligibility(_opp(min_education="phd"), _profile(education_level="bachelor"), _intent(), today=TODAY)
    assert edu_fail.result == "fail"

    grad_fail = check_eligibility(_opp(grad_year_min=2025, grad_year_max=2026), _profile(graduation_year=2028), _intent(), today=TODAY)
    assert grad_fail.result == "fail"

    # Intern without grad window -> pass + review_reason
    no_win = check_eligibility(_opp(grad_year_min=None, grad_year_max=None), _profile(), _intent(), today=TODAY)
    assert no_win.result == "pass"
    assert any(rr[0] == "graduation_window_missing" for rr in no_win.review_reasons)


def test_eligibility_remote_us_only_fails_india_profile():
    opp = _opp(
        countries_json='["US"]',
        location_norm='[]',
        location_raw="Remote - US",
        remote_ok=1,
        remote_scope="region_limited",
        remote_regions_json='["US"]',
    )
    res = check_eligibility(opp, _profile(), _intent(), today=TODAY)
    assert res.result == "fail"
    assert any("Remote - US only" in r for r in res.reasons)


def test_eligibility_visa_needed_returns_unknown():
    opp = _opp(countries_json='["SG"]', location_norm='["Singapore"]', location_raw="Singapore")
    res = check_eligibility(opp, _profile(), _intent(), today=TODAY)
    assert res.result == "unknown"
    assert any(rr[0] == "work_auth_unclear" for rr in res.review_reasons)


def test_score_weights_and_determinism():
    assert round(sum(SCORE_WEIGHTS.values()), 6) == 1.0
    s1 = score(_opp(), _profile(), _intent(), today=TODAY)
    s2 = score(_opp(), _profile(), _intent(), today=TODAY)
    assert s1 == s2
    assert 0.0 <= s1.value <= 1.0
    assert len(s1.reasons) <= 5
    assert any("skills" in r for r in s1.reasons)
    # Profile has Python, SQL, Git; opp requires Python, SQL -> 2/2 = 1.0 listing coverage
    assert s1.breakdown["skills"] == round(SCORE_WEIGHTS["skills"] * 1.0, 4)


def test_score_neutral_skills_when_listing_has_none():
    s = score(_opp(skills_json="[]"), _profile(), _intent(), today=TODAY)
    assert s.breakdown["skills"] == round(SCORE_WEIGHTS["skills"] * 0.5, 4)
    assert not any("skills" in r for r in s.reasons)


def test_rank_stable_order_and_group_dedup():
    rows = [
        {"opportunity_id": 1, "eligibility": "pass", "score": 0.7, "deadline": "2026-12-20", "first_seen_at": "2026-11-01", "group_key": "acme:swe"},
        {"opportunity_id": 2, "eligibility": "pass", "score": 0.9, "deadline": "2026-12-25", "first_seen_at": "2026-11-02", "group_key": "acme:swe"},
        {"opportunity_id": 3, "eligibility": "pass", "score": 0.9, "deadline": "2026-12-10", "first_seen_at": "2026-11-03", "group_key": None},
        {"opportunity_id": 4, "eligibility": "fail", "score": None, "deadline": None, "first_seen_at": "2026-11-01", "group_key": None},
    ]
    pos = rank_profile_matches(rows)
    # opp 3 beats opp 2 on earlier deadline; opp 1 is deduped under acme:swe; opp 4 failed
    assert pos == {3: 1, 2: 2}
