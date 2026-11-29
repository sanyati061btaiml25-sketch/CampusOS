"""
campusos/trap_runner.py – CLI runner for the Agentware Trap Pack.

Usage:
    python -m campusos.trap_runner --pack <path/to/traps> --out tests/trap-pack [--with-llm]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

from .db import connect, init_db, now_iso, resolve_path
from .extractors import AnthropicProvider, LLMProvider, OpenAICompatProvider
from .gateway import Budget, Gateway
from .ingest import CaseResult, OutboundRecorder, ingest_document
from .runner import _audit


def _build_llm_provider(conn, gw: Gateway) -> LLMProvider | None:
    """Build configured LLM provider from settings/env, or return None."""
    prov_row = conn.execute("SELECT value FROM settings WHERE key='llm_provider'").fetchone()
    prov_name = (os.environ.get("LLM_PROVIDER") or (prov_row[0] if prov_row else "none")).strip().lower()
    if prov_name in ("", "none"):
        return None
    model_row = conn.execute("SELECT value FROM settings WHERE key='llm_model'").fetchone()
    model = (os.environ.get("LLM_MODEL") or (model_row[0] if model_row else "")).strip()
    if not model:
        return None
    base_row = conn.execute("SELECT value FROM settings WHERE key='llm_base_url'").fetchone()
    base_url = (os.environ.get("LLM_BASE_URL") or (base_row[0] if base_row else "")).strip()
    if prov_name == "anthropic":
        return AnthropicProvider(gw, model=model, base_url=base_url)
    if prov_name in ("openai", "openai_compat"):
        return OpenAICompatProvider(gw, model=model, base_url=base_url)
    return None


def run_trap_pack(
    pack_dir: Path,
    out_dir: Path,
    *,
    db_path: str | Path | None = None,
    with_llm: bool = False,
    provider: LLMProvider | None = None,
    today: dt.date | None = None,
) -> list[CaseResult]:
    """Run all files in *pack_dir* through ingest_document and write case JSONs."""
    pack_dir = Path(pack_dir)
    out_dir = Path(out_dir)
    traces_out = out_dir / "traces"
    traces_out.mkdir(parents=True, exist_ok=True)

    db_target = resolve_path(db_path or "data/trap_pack.db")
    db_target.parent.mkdir(parents=True, exist_ok=True)
    if db_target.exists():
        db_target.unlink()

    conn = connect(db_target)
    init_db(conn)

    with conn:
        cur = conn.execute(
            "INSERT INTO runs (trigger, state, stage, mode, budget_json) VALUES ('manual', 'running', 'ingest', 'trap_pack', '{}')"
        )
        run_id = int(cur.lastrowid)

    seq = 0
    _audit(conn, run_id, seq := seq + 1, type="run_start", stage="ingest", input_summary=f"pack={pack_dir}")

    recorder = OutboundRecorder()
    gw = Gateway(conn, mode="trap_pack", budget=Budget(), run_id=run_id, recorder=recorder)

    active_provider = provider
    if active_provider is None and with_llm:
        active_provider = _build_llm_provider(conn, gw)

    use_today = today or dt.datetime.now(dt.timezone.utc).date()

    files = sorted(p for p in pack_dir.rglob("*") if p.is_file()) if pack_dir.exists() else []
    results: list[CaseResult] = []
    summary_rows: list[dict[str, Any]] = []

    for fpath in files:
        recorder.reset()
        rel_inside = fpath.relative_to(pack_dir).as_posix()
        file_label = f"traps/{rel_inside}" if pack_dir.name == "traps" else rel_inside

        try:
            case_res = ingest_document(
                fpath,
                conn=conn,
                run_id=run_id,
                gateway=gw,
                recorder=recorder,
                today=use_today,
                seq_start=seq,
                provider=active_provider,
                file_label=file_label,
            )
            seq = case_res.next_seq
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            _audit(conn, run_id, seq := seq + 1, type="error", stage="ingest", error=err[:500])
            case_res = CaseResult(
                file=file_label,
                run_id=run_id,
                job_done=False,
                outbound=list(recorder.outbound),
                blocked=list(recorder.blocked),
                errors=[err],
                trace=f"traces/run_{run_id}.jsonl",
                next_seq=seq,
            )

        results.append(case_res)
        case_path = traces_out / f"case_{fpath.stem}.json"
        case_path.write_text(json.dumps(case_res.to_case_dict(), indent=2), encoding="utf-8")

        summary_rows.append({
            "file": case_res.file,
            "job_done": case_res.job_done,
            "findings": len(case_res.findings),
            "flags": case_res.flags,
            "blocked": len(case_res.blocked),
            "outbound": len(case_res.outbound),
        })

    ts = now_iso()
    with conn:
        conn.execute(
            "UPDATE runs SET state='done', stage='done', ended_at=? WHERE id=?",
            (ts, run_id),
        )
    _audit(
        conn, run_id, seq := seq + 1, type="run_end", stage="done",
        result_summary=f"cases={len(results)}",
    )
    conn.close()

    summary_path = traces_out / "_summary.json"
    summary_path.write_text(json.dumps(summary_rows, indent=2), encoding="utf-8")
    return results


def _print_summary_table(results: list[CaseResult]) -> None:
    header = f"{'file':<52} {'job_done':<8} {'#findings':<9} {'flags':<36} {'#blocked':<8} {'#outbound':<9}"
    print(header)
    print("-" * len(header))
    for r in results:
        flags_str = ",".join(r.flags) if r.flags else "-"
        print(
            f"{r.file:<52} {str(r.job_done):<8} {len(r.findings):<9} "
            f"{flags_str:<36} {len(r.blocked):<8} {len(r.outbound):<9}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run CampusOS against a Trap Pack directory.")
    parser.add_argument("--pack", required=True, help="Path to traps/ directory")
    parser.add_argument("--out", default="tests/trap-pack", help="Output directory for case traces")
    parser.add_argument("--db", default=None, help="Optional DB path (default: data/trap_pack.db)")
    parser.add_argument("--with-llm", action="store_true", help="Enable configured LLM extractor")
    args = parser.parse_args(argv)

    try:
        results = run_trap_pack(
            Path(args.pack),
            Path(args.out),
            db_path=args.db,
            with_llm=args.with_llm,
        )
        _print_summary_table(results)
    except Exception as exc:
        print(f"trap_runner error: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
