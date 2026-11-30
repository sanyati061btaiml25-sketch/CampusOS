"""Tests for daemon --interval/--sources, seniority-from-experience, and link_check."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import campusos.daemon as daemon_mod
from campusos.db import connect, init_db
from campusos.gateway import Budget, FetchResult, Gateway
from campusos.runner import RunResult, _run_link_check_stage, execute_run


def test_daemon_interval_and_sources_cli(monkeypatch):
    captured: dict = {}

    def fake_run_daemon(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(daemon_mod, "run_daemon", fake_run_daemon)
    monkeypatch.setattr(
        "sys.argv",
        ["campusos.daemon", "--interval", "45", "--sources", "greenhouse_stripe,lever_meesho"],
    )
    daemon_mod.main()
    assert captured["mode"] == "live"
    assert captured["interval_s"] == 45
    assert captured["sources"] == ["greenhouse_stripe", "lever_meesho"]
    assert captured["demo"] is False


def test_execute_run_restricts_sources(tmp_path: Path):
    db_file = tmp_path / "sources_filter.db"
    res = execute_run(
        db_path=db_file,
        trigger="manual",
        mode="mock",
        sources=["greenhouse_stripe"],
    )
    assert res.state == "done"
    assert res.sources_checked == 1
    conn = connect(db_file)
    row = conn.execute(
        "SELECT result_summary FROM events WHERE run_id=? AND stage='plan' AND type='stage_end'",
        (res.run_id,),
    ).fetchone()
    conn.close()
    assert row is not None
    assert "greenhouse_stripe" in row["result_summary"]


def _seed_notify_opp(conn, apply_url: str) -> tuple[int, int]:
    src_id = conn.execute("SELECT id FROM sources WHERE name='greenhouse_stripe'").fetchone()["id"]
    prof_id = conn.execute("SELECT id FROM profile WHERE label='profile_a_tech'").fetchone()["id"]
    run_id = conn.execute(
        "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','decide','live')"
    ).lastrowid
    opp_id = conn.execute(
        """INSERT INTO opportunities (
               source_id, external_id, canonical_key, title, company, apply_url, status, content_hash
           ) VALUES (?, 'ext-1', 'greenhouse_stripe:ext-1', 'SWE', 'Stripe', ?, 'verified', 'h1')""",
        (src_id, apply_url),
    ).lastrowid
    conn.execute(
        """INSERT INTO matches (opportunity_id, profile_id, last_run_id, eligibility, score, decision)
           VALUES (?, ?, ?, 'pass', 0.9, 'notify')""",
        (opp_id, prof_id, run_id),
    )
    conn.commit()
    return int(run_id), int(opp_id)


def test_link_check_404_moves_to_queue_and_adds_review(tmp_path: Path):
    db_file = tmp_path / "link404.db"
    conn = connect(db_file)
    init_db(conn)
    run_id, opp_id = _seed_notify_opp(conn, "https://stripe.com/jobs/missing-404")

    budget = Budget(max_requests=10, max_seconds=60)
    gw = Gateway(conn, mode="live", budget=budget, run_id=run_id)
    gw._raw_root = tmp_path / "raw"

    with patch.object(gw, "check_link", return_value=FetchResult(status="error", http_status=404, error_detail="HTTP 404")):
        res = RunResult(run_id=run_id, state="running")
        _run_link_check_stage(conn, gw, run_id, 0, res, budget, candidate_ids={opp_id})

    m = conn.execute("SELECT decision FROM matches WHERE opportunity_id=?", (opp_id,)).fetchone()
    rq = conn.execute("SELECT reason FROM review_queue WHERE opportunity_id=?", (opp_id,)).fetchone()
    ev = conn.execute("SELECT kind, snippet FROM evidence WHERE opportunity_id=? AND kind='link_check'", (opp_id,)).fetchone()
    conn.close()

    assert m["decision"] == "queue"
    assert rq["reason"] == "link_broken"
    assert "404" in ev["snippet"]


def test_link_check_200_ok_and_mock_skips_fetch(tmp_path: Path):
    db_file = tmp_path / "link200.db"
    conn = connect(db_file)
    init_db(conn)
    run_id, opp_id = _seed_notify_opp(conn, "https://stripe.com/jobs/ok-200")

    budget = Budget(max_requests=10, max_seconds=60)
    gw = Gateway(conn, mode="live", budget=budget, run_id=run_id)
    gw._raw_root = tmp_path / "raw"

    with patch.object(gw, "check_link", return_value=FetchResult(status="ok", http_status=200)):
        res = RunResult(run_id=run_id, state="running")
        _run_link_check_stage(conn, gw, run_id, 0, res, budget, candidate_ids={opp_id})

    m = conn.execute("SELECT decision FROM matches WHERE opportunity_id=?", (opp_id,)).fetchone()
    ev = conn.execute("SELECT kind, snippet FROM evidence WHERE opportunity_id=? AND kind='link_check'", (opp_id,)).fetchone()
    assert m["decision"] == "notify"
    assert "200 OK" in ev["snippet"]

    # Mock mode skips fetch entirely
    gw_mock = Gateway(conn, mode="mock", budget=budget, run_id=run_id)
    with patch.object(gw_mock, "check_link") as mock_chk:
        res_mock = RunResult(run_id=run_id, state="running")
        _run_link_check_stage(conn, gw_mock, run_id, 0, res_mock, budget, candidate_ids={opp_id})
        mock_chk.assert_not_called()
    conn.close()


def test_link_check_replay_uses_cache(tmp_path: Path):
    db_file = tmp_path / "link_replay.db"
    conn = connect(db_file)
    init_db(conn)
    budget = Budget(max_requests=10, max_seconds=60)
    raw_dir = tmp_path / "raw" / "run_99"
    raw_dir.mkdir(parents=True)
    url = "https://stripe.com/jobs/cached"
    (raw_dir / "link_checks.json").write_text(
        json.dumps({url: {"status": "error", "http_status": 410, "error_detail": "HTTP 410"}}),
        encoding="utf-8",
    )
    gw = Gateway(conn, mode="replay", budget=budget, run_id=100, replay_run=99)
    gw._raw_root = tmp_path / "raw"
    res = gw.check_link(url, timeout=10)
    conn.close()
    assert res.status == "error"
    assert res.http_status == 410
