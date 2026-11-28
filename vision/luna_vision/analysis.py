"""Turns tracks and object sightings into durations, actions and a summary.

Pure functions, no model or I/O, so every rule can be unit-tested with synthetic tracks.
Coordinates are normalised (0..1); a person's position is the bottom centre of the box,
which approximates where their feet are on the ground.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

from .models import Box, EventResult, ObjectSighting, Track, TrackSummary, Zone

HUMAN = "person"


@dataclass(slots=True)
class AnalysisConfig:
    min_track_seconds: float = 0.6  # shorter tracks are noise
    min_observations: int = 2
    stationary_speed: float = 0.03  # normalised units per second
    stop_seconds: float = 5.0  # a stop this long counts as "stopped"
    loiter_seconds: float = 30.0  # in view this long counts as "loitering"
    loiter_stationary: float = 15.0  # or standing still this long
    walk_through_seconds: float = 15.0
    walk_through_straightness: float = 0.6
    reversal_distance: float = 0.06  # a direction change must cover this much ground
    reversals_back_and_forth: int = 2
    carry_overlap: float = 0.3  # share of the object box inside the person box
    place_distance: float = 0.15  # object left within this distance of the person's path


# ----------------------------------------------------------------------- geometry


def ground(box: Box) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2, y2)


def centre(box: Box) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2, (y1 + y2) / 2)


def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def inside(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    """Ray casting point-in-polygon."""
    x, y = point
    hit = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                hit = not hit
    return hit


def overlap_share(inner: Box, outer: Box) -> float:
    """Share of `inner`'s area that lies inside `outer`."""
    ix1, iy1, ix2, iy2 = max(inner[0], outer[0]), max(inner[1], outer[1]), min(inner[2], outer[2]), min(inner[3], outer[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    area = (inner[2] - inner[0]) * (inner[3] - inner[1])
    return ((ix2 - ix1) * (iy2 - iy1)) / area if area > 0 else 0.0


# ----------------------------------------------------------------------- tracks


def usable(track: Track, cfg: AnalysisConfig) -> bool:
    return len(track.obs) >= cfg.min_observations and track.duration >= cfg.min_track_seconds


def summarize_track(track: Track, zones: list[Zone], cfg: AnalysisConfig) -> TrackSummary:
    pts = [ground(o.box) for o in track.obs]
    times = [o.t for o in track.obs]

    path = sum(dist(pts[i - 1], pts[i]) for i in range(1, len(pts)))
    displacement = dist(pts[0], pts[-1]) if pts else 0.0
    straightness = displacement / path if path > 1e-6 else 1.0

    stationary = 0.0
    longest = current = 0.0
    for i in range(1, len(pts)):
        dt = times[i] - times[i - 1]
        if dt <= 0:
            continue
        if dist(pts[i - 1], pts[i]) / dt < cfg.stationary_speed:
            stationary += dt
            current += dt
            longest = max(longest, current)
        else:
            current = 0.0

    reversals = _reversals(pts, cfg.reversal_distance)

    in_zone: dict[str, float] = {}
    for zone in zones:
        secs = 0.0
        for i in range(1, len(pts)):
            if inside(pts[i], zone.polygon):
                secs += times[i] - times[i - 1]
        if inside(pts[0], zone.polygon) or secs > 0:
            in_zone[zone.name] = round(secs, 1)

    actions: list[str] = []
    if track.label == HUMAN:
        actions = _human_actions(track.duration, straightness, stationary, longest, reversals, cfg)
        actions += [f"entered:{name}" for name in in_zone]

    return TrackSummary(
        track_id=track.track_id,
        label=track.label,
        first_seen=round(track.first, 1),
        last_seen=round(track.last, 1),
        duration=round(track.duration, 1),
        path_length=round(path, 3),
        straightness=round(straightness, 2),
        stationary_seconds=round(stationary, 1),
        longest_stop=round(longest, 1),
        reversals=reversals,
        zones=in_zone,
        actions=actions,
        carrying=[],
        placed=[],
    )


def _reversals(pts: list[tuple[float, float]], min_dist: float) -> int:
    """Count direction changes along the dominant axis, ignoring jitter."""
    if len(pts) < 3:
        return 0
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    axis = xs if (max(xs) - min(xs)) >= (max(ys) - min(ys)) else ys
    reversals, direction, anchor = 0, 0, axis[0]
    for v in axis[1:]:
        delta = v - anchor
        if abs(delta) < min_dist:
            continue
        new_dir = 1 if delta > 0 else -1
        if direction and new_dir != direction:
            reversals += 1
        direction, anchor = new_dir, v
    return reversals


def _human_actions(duration, straightness, stationary, longest, reversals, cfg: AnalysisConfig) -> list[str]:
    actions: list[str] = []
    if longest >= cfg.stop_seconds:
        actions.append("stopped")
    if reversals >= cfg.reversals_back_and_forth:
        actions.append("back_and_forth")
    if duration >= cfg.loiter_seconds or stationary >= cfg.loiter_stationary:
        actions.append("loitering")
    if (
        not actions
        and duration <= cfg.walk_through_seconds
        and straightness >= cfg.walk_through_straightness
    ):
        actions.append("walking_through")
    if not actions:
        actions.append("walking")
    return actions


# ----------------------------------------------------------------------- objects


def attach_objects(
    people: list[tuple[Track, TrackSummary]],
    sightings: list[ObjectSighting],
    cfg: AnalysisConfig,
) -> list[str]:
    """Mark carried and placed objects on the person summaries. Returns all object labels seen."""
    labels = sorted({s.label for s in sightings})
    if not sightings or not people:
        return labels
    times = sorted({s.t for s in sightings})
    t_first, t_last = times[0], times[-1]

    for track, summary in people:
        for label in labels:
            hits = [s for s in sightings if s.label == label]
            # carried: at some key frame the object sits inside this person's box
            if any(_overlaps_person(track, s, cfg) for s in hits) and label not in summary.carrying:
                summary.carrying.append(label)
            # placed: absent at the first key frame, present at the last one, near the path,
            # and the person is gone or no longer overlapping it at the end
            at_start = [s for s in hits if s.t == t_first]
            at_end = [s for s in hits if s.t == t_last]
            if at_end and not at_start and t_last > t_first:
                for s in at_end:
                    if _near_path(track, s, cfg) and not _overlaps_person(track, s, cfg):
                        if label not in summary.placed:
                            summary.placed.append(label)
        summary.actions += [f"carrying:{x}" for x in summary.carrying]
        summary.actions += [f"placed:{x}" for x in summary.placed]
    return labels


def _box_at(track: Track, t: float, tolerance: float = 0.6) -> Box | None:
    best = min(track.obs, key=lambda o: abs(o.t - t), default=None)
    return best.box if best and abs(best.t - t) <= tolerance else None


def _overlaps_person(track: Track, s: ObjectSighting, cfg: AnalysisConfig) -> bool:
    box = _box_at(track, s.t)
    return box is not None and overlap_share(s.box, box) >= cfg.carry_overlap


def _near_path(track: Track, s: ObjectSighting, cfg: AnalysisConfig) -> bool:
    c = centre(s.box)
    return any(dist(c, ground(o.box)) <= cfg.place_distance for o in track.obs)


# ----------------------------------------------------------------------- event


_ACTION_TEXT = {
    "walking_through": "walked through",
    "walking": "walked around",
    "stopped": "stopped",
    "loitering": "stayed a long time",
    "back_and_forth": "went back and forth",
}


def build_event(
    camera: str,
    started: str,
    duration: float,
    frames: int,
    tracks: list[Track],
    sightings: list[ObjectSighting],
    zones: list[Zone],
    cfg: AnalysisConfig | None = None,
) -> EventResult:
    cfg = cfg or AnalysisConfig()
    good = [t for t in tracks if usable(t, cfg)]
    summaries = [(t, summarize_track(t, zones, cfg)) for t in good]
    people = [(t, s) for t, s in summaries if s.label == HUMAN]
    objects = attach_objects(people, sightings, cfg)
    others = Counter(s.label for _, s in summaries if s.label != HUMAN)

    actions: list[str] = []
    for _, s in people:
        for a in s.actions:
            if a not in actions:
                actions.append(a)

    return EventResult(
        camera=camera,
        started=started,
        duration=round(duration, 1),
        frames=frames,
        is_human=bool(people),
        humans=len(people),
        others=dict(others),
        actions=actions,
        summary=summary_text(camera, [s for _, s in people], others),
        tracks=[s for _, s in summaries],
        objects=objects,
    )


def summary_text(camera: str, people: list[TrackSummary], others: Counter | dict) -> str:
    if not people:
        if others:
            what = ", ".join(f"{n} {label}" for label, n in sorted(others.items()))
            return f"{camera}: no person, {what}."
        return f"{camera}: nothing relevant."
    parts = []
    for i, p in enumerate(sorted(people, key=lambda s: s.first_seen)):
        who = p.identity or ("Person" if len(people) == 1 else f"Person {i + 1}")
        verbs = [_ACTION_TEXT[a] for a in p.actions if a in _ACTION_TEXT]
        text = f"{who} {' and '.join(verbs) or 'was seen'} ({p.duration:.0f} s"
        if p.longest_stop >= 1:
            text += f", longest stop {p.longest_stop:.0f} s"
        text += ")"
        if p.zones:
            text += ", at " + ", ".join(p.zones)
        if p.carrying:
            text += ", carrying " + ", ".join(p.carrying)
        if p.placed:
            text += ", left " + ", ".join(p.placed)
        parts.append(text)
    extra = ""
    if others:
        extra = " Also: " + ", ".join(f"{n} {label}" for label, n in sorted(others.items())) + "."
    return f"{camera}: " + "; ".join(parts) + "." + extra
