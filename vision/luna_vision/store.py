"""Event history in SQLite plus JPEG snapshots on disk."""

from __future__ import annotations

import json
import shutil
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
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,            -- face | body
    vec BLOB NOT NULL,             -- float32
    day TEXT NOT NULL,             -- local date; clothing only matches the same day
    event_id INTEGER,
    track_id INTEGER,
    ts TEXT NOT NULL,
    image TEXT
);
CREATE INDEX IF NOT EXISTS samples_person ON samples(person_id);
CREATE INDEX IF NOT EXISTS samples_track ON samples(event_id, track_id);
"""


class EventStore:
    def __init__(self, data_dir: Path) -> None:
        self.dir = data_dir
        self.snapshots = data_dir / "snapshots"
        self.snapshots.mkdir(parents=True, exist_ok=True)
        self.crops = data_dir / "crops"  # per-event person crops, deleted with the event
        self.crops.mkdir(exist_ok=True)
        self.people_dir = data_dir / "people"  # images of labelled samples
        self.people_dir.mkdir(exist_ok=True)
        self.clips = data_dir / "clips"  # annotated MP4 per event, deleted with the event
        self.clips.mkdir(exist_ok=True)
        for leftover in self.clips.glob("tmp_*.mp4"):
            leftover.unlink(missing_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(data_dir / "events.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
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
                shutil.rmtree(self.crops / str(r["id"]), ignore_errors=True)
                (self.clips / f"{r['id']}.mp4").unlink(missing_ok=True)
            self._db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._db.commit()
        return len(rows)

    def replace_data(self, event_id: int, data: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute("UPDATE events SET data=?, summary=? WHERE id=?", (json.dumps(data), data.get("summary", ""), event_id))
            self._db.commit()

    # ------------------------------------------------------------------ clips

    def clip_tmp(self, job_id: str) -> Path:
        return self.clips / f"tmp_{job_id}.mp4"

    def keep_clip(self, job_id: str, event_id: int) -> None:
        self.clip_tmp(job_id).replace(self.clips / f"{event_id}.mp4")

    def clip_path(self, event_id: int) -> Path | None:
        path = self.clips / f"{int(event_id)}.mp4"
        return path if path.exists() else None

    def relevant(self, *, before: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
        """Events with a person or another tracked thing, newest first (for incidents)."""
        sql = "SELECT * FROM events WHERE (is_human=1 OR json_extract(data, '$.others') != '{}' OR json_extract(data, '$.unconfirmed') = 1)"
        args: list[Any] = []
        if before:
            sql += " AND ts < ?"
            args.append(before)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [self._row(r) for r in rows]

    # ------------------------------------------------------------------ crops

    def save_crops(self, event_id: int, crops: dict[int, list[bytes]]) -> None:
        folder = self.crops / str(event_id)
        for track_id, images in crops.items():
            for n, jpg in enumerate(images):
                if jpg:
                    folder.mkdir(exist_ok=True)
                    (folder / f"{track_id}_{n}.jpg").write_bytes(jpg)

    def crop_paths(self, event_id: int, track_id: int) -> list[Path]:
        folder = self.crops / str(int(event_id))
        return sorted(folder.glob(f"{int(track_id)}_*.jpg")) if folder.exists() else []

    def crop_counts(self, event_id: int) -> dict[int, int]:
        folder = self.crops / str(int(event_id))
        out: dict[int, int] = {}
        if folder.exists():
            for p in folder.glob("*_*.jpg"):
                tid = int(p.stem.split("_")[0])
                out[tid] = out.get(tid, 0) + 1
        return out

    # ------------------------------------------------------------------ people

    def people(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                """SELECT p.id, p.name, p.created,
                          SUM(s.kind='face') AS faces, SUM(s.kind='body') AS bodies, COUNT(s.id) AS samples,
                          MAX(s.ts) AS last_sample,
                          (SELECT id FROM samples WHERE person_id=p.id AND image IS NOT NULL ORDER BY kind='face' DESC, id DESC LIMIT 1) AS cover
                   FROM people p LEFT JOIN samples s ON s.person_id=p.id GROUP BY p.id ORDER BY p.name"""
            ).fetchall()
        return [{k: r[k] for k in r.keys()} | {"faces": r["faces"] or 0, "bodies": r["bodies"] or 0} for r in rows]

    def person(self, person_id: int) -> dict[str, Any] | None:
        return next((p for p in self.people() if p["id"] == person_id), None)

    def person_by_name(self, name: str) -> dict[str, Any] | None:
        return next((p for p in self.people() if p["name"].lower() == name.strip().lower()), None)

    def add_person(self, name: str) -> int:
        with self._lock:
            cur = self._db.execute("INSERT INTO people (name, created) VALUES (?, ?)", (name.strip(), datetime.now(UTC).isoformat()))
            self._db.commit()
            return int(cur.lastrowid)

    def rename_person(self, person_id: int, name: str) -> None:
        with self._lock:
            self._db.execute("UPDATE people SET name=? WHERE id=?", (name.strip(), person_id))
            self._db.commit()

    def delete_person(self, person_id: int) -> None:
        with self._lock:
            images = self._db.execute("SELECT image FROM samples WHERE person_id=?", (person_id,)).fetchall()
            self._db.execute("DELETE FROM samples WHERE person_id=?", (person_id,))
            self._db.execute("DELETE FROM people WHERE id=?", (person_id,))
            self._db.commit()
        for r in images:
            if r["image"]:
                (self.people_dir / r["image"]).unlink(missing_ok=True)

    def add_sample(self, person_id: int, kind: str, vec, *, day: str, event_id: int | None, track_id: int | None, image: bytes | None) -> int:
        import numpy as np

        blob = np.asarray(vec, dtype=np.float32).tobytes()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO samples (person_id, kind, vec, day, event_id, track_id, ts) VALUES (?,?,?,?,?,?,?)",
                (person_id, kind, blob, day, event_id, track_id, datetime.now(UTC).isoformat()),
            )
            sid = int(cur.lastrowid)
            if image:
                name = f"{sid}.jpg"
                (self.people_dir / name).write_bytes(image)
                self._db.execute("UPDATE samples SET image=? WHERE id=?", (name, sid))
            self._db.commit()
        return sid

    def samples(self, person_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, kind, day, event_id, track_id, ts, image FROM samples WHERE person_id=? ORDER BY id DESC", (person_id,)
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def sample_image(self, sample_id: int) -> Path | None:
        with self._lock:
            row = self._db.execute("SELECT image FROM samples WHERE id=?", (sample_id,)).fetchone()
        if not row or not row["image"]:
            return None
        path = self.people_dir / row["image"]
        return path if path.exists() else None

    def delete_sample(self, sample_id: int) -> bool:
        path = self.sample_image(sample_id)
        with self._lock:
            n = self._db.execute("DELETE FROM samples WHERE id=?", (sample_id,)).rowcount
            self._db.commit()
        if path:
            path.unlink(missing_ok=True)
        return bool(n)

    def delete_track_samples(self, event_id: int, track_id: int) -> int:
        with self._lock:
            rows = self._db.execute("SELECT id FROM samples WHERE event_id=? AND track_id=?", (event_id, track_id)).fetchall()
        for r in rows:
            self.delete_sample(r["id"])
        return len(rows)

    def gallery(self) -> list[tuple[int, str, str, bytes, str]]:
        with self._lock:
            rows = self._db.execute("SELECT s.person_id, p.name, s.kind, s.vec, s.day FROM samples s JOIN people p ON p.id=s.person_id").fetchall()
        return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]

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
