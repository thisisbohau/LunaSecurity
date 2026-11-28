"""Ties recognition to the event store: naming people in new events, labelling, corrections."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import cv2
import numpy as np

from .analysis import HUMAN, resummarize, summary_text
from .frames import encode_jpeg
from .models import EventResult
from .recognition import CropBank, GalleryEntry, RecognitionSettings, Signature, best_match
from .store import EventStore

_LOGGER = logging.getLogger(__name__)


class SignatureSource(Protocol):
    cfg: RecognitionSettings

    def signature(self, crop: np.ndarray) -> Signature: ...
    def info(self) -> dict[str, Any]: ...


class LabelError(ValueError):
    pass


def local_day(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().date().isoformat()
    except ValueError:
        return datetime.now().date().isoformat()


class People:
    def __init__(self, store: EventStore, recognizer: SignatureSource) -> None:
        self.store = store
        self.rec = recognizer
        self.cfg = recognizer.cfg
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ gallery

    def gallery(self) -> list[GalleryEntry]:
        return [GalleryEntry(pid, name, kind, np.frombuffer(vec, dtype=np.float32), day) for pid, name, kind, vec, day in self.store.gallery()]

    # ------------------------------------------------------------------ new events

    def identify(self, result: EventResult, bank: CropBank, day: str) -> dict[int, list[bytes]]:
        """Name the people of a finished event in place; returns the crops to keep with it."""
        keep: dict[int, list[bytes]] = {}
        people = [t for t in result.tracks if t.label == HUMAN]
        if not people:
            return keep
        gallery = self.gallery() if self.cfg.enabled else []
        for t in people:
            crops = bank.get(t.track_id)
            keep[t.track_id] = [encode_jpeg(c, quality=90) for c in crops]
            if not gallery or not crops:
                continue
            match = best_match([self.rec.signature(c) for c in crops], gallery, day, self.cfg)
            if match:
                t.identity, t.identity_score, t.identity_source = match.name, match.score, match.source
                _LOGGER.info("Track %s looks like %s (%s %.2f)", t.track_id, match.name, match.source, match.score)
        result.summary = summary_text(result.camera, people, result.others)
        return keep

    # ------------------------------------------------------------------ labelling

    def label(self, event_id: int, track_id: int, *, person_id: int | None = None, name: str | None = None) -> dict[str, Any]:
        """Label a person track. No person_id and no name means "not a known person"."""
        with self._lock:
            ev = self.store.get(event_id)
            if ev is None:
                raise LabelError("Unknown event")
            data = ev["data"]
            track = next((t for t in data.get("tracks", []) if t["track_id"] == track_id and t["label"] == HUMAN), None)
            if track is None:
                raise LabelError("No person track with that id in this event")

            removed = self.store.delete_track_samples(event_id, track_id)  # a correction replaces the old label
            person = None
            if name and name.strip():
                person = self.store.person_by_name(name)
                if person is None:
                    person = self.store.person(self.store.add_person(name))
            elif person_id is not None:
                person = self.store.person(person_id)
                if person is None:
                    raise LabelError("Unknown person")

            added = 0
            if person:
                paths = self.store.crop_paths(event_id, track_id)
                if not paths:
                    raise LabelError("This event has no crops of that person (older than recognition, or already purged)")
                day = local_day(data.get("started", ""))
                body_done = False
                for path in paths:
                    raw = path.read_bytes()
                    crop = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
                    if crop is None:
                        continue
                    sig = self.rec.signature(crop)
                    if sig.face is not None:
                        x, y, w, h = sig.face_box or (0, 0, crop.shape[1], crop.shape[0])
                        face = crop[max(0, y) : y + h, max(0, x) : x + w]
                        self.store.add_sample(person["id"], "face", sig.face, day=day, event_id=event_id, track_id=track_id, image=encode_jpeg(face, 90) if face.size else raw)
                        added += 1
                    if not body_done:
                        self.store.add_sample(person["id"], "body", sig.body, day=day, event_id=event_id, track_id=track_id, image=raw)
                        body_done = True
                        added += 1
                track.update(identity=person["name"], identity_score=1.0, identity_source="label")
            else:
                track.update(identity=None, identity_score=None, identity_source="rejected")
            data["summary"] = resummarize(data)
            self.store.replace_data(event_id, data)
            _LOGGER.info(
                "Event %s track %s labelled %s (%d samples added, %d replaced)",
                event_id, track_id, person["name"] if person else "not known", added, removed,
            )
            return {"event_id": event_id, "track_id": track_id, "person": person["name"] if person else None, "samples_added": added, "summary": data["summary"]}

    def rematch(self, hours: float = 48) -> int:
        """Re-run matching on recent events after the gallery changed; labels stay untouched."""
        if not self.cfg.enabled:
            return 0
        gallery = self.gallery()
        since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        changed = 0
        for ev in self.store.since(since):
            data = ev["data"]
            dirty = False
            for t in data.get("tracks", []):
                if t["label"] != HUMAN or t.get("identity_source") in ("label", "rejected"):
                    continue
                crops = [cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8), cv2.IMREAD_COLOR) for p in self.store.crop_paths(ev["id"], t["track_id"])]
                crops = [c for c in crops if c is not None]
                match = best_match([self.rec.signature(c) for c in crops], gallery, local_day(data.get("started", "")), self.cfg) if crops and gallery else None
                new = (match.name, match.score, match.source) if match else (None, None, None)
                if new != (t.get("identity"), t.get("identity_score"), t.get("identity_source")):
                    t.update(identity=new[0], identity_score=new[1], identity_source=new[2])
                    dirty = True
            if dirty:
                data["summary"] = resummarize(data)
                self.store.replace_data(ev["id"], data)
                changed += 1
        if changed:
            _LOGGER.info("Re-matched %d recent events", changed)
        return changed
