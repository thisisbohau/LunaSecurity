"""Model wrappers. Ultralytics is imported lazily so the rest of the service (and its tests)
runs without it.

- Tracker: a COCO YOLO model with ByteTrack, run on every sampled frame.
- Objects: an open-vocabulary model (YOLOE) prompted with words like "package" or "tool",
  run on a few key frames per event only, because it is slower.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from .config import DetectorSettings
from .models import Box

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class TrackedBox:
    track_id: int
    label: str
    box: Box
    conf: float


@dataclass(slots=True)
class FoundObject:
    label: str
    box: Box
    conf: float


class Detector(Protocol):
    def reset(self) -> None: ...
    def track(self, image: np.ndarray) -> list[TrackedBox]: ...
    def objects(self, image: np.ndarray) -> list[FoundObject]: ...
    def info(self) -> dict: ...


@dataclass
class Timing:
    samples: deque = field(default_factory=lambda: deque(maxlen=200))

    def add(self, ms: float) -> None:
        self.samples.append(ms)

    @property
    def avg(self) -> float | None:
        return round(sum(self.samples) / len(self.samples), 1) if self.samples else None


class UltralyticsDetector:
    def __init__(self, settings: DetectorSettings) -> None:
        self.s = settings
        self._lock = threading.Lock()
        self._tracker = None
        self._objects = None
        self._objects_failed: str | None = None
        self._class_ids: list[int] | None = None
        self._first = True
        self.track_ms = Timing()
        self.objects_ms = Timing()

    # loading is lazy and happens in the worker thread, never in the event loop
    def _load_tracker(self):
        if self._tracker is None:
            from ultralytics import YOLO

            _LOGGER.info("Loading tracker model %s", self.s.model)
            self._tracker = YOLO(self.s.model)
            names = self._tracker.names
            wanted = set(self.s.classes)
            self._class_ids = [i for i, n in names.items() if n in wanted] or None
        return self._tracker

    def _load_objects(self):
        if self._objects is None and self._objects_failed is None and self.s.objects_model:
            try:
                from ultralytics import YOLOE

                _LOGGER.info("Loading object model %s with prompts %s", self.s.objects_model, self.s.object_prompts)
                model = YOLOE(self.s.objects_model)
                model.set_classes(self.s.object_prompts, model.get_text_pe(self.s.object_prompts))
                self._objects = model
            except Exception as err:  # noqa: BLE001 - optional feature
                self._objects_failed = str(err)
                _LOGGER.warning("Object model disabled: %s", err)
        return self._objects

    def warm_up(self) -> None:
        dummy = np.zeros((self.s.imgsz, self.s.imgsz, 3), dtype=np.uint8)
        with self._lock:
            self._load_tracker().predict(dummy, imgsz=self.s.imgsz, verbose=False, device=self.s.device)
            if (m := self._load_objects()) is not None:
                m.predict(dummy, imgsz=self.s.imgsz, verbose=False, device=self.s.device)

    def reset(self) -> None:
        self._first = True

    def track(self, image: np.ndarray) -> list[TrackedBox]:
        with self._lock:
            model = self._load_tracker()
            start = time.perf_counter()
            res = model.track(
                image,
                persist=not self._first,  # first frame of a job starts fresh tracks
                tracker="bytetrack.yaml",
                classes=self._class_ids,
                conf=self.s.confidence,
                imgsz=self.s.imgsz,
                device=self.s.device,
                verbose=False,
            )[0]
            self._first = False
            self.track_ms.add((time.perf_counter() - start) * 1000)
        out: list[TrackedBox] = []
        boxes = res.boxes
        if boxes is None or boxes.id is None:
            return out
        for xyxyn, cls, conf, tid in zip(boxes.xyxyn.tolist(), boxes.cls.tolist(), boxes.conf.tolist(), boxes.id.tolist(), strict=False):
            out.append(TrackedBox(track_id=int(tid), label=res.names[int(cls)], box=tuple(xyxyn), conf=float(conf)))
        return out

    def objects(self, image: np.ndarray) -> list[FoundObject]:
        with self._lock:
            model = self._load_objects()
            if model is None:
                return []
            start = time.perf_counter()
            res = model.predict(image, conf=self.s.confidence, imgsz=self.s.imgsz, device=self.s.device, verbose=False)[0]
            self.objects_ms.add((time.perf_counter() - start) * 1000)
        out: list[FoundObject] = []
        if res.boxes is None:
            return out
        for xyxyn, cls, conf in zip(res.boxes.xyxyn.tolist(), res.boxes.cls.tolist(), res.boxes.conf.tolist(), strict=False):
            raw = res.names[int(cls)]
            out.append(FoundObject(label=self.s.object_labels.get(raw, raw), box=tuple(xyxyn), conf=float(conf)))
        return out

    def info(self) -> dict:
        return {
            "tracker_model": self.s.model,
            "tracker_loaded": self._tracker is not None,
            "objects_model": self.s.objects_model or None,
            "objects_loaded": self._objects is not None,
            "objects_error": self._objects_failed,
            "track_ms_avg": self.track_ms.avg,
            "objects_ms_avg": self.objects_ms.avg,
        }
