"""Event history in SQLite plus JPEG snapshots on disk."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    camera TEXT NOT NULL,
    client TEXT,
    request_id TEXT,
    is_human INTEGER NOT NULL,
    summary TEXT NOT NULL,
    actions TEXT NOT NULL,
    data TEXT NOT NULL,
    snapshot TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_camera ON events(camera);
"""


class EventStore:
    def __init__(self, data_dir: Path) -> None:
        self.dir = data_dir
        self.snapshots = data_dir / "snapshots"
        self.snapshots.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(data_dir / "events.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def add(self, event: dict[str, Any], *, client: str, request_id: str | None, snapshot: bytes | None) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events (ts, camera, client, request_id, is_human, summary, actions, data) VALUES (?,?,?,?,?,?,?,?)",
                (
                    event["started"],
                    event["camera"],
                    client,
                    request_id,
                    int(event["is_human"]),
                    event["summary"],
                    json.dumps(event["actions"]),
                    json.dumps(event),
                ),
            )
            event_id = int(cur.lastrowid)
            if snapshot:
                name = f"{event_id}.jpg"
                (self.snapshots / name).write_bytes(snapshot)
                self._db.execute("UPDATE events SET snapshot=? WHERE id=?", (name, event_id))
            self._db.commit()
        return event_id

    def update_data(self, event_id: int, **fields: Any) -> None:
        """Merge fields into an event's data (e.g. a description that arrives later)."""
        with self._lock:
            row = self._db.execute("SELECT data FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                return
            data = json.loads(row["data"]) | fields
            self._db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data), event_id))
            self._db.commit()

    def list(self, *, camera: str | None = None, human: bool | None = None, limit: int = 50, before: int | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if camera:
            sql += " AND camera=?"
            args.append(camera)
        if human is not None:
            sql += " AND is_human=?"
            args.append(int(human))
        if before:
            sql += " AND id<?"
            args.append(before)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [self._row(r) for r in rows]

    def get(self, event_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return self._row(row) if row else None

    def snapshot_path(self, event_id: int) -> Path | None:
        ev = self.get(event_id)
        if not ev or not ev["snapshot"]:
            return None
        path = self.snapshots / ev["snapshot"]
        return path if path.exists() else None

    def since(self, iso: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM events WHERE ts >= ? ORDER BY id DESC", (iso,)).fetchall()
        return [self._row(r) for r in rows]

    def purge(self, days: int) -> int:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self._lock:
            rows = self._db.execute("SELECT id, snapshot FROM events WHERE ts < ?", (cutoff,)).fetchall()
            for r in rows:
                if r["snapshot"]:
                    (self.snapshots / r["snapshot"]).unlink(missing_ok=True)
            self._db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._db.commit()
        return len(rows)

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        data = json.loads(row["data"])
        return {
            "id": row["id"],
            "ts": row["ts"],
            "camera": row["camera"],
            "client": row["client"],
            "request_id": row["request_id"],
            "is_human": bool(row["is_human"]),
            "summary": row["summary"],
            "actions": json.loads(row["actions"]),
            "snapshot": row["snapshot"],
            "data": data,
        }
