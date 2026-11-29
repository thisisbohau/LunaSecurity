"""Security log: incidents and media are proxied from Luna Vision with signed links."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.luna_alarm.const import DOMAIN

from test_integration import DATA

VISION = "http://vision.test:8090"
INCIDENTS = {
    "incidents": [{
        "id": 7, "title": "Unknown person walked past at Haustür", "start": "2026-11-29T13:00:00+00:00", "level": "info",
        "level_label": "Normal", "reasons": [], "cameras": ["Haustür"], "duration": 9, "main_event": 7, "names": [], "people": 1,
        "events": [{"id": 7, "camera": "Haustür", "started": "2026-11-29T13:00:00+00:00", "summary": "x", "level": "info", "snapshot": True, "clip": True}],
    }],
    "next": None,
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def _setup(hass, url=VISION):
    await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options={"vision_url": url} if url else {}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_incidents_are_proxied_with_signed_media(hass: HomeAssistant, hass_client, hass_client_no_auth, aioclient_mock):
    aioclient_mock.get(f"{VISION}/api/incidents", json=INCIDENTS)
    aioclient_mock.get(f"{VISION}/api/events/7/clip.mp4", content=b"\x00\x00\x00\x18ftypmp42", headers={"Content-Type": "video/mp4"})
    await _setup(hass)
    client = await hass_client()
    data = await (await client.get("/api/luna_alarm/incidents?limit=5")).json()
    ev = data["incidents"][0]["events"][0]
    assert "authSig=" in ev["snapshot_url"] and "authSig=" in ev["clip_url"]

    anon = await hass_client_no_auth()
    assert (await anon.get("/api/luna_alarm/incidents")).status == 401
    assert (await anon.get("/api/luna_alarm/media/7/clip.mp4")).status == 401  # unsigned
    clip = await anon.get(ev["clip_url"])
    assert clip.status == 200 and (await clip.read())[4:8] == b"ftyp"
    assert clip.headers["Content-Type"] == "video/mp4"

    card = await anon.get("/luna_alarm_static/luna-security-log.js")
    assert card.status == 200 and "luna-security-log" in await card.text()


async def test_without_address_the_card_says_so(hass: HomeAssistant, hass_client):
    await _setup(hass, url=None)
    data = await (await (await hass_client()).get("/api/luna_alarm/incidents")).json()
    assert data["error"] == "not_configured"


async def test_unreachable_vision_is_reported(hass: HomeAssistant, hass_client, aioclient_mock):
    aioclient_mock.get(f"{VISION}/api/incidents", exc=TimeoutError())
    await _setup(hass)
    data = await (await (await hass_client()).get("/api/luna_alarm/incidents")).json()
    assert data["error"] == "unreachable" and data["incidents"] == []
