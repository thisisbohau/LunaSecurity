"""Plain data types shared by the analysis, detector and API."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

Box = tuple[float, float, float, float]  # x1, y1, x2, y2, normalised 0..1


@dataclass(slots=True)
class Observation:
    t: float  # seconds since job start
    box: Box
    conf: float


@dataclass(slots=True)
class Track:
    track_id: int
    label: str  # person, car, dog, ...
    obs: list[Observation] = field(default_factory=list)

    @property
    def first(self) -> float:
        return self.obs[0].t

    @property
    def last(self) -> float:
        return self.obs[-1].t

    @property
    def duration(self) -> float:
        return self.last - self.first if self.obs else 0.0


@dataclass(slots=True)
class ObjectSighting:
    """An object found by the open-vocabulary pass on a key frame."""

    t: float
    label: str  # e.g. "package", "tool"
    box: Box
    conf: float


@dataclass(slots=True)
class Zone:
    name: str
    polygon: list[tuple[float, float]]  # normalised points
    kind: str = "area"  # area | door | window | fence | car


@dataclass(slots=True)
class TrackSummary:
    track_id: int
    label: str
    first_seen: float
    last_seen: float
    duration: float
    path_length: float
    straightness: float
    stationary_seconds: float
    longest_stop: float
    reversals: int
    zones: dict[str, float]  # zone name -> seconds inside
    actions: list[str]
    carrying: list[str]
    placed: list[str]
    identity: str | None = None
    identity_score: float | None = None
    identity_source: str | None = None  # face | body | label

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class EventResult:
    camera: str
    started: str  # ISO timestamp
    duration: float
    frames: int
    is_human: bool
    humans: int
    others: dict[str, int]
    actions: list[str]
    summary: str
    tracks: list[TrackSummary]
    objects: list[str]
    description: str | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tracks"] = [t.as_dict() for t in self.tracks]
        return d
