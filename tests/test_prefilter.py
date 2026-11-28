"""
tests/test_prefilter.py – Contract and behavior tests for prefilter.py
"""

import json
import sqlite3
import pytest

from campusos.db import connect, init_db
from campusos.prefilter import Candidate, classify_title, candidates


def test_classify_title_rules():
    # Internships
    assert classify_title("Software Engineering Intern")["seniority"] == "intern"
    assert classify_title("Data Science Internship 2027")["seniority"] == "intern"
    assert classify_title("Backend Co-op")["seniority"] == "intern"
    assert classify_title("Coop Student")["seniority"] == "intern"

    # Word boundary: internal must not match intern
    assert classify_title("Internal Audit Associate")["seniority"] != "intern"
    assert classify_title("Internal Tools Engineer")["seniority"] != "intern"
    assert classify_title("Internet Marketing Specialist")["seniority"] != "intern"

    # New Grad
    assert classify_title("New Grad Software Engineer")["seniority"] == "new_grad"
    assert classify_title("Graduate Trainee - Analytics")["seniority"] == "new_grad"
    assert classify_title("University Grad Product Manager")["seniority"] == "new_grad"
    assert classify_title("Campus Analyst 2027")["seniority"] == "new_grad"

    # Entry
    assert classify_title("Junior Frontend Developer")["seniority"] == "entry"
    assert classify_title("Associate Data Analyst")["seniority"] == "entry"
    assert classify_title("Entry Level Quantitative Researcher")["seniority"] == "entry"
    assert classify_title("Software Engineer I")["seniority"] == "entry"

    # Mid
    assert classify_title("Software Engineer II")["seniority"] == "mid"
    assert classify_title("Mid-Level Product Designer")["seniority"] == "mid"

    # Senior
    assert classify_title("Senior Backend Engineer")["seniority"] == "senior"
    assert classify_title("Sr. Data Scientist")["seniority"] == "senior"
    assert classify_title("Staff Infrastructure Engineer")["seniority"] == "senior"
    assert classify_title("Principal Architect")["seniority"] == "senior"
    assert classify_title("Engineering Lead")["seniority"] == "senior"
    assert classify_title("Finance Manager")["seniority"] == "senior"
    assert classify_title("Software Engineer III")["seniority"] == "senior"

    # Unknown
    assert classify_title("Quantitative Researcher")["seniority"] == "unknown"


def _insert_opp(conn, opp_id, title, company, loc, content_hash, status="pending", remote_ok=0):
    conn.execute(
        """
        INSERT INTO opportunities (
            id, source_id, external_id, canonical_key, title, company,
            apply_url, location_raw, content_hash, status, remote_ok
        ) VALUES (?, 1, ?, ?, ?, ?, 'https://example.com/apply', ?, ?, ?, ?)
        """,
        (
            opp_id,
            f"ext_{opp_id}",
            f"key_{opp_id}",
            title,
            company,
            loc,
            content_hash,
            status,
            remote_ok,
        ),
    )


@pytest.fixture
def prefilter_db(tmp_path):
    conn = connect(str(tmp_path / "test_prefilter.db"))
    init_db(conn)
    yield conn
    conn.close()


def test_candidates_selection_and_profiles(prefilter_db):
    conn = prefilter_db

    # Insert fake corpus:
    # 1. Tech Intern in India -> matches Profile A
    _insert_opp(conn, 1, "Software Engineer Intern", "Stripe", "Bangalore, India", "hash1")
    # 2. Finance New Grad in Singapore -> matches Profile B
    _insert_opp(conn, 2, "Graduate Finance Associate", "Coinbase", "Singapore", "hash2")
    # 3. Senior Analytics Manager in India -> matches Profile C
    _insert_opp(conn, 3, "Senior Analytics Manager", "Groww", "India", "hash3")
    # 4. Tech Senior in US -> matches neither (Profile A wants intern; locations don't match)
    _insert_opp(conn, 4, "Senior Software Engineer", "Pinterest", "San Francisco, US", "hash4")
    # 5. Internal Audit Assistant (title has internal, not intern) -> should not match intern
    _insert_opp(conn, 5, "Internal Tools Developer", "Databricks", "India", "hash5")

    # Get profile IDs
    p_a = conn.execute("SELECT id FROM profile WHERE label='profile_a_tech'").fetchone()[0]
    p_b = conn.execute("SELECT id FROM profile WHERE label='profile_b_finance'").fetchone()[0]
    p_c = conn.execute("SELECT id FROM profile WHERE label='profile_c_analyst'").fetchone()[0]

    cand_a = candidates(conn, profile_id=p_a)
    cand_b = candidates(conn, profile_id=p_b)
    cand_c = candidates(conn, profile_id=p_c)

    ids_a = {c.opportunity_id for c in cand_a}
    ids_b = {c.opportunity_id for c in cand_b}
    ids_c = {c.opportunity_id for c in cand_c}

    # Profile A should have opp 1 ("Software Engineer Intern"), and opp 5 ("Internal Tools Developer" has keyword software? No, keyword is internal tools developer. Wait, does opp 5 match role keywords? "software","data","machine learning","backend","ML". "Internal Tools Developer" has none of those!)
    assert 1 in ids_a
    assert 2 not in ids_a
    assert 3 not in ids_a
    assert 4 not in ids_a

    # Profile B should have opp 2 ("Graduate Finance Associate" - finance, new_grad, Singapore)
    assert 2 in ids_b
    assert 1 not in ids_b
    assert 3 not in ids_b

    # Profile C should have opp 3 ("Senior Analytics Manager" - analytics, senior, India)
    assert 3 in ids_c
    assert 1 not in ids_c
    assert 2 not in ids_c

    # Union candidates across all profiles
    all_cands = candidates(conn, profile_id=None)
    all_ids = {c.opportunity_id for c in all_cands}
    assert 1 in all_ids
    assert 2 in all_ids
    assert 3 in all_ids


def test_candidates_skip_already_extracted_and_expired(prefilter_db):
    conn = prefilter_db
    _insert_opp(conn, 10, "Software Intern", "Stripe", "India", "hash10", status="pending")
    _insert_opp(conn, 11, "Data Intern", "Stripe", "India", "hash11", status="expired")

    p_a = conn.execute("SELECT id FROM profile WHERE label='profile_a_tech'").fetchone()[0]

    # Expired listing (11) must be skipped
    cands = candidates(conn, profile_id=p_a)
    assert {c.opportunity_id for c in cands} == {10}

    # Now simulate successful extraction for 10
    conn.execute(
        """
        INSERT INTO extractions (opportunity_id, content_hash, method, result_json, valid)
        VALUES (10, 'hash10', 'rules', '{}', 1)
        """
    )
    # Next call must skip 10
    cands_after = candidates(conn, profile_id=p_a)
    assert len(cands_after) == 0

    # If content_hash changes (job updated), it should be picked up again!
    conn.execute("UPDATE opportunities SET content_hash='hash10_updated' WHERE id=10")
    cands_updated = candidates(conn, profile_id=p_a)
    assert len(cands_updated) == 1
    assert cands_updated[0].opportunity_id == 10


def test_candidates_cap_respected(prefilter_db):
    conn = prefilter_db
    conn.execute("UPDATE settings SET value='2' WHERE key='max_extractions_per_run'")

    for i in range(1, 6):
        _insert_opp(conn, 100 + i, f"Software Intern {i}", "Stripe", "Remote", f"hash_{i}")

    p_a = conn.execute("SELECT id FROM profile WHERE label='profile_a_tech'").fetchone()[0]
    cands = candidates(conn, profile_id=p_a)
    assert len(cands) == 2
