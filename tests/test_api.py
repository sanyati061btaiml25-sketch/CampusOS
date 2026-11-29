"""
tests/test_api.py – Contract-shape and behaviour tests for campusos/api.py.

Covers 13 test categories from the v1 API contract:
  1.  List response shape (items + total + legacy key)
  2.  GET /api/events default to latest run; empty DB → []
  3.  GET /api/status – daemon.alive, kill_switch field
  4.  POST /api/kill-switch – on/value/missing/bad values
  5.  POST /api/runs/request – 202, 409 running, 409 kill-switch
  6.  POST /api/review/<id> – 200/409/404/400
  7.  PUT /api/profiles/<id> – valid persist / unknown field / bad enum / too-long / label unchanged
  8.  PUT /api/profiles/<id>/search-intent – validation, confirmed_at stamp, 404 no intent
  9.  POST /api/import – 202/413/400 / opportunities count unchanged
  10. GET /api/actions/<id>/file – 200 / traversal→403 / symlink→403 / missing→404
  11. GET /api/trap-pack – absent→404 / valid→200 / broken JSON→500
  12. Cross-cutting: missing Content-Type→415 / body>1MB→413 / OPTIONS→204 /
      settings never expose key/secret/token/password
  13. GET query_only – write through GET fails (OperationalError caught → 500)
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request as _req
from http.server import HTTPServer
from pathlib import Path

import pytest

from campusos.api import _Handler
from campusos.db import connect, init_db, now_iso
from campusos.seed import _seed


# ---------------------------------------------------------------------------
# Shared server fixture
# ---------------------------------------------------------------------------


@pytest.fixture()
def seeded_db(tmp_path):
    """Initialise + seed a demo DB and set CAMPUSOS_DB."""
    db_path = str(tmp_path / "api_test.db")
    conn = connect(db_path)
    _seed(conn, verbose=False)
    conn.close()
    os.environ["CAMPUSOS_DB"] = db_path
    yield db_path
    os.environ.pop("CAMPUSOS_DB", None)


@pytest.fixture()
def empty_db(tmp_path):
    """An initialised but un-seeded DB."""
    db_path = str(tmp_path / "api_empty.db")
    conn = connect(db_path)
    init_db(conn)
    conn.close()
    os.environ["CAMPUSOS_DB"] = db_path
    yield db_path
    os.environ.pop("CAMPUSOS_DB", None)


@pytest.fixture()
def srv(seeded_db):
    """Spin up a test API server and yield (base_url, db_path)."""
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}", seeded_db
    server.shutdown()
    server.server_close()


@pytest.fixture()
def empty_srv(empty_db):
    """Test API server backed by an empty DB."""
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}", empty_db
    server.shutdown()
    server.server_close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get(url: str) -> tuple[int, dict]:
    try:
        with _req.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _post(url: str, body: dict | list | None = None, *, ct: str = "application/json") -> tuple[int, dict]:
    data = json.dumps(body or {}).encode()
    request = _req.Request(url, data=data, method="POST", headers={"Content-Type": ct})
    try:
        with _req.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _put(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body).encode()
    request = _req.Request(url, data=data, method="PUT", headers={"Content-Type": "application/json"})
    try:
        with _req.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _options(url: str) -> int:
    request = _req.Request(url, method="OPTIONS")
    with _req.urlopen(request, timeout=5) as r:
        return r.status


# ---------------------------------------------------------------------------
# 1. List response shape
# ---------------------------------------------------------------------------


def test_runs_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/runs")
    assert status == 200
    assert "items" in data
    assert "total" in data
    assert "runs" in data            # legacy key
    assert isinstance(data["items"], list)
    assert data["runs"] == data["items"]
    assert data["total"] >= len(data["items"])


def test_opportunities_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/opportunities")
    assert status == 200
    assert "items" in data
    assert "total" in data
    assert "opportunities" in data   # legacy key
    # each opportunity must have a nested 'source' object
    for opp in data["items"]:
        assert "source" in opp
        assert "name" in opp["source"]


def test_sources_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/sources")
    assert status == 200
    assert "items" in data and "sources" in data


def test_profiles_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/profiles")
    assert status == 200
    assert "items" in data and "profiles" in data


def test_actions_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/actions")
    assert status == 200
    assert "items" in data and "actions" in data


def test_review_queue_list_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/review-queue")
    assert status == 200
    assert "items" in data


# ---------------------------------------------------------------------------
# 2. GET /api/events default to latest run; empty DB → []
# ---------------------------------------------------------------------------


def test_events_defaults_to_latest_run(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/events")
    assert status == 200
    assert "items" in data
    assert "run_id" in data


def test_events_empty_db_returns_empty_list(empty_srv):
    base, _ = empty_srv
    status, data = _get(f"{base}/api/events")
    assert status == 200
    assert data["items"] == []
    assert data["run_id"] is None


# ---------------------------------------------------------------------------
# 3. GET /api/status
# ---------------------------------------------------------------------------


def test_status_shape(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/status")
    assert status == 200
    assert "daemon" in data
    assert "kill_switch" in data
    assert "alive" in data["daemon"]


def test_status_daemon_not_alive_without_heartbeat(srv):
    base, _ = srv
    # No daemon heartbeat was written, so daemon.alive must be False
    _, data = _get(f"{base}/api/status")
    assert data["daemon"]["alive"] is False


def test_status_kill_switch_true_when_file_exists(srv, tmp_path):
    base, db_path = srv
    # Write the KILL_FILE
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.parent.mkdir(parents=True, exist_ok=True)
    kill_path.touch()
    try:
        _, data = _get(f"{base}/api/status")
        assert data["kill_switch"] is True
    finally:
        kill_path.unlink(missing_ok=True)


def test_status_and_run_detail_budget_caps_with_run(srv):
    base, db_path = srv
    conn = connect(db_path)
    with conn:
        run_id = conn.execute(
            """INSERT INTO runs (trigger, state, stage, mode, budget_json, used_requests, used_tokens, used_usd)
               VALUES ('manual', 'done', 'done', 'mock', ?, 3, 1200, 0.02)""",
            (json.dumps({
                "max_requests": 150,
                "max_tokens": 40000,
                "max_usd": 0.75,
                "max_seconds": 180.0,
            }),),
        ).lastrowid
    conn.close()

    status, data = _get(f"{base}/api/status")
    assert status == 200
    caps = data["budget"]["caps"]
    for key in ("requests", "tokens", "usd", "seconds", "max_requests", "max_tokens", "max_usd", "max_seconds"):
        assert key in caps
    assert caps["requests"] == 150
    assert caps["tokens"] == 40000
    assert caps["usd"] == 0.75
    assert caps["seconds"] == 180.0

    status_r, run_data = _get(f"{base}/api/runs/{run_id}")
    assert status_r == 200
    run_caps = run_data["budget"]["caps"]
    for key in ("requests", "tokens", "usd", "seconds", "max_requests", "max_tokens", "max_usd", "max_seconds"):
        assert key in run_caps
    assert run_caps["requests"] == 150
    assert run_caps["tokens"] == 40000
    assert run_caps["usd"] == 0.75
    assert run_caps["seconds"] == 180.0


def test_status_budget_caps_without_run(empty_srv):
    base, _ = empty_srv
    status, data = _get(f"{base}/api/status")
    assert status == 200
    assert data["latest_run"] is None
    caps = data["budget"]["caps"]
    for key in ("requests", "tokens", "usd", "seconds", "max_requests", "max_tokens", "max_usd", "max_seconds"):
        assert key in caps
    assert caps["requests"] == caps["max_requests"]
    assert caps["tokens"] == caps["max_tokens"]
    assert caps["usd"] == caps["max_usd"]
    assert caps["seconds"] == caps["max_seconds"]


# ---------------------------------------------------------------------------
# 4. POST /api/kill-switch
# ---------------------------------------------------------------------------


def test_kill_switch_on_true(srv, tmp_path):
    base, _ = srv
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.parent.mkdir(parents=True, exist_ok=True)
    kill_path.unlink(missing_ok=True)
    try:
        status, data = _post(f"{base}/api/kill-switch", {"on": True})
        assert status == 200
        assert data.get("kill_switch") is True
    finally:
        kill_path.unlink(missing_ok=True)


def test_kill_switch_on_false(srv, tmp_path):
    base, _ = srv
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.parent.mkdir(parents=True, exist_ok=True)
    kill_path.touch()
    try:
        status, data = _post(f"{base}/api/kill-switch", {"on": False})
        assert status == 200
        assert data.get("kill_switch") is False
    finally:
        kill_path.unlink(missing_ok=True)


def test_kill_switch_value_string(srv, tmp_path):
    base, _ = srv
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.parent.mkdir(parents=True, exist_ok=True)
    kill_path.unlink(missing_ok=True)
    try:
        status, data = _post(f"{base}/api/kill-switch", {"value": "true"})
        assert status == 200
    finally:
        kill_path.unlink(missing_ok=True)


def test_kill_switch_missing_field_400(srv, tmp_path):
    base, db_path = srv
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.unlink(missing_ok=True)
    status, data = _post(f"{base}/api/kill-switch", {})
    assert status == 400
    assert data.get("error") == "bad_request"
    # Regression: missing value must NEVER turn kill_switch on
    assert not kill_path.exists()
    conn = connect(db_path)
    val = conn.execute("SELECT value FROM settings WHERE key='kill_switch'").fetchone()["value"]
    conn.close()
    assert val == "false"


def test_kill_switch_bad_value_400(srv):
    base, _ = srv
    status, data = _post(f"{base}/api/kill-switch", {"value": "maybe"})
    assert status == 400
    assert data.get("error") == "bad_request"


def test_kill_switch_on_non_bool_400(srv):
    base, _ = srv
    status, data = _post(f"{base}/api/kill-switch", {"on": "yes"})
    assert status == 400
    assert data.get("error") == "bad_request"


# ---------------------------------------------------------------------------
# 5. POST /api/runs/request
# ---------------------------------------------------------------------------


def test_run_request_202(srv, tmp_path):
    base, db_path = srv
    # Ensure kill switch is off
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.unlink(missing_ok=True)
    # Ensure no current_run_id
    conn = connect(db_path)
    conn.execute("UPDATE daemon_status SET current_run_id=NULL WHERE id=1")
    conn.commit()
    conn.close()
    status, data = _post(f"{base}/api/runs/request", {})
    assert status == 202
    assert data.get("requested") is True


def test_run_request_409_when_running(srv):
    base, db_path = srv
    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    conn.execute("UPDATE daemon_status SET current_run_id=? WHERE id=1", (run_id,))
    conn.commit()
    conn.close()
    status, data = _post(f"{base}/api/runs/request", {})
    assert status == 409
    assert data.get("error") == "conflict"


def test_run_request_409_when_kill_switch_on(srv, tmp_path):
    base, _ = srv
    kill_path = Path(os.environ.get("KILL_FILE", str(tmp_path / "data" / "KILL")))
    kill_path.parent.mkdir(parents=True, exist_ok=True)
    kill_path.touch()
    try:
        status, data = _post(f"{base}/api/runs/request", {})
        assert status == 409
        assert data.get("error") == "conflict"
    finally:
        kill_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 6. POST /api/review/<id>
# ---------------------------------------------------------------------------


def _insert_review_item(db_path: str) -> int:
    """Insert an opportunity + unresolved review_queue row; return rq_id."""
    conn = connect(db_path)
    src_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    ts = now_iso()
    opp_id = conn.execute(
        """INSERT INTO opportunities
               (source_id, external_id, canonical_key, snapshot_id,
                title, company, apply_url, content_hash, first_seen_at, last_seen_at)
           VALUES (?,?,?,NULL,?,?,?,?,?,?)""",
        (src_id, "api-rq-1", "src:api-rq-1", "API Review Job",
         "ACME", "https://example.com/jobs/api-rq-1", "hash_rq1", ts, ts),
    ).lastrowid
    rq_id = conn.execute(
        "INSERT INTO review_queue (opportunity_id, reason) VALUES (?, 'seniority_ambiguous')",
        (opp_id,),
    ).lastrowid
    conn.commit()
    conn.close()
    return rq_id


def test_review_resolve_200(srv):
    base, db_path = srv
    rq_id = _insert_review_item(db_path)
    status, data = _post(f"{base}/api/review/{rq_id}", {"resolution": "accepted"})
    assert status == 200
    assert data.get("resolution") == "accepted"
    assert data.get("resolved_at") is not None


def test_review_resolve_409_already_resolved(srv):
    base, db_path = srv
    rq_id = _insert_review_item(db_path)
    _post(f"{base}/api/review/{rq_id}", {"resolution": "accepted"})
    status, data = _post(f"{base}/api/review/{rq_id}", {"resolution": "rejected"})
    assert status == 409
    assert data.get("error") == "conflict"


def test_review_resolve_404_unknown_id(srv):
    base, _ = srv
    status, data = _post(f"{base}/api/review/99999", {"resolution": "accepted"})
    assert status == 404
    assert data.get("error") == "not_found"


def test_review_resolve_400_bad_resolution(srv):
    base, db_path = srv
    rq_id = _insert_review_item(db_path)
    status, data = _post(f"{base}/api/review/{rq_id}", {"resolution": "wrong"})
    assert status == 400
    assert data.get("error") == "bad_request"


# ---------------------------------------------------------------------------
# 7. PUT /api/profiles/<id>
# ---------------------------------------------------------------------------


def _get_profile_id(db_path: str) -> int:
    conn = connect(db_path)
    row = conn.execute("SELECT id FROM profile LIMIT 1").fetchone()
    conn.close()
    if row:
        return row["id"]
    # Insert a minimal profile
    conn = connect(db_path)
    pid = conn.execute(
        "INSERT INTO profile (label) VALUES ('test')"
    ).lastrowid
    conn.commit()
    conn.close()
    return pid


def test_profile_put_valid_persists(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    status, data = _put(f"{base}/api/profiles/{pid}", {"education_level": "bachelor"})
    assert status == 200
    assert data.get("education_level") == "bachelor"


def test_profile_put_unknown_field_400(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    status, data = _put(f"{base}/api/profiles/{pid}", {"nonexistent_field": "oops"})
    assert status == 400
    assert data.get("error") == "bad_request"


def test_profile_put_bad_enum_400(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    status, data = _put(f"{base}/api/profiles/{pid}", {"education_level": "university"})
    assert status == 400
    assert data.get("error") == "bad_request"


def test_profile_put_too_long_education_field_400(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    status, data = _put(f"{base}/api/profiles/{pid}", {"education_field": "x" * 101})
    assert status == 400
    assert data.get("error") == "bad_request"


def test_profile_put_label_not_changeable(srv):
    """label is not in the allowed set so trying to set it should 400."""
    base, db_path = srv
    pid = _get_profile_id(db_path)
    status, data = _put(f"{base}/api/profiles/{pid}", {"label": "new_label"})
    assert status == 400
    assert data.get("error") == "bad_request"


def test_profile_put_404_unknown_id(srv):
    base, _ = srv
    status, data = _put(f"{base}/api/profiles/99999", {"education_level": "bachelor"})
    assert status == 404
    assert data.get("error") == "not_found"


# ---------------------------------------------------------------------------
# 8. PUT /api/profiles/<id>/search-intent
# ---------------------------------------------------------------------------


def _ensure_search_intent(db_path: str, prof_id: int) -> None:
    conn = connect(db_path)
    existing = conn.execute(
        "SELECT id FROM search_intent WHERE profile_id=?", (prof_id,)
    ).fetchone()
    if not existing:
        conn.execute(
            """INSERT INTO search_intent (profile_id, role_keywords, seniority_json,
               locations_json, remote_ok, deadline_horizon_days)
               VALUES (?, '[]', '["intern"]', '[]', 1, 30)""",
            (prof_id,),
        )
        conn.commit()
    conn.close()


def test_search_intent_put_valid(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    _ensure_search_intent(db_path, pid)
    status, data = _put(
        f"{base}/api/profiles/{pid}/search-intent",
        {"role_keywords": ["python", "ml"], "remote_ok": True},
    )
    assert status == 200
    parsed_kw = data.get("role_keywords")
    if isinstance(parsed_kw, str):
        parsed_kw = json.loads(parsed_kw)
    assert "python" in parsed_kw


def test_search_intent_confirmed_at_stamp(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    _ensure_search_intent(db_path, pid)
    status, data = _put(
        f"{base}/api/profiles/{pid}/search-intent",
        {"confirmed": True},
    )
    assert status == 200
    assert data.get("confirmed_at") is not None


def test_search_intent_unknown_field_400(srv):
    base, db_path = srv
    pid = _get_profile_id(db_path)
    _ensure_search_intent(db_path, pid)
    status, data = _put(
        f"{base}/api/profiles/{pid}/search-intent",
        {"unknown_key": "bad"},
    )
    assert status == 400
    assert data.get("error") == "bad_request"


def test_search_intent_404_no_intent(srv):
    base, db_path = srv
    # Create a profile with no search_intent
    conn = connect(db_path)
    new_pid = conn.execute("INSERT INTO profile (label) VALUES ('no-intent')").lastrowid
    conn.commit()
    conn.close()
    status, data = _put(
        f"{base}/api/profiles/{new_pid}/search-intent",
        {"remote_ok": True},
    )
    assert status == 404
    assert data.get("error") == "not_found"


# ---------------------------------------------------------------------------
# 9. POST /api/import
# ---------------------------------------------------------------------------


def test_import_202_file_created(srv, tmp_path):
    base, db_path = srv
    items = [{"title": "Test Job", "company": "ACME", "url": "https://example.com/job/1"}]
    status, data = _post(f"{base}/api/import", items)
    assert status == 202
    assert data.get("count") == 1
    assert "file" in data


def test_import_opportunities_count_unchanged(srv):
    base, db_path = srv
    conn = connect(db_path)
    before = conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
    conn.close()
    items = [{"title": "Import Test", "company": "ACME", "url": "https://example.com/x"}]
    _post(f"{base}/api/import", items)
    conn = connect(db_path)
    after = conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
    conn.close()
    assert after == before, "POST /import must NOT insert into opportunities"


def test_import_too_many_items_413(srv):
    base, _ = srv
    items = [{"title": f"Job {i}"} for i in range(501)]
    status, data = _post(f"{base}/api/import", items)
    assert status == 413
    assert data.get("error") == "payload_too_large"


def test_import_non_list_body_400(srv):
    base, _ = srv
    status, data = _post(f"{base}/api/import", {"not_a_list": True})
    assert status == 400
    assert data.get("error") == "bad_request"


# ---------------------------------------------------------------------------
# 10. GET /api/actions/<id>/file
# ---------------------------------------------------------------------------


def test_action_file_serves_inside_outbox(srv, tmp_path, monkeypatch):
    base, db_path = srv
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    ics_file = outbox / "deadline.ics"
    ics_file.write_text("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", encoding="utf-8")
    html_file = outbox / "digest.html"
    html_file.write_text("<html><body>Digest</body></html>", encoding="utf-8")

    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    opp_id = conn.execute("SELECT id FROM opportunities LIMIT 1").fetchone()["id"]
    prof_id = _get_profile_id(db_path)
    act_ics = conn.execute(
        """INSERT INTO actions (run_id, type, target, payload_ref, status, opportunity_id, profile_id)
           VALUES (?, 'ics', ?, ?, 'sent', ?, ?)""",
        (run_id, str(ics_file), str(ics_file), opp_id, prof_id),
    ).lastrowid
    act_html = conn.execute(
        """INSERT INTO actions (run_id, type, target, payload_ref, status)
           VALUES (?, 'digest', ?, ?, 'sent')""",
        (run_id, str(html_file), str(html_file)),
    ).lastrowid
    conn.commit()
    conn.close()

    with _req.urlopen(f"{base}/api/actions/{act_ics}/file", timeout=5) as r:
        assert r.status == 200
        assert "text/calendar" in r.headers.get("Content-Type", "")
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert b"VCALENDAR" in r.read()

    with _req.urlopen(f"{base}/api/actions/{act_html}/file", timeout=5) as r:
        assert r.status == 200
        assert "text/html" in r.headers.get("Content-Type", "")
        assert r.headers.get("Content-Security-Policy") == "sandbox"
        assert r.headers.get("X-Content-Type-Options") == "nosniff"


def test_action_file_traversal_403(srv, tmp_path, monkeypatch):
    base, db_path = srv
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    act_id = conn.execute(
        """INSERT INTO actions (run_id, type, target, payload_ref, status)
           VALUES (?, 'digest', 'outbox/../secret.txt', 'outbox/../secret.txt', 'sent')""",
        (run_id,),
    ).lastrowid
    conn.commit()
    conn.close()
    status, data = _get(f"{base}/api/actions/{act_id}/file")
    assert status == 403
    assert data.get("error") == "forbidden"


def test_action_file_symlink_outside_403(srv, tmp_path, monkeypatch):
    base, db_path = srv
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = outbox / "evil_link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host")

    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    act_id = conn.execute(
        """INSERT INTO actions (run_id, type, target, payload_ref, status)
           VALUES (?, 'digest', ?, ?, 'sent')""",
        (run_id, str(link), str(link)),
    ).lastrowid
    conn.commit()
    conn.close()
    status, data = _get(f"{base}/api/actions/{act_id}/file")
    assert status == 403
    assert data.get("error") == "forbidden"


def test_action_file_missing_404(srv, tmp_path, monkeypatch):
    base, db_path = srv
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SANDBOX_INBOX", str(outbox))

    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    act_id = conn.execute(
        """INSERT INTO actions (run_id, type, target, payload_ref, status)
           VALUES (?, 'digest', 'outbox/nonexistent.html', 'outbox/nonexistent.html', 'sent')""",
        (run_id,),
    ).lastrowid
    conn.commit()
    conn.close()
    status, data = _get(f"{base}/api/actions/{act_id}/file")
    assert status == 404
    assert data.get("error") == "not_found"


def test_action_file_404_unknown_action(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/actions/99999/file")
    assert status == 404
    assert data.get("error") == "not_found"


def test_action_no_file_ref_404(srv):
    """Action exists but target points to missing file and payload_ref is NULL."""
    base, db_path = srv
    conn = connect(db_path)
    run_id = conn.execute("SELECT id FROM runs LIMIT 1").fetchone()["id"]
    act_id = conn.execute(
        "INSERT INTO actions (run_id, type, target, status) VALUES (?, 'digest', 'outbox/missing.txt', 'sent')",
        (run_id,),
    ).lastrowid
    conn.commit()
    conn.close()
    status, data = _get(f"{base}/api/actions/{act_id}/file")
    assert status == 404
    assert data.get("error") == "not_found"


# ---------------------------------------------------------------------------
# 11. GET /api/trap-pack
# ---------------------------------------------------------------------------


def test_trap_pack_absent_404(srv):
    base, _ = srv
    # conftest redirects _REPO_ROOT to tmp_path; no results.json there
    status, data = _get(f"{base}/api/trap-pack")
    assert status == 404
    assert data.get("error") == "not_found"
    assert "not run yet" in data.get("detail", "").lower()


def test_trap_pack_valid_200(srv, tmp_path):
    base, _ = srv
    results_dir = tmp_path / "tests" / "trap-pack"
    results_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": "2024-01-01T00:00:00Z",
        "passed": 10,
        "total": 10,
        "cases": [],
    }
    (results_dir / "results.json").write_text(json.dumps(payload), encoding="utf-8")
    status, data = _get(f"{base}/api/trap-pack")
    assert status == 200
    assert "passed" in data


def test_trap_pack_broken_json_500(srv, tmp_path):
    base, _ = srv
    results_dir = tmp_path / "tests" / "trap-pack"
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "results.json").write_text("NOT JSON{{{", encoding="utf-8")
    status, data = _get(f"{base}/api/trap-pack")
    assert status == 500
    assert data.get("error") == "internal"


# ---------------------------------------------------------------------------
# 12. Cross-cutting: Content-Type / body size / OPTIONS / settings secrets
# ---------------------------------------------------------------------------


def test_post_without_content_type_415(srv):
    base, _ = srv
    request = _req.Request(
        f"{base}/api/kill-switch",
        data=b'{"on": false}',
        method="POST",
    )
    # No Content-Type header set
    try:
        with _req.urlopen(request, timeout=5) as r:
            status = r.status
            body = json.loads(r.read())
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = json.loads(exc.read())
    assert status == 415
    assert body.get("error") == "unsupported_media_type"


def test_post_body_over_1mb_413(srv):
    import http.client
    from urllib.parse import urlparse

    base, _ = srv
    u = urlparse(base)
    hc = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
    hc.putrequest("POST", "/api/import")
    hc.putheader("Content-Type", "application/json")
    hc.putheader("Content-Length", "1100000")
    hc.endheaders()
    resp = hc.getresponse()
    body = json.loads(resp.read())
    hc.close()
    assert resp.status == 413
    assert body.get("error") == "payload_too_large"


def test_options_204(srv):
    base, _ = srv
    status = _options(f"{base}/api/status")
    assert status == 204


def test_settings_no_secrets_exposed(srv):
    base, _ = srv
    _, data = _get(f"{base}/api/settings")
    settings_dict = data.get("settings", {})
    for key in settings_dict:
        kl = key.lower()
        for bad in ("key", "secret", "token", "password"):
            assert bad not in kl, f"Settings key '{key}' looks like a secret"


def test_bad_query_param_enum_400(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/opportunities?status=bogus")
    assert status == 400
    assert data.get("error") == "bad_request"


def test_bad_query_param_non_int_limit_400(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/runs?limit=abc")
    assert status == 400
    assert data.get("error") == "bad_request"


def test_bad_query_param_negative_offset_400(srv):
    base, _ = srv
    status, data = _get(f"{base}/api/runs?offset=-5")
    assert status == 400
    assert data.get("error") == "bad_request"


# ---------------------------------------------------------------------------
# 13. JSON columns parsed in responses
# ---------------------------------------------------------------------------


def test_opportunities_json_columns_parsed(srv):
    """JSON column values in opportunities should be real Python objects, not strings."""
    base, db_path = srv
    # Insert an opportunity with countries_json set
    conn = connect(db_path)
    src_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    ts = now_iso()
    conn.execute(
        """INSERT OR IGNORE INTO opportunities
               (source_id, external_id, canonical_key, snapshot_id,
                title, company, apply_url, content_hash,
                countries_json, first_seen_at, last_seen_at)
           VALUES (?,?,?,NULL,?,?,?,?,?,?,?)""",
        (src_id, "json-test-1", "src:json-test-1",
         "JSON Test Job", "ACME", "https://example.com/jobs/j1",
         "hash_j1", '["US","CA"]', ts, ts),
    )
    conn.commit()
    conn.close()
    _, data = _get(f"{base}/api/opportunities")
    for opp in data.get("items", []):
        if opp.get("external_id") == "json-test-1":
            # 'countries' (without _json suffix) should be a list
            assert isinstance(opp.get("countries"), list)
            break


def test_opportunities_also_in_and_match(srv):
    """Rows sharing group_key collapse into one item with also_in; match is null or dict."""
    base, db_path = srv
    conn = connect(db_path)
    src_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    prof_id = _get_profile_id(db_path)
    ts = now_iso()
    opp1 = conn.execute(
        """INSERT INTO opportunities
               (source_id, external_id, canonical_key, snapshot_id,
                title, company, apply_url, location_raw, group_key, content_hash,
                first_seen_at, last_seen_at)
           VALUES (?,?,?,NULL,?,?,?,?,?,?,?,?)""",
        (src_id, "grp-1", "src:grp-1", "Grouped SWE", "ACME",
         "https://example.com/grp1", "NYC", "acme_swe_grp", "h_grp1", ts, ts),
    ).lastrowid
    conn.execute(
        """INSERT INTO opportunities
               (source_id, external_id, canonical_key, snapshot_id,
                title, company, apply_url, location_raw, group_key, content_hash,
                first_seen_at, last_seen_at)
           VALUES (?,?,?,NULL,?,?,?,?,?,?,?,?)""",
        (src_id, "grp-2", "src:grp-2", "Grouped SWE", "ACME",
         "https://example.com/grp2", "SF", "acme_swe_grp", "h_grp2", ts, ts),
    )
    conn.execute(
        """INSERT INTO matches
               (opportunity_id, profile_id, eligibility, eligibility_reasons,
                score, score_breakdown, score_reasons, decision, ranked_position)
           VALUES (?, ?, 'pass', '["ok"]', 0.85, '{"skills":1}', '["python"]', 'notify', 1)""",
        (opp1, prof_id),
    )
    conn.commit()
    conn.close()

    _, data = _get(f"{base}/api/opportunities?profile_id={prof_id}")
    grouped = [o for o in data["items"] if o.get("group_key") == "acme_swe_grp"]
    assert len(grouped) == 1
    assert "SF" in grouped[0]["also_in"]
    assert grouped[0]["match"] is not None
    assert grouped[0]["match"]["score"] == 0.85

    # A different profile without a match row gets match=None
    _, data_other = _get(f"{base}/api/opportunities?profile_id=9999")
    grouped_other = [o for o in data_other["items"] if o.get("group_key") == "acme_swe_grp"]
    assert len(grouped_other) == 1
    assert grouped_other[0]["match"] is None


def test_get_connection_query_only_blocks_writes(empty_db):
    """GET connections enforce PRAGMA query_only=ON so writes fail."""
    from campusos.api import _get_conn

    conn = _get_conn(query_only=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE settings SET value='true' WHERE key='kill_switch'")
    finally:
        conn.close()

