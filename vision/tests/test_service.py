"""End-to-end service test with a fake detector and a generated video file (no model needed)."""

from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from luna_vision.analysis import AnalysisConfig
from luna_vision.config import (
    Camera,
    DetectorSettings,
    JobDefaults,
    MqttSettings,
    Settings,
)
from luna_vision.detector import FoundObject, TrackedBox
from luna_vision.main import create_app
from luna_vision.models import Zone


class FakeDetector:
    """A person walks left to right; a package shows up at the end."""

    def __init__(self) -> None:
        self.n = 0
        self.resets = 0

    def reset(self) -> None:
        self.n = 0
        self.resets += 1

    def track(self, image):
        self.n += 1
        x = min(0.9, 0.1 + 0.05 * self.n)
        return [TrackedBox(track_id=1, label="person", box=(x - 0.05, 0.4, x + 0.05, 0.8), conf=0.9)]

    def objects(self, image):
        return [FoundObject(label="package", box=(0.5, 0.75, 0.56, 0.8), conf=0.6)] if self.n > 5 else []

    def info(self):
        return {"tracker_model": "fake", "tracker_loaded": True, "objects_model": "fake", "objects_loaded": True,
                "objects_error": None, "track_ms_avg": 1.0, "objects_ms_avg": 1.0}


@pytest.fixture
def video(tmp_path: Path) -> str:
    path = tmp_path / "clip.avi"
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (320, 180))
    for i in range(40):
        frame = np.full((180, 320, 3), 30, np.uint8)
        cv2.rectangle(frame, (10 + i * 7, 60), (30 + i * 7, 150), (200, 200, 200), -1)
        out.write(frame)
    out.release()
    return str(path)


@pytest.fixture
def client(tmp_path: Path, video: str):
    settings = Settings(
        cameras={"entry": Camera(id="entry", name="Haustür", source=video, zones=[Zone("door", [(0.4, 0.7), (0.6, 0.7), (0.6, 0.9), (0.4, 0.9)], "door")])},
        mqtt=MqttSettings(),
        detector=DetectorSettings(),
        jobs=JobDefaults(duration=5, fps=50, open_timeout=3, stop_after_empty=10),
        analysis=AnalysisConfig(min_track_seconds=0.0),
        data_dir=tmp_path / "data",
    )
    app = create_app(settings, detector=FakeDetector())
    with TestClient(app) as c:
        yield c


def test_health_and_status(client):
    assert client.get("/api/health").json()["status"] == "ok"
    s = client.get("/api/status").json()
    assert s["cameras"] == {"entry": "Haustür"}
    assert "cpu" in s["resources"]


def test_frontend_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Luna Vision" in r.text
    assert client.get("/static/app.js").status_code == 200


def test_unknown_camera_is_rejected(client):
    r = client.post("/api/jobs", json={"camera": "nope"})
    assert r.status_code == 400


def test_job_produces_event_with_snapshot(client):
    r = client.post("/api/jobs?wait=true", json={"camera": "entry", "client": "pytest"})
    body = r.json()
    assert body["job"]["status"] == "done", body
    ev = body["event"]
    assert ev["is_human"] and ev["humans"] == 1
    assert "package" in ev["objects"]
    assert ev["summary"].startswith("Haustür: Person")

    listed = client.get("/api/events").json()
    assert listed[0]["id"] == ev["id"] and listed[0]["client"] == "pytest"
    snap = client.get(f"/api/events/{ev['id']}/snapshot.jpg")
    assert snap.status_code == 200 and snap.headers["content-type"] == "image/jpeg"
    assert client.get("/api/events?human=false").json() == []


def test_requests_for_a_busy_camera_join_the_running_job(client):
    a = client.post("/api/jobs", json={"camera": "entry", "client": "alarm"}).json()["job"]
    b = client.post("/api/jobs", json={"camera": "entry", "client": "other"}).json()["job"]
    assert a["id"] == b["id"]
    for _ in range(100):
        if client.get(f"/api/jobs/{a['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    assert client.get(f"/api/jobs/{a['id']}").json()["status"] == "done"


def test_logs_endpoint_has_entries(client):
    client.post("/api/jobs?wait=true", json={"camera": "entry"})
    assert any("Event" in line["message"] for line in client.get("/api/logs").json())


def test_token_protects_posts(tmp_path, video):
    settings = Settings(cameras={"entry": Camera("entry", "E", video)}, mqtt=MqttSettings(), detector=DetectorSettings(),
                        jobs=JobDefaults(duration=2, fps=20), analysis=AnalysisConfig(), data_dir=tmp_path / "d", api_token="secret")
    with TestClient(create_app(settings, detector=FakeDetector())) as c:
        assert c.post("/api/jobs", json={"camera": "entry"}).status_code == 401
        assert c.post("/api/jobs", json={"camera": "entry"}, headers={"X-Token": "secret"}).status_code == 200


def test_recent_summary_counts_today(client):
    client.post("/api/jobs?wait=true", json={"camera": "entry"})
    r = client.get("/api/recent").json()
    assert r["humans_today"] == 1 and r["events_today"] == 1
    assert r["per_camera_today"]["Haustür"] == {"events": 1, "human": 1}
    assert r["events"][0]["summary"].startswith("Haustür")
