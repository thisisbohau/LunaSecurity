"""Incidents: events from several cameras that belong to the same thing happening.

Pure functions over stored event rows, so grouping and titles are unit-testable.
Two events belong together when one starts within `gap` seconds after the other ended.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

LEVEL_RANK = {"none": 0, "info": 1, "suspicious": 2, "alarm": 3}
LEVEL_LABEL = {"none": "Normal", "info": "Normal", "suspicious": "Suspicious", "alarm": "Danger", "unconfirmed": "Not confirmed"}

_WHAT = [  # first matching action wins, most telling first
    ("placed:package", "left a package"),
    ("carrying:tool", "carried a tool"),
    ("loitering", "stayed a long time"),
    ("back_and_forth", "walked back and forth"),
    ("stopped", "stopped"),
    ("walking_through", "walked past"),
    ("walking", "walked around"),
]


def _span(ev: dict[str, Any]) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(ev["ts"])
    return start, start + timedelta(seconds=float(ev["data"].get("duration") or 0))


def group(events: list[dict[str, Any]], gap: float = 90.0) -> list[list[dict[str, Any]]]:
    """Group events (any order) into incidents, newest incident first, events oldest first."""
    ordered = sorted(events, key=lambda e: e["ts"])
    groups: list[list[dict[str, Any]]] = []
    end: datetime | None = None
    for ev in ordered:
        start, stop = _span(ev)
        if groups and end is not None and start <= end + timedelta(seconds=gap):
            groups[-1].append(ev)
            end = max(end, stop)
        else:
            groups.append([ev])
            end = stop
    return list(reversed(groups))


def _names(events: list[dict[str, Any]]) -> tuple[list[str], int]:
    """Known names (sure ones first) and how many people were seen at most at once."""
    sure, maybe = [], []
    for ev in events:
        for t in ev["data"].get("tracks", []):
            if t.get("label") != "person" or not t.get("identity"):
                continue
            target = maybe if t.get("identity_source") == "body" else sure
            if t["identity"] not in sure and t["identity"] not in target:
                target.append(t["identity"])
    maybe = [n for n in maybe if n not in sure]
    people = max((ev["data"].get("humans") or 0) for ev in events)
    return sure + [f"probably {n}" for n in maybe], people


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def title(events: list[dict[str, Any]]) -> str:
    cameras = list(dict.fromkeys(ev["camera"] for ev in events))
    where = "at " + _join(cameras)
    names, people = _names(events)
    if people == 0 and all(ev["data"].get("unconfirmed") for ev in events):
        return f"Camera reported a person {where}, not confirmed"
    if people == 0:
        others: dict[str, int] = {}
        for ev in events:
            for label, n in (ev["data"].get("others") or {}).items():
                others[label] = max(others.get(label, 0), n)
        what = _join([(f"{n} {label}s" if n > 1 else label) for label, n in sorted(others.items())]) or "Movement"
        return f"{what[0].upper()}{what[1:]} {where}"

    unknown = max(0, people - len(names))
    if names:
        who = names + ([f"{unknown} unknown {'person' if unknown == 1 else 'people'}"] if unknown else [])
        who_text = _join(who)
    else:
        who_text = "Unknown person" if people == 1 else f"{people} unknown people"

    signals = set()
    for ev in events:
        for t in ev["data"].get("tracks", []):
            if t.get("label") != "person":
                continue
            signals.update(t.get("actions") or [])
            signals.update(f"placed:{p}" for p in t.get("placed") or [])
            signals.update(f"carrying:{c}" for c in t.get("carrying") or [])
    plural = people > 1
    what = next((text for key, text in _WHAT if key in signals), "were seen" if plural else "was seen")
    if "mask" in {o for ev in events for o in ev["data"].get("objects") or []}:
        what += ", face possibly covered"
    who_text = who_text[0].upper() + who_text[1:]
    return f"{who_text} {what} {where}"


def build(events: list[dict[str, Any]]) -> dict[str, Any]:
    """One incident from its events (oldest first)."""
    def rank(ev: dict[str, Any]) -> tuple:
        d = ev["data"]
        return (LEVEL_RANK.get((d.get("verdict") or {}).get("level", "none"), 0), d.get("humans") or 0, bool(ev.get("snapshot")), d.get("duration") or 0)

    main = max(events, key=rank)
    level = (main["data"].get("verdict") or {}).get("level", "none")
    if all(ev["data"].get("unconfirmed") for ev in events):
        level = "unconfirmed"
    reasons: list[str] = []
    for ev in events:
        for r in (ev["data"].get("verdict") or {}).get("reasons", []):
            if r not in reasons:
                reasons.append(r)
    start = _span(events[0])[0]
    end = max(_span(ev)[1] for ev in events)
    names, people = _names(events)
    return {
        "id": events[0]["id"],
        "title": title(events),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "duration": round((end - start).total_seconds()),
        "level": level,
        "level_label": LEVEL_LABEL.get(level, "Normal"),
        "reasons": reasons,
        "cameras": list(dict.fromkeys(ev["camera"] for ev in events)),
        "people": people,
        "names": names,
        "main_event": main["id"],
        "events": [
            {
                "id": ev["id"],
                "camera": ev["camera"],
                "camera_id": ev["data"].get("camera_id"),
                "started": ev["ts"],
                "duration": ev["data"].get("duration"),
                "summary": ev["summary"],
                "level": (ev["data"].get("verdict") or {}).get("level", "none"),
                "snapshot": bool(ev.get("snapshot")),
                "clip": bool(ev["data"].get("clip")),
                "unconfirmed": bool(ev["data"].get("unconfirmed")),
                "first_frame_after": ev["data"].get("first_frame_after"),
            }
            for ev in events
        ],
    }


def incidents(rows: list[dict[str, Any]], limit: int, gap: float = 90.0, complete: bool = True) -> list[dict[str, Any]]:
    """rows: newest-first page of relevant events. Drops the oldest group when the page may have cut it."""
    groups = group(rows, gap)
    if not complete and len(groups) > 1:
        groups = groups[:-1]
    return [build(g) for g in groups[:limit]]
