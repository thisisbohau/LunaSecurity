"""Person recognition: face signatures (YuNet + SFace) and same-day clothing signatures.

Rules this module keeps:
- Only people that were labelled in the frontend are ever stored as signatures. Faces of
  unknown people are compared and then forgotten; only the event crops remain, and those
  are deleted with the event.
- Recognition only names people in summaries. It never changes the verdict, so a
  recognised face can never disarm or soften an alarm.
- Clothing is only compared with samples from the same day, because clothes change.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .models import Box

_LOGGER = logging.getLogger(__name__)

MODEL_BASE = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models"
YUNET = ("face_detection_yunet_2023mar.onnx", f"{MODEL_BASE}/face_detection_yunet/face_detection_yunet_2023mar.onnx")
SFACE = ("face_recognition_sface_2021dec.onnx", f"{MODEL_BASE}/face_recognition_sface/face_recognition_sface_2021dec.onnx")


@dataclass(slots=True)
class RecognitionSettings:
    enabled: bool = True
    face_threshold: float = 0.42  # SFace cosine; OpenCV suggests 0.363, a little stricter here
    face_margin: float = 0.05  # best person must beat the runner-up by this much
    body_threshold: float = 0.88  # clothing similarity (Bhattacharyya coefficient)
    body_margin: float = 0.03
    crops_per_track: int = 3
    crop_gap: float = 0.8  # seconds between kept crops of one track
    crop_height: int = 512  # crops are scaled down to this height
    face_score: float = 0.8  # YuNet confidence
    min_face: int = 36  # pixels; smaller faces are too blurry to compare


@dataclass(slots=True)
class Crop:
    t: float
    score: float
    image: np.ndarray


@dataclass
class CropBank:
    """Keeps the best few full-resolution person crops of each track during a job."""

    per_track: int = 3
    gap: float = 0.8
    height: int = 512
    crops: dict[int, list[Crop]] = field(default_factory=dict)

    def offer(self, track_id: int, t: float, frame: np.ndarray, box: Box, conf: float) -> None:
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = box
        bw, bh = (x2 - x1) * w, (y2 - y1) * h
        if bw < 24 or bh < 48:
            return
        edge = 0.7 if x1 < 0.01 or x2 > 0.99 or y1 < 0.01 else 1.0  # cut-off people make poor samples
        score = bw * bh * conf * edge
        kept = self.crops.setdefault(track_id, [])
        near = [c for c in kept if abs(c.t - t) < self.gap]
        if near:
            if all(score <= c.score for c in near):
                return
            for c in near:
                kept.remove(c)
        elif len(kept) >= self.per_track and score <= min(c.score for c in kept):
            return
        kept.append(Crop(t=t, score=score, image=_cut(frame, box, self.height)))
        kept.sort(key=lambda c: -c.score)
        del kept[self.per_track :]

    def get(self, track_id: int) -> list[np.ndarray]:
        return [c.image for c in self.crops.get(track_id, [])]


def _cut(frame: np.ndarray, box: Box, height: int) -> np.ndarray:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box
    pad_x, pad_y = (x2 - x1) * 0.08, (y2 - y1) * 0.04
    a, b = int(max(0, x1 - pad_x) * w), int(max(0, y1 - pad_y) * h)
    c, d = int(min(1, x2 + pad_x) * w), int(min(1, y2 + pad_y) * h)
    crop = frame[b:d, a:c].copy()
    if crop.shape[0] > height:
        crop = cv2.resize(crop, (max(1, int(crop.shape[1] * height / crop.shape[0])), height), interpolation=cv2.INTER_AREA)
    return crop


def body_signature(crop: np.ndarray) -> np.ndarray:
    """Colour histogram of torso and legs, square-rooted so a dot product is the Bhattacharyya coefficient."""
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    h, w = hsv.shape[:2]
    parts = []
    for top, bottom in ((0.18, 0.55), (0.55, 0.95)):
        region = hsv[int(h * top) : int(h * bottom), int(w * 0.25) : int(w * 0.75)]
        if region.size == 0:
            parts.append(np.zeros(18 * 4 + 4, np.float32))
            continue
        sat = region[..., 1] > 40
        chroma = cv2.calcHist([region], [0, 1], (sat & (region[..., 2] > 40)).astype(np.uint8), [18, 4], [0, 180, 40, 256]).flatten()
        grey = cv2.calcHist([region], [2], (~sat).astype(np.uint8), [4], [0, 256]).flatten()  # black/grey/white clothes
        hist = np.concatenate([chroma, grey]).astype(np.float32)
        total = hist.sum()
        parts.append(np.sqrt(hist / total) if total else hist)
    sig = np.concatenate(parts)
    norm = np.linalg.norm(sig)
    return sig / norm if norm else sig


def _cos(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    return float(np.dot(a, b) / (na * nb)) if na and nb else 0.0


@dataclass(slots=True)
class Signature:
    face: np.ndarray | None
    face_quality: float
    body: np.ndarray
    face_box: tuple[int, int, int, int] | None = None


@dataclass(slots=True)
class GalleryEntry:
    person_id: int
    name: str
    kind: str  # face | body
    vec: np.ndarray
    day: str


@dataclass(slots=True)
class Match:
    person_id: int
    name: str
    score: float
    source: str  # face | body


def best_match(sigs: list[Signature], gallery: list[GalleryEntry], day: str, cfg: RecognitionSettings) -> Match | None:
    """Faces first; clothing only against same-day samples and only when no face disagrees."""

    def ranked(kind: str, vecs: list[np.ndarray]) -> list[tuple[float, GalleryEntry]]:
        best: dict[int, tuple[float, GalleryEntry]] = {}
        for g in gallery:
            if g.kind != kind or (kind == "body" and g.day != day):
                continue
            for v in vecs:
                s = _cos(v, g.vec)
                if g.person_id not in best or s > best[g.person_id][0]:
                    best[g.person_id] = (s, g)
        return sorted(best.values(), key=lambda x: -x[0])

    faces = [s.face for s in sigs if s.face is not None]
    if faces:
        r = ranked("face", faces)
        if r:
            top, entry = r[0]
            runner = r[1][0] if len(r) > 1 else -1.0
            if top >= cfg.face_threshold and top - runner >= cfg.face_margin:
                return Match(entry.person_id, entry.name, round(top, 3), "face")
            if top >= cfg.face_threshold:
                return None  # two people look alike; better no name than a wrong one
    r = ranked("body", [s.body for s in sigs])
    if r:
        top, entry = r[0]
        runner = r[1][0] if len(r) > 1 else -1.0
        if top >= cfg.body_threshold and top - runner >= cfg.body_margin:
            return Match(entry.person_id, entry.name, round(top, 3), "body")
    return None


class Recognizer:
    """Lazy-loads the OpenCV face models, downloading them on first use."""

    def __init__(self, cfg: RecognitionSettings, models_dir: Path) -> None:
        self.cfg = cfg
        self.dir = models_dir
        self._lock = threading.Lock()
        self._det = None
        self._rec = None
        self.error: str | None = None
        self._ms: list[float] = []
        self._retry_at = 0.0

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def _ensure(self) -> bool:
        if self._rec is not None:
            return True
        if time.monotonic() < self._retry_at:
            return False
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            paths = []
            for name, url in (YUNET, SFACE):
                path = self.dir / name
                if not path.exists() or path.stat().st_size < 1000:
                    _LOGGER.info("Downloading %s", name)
                    tmp = path.with_suffix(".part")
                    urllib.request.urlretrieve(url, tmp)  # noqa: S310 - fixed https URL
                    tmp.rename(path)
                paths.append(str(path))
            self._det = cv2.FaceDetectorYN.create(paths[0], "", (320, 320), self.cfg.face_score, 0.3, 20)
            self._rec = cv2.FaceRecognizerSF.create(paths[1], "")
            self.error = None
            _LOGGER.info("Face models ready")
            return True
        except Exception as err:  # noqa: BLE001 - recognition is optional
            self.error = f"download/load failed: {err}"
            self._retry_at = time.monotonic() + 600
            _LOGGER.warning("Face models unavailable: %s", err)
            return False

    def warm_up(self) -> None:
        if self.cfg.enabled:
            with self._lock:
                self._ensure()

    def signature(self, crop: np.ndarray) -> Signature:
        body = body_signature(crop)
        face, quality, fbox = None, 0.0, None
        with self._lock:
            if self.cfg.enabled and self._ensure():
                started = time.perf_counter()
                img = crop
                if img.shape[1] < 320:  # small people: upscale so YuNet can find the face
                    f = 320 / img.shape[1]
                    img = cv2.resize(img, (320, int(img.shape[0] * f)), interpolation=cv2.INTER_CUBIC)
                self._det.setInputSize((img.shape[1], img.shape[0]))
                _, faces = self._det.detect(img)
                if faces is not None and len(faces):
                    top = img.shape[0] * 0.6  # a face sits in the upper part of a person
                    cands = [f for f in faces if f[1] < top and min(f[2], f[3]) >= self.cfg.min_face * img.shape[1] / crop.shape[1]]
                    if cands:
                        f = max(cands, key=lambda f: f[2] * f[3] * f[14])
                        aligned = self._rec.alignCrop(img, f)
                        vec = self._rec.feature(aligned).flatten().astype(np.float32)
                        face = vec / (np.linalg.norm(vec) or 1.0)
                        quality = float(f[14])
                        s = crop.shape[1] / img.shape[1]
                        fbox = (int(f[0] * s), int(f[1] * s), int(f[2] * s), int(f[3] * s))
                self._ms.append((time.perf_counter() - started) * 1000)
                del self._ms[:-50]
        return Signature(face=face, face_quality=quality, body=body, face_box=fbox)

    def info(self) -> dict[str, Any]:
        return {
            "recognition": self.cfg.enabled,
            "faces_loaded": self._rec is not None,
            "faces_error": self.error,
            "face_ms_avg": round(sum(self._ms) / len(self._ms), 1) if self._ms else None,
        }
