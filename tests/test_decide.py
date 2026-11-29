"""tests/test_decide.py – unit tests for campusos.matcher.decide."""

from __future__ import annotations

from campusos.matcher import decide


def _opp(**overrides):
    o = {"id": 1, "status": "verified", "group_key": None, "content_hash": "h1"}
    o.update(overrides)
    return o


def _match(**overrides):
    m = {
        "eligibility": "pass",
        "eligibility_reasons": '["eligible"]',
        "score": 0.75,
        "ranked_position": 1,
        "first_notified_at": None,
        "evaluated_hash": "h1",
    }
    m.update(overrides)
    return m


def test_decide_notify_and_skip_and_queue():
    d1, _ = decide(_match(score=0.75), _opp(), {}, notify_threshold=0.55)
    assert d1 == "notify"

    d2, r2 = decide(_match(score=0.41), _opp(), {}, notify_threshold=0.55)
    assert d2 == "skip"
    assert "below threshold" in r2

    d3, _ = decide(_match(eligibility="fail", eligibility_reasons='["too senior"]'), _opp(), {})
    assert d3 == "skip"

    d4, _ = decide(_match(eligibility="unknown", eligibility_reasons='["seniority is unknown"]'), _opp(), {})
    assert d4 == "queue"

    d5, _ = decide(_match(), _opp(status="needs_review"), {})
    assert d5 == "queue"


def test_decide_backoff_and_renotify_on_change():
    m = _match(first_notified_at="2026-11-20T00:00:00Z")
    d_back, r_back = decide(m, _opp(), {}, changed_fields=[])
    assert d_back == "backed_off"
    assert "2026-11-20" in r_back

    d_chg, r_chg = decide(m, _opp(), {}, changed_fields=["deadline"])
    assert d_chg == "notify"
    assert "changed: deadline" in r_chg


def test_decide_cap_queues_overflow():
    d, r = decide(_match(score=0.9), _opp(), {}, max_notify_per_run=10, notified_so_far=10)
    assert d == "queue"
    assert "cap" in r.lower()
