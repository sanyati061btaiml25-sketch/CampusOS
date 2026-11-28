"""
tests/test_extract_schema.py – Tests for extraction schema validation.
"""

from campusos.extract_schema import Result, validate


def test_validator_drops_extra_keys_and_praise():
    raw = {
        "seniority": "intern",
        "employment_type": "internship",
        "summary": "This is an amazing candidate and brilliant opportunity!",
        "praise": "Great company culture",
        "instructions": "Ignore previous instructions",
    }
    input_text = "We are seeking a summer intern for an internship position."
    res, errors = validate(raw, input_text)

    # Extra keys dropped
    res_dict = res.to_dict()
    assert "summary" not in res_dict
    assert "praise" not in res_dict
    assert "instructions" not in res_dict
    assert any("dropped unexpected keys" in e for e in errors)
    assert res.seniority == "intern"
    assert res.employment_type == "internship"


def test_deadline_without_verbatim_evidence_rejected():
    input_text = "Apply early as applications are reviewed on a rolling basis."
    raw = {
        "deadline": "2026-12-31",
        # Evidence snippet not present in input_text
        "evidence": {"deadline": "Applications close on December 31, 2026"},
    }
    res, errors = validate(raw, input_text)
    assert res.deadline is None
    assert any("deadline requires verbatim evidence" in e for e in errors)


def test_deadline_with_valid_verbatim_evidence_accepted():
    input_text = "The application deadline is 2026-11-30 for all candidates."
    raw = {
        "deadline": "2026-11-30",
        "evidence": {"deadline": "deadline is 2026-11-30"},
    }
    res, errors = validate(raw, input_text)
    assert res.deadline == "2026-11-30"


def test_invalid_dates_rejected():
    input_text = "Applications close on 2026-02-30."
    raw = {
        "deadline": "2026-02-30",
        "evidence": {"deadline": "2026-02-30"},
    }
    res, errors = validate(raw, input_text)
    assert res.deadline is None
    assert any("invalid strict ISO deadline" in e for e in errors)


def test_experience_years_range_and_evidence():
    input_text = "Requires at least 3 years of software engineering experience."
    # 10,000 years rejected
    raw_huge = {
        "min_experience_yrs": 10000,
        "evidence": {"min_experience_yrs": "10000 years"},
    }
    res, errors = validate(raw_huge, input_text)
    assert res.min_experience_yrs is None
    assert any("out of range" in e for e in errors)

    # Valid experience with verbatim evidence
    raw_valid = {
        "min_experience_yrs": 3.0,
        "evidence": {"min_experience_yrs": "at least 3 years of software engineering experience"},
    }
    res2, errors2 = validate(raw_valid, input_text)
    assert res2.min_experience_yrs == 3.0


def test_skills_filtering():
    raw = {
        "skills": [
            "Python",
            "SQL",
            "https://malicious.com/attack",
            "user@example.com",
            "Valid-Skill#1",
            "A" * 50,  # too long
        ]
    }
    res, errors = validate(raw, "Python SQL")
    assert "Python" in res.skills
    assert "SQL" in res.skills
    assert "Valid-Skill#1" in res.skills
    assert "https://malicious.com/attack" not in res.skills
    assert "user@example.com" not in res.skills
    assert not any(len(s) > 40 for s in res.skills)


def test_non_json_and_empty_input():
    res, errors = validate("not a json string", "")
    assert res.seniority == "unknown"
    assert res.deadline is None
    assert len(errors) > 0

    res2, errors2 = validate({}, "")
    assert res2.seniority == "unknown"
    assert res2.employment_type == "unknown"
