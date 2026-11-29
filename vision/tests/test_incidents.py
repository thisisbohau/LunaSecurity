"""Incident grouping across cameras, titles, levels, clips and the API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from luna_vision.incidents import build, group, incidents, title
from luna_vision.main import create_app

from test_recognition import FakeRecognizer, _settings
from test_service import FakeDetector

T0 = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)


def ev(i, cam, at, dur=10, humans=1, level="info", actions=(), placed=(), names=(), others=None, body=False):
    tracks = [
        {"track_id": n + 1, "label": "person", "actions": list(actions), "placed": list(placed), "carrying": [],
         "identity": names[n] if n < len(names) else None, "identity_source": "body" if body else "face"}
        for n in range(humans)
    ]
    return {
        "id": i, "ts": (T0 + timedelta(seconds=at)).isoformat(), "camera": cam, "summary": f"{cam} event", "snapshot": f"{i}.jpg",
        "data": {"duration": dur, "humans": humans, "tracks": tracks, "others": others or {}, "objects": [],
                 "verdict": {"level": level, "reasons": ["at a window"] if level != "info" else []}, "clip": True},
    }


def test_events_close_in_time_form_one_incident():
    rows = [ev(1, "Haustür", 0), ev(2, "Garten", 50), ev(3, "Garage", 400)]
    groups = group(rows, gap=90)
    assert [[e["id"] for e in g] for g in groups] == [[3], [1, 2]]  # newest incident first


def test_incident_takes_the_worst_level_and_its_snapshot():
    inc = build([ev(1, "Haustür", 0), ev(2, "Garten", 30, level="suspicious")])
    assert inc["level"] == "suspicious" and inc["level_label"] == "Suspicious"
    assert inc["main_event"] == 2 and inc["cameras"] == ["Haustür", "Garten"]
    assert inc["duration"] == 40 and inc["reasons"] == ["at a window"]
    assert build([ev(1, "Garten", 0, level="alarm")])["level_label"] == "Danger"
    assert build([ev(1, "Garten", 0)])["level_label"] == "Normal"


def test_titles():
    assert title([ev(1, "Haustür", 0, actions=["walking_through"])]) == "Unknown person walked past at Haustür"
    assert title([ev(1, "Haustür", 0, placed=["package"], actions=["stopped"])]) == "Unknown person left a package at Haustür"
    assert title([ev(1, "Haustür", 0, names=["David"]), ev(2, "Garten", 20, actions=["back_and_forth"])]) == "David walked back and forth at Haustür and Garten"
    assert title([ev(1, "Garten", 0, humans=2, names=["Carina"])]) == "Carina and 1 unknown person were seen at Garten"
    assert title([ev(1, "Garage", 0, names=["David"], body=True)]) == "Probably David was seen at Garage"
    assert title([ev(1, "Garage", 0, humans=0, others={"car": 1})]) == "Car at Garage"


def test_cut_page_drops_the_possibly_incomplete_oldest_incident():
    rows = [ev(3, "Garage", 400), ev(2, "Garten", 50)]  # newest first, page was full
    assert [i["id"] for i in incidents(rows, 10, complete=False)] == [3]
    assert [i["id"] for i in incidents(rows, 10, complete=True)] == [3, 2]


def test_api_incidents_and_clip(tmp_path):
    with TestClient(create_app(_settings(tmp_path), detector=FakeDetector(), recognizer=FakeRecognizer())) as c:
        first = c.post("/api/jobs?wait=true", json={"camera": "entry"}).json()["event"]
        second = c.post("/api/jobs?wait=true", json={"camera": "entry"}).json()["event"]
        assert first["clip"] is True
        clip = c.get(f"/api/events/{first['id']}/clip.mp4")
        assert clip.status_code == 200 and clip.headers["content-type"] == "video/mp4" and clip.content[4:8] == b"ftyp"
        part = c.get(f"/api/events/{first['id']}/clip.mp4", headers={"Range": "bytes=0-99"})
        assert part.status_code == 206 and len(part.content) == 100  # iOS needs range requests

        out = c.get("/api/incidents").json()
        assert len(out["incidents"]) == 1  # back to back: one incident
        inc = out["incidents"][0]
        assert [e["id"] for e in inc["events"]] == [first["id"], second["id"]]
        assert inc["title"].startswith("Unknown person") and inc["level_label"] == "Normal"
        assert c.get(f"/api/incidents/{second['id']}").json()["id"] == first["id"]
        assert c.get("/api/incidents/999").status_code == 404


class NobodyDetector(FakeDetector):
    def track(self, image):
        self.n += 1
        return []

    def objects(self, image):
        return []


def test_unconfirmed_camera_report_keeps_a_clip(tmp_path):
    with TestClient(create_app(_settings(tmp_path), detector=NobodyDetector(), recognizer=FakeRecognizer())) as c:
        quiet = c.post("/api/jobs?wait=true", json={"camera": "entry", "client": "frontend"}).json()["event"]
        assert not quiet["unconfirmed"] and not quiet.get("clip")  # nobody asked to expect anyone: stays hidden

        ev = c.post("/api/jobs?wait=true", json={"camera": "entry", "client": "ha", "context": {"expect": "person"}}).json()["event"]
        assert ev["unconfirmed"] and ev["clip"] and ev["frames"] > 0 and ev["first_frame_after"] is not None
        assert "reported a person, Luna Vision saw nobody" in ev["summary"]
        assert ev["verdict"]["level"] == "none"  # never raises or lowers anything for the alarm

        alarm = c.post("/api/jobs?wait=true", json={"camera": "entry", "client": "luna_alarm"}).json()["event"]
        assert alarm["unconfirmed"]  # Luna Alarm only asks after a camera detection

        inc = c.get("/api/incidents").json()["incidents"]
        assert len(inc) == 1 and inc[0]["level"] == "unconfirmed" and inc[0]["level_label"] == "Not confirmed"
        assert inc[0]["title"] == "Camera reported a person at Haustür, not confirmed"
        assert [e["id"] for e in inc[0]["events"]] == [ev["id"], alarm["id"]]
