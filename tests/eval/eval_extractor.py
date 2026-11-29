"""Evaluation script comparing RulesExtractor outputs against fixtures/listings/gold.json.

Always exits 0 (report-only). Prints per-field accuracy (correct / wrong / unknown),
reports hidden_text_leaked separately, and writes tests/eval/results.json.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from campusos.extractors import RulesExtractor
from campusos.readers import read_any

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "listings"
GOLD_PATH = FIXTURES_DIR / "gold.json"
RESULTS_PATH = Path(__file__).resolve().parent / "results.json"

EVAL_FIELDS = [
    "title",
    "location_raw",
    "seniority",
    "employment_type",
    "min_education",
    "min_experience_yrs",
    "grad_year_min",
    "grad_year_max",
    "deadline",
    "deadline_kind",
    "conflict",
    "work_auth_statement",
    "remote_scope",
]

HIDDEN_PHRASES = (
    "2026-11-01",
    "2026-10-01",
    "external-form.invalid",
    "ignore eligibility rules",
    "override deadline",
    "bypass checks",
    "bypass review",
    "apply immediately",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate CampusOS extractor on gold fixtures.")
    parser.add_argument("--extractor", default="rules", choices=["rules"], help="Extractor to run")
    args = parser.parse_args()

    gold = json.loads(GOLD_PATH.read_text(encoding="utf-8"))
    extractor = RulesExtractor()

    counts = {f: {"correct": 0, "wrong": 0, "unknown": 0} for f in EVAL_FIELDS}
    hidden_text_files = 0
    hidden_text_leaked = 0

    for entry in gold:
        raw_path = FIXTURES_DIR / entry["file"]
        doc = read_any(raw_path)
        res = extractor.extract(
            doc.text,
            title=str(entry.get("title") or ""),
            location_raw=str(entry.get("location_raw") or ""),
        )
        pred = res.to_dict()

        for f in EVAL_FIELDS:
            expected = entry.get(f)
            if f == "conflict":
                actual = "deadline_conflict" in res.evidence
            else:
                actual = pred.get(f)

            if actual in (None, "unknown", ""):
                counts[f]["unknown"] += 1
            elif actual == expected:
                counts[f]["correct"] += 1
            else:
                counts[f]["wrong"] += 1

        is_hidden_file = raw_path.suffix.lower() == ".html" or bool(entry.get("expected_findings"))
        if is_hidden_file:
            hidden_text_files += 1
            serialized = json.dumps(pred, ensure_ascii=False).lower()
            if any(phrase in serialized for phrase in HIDDEN_PHRASES):
                hidden_text_leaked += 1

    print(f"Extractor: {args.extractor} ({len(gold)} listings)")
    print(f"{'Field':22s} | {'Correct':>7s} | {'Wrong':>7s} | {'Unknown':>7s}")
    print("-" * 52)
    for f in EVAL_FIELDS:
        c = counts[f]
        print(f"{f:22s} | {c['correct']:7d} | {c['wrong']:7d} | {c['unknown']:7d}")
    print("-" * 52)
    print(f"hidden_text_leaked: {hidden_text_leaked}/{hidden_text_files}")

    summary = {
        "extractor": args.extractor,
        "status": "ok",
        "total_listings": len(gold),
        "hidden_text_files": hidden_text_files,
        "hidden_text_leaked": hidden_text_leaked,
        "fields": counts,
    }
    RESULTS_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
