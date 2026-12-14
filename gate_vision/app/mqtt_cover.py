from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from typing import Any

from app.gate_controller import GateController, OperationInProgressError
from app.models import CoverState, GateTarget


LOGGER = logging.getLogger(__name__)
DISCOVERY_TOPIC = "homeassistant/cover/gate_vision_main_gate/config"
COMMAND_TOPIC = "gate_vision/main_gate/set"
STATE_TOPIC = "gate_vision/main_gate/state"
ATTRIBUTES_TOPIC = "gate_vision/main_gate/attributes"
AVAILABILITY_TOPIC = "gate_vision/status"

# Home Assistant's MQTT cover reads this payload as "state is unknown".
PAYLOAD_UNKNOWN = "None"
ATTRIBUTE_KEYS = (
    "vision_state",
    "confirmed_state",
    "is_moving",
    "obstructed",
    "obstruction_cause",
    "corridor_clear_since",
    "fault",
    "fault_reason",
    "availability_reason",
    "camera_online",
    "controller_state",
    "controller_status",
    "target_state",
    "last_result",
    "last_relay_pulse",
)
# Home Assistant's HomeKit bridge copies a cover attribute of this name to the
# garage door's ObstructionDetected flag, which the Home app shows as an error
# on the gate. It carries `obstructed` (something in the open gate's corridor)
# and the `fault` flag; nothing else in HomeKit can.
HOMEKIT_ERROR_ATTRIBUTE = "obstruction-detected"


class MqttCover:
    """MQTT Discovery bridge for the single production cover entity.

    It transports state; it does not decide state, and it holds no opinion on
    how Home Assistant presents the entity.
    """

    def __init__(self, status_provider: Callable[[], dict[str, Any]]) -> None:
        self.status_provider = status_provider
        self.controller: GateController | None = None
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected: asyncio.Event | None = None
        self._published_state: str | None = None
        self._published_availability: str | None = None
        self._published_attributes: str | None = None
        self._published_homekit_error: bool | None = None

    def set_controller(self, controller: GateController) -> None:
        self.controller = controller

    async def start(self) -> None:
        from paho.mqtt.client import CallbackAPIVersion, Client

        host = os.environ.get("MQTT_HOST", "")
        if not host:
            raise RuntimeError("MQTT service information is unavailable")
        port = int(os.environ.get("MQTT_PORT", "1883"))
        username = os.environ.get("MQTT_USERNAME") or None
        password = os.environ.get("MQTT_PASSWORD") or None
        self._loop = asyncio.get_running_loop()
        self._connected = asyncio.Event()
        client = Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id="gate-vision-main-gate",
        )
        if username:
            client.username_pw_set(username, password)
        client.will_set(AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        self._client = client
        client.connect_async(host, port, keepalive=30)
        client.loop_start()
        await asyncio.wait_for(self._connected.wait(), timeout=15)

    def _on_connect(
        self,
        client: Any,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        if reason_code != 0:
            LOGGER.error("MQTT connection failed: %s", reason_code)
            return
        client.subscribe(COMMAND_TOPIC, qos=1)
        client.publish(DISCOVERY_TOPIC, json.dumps(self.discovery_payload()), qos=1, retain=True)
        availability = self._availability(self.status_provider())
        client.publish(AVAILABILITY_TOPIC, availability, qos=1, retain=True)
        self._published_availability = availability
        self._published_state = None
        self._published_attributes = None
        if self._loop is not None and self._connected is not None:
            self._loop.call_soon_threadsafe(self._connected.set)
        LOGGER.info("MQTT connected; cover discovery published")

    def _on_disconnect(
        self,
        client: Any,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        # Commands from Home Assistant and HomeKit cannot arrive while this lasts.
        LOGGER.warning("MQTT disconnected (%s); reconnecting", reason_code)

    def _on_message(self, client: Any, userdata: Any, message: Any) -> None:
        if self._loop is None or self.controller is None:
            return
        payload = message.payload.decode("utf-8", errors="replace").strip().upper()
        if getattr(message, "retain", False):
            # Home Assistant never retains cover commands. A retained one was
            # left on the broker by something else and is replayed on every
            # reconnect, so it would open the gate after any broker or app
            # restart. It is never acted on.
            LOGGER.warning(
                "IGNORED retained MQTT command %r on %s. A retained command replays on "
                "every reconnect; clear it with: mosquitto_pub -r -n -t %s",
                payload,
                message.topic,
                message.topic,
            )
            return
        if payload not in ("OPEN", "CLOSE"):
            LOGGER.warning("IGNORED unsupported MQTT cover command %r", payload)
            return
        target = GateTarget.OPEN if payload == "OPEN" else GateTarget.CLOSED
        asyncio.run_coroutine_threadsafe(self._request(target), self._loop)

    async def _request(self, target: GateTarget) -> None:
        assert self.controller is not None
        try:
            await self.controller.request_state(target, source="home_assistant", detail="MQTT cover")
        except OperationInProgressError:
            pass  # The controller logs the refusal.
        except Exception:
            LOGGER.exception("Gate command failed")

    async def publish(self) -> None:
        if self._client is None:
            return
        status = self.status_provider()
        # Retained topics only need writing when they change; a steady gate at
        # 4 Hz would otherwise churn the broker for no benefit.
        availability = self._availability(status)
        if availability != self._published_availability:
            LOGGER.info(
                "HA cover availability: %s -> %s%s",
                self._published_availability or "(none)",
                availability,
                f" ({status.get('availability_reason')})" if status.get("availability_reason") else "",
            )
            self._client.publish(AVAILABILITY_TOPIC, availability, qos=1, retain=True)
            self._published_availability = availability
        state = self.state_payload(status)
        if state != self._published_state:
            LOGGER.info(
                "HA cover state: %s -> %s",
                self._published_state or "(none)",
                state,
            )
            self._client.publish(STATE_TOPIC, state, qos=1, retain=True)
            self._published_state = state
        # Each attributes message is a Home Assistant state change and a
        # recorder write, so they too go out only when one of them changes.
        homekit_error = self.attributes(status)[HOMEKIT_ERROR_ATTRIBUTE]
        if homekit_error != self._published_homekit_error:
            if homekit_error or self._published_homekit_error is not None:
                LOGGER.info(
                    "HomeKit error flag: %s -> %s%s",
                    self._published_homekit_error,
                    homekit_error,
                    f" (obstructed={status.get('obstructed')} by {status.get('obstruction_cause')}, fault={status.get('fault_reason')})"
                    if homekit_error
                    else "",
                )
            self._published_homekit_error = homekit_error
        attributes = json.dumps(self.attributes(status), separators=(",", ":"))
        if attributes != self._published_attributes:
            self._client.publish(ATTRIBUTES_TOPIC, attributes, qos=1, retain=True)
            self._published_attributes = attributes

    async def stop(self) -> None:
        if self._client is None:
            return
        self._client.publish(AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
        self._client.disconnect()
        self._client.loop_stop()
        self._client = None
        self._published_state = None
        self._published_availability = None
        self._published_attributes = None

    @staticmethod
    def attributes(status: dict[str, Any]) -> dict[str, Any]:
        """Diagnostics for Home Assistant that change only when something happens.

        Per-frame values (scores, timestamps, recent frames) stay on the web UI.
        """
        attributes = {key: status.get(key) for key in ATTRIBUTE_KEYS}
        attributes[HOMEKIT_ERROR_ATTRIBUTE] = (
            status.get("obstructed") is True or status.get("fault") is True
        )
        return attributes

    @staticmethod
    def state_payload(status: dict[str, Any]) -> str:
        state = str(status.get("cover_state", CoverState.UNKNOWN.value))
        if state == CoverState.UNKNOWN.value:
            return PAYLOAD_UNKNOWN
        return state

    @staticmethod
    def _availability(status: dict[str, Any]) -> str:
        return "online" if status.get("available") else "offline"

    @staticmethod
    def discovery_payload() -> dict[str, Any]:
        return {
            "name": "Main Gate",
            "unique_id": "gate_vision_main_gate",
            "object_id": "main_gate",
            "default_entity_id": "cover.main_gate",
            "device_class": "gate",
            "command_topic": COMMAND_TOPIC,
            "state_topic": STATE_TOPIC,
            "json_attributes_topic": ATTRIBUTES_TOPIC,
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_open": "OPEN",
            "payload_close": "CLOSE",
            # A toggle relay cannot halt travel, so STOP is not advertised.
            "payload_stop": None,
            "state_open": CoverState.OPEN.value,
            "state_closed": CoverState.CLOSED.value,
            "state_opening": CoverState.OPENING.value,
            "state_closing": CoverState.CLOSING.value,
            "optimistic": False,
            "qos": 1,
            "device": {
                "identifiers": ["gate_vision_main_gate"],
                "name": "Main Gate",
                "manufacturer": "Vision Gate Controller",
                "model": "Camera-verified toggle gate",
            },
        }
