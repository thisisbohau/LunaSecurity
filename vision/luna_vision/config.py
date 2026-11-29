"""Settings, loaded from config.yaml (path in LUNA_VISION_CONFIG, default /config/config.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .analysis import AnalysisConfig
from .models import Zone
from .recognition import RecognitionSettings


@dataclass(slots=True)
class Camera:
    id: str
    name: str
    source: str  # rtsp://, http(s):// snapshot/stream, or a file path
    zones: list[Zone] = field(default_factory=list)


@dataclass(slots=True)
class MqttSettings:
    host: str = ""
    port: int = 1883
    username: str = ""
    password: str = ""
    prefix: str = "luna_vision"
    discovery_prefix: str = "homeassistant"
    discovery: bool = True


@dataclass(slots=True)
class DetectorSettings:
    model: str = "yolo11n.pt"  # COCO detector used for tracking
    objects_model: str = "yoloe-11s-seg.pt"  # open-vocabulary model for key frames; "" disables
    object_prompts: list[str] = field(default_factory=lambda: ["cardboard box", "package", "parcel", "bag", "tool", "ladder", "crowbar", "balaclava", "face mask"])
    object_labels: dict[str, str] = field(default_factory=lambda: {"cardboard box": "package", "parcel": "package", "crowbar": "tool", "balaclava": "mask", "face mask": "mask"})
    classes: list[str] = field(default_factory=lambda: ["person", "bicycle", "car", "motorcycle", "bus", "truck", "bird", "cat", "dog", "backpack", "handbag", "suitcase"])
    confidence: float = 0.35
    imgsz: int = 640
    keyframes: int = 5  # frames per event for the object pass
    device: str = "cpu"


@dataclass(slots=True)
class JobDefaults:
    duration: float = 15.0  # seconds of video per job
    fps: float = 4.0
    open_timeout: float = 15.0  # battery cameras need a few seconds to wake
    stop_after_empty: float = 6.0  # end early when nothing has been tracked for this long
    max_queue: int = 10
    # adaptive jobs (what Luna Alarm uses): a quick look first, then either one window or live updates
    triage_seconds: float = 2.5
    segment_seconds: float = 5.0  # update interval while something looks suspicious
    max_duration: float = 60.0  # longest a suspicious event is followed


@dataclass(slots=True)
class Settings:
    cameras: dict[str, Camera]
    mqtt: MqttSettings
    detector: DetectorSettings
    jobs: JobDefaults
    analysis: AnalysisConfig
    recognition: RecognitionSettings = field(default_factory=RecognitionSettings)
    data_dir: Path = Path("/data")
    retention_days: int = 14
    incident_gap: float = 90.0  # events on any camera this close together form one incident
    clips: bool = True  # annotated MP4 of each event with a person or vehicle
    api_token: str = ""  # optional; required for POST requests when set
    log_lines: int = 1000


def _zones(raw: list[dict[str, Any]] | None) -> list[Zone]:
    return [Zone(name=z["name"], polygon=[tuple(p) for p in z["polygon"]], kind=z.get("kind", "area")) for z in raw or []]


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = Path(path or os.environ.get("LUNA_VISION_CONFIG", "/config/config.yaml"))
    raw: dict[str, Any] = yaml.safe_load(path.read_text()) if path.exists() else {}
    raw = raw or {}

    cameras = {
        cam_id: Camera(id=cam_id, name=c.get("name", cam_id), source=c["source"], zones=_zones(c.get("zones")))
        for cam_id, c in (raw.get("cameras") or {}).items()
    }
    mqtt = MqttSettings(**(raw.get("mqtt") or {}))
    if os.environ.get("MQTT_PASSWORD"):
        mqtt.password = os.environ["MQTT_PASSWORD"]
    detector = DetectorSettings(**(raw.get("detector") or {}))
    jobs = JobDefaults(**(raw.get("jobs") or {}))
    analysis = AnalysisConfig(**(raw.get("analysis") or {}))
    return Settings(
        cameras=cameras,
        mqtt=mqtt,
        detector=detector,
        jobs=jobs,
        analysis=analysis,
        recognition=RecognitionSettings(**(raw.get("recognition") or {})),
        data_dir=Path(raw.get("data_dir", os.environ.get("LUNA_VISION_DATA", "/data"))),
        retention_days=int(raw.get("retention_days", 14)),
        clips=bool(raw.get("clips", True)),
        incident_gap=float(raw.get("incident_gap", 90)),
        api_token=str(raw.get("api_token", os.environ.get("LUNA_VISION_TOKEN", ""))),
        log_lines=int(raw.get("log_lines", 1000)),
    )
