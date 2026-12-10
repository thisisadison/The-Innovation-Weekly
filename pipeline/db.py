"""SQLite storage: fetched candidates (so issues can be re-screened without calling PubMed again)
and the weekly reports. The JSON files in data/<section>/<week>.json remain the source of truth for the site."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS candidates (
    journal_slug TEXT NOT NULL,
    week_id TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    data_json TEXT NOT NULL,
    PRIMARY KEY(journal_slug, week_id)
);

CREATE TABLE IF NOT EXISTS weekly_reports (
    journal_slug TEXT NOT NULL,
    week_id TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    synthesizer_mode TEXT NOT NULL,
    report_json TEXT NOT NULL,
    PRIMARY KEY(journal_slug, week_id)
);
"""


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA_SQL)
        conn.commit()


@contextmanager
def get_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    init_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def save_candidates(conn: sqlite3.Connection, journal_slug: str, week_id: str, candidates: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO candidates (journal_slug, week_id, fetched_at, data_json) VALUES (?, ?, ?, ?)",
        (journal_slug, week_id, dt.datetime.now(dt.timezone.utc).isoformat(), json.dumps(candidates, ensure_ascii=False)),
    )
    conn.commit()


def load_candidates(conn: sqlite3.Connection, journal_slug: str, week_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT data_json FROM candidates WHERE journal_slug = ? AND week_id = ?", (journal_slug, week_id)
    ).fetchone()
    return json.loads(row["data_json"]) if row else None


def save_weekly_report(
    conn: sqlite3.Connection,
    journal_slug: str,
    week_id: str,
    generated_at: str,
    synthesizer_mode: str,
    report: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO weekly_reports (journal_slug, week_id, generated_at, synthesizer_mode, report_json) VALUES (?, ?, ?, ?, ?)",
        (journal_slug, week_id, generated_at, synthesizer_mode, json.dumps(report, ensure_ascii=False)),
    )
    conn.commit()
