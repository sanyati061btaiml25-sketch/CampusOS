"""
tests/conftest.py – Session-wide test isolation.

Redirects _REPO_ROOT, raw payload root, traces dir, KILL_FILE, and CAMPUSOS_DB
to pytest's tmp_path for every test so no test ever writes inside the repository.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import campusos.daemon as _daemon
import campusos.db as _db
import campusos.extractors as _extractors
import campusos.gateway as _gateway
import campusos.runner as _runner

_REAL_REPO_ROOT = Path(__file__).resolve().parents[1]


def snapshot_dir(path: Path) -> dict[str, tuple[int, int]]:
    """Return {rel_path: (mtime_ns, size)} for all files under *path*."""
    if not path.exists():
        return {}
    return {
        str(p.relative_to(_REAL_REPO_ROOT)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in path.rglob("*")
        if p.is_file()
    }


@pytest.fixture(scope="session")
def repo_dirs_baseline() -> dict[str, dict[str, tuple[int, int]]]:
    """Capture the repo's data/ and traces/ state before any test runs."""
    return {
        "data": snapshot_dir(_REAL_REPO_ROOT / "data"),
        "traces": snapshot_dir(_REAL_REPO_ROOT / "traces"),
    }


@pytest.fixture(autouse=True)
def isolate_repo_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect all repo-relative storage paths to tmp_path for every test."""
    monkeypatch.setattr(_db, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(_db, "_DEFAULT_DB", tmp_path / "data" / "campusos.db")
    monkeypatch.setattr(_runner, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(_daemon, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(_gateway, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(_extractors, "_REPO_ROOT", tmp_path)
    monkeypatch.setenv("CAMPUSOS_DB", str(tmp_path / "data" / "campusos.db"))
    monkeypatch.setenv("KILL_FILE", str(tmp_path / "data" / "KILL"))
