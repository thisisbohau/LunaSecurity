"""Frame sources: RTSP/HTTP streams via OpenCV/FFmpeg, single images, or files."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;10000000")
import cv2  # noqa: E402

_LOGGER = logging.getLogger(__name__)
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


@dataclass(slots=True)
class Frame:
    t: float  # seconds since the first frame
    image: np.ndarray  # BGR


class SourceError(RuntimeError):
    pass


def sample(
    source: str,
    *,
    duration: float,
    fps: float,
    open_timeout: float,
    should_stop=lambda: False,
) -> Iterator[Frame]:
    """Yield frames at roughly `fps` for `duration` seconds (a single frame for images)."""
    if source.lower().split("?")[0].endswith(IMAGE_EXT) and not source.startswith("rtsp"):
        image = cv2.imread(source) if os.path.exists(source) else _fetch_image(source)
        if image is None:
            raise SourceError(f"Cannot read image {source}")
        yield Frame(t=0.0, image=image)
        return

    is_file = os.path.exists(source)  # recorded clips use their own timestamps, live streams the clock
    started = time.monotonic()
    cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG)
    try:
        while not cap.isOpened():
            if time.monotonic() - started > open_timeout:
                raise SourceError(f"Could not open {source} within {open_timeout:.0f} s")
            time.sleep(0.5)
            cap.open(source, cv2.CAP_FFMPEG)

        interval = 1.0 / max(fps, 0.1)
        first: float | None = None
        next_at = 0.0
        while True:
            ok, image = cap.read()  # read every frame so the decoder never falls behind
            now = time.monotonic()
            if not ok:
                if first is None and now - started < open_timeout:
                    time.sleep(0.2)
                    continue
                if first is None:
                    raise SourceError(f"No frames from {source}")
                break
            if is_file:
                t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
                first = 0.0
            else:
                if first is None:
                    first = now
                t = now - first
            if t > duration or should_stop():
                break
            if t >= next_at:
                next_at = t + interval
                yield Frame(t=t, image=image)
    finally:
        cap.release()


def _fetch_image(url: str) -> np.ndarray | None:
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - user-configured source
            data = np.frombuffer(resp.read(), dtype=np.uint8)
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Image fetch failed for %s: %s", url, err)
        return None


def encode_jpeg(image: np.ndarray, quality: int = 80, max_width: int = 1280) -> bytes:
    h, w = image.shape[:2]
    if w > max_width:
        image = cv2.resize(image, (max_width, int(h * max_width / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else b""


def annotate(image: np.ndarray, boxes: list[tuple[tuple[float, float, float, float], str, tuple[int, int, int]]]) -> np.ndarray:
    """Draw normalised boxes with labels. Colours are BGR."""
    out = image.copy()
    h, w = out.shape[:2]
    for (x1, y1, x2, y2), label, colour in boxes:
        p1, p2 = (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h))
        cv2.rectangle(out, p1, p2, colour, 2)
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(out, (p1[0], max(0, p1[1] - th - 6)), (p1[0] + tw + 6, p1[1]), colour, -1)
        cv2.putText(out, label, (p1[0] + 3, max(th, p1[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (20, 20, 20), 1, cv2.LINE_AA)
    return out
