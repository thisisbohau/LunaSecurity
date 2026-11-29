"""HTTP API, live stream (SSE) and the frontend."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import incidents
from .config import Settings, load_settings
from .detector import Detector, UltralyticsDetector
from .jobs import Job, JobError, JobManager, wait_for
from .monitor import LogBuffer, ResourceMonitor
from .mqtt import MqttBridge
from .people import LabelError, People
from .recognition import Recognizer
from .store import EventStore

_LOGGER = logging.getLogger("luna_vision")
STATIC = Path(__file__).parent / "static"
VERSION = "0.5.0"


class JobRequest(BaseModel):
    camera: str | None = None
    source: str | None = None
    duration: float | None = Field(default=None, gt=0, le=120)
    fps: float | None = Field(default=None, gt=0, le=15)
    client: str = "api"
    request_id: str | None = None
    match: str | None = None  # e.g. a camera serial; resolved against the camera sources
    mode: str = "fixed"  # fixed | adaptive
    context: dict[str, Any] | None = None


class LabelRequest(BaseModel):
    person_id: int | None = None
    name: str | None = Field(default=None, max_length=40)  # a new or existing name; empty = not a known person


class PersonUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class Hub:
    """Fans live messages out to every connected browser."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[asyncio.Queue] = set()

    def publish(self, kind: str, data: Any) -> None:
        if not self.loop or not self.clients:
            return
        msg = {"type": kind, "data": data}
        for q in list(self.clients):
            self.loop.call_soon_threadsafe(_put_nowait, q, msg)


def _put_nowait(q: asyncio.Queue, msg: dict) -> None:
    if q.qsize() < 500:
        q.put_nowait(msg)


def create_app(settings: Settings | None = None, detector: Detector | None = None, recognizer=None) -> FastAPI:
    settings = settings or load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    logbuf = LogBuffer(settings.log_lines)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("luna_vision").setLevel(logging.INFO)
    logging.getLogger().addHandler(logbuf)

    hub = Hub()
    store = EventStore(settings.data_dir)
    det = detector or UltralyticsDetector(settings.detector)
    rec = recognizer or Recognizer(settings.recognition, settings.data_dir / "models")
    people = People(store, rec)
    jobs = JobManager(settings, det, store, people)
    monitor = ResourceMonitor()

    def handle_request(payload: dict[str, Any]) -> None:
        req = JobRequest(**{k: v for k, v in payload.items() if k in JobRequest.model_fields})
        try:
            jobs.submit(**req.model_dump())
        except JobError as err:
            _LOGGER.warning("Rejected %s request: %s", req.client, err)
            mqtt.publish_failure([req.request_id] if req.request_id else [], req.camera or req.match or "adhoc", str(err))

    mqtt = MqttBridge(settings, handle_request)
    mqtt.on_connected = lambda: mqtt.publish_recent(recent_summary())

    jobs.on_job.append(lambda j: hub.publish("job", j.public()))
    jobs.on_event.append(lambda ev, j: hub.publish("event", _event_card(ev)))
    def publish(ev: dict[str, Any], j: Job) -> None:
        path = store.snapshot_path(ev["id"]) if ev.get("id") else None
        mqtt.publish_event(ev, j.request_ids, path.read_bytes() if path else None)
        mqtt.publish_recent(recent_summary())

    def recent_summary() -> dict[str, Any]:
        """Last 12 events plus today's counts per camera, for the HA dashboard."""
        midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        today = store.since(midnight.astimezone(UTC).isoformat())
        per_cam: dict[str, dict[str, int]] = {}
        for e in today:
            c = per_cam.setdefault(e["camera"], {"events": 0, "human": 0})
            c["events"] += 1
            c["human"] += int(e["is_human"])
        events = [
            {
                "id": e["id"], "ts": e["ts"], "camera": e["camera"], "is_human": e["is_human"],
                "humans": e["data"].get("humans", 0), "duration": e["data"].get("duration"),
                "summary": e["summary"], "actions": e["actions"], "objects": e["data"].get("objects", []),
                "description": e["data"].get("description"),
            }
            for e in store.list(limit=12)
        ]
        return {
            "humans_today": sum(c["human"] for c in per_cam.values()),
            "events_today": len(today),
            "per_camera_today": per_cam,
            "events": events,
            "updated": datetime.now(UTC).isoformat(),
        }

    jobs.on_event.append(publish)
    jobs.on_update.append(lambda u, j: mqtt.publish_update(u, j.request_ids))
    jobs.on_update.append(lambda u, j: hub.publish("update", u))

    def job_failed(j: Job) -> None:
        if j.status == "failed":
            mqtt.publish_failure(j.request_ids, j.camera, j.error or "failed")

    jobs.on_job.append(job_failed)
    logbuf.listeners.append(lambda line: hub.publish("log", line))

    def status() -> dict[str, Any]:
        return {
            "version": VERSION,
            "resources": monitor.history[-1] if monitor.history else monitor.sample(),
            "models": det.info() | rec.info(),
            "mqtt": {"enabled": mqtt.enabled, "connected": mqtt.connected, "host": settings.mqtt.host},
            "current": jobs.current.public() if jobs.current else None,
            "queue": [j.public() for j in jobs.queued()],
            "cameras": {cid: c.name for cid, c in settings.cameras.items()},
        }

    async def ticker() -> None:
        while True:
            await asyncio.to_thread(monitor.sample)
            hub.publish("status", status())
            await asyncio.sleep(2)

    async def housekeeping() -> None:
        while True:
            removed = await asyncio.to_thread(store.purge, settings.retention_days)
            if removed:
                _LOGGER.info("Purged %d events older than %d days", removed, settings.retention_days)
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        hub.loop = asyncio.get_running_loop()
        _LOGGER.info("Luna Vision %s starting with %d cameras", VERSION, len(settings.cameras))
        jobs.start()
        mqtt.start()
        if hasattr(det, "warm_up"):
            asyncio.get_running_loop().run_in_executor(None, _safe_warm_up, det)
        if hasattr(rec, "warm_up"):
            asyncio.get_running_loop().run_in_executor(None, rec.warm_up)
        tasks = [asyncio.create_task(ticker()), asyncio.create_task(housekeeping())]
        yield
        for t in tasks:
            t.cancel()
        jobs.stop()
        mqtt.stop()

    app = FastAPI(title="Luna Vision", version=VERSION, lifespan=lifespan)
    app.state.jobs, app.state.store, app.state.settings = jobs, store, settings

    def require_token(request: Request) -> None:
        if not settings.api_token:
            return
        given = request.headers.get("x-token") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if given != settings.api_token:
            raise HTTPException(401, "Missing or wrong token")

    # ---------------------------------------------------------------- API

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        info = det.info()
        problems = []
        if not jobs._thread.is_alive():  # noqa: SLF001
            problems.append("worker stopped")
        if mqtt.enabled and not mqtt.connected:
            problems.append("mqtt disconnected")
        if info.get("objects_error"):
            problems.append("object model unavailable")
        return {"status": "ok" if not problems else "degraded", "problems": problems, "version": VERSION}

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        return status() | {"recent_jobs": [j.public() for j in jobs.recent(20)]}

    @app.get("/api/resources/history")
    def resource_history() -> list[dict[str, Any]]:
        return list(monitor.history)

    @app.get("/api/cameras")
    def cameras() -> dict[str, Any]:
        return {cid: {"name": c.name, "zones": [z.name for z in c.zones]} for cid, c in settings.cameras.items()}

    @app.post("/api/jobs", dependencies=[Depends(require_token)])
    async def create_job(req: JobRequest, wait: bool = False) -> dict[str, Any]:
        try:
            job = jobs.submit(**req.model_dump())
        except JobError as err:
            raise HTTPException(400, str(err)) from err
        if wait:
            await asyncio.to_thread(wait_for, job, job.duration + settings.jobs.open_timeout + 60)
            event = store.get(job.event_id) if job.event_id else None
            return {"job": job.public(), "event": event["data"] | {"id": job.event_id} if event else None}
        return {"job": job.public()}

    @app.get("/api/jobs")
    def list_jobs() -> list[dict[str, Any]]:
        return [j.public() for j in jobs.recent(50)]

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = jobs.jobs.get(job_id)
        if not job:
            raise HTTPException(404, "No such job")
        return job.public()

    @app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
    def cancel_job(job_id: str) -> dict[str, bool]:
        return {"cancelled": jobs.cancel(job_id)}

    @app.get("/api/live.jpg")
    def live() -> Response:
        if not jobs.live_frame:
            raise HTTPException(404, "No live frame")
        return Response(jobs.live_frame, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/events")
    def list_events(camera: str | None = None, human: bool | None = None, limit: int = 50, before: int | None = None):
        return [_event_card(e["data"] | {"id": e["id"]}, e) for e in store.list(camera=camera, human=human, limit=limit, before=before)]

    @app.get("/api/events/{event_id}")
    def get_event(event_id: int) -> dict[str, Any]:
        ev = store.get(event_id)
        if not ev:
            raise HTTPException(404, "No such event")
        return ev

    @app.get("/api/events/{event_id}/snapshot.jpg")
    def snapshot(event_id: int) -> FileResponse:
        path = store.snapshot_path(event_id)
        if not path:
            raise HTTPException(404, "No snapshot")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/events/{event_id}/crops/{track_id}/{n}.jpg")
    def crop(event_id: int, track_id: int, n: int) -> FileResponse:
        paths = store.crop_paths(event_id, track_id)
        if not 0 <= n < len(paths):
            raise HTTPException(404, "No crop")
        return FileResponse(paths[n], media_type="image/jpeg")

    def after_people_change(event_id: int | None = None) -> None:
        changed = people.rematch()
        mqtt.publish_recent(recent_summary())
        hub.publish("people", {"event_id": event_id, "rematched": changed})

    @app.post("/api/events/{event_id}/tracks/{track_id}/label", dependencies=[Depends(require_token)])
    async def label(event_id: int, track_id: int, req: LabelRequest) -> dict[str, Any]:
        try:
            out = await asyncio.to_thread(people.label, event_id, track_id, person_id=req.person_id, name=req.name)
        except LabelError as err:
            raise HTTPException(400, str(err)) from err
        asyncio.get_running_loop().run_in_executor(None, after_people_change, event_id)
        return out

    @app.get("/api/people")
    def list_people() -> list[dict[str, Any]]:
        return store.people()

    @app.patch("/api/people/{person_id}", dependencies=[Depends(require_token)])
    def rename_person(person_id: int, req: PersonUpdate) -> dict[str, Any]:
        if not store.person(person_id):
            raise HTTPException(404, "No such person")
        other = store.person_by_name(req.name)
        if other and other["id"] != person_id:
            raise HTTPException(409, "That name is taken")
        store.rename_person(person_id, req.name)
        _rename_in_events(store, person_id)
        threading.Thread(target=after_people_change, daemon=True).start()
        return store.person(person_id)

    @app.delete("/api/people/{person_id}", dependencies=[Depends(require_token)])
    async def delete_person(person_id: int) -> dict[str, bool]:
        if not store.person(person_id):
            raise HTTPException(404, "No such person")
        store.delete_person(person_id)
        _LOGGER.info("Deleted person %s and all their samples", person_id)
        asyncio.get_running_loop().run_in_executor(None, after_people_change, None)
        return {"deleted": True}

    @app.get("/api/people/{person_id}/samples")
    def person_samples(person_id: int) -> list[dict[str, Any]]:
        return store.samples(person_id)

    @app.get("/api/samples/{sample_id}.jpg")
    def sample_image(sample_id: int) -> FileResponse:
        path = store.sample_image(sample_id)
        if not path:
            raise HTTPException(404, "No image")
        return FileResponse(path, media_type="image/jpeg")

    @app.delete("/api/samples/{sample_id}", dependencies=[Depends(require_token)])
    async def delete_sample(sample_id: int) -> dict[str, bool]:
        if not store.delete_sample(sample_id):
            raise HTTPException(404, "No such sample")
        asyncio.get_running_loop().run_in_executor(None, after_people_change, None)
        return {"deleted": True}

    @app.get("/api/events/{event_id}/clip.mp4")
    def clip(event_id: int) -> FileResponse:
        path = store.clip_path(event_id)
        if not path:
            raise HTTPException(404, "No clip")
        return FileResponse(path, media_type="video/mp4")

    @app.get("/api/incidents")
    def list_incidents(limit: int = 20, before: str | None = None) -> dict[str, Any]:
        limit = max(1, min(limit, 100))
        page = 300
        rows = store.relevant(before=before, limit=page)
        out = incidents.incidents(rows, limit, settings.incident_gap, complete=len(rows) < page)
        more = len(out) == limit or len(rows) >= page
        return {"incidents": out, "next": out[-1]["start"] if out and more else None}

    @app.get("/api/incidents/{incident_id}")
    def get_incident(incident_id: int) -> dict[str, Any]:
        ev = store.get(incident_id)
        if not ev:
            raise HTTPException(404, "No such incident")
        t = datetime.fromisoformat(ev["ts"])
        rows = [r for r in store.relevant(before=(t + timedelta(hours=2)).isoformat(), limit=400) if datetime.fromisoformat(r["ts"]) >= t - timedelta(hours=2)]
        for g in incidents.group(rows, settings.incident_gap):
            if any(r["id"] == incident_id for r in g):
                return incidents.build(g)
        raise HTTPException(404, "No such incident")

    @app.get("/api/recent")
    def recent() -> dict[str, Any]:
        return recent_summary()

    @app.get("/api/logs")
    def logs(limit: int = 300) -> list[dict[str, Any]]:
        return list(logbuf.lines)[-limit:]

    @app.get("/api/stream")
    async def stream(request: Request) -> StreamingResponse:
        q: asyncio.Queue = asyncio.Queue()
        hub.clients.add(q)

        async def gen():
            try:
                yield _sse({"type": "status", "data": status()})
                while not await request.is_disconnected():
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15)
                        yield _sse(msg)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                hub.clients.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


def _rename_in_events(store: EventStore, person_id: int) -> None:
    """Labelled tracks carry the name; keep them in step after a rename."""
    from .analysis import resummarize

    person = store.person(person_id)
    tracks = {(s["event_id"], s["track_id"]) for s in store.samples(person_id) if s["event_id"]}
    for event_id in {e for e, _ in tracks}:
        ev = store.get(event_id)
        if not ev:
            continue
        data = ev["data"]
        for t in data.get("tracks", []):
            if (event_id, t["track_id"]) in tracks:
                t["identity"] = person["name"]
        data["summary"] = resummarize(data)
        store.replace_data(event_id, data)


def _safe_warm_up(det) -> None:
    try:
        det.warm_up()
        logging.getLogger("luna_vision").info("Models loaded and warmed up")
    except Exception:  # noqa: BLE001
        logging.getLogger("luna_vision").exception("Model warm-up failed")


def _sse(msg: dict[str, Any]) -> str:
    return f"data: {json.dumps(msg, default=str)}\n\n"


def _event_card(ev: dict[str, Any], row: dict[str, Any] | None = None) -> dict[str, Any]:
    """The compact form the frontend list needs."""
    return {
        "id": ev.get("id"),
        "started": ev.get("started"),
        "camera": ev.get("camera"),
        "camera_id": ev.get("camera_id"),
        "is_human": ev.get("is_human"),
        "humans": ev.get("humans"),
        "others": ev.get("others"),
        "actions": ev.get("actions"),
        "objects": ev.get("objects"),
        "summary": ev.get("summary"),
        "duration": ev.get("duration"),
        "description": ev.get("description"),
        "verdict": ev.get("verdict"),
        "names": [t["identity"] for t in ev.get("tracks") or [] if t.get("identity")],
        "client": row.get("client") if row else None,
        "has_snapshot": bool(row["snapshot"]) if row else True,
    }


def run() -> None:
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=8090, log_config=None)  # noqa: S104 - LAN service


if __name__ == "__main__":
    run()
