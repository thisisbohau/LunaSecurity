"""Rule tests for the analysis core, using synthetic tracks."""

from luna_vision.analysis import AnalysisConfig, build_event, inside, summarize_track
from luna_vision.models import ObjectSighting, Observation, Track, Zone

CFG = AnalysisConfig()
DOOR = Zone(name="door", polygon=[(0.4, 0.6), (0.6, 0.6), (0.6, 0.9), (0.4, 0.9)], kind="door")


def person(points, fps=4.0, tid=1, size=0.1, label="person"):
    """points: list of ground positions (x, y); one per frame at `fps`."""
    obs = [Observation(t=i / fps, box=(x - size / 2, y - 2 * size, x + size / 2, y), conf=0.9) for i, (x, y) in enumerate(points)]
    return Track(track_id=tid, label=label, obs=obs)


def line(a, b, n):
    return [(a[0] + (b[0] - a[0]) * i / (n - 1), a[1] + (b[1] - a[1]) * i / (n - 1)) for i in range(n)]


def test_point_in_polygon():
    assert inside((0.5, 0.7), DOOR.polygon)
    assert not inside((0.1, 0.1), DOOR.polygon)


def test_walking_through():
    s = summarize_track(person(line((0.1, 0.5), (0.9, 0.5), 24)), [], CFG)
    assert s.actions == ["walking_through"]
    assert s.straightness > 0.95


def test_stop_at_door_is_stopped_and_entered():
    pts = line((0.1, 0.8), (0.5, 0.8), 12) + [(0.5, 0.8)] * 32 + line((0.5, 0.8), (0.1, 0.8), 12)
    s = summarize_track(person(pts), [DOOR], CFG)
    assert "stopped" in s.actions
    assert "entered:door" in s.actions
    assert s.longest_stop >= 7


def test_back_and_forth_and_loitering():
    pts = []
    for _ in range(4):
        pts += line((0.2, 0.5), (0.8, 0.5), 20) + line((0.8, 0.5), (0.2, 0.5), 20)
    s = summarize_track(person(pts), [], CFG)
    assert "back_and_forth" in s.actions
    assert "loitering" in s.actions  # 160 frames at 4 fps = 40 s


def test_jitter_is_not_back_and_forth():
    pts = [(0.5 + (0.01 if i % 2 else -0.01), 0.5) for i in range(40)]
    s = summarize_track(person(pts), [], CFG)
    assert s.reversals == 0


def test_animals_only_is_not_human():
    ev = build_event("Garten", "2026-11-28T21:00:00", 10, 40, [person(line((0.1, 0.5), (0.9, 0.5), 20), label="cat")], [], [])
    assert not ev.is_human
    assert ev.others == {"cat": 1}
    assert "no person" in ev.summary


def test_short_noise_track_is_dropped():
    ev = build_event("Garten", "t", 5, 20, [person([(0.5, 0.5)])], [], [])
    assert ev.tracks == [] and not ev.is_human


def test_carrying_and_placing_a_package():
    # Person walks to the door, stands, walks away. Package inside their box early, on the floor at the end.
    pts = line((0.1, 0.8), (0.5, 0.8), 12) + [(0.5, 0.8)] * 12 + line((0.5, 0.8), (0.1, 0.8), 12)
    track = person(pts)
    carried = ObjectSighting(t=1.0, label="package", box=(0.23, 0.68, 0.27, 0.74), conf=0.6)
    placed = ObjectSighting(t=8.75, label="package", box=(0.52, 0.74, 0.58, 0.80), conf=0.7)
    start = ObjectSighting(t=0.0, label="tool", box=(0.9, 0.1, 0.95, 0.15), conf=0.5)
    ev = build_event("Haustür", "t", 9, 36, [track], [start, carried, placed], [DOOR])
    p = ev.tracks[0]
    assert "package" in p.carrying
    assert "package" in p.placed
    assert "placed:package" in ev.actions
    assert "left package" in ev.summary


def test_summary_text_mentions_duration_and_zone():
    pts = line((0.1, 0.8), (0.5, 0.8), 12) + [(0.5, 0.8)] * 32
    ev = build_event("Haustür", "t", 11, 44, [person(pts)], [], [DOOR])
    assert ev.summary.startswith("Haustür: Person stopped")
    assert "at door" in ev.summary
