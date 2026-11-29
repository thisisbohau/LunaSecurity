"""Security log: proxies Luna Vision incidents, snapshots and clips through Home Assistant.

Luna Vision is LAN-only. The browser (also the app away from home) only talks to Home
Assistant: the incident list needs a logged-in user, and every image/clip URL in it is a
short-lived signed path, so <img> and <video> work without headers.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_VISION_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_URL = "/luna_alarm_static/luna-cards.js"
CARD_FILE = Path(__file__).parent / "frontend" / "luna-cards.js"
MEDIA = {"snapshot.jpg": "snapshot.jpg", "clip.mp4": "clip.mp4"}
SIGN_FOR = timedelta(hours=2)
_FLAG = f"{DOMAIN}_web"


def vision_url(hass: HomeAssistant) -> str | None:
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        url = {**entry.data, **entry.options}.get(CONF_VISION_URL)
        if url:
            return str(url).rstrip("/")
    return None


async def async_setup_web(hass: HomeAssistant, version: str) -> None:
    """Register the views and the card once per HA run (views can't be removed)."""
    if hass.data.get(_FLAG):
        return
    hass.data[_FLAG] = True
    hass.http.register_view(IncidentsView())
    hass.http.register_view(MediaView())
    hass.http.register_view(JournalView())
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(CARD_FILE), False)])
    if "frontend" not in hass.config.components:
        return
    try:
        from homeassistant.components.frontend import add_extra_js_url

        add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    except Exception:  # noqa: BLE001 - the card can still be added as a resource by hand
        _LOGGER.warning("Could not auto-load the security log card; add %s as a dashboard resource", CARD_URL)


def _signed(hass: HomeAssistant, event_id: int, kind: str) -> str:
    return async_sign_path(hass, f"/api/{DOMAIN}/media/{event_id}/{kind}", SIGN_FOR)


class IncidentsView(HomeAssistantView):
    url = f"/api/{DOMAIN}/incidents"
    name = f"api:{DOMAIN}:incidents"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        base = vision_url(hass)
        if not base:
            return self.json({"error": "not_configured", "incidents": [], "next": None})
        params = {"limit": request.query.get("limit", "10")}
        if request.query.get("before"):
            params["before"] = request.query["before"]
        try:
            async with async_get_clientsession(hass).get(f"{base}/api/incidents", params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Luna Vision unreachable: %s", err)
            return self.json({"error": "unreachable", "incidents": [], "next": None})
        for inc in data.get("incidents", []):
            for ev in inc.get("events", []):
                ev["snapshot_url"] = _signed(hass, ev["id"], "snapshot.jpg") if ev.get("snapshot") else None
                ev["clip_url"] = _signed(hass, ev["id"], "clip.mp4") if ev.get("clip") else None
        return self.json(data)


class MediaView(HomeAssistantView):
    url = f"/api/{DOMAIN}/media/{{event_id}}/{{kind}}"
    name = f"api:{DOMAIN}:media"
    requires_auth = True  # satisfied by the signed path

    async def get(self, request: web.Request, event_id: str, kind: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        base = vision_url(hass)
        if not base or kind not in MEDIA or not event_id.isdigit():
            return web.Response(status=HTTPStatus.NOT_FOUND)
        headers = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
        session = async_get_clientsession(hass)
        try:
            upstream = await session.get(f"{base}/api/events/{int(event_id)}/{MEDIA[kind]}", headers=headers, timeout=aiohttp.ClientTimeout(total=60, sock_read=20))
        except (aiohttp.ClientError, TimeoutError):
            return web.Response(status=HTTPStatus.BAD_GATEWAY)
        async with upstream:
            if upstream.status not in (200, 206):
                return web.Response(status=upstream.status)
            out = web.StreamResponse(status=upstream.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
                if h in upstream.headers:
                    out.headers[h] = upstream.headers[h]
            out.headers["Cache-Control"] = "private, max-age=3600"
            await out.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await out.write(chunk)
            await out.write_eof()
            return out


class JournalView(HomeAssistantView):
    """The alarm journal for the alarm card's log dialog, newest first."""

    url = f"/api/{DOMAIN}/journal"
    name = f"api:{DOMAIN}:journal"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        limit = max(1, min(int(request.query.get("limit", "200")), 1000))
        entries: list[dict[str, Any]] = []
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            entries += list(getattr(runtime, "journal", []))
        entries.sort(key=lambda e: e.get("ts", ""), reverse=True)
        return self.json([{"ts": e.get("ts"), "kind": e.get("kind"), "message": e.get("message")} for e in entries[:limit]])
