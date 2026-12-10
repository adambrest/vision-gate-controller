from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from app.homeassistant import HomeAssistantClient
from app.protect import ProtectDetections


CHANGED = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_entity_state_reads_state_and_last_changed_or_reports_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("binary_sensor.garage_person_detected"):
            return httpx.Response(
                200, json={"state": "on", "last_changed": CHANGED.isoformat()}
            )
        return httpx.Response(404, json={"message": "Entity not found."})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = HomeAssistantClient("camera.x", "script.y", token="t", client=async_client)
    assert await client.entity_state("binary_sensor.garage_person_detected") == ("on", CHANGED)
    assert await client.entity_state("binary_sensor.missing") == (None, None)
    await async_client.aclose()


@pytest.mark.asyncio
async def test_poll_reports_each_sensor_missing_ones_and_read_failures() -> None:
    detections = ProtectDetections({
        "person": "binary_sensor.p",
        "vehicle": "binary_sensor.v",
        "animal": "binary_sensor.a",
    })

    async def read(entity: str) -> tuple[str | None, datetime | None]:
        if entity == "binary_sensor.p":
            return "on", CHANGED
        if entity == "binary_sensor.v":
            return None, None
        raise httpx.ConnectError("down")

    await detections.poll(read)
    payload = {item["kind"]: item for item in detections.payload()}
    assert payload["person"]["detected"] is True
    assert payload["person"]["since"] == CHANGED.isoformat()
    assert payload["vehicle"]["state"] == "not_found"
    assert payload["animal"]["state"] == "error"
    assert payload["animal"]["detected"] is False


def test_an_empty_or_null_entity_is_left_out() -> None:
    detections = ProtectDetections({"person": "binary_sensor.p", "vehicle": "", "animal": None})
    assert [item["kind"] for item in detections.payload()] == ["person"]
