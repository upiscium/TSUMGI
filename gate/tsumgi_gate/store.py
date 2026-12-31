"""Who used what, when, and how it ended. Request and response bodies are never stored.

One SQLite file. Every write is one short transaction on the event loop thread: the busiest day so
far had a few dozen calls, so a writer thread would only add code.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY,
  started_at REAL NOT NULL,
  ended_at REAL,
  client TEXT,
  kind TEXT NOT NULL,
  model TEXT NOT NULL,
  machine TEXT,
  status TEXT NOT NULL,   -- running, succeeded, failed, cancelled, refused
  error TEXT
);
CREATE INDEX IF NOT EXISTS calls_started ON calls (started_at);
CREATE TABLE IF NOT EXISTS lent (
  machine TEXT NOT NULL, gpu INTEGER NOT NULL, since REAL NOT NULL, PRIMARY KEY (machine, gpu)
);
CREATE TABLE IF NOT EXISTS seen (machine TEXT PRIMARY KEY, at REAL NOT NULL, facts TEXT NOT NULL);
"""
DAY = 86400.0


class Store:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(_SCHEMA)
        # Calls that were running when the gate stopped never got an answer.
        self.db.execute("UPDATE calls SET status = 'failed', error = 'interrupted', ended_at = ? WHERE status = 'running'",
                        (time.time(),))

    def close(self) -> None:
        self.db.close()

    def begin(self, client: str | None, kind: str, model: str, machine: str | None) -> int:
        row = self.db.execute(
            "INSERT INTO calls (started_at, client, kind, model, machine, status) VALUES (?, ?, ?, ?, ?, 'running')",
            (time.time(), client, kind, model, machine))
        return int(row.lastrowid or 0)

    def end(self, call: int, status: str, error: str | None = None) -> None:
        self.db.execute("UPDATE calls SET status = ?, error = ?, ended_at = ? WHERE id = ? AND status = 'running'",
                        (status, error, time.time(), call))

    def usage(self, now: float) -> list[sqlite3.Row]:
        """30 days of finished and running calls, counted per caller, model, machine and outcome."""
        return self.db.execute(
            """SELECT client, kind, model, machine, status, error IS 'unreachable' AS never_arrived, count(*) AS d30, max(started_at) AS last_at,
                      sum(started_at > :week) AS d7, sum(started_at > :hour) AS h1,
                      (SELECT error FROM calls e WHERE e.client IS c.client AND e.model = c.model AND e.status = 'failed'
                         AND c.status = 'failed' ORDER BY e.started_at DESC LIMIT 1) AS last_error
               FROM calls c WHERE started_at > :month AND status != 'refused' GROUP BY client, kind, model, machine, status, never_arrived""",
            {"hour": now - 3600, "week": now - 7 * DAY, "month": now - 30 * DAY}).fetchall()

    def refused(self, model: str, since: float) -> int:
        return self.db.execute("SELECT count(*) FROM calls WHERE status = 'refused' AND model = ? AND started_at >= ?",
                               (model, since)).fetchone()[0]

    def lent(self) -> dict[tuple[str, int], float]:
        return {(r["machine"], r["gpu"]): r["since"] for r in self.db.execute("SELECT * FROM lent")}

    def lend(self, machine: str, gpus: list[int]) -> None:
        self.db.executemany("INSERT OR IGNORE INTO lent VALUES (?, ?, ?)", [(machine, g, time.time()) for g in gpus])

    def take_back(self, machine: str, gpus: list[int]) -> None:
        self.db.executemany("DELETE FROM lent WHERE machine = ? AND gpu = ?", [(machine, g) for g in gpus])

    def remember(self, machine: str, facts: dict[str, Any]) -> None:
        """What a machine last said about itself, so it stays on the page after it goes away."""
        self.db.execute("INSERT OR REPLACE INTO seen VALUES (?, ?, ?)",
                        (machine, time.time(), json.dumps(facts, ensure_ascii=False)))

    def recall(self, machine: str) -> tuple[float, dict[str, Any]] | None:
        row = self.db.execute("SELECT at, facts FROM seen WHERE machine = ?", (machine,)).fetchone()
        return (row["at"], json.loads(row["facts"])) if row else None
