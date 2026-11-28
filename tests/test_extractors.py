"""
tests/test_extractors.py – Unit tests for RulesExtractor, LLM provider model resolution,
and repo directory isolation.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from campusos.db import connect, init_db
from campusos.extractors import AnthropicProvider, OpenAICompatProvider, RulesExtractor
from campusos.gateway import Gateway
from tests.conftest import _REAL_REPO_ROOT, snapshot_dir


# ---------------------------------------------------------------------------
# 1. RulesExtractor grounded fields survive validate()
# ---------------------------------------------------------------------------

def test_rules_only_core_fields_survive_validation():
    """RulesExtractor must preserve grounded deadline, experience, education, and grad_year."""
    text = (
        "We are looking for a Software Engineer with 5+ years of experience. "
        "Bachelor's degree required. Candidates graduating in 2027 are encouraged to apply. "
        "Apply by 2027-02-10."
    )
    res = RulesExtractor.extract(text, title="Software Engineer", location_raw="Remote")

    assert res.min_experience_yrs == 5.0
    assert res.deadline == "2027-02-10"
    assert res.deadline_kind == "fixed"
    assert res.grad_year_min == 2027
    assert res.grad_year_max == 2027
    assert res.min_education == "bachelor"


# ---------------------------------------------------------------------------
# 2. Deadline phrase variants & conflict detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("phrase,expected_iso", [
    ("Applications close on 15 January 2027.", "2027-01-15"),
    ("This role closes on January 15, 2027.", "2027-01-15"),
    ("The deadline is Jan 15 2027.", "2027-01-15"),
    ("Please apply before 15 Jan 2027.", "2027-01-15"),
    ("Apply by 15th January 2027.", "2027-01-15"),
])
def test_rules_deadline_phrase_variants(phrase: str, expected_iso: str):
    res = RulesExtractor.extract(phrase, title="Data Intern")
    assert res.deadline == expected_iso
    assert res.deadline_kind == "fixed"


def test_rules_two_different_dates_record_conflict():
    text = "Apply before 15 Jan 2027. Note: applications close on 20 Jan 2027."
    res = RulesExtractor.extract(text, title="Data Intern")
    assert res.deadline is None
    assert "deadline_conflict" in res.evidence


# ---------------------------------------------------------------------------
# 3. False-positive reductions (experience proximity, education qualifiers, lowest degree)
# ---------------------------------------------------------------------------

def test_rules_experience_requires_nearby_experience_keyword():
    res = RulesExtractor.extract("Our company has 3 years of growth in fintech.", title="Analyst")
    assert res.min_experience_yrs is None


def test_rules_education_excludes_preferred_and_plus():
    for phrase in (
        "Master's degree preferred.",
        "Master's degree is a plus.",
        "PhD is nice to have.",
        "MBA desirable.",
    ):
        res = RulesExtractor.extract(phrase, title="Data Scientist")
        assert res.min_education == "unknown", f"Expected unknown for '{phrase}', got {res.min_education}"


def test_rules_education_x_or_y_keeps_lowest_level():
    res = RulesExtractor.extract("Bachelor's or Master's in Computer Science.", title="Engineer")
    assert res.min_education == "bachelor"

    res2 = RulesExtractor.extract("Bachelor's required. Master's preferred.", title="Engineer")
    assert res2.min_education == "bachelor"


# ---------------------------------------------------------------------------
# 4. Providers require settings.llm_model (no hard-coded defaults)
# ---------------------------------------------------------------------------

def test_providers_require_non_empty_model(tmp_path):
    db_path = str(tmp_path / "prov.db")
    conn = connect(db_path)
    init_db(conn)
    gw = Gateway(conn, mode="mock")

    # Empty llm_model in settings -> must raise ValueError
    with pytest.raises(ValueError, match="llm_model"):
        AnthropicProvider(gw)

    with pytest.raises(ValueError, match="llm_model"):
        OpenAICompatProvider(gw)

    # Configured settings.llm_model -> must be used automatically
    conn.execute("UPDATE settings SET value='custom-test-model' WHERE key='llm_model'")
    conn.commit()

    anth = AnthropicProvider(gw)
    oai = OpenAICompatProvider(gw)
    assert anth.model == "custom-test-model"
    assert oai.model == "custom-test-model"
    conn.close()


# ---------------------------------------------------------------------------
# 5. Repo data/ and traces/ directories remain untouched during the suite
# ---------------------------------------------------------------------------

def test_repo_data_and_traces_unchanged(repo_dirs_baseline):
    """Fail if any test wrote into the repository's real data/ or traces/ directories."""
    assert snapshot_dir(_REAL_REPO_ROOT / "data") == repo_dirs_baseline["data"]
    assert snapshot_dir(_REAL_REPO_ROOT / "traces") == repo_dirs_baseline["traces"]
