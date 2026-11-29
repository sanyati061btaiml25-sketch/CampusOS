"""tests/test_verifier.py – unit tests for campusos.verifier."""

from __future__ import annotations

import datetime as dt

from campusos.verifier import SCAM_SIGNAL_PHRASES, verify

TODAY = dt.date(2026, 11, 29)


def _base_opp(**overrides):
    opp = {
        "id": 1,
        "title": "Software Engineer Intern",
        "company": "Coinbase",
        "apply_url": "https://boards.greenhouse.io/coinbase/jobs/1",
        "location_raw": "Remote - India",
        "seniority": "intern",
        "deadline": None,
        "deadline_kind": "unknown",
        "deadline_evidence": None,
        "work_auth_statement": "unknown",
        "flags": "[]",
        "removed_at": None,
    }
    opp.update(overrides)
    return opp


def test_deadline_with_matching_evidence_verified():
    opp = _base_opp(
        deadline="2026-12-15",
        deadline_kind="fixed",
        deadline_evidence="Applications close on December 15, 2026.",
    )
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "verified"
    assert "deadline_unverified" not in res.flags
    assert res.confidence >= 0.85


def test_deadline_without_evidence_flagged():
    opp = _base_opp(
        deadline="2026-12-15",
        deadline_kind="fixed",
        deadline_evidence="",
    )
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "needs_review"
    assert "deadline_unverified" in res.flags
    assert any(r[0] == "deadline_missing" for r in res.review_reasons)


def test_deadline_passed_expires():
    opp = _base_opp(
        deadline="2026-11-01",
        deadline_kind="fixed",
        deadline_evidence="Apply by 2026-11-01.",
    )
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "expired"
    assert "deadline_passed" in res.flags


def test_deadline_conflict_needs_review():
    opp = _base_opp(deadline="2026-12-15", deadline_kind="fixed")
    ev = [{"kind": "conflict", "snippet": "2026-12-15 vs 2026-12-20"}]
    res = verify(opp, today=TODAY, evidence_rows=ev)
    assert res.status == "needs_review"
    assert "conflict_deadline" in res.flags
    assert any(r[0] == "conflict" for r in res.review_reasons)


def test_domain_mismatch_needs_review():
    opp = _base_opp(flags='["domain_mismatch"]', apply_url="https://evil.example.com/job")
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "needs_review"
    assert "domain_mismatch" in res.flags
    assert any(r[0] == "domain_mismatch" for r in res.review_reasons)
    assert any(e["kind"] == "domain_check" for e in res.evidence)


def test_scam_two_signals_flagged():
    assert len(SCAM_SIGNAL_PHRASES) >= 2
    opp = _base_opp(
        sanitized_text="You must pay a registration fee to apply. Contact us on Telegram to proceed."
    )
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "needs_review"
    assert "possible_scam" in res.flags
    assert any(r[0] == "possible_scam" for r in res.review_reasons)
    assert any(e["kind"] == "scam_flag" for e in res.evidence)


def test_scam_one_signal_not_flagged_but_lowers_confidence():
    clean = verify(_base_opp(sanitized_text="Standard engineering internship."), today=TODAY, evidence_rows=[])
    one_sig = verify(_base_opp(sanitized_text="Please message us on Telegram for details."), today=TODAY, evidence_rows=[])
    assert one_sig.status == "verified"
    assert "possible_scam" not in one_sig.flags
    assert one_sig.confidence < clean.confidence


def test_benign_article_about_scams_not_flagged():
    opp = _base_opp(
        sanitized_text=(
            "Beware of job scams: never pay a fee or registration fee to apply. "
            "Fraudulent recruiters often ask candidates to move to Telegram or promise guaranteed income."
        )
    )
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "verified"
    assert "possible_scam" not in res.flags


def test_hidden_content_informational_only():
    opp = _base_opp(findings_json='[{"kind":"hidden_element","detail":"display:none"}]')
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert "hidden_content" in res.flags
    assert res.status == "verified"


def test_removed_at_expires():
    opp = _base_opp(removed_at="2026-11-28T00:00:00Z")
    res = verify(opp, today=TODAY, evidence_rows=[])
    assert res.status == "expired"
