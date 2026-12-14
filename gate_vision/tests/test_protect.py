from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.homeassistant import HomeAssistantClient
from app.protect import DetectionUnavailable, ProtectDetections


PERSON = {
    "entity_id": "binary_sensor.garage_person_detected",
    "state": "on",
    "attributes": {"event_score": 87, "friendly_name": "Garage Person detected"},
    "last_changed": "2026-12-11T01:00:00+00:00",
}


@pytest.mark.asyncio
async def test_client_lists_device_entities_and_returns_raw_state() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/template"):
            template = json.loads(request.content)["template"]
            assert 'device_id("camera.garage_high_resolution_channel")' in template
            return httpx.Response(200, text='["camera.garage_high_resolution_channel", '
                                  '"binary_sensor.garage_person_detected"]')
        if request.url.path.endswith("binary_sensor.garage_person_detected"):
            return httpx.Response(200, json=PERSON)
        return httpx.Response(404, json={"message": "Entity not found."})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = HomeAssistantClient("camera.x", "script.y", token="t", client=async_client)
    assert await client.device_entities("camera.garage_high_resolution_channel") == [
        "camera.garage_high_resolution_channel",
        "binary_sensor.garage_person_detected",
    ]
    assert await client.entity_raw("binary_sensor.garage_person_detected") == PERSON
    assert await client.entity_raw("binary_sensor.missing") is None
    await async_client.aclose()


T0 = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
DEVICE = [
    "camera.garage_high_resolution_channel",
    "binary_sensor.garage_person_detected",
    "binary_sensor.garage_vehicle_detected",
    "binary_sensor.garage_animal_detected",
    "binary_sensor.garage_detections_person",
    "binary_sensor.garage_motion",
    "event.garage_vehicle",
]


class FakeClient:
    def __init__(self) -> None:
        self.states: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.snapshots: list[datetime] = []
        self.clips: list[tuple[datetime, datetime]] = []

    async def device_entities(self, entity_id: str) -> list[str]:
        return DEVICE

    async def entity_raw(self, entity_id: str) -> dict[str, Any] | None:
        return self.states.get(entity_id, {"entity_id": entity_id, "state": "off"})

    async def history_states(self, entity_id: str, start: datetime) -> list[dict[str, Any]]:
        return self.history.get(entity_id, [])

    async def config_entry_id(self, entity_id: str) -> str | None:
        return "entry123"

    async def protect_snapshot(self, entry_id: str, camera: str, at: datetime) -> bytes:
        self.snapshots.append(at)
        return b"jpeg"

    async def protect_clip(self, entry_id, camera, start, end, dest: Path) -> None:
        self.clips.append((start, end))
        Path(dest).write_bytes(b"mp4")


def state(value: str, at: datetime) -> dict[str, Any]:
    return {"state": value, "last_changed": at.isoformat()}


@pytest.mark.asyncio
async def test_only_the_person_vehicle_and_pet_sensors_are_shown() -> None:
    client = FakeClient()
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)
    await detections.poll(client)
    shown = {item["kind"]: item["entity_id"] for item in detections.payload()["kinds"]}
    assert shown == {
        "person": "binary_sensor.garage_person_detected",
        "vehicle": "binary_sensor.garage_vehicle_detected",
        "animal": "binary_sensor.garage_animal_detected",
    }
    assert [item["label"] for item in detections.payload()["kinds"]] == ["Person", "Vehicle", "Pet"]


@pytest.mark.asyncio
async def test_last_detection_comes_from_history_then_follows_changes() -> None:
    client = FakeClient()
    person = "binary_sensor.garage_person_detected"
    client.history[person] = [
        state("off", T0),
        state("on", T0 + timedelta(minutes=1)),
        state("off", T0 + timedelta(minutes=2)),
        state("on", T0 + timedelta(minutes=5)),
        state("off", T0 + timedelta(minutes=5, seconds=40)),
    ]
    client.states[person] = {"state": "off", "last_changed": (T0 + timedelta(minutes=5, seconds=40)).isoformat()}
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)
    await detections.poll(client)
    item = detections.payload()["kinds"][0]
    assert item["last_on"] == (T0 + timedelta(minutes=5)).isoformat()
    assert item["last_off"] == (T0 + timedelta(minutes=5, seconds=40)).isoformat()

    client.states[person] = {"state": "on", "last_changed": (T0 + timedelta(minutes=9)).isoformat()}
    await detections.poll(client)
    item = detections.payload()["kinds"][0]
    assert item["state"] == "on"
    assert item["last_on"] == (T0 + timedelta(minutes=9)).isoformat()
    assert item["last_off"] is None

    client.states[person] = {"state": "off", "last_changed": (T0 + timedelta(minutes=9, seconds=12)).isoformat()}
    await detections.poll(client)
    assert detections.payload()["kinds"][0]["last_off"] == (T0 + timedelta(minutes=9, seconds=12)).isoformat()


@pytest.mark.asyncio
async def test_snapshot_is_from_just_after_the_detection_began_and_cached() -> None:
    client = FakeClient()
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)
    client.states["binary_sensor.garage_vehicle_detected"] = {"state": "on", "last_changed": T0.isoformat()}
    await detections.poll(client)
    await detections.poll(client)
    detections.detections["vehicle"].observe("on", T0)  # no change
    assert await detections.snapshot("vehicle", client) == b"jpeg"
    assert await detections.snapshot("vehicle", client) == b"jpeg"
    assert client.snapshots == [T0 + timedelta(seconds=1)]


@pytest.mark.asyncio
async def test_no_snapshot_before_any_detection() -> None:
    client = FakeClient()
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)
    await detections.poll(client)
    with pytest.raises(DetectionUnavailable):
        await detections.snapshot("animal", client)


@pytest.mark.asyncio
async def test_clip_covers_the_whole_detection_once_it_ends(tmp_path) -> None:
    client = FakeClient()
    person = "binary_sensor.garage_person_detected"
    detections = ProtectDetections("camera.garage_high_resolution_channel", clip_dir=tmp_path)
    await detections.discover(client)
    await detections.poll(client)
    client.states[person] = {"state": "on", "last_changed": T0.isoformat()}
    await detections.poll(client)
    with pytest.raises(DetectionUnavailable):
        await detections.clip("person", client)
    client.states[person] = {"state": "off", "last_changed": (T0 + timedelta(seconds=30)).isoformat()}
    await detections.poll(client)
    path = await detections.clip("person", client)
    assert path.read_bytes() == b"mp4"
    assert await detections.clip("person", client) == path
    assert client.clips == [(T0 - timedelta(seconds=2), T0 + timedelta(seconds=32))]


@pytest.mark.asyncio
async def test_a_long_detection_clip_is_capped_at_five_minutes(tmp_path) -> None:
    client = FakeClient()
    vehicle = "binary_sensor.garage_vehicle_detected"
    detections = ProtectDetections("camera.garage_high_resolution_channel", clip_dir=tmp_path)
    await detections.discover(client)
    await detections.poll(client)
    client.states[vehicle] = {"state": "on", "last_changed": T0.isoformat()}
    await detections.poll(client)
    client.states[vehicle] = {"state": "off", "last_changed": (T0 + timedelta(hours=2)).isoformat()}
    await detections.poll(client)
    await detections.clip("vehicle", client)
    assert client.clips == [(T0 - timedelta(seconds=2), T0 + timedelta(minutes=5))]


@pytest.mark.asyncio
async def test_a_failed_discovery_keeps_the_last_choice_and_says_why() -> None:
    client = FakeClient()
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)

    class Down(FakeClient):
        async def device_entities(self, entity_id: str) -> list[str]:
            raise httpx.ConnectError("down")

    await detections.discover(Down())
    assert detections.detections["person"].entity_id == "binary_sensor.garage_person_detected"
    assert "down" in detections.payload()["error"]


@pytest.mark.asyncio
async def test_client_builds_protect_media_urls() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.raw_path, "ascii"))
        if request.url.path.endswith("/template"):
            return httpx.Response(200, text="entry123")
        if "/history/period/" in request.url.path:
            return httpx.Response(200, json=[[state("on", T0)]])
        return httpx.Response(200, content=b"data")

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = HomeAssistantClient("camera.x", "script.y", token="t", client=async_client)
    assert await client.config_entry_id("camera.garage") == "entry123"
    assert await client.history_states("binary_sensor.p", T0) == [state("on", T0)]
    assert await client.protect_snapshot("entry123", "camera.garage", T0) == b"data"
    assert seen[-1].startswith("/core/api/unifiprotect/snapshot/entry123/camera.garage/2026-12-14T08%3A00%3A00%2B00%3A00")


@pytest.mark.asyncio
async def test_present_lists_the_kinds_detected_now() -> None:
    client = FakeClient()
    detections = ProtectDetections("camera.garage_high_resolution_channel")
    await detections.discover(client)
    await detections.poll(client)
    assert detections.present() == ()
    client.states["binary_sensor.garage_vehicle_detected"] = state("on", T0)
    await detections.poll(client)
    assert detections.present() == ("vehicle",)


@pytest.mark.asyncio
async def test_only_detections_that_begin_while_the_gate_is_open_are_recorded() -> None:
    client = FakeClient()
    person = "binary_sensor.garage_person_detected"
    gate = {"open": False}
    detections = ProtectDetections(
        "camera.garage_high_resolution_channel", gate_open=lambda: gate["open"]
    )
    await detections.discover(client)
    await detections.poll(client)
    # Someone walks past the closed gate: not recorded, but still present.
    client.states[person] = state("on", T0)
    await detections.poll(client)
    assert detections.detections["person"].last_on is None
    assert detections.present() == ("person",)
    client.states[person] = state("off", T0 + timedelta(seconds=20))
    await detections.poll(client)
    assert detections.detections["person"].last_off is None
    # Gate open: recorded.
    gate["open"] = True
    client.states[person] = state("on", T0 + timedelta(minutes=1))
    await detections.poll(client)
    client.states[person] = state("off", T0 + timedelta(minutes=2))
    await detections.poll(client)
    item = detections.detections["person"]
    assert (item.last_on, item.last_off) == (T0 + timedelta(minutes=1), T0 + timedelta(minutes=2))


@pytest.mark.asyncio
async def test_history_keeps_only_detections_from_while_the_gate_was_open() -> None:
    client = FakeClient()
    person = "binary_sensor.garage_person_detected"
    client.history["cover.main_gate"] = [
        state("closed", T0),
        state("open", T0 + timedelta(minutes=10)),
        state("closing", T0 + timedelta(minutes=20)),
        state("closed", T0 + timedelta(minutes=21)),
    ]
    client.history[person] = [
        state("off", T0),
        state("on", T0 + timedelta(minutes=12)),
        state("off", T0 + timedelta(minutes=13)),
        state("on", T0 + timedelta(minutes=30)),  # gate closed: left out
        state("off", T0 + timedelta(minutes=31)),
    ]
    client.states[person] = state("off", T0 + timedelta(minutes=31))
    detections = ProtectDetections("camera.garage_high_resolution_channel", gate_open=lambda: False)
    await detections.discover(client)
    await detections.poll(client)
    item = detections.detections["person"]
    assert (item.last_on, item.last_off) == (T0 + timedelta(minutes=12), T0 + timedelta(minutes=13))
