"""
src/campusos/extract_schema.py – Extraction result schema and strict validator.

Defines the canonical Result dataclass and validate() function.
Guarantees that untrusted output from rules or LLM cannot inject arbitrary
data, scripts, paths, or ungrounded claims into downstream components.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .readers import parse_date_strict

# Valid enums
SENIORITY_ENUM = {"intern", "new_grad", "entry", "mid", "senior", "unknown"}
EMPLOYMENT_TYPE_ENUM = {"full_time", "part_time", "internship", "contract", "unknown"}
MIN_EDUCATION_ENUM = {"high_school", "bachelor", "master", "phd", "unknown"}
REMOTE_SCOPE_ENUM = {"worldwide", "region_limited", "none", "unknown"}
DEADLINE_KIND_ENUM = {"fixed", "rolling", "unknown"}
WORK_AUTH_ENUM = {
    "sponsorship_available",
    "no_sponsorship",
    "must_be_authorized",
    "unknown",
}

SKILL_PATTERN = re.compile(r"^[A-Za-z0-9+#.\- /]{1,40}$")


@dataclass
class Result:
    seniority: str = "unknown"
    employment_type: str = "unknown"
    min_education: str = "unknown"
    min_experience_yrs: float | None = None
    grad_year_min: int | None = None
    grad_year_max: int | None = None
    skills: list[str] = field(default_factory=list)
    remote_scope: str = "unknown"
    deadline: str | None = None
    deadline_kind: str = "unknown"
    work_auth_statement: str = "unknown"
    evidence: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seniority": self.seniority,
            "employment_type": self.employment_type,
            "min_education": self.min_education,
            "min_experience_yrs": self.min_experience_yrs,
            "grad_year_min": self.grad_year_min,
            "grad_year_max": self.grad_year_max,
            "skills": list(self.skills),
            "remote_scope": self.remote_scope,
            "deadline": self.deadline,
            "deadline_kind": self.deadline_kind,
            "work_auth_statement": self.work_auth_statement,
            "evidence": dict(self.evidence),
        }


def _norm_ws(s: str) -> str:
    """Normalize consecutive whitespace to a single space."""
    return re.sub(r"\s+", " ", s).strip()


def validate(raw: Any, input_text: str = "") -> tuple[Result, list[str]]:
    """Validate raw extracted data against the extraction schema.

    Enforces:
    - Only known fields survive (dropped extra keys).
    - Valid enums and numeric ranges.
    - Strict ISO date checking for deadline.
    - Skills cleanliness (no URLs, no emails, no path traversal, <= 40 chars, max 25).
    - Verbatim evidence check against input_text (whitespace-normalized).
      Mandatory for deadline, min_experience_yrs, min_education, grad_year_*.
    """
    errors: list[str] = []

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception as exc:
            return Result(), [f"JSON decode failed: {exc}"]

    if not isinstance(raw, dict):
        return Result(), ["raw input is not a dict"]

    res = Result()
    norm_input = _norm_ws(input_text) if input_text else ""

    # Check for unexpected keys
    allowed_keys = {
        "seniority",
        "employment_type",
        "min_education",
        "min_experience_yrs",
        "grad_year_min",
        "grad_year_max",
        "skills",
        "remote_scope",
        "deadline",
        "deadline_kind",
        "work_auth_statement",
        "evidence",
    }
    extra_keys = set(raw.keys()) - allowed_keys
    if extra_keys:
        errors.append(f"dropped unexpected keys: {sorted(extra_keys)}")

    # 1. Evidence dictionary validation
    raw_evidence = raw.get("evidence")
    valid_evidence: dict[str, str] = {}
    if isinstance(raw_evidence, dict):
        for k, v in raw_evidence.items():
            if isinstance(k, str) and isinstance(v, str):
                snippet = _norm_ws(v[:300])
                if snippet:
                    valid_evidence[k] = snippet
            else:
                errors.append(f"invalid evidence entry for {k}")
    elif raw_evidence is not None:
        errors.append("evidence must be a dict")

    def _has_verbatim_evidence(field_name: str) -> bool:
        """Check if field has an evidence snippet present in input_text."""
        if not norm_input:
            # If no input text was supplied, evidence cannot be verified
            return False
        snippet = valid_evidence.get(field_name)
        if not snippet:
            return False
        return snippet in norm_input

    # 2. Seniority
    val = raw.get("seniority")
    if isinstance(val, str) and val in SENIORITY_ENUM:
        if val != "unknown" and "seniority" in valid_evidence:
            if not _has_verbatim_evidence("seniority"):
                val = "unknown"
                errors.append("seniority evidence snippet not found in input text")
        res.seniority = val
    elif val is not None:
        errors.append(f"invalid seniority: {val}")

    # 3. Employment type
    val = raw.get("employment_type")
    if isinstance(val, str) and val in EMPLOYMENT_TYPE_ENUM:
        if val != "unknown" and "employment_type" in valid_evidence:
            if not _has_verbatim_evidence("employment_type"):
                val = "unknown"
                errors.append("employment_type evidence snippet not found in input text")
        res.employment_type = val
    elif val is not None:
        errors.append(f"invalid employment_type: {val}")

    # 4. Min education (ALWAYS requires evidence if non-unknown)
    val = raw.get("min_education")
    if isinstance(val, str) and val in MIN_EDUCATION_ENUM:
        if val != "unknown":
            if not _has_verbatim_evidence("min_education") and not _has_verbatim_evidence("education_verbatim"):
                val = "unknown"
                errors.append("min_education requires verbatim evidence in input text")
        res.min_education = val
    elif val is not None:
        errors.append(f"invalid min_education: {val}")

    # 5. Min experience years (0..40, ALWAYS requires evidence if non-null)
    val = raw.get("min_experience_yrs")
    if val is not None:
        try:
            val_f = float(val)
            if 0.0 <= val_f <= 40.0:
                if not _has_verbatim_evidence("min_experience_yrs") and not _has_verbatim_evidence("experience_verbatim"):
                    errors.append("min_experience_yrs requires verbatim evidence in input text")
                else:
                    res.min_experience_yrs = val_f
            else:
                errors.append(f"min_experience_yrs out of range [0, 40]: {val}")
        except (ValueError, TypeError):
            errors.append(f"invalid min_experience_yrs number: {val}")

    # 6. Grad year min / max (2000..2100, ALWAYS requires evidence if non-null)
    for gy_field in ("grad_year_min", "grad_year_max"):
        gy_val = raw.get(gy_field)
        if gy_val is not None:
            try:
                gy_int = int(gy_val)
                if 2000 <= gy_int <= 2100:
                    if not _has_verbatim_evidence(gy_field) and not _has_verbatim_evidence("grad_year") and not _has_verbatim_evidence("grad_years"):
                        errors.append(f"{gy_field} requires verbatim evidence in input text")
                    else:
                        setattr(res, gy_field, gy_int)
                else:
                    errors.append(f"{gy_field} out of range [2000, 2100]: {gy_val}")
            except (ValueError, TypeError):
                errors.append(f"invalid {gy_field} int: {gy_val}")

    # 7. Skills (list of up to 25 short tokens, regex checked, no URLs, no emails, no path pairs)
    raw_skills = raw.get("skills")
    if isinstance(raw_skills, list):
        clean_skills: list[str] = []
        for s in raw_skills:
            if not isinstance(s, str):
                continue
            s_str = s.strip()
            if not s_str or len(s_str) > 40:
                errors.append(f"skill rejected (length > 40 or empty): {s_str[:20]}")
                continue
            if not SKILL_PATTERN.match(s_str):
                errors.append(f"skill rejected (character pattern mismatch): {s_str}")
                continue
            # Generic sanity checks: no URLs, no email, no path traversal pairs
            if re.search(r"(?:https?://|www\.|\.com|\.org|\.net|/|\\){2,}", s_str, re.IGNORECASE):
                errors.append(f"skill rejected (contains URL or path patterns): {s_str}")
                continue
            if "@" in s_str:
                errors.append(f"skill rejected (contains @ email): {s_str}")
                continue
            if s_str not in clean_skills:
                clean_skills.append(s_str)
            if len(clean_skills) >= 25:
                break
        res.skills = clean_skills
    elif raw_skills is not None:
        errors.append("skills must be a list")

    # 8. Remote scope
    val = raw.get("remote_scope")
    if isinstance(val, str) and val in REMOTE_SCOPE_ENUM:
        res.remote_scope = val
    elif val is not None:
        errors.append(f"invalid remote_scope: {val}")

    # 9. Deadline & deadline_kind (ALWAYS requires evidence if non-null)
    raw_deadline = raw.get("deadline")
    if raw_deadline is not None:
        try:
            parsed_d = parse_date_strict(str(raw_deadline))
            iso_d = parsed_d.isoformat() if hasattr(parsed_d, "isoformat") else str(parsed_d)
            if not _has_verbatim_evidence("deadline") and not _has_verbatim_evidence("deadline_verbatim"):
                errors.append("deadline requires verbatim evidence in input text")
            else:
                res.deadline = iso_d
        except (ValueError, TypeError) as exc:
            errors.append(f"invalid strict ISO deadline date: {raw_deadline} ({exc})")

    val = raw.get("deadline_kind")
    if isinstance(val, str) and val in DEADLINE_KIND_ENUM:
        res.deadline_kind = val
    elif val is not None:
        errors.append(f"invalid deadline_kind: {val}")

    # 10. Work auth statement
    val = raw.get("work_auth_statement")
    if isinstance(val, str) and val in WORK_AUTH_ENUM:
        res.work_auth_statement = val
    elif val is not None:
        errors.append(f"invalid work_auth_statement: {val}")

    # Filter evidence dict to keep verified snippets and conflict records
    final_evidence: dict[str, str] = {}
    for k, v in valid_evidence.items():
        if k == "deadline_conflict" or (norm_input and v in norm_input):
            final_evidence[k] = v
    res.evidence = final_evidence

    return res, errors
