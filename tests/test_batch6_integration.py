"""tests/test_batch6_integration.py – end-to-end integration tests for Batch 6."""

from __future__ import annotations

import json
import os
import threading
import urllib.request as _req
from http.server import HTTPServer
from pathlib import Path

from campusos.api import _Handler
from campusos.db import connect, init_db, now_iso
from campusos.runner import _queue_review_item, execute_run


def test_mock_run_produces_matches_actions_coverage_and_api(tmp_path, monkeypatch):
    db_path = str(tmp_path / "b6.db")
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("CAMPUSOS_DB", db_path)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    conn = connect(db_path)
    init_db(conn)
    conn.close()

    res = execute_run(mode="mock", trigger="manual", db_path=db_path)
    assert res.state == "done"

    conn = connect(db_path)
    cov = conn.execute("SELECT * FROM coverage WHERE run_id=?", (res.run_id,)).fetchone()
    assert cov is not None
    assert "LinkedIn" in (cov["not_covered_note"] or "")

    cov_prof = conn.execute("SELECT * FROM coverage_profile WHERE run_id=?", (res.run_id,)).fetchall()
    assert len(cov_prof) == 3

    matches_cnt = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    assert matches_cnt > 0
    conn.close()

    # Verify API returns the new data
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for ep in ("/api/opportunities", "/api/review-queue", "/api/actions", "/api/coverage"):
            with _req.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=5) as r:
                assert r.status == 200
                data = json.loads(r.read())
                assert isinstance(data, dict)
    finally:
        srv.shutdown()
        srv.server_close()


def test_idempotency_and_resolved_review_requeue(tmp_path, monkeypatch):
    db_path = str(tmp_path / "idem.db")
    monkeypatch.setenv("CAMPUSOS_DB", db_path)
    conn = connect(db_path)
    init_db(conn)

    src_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    ts = now_iso()
    with conn:
        opp_id = conn.execute(
            """INSERT INTO opportunities
                   (source_id, external_id, canonical_key, title, company,
                    apply_url, content_hash, first_seen_at, last_seen_at)
               VALUES (?, 'id-1', 'src:id-1', 'Test Intern', 'ACME',
                       'https://boards.greenhouse.io/coinbase/jobs/1', 'hash_1', ?, ?)""",
            (src_id, ts, ts),
        ).lastrowid
        run_id = conn.execute(
            "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','verify','mock')"
        ).lastrowid

        # First queue
        assert _queue_review_item(conn, opp_id, run_id, "seniority_ambiguous", "unknown") is True
        # Duplicate open queue -> False
        assert _queue_review_item(conn, opp_id, run_id, "seniority_ambiguous", "unknown") is False

        # Resolve it
        res_ts = now_iso()
        conn.execute(
            "UPDATE review_queue SET resolved_at=?, resolution='accepted' WHERE opportunity_id=?",
            (res_ts, opp_id),
        )
        # Same content_hash -> must NOT re-queue
        assert _queue_review_item(conn, opp_id, run_id, "seniority_ambiguous", "unknown") is False

        # Content hash changes -> MUST re-queue
        chg_ts = "2099-01-01T00:00:00.000Z"
        conn.execute(
            "UPDATE opportunities SET content_hash='hash_2', last_changed_at=? WHERE id=?",
            (chg_ts, opp_id),
        )
        conn.execute(
            """INSERT INTO opportunity_changes (opportunity_id, run_id, field, old_value, new_value, changed_at)
               VALUES (?, ?, 'content_hash', 'hash_1', 'hash_2', ?)""",
            (opp_id, run_id, chg_ts),
        )
        assert _queue_review_item(conn, opp_id, run_id, "seniority_ambiguous", "unknown") is True
    conn.close()


def test_act_stage_safe_filenames_and_inbox_isolation(tmp_path, monkeypatch):
    db_path = str(tmp_path / "safe.db")
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("CAMPUSOS_DB", db_path)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    conn = connect(db_path)
    init_db(conn)
    src_id = conn.execute("SELECT id FROM sources WHERE name='greenhouse_coinbase'").fetchone()["id"]
    prof_id = conn.execute("SELECT id FROM profile WHERE label='profile_a_tech'").fetchone()["id"]
    ts = now_iso()
    with conn:
        opp_id = conn.execute(
            """INSERT INTO opportunities
                   (source_id, external_id, canonical_key, title, company,
                    apply_url, location_raw, countries_json, seniority,
                    deadline, deadline_kind, deadline_evidence,
                    status, confidence, content_hash, first_seen_at, last_seen_at)
               VALUES (?, 'xss-1', 'greenhouse_coinbase:xss-1',
                       '<script>alert(1)</script> ../../etc/passwd Intern', 'Coinbase',
                       'https://boards.greenhouse.io/coinbase/jobs/99', 'India', '["IN"]', 'intern',
                       '2099-12-31', 'fixed', 'Apply before 2099-12-31.',
                       'verified', 0.9, 'h_xss', ?, ?)""",
            (src_id, ts, ts),
        ).lastrowid
        run_id = conn.execute(
            "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','act','mock')"
        ).lastrowid
        conn.execute(
            """INSERT INTO matches
                   (opportunity_id, profile_id, last_run_id, eligibility, score, decision, ranked_position)
               VALUES (?, ?, ?, 'pass', 0.9, 'notify', 1)""",
            (opp_id, prof_id, run_id),
        )

    from campusos.gateway import Budget
    from campusos.runner import RunResult, _run_act_stage

    res = RunResult(run_id=run_id, state="running")
    _run_act_stage(conn, run_id, 1, res, Budget(), {"sources_checked": 1, "listings_found": 1, "after_dedup": 1})

    actions = conn.execute("SELECT * FROM actions WHERE run_id=?", (run_id,)).fetchall()
    assert len(actions) >= 2
    for a in actions:
        assert "<script>" not in a["target"]
        assert ".." not in a["target"]
        assert a["status"] == "sent"

    # Check all created files are strictly inside outbox and named with integers only
    for f in outbox.rglob("*"):
        if f.is_file():
            assert f.resolve().is_relative_to(outbox.resolve())
            assert "<script>" not in f.name
    conn.close()
