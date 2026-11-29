"""
campusos/quality.py – deterministic data-quality checks for ingested documents.

Normalizes reader warnings and detects structural/numeric/temporal anomalies
without LLM calls or network access.
"""

from __future__ import annotations

import datetime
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
    "celsius": ("temp", "c"),
    "f": ("temp", "f"),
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


def _extract_unit_token(val: Any) -> tuple[str, str] | None:
    s = str(val or "").strip().lower()
    if not s:
        return None
    for sym in ("$", "₹", "€", "£"):
        if sym in s:
            return _UNIT_GROUPS[sym]
    m = re.search(r"\b(kg|kilograms?|lbs?|pounds?|km|miles?|mi|celsius|fahrenheit|usd|inr|eur|gbp)\b", s)
    if m:
        return _UNIT_GROUPS.get(m.group(1))
    if s in _UNIT_GROUPS:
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

    # 4. Inspect visible text for date conflicts, impossible dates, backwards timestamps
    if doc.text:
        _check_text_quality(doc.text, out, seen)

    return out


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

    required_like = {"id", "name", "title", "email", "date", "amount", "total"}
    unit_tracker: dict[str, dict[str, set[str]]] = {}  # col -> {group: {unit}}
    last_ts: str | None = None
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

        # Blank required fields (skip total rows)
        for k, cnt in key_non_empty_counts.items():
            if n_rows >= 2 and k.lower() in required_like and cnt >= max(1, n_rows // 2):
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

        for k, v in rec.items():
            kl = k.lower()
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
                if kl in ("percentage", "pct", "percent") and not (0.0 <= fval <= 100.0):
                    _add_unique(
                        out,
                        seen,
                        "impossible_value",
                        f"Percentage '{k}' out of [0, 100]: {fval:g}",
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

            # Timestamp ordering in JSON/CSV
            if kl in ("timestamp", "ts", "time", "created_at") and sval:
                if last_ts is not None and sval < last_ts:
                    _add_unique(
                        out,
                        seen,
                        "timestamp_order",
                        f"Timestamp '{sval}' is earlier than previous '{last_ts}'",
                        snip,
                    )
                last_ts = sval

            # Unit mixing within the same column
            ut = _extract_unit_token(v)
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

    # 2. Deadline date conflict (2+ distinct dates near deadline keywords)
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

    # 3. Backwards ISO timestamps in sequential log/transcript lines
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
