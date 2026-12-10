from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime


LOGGER = logging.getLogger(__name__)
# How often the detection sensors are read from Home Assistant.
POLL_SECONDS = 1.0

# entity id -> (state, last_changed); state is None when the entity does not exist.
StateReader = Callable[[str], Awaitable[tuple[str | None, datetime | None]]]


@dataclass(slots=True)
class Detection:
    """One UniFi Protect smart-detection sensor as Home Assistant reports it."""

    kind: str
    entity: str
    # on, off, unavailable, unknown, not_found, error, or None before the first read.
    state: str | None = None
    since: datetime | None = None

    def payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "entity": self.entity,
            "state": self.state,
            "detected": self.state == "on",
            "since": self.since.isoformat() if self.since is not None else None,
        }


class ProtectDetections:
    """Display-only for now: person, vehicle and animal detections in the gate zone.

    They do not yet affect `obstructed` or any command.
    """

    def __init__(self, entities: dict[str, str | None]) -> None:
        self.items = [
            Detection(kind, (entity or "").strip())
            for kind, entity in entities.items()
            if (entity or "").strip()
        ]
        self._failing: set[str] = set()

    async def poll(self, read: StateReader) -> None:
        results = await asyncio.gather(
            *(read(item.entity) for item in self.items), return_exceptions=True
        )
        for item, result in zip(self.items, results):
            if isinstance(result, BaseException):
                item.state, item.since = "error", None
                if item.entity not in self._failing:
                    self._failing.add(item.entity)
                    LOGGER.warning("Could not read %s: %s", item.entity, result)
                continue
            self._failing.discard(item.entity)
            state, since = result
            item.state = state if state is not None else "not_found"
            item.since = since

    async def run(self, read: StateReader) -> None:
        while True:
            await self.poll(read)
            await asyncio.sleep(POLL_SECONDS)

    def payload(self) -> list[dict[str, object]]:
        return [item.payload() for item in self.items]
