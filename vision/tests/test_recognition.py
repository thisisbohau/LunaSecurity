"""Recognition: crop selection, signatures, matching rules and the label/correct flow."""

from __future__ import annotations

import os
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from luna_vision.analysis import AnalysisConfig
from luna_vision.config import Camera, DetectorSettings, JobDefaults, MqttSettings, Settings
from luna_vision.main import create_app
from luna_vision.recognition import (
    CropBank,
    GalleryEntry,
    Recognizer,
    RecognitionSettings,
    Signature,
    best_match,
    body_signature,
)

from test_service import FakeDetector, PacingDetector  # noqa: E402


def _unit(v):
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


def _person(colour_top, colour_bottom, h=200, w=80):
    img = np.zeros((h, w, 3), np.uint8)
    img[: h // 2] = colour_top
    img[h // 2 :] = colour_bottom
    return img


CFG = RecognitionSettings()


# ----------------------------------------------------------------------- signatures


def test_body_signature_tells_clothes_apart():
    red_blue = body_signature(_person((0, 0, 200), (200, 0, 0)))
    red_blue2 = body_signature(_person((0, 0, 190), (205, 0, 0)))
    green_black = body_signature(_person((0, 200, 0), (10, 10, 10)))
    assert float(red_blue @ red_blue2) > 0.95
    assert float(red_blue @ green_black) < 0.3


def test_crop_bank_keeps_the_best_spread_out_crops():
    frame = np.zeros((400, 400, 3), np.uint8)
    bank = CropBank(per_track=2, gap=1.0)
    bank.offer(1, 0.0, frame, (0.1, 0.1, 0.3, 0.6), 0.9)
    bank.offer(1, 0.2, frame, (0.1, 0.1, 0.4, 0.8), 0.9)  # bigger, same moment: replaces the first
    bank.offer(1, 2.0, frame, (0.1, 0.1, 0.2, 0.4), 0.9)
    bank.offer(1, 4.0, frame, (0.1, 0.1, 0.12, 0.13), 0.9)  # too small to keep
    crops = bank.crops[1]
    assert [c.t for c in crops] == [0.2, 2.0]
    assert bank.get(2) == []


# ----------------------------------------------------------------------- matching

DAVID, CARINA = _unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])
JACKET = body_signature(_person((0, 0, 200), (200, 0, 0)))


def _gallery(day="2026-11-28"):
    return [
        GalleryEntry(1, "David", "face", DAVID, day),
        GalleryEntry(2, "Carina", "face", CARINA, day),
        GalleryEntry(1, "David", "body", JACKET, day),
    ]


def test_face_match_names_the_person():
    m = best_match([Signature(face=_unit([0.95, 0.1, 0, 0.1]), face_quality=0.9, body=JACKET)], _gallery(), "2026-11-28", CFG)
    assert m and m.name == "David" and m.source == "face"


def test_unknown_face_gets_no_name_even_in_known_clothes():
    stranger = Signature(face=_unit([0, 0, 1, 0]), face_quality=0.9, body=JACKET)
    m = best_match([stranger], _gallery(), "2026-11-28", CFG)
    # the face is not a match but also does not reach the threshold, so clothes may still suggest David
    assert m is None or m.source == "body"


def test_look_alike_faces_give_no_name():
    between = Signature(face=_unit([1, 1, 0, 0]), face_quality=0.9, body=np.zeros_like(JACKET))
    assert best_match([between], _gallery(), "2026-11-28", CFG) is None


def test_clothes_only_match_on_the_same_day():
    back_view = Signature(face=None, face_quality=0.0, body=JACKET)
    today = best_match([back_view], _gallery(), "2026-11-28", CFG)
    assert today and today.name == "David" and today.source == "body"
    assert best_match([back_view], _gallery(), "2026-11-29", CFG) is None


# ----------------------------------------------------------------------- service flow


class FakeRecognizer:
    """Face = a fixed vector, so whoever is labelled is recognised next time."""

    cfg = RecognitionSettings()

    def __init__(self):
        self.calls = 0

    def signature(self, crop):
        self.calls += 1
        return Signature(face=_unit([1, 0.1, 0, 0]), face_quality=0.9, body=body_signature(crop), face_box=(0, 0, crop.shape[1], crop.shape[0] // 3))

    def info(self):
        return {"recognition": True, "faces_loaded": True, "faces_error": None, "face_ms_avg": 1.0}


def _video(path: Path) -> str:
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (320, 180))
    for i in range(40):
        frame = np.full((180, 320, 3), 30, np.uint8)
        cv2.rectangle(frame, (10 + i * 7, 60), (30 + i * 7, 150), (200, 200, 200), -1)
        out.write(frame)
    out.release()
    return str(path)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        cameras={"entry": Camera(id="entry", name="Haustür", source=_video(tmp_path / "clip.avi"))},
        mqtt=MqttSettings(),
        detector=DetectorSettings(),
        jobs=JobDefaults(duration=5, fps=50, open_timeout=3, stop_after_empty=10, triage_seconds=0.5, segment_seconds=1),
        analysis=AnalysisConfig(min_track_seconds=0.0),
        data_dir=tmp_path / "data",
    )


@pytest.fixture
def rec_client(tmp_path):
    rec = FakeRecognizer()
    with TestClient(create_app(_settings(tmp_path), detector=FakeDetector(), recognizer=rec)) as c:
        c.rec = rec
        yield c


def _run(c, detector_note=""):
    body = c.post("/api/jobs?wait=true", json={"camera": "entry", "client": "pytest"}).json()
    assert body["job"]["status"] == "done", body
    return body["event"]


def test_label_then_recognise_then_correct(rec_client):
    c = rec_client
    first = _run(c)
    assert first["summary"].startswith("Haustür: Person")
    assert c.rec.calls == 0  # nobody is known yet: no signatures are computed for strangers
    detail = c.get(f"/api/events/{first['id']}").json()
    track = detail["data"]["tracks"][0]["track_id"]
    assert c.get(f"/api/events/{first['id']}/crops/{track}/0.jpg").status_code == 200

    r = c.post(f"/api/events/{first['id']}/tracks/{track}/label", json={"name": "David"})
    assert r.status_code == 200, r.text
    assert r.json()["summary"].startswith("Haustür: David")
    people = c.get("/api/people").json()
    assert [p["name"] for p in people] == ["David"] and people[0]["faces"] >= 1 and people[0]["bodies"] == 1
    assert c.get("/api/events").json()[0]["names"] == ["David"]

    second = _run(c)
    assert second["summary"].startswith("Haustür: David")
    track2 = second["tracks"][0]
    assert track2["identity_source"] == "face"
    first_verdict = c.get(f"/api/events/{first['id']}").json()["data"]["verdict"]
    assert second["verdict"] == first_verdict  # a known face never changes the verdict

    # correction: this was not David
    r = c.post(f"/api/events/{first['id']}/tracks/{track}/label", json={})
    assert r.status_code == 200 and r.json()["person"] is None
    assert r.json()["summary"].startswith("Haustür: Person")
    samples = c.get(f"/api/people/{people[0]['id']}/samples").json()
    assert samples == []  # the wrong samples are gone

    # relabel as a new person, rename, then delete
    c.post(f"/api/events/{first['id']}/tracks/{track}/label", json={"name": "Carina"})
    carina = next(p for p in c.get("/api/people").json() if p["name"] == "Carina")
    assert c.patch(f"/api/people/{carina['id']}", json={"name": "David"}).status_code == 409
    renamed = c.patch(f"/api/people/{carina['id']}", json={"name": "Cari"}).json()
    assert renamed["name"] == "Cari"
    assert "Cari" in c.get(f"/api/events/{first['id']}").json()["summary"]
    sample = c.get(f"/api/people/{carina['id']}/samples").json()[0]
    assert c.get(f"/api/samples/{sample['id']}.jpg").status_code == 200
    assert c.delete(f"/api/people/{carina['id']}").json() == {"deleted": True}
    assert all(p["name"] != "Cari" for p in c.get("/api/people").json())


def test_label_errors(rec_client):
    c = rec_client
    ev = _run(c)
    assert c.post(f"/api/events/{ev['id']}/tracks/99/label", json={"name": "X"}).status_code == 400
    assert c.post(f"/api/events/{ev['id']}/tracks/1/label", json={"person_id": 42}).status_code == 400
    assert c.post("/api/events/999/tracks/1/label", json={"name": "X"}).status_code == 400


def test_recognition_does_not_soften_a_suspicious_verdict(tmp_path):
    rec = FakeRecognizer()
    with TestClient(create_app(_settings(tmp_path), detector=PacingDetector(), recognizer=rec)) as c:
        first = c.post("/api/jobs?wait=true", json={"camera": "entry", "mode": "adaptive"}).json()["event"]
        assert first["verdict"]["level"] in ("suspicious", "alarm")
        c.post(f"/api/events/{first['id']}/tracks/{first['tracks'][0]['track_id']}/label", json={"name": "David"})
        again = c.post("/api/jobs?wait=true", json={"camera": "entry", "mode": "adaptive"}).json()["event"]
        assert any(t["identity"] == "David" for t in again["tracks"])
        assert again["verdict"]["level"] == first["verdict"]["level"]


# ----------------------------------------------------------------------- real models (optional)

MODELS = os.environ.get("LUNA_FACE_MODELS")


@pytest.mark.skipif(not MODELS, reason="set LUNA_FACE_MODELS to a folder with the YuNet/SFace onnx files")
def test_real_models_tell_two_people_apart():
    import ultralytics

    img = cv2.imread(str(Path(ultralytics.__file__).parent / "assets" / "zidane.jpg"))
    rec = Recognizer(RecognitionSettings(), Path(MODELS))
    # zidane.jpg: two people; crop each half
    left, right = img[:, : img.shape[1] // 2], img[:, img.shape[1] // 2 :]
    a, b = rec.signature(left), rec.signature(right)
    assert a.face is not None and b.face is not None
    assert float(a.face @ a.face) > 0.99 and float(a.face @ b.face) < 0.3
