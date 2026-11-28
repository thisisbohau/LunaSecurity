"""MQTT: job requests in, events out, and Home Assistant discovery.

Topics (prefix defaults to luna_vision):
  <prefix>/status                    online | offline (retained, last will)
  <prefix>/request                   JSON job request {camera|source, duration?, fps?, client?, request_id?}
  <prefix>/event                     every event (JSON)
  <prefix>/event/<camera_id>         events of one camera
  <prefix>/camera/<camera_id>/last   last event of a camera (retained; feeds the HA sensor)
  <prefix>/camera/<camera_id>/snapshot  annotated JPEG of the last event (retained; HA image entity)
  <prefix>/recent                    the last events across all cameras + today's counts (retained)
  <prefix>/result/<request_id>       the answer to a request that carried a request_id
  <prefix>/update/<request_id>       adaptive jobs: triage, live segments and the final verdict
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from .config import Settings

_LOGGER = logging.getLogger(__name__)


class MqttBridge:
    def __init__(self, settings: Settings, on_request: Callable[[dict[str, Any]], None]) -> None:
        self.s = settings
        self.m = settings.mqtt
        self.on_request = on_request
        self.connected = False
        self.client = None
        self.on_connected: Callable[[], None] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.m.host)

    def start(self) -> None:
        if not self.enabled:
            _LOGGER.info("MQTT disabled (no host configured)")
            return
        import paho.mqtt.client as mqtt

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="luna-vision")
        if self.m.username:
            c.username_pw_set(self.m.username, self.m.password)
        c.will_set(self._t("status"), "offline", qos=1, retain=True)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        c.connect_async(self.m.host, self.m.port, keepalive=30)
        c.loop_start()
        self.client = c

    def stop(self) -> None:
        if self.client:
            self.client.publish(self._t("status"), "offline", qos=1, retain=True)
            self.client.loop_stop()
            self.client.disconnect()

    def _t(self, *parts: str) -> str:
        return "/".join([self.m.prefix, *parts])

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            _LOGGER.error("MQTT connection refused: %s", reason_code)
            return
        self.connected = True
        _LOGGER.info("MQTT connected to %s:%s", self.m.host, self.m.port)
        client.subscribe(self._t("request"), qos=1)
        client.publish(self._t("status"), "online", qos=1, retain=True)
        if self.m.discovery:
            self._discovery()
        if self.on_connected:
            self.on_connected()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        self.connected = False
        _LOGGER.warning("MQTT disconnected (%s), reconnecting", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("request must be a JSON object")
        except ValueError as err:
            _LOGGER.warning("Ignoring bad MQTT request: %s", err)
            return
        payload.setdefault("client", "mqtt")
        self.on_request(payload)

    def publish_event(self, event: dict[str, Any], request_ids: list[str], snapshot: bytes | None = None) -> None:
        if not (self.client and self.connected):
            return
        body = json.dumps(event)
        cam = event.get("camera_id", "adhoc")
        self.client.publish(self._t("event"), body, qos=1)
        self.client.publish(self._t("event", cam), body, qos=1)
        self.client.publish(self._t("camera", cam, "last"), body, qos=1, retain=True)
        if snapshot and cam in self.s.cameras:
            self.client.publish(self._t("camera", cam, "snapshot"), snapshot, qos=1, retain=True)
        for rid in request_ids:
            self.client.publish(self._t("result", rid), body, qos=1)

    def publish_recent(self, recent: dict[str, Any]) -> None:
        if self.client and self.connected:
            self.client.publish(self._t("recent"), json.dumps(recent), qos=1, retain=True)

    def publish_failure(self, request_ids: list[str], camera: str, error: str) -> None:
        if self.client and self.connected:
            body = json.dumps({"error": error, "camera_id": camera, "final": True, "stage": "failed"})
            for rid in request_ids:
                self.client.publish(self._t("result", rid), body, qos=1)
                self.client.publish(self._t("update", rid), body, qos=1)

    def publish_update(self, update: dict[str, Any], request_ids: list[str]) -> None:
        if self.client and self.connected:
            for rid in request_ids:
                self.client.publish(self._t("update", rid), json.dumps(update | {"request_id": rid}), qos=1)

    def _discovery(self) -> None:
        device = {"identifiers": ["luna_vision"], "name": "Luna Vision", "manufacturer": "Luna", "model": "Vision sidecar"}
        avail = {"availability_topic": self._t("status"), "payload_available": "online", "payload_not_available": "offline"}
        dp = self.m.discovery_prefix
        self.client.publish(
            f"{dp}/binary_sensor/luna_vision/status/config",
            json.dumps({"name": "Status", "unique_id": "luna_vision_status", "state_topic": self._t("status"),
                        "payload_on": "online", "payload_off": "offline", "device_class": "connectivity", "device": device}),
            retain=True,
        )
        recent = self._t("recent")
        self.client.publish(
            f"{dp}/sensor/luna_vision/recent/config",
            json.dumps({
                "name": "Recent events",
                "unique_id": "luna_vision_recent",
                "state_topic": recent,
                "value_template": "{{ value_json.humans_today }}",
                "unit_of_measurement": "people",
                "json_attributes_topic": recent,
                "icon": "mdi:account-eye-outline",
                "device": device,
                **avail,
            }),
            retain=True,
        )
        for cam_id, cam in self.s.cameras.items():
            self.client.publish(
                f"{dp}/image/luna_vision/{cam_id}_snapshot/config",
                json.dumps({
                    "name": f"{cam.name} snapshot",
                    "unique_id": f"luna_vision_{cam_id}_snapshot",
                    "image_topic": self._t("camera", cam_id, "snapshot"),
                    "content_type": "image/jpeg",
                    "device": device,
                    **avail,
                }),
                retain=True,
            )
            topic = self._t("camera", cam_id, "last")
            self.client.publish(
                f"{dp}/sensor/luna_vision/{cam_id}_last/config",
                json.dumps({
                    "name": f"{cam.name} last event",
                    "unique_id": f"luna_vision_{cam_id}_last",
                    "state_topic": topic,
                    "value_template": "{{ value_json.summary[:250] }}",
                    "json_attributes_topic": topic,
                    "json_attributes_template": "{{ {'is_human': value_json.is_human, 'humans': value_json.humans, 'actions': value_json.actions, 'objects': value_json.objects, 'others': value_json.others, 'duration': value_json.duration, 'started': value_json.started, 'event_id': value_json.id} | tojson }}",
                    "icon": "mdi:cctv",
                    "device": device,
                    **avail,
                }),
                retain=True,
            )
            self.client.publish(
                f"{dp}/binary_sensor/luna_vision/{cam_id}_human/config",
                json.dumps({
                    "name": f"{cam.name} human in last event",
                    "unique_id": f"luna_vision_{cam_id}_human",
                    "state_topic": topic,
                    "value_template": "{{ 'ON' if value_json.is_human else 'OFF' }}",
                    "device_class": "occupancy",
                    "device": device,
                    **avail,
                }),
                retain=True,
            )
