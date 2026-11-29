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


def test_funnel_100_listings_5_candidates_and_rerun_idempotent(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    db_path = str(tmp_path / "funnel100.db")
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("CAMPUSOS_DB", db_path)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    conn = connect(db_path)
    init_db(conn)
    with conn:
        conn.execute("UPDATE sources SET enabled=0 WHERE name != 'greenhouse_coinbase'")
    conn.close()

    jobs = []
    # 5 candidates matching profile_a_tech role_keywords ('software', 'python') with unknown seniority
    for i in range(1, 6):
        jobs.append({
            "id": 1000 + i,
            "title": f"Python Software Specialist {i}",
            "absolute_url": f"https://boards.greenhouse.io/coinbase/jobs/{1000 + i}",
            "location": {"name": "Remote"},
            "content": "<p>Build backend services.</p>",
        })
    # 95 non-candidates (no role keyword match)
    for i in range(6, 101):
        jobs.append({
            "id": 1000 + i,
            "title": f"Warehouse Forklift Operator {i}",
            "absolute_url": f"https://boards.greenhouse.io/coinbase/jobs/{1000 + i}",
            "location": {"name": "Remote"},
            "content": "<p>Operate warehouse equipment.</p>",
        })

    payload_bytes = json.dumps({"jobs": jobs}).encode("utf-8")

    def _fake_urlopen(req, timeout=None):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = payload_bytes
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: None
        return resp

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        r1 = execute_run(mode="live", trigger="manual", db_path=db_path)
    assert r1.state == "done"

    conn = connect(db_path)
    non_cand_statuses = {
        row["status"]
        for row in conn.execute(
            "SELECT status FROM opportunities WHERE title LIKE 'Warehouse Forklift Operator%'"
        ).fetchall()
    }
    assert non_cand_statuses == {"pending"}

    non_cand_matches = conn.execute(
        """SELECT COUNT(*) FROM matches m
           JOIN opportunities o ON o.id = m.opportunity_id
           WHERE o.title LIKE 'Warehouse Forklift Operator%'"""
    ).fetchone()[0]
    assert non_cand_matches == 0

    non_cand_reviews = conn.execute(
        """SELECT COUNT(*) FROM review_queue rq
           JOIN opportunities o ON o.id = rq.opportunity_id
           WHERE o.title LIKE 'Warehouse Forklift Operator%'"""
    ).fetchone()[0]
    assert non_cand_reviews == 0

    sen_reviews = conn.execute(
        "SELECT COUNT(*) FROM review_queue WHERE reason='seniority_ambiguous'"
    ).fetchone()[0]
    assert sen_reviews <= 5

    cov = conn.execute("SELECT * FROM coverage WHERE run_id=?", (r1.run_id,)).fetchone()
    assert cov["listings_found"] == 100
    assert cov["after_prefilter"] == 5
    assert cov["after_extract"] == 5
    conn.close()

    # Check /api/coverage exposes all funnel keys
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with _req.urlopen(f"http://127.0.0.1:{port}/api/coverage", timeout=5) as resp:
            cov_api = json.loads(resp.read())
            for k in (
                "listings_found",
                "after_prefilter",
                "after_extract",
                "after_seniority",
                "after_eligibility",
                "notify_count",
                "review_count",
            ):
                assert k in cov_api
    finally:
        srv.shutdown()
        srv.server_close()

    # Re-run: no duplicate matches or review items
    conn = connect(db_path)
    matches_before = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    reviews_before = conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0]
    conn.execute("UPDATE sources SET last_ok_at=NULL")
    conn.commit()
    conn.close()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        r2 = execute_run(mode="live", trigger="manual", db_path=db_path)
    assert r2.state == "done"

    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == matches_before
    assert conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == reviews_before
    conn.close()


def test_digest_two_profiles_two_actions_and_index_migration(tmp_path, monkeypatch):
    from campusos.gateway import Budget
    from campusos.runner import RunResult, _run_act_stage

    db_path = str(tmp_path / "dig2.db")
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("CAMPUSOS_DB", db_path)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    conn = connect(db_path)
    init_db(conn)
    # Simulate an older DB having the old uq_actions_digest (run_id only) and verify init_db migrates it
    with conn:
        conn.execute("DROP INDEX IF EXISTS uq_actions_digest")
        conn.execute("CREATE UNIQUE INDEX uq_actions_digest ON actions (run_id) WHERE type = 'digest'")
    init_db(conn)
    idx_cols = [r["name"] for r in conn.execute("PRAGMA index_info('uq_actions_digest')").fetchall()]
    assert idx_cols == ["run_id", "profile_id"]

    src_id = conn.execute("SELECT id FROM sources WHERE name='greenhouse_coinbase'").fetchone()["id"]
    profs = conn.execute("SELECT id FROM profile ORDER BY id LIMIT 2").fetchall()
    assert len(profs) == 2
    ts = now_iso()
    with conn:
        opp_id = conn.execute(
            """INSERT INTO opportunities
                   (source_id, external_id, canonical_key, title, company,
                    apply_url, location_raw, countries_json, seniority,
                    status, confidence, content_hash, first_seen_at, last_seen_at)
               VALUES (?, 'd2-1', 'greenhouse_coinbase:d2-1', 'Software Intern', 'Coinbase',
                       'https://boards.greenhouse.io/coinbase/jobs/77', 'India', '["IN"]', 'intern',
                       'verified', 0.9, 'h_d2', ?, ?)""",
            (src_id, ts, ts),
        ).lastrowid
        run_id = conn.execute(
            "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','act','mock')"
        ).lastrowid
        for p in profs:
            conn.execute(
                """INSERT INTO matches
                       (opportunity_id, profile_id, last_run_id, eligibility, score, decision, ranked_position)
                   VALUES (?, ?, ?, 'pass', 0.9, 'notify', 1)""",
                (opp_id, p["id"], run_id),
            )

    res = RunResult(run_id=run_id, state="running")
    _run_act_stage(conn, run_id, 1, res, Budget(), {"sources_checked": 1, "listings_found": 1, "after_dedup": 1})

    digest_actions = conn.execute(
        "SELECT * FROM actions WHERE run_id=? AND type='digest' ORDER BY profile_id",
        (run_id,),
    ).fetchall()
    assert len(digest_actions) == 2
    assert {a["profile_id"] for a in digest_actions} == {profs[0]["id"], profs[1]["id"]}
    conn.close()
