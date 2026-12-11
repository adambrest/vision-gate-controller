from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.homeassistant import HomeAssistantClient
from app.protect import ProtectDetections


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


@pytest.mark.asyncio
async def test_shows_every_detection_entity_on_the_camera_device_unchanged() -> None:
    detections = ProtectDetections("camera.garage", ["binary_sensor.extra", "", None])

    async def list_device(camera: str) -> list[str]:
        assert camera == "camera.garage"
        return [
            "camera.garage",
            "sensor.garage_uptime",
            "binary_sensor.garage_person_detected",
            "event.garage_doorbell",
        ]

    async def read(entity: str) -> dict[str, Any] | None:
        if entity == "binary_sensor.garage_person_detected":
            return PERSON
        if entity == "binary_sensor.extra":
            return None
        raise httpx.ConnectError("down")

    await detections.discover(list_device)
    await detections.poll(read)
    payload = detections.payload()
    by_id = {item["entity_id"]: item for item in payload["entities"]}
    assert set(by_id) == {
        "binary_sensor.extra",
        "binary_sensor.garage_person_detected",
        "event.garage_doorbell",
    }
    assert by_id["binary_sensor.garage_person_detected"] == PERSON
    assert by_id["binary_sensor.extra"]["state"] == "not_found"
    assert by_id["event.garage_doorbell"]["state"] == "read_failed"
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_a_failed_discovery_keeps_the_last_list_and_says_why() -> None:
    detections = ProtectDetections("camera.garage")

    async def good(camera: str) -> list[str]:
        return ["binary_sensor.garage_person_detected"]

    async def bad(camera: str) -> list[str]:
        raise httpx.ConnectError("down")

    await detections.discover(good)
    await detections.discover(bad)
    assert detections.entities == ["binary_sensor.garage_person_detected"]
    assert "down" in detections.payload()["error"]
