from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any


LOGGER = logging.getLogger(__name__)
# How often each detection entity is read from Home Assistant.
POLL_SECONDS = 1.0
# How often the camera's device is searched again for detection entities.
DISCOVER_SECONDS = 60.0
# Detection entities UniFi Protect puts on the camera's device.
DOMAINS = ("binary_sensor.", "event.")

RawReader = Callable[[str], Awaitable[dict[str, Any] | None]]
DeviceLister = Callable[[str], Awaitable[list[str]]]


class ProtectDetections:
    """Raw state of every UniFi Protect detection entity on the gate camera.

    Display only: what Home Assistant reports, unchanged, for every binary
    sensor and event entity on the camera's device, plus any extra entities
    named in the options. Nothing here affects `obstructed` or commands yet.
    """

    def __init__(self, camera_entity: str, extra: list[str | None] | None = None) -> None:
        self.camera_entity = camera_entity
        self.extra = [entity.strip() for entity in (extra or []) if (entity or "").strip()]
        self.discovered: list[str] = []
        self.discovery_error: str | None = None
        self.raw: dict[str, dict[str, Any]] = {}

    @property
    def entities(self) -> list[str]:
        return sorted(set(self.discovered) | set(self.extra))

    async def discover(self, list_device: DeviceLister) -> None:
        try:
            found = await list_device(self.camera_entity)
        except Exception as exc:  # Keep the last good list.
            if self.discovery_error is None:
                LOGGER.warning("Could not list the entities of %s: %s", self.camera_entity, exc)
            self.discovery_error = f"Could not list the camera's entities: {exc}"
            return
        self.discovery_error = None
        self.discovered = [entity for entity in found if entity.startswith(DOMAINS)]

    async def poll(self, read: RawReader) -> None:
        entities = self.entities
        results = await asyncio.gather(*(read(e) for e in entities), return_exceptions=True)
        raw: dict[str, dict[str, Any]] = {}
        for entity, result in zip(entities, results):
            if isinstance(result, BaseException):
                raw[entity] = {"entity_id": entity, "state": "read_failed", "error": str(result)}
            elif result is None:
                raw[entity] = {"entity_id": entity, "state": "not_found"}
            else:
                raw[entity] = result
        self.raw = raw

    async def run(self, list_device: DeviceLister, read: RawReader) -> None:
        loop = asyncio.get_running_loop()
        discovered_at: float | None = None
        while True:
            now = loop.time()
            if discovered_at is None or now - discovered_at >= DISCOVER_SECONDS:
                await self.discover(list_device)
                discovered_at = now
            await self.poll(read)
            await asyncio.sleep(POLL_SECONDS)

    def payload(self) -> dict[str, Any]:
        return {
            "camera_entity": self.camera_entity,
            "error": self.discovery_error,
            "entities": [self.raw.get(e, {"entity_id": e, "state": None}) for e in self.entities],
        }
