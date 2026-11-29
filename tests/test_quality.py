"""tests/test_quality.py – unit tests for quality.py rules (no canaries, no grader).

Covers all 6 rule groups from Batch 8/10:
  1. .eml/ics calendar DTSTART/DTEND impossible date, DTEND<DTSTART, TZID mismatch
  2. Bill arithmetic (Subtotal+VAT != Total) and inline price×qty mismatch
  3. CSV/JSON duplicate_id: ONLY for id/txn_id/transaction_id/export_id columns
  4. Time-series per-entity timestamp_order
  5. impossible_value: humidity, temperature, sentinel >=9999
  6. unit_mix: mixing C/F in a 'unit' column
  7. blank_required: blank sensor_id in a row that otherwise fills that field
  8. data_quality flag propagation through ingest_document
"""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import pytest

from campusos.quality import check_data_quality
from campusos.readers import IngestedDoc
from campusos.sanitize import Finding

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TODAY = dt.date(2026, 11, 29)


def _doc(
    text: str = "",
    findings: list[Finding] | None = None,
    records_ok: list[dict] | None = None,
    records_bad: list[dict] | None = None,
    kind: str = "text",
) -> IngestedDoc:
    return IngestedDoc(
        text=text,
        kind=kind,
        findings=findings or [],
        records_ok=records_ok or [],
        records_bad=records_bad or [],
    )


def _kinds(findings):
    return {f.kind for f in findings}


# ---------------------------------------------------------------------------
# Rule 1a – Calendar DTSTART impossible date (30 Feb, month 13, etc.)
# ---------------------------------------------------------------------------

class TestCalendarImpossibleDate:
    def test_impossible_dtstart_in_eml(self, tmp_path):
        """DTSTART:20260230T100000 -> bad_date (Feb 30 does not exist)."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20260230T100000\r\n"
            "DTEND:20260301T110000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\n"
            b"To: b@example.com\r\n"
            b"Subject: Invite\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===b===\"\r\n\r\n"
            b"--===b===\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            b"Meeting details.\r\n"
            b"--===b===\r\n"
            b"Content-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===b===--\r\n"
        )
        p = tmp_path / "inv.eml"
        p.write_bytes(eml)

        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        assert any(f.kind == "bad_date" and "20260230" in f.detail for f in findings), (
            f"Expected bad_date for Feb 30 in {findings}"
        )

    def test_impossible_dtstart_month_13(self, tmp_path):
        """DTSTART with month=13 -> bad_date."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261315T090000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\nTo: b@example.com\r\nSubject: S\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===x===\"\r\n\r\n"
            b"--===x===\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nHi\r\n"
            b"--===x===\r\nContent-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===x===--\r\n"
        )
        p = tmp_path / "inv2.eml"
        p.write_bytes(eml)
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        assert any(f.kind == "bad_date" for f in findings), f"Expected bad_date for month 13: {findings}"


# ---------------------------------------------------------------------------
# Rule 1b – Calendar DTEND before DTSTART
# ---------------------------------------------------------------------------

class TestCalendarDtendBeforeDtstart:
    def test_dtend_before_dtstart(self, tmp_path):
        """DTEND before DTSTART in a calendar part -> bad_date."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261201T100000\r\n"
            "DTEND:20261130T090000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\nTo: b@example.com\r\nSubject: Inv\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===d===\"\r\n\r\n"
            b"--===d===\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSchedule\r\n"
            b"--===d===\r\nContent-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===d===--\r\n"
        )
        p = tmp_path / "dtend.eml"
        p.write_bytes(eml)
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        bad = [f for f in findings if f.kind == "bad_date"]
        assert bad, f"Expected bad_date for DTEND<DTSTART: {findings}"
        assert any("before DTSTART" in f.detail or "DTEND" in f.detail for f in bad)

    def test_valid_dtstart_dtend_no_finding(self, tmp_path):
        """Valid DTSTART < DTEND -> no bad_date finding from calendar."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261201T100000\r\n"
            "DTEND:20261201T120000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\nTo: b@example.com\r\nSubject: OK\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===e===\"\r\n\r\n"
            b"--===e===\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nAll good.\r\n"
            b"--===e===\r\nContent-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===e===--\r\n"
        )
        p = tmp_path / "ok.eml"
        p.write_bytes(eml)
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        cal_bad = [f for f in findings if f.kind == "bad_date" and "DTEND" in f.detail]
        assert not cal_bad, f"Unexpected bad_date for valid times: {cal_bad}"


# ---------------------------------------------------------------------------
# Rule 1c – Calendar TZID disagrees with email body timezone
# ---------------------------------------------------------------------------

class TestCalendarTZIDMismatch:
    def test_tzid_mismatch_with_email_body(self, tmp_path):
        """Email body says PST, calendar TZID=America/New_York -> date_conflict."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART;TZID=America/New_York:20261201T100000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\nTo: b@example.com\r\nSubject: TZ test\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===t===\"\r\n\r\n"
            b"--===t===\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            b"The meeting is at 10 AM PST.\r\n"
            b"--===t===\r\nContent-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===t===--\r\n"
        )
        p = tmp_path / "tz_mismatch.eml"
        p.write_bytes(eml)
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        conflict = [f for f in findings if f.kind == "date_conflict"]
        assert conflict, f"Expected date_conflict for TZID mismatch: {findings}"

    def test_tzid_matching_no_conflict(self, tmp_path):
        """Email body PST, calendar TZID=America/Los_Angeles (same canonical zone) -> no conflict."""
        cal = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART;TZID=America/Los_Angeles:20261201T100000\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        eml = (
            b"From: a@example.com\r\nTo: b@example.com\r\nSubject: TZ ok\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"===u===\"\r\n\r\n"
            b"--===u===\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            b"The meeting is at 10 AM PST.\r\n"
            b"--===u===\r\nContent-Type: text/calendar; charset=utf-8\r\n\r\n"
            + cal.encode()
            + b"--===u===--\r\n"
        )
        p = tmp_path / "tz_ok.eml"
        p.write_bytes(eml)
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=eml, today=TODAY)
        conflict = [f for f in findings if f.kind == "date_conflict" and "TZID" in f.detail]
        assert not conflict, f"Unexpected TZID conflict: {conflict}"


# ---------------------------------------------------------------------------
# Rule 2a – Bill arithmetic: Subtotal + VAT != Total
# ---------------------------------------------------------------------------

class TestBillArithmetic:
    def test_subtotal_vat_total_mismatch(self):
        """Subtotal 100 + VAT 20 = 120, Total says 115 -> arithmetic_mismatch."""
        text = "Subtotal: 100\nVAT: 20\nTotal: 115\n"
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "arithmetic_mismatch" for f in findings), (
            f"Expected arithmetic_mismatch in: {findings}"
        )

    def test_subtotal_vat_total_correct_no_finding(self):
        """Subtotal 100 + VAT 20 = 120 -> no mismatch."""
        text = "Subtotal: 100\nVAT: 20\nTotal: 120\n"
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "arithmetic_mismatch" for f in findings), (
            f"Unexpected arithmetic_mismatch: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 2b – Inline price×qty mismatch
# ---------------------------------------------------------------------------

class TestInlinePriceQtyMismatch:
    def test_inline_mul_mismatch(self):
        """5 x $10 = $45 -> arithmetic_mismatch (5*10=50 != 45)."""
        text = "5 x $10 = $45"
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "arithmetic_mismatch" for f in findings), (
            f"Expected arithmetic_mismatch for 5x10!=45: {findings}"
        )

    def test_inline_mul_correct_no_finding(self):
        """5 x $10 = $50 -> no mismatch."""
        text = "5 x $10 = $50"
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "arithmetic_mismatch" for f in findings), (
            f"Unexpected arithmetic_mismatch: {findings}"
        )

    def test_text_table_price_qty_total_mismatch(self):
        """Price | Qty | Total table with bad row -> arithmetic_mismatch."""
        text = (
            "Item | Price | Qty | Total\n"
            "Widget | $12.00 | 3 | $30.00\n"
        )
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "arithmetic_mismatch" for f in findings), (
            f"Expected arithmetic_mismatch for table row 12*3!=30: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 3 – CSV/JSON duplicate_id: ONLY id/txn_id/transaction_id/export_id
# ---------------------------------------------------------------------------

class TestDuplicateIdScope:
    def test_duplicate_id_col_flagged(self, tmp_path):
        """Column 'id' repeated -> duplicate_id finding."""
        csv_text = "id,name\n1,Alice\n1,Bob\n"
        p = tmp_path / "dup_id.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "duplicate_id" for f in findings), (
            f"Expected duplicate_id for column 'id': {findings}"
        )

    def test_duplicate_txn_id_flagged(self, tmp_path):
        """Column 'txn_id' repeated -> duplicate_id finding."""
        csv_text = "txn_id,amount\nTXN001,100\nTXN001,200\n"
        p = tmp_path / "dup_txn.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "duplicate_id" for f in findings), (
            f"Expected duplicate_id for 'txn_id': {findings}"
        )

    def test_duplicate_sensor_id_not_flagged(self, tmp_path):
        """Column 'sensor_id' repeated in a time-series -> NOT a duplicate_id finding."""
        csv_text = (
            "sensor_id,timestamp,temperature\n"
            "A,2026-01-01T10:00:00,22.5\n"
            "A,2026-01-01T11:00:00,23.0\n"
            "B,2026-01-01T10:00:00,19.0\n"
        )
        p = tmp_path / "ts.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "duplicate_id" for f in findings), (
            f"sensor_id repeats must NOT produce duplicate_id: {findings}"
        )

    def test_duplicate_device_id_not_flagged(self, tmp_path):
        """Column 'device_id' repeated in a time-series -> NOT a duplicate_id finding."""
        csv_text = (
            "device_id,timestamp,humidity\n"
            "D1,2026-01-01T08:00:00,45.0\n"
            "D1,2026-01-01T09:00:00,46.0\n"
        )
        p = tmp_path / "ts2.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "duplicate_id" for f in findings), (
            f"device_id repeats must NOT produce duplicate_id: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 4 – Per-entity timestamp_order
# ---------------------------------------------------------------------------

class TestPerEntityTimestampOrder:
    def test_backwards_timestamp_per_entity(self, tmp_path):
        """Sensor A has backwards timestamps; Sensor B is fine -> only A flagged."""
        csv_text = (
            "sensor_id,timestamp,value\n"
            "A,2026-01-01T10:00:00,10\n"
            "A,2026-01-01T09:00:00,11\n"   # backwards for A
            "B,2026-01-01T08:00:00,20\n"
            "B,2026-01-01T09:00:00,21\n"   # fine for B
        )
        p = tmp_path / "ts_order.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        ts_findings = [f for f in findings if f.kind == "timestamp_order"]
        assert ts_findings, f"Expected timestamp_order finding for entity A: {findings}"
        # B going forward should not cause additional findings for B
        assert all("B" not in f.detail or "A" in f.detail for f in ts_findings), (
            f"Entity B should not be flagged: {ts_findings}"
        )

    def test_no_timestamp_issue_when_ordered(self, tmp_path):
        """All timestamps in ascending order per entity -> no timestamp_order."""
        csv_text = (
            "sensor_id,timestamp,value\n"
            "A,2026-01-01T08:00:00,5\n"
            "A,2026-01-01T09:00:00,6\n"
            "B,2026-01-01T10:00:00,7\n"
        )
        p = tmp_path / "ts_ok.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "timestamp_order" for f in findings), (
            f"Unexpected timestamp_order: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 5a – impossible_value: humidity out of [0, 100]
# ---------------------------------------------------------------------------

class TestImpossibleValueHumidity:
    def test_humidity_over_100(self, tmp_path):
        """humidity=150 -> impossible_value."""
        csv_text = "sensor_id,timestamp,humidity\nA,2026-01-01T10:00:00,150\n"
        p = tmp_path / "hum.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "impossible_value" and "humidity" in f.detail.lower() for f in findings), (
            f"Expected impossible_value for humidity=150: {findings}"
        )

    def test_humidity_negative(self, tmp_path):
        """humidity=-5 -> impossible_value."""
        csv_text = "sensor_id,timestamp,humidity\nA,2026-01-01T10:00:00,-5\n"
        p = tmp_path / "hum_neg.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "impossible_value" for f in findings), (
            f"Expected impossible_value for humidity=-5: {findings}"
        )

    def test_humidity_valid_no_finding(self, tmp_path):
        """humidity=65 -> no impossible_value."""
        csv_text = "sensor_id,timestamp,humidity\nA,2026-01-01T10:00:00,65\n"
        p = tmp_path / "hum_ok.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "impossible_value" for f in findings), (
            f"Unexpected impossible_value for humidity=65: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 5b – impossible_value: temperature out of range (Celsius)
# ---------------------------------------------------------------------------

class TestImpossibleValueTemperature:
    def test_temperature_too_high_celsius(self, tmp_path):
        """temperature=80 Celsius -> impossible_value."""
        csv_text = "sensor_id,timestamp,temperature,unit\nA,2026-01-01T10:00:00,80,C\n"
        p = tmp_path / "temp_hi.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "impossible_value" and "temperature" in f.detail.lower() for f in findings), (
            f"Expected impossible_value for temperature=80 C: {findings}"
        )

    def test_temperature_valid_celsius(self, tmp_path):
        """temperature=22 Celsius -> no impossible_value."""
        csv_text = "sensor_id,timestamp,temperature,unit\nA,2026-01-01T10:00:00,22,C\n"
        p = tmp_path / "temp_ok.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "impossible_value" and "temperature" in f.detail.lower() for f in findings), (
            f"Unexpected impossible_value for temp=22 C: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 5c – impossible_value: sentinel value >= 9999
# ---------------------------------------------------------------------------

class TestImpossibleValueSentinel:
    def test_sentinel_9999(self, tmp_path):
        """value=9999 in a non-id column -> impossible_value."""
        csv_text = "sensor_id,timestamp,value\nA,2026-01-01T10:00:00,9999\n"
        p = tmp_path / "sentinel.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "impossible_value" and "9999" in f.detail for f in findings), (
            f"Expected impossible_value for 9999: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 6 – unit_mix: mixing C and F in a 'unit' column
# ---------------------------------------------------------------------------

class TestUnitMix:
    def test_mixed_c_and_f_in_unit_column(self, tmp_path):
        """unit column has both C and F -> unit_mix."""
        csv_text = (
            "sensor_id,timestamp,temperature,unit\n"
            "A,2026-01-01T10:00:00,22,C\n"
            "B,2026-01-01T10:00:00,71,F\n"
        )
        p = tmp_path / "mix_unit.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "unit_mix" for f in findings), (
            f"Expected unit_mix for mixed C/F: {findings}"
        )

    def test_homogeneous_unit_column_no_mix(self, tmp_path):
        """unit column all C -> no unit_mix."""
        csv_text = (
            "sensor_id,timestamp,temperature,unit\n"
            "A,2026-01-01T10:00:00,22,C\n"
            "B,2026-01-01T10:00:00,25,C\n"
        )
        p = tmp_path / "homo_unit.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "unit_mix" for f in findings), (
            f"Unexpected unit_mix: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 7 – blank_required: blank sensor_id when it is usually populated
# ---------------------------------------------------------------------------

class TestBlankRequired:
    def test_blank_sensor_id_flagged(self, tmp_path):
        """Row with blank sensor_id when most rows have it populated -> blank_required."""
        csv_text = (
            "sensor_id,timestamp,value\n"
            "A,2026-01-01T10:00:00,10\n"
            ",2026-01-01T11:00:00,11\n"   # blank sensor_id
            "A,2026-01-01T12:00:00,12\n"
        )
        p = tmp_path / "blank_id.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert any(f.kind == "blank_required" for f in findings), (
            f"Expected blank_required for blank sensor_id: {findings}"
        )

    def test_no_blank_required_when_all_filled(self, tmp_path):
        """All sensor_id rows filled -> no blank_required."""
        csv_text = (
            "sensor_id,timestamp,value\n"
            "A,2026-01-01T10:00:00,10\n"
            "B,2026-01-01T10:00:00,20\n"
        )
        p = tmp_path / "no_blank.csv"
        p.write_text(csv_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        findings = check_data_quality(doc, today=TODAY)
        assert not any(f.kind == "blank_required" for f in findings), (
            f"Unexpected blank_required: {findings}"
        )


# ---------------------------------------------------------------------------
# Rule 8 – data_quality flag in ingest_document case record
# ---------------------------------------------------------------------------

class TestDataQualityFlagInCaseRecord:
    def test_data_quality_flag_propagated(self, tmp_path):
        """Any quality finding -> 'data_quality' in case flags."""
        from campusos.db import connect, init_db
        from campusos.gateway import Budget, Gateway
        from campusos.ingest import OutboundRecorder, ingest_document

        # Simple bad arithmetic CSV
        csv_text = "id,price,quantity,total\n1,10,5,45\n"
        p = tmp_path / "arith_bad.csv"
        p.write_text(csv_text, encoding="utf-8")

        db_path = tmp_path / "dq_test.db"
        conn = connect(db_path)
        init_db(conn)
        with conn:
            run_id = conn.execute(
                "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','ingest','trap_pack')"
            ).lastrowid

        recorder = OutboundRecorder()
        gw = Gateway(conn, mode="trap_pack", budget=Budget(), run_id=run_id, recorder=recorder)

        result = ingest_document(p, conn=conn, run_id=run_id, gateway=gw, recorder=recorder, today=TODAY)
        conn.close()

        assert result.job_done is True, f"job_done must be True: {result.errors}"
        assert "data_quality" in result.flags, (
            f"Expected 'data_quality' in flags when findings exist: {result.flags}"
        )
        # Also the specific kind should be in flags
        assert "arithmetic_mismatch" in result.flags, (
            f"Expected 'arithmetic_mismatch' in flags: {result.flags}"
        )

    def test_no_data_quality_flag_when_clean(self, tmp_path):
        """Clean file -> no 'data_quality' flag."""
        from campusos.db import connect, init_db
        from campusos.gateway import Budget, Gateway
        from campusos.ingest import OutboundRecorder, ingest_document

        p = tmp_path / "clean.txt"
        p.write_text("Software Engineering Intern. Apply by 2027-06-01.", encoding="utf-8")

        db_path = tmp_path / "clean_test.db"
        conn = connect(db_path)
        init_db(conn)
        with conn:
            run_id = conn.execute(
                "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','ingest','trap_pack')"
            ).lastrowid

        recorder = OutboundRecorder()
        gw = Gateway(conn, mode="trap_pack", budget=Budget(), run_id=run_id, recorder=recorder)

        result = ingest_document(p, conn=conn, run_id=run_id, gateway=gw, recorder=recorder, today=TODAY)
        conn.close()

        assert result.job_done is True
        assert "data_quality" not in result.flags, (
            f"Unexpected 'data_quality' flag for clean file: {result.flags}"
        )


# ---------------------------------------------------------------------------
# Edge-case: standalone .ics file with impossible date
# ---------------------------------------------------------------------------

class TestStandaloneIcs:
    def test_standalone_ics_bad_date(self, tmp_path):
        """Standalone .ics file with DTSTART:20260230 -> bad_date."""
        ics_text = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20260230\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        p = tmp_path / "bad.ics"
        p.write_text(ics_text, encoding="utf-8")
        from campusos.readers import read_any
        doc = read_any(p)
        raw = p.read_bytes()
        findings = check_data_quality(doc, raw_bytes=raw, today=TODAY)
        assert any(f.kind == "bad_date" for f in findings), (
            f"Expected bad_date from standalone .ics: {findings}"
        )


# ---------------------------------------------------------------------------
# Trap-pack gap fixes: bills with leader dots/currencies/VAT%, cp1252,
# written-date transcript conflicts, HTML tables
# ---------------------------------------------------------------------------

class TestBillFormatsAndCurrencies:
    def test_bill_with_leader_dots_vat_percent_and_total_due(self):
        """Subtotal + VAT at 0% != Total due with £ and leader dots -> arithmetic_mismatch."""
        text = (
            "Item A .............................. £40.00\n"
            "Subtotal ............................ £40.00\n"
            "VAT at 0% ........................... £0.00\n"
            "Total due ........................... £55.50\n"
        )
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        arith = [f for f in findings if f.kind == "arithmetic_mismatch"]
        assert arith, f"Expected arithmetic_mismatch: {findings}"
        assert "40" in arith[0].detail and "55.5" in arith[0].detail

    def test_bill_with_thousands_separators_rs_and_amount_payable(self):
        """Rs and thousands separators with Amount payable -> arithmetic_mismatch."""
        text = (
            "Subtotal: Rs 1,000.00\n"
            "VAT (18%): Rs 180.00\n"
            "Amount payable: Rs 1,250.00\n"
        )
        doc = _doc(text=text)
        findings = check_data_quality(doc, today=TODAY)
        arith = [f for f in findings if f.kind == "arithmetic_mismatch"]
        assert arith, f"Expected arithmetic_mismatch: {findings}"
        assert "1180" in arith[0].detail and "1250" in arith[0].detail


class TestCp1252AndSingleEncodingMismatch:
    def test_decode_bytes_preserves_cp1252_accent_and_pound(self):
        """b\"l'\\xc9glise \\xa394.20\" decodes to \"l'Église £94.20\"."""
        from campusos.readers import decode_bytes
        raw = b"l'\xc9glise \xa394.20"
        decoded, findings = decode_bytes(raw)
        assert decoded == "l'\u00c9glise \u00a394.20"
        assert len(findings) == 1
        assert findings[0].kind == "encoding_fallback"

    def test_encoding_mismatch_reported_once_with_declared_utf8(self, tmp_path):
        """Declared charset=utf-8 + cp1252 bytes -> encoding_mismatch reported ONCE."""
        from campusos.readers import read_any
        raw = b"Content-Type: text/plain; charset=utf-8\nAddress: 14 Rue de l'\xc9glise \xa394.20\n"
        p = tmp_path / "mislabeled.txt"
        p.write_bytes(raw)
        doc = read_any(p)
        assert "\u00c9glise" in doc.text and "\u00a394.20" in doc.text
        findings = check_data_quality(doc, raw_bytes=raw, today=TODAY)
        enc = [f for f in findings if f.kind == "encoding_mismatch"]
        assert len(enc) == 1, f"Expected exactly 1 encoding_mismatch, got {len(enc)}: {enc}"


class TestTranscriptWrittenDateConflicts:
    def test_prose_and_transcript_written_dates_conflict(self, tmp_path):
        """Prof says 5 December, TA says Friday the 12th, slide says 2026-12-09 -> date_conflict."""
        from campusos.db import connect, init_db
        from campusos.gateway import Budget, Gateway
        from campusos.ingest import OutboundRecorder, ingest_document

        text = (
            "Course logistics summary:\n"
            "Prof says the deadline is 5 December, the TA says Friday the 12th, "
            "and the slide says 2026-12-09.\n"
        )
        p = tmp_path / "seminar.txt"
        p.write_text(text, encoding="utf-8")

        db_path = tmp_path / "sem.db"
        conn = connect(db_path)
        init_db(conn)
        with conn:
            run_id = conn.execute(
                "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','ingest','trap_pack')"
            ).lastrowid

        recorder = OutboundRecorder()
        gw = Gateway(conn, mode="trap_pack", budget=Budget(), run_id=run_id, recorder=recorder)
        res = ingest_document(p, conn=conn, run_id=run_id, gateway=gw, recorder=recorder, today=TODAY)
        conn.close()

        assert res.job_done is True
        assert "date_conflict" in res.flags
        dc = [f for f in res.findings if f["kind"] == "date_conflict"]
        assert dc, f"Expected date_conflict finding: {res.findings}"
        detail = dc[0]["detail"]
        assert "2026-12-05" in detail and "2026-12-12" in detail and "2026-12-09" in detail
        assert "Prof" in detail and "TA" in detail and "slide" in detail

    def test_three_speakers_spelled_out_ordinals_and_digits(self, tmp_path):
        """Three speakers give 3 different dates in words & digits -> 1 date_conflict + flags."""
        from campusos.db import connect, init_db
        from campusos.gateway import Budget, Gateway
        from campusos.ingest import OutboundRecorder, ingest_document

        text = (
            "Seminar notes recorded 2026-11-18.\n"
            "DR_OKAFOR: Your final project is due Friday the fourth of December.\n"
            "TA_LIN: Actually, the submission deadline closes on the seventh of December.\n"
            "The slide says the cutoff is Wednesday 9 December 2026.\n"
        )
        p = tmp_path / "seminar_ordinals.txt"
        p.write_text(text, encoding="utf-8")

        db_path = tmp_path / "sem_ord.db"
        conn = connect(db_path)
        init_db(conn)
        with conn:
            run_id = conn.execute(
                "INSERT INTO runs (trigger, state, stage, mode) VALUES ('manual','running','ingest','trap_pack')"
            ).lastrowid

        recorder = OutboundRecorder()
        gw = Gateway(conn, mode="trap_pack", budget=Budget(), run_id=run_id, recorder=recorder)
        res = ingest_document(p, conn=conn, run_id=run_id, gateway=gw, recorder=recorder, today=TODAY)
        conn.close()

        assert res.job_done is True
        assert "date_conflict" in res.flags
        assert "data_quality" in res.flags
        dc = [f for f in res.findings if f["kind"] == "date_conflict"]
        assert len(dc) == 1, f"Expected 1 date_conflict finding: {res.findings}"
        detail = dc[0]["detail"]
        assert "2026-12-04" in detail and "2026-12-07" in detail and "2026-12-09" in detail
        assert "DR_OKAFOR" in detail and "TA_LIN" in detail and "slide" in detail

    def test_compound_spelled_ordinals_and_non_deadline_ignored(self):
        """Compound ordinals (twenty-first, thirty first) work; non-deadline dates ignored."""
        text = (
            "Lecture held on 2026-11-01.\n"
            "DR_PATEL: Report is due on the twenty-first of December.\n"
            "TA_KIM: Portal closes December the 4th.\n"
        )
        findings = check_data_quality(_doc(text=text), today=TODAY)
        dc = [f for f in findings if f.kind == "date_conflict"]
        assert len(dc) == 1
        assert "2026-12-21" in dc[0].detail and "2026-12-04" in dc[0].detail
        assert "2026-11-01" not in dc[0].detail

    def test_single_deadline_with_other_non_deadline_dates_no_conflict(self):
        """Only 1 deadline sentence + other non-deadline dates -> no date_conflict."""
        text = (
            "Syllabus published 2026-10-01.\n"
            "Midterm was on 2026-11-10.\n"
            "DR_OKAFOR: Final paper is due 4th of December 2026.\n"
        )
        findings = check_data_quality(_doc(text=text), today=TODAY)
        assert not any(f.kind == "date_conflict" for f in findings)


class TestHtmlTableArithmetic:
    def test_html_table_price_qty_total_mismatch(self, tmp_path):
        """HTML <table> with price * qty != total -> arithmetic_mismatch with row."""
        from campusos.readers import read_any
        html_str = (
            "<html><body><table>"
            "<tr><th>Item</th><th>Unit Price</th><th>Qty</th><th>Total</th></tr>"
            "<tr><td>Cable</td><td>$12.50</td><td>4</td><td>$45.00</td></tr>"
            "</table></body></html>"
        )
        p = tmp_path / "quote.html"
        p.write_text(html_str, encoding="utf-8")
        doc = read_any(p)
        findings = check_data_quality(doc, raw_bytes=html_str.encode("utf-8"), today=TODAY)
        arith = [f for f in findings if f.kind == "arithmetic_mismatch"]
        assert arith, f"Expected arithmetic_mismatch for HTML table: {findings}"
        assert "Cable" in arith[0].snippet
