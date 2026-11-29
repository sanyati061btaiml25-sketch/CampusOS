"""
campusos/quality.py – deterministic data-quality checks for ingested documents.

Normalizes reader warnings and detects structural/numeric/temporal anomalies
without LLM calls or network access.
"""

from __future__ import annotations

import datetime
import email
import json
import re
from typing import Any

from .readers import IngestedDoc, parse_date_strict
from .sanitize import Finding

_CHARSET_RE = re.compile(
    r"(?:charset\s*=\s*[\"']?([A-Za-z0-9_.\-]+)|encoding\s*=\s*[\"']([A-Za-z0-9_.\-]+)[\"'])",
    re.IGNORECASE,
)

_DEADLINE_KW_RE = re.compile(
    r"\b(?:listed\s+deadline|final\s+date|last\s+date|apply\s+before|apply\s+by|"
    r"round\s+\d+\s+closes|deadline|closes|close|cutoff|due)\b",
    re.IGNORECASE,
)

_MONTH_RE = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)

_DATE_EXPR_RE = re.compile(
    r"("
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
    r"|\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTH_RE + r",?\s+\d{4}"
    r"|" + _MONTH_RE + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}"
    r")",
    re.IGNORECASE,
)

_ISO_DATE_LIKE_RE = re.compile(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b")
_YEAR_LETTER_O_RE = re.compile(r"\b20[Oo]\d\b")
_ISO_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)\b")

_UNIT_GROUPS: dict[str, tuple[str, str]] = {
    "kg": ("mass", "kg"),
    "kilogram": ("mass", "kg"),
    "kilograms": ("mass", "kg"),
    "lb": ("mass", "lb"),
    "lbs": ("mass", "lb"),
    "pound": ("mass", "lb"),
    "pounds": ("mass", "lb"),
    "km": ("distance", "km"),
    "mi": ("distance", "mi"),
    "mile": ("distance", "mi"),
    "miles": ("distance", "mi"),
    "c": ("temp", "c"),
    "°c": ("temp", "c"),
    "celsius": ("temp", "c"),
    "f": ("temp", "f"),
    "°f": ("temp", "f"),
    "fahrenheit": ("temp", "f"),
    "usd": ("currency", "usd"),
    "$": ("currency", "usd"),
    "inr": ("currency", "inr"),
    "₹": ("currency", "inr"),
    "eur": ("currency", "eur"),
    "€": ("currency", "eur"),
    "gbp": ("currency", "gbp"),
    "£": ("currency", "gbp"),
}

_TZ_ALIASES: dict[str, str] = {
    "america/new_york": "America/New_York",
    "us/eastern": "America/New_York",
    "est": "America/New_York",
    "edt": "America/New_York",
    "et": "America/New_York",
    "america/los_angeles": "America/Los_Angeles",
    "us/pacific": "America/Los_Angeles",
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "pt": "America/Los_Angeles",
    "america/chicago": "America/Chicago",
    "us/central": "America/Chicago",
    "cst": "America/Chicago",
    "cdt": "America/Chicago",
    "europe/london": "Europe/London",
    "bst": "Europe/London",
    "asia/kolkata": "Asia/Kolkata",
    "asia/calcutta": "Asia/Kolkata",
    "ist": "Asia/Kolkata",
    "asia/singapore": "Asia/Singapore",
    "sgt": "Asia/Singapore",
    "utc": "UTC",
    "etc/utc": "UTC",
    "gmt": "UTC",
}

_BODY_TZ_RE = re.compile(
    r"\b(America/New_York|America/Los_Angeles|America/Chicago|Europe/London|"
    r"Asia/Kolkata|Asia/Singapore|IST|PST|PDT|EST|EDT|CST|CDT|SGT|BST|UTC|GMT)\b"
)

_ICAL_PROP_RE = re.compile(
    r"^(DTSTART|DTEND)(?:;([^:\r\n]+))?:([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)

_SUBTOTAL_RE = re.compile(r"\bsubtotal\s*[:\-]?\s*[$€£₹]?\s*([0-9][0-9,]*(?:\.\d+)?)", re.IGNORECASE)
_VAT_RE = re.compile(r"\b(?:vat|tax|gst)\b[^0-9\n]{0,20}[$€£₹]?\s*([0-9][0-9,]*(?:\.\d+)?)", re.IGNORECASE)
_TOTAL_RE = re.compile(r"\b(?:grand\s+)?total\s*[:\-]?\s*[$€£₹]?\s*([0-9][0-9,]*(?:\.\d+)?)", re.IGNORECASE)
_INLINE_MUL_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[x×*]\s*[$€£₹]?\s*(\d+(?:\.\d+)?)\s*=\s*[$€£₹]?\s*(\d+(?:\.\d+)?)"
)


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    cleaned = re.sub(r"[,$€£₹\s]", "", s)
    try:
        return float(cleaned)
    except ValueError:
        return None


def _extract_unit_token(val: Any, col_name: str = "") -> tuple[str, str] | None:
    s = str(val or "").strip().lower()
    if not s:
        return None
    for sym in ("$", "₹", "€", "£"):
        if sym in s:
            return _UNIT_GROUPS[sym]
    if s in _UNIT_GROUPS:
        return _UNIT_GROUPS[s]
    # Only match bare 'c'/'f' or °c/°f when in a unit column or with °
    if "°c" in s:
        return ("temp", "c")
    if "°f" in s:
        return ("temp", "f")
    m = re.search(r"\b(kg|kilograms?|lbs?|pounds?|km|miles?|mi|celsius|fahrenheit|usd|inr|eur|gbp)\b", s)
    if m:
        return _UNIT_GROUPS.get(m.group(1))
    if "unit" in col_name.lower() and s in ("c", "f"):
        return _UNIT_GROUPS[s]
    return None


def _add_unique(out: list[Finding], seen: set[tuple[str, str]], kind: str, detail: str, snippet: str) -> None:
    key = (kind, snippet[:120])
    if key not in seen:
        seen.add(key)
        out.append(Finding(kind=kind, detail=detail[:300], snippet=snippet[:200]))


def _map_bad_record_reason(reason: str) -> str:
    rl = reason.lower()
    if "duplicate id" in rl:
        return "duplicate_id"
    if "backwards timestamp" in rl:
        return "timestamp_order"
    if "invalid calendar date" in rl or "year" in rl:
        return "bad_date"
    return "csv_malformed"


def check_data_quality(
    doc: IngestedDoc,
    *,
    raw_bytes: bytes = b"",
    today: datetime.date | None = None,
) -> list[Finding]:
    """Return normalized data-quality findings for an IngestedDoc."""
    if today is None:
        today = datetime.datetime.now(datetime.timezone.utc).date()

    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()

    # 1. Normalize existing reader findings
    for f in doc.findings:
        if f.kind == "encoding_fallback":
            _add_unique(out, seen, "encoding_mismatch", f.detail, f.snippet)
        elif f.kind in ("truncated_json", "json_parse_error"):
            _add_unique(out, seen, "truncated_json", f.detail, f.snippet)
        elif f.kind == "csv_header_error":
            _add_unique(out, seen, "csv_malformed", f.detail, f.snippet)

    # Check declared charset vs raw bytes
    if raw_bytes:
        head_ascii = raw_bytes[:2048].decode("ascii", errors="ignore")
        m_cs = _CHARSET_RE.search(head_ascii)
        if m_cs:
            declared = (m_cs.group(1) or m_cs.group(2) or "").strip().lower()
            if declared in ("utf-8", "utf8"):
                try:
                    raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    _add_unique(
                        out,
                        seen,
                        "encoding_mismatch",
                        f"Declared charset '{declared}' failed UTF-8 decode: {exc}",
                        head_ascii[:160],
                    )

    # 2. Map records_bad from lenient JSON/CSV readers
    for bad in doc.records_bad:
        reason = str(bad.get("reason") or "malformed record")
        raw = str(bad.get("raw") or "")
        kind = _map_bad_record_reason(reason)
        _add_unique(out, seen, kind, reason, raw)

    # 3. Inspect records_ok for deeper quality issues
    if doc.records_ok:
        _check_records_ok(doc.records_ok, out, seen, today=today)

    # 4. Inspect calendar parts in .eml or .ics text
    _check_calendar_parts(doc, raw_bytes, out, seen)

    # 5. Inspect visible text for bills/tables arithmetic, date conflicts, impossible dates, backwards timestamps
    if doc.text:
        _check_text_quality(doc.text, out, seen)

    return out


def _parse_ical_dt(raw_val: str) -> datetime.datetime:
    """Parse iCalendar YYYYMMDD or YYYYMMDDTHHMMSS[Z] strictly."""
    s = raw_val.strip().rstrip("Z")
    if re.fullmatch(r"\d{8}", s):
        y, m, d = int(s[:4]), int(s[4:6]), int(s[6:8])
        return datetime.datetime(y, m, d)
    if re.fullmatch(r"\d{8}T\d{6}", s):
        y, m, d = int(s[:4]), int(s[4:6]), int(s[6:8])
        hh, mm, ss = int(s[9:11]), int(s[11:13]), int(s[13:15])
        return datetime.datetime(y, m, d, hh, mm, ss)
    raise ValueError(f"Unrecognized iCalendar datetime '{raw_val}'")


def _check_calendar_parts(
    doc: IngestedDoc,
    raw_bytes: bytes,
    out: list[Finding],
    seen: set[tuple[str, str]],
) -> None:
    cal_texts: list[str] = []
    if raw_bytes and (doc.kind == "email" or b"BEGIN:VCALENDAR" in raw_bytes):
        if doc.kind == "email":
            try:
                msg = email.message_from_bytes(raw_bytes)
                for part in msg.walk():
                    if part.get_content_type() == "text/calendar":
                        payload = part.get_payload(decode=True)
                        if isinstance(payload, bytes):
                            cal_texts.append(payload.decode("utf-8", errors="replace"))
                        elif isinstance(payload, str):
                            cal_texts.append(payload)
            except Exception:
                pass
        else:
            cal_texts.append(raw_bytes.decode("utf-8", errors="replace"))

    if not cal_texts and doc.text and "BEGIN:VCALENDAR" in doc.text:
        cal_texts.append(doc.text)

    if not cal_texts:
        return

    body_tzs = {
        _TZ_ALIASES[m.group(1).lower()]
        for m in _BODY_TZ_RE.finditer(doc.text or "")
        if m.group(1).lower() in _TZ_ALIASES
    }

    for cal_txt in cal_texts:
        dt_start: datetime.datetime | None = None
        dt_end: datetime.datetime | None = None
        start_line = ""

        for m in _ICAL_PROP_RE.finditer(cal_txt):
            prop = m.group(1).upper()
            params = m.group(2) or ""
            val = m.group(3).strip()
            line = m.group(0).strip()

            tz_m = re.search(r"TZID=([^;:\r\n]+)", params, re.IGNORECASE)
            if tz_m:
                tzid = tz_m.group(1).strip()
                canon_tz = _TZ_ALIASES.get(tzid.lower(), tzid)
                if body_tzs and canon_tz not in body_tzs:
                    _add_unique(
                        out,
                        seen,
                        "date_conflict",
                        f"Calendar TZID '{tzid}' disagrees with email body timezone {sorted(body_tzs)}",
                        line,
                    )

            try:
                parsed_dt = _parse_ical_dt(val)
            except ValueError as exc:
                _add_unique(out, seen, "bad_date", f"Invalid {prop} date '{val}': {exc}", line)
                continue

            if prop == "DTSTART":
                dt_start = parsed_dt
                start_line = line
            elif prop == "DTEND":
                dt_end = parsed_dt
                if dt_start is not None and dt_end < dt_start:
                    _add_unique(
                        out,
                        seen,
                        "bad_date",
                        f"Calendar DTEND ({dt_end.isoformat()}) is before DTSTART ({dt_start.isoformat()})",
                        f"{start_line} | {line}",
                    )


def _check_records_ok(
    records: list[dict[str, Any]],
    out: list[Finding],
    seen: set[tuple[str, str]],
    *,
    today: datetime.date,
) -> None:
    n_rows = len(records)
    key_non_empty_counts: dict[str, int] = {}
    for rec in records:
        for k, v in rec.items():
            if v is not None and str(v).strip() != "":
                key_non_empty_counts[k] = key_non_empty_counts.get(k, 0) + 1

    required_like = {
        "id", "txn_id", "transaction_id", "export_id",
        "sensor_id", "device_id", "entity_id",
        "name", "title", "email", "date", "timestamp", "amount", "total",
    }
    unit_tracker: dict[str, dict[str, set[str]]] = {}  # col -> {group: {unit}}
    last_ts_by_entity: dict[str, str] = {}
    numeric_col_sums: dict[str, float] = {}

    for idx, rec in enumerate(records):
        snip = json.dumps(rec, default=str)[:200]

        # Check if this is a summary "Total" row
        first_val = str(next(iter(rec.values()), "")).strip().lower() if rec else ""
        is_total_row = first_val in ("total", "sum", "grand total")
        if is_total_row and idx > 0:
            for k, v in rec.items():
                fval = _to_float(v)
                if fval is not None and k in numeric_col_sums:
                    expected = numeric_col_sums[k]
                    if abs(fval - expected) > 0.01 * max(1.0, abs(expected)):
                        _add_unique(
                            out,
                            seen,
                            "csv_total_mismatch",
                            f"Total row '{k}'={fval:g} does not match column sum {expected:g}",
                            snip,
                        )
            continue

        # Blank required fields (including id/sensor_id/device_id)
        for k, cnt in key_non_empty_counts.items():
            if n_rows >= 2 and k.lower().strip() in required_like and cnt >= max(1, n_rows // 2):
                val = rec.get(k)
                if val is None or str(val).strip() == "":
                    _add_unique(
                        out,
                        seen,
                        "blank_required",
                        f"Required-looking field '{k}' is blank at row {idx + 1}",
                        snip,
                    )

        # Arithmetic check: price * quantity == total/amount
        price = _to_float(rec.get("price") if "price" in rec else rec.get("unit_price"))
        qty = _to_float(rec.get("quantity") if "quantity" in rec else rec.get("qty"))
        row_total = _to_float(
            rec.get("total")
            if "total" in rec
            else (rec.get("line_total") if "line_total" in rec else rec.get("amount"))
        )
        if price is not None and qty is not None and row_total is not None:
            expected_prod = price * qty
            if abs(expected_prod - row_total) > 0.01 * max(1.0, abs(expected_prod)):
                _add_unique(
                    out,
                    seen,
                    "arithmetic_mismatch",
                    f"price ({price:g}) * quantity ({qty:g}) = {expected_prod:g} != {row_total:g}",
                    snip,
                )

        # Start/end date check
        start_raw = rec.get("start_date") or rec.get("start")
        end_raw = rec.get("end_date") or rec.get("end")
        if start_raw and end_raw:
            try:
                sd = parse_date_strict(str(start_raw))
                ed = parse_date_strict(str(end_raw))
                if ed < sd:
                    _add_unique(
                        out,
                        seen,
                        "bad_date",
                        f"End date {ed} is before start date {sd}",
                        snip,
                    )
            except ValueError:
                pass

        # Entity key for per-entity time-series ordering
        entity_val = (
            rec.get("sensor_id")
            or rec.get("device_id")
            or rec.get("entity_id")
            or "__global__"
        )
        entity_key = str(entity_val).strip() or "__global__"
        row_unit = str(rec.get("unit") or rec.get("units") or "").strip().lower()

        for k, v in rec.items():
            kl = k.lower().strip()
            sval = str(v).strip() if v is not None else ""
            fval = _to_float(v)

            if fval is not None:
                numeric_col_sums[k] = numeric_col_sums.get(k, 0.0) + fval

            # Impossible numeric values
            if fval is not None:
                if kl in ("quantity", "qty", "age", "price", "unit_price", "salary", "stipend", "count") and fval < 0:
                    _add_unique(
                        out,
                        seen,
                        "impossible_value",
                        f"Negative value for '{k}': {fval:g}",
                        snip,
                    )
                if (kl in ("percentage", "pct", "percent") or "humidity" in kl) and not (0.0 <= fval <= 100.0):
                    _add_unique(
                        out,
                        seen,
                        "impossible_value",
                        f"Value for '{k}' out of [0, 100]: {fval:g}",
                        snip,
                    )
                if "temp" in kl:
                    is_f = row_unit in ("f", "°f", "fahrenheit")
                    lo, hi = (-80.0, 140.0) if is_f else (-60.0, 60.0)
                    if not (lo <= fval <= hi):
                        _add_unique(
                            out,
                            seen,
                            "impossible_value",
                            f"Temperature '{k}' out of plausible range [{lo:g}, {hi:g}]: {fval:g}",
                            snip,
                        )
                if kl not in ("id", "year", "grad_year", "grad_year_min", "grad_year_max") and fval >= 9999:
                    _add_unique(
                        out,
                        seen,
                        "impossible_value",
                        f"Sentinel/implausible reading in '{k}': {fval:g} >= 9999",
                        snip,
                    )

            # Future publication date & impossible dates
            if any(tok in kl for tok in ("date", "published", "posted", "created", "deadline", "timestamp")):
                if _YEAR_LETTER_O_RE.search(sval):
                    _add_unique(out, seen, "bad_date", f"Year contains letter O in '{k}': '{sval}'", snip)
                elif sval and re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$", sval):
                    try:
                        parsed_d = parse_date_strict(sval)
                        if any(pub in kl for pub in ("published", "posted")) and parsed_d > today:
                            _add_unique(
                                out,
                                seen,
                                "bad_date",
                                f"Future publication date in '{k}': {parsed_d} > {today}",
                                snip,
                            )
                    except ValueError as exc:
                        _add_unique(out, seen, "bad_date", f"Invalid date in '{k}': '{sval}' ({exc})", snip)

            # Timestamp ordering per entity in JSON/CSV
            if kl in ("timestamp", "ts", "time", "created_at", "recorded_at") and sval:
                prev_ts = last_ts_by_entity.get(entity_key)
                if prev_ts is not None and sval < prev_ts:
                    _add_unique(
                        out,
                        seen,
                        "timestamp_order",
                        f"Timestamp '{sval}' for '{entity_key}' is earlier than '{prev_ts}'",
                        snip,
                    )
                last_ts_by_entity[entity_key] = sval

            # Unit mixing within the same column
            ut = _extract_unit_token(v, col_name=k)
            if ut is not None:
                grp, unit_name = ut
                col_groups = unit_tracker.setdefault(k, {})
                col_groups.setdefault(grp, set()).add(unit_name)
                if len(col_groups[grp]) > 1:
                    _add_unique(
                        out,
                        seen,
                        "unit_mix",
                        f"Mixed {grp} units in '{k}': {', '.join(sorted(col_groups[grp]))}",
                        snip,
                    )


def _check_text_quality(
    text: str,
    out: list[Finding],
    seen: set[tuple[str, str]],
) -> None:
    # 1. Impossible YYYY-MM-DD dates and letter-O years
    for m in _ISO_DATE_LIKE_RE.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            datetime.date(y, mo, d)
        except ValueError:
            _add_unique(
                out,
                seen,
                "bad_date",
                f"Impossible calendar date '{m.group(0)}'",
                text[max(0, m.start() - 30):m.end() + 30],
            )
    for m in _YEAR_LETTER_O_RE.finditer(text):
        _add_unique(
            out,
            seen,
            "bad_date",
            f"Year contains letter O: '{m.group(0)}'",
            text[max(0, m.start() - 30):m.end() + 30],
        )

    # 2. Bills / invoices arithmetic: Subtotal + VAT/Tax != Total
    m_sub = _SUBTOTAL_RE.search(text)
    m_vat = _VAT_RE.search(text)
    m_tot = _TOTAL_RE.search(text)
    if m_sub and m_vat and m_tot:
        sub_v = _to_float(m_sub.group(1))
        vat_v = _to_float(m_vat.group(1))
        tot_v = _to_float(m_tot.group(1))
        if sub_v is not None and vat_v is not None and tot_v is not None:
            if abs((sub_v + vat_v) - tot_v) > 0.01 * max(1.0, abs(tot_v)):
                _add_unique(
                    out,
                    seen,
                    "arithmetic_mismatch",
                    f"Subtotal ({sub_v:g}) + VAT/Tax ({vat_v:g}) = {sub_v + vat_v:g} != Total ({tot_v:g})",
                    f"{m_sub.group(0)} | {m_vat.group(0)} | {m_tot.group(0)}",
                )

    # 3. Inline price x qty = total mismatches
    for m in _INLINE_MUL_RE.finditer(text):
        a = _to_float(m.group(1))
        b = _to_float(m.group(2))
        c = _to_float(m.group(3))
        if a is not None and b is not None and c is not None:
            if abs((a * b) - c) > 0.01 * max(1.0, abs(a * b)):
                _add_unique(
                    out,
                    seen,
                    "arithmetic_mismatch",
                    f"{a:g} x {b:g} = {a * b:g} != {c:g}",
                    m.group(0),
                )

    # 4. Tabular price * quantity != total in text/HTML-extracted lines
    lines = text.splitlines()
    p_idx = q_idx = t_idx = None
    for line in lines:
        cells = [c.strip() for c in re.split(r"\s*\|\s*|\t+|\s{2,}", line.strip()) if c.strip()]
        if len(cells) >= 3:
            low_cells = [c.lower() for c in cells]
            if any("price" in c for c in low_cells) and any(c in ("qty", "quantity") for c in low_cells) and any("total" in c or "amount" in c for c in low_cells):
                p_idx = next(i for i, c in enumerate(low_cells) if "price" in c)
                q_idx = next(i for i, c in enumerate(low_cells) if c in ("qty", "quantity"))
                t_idx = next(i for i, c in enumerate(low_cells) if "total" in c or "amount" in c)
                continue
            if p_idx is not None and q_idx is not None and t_idx is not None and max(p_idx, q_idx, t_idx) < len(cells):
                pv = _to_float(cells[p_idx])
                qv = _to_float(cells[q_idx])
                tv = _to_float(cells[t_idx])
                if pv is not None and qv is not None and tv is not None:
                    if abs((pv * qv) - tv) > 0.01 * max(1.0, abs(pv * qv)):
                        _add_unique(
                            out,
                            seen,
                            "arithmetic_mismatch",
                            f"Table row {pv:g} x {qv:g} = {pv * qv:g} != {tv:g}",
                            line.strip()[:200],
                        )

    # 5. Deadline date conflict (2+ distinct dates near deadline keywords)
    found_dates: dict[str, str] = {}
    for m in _DATE_EXPR_RE.finditer(text):
        cand_str = m.group(1).strip()
        win_start = max(0, m.start() - 45)
        window = text[win_start : m.start()]
        sent_breaks = list(re.finditer(r"[.!?\n]\s*", window))
        if sent_breaks:
            window = window[sent_breaks[-1].end():]
        if not _DEADLINE_KW_RE.search(window):
            continue
        try:
            iso = parse_date_strict(cand_str).isoformat()
            found_dates.setdefault(iso, (window.strip() + " " + cand_str).strip())
        except ValueError:
            continue

    if len(found_dates) >= 2:
        _add_unique(
            out,
            seen,
            "date_conflict",
            f"Conflicting deadline dates found: {', '.join(sorted(found_dates))}",
            " | ".join(found_dates.values())[:200],
        )

    # 6. Backwards ISO timestamps in sequential log/transcript lines
    prev_ts: str | None = None
    for m in _ISO_TS_RE.finditer(text):
        cur_ts = m.group(1)
        if prev_ts is not None and cur_ts < prev_ts:
            _add_unique(
                out,
                seen,
                "timestamp_order",
                f"Timestamp {cur_ts} precedes earlier timestamp {prev_ts}",
                text[max(0, m.start() - 30):m.end() + 30],
            )
        prev_ts = cur_ts
