"""Job queue and the per-event pipeline: frames → tracking → key-frame objects → event."""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from .analysis import assess, build_event
from .config import Settings
from .detector import Detector
from .frames import ClipWriter, SourceError, annotate, encode_jpeg, sample
from .models import ObjectSighting, Observation, Track
from .people import local_day
from .recognition import CropBank
from .store import EventStore

_LOGGER = logging.getLogger(__name__)

PERSON_COLOUR = (60, 140, 255)  # BGR: warm orange
OTHER_COLOUR = (200, 200, 200)
OBJECT_COLOUR = (90, 220, 120)
MAX_KEEP_WIDTH = 960


class JobError(ValueError):
    pass


@dataclass
class Job:
    id: str
    camera: str
    camera_name: str
    source: str
    duration: float
    fps: float
    client: str
    request_id: str | None
    status: str = "queued"  # queued | running | done | failed | cancelled
    created: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started: str | None = None
    finished: str | None = None
    frames: int = 0
    elapsed: float = 0.0
    people_now: int = 0
    error: str | None = None
    event_id: int | None = None
    summary: str | None = None
    mode: str = "fixed"  # fixed: one window | adaptive: triage, then one window or live updates
    context: dict[str, Any] = field(default_factory=dict)
    extra_request_ids: list[str] = field(default_factory=list)  # requests that joined this job
    stage: str | None = None  # triage | segment | final
    verdict: dict[str, Any] | None = None
    updates: int = 0
    cancel: bool = False

    @property
    def request_ids(self) -> list[str]:
        return [r for r in [self.request_id, *self.extra_request_ids] if r]

    def public(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k not in ("source", "cancel")}
        return d


class JobManager:
    def __init__(self, settings: Settings, detector: Detector, store: EventStore, people=None) -> None:
        self.s = settings
        self.people = people  # People, optional: names known people in finished events
        self.detector = detector
        self.store = store
        self.jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.Lock()
        self.current: Job | None = None
        self.live_frame: bytes | None = None
        self.on_job: list[Callable[[Job], None]] = []
        self.on_event: list[Callable[[dict[str, Any], Job], None]] = []
        self.on_update: list[Callable[[dict[str, Any], Job], None]] = []
        self._thread = threading.Thread(target=self._worker, name="vision-worker", daemon=True)
        self._stop = threading.Event()

    # ------------------------------------------------------------------ API

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.current:
            self.current.cancel = True
        self._queue.put("")
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def submit(
        self,
        *,
        camera: str | None = None,
        source: str | None = None,
        duration: float | None = None,
        fps: float | None = None,
        client: str = "api",
        request_id: str | None = None,
        match: str | None = None,
        mode: str = "fixed",
        context: dict[str, Any] | None = None,
    ) -> Job:
        if not camera and match:
            needle = match.lower()
            camera = next((cid for cid, c in self.s.cameras.items() if needle in c.source.lower() or needle == cid.lower()), None)
            if camera is None:
                raise JobError(f"No camera matches '{match}'")
        if mode not in ("fixed", "adaptive"):
            raise JobError("mode must be 'fixed' or 'adaptive'")
        if camera:
            cam = self.s.cameras.get(camera)
            if cam is None:
                raise JobError(f"Unknown camera '{camera}'. Known: {', '.join(self.s.cameras) or 'none'}")
            src, name = source or cam.source, cam.name
        elif source:
            camera, src, name = "adhoc", source, "Ad hoc"
        else:
            raise JobError("Give a camera id or a source URL")

        with self._lock:
            # coalesce: a camera already queued or running answers this request too
            for job in self.jobs.values():
                if job.camera == camera and job.status in ("queued", "running") and camera != "adhoc":
                    _LOGGER.info("Request from %s joins running job %s on %s", client, job.id, name)
                    if request_id and request_id not in job.request_ids:
                        job.extra_request_ids.append(request_id)
                    if mode == "adaptive" and job.mode != "adaptive":
                        job.mode = "adaptive"  # the alarm needs verdicts; upgrade the running job
                    job.context.update(context or {})
                    return job
            if self._queue.qsize() >= self.s.jobs.max_queue:
                raise JobError("Queue is full")
            job = Job(
                id=uuid.uuid4().hex[:10],
                camera=camera,
                camera_name=name,
                source=src,
                duration=float(duration or self.s.jobs.duration),
                fps=float(fps or self.s.jobs.fps),
                client=client,
                request_id=request_id,
                mode=mode,
                context=dict(context or {}),
            )
            self.jobs[job.id] = job
            self._order.append(job.id)
            while len(self._order) > 200:
                self.jobs.pop(self._order.pop(0), None)
        _LOGGER.info("Queued job %s: %s for %.0f s (%s)", job.id, name, job.duration, client)
        self._queue.put(job.id)
        self._emit_job(job)
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status not in ("queued", "running"):
            return False
        job.cancel = True
        if job.status == "queued":
            job.status = "cancelled"
            self._emit_job(job)
        return True

    def queued(self) -> list[Job]:
        return [j for j in (self.jobs[i] for i in self._order if i in self.jobs) if j.status == "queued"]

    def recent(self, n: int = 20) -> list[Job]:
        ids = [i for i in self._order if i in self.jobs][-n:]
        return [self.jobs[i] for i in reversed(ids)]

    # ------------------------------------------------------------------ worker

    def _worker(self) -> None:
        while not self._stop.is_set():
            job_id = self._queue.get()
            job = self.jobs.get(job_id)
            if not job or job.status != "queued":
                continue
            self.current = job
            job.status = "running"
            job.started = datetime.now(UTC).isoformat()
            self._emit_job(job)
            try:
                self._run(job)
                job.status = "cancelled" if job.cancel else "done"
            except SourceError as err:
                job.status, job.error = "failed", str(err)
                _LOGGER.warning("Job %s on %s failed: %s", job.id, job.camera_name, err)
            except Exception as err:  # noqa: BLE001 - keep the worker alive
                job.status, job.error = "failed", f"{type(err).__name__}: {err}"
                _LOGGER.exception("Job %s crashed", job.id)
            job.finished = datetime.now(UTC).isoformat()
            self.current = None
            self._emit_job(job)

    def _run(self, job: Job) -> None:
        cfg = self.s
        cam = cfg.cameras.get(job.camera)
        zones = cam.zones if cam else []
        self.detector.reset()
        tracks: dict[int, Track] = {}
        sightings: list[ObjectSighting] = []
        kept: list[tuple[float, np.ndarray, int, float]] = []  # t, image, people, largest person area
        last_seen = 0.0
        started_wall = time.monotonic()
        first_frame_after: float | None = None
        best: tuple[float, np.ndarray, list] | None = None
        best_score = -1.0
        t = 0.0
        adaptive = job.mode == "adaptive"
        end = job.duration
        triaged = suspicious = False
        next_check = 0.0
        rc = cfg.recognition
        bank = CropBank(per_track=rc.crops_per_track, gap=rc.crop_gap, height=rc.crop_height)
        clip = ClipWriter(self.store.clip_tmp(job.id), fps=job.fps) if cfg.clips else None

        _LOGGER.info("Analysing %s (%s)", job.camera_name, job.mode)
        for frame in sample(
            job.source,
            duration=max(job.duration, cfg.jobs.max_duration) if adaptive else job.duration,
            fps=job.fps,
            open_timeout=cfg.jobs.open_timeout,
            should_stop=lambda: job.cancel or self._stop.is_set(),
        ):
            t = frame.t
            if first_frame_after is None:
                first_frame_after = round(time.monotonic() - started_wall, 1)  # how late the camera stream delivers
            image = _shrink(frame.image)
            found = self.detector.track(image)
            people = [b for b in found if b.label == "person"]
            for b in people:
                bank.offer(b.track_id, t, frame.image, b.box, b.conf)  # full resolution for faces
            for b in found:
                tracks.setdefault(b.track_id, Track(track_id=b.track_id, label=b.label)).obs.append(
                    Observation(t=t, box=b.box, conf=b.conf)
                )
            if found:
                last_seen = t
            area = max(((b.box[2] - b.box[0]) * (b.box[3] - b.box[1]) for b in people), default=0.0)
            kept.append((t, image, len(people), area))
            score = len(people) * 10 + area * 100 + (1 if found else 0)
            drawn = [(b.box, f"{b.label} #{b.track_id}", PERSON_COLOUR if b.label == "person" else OTHER_COLOUR) for b in found]
            if score > best_score:
                best_score, best = score, (t, image, drawn)
            shown = annotate(image, drawn)
            self.live_frame = encode_jpeg(shown, quality=70)
            if clip is not None:
                clip.add(shown)
            job.frames += 1
            job.elapsed = round(t, 1)
            job.people_now = len(people)
            if job.frames % 2 == 0:
                self._emit_job(job)

            # adaptive: a quick verdict first, then live updates while it looks suspicious
            if adaptive and ((not triaged and t >= cfg.jobs.triage_seconds) or (triaged and t >= next_check)):
                with_objects = not triaged or suspicious
                if with_objects:
                    sightings += self._objects([(t, image)])
                interim = self._interim(job, tracks, sightings, zones, t)
                level = interim["verdict"]["level"]
                became_suspicious = level in ("suspicious", "alarm") and not suspicious
                if not triaged or suspicious or became_suspicious:
                    self._emit_update(job, interim, "triage" if not triaged else "segment")
                if became_suspicious:
                    suspicious = True
                    end = cfg.jobs.max_duration
                    _LOGGER.info("%s looks suspicious (%s): following for up to %.0f s", job.camera_name, ", ".join(interim["verdict"]["reasons"]), end)
                triaged = True
                next_check = t + cfg.jobs.segment_seconds

            if t >= end:
                break
            if t - last_seen >= cfg.jobs.stop_after_empty and t >= cfg.jobs.stop_after_empty:
                _LOGGER.info("Nothing tracked for %.0f s on %s, ending early", t - last_seen, job.camera_name)
                break

        sightings += self._objects(_keyframes(kept, cfg.detector.keyframes))
        result = build_event(
            camera=job.camera_name,
            started=job.started or datetime.now(UTC).isoformat(),
            duration=t,
            frames=job.frames,
            tracks=list(tracks.values()),
            sightings=sightings,
            zones=zones,
            cfg=cfg.analysis,
        )
        event_verdict = assess(result, zones, cfg.analysis)  # graded before naming: identity never changes it
        crops: dict[int, list[bytes]] = {}
        if self.people is not None:
            try:
                crops = self.people.identify(result, bank, local_day(result.started))
            except Exception:  # noqa: BLE001 - recognition must never break an event
                _LOGGER.exception("Recognition failed for job %s", job.id)
        event = result.as_dict()
        event["verdict"] = event_verdict
        event["camera_id"] = job.camera
        event["job_id"] = job.id
        event["mode"] = job.mode
        event["frames"] = len(kept)
        event["first_frame_after"] = first_frame_after
        # a camera (eufy) reported someone but nobody was seen: keep it visible so it can be checked
        expected = str(job.context.get("expect") or ("person" if job.client == "luna_alarm" else ""))
        event["unconfirmed"] = bool(expected) and not event["is_human"]
        if event["unconfirmed"]:
            late = f", first picture after {first_frame_after:.1f} s" if first_frame_after is not None else ", no picture"
            event["summary"] = f"{result.camera}: the camera reported a {expected}, Luna Vision saw nobody ({len(kept)} frames{late})."

        snapshot = None
        if best is not None:
            bt, bimg, drawn = best
            drawn = drawn + [(s.box, s.label, OBJECT_COLOUR) for s in sightings if abs(s.t - bt) < 0.01]
            snapshot = encode_jpeg(annotate(bimg, drawn), quality=82)
        job.event_id = self.store.add(event, client=job.client, request_id=job.request_id, snapshot=snapshot)
        if crops:
            self.store.save_crops(job.event_id, crops)
        if clip is not None:
            relevant = event["is_human"] or bool(event["others"]) or event["unconfirmed"]
            if relevant and clip.close():
                self.store.keep_clip(job.id, job.event_id)
                event["clip"] = True
                self.store.update_data(job.event_id, clip=True)
            else:
                clip.discard()
        event["id"] = job.event_id
        job.summary = event["summary"]
        job.verdict = event["verdict"]
        _LOGGER.info("Event %s [%s]: %s", job.event_id, job.verdict["level"], event["summary"])
        if adaptive:
            self._emit_update(job, event, "final")
        for cb in self.on_event:
            try:
                cb(event, job)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Event listener failed")

    def _interim(self, job: Job, tracks: dict[int, Track], sightings: list[ObjectSighting], zones, t: float) -> dict[str, Any]:
        result = build_event(
            camera=job.camera_name,
            started=job.started or datetime.now(UTC).isoformat(),
            duration=t,
            frames=job.frames,
            tracks=list(tracks.values()),
            sightings=sightings,
            zones=zones,
            cfg=self.s.analysis,
        )
        event = result.as_dict()
        event["verdict"] = assess(result, zones, self.s.analysis)
        return event

    def _emit_update(self, job: Job, event: dict[str, Any], stage: str) -> None:
        job.stage, job.verdict = stage, event["verdict"]
        job.updates += 1
        update = {
            "job_id": job.id,
            "camera_id": job.camera,
            "camera": job.camera_name,
            "stage": stage,
            "final": stage == "final",
            "elapsed": job.elapsed,
            "verdict": event["verdict"],
            "is_human": event["is_human"],
            "humans": event["humans"],
            "actions": event["actions"],
            "objects": event["objects"],
            "summary": event["summary"],
            "event_id": event.get("id"),
            "context": job.context,
        }
        _LOGGER.info("Update %s %s [%s]: %s", job.camera_name, stage, update["verdict"]["level"], update["summary"])
        for cb in self.on_update:
            try:
                cb(update, job)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Update listener failed")
        self._emit_job(job)

    def _objects(self, frames: list[tuple[float, np.ndarray]]) -> list[ObjectSighting]:
        out: list[ObjectSighting] = []
        for t, image in frames:
            for o in self.detector.objects(image):
                out.append(ObjectSighting(t=t, label=o.label, box=o.box, conf=o.conf))
        return out

    def _emit_job(self, job: Job) -> None:
        for cb in self.on_job:
            try:
                cb(job)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Job listener failed")


def _shrink(image: np.ndarray) -> np.ndarray:
    import cv2

    h, w = image.shape[:2]
    if w <= MAX_KEEP_WIDTH:
        return image
    return cv2.resize(image, (MAX_KEEP_WIDTH, int(h * MAX_KEEP_WIDTH / w)), interpolation=cv2.INTER_AREA)


def _keyframes(kept: list[tuple[float, np.ndarray, int, float]], n: int) -> list[tuple[float, np.ndarray]]:
    """First and last frame, plus evenly spread frames that show people."""
    if not kept or n <= 0:
        return []
    picks = {0, len(kept) - 1}
    with_people = [i for i, k in enumerate(kept) if k[2] > 0]
    slots = max(0, n - len(picks))
    if with_people and slots:
        step = max(1, len(with_people) // slots)
        picks.update(itertools.islice(with_people[::step], slots))
    return [(kept[i][0], kept[i][1]) for i in sorted(picks)]


def wait_for(job: Job, timeout: float) -> Job:
    """Block (in a worker thread) until a job finishes; used by the synchronous API."""
    end = time.monotonic() + timeout
    while job.status in ("queued", "running") and time.monotonic() < end:
        time.sleep(0.25)
    return job
