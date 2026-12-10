from __future__ import annotations

import json

import numpy as np
import pytest

from app.config import Settings
from app.models import CoverState
from app.mqtt_cover import (
    ATTRIBUTES_TOPIC,
    AVAILABILITY_TOPIC,
    DISCOVERY_TOPIC,
    MqttCover,
    PAYLOAD_UNKNOWN,
    STATE_TOPIC,
)
from app.web import _with_polygon


class Client:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.subscriptions: list[tuple[str, int]] = []

    def publish(self, topic: str, payload: str, **kwargs: object) -> None:
        self.messages.append((topic, payload))

    def subscribe(self, topic: str, qos: int) -> None:
        self.subscriptions.append((topic, qos))


def messages(client: Client, topic: str) -> list[str]:
    return [
        payload
        for published_topic, payload in client.messages
        if published_topic == topic
    ]


def test_web_ui_has_no_debug_mode_switch() -> None:
    assert "debug_mode" not in Settings.__annotations__
    assert Settings().snapshot_interval_seconds == 1.0
    assert Settings().moving_interval_seconds == 0.25


def test_stale_polling_options_are_ignored(tmp_path) -> None:
    options = tmp_path / "options.json"
    options.write_text(
        '{"snapshot_interval_seconds": 30, "moving_interval_seconds": 5}',
        encoding="utf-8",
    )
    settings = Settings.from_options(options)
    assert settings.snapshot_interval_seconds == 1.0
    assert settings.moving_interval_seconds == 0.25


def test_debug_page_separates_home_assistant_state_from_diagnostics() -> None:
    html = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "app"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")
    assert "Camera" in html
    assert "Home Assistant state" in html
    assert "Vision state" in html
    assert "Controller target" in html
    assert "EVENT LOG" not in html
    assert "REFERENCES" not in html
    assert "safety device" not in html


def test_mqtt_discovery_creates_main_gate_cover() -> None:
    payload = MqttCover.discovery_payload()
    assert payload["object_id"] == "main_gate"
    assert payload["default_entity_id"] == "cover.main_gate"
    assert payload["device_class"] == "gate"
    assert payload["optimistic"] is False


def test_discovery_declares_no_icon() -> None:
    """Home Assistant owns presentation; the app never chooses an icon."""
    assert "icon" not in MqttCover.discovery_payload()
    assert "mdi:" not in json.dumps(MqttCover.discovery_payload())


def test_discovery_advertises_only_open_and_close() -> None:
    payload = MqttCover.discovery_payload()
    assert payload["payload_open"] == "OPEN"
    assert payload["payload_close"] == "CLOSE"
    # A toggle relay cannot halt travel and there is no position or tilt sensor.
    assert payload["payload_stop"] is None
    for unsupported in (
        "set_position_topic",
        "position_topic",
        "tilt_command_topic",
        "tilt_status_topic",
    ):
        assert unsupported not in payload


def test_discovery_maps_only_valid_home_assistant_cover_states() -> None:
    payload = MqttCover.discovery_payload()
    assert payload["state_open"] == CoverState.OPEN.value == "open"
    assert payload["state_closed"] == CoverState.CLOSED.value == "closed"
    assert payload["state_opening"] == CoverState.OPENING.value == "opening"
    assert payload["state_closing"] == CoverState.CLOSING.value == "closing"


@pytest.mark.parametrize(
    ("cover_state", "expected"),
    [
        ("closed", "closed"),
        ("open", "open"),
        ("opening", "opening"),
        ("closing", "closing"),
        ("unknown", PAYLOAD_UNKNOWN),
    ],
)
def test_state_payload_publishes_home_assistant_cover_states(
    cover_state: str,
    expected: str,
) -> None:
    assert MqttCover.state_payload({"cover_state": cover_state}) == expected


@pytest.mark.asyncio
async def test_state_is_published_without_buffering() -> None:
    """Opening must reach Home Assistant at once, not after a settling delay."""
    status = {"available": True, "cover_state": "closed"}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client

    await mqtt.publish()
    status["cover_state"] = "opening"
    await mqtt.publish()
    status["cover_state"] = "open"
    await mqtt.publish()

    assert messages(client, STATE_TOPIC) == ["closed", "opening", "open"]


@pytest.mark.asyncio
async def test_availability_follows_the_status_payload() -> None:
    status = {"available": True, "cover_state": "open"}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client

    await mqtt.publish()
    status["available"] = False
    await mqtt.publish()
    status["available"] = True
    await mqtt.publish()

    assert messages(client, AVAILABILITY_TOPIC) == ["online", "offline", "online"]


@pytest.mark.asyncio
async def test_diagnostics_travel_as_attributes_not_as_the_cover_state() -> None:
    status = {
        "available": True,
        "cover_state": "unknown",
        "vision_state": "PARTIAL",
        "fault": True,
        "fault_reason": "gate_stopped_mid_travel",
    }
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client
    await mqtt.publish()

    assert messages(client, STATE_TOPIC) == [PAYLOAD_UNKNOWN]
    attributes = json.loads(messages(client, ATTRIBUTES_TOPIC)[-1])
    assert attributes["vision_state"] == "PARTIAL"
    assert attributes["fault"] is True
    assert attributes["fault_reason"] == "gate_stopped_mid_travel"


@pytest.mark.asyncio
async def test_connect_publishes_discovery_once() -> None:
    status = {"available": True, "cover_state": "closed"}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client
    mqtt._on_connect(client, None, None, 0, None)

    await mqtt.publish()
    status["cover_state"] = "opening"
    await mqtt.publish()

    assert len(messages(client, DISCOVERY_TOPIC)) == 1


def test_web_frame_draws_fixed_polygon() -> None:
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    annotated = _with_polygon(frame)
    assert annotated is not frame
    assert np.count_nonzero(annotated) > 0


@pytest.mark.asyncio
async def test_unchanged_state_is_not_republished() -> None:
    """A steady gate at 4 Hz should not churn retained topics."""
    status = {"available": True, "cover_state": "closed"}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client

    for _ in range(5):
        await mqtt.publish()
    assert messages(client, STATE_TOPIC) == ["closed"]
    assert messages(client, AVAILABILITY_TOPIC) == ["online"]

    status["cover_state"] = "opening"
    await mqtt.publish()
    assert messages(client, STATE_TOPIC) == ["closed", "opening"]


def test_stale_recovery_options_are_ignored(tmp_path) -> None:
    options = tmp_path / "options.json"
    options.write_text(json.dumps({
        "partial_stall_seconds": 1,
        "wrong_endpoint_seconds": 1,
        "max_gate_attempts": 3,
    }), encoding="utf-8")
    settings = Settings.from_options(options)
    assert not hasattr(settings, "max_gate_attempts")
    assert not hasattr(settings, "partial_stall_seconds")
    assert not hasattr(settings, "wrong_endpoint_seconds")
    assert settings.endpoint_travel_tolerance == 0.10


@pytest.mark.parametrize("stored,expected", [(0.08, 0.10), (0.12, 0.12)])
def test_endpoint_tolerance_migrates_old_default_and_preserves_custom_values(tmp_path, stored, expected):
    options = tmp_path / "options.json"
    options.write_text(json.dumps({"endpoint_travel_tolerance": stored}), encoding="utf-8")
    assert Settings.from_options(options).endpoint_travel_tolerance == expected


@pytest.mark.asyncio
async def test_per_frame_diagnostics_do_not_republish_attributes() -> None:
    """Each attribute change is a Home Assistant state change and HomeKit update."""
    status = {
        "available": True,
        "cover_state": "open",
        "vision_state": "OPEN",
        "confidence": 0.98,
        "last_camera_frame_time": "t0",
        "recent_observations": [{"position": "OPEN"}],
    }
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client

    await mqtt.publish()
    for second in range(1, 5):
        status["confidence"] = 0.98 - second / 100
        status["last_camera_frame_time"] = f"t{second}"
        await mqtt.publish()
    assert len(messages(client, ATTRIBUTES_TOPIC)) == 1
    attributes = json.loads(messages(client, ATTRIBUTES_TOPIC)[0])
    assert "confidence" not in attributes
    assert "recent_observations" not in attributes

    status["vision_state"] = "MOVING"
    await mqtt.publish()
    assert len(messages(client, ATTRIBUTES_TOPIC)) == 2


@pytest.mark.asyncio
async def test_a_steady_gate_publishes_nothing_further() -> None:
    """No heartbeat: with nothing changed, Home Assistant is sent nothing."""
    status = {"available": True, "cover_state": "closed", "vision_state": "CLOSED"}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client

    for _ in range(10):
        await mqtt.publish()
    assert len(messages(client, ATTRIBUTES_TOPIC)) == 1
    assert "heartbeat" not in json.loads(messages(client, ATTRIBUTES_TOPIC)[0])
    assert messages(client, STATE_TOPIC) == ["closed"]


@pytest.mark.asyncio
async def test_fault_reaches_homekit_as_its_obstruction_flag() -> None:
    """Home Assistant's HomeKit bridge maps this attribute to ObstructionDetected."""
    status = {"available": True, "cover_state": "closed", "fault": False}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client
    await mqtt.publish()
    status["fault"] = True
    status["fault_reason"] = "gate_stopped_mid_travel"
    await mqtt.publish()
    flags = [json.loads(m)["obstruction-detected"] for m in messages(client, ATTRIBUTES_TOPIC)]
    assert flags == [False, True]


@pytest.mark.asyncio
async def test_corridor_obstruction_reaches_homekit_as_its_obstruction_flag() -> None:
    status = {"available": True, "cover_state": "open", "fault": False, "obstructed": False}
    mqtt = MqttCover(lambda: status)
    client = Client()
    mqtt._client = client
    await mqtt.publish()
    status["obstructed"] = True
    await mqtt.publish()
    status["obstructed"] = False
    await mqtt.publish()
    flags = [json.loads(m)["obstruction-detected"] for m in messages(client, ATTRIBUTES_TOPIC)]
    assert flags == [False, True, False]
