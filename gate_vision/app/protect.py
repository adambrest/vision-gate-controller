from __future__ import annotations

import asyncio
import logging
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol


LOGGER = logging.getLogger(__name__)
# How often each detection sensor is read from Home Assistant.
POLL_SECONDS = 1.0
# How often the camera's device is searched again for the sensors.
DISCOVER_SECONDS = 60.0
# How far back Home Assistant's history is read for the last detection at startup.
HISTORY_DAYS = 7
# The snapshot is taken this long after the detection began, when the object
# is in view rather than just entering it.
SNAPSHOT_OFFSET = timedelta(seconds=1)
# The clip runs from a little before the detection to a little after it.
CLIP_PADDING = timedelta(seconds=2)
# Longer detections are cut to this, so one parked car does not fetch an hour.
CLIP_MAX = timedelta(minutes=5)

# (kind, label, the entity-id ending UniFi Protect gives the camera's
# "currently detected" sensor for that object type)
KINDS: tuple[tuple[str, str, str], ...] = (
    ("person", "Person", "_person_detected"),
    ("vehicle", "Vehicle", "_vehicle_detected"),
    ("animal", "Pet", "_animal_detected"),
)


class ProtectClient(Protocol):
    async def device_entities(self, entity_id: str) -> list[str]: ...
    async def entity_raw(self, entity_id: str) -> dict[str, Any] | None: ...
    async def history_states(self, entity_id: str, start: datetime) -> list[dict[str, Any]]: ...
    async def config_entry_id(self, entity_id: str) -> str | None: ...
    async def protect_snapshot(self, entry_id: str, camera: str, at: datetime) -> bytes: ...
    async def protect_clip(
        self, entry_id: str, camera: str, start: datetime, end: datetime, dest: Path
    ) -> None: ...


class DetectionUnavailable(Exception):
    """No snapshot or clip can be produced yet; the message says why."""


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


@dataclass(slots=True)
class Detection:
    kind: str
    label: str
    suffix: str
    entity_id: str | None = None
    override: bool = False
    state: str | None = None
    # When the sensor last turned on, and when that detection ended (None
    # while it is still on).
    last_on: datetime | None = None
    last_off: datetime | None = None
    seeded: bool = False
    error: str | None = None

    def observe(self, state: str, changed: datetime | None) -> None:
        """Follow on/off changes as they are polled."""
        previous, self.state = self.state, state
        if changed is None or previous == state:
            return
        if previous is None:
            # First reading: correct what history said, if the sensor has
            # changed since or history did not reach back far enough.
            if state == "on" and (self.last_on is None or changed > self.last_on):
                self.last_on, self.last_off = changed, None
            elif state != "on" and self.last_on is not None and self.last_off is None:
                if changed >= self.last_on:
                    self.last_off = changed
            return
        if state == "on":
            self.last_on, self.last_off = changed, None
        elif previous == "on":
            self.last_off = changed

    def seed(self, history: list[dict[str, Any]]) -> None:
        """The last on-period in Home Assistant's history."""
        last_on = last_off = None
        previous = None
        for item in history:
            state = item.get("state")
            changed = _parse(item.get("last_changed"))
            if state == "on" and previous != "on":
                last_on, last_off = changed, None
            elif state != "on" and previous == "on":
                last_off = changed
            previous = state
        if last_on is not None and (self.last_on is None or last_on > self.last_on):
            self.last_on, self.last_off = last_on, last_off
        self.seeded = True

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "entity_id": self.entity_id,
            "state": self.state,
            "last_on": self.last_on.isoformat() if self.last_on else None,
            "last_off": self.last_off.isoformat() if self.last_off else None,
            "error": self.error,
        }


class ProtectDetections:
    """The camera's UniFi Protect person, vehicle and pet detections.

    For each: whether it is detected now, when it was last detected and for
    how long, a snapshot from that moment and a clip of the whole detection,
    both from Protect's recording.

    `present()` also feeds `obstructed`: Protect makes these AI detections
    only inside the camera's Detection Zone, which is drawn over the gate, so
    a detection that is on means a person, vehicle or animal is in that zone.
    """

    def __init__(
        self,
        camera_entity: str,
        overrides: dict[str, str | None] | None = None,
        clip_dir: Path | None = None,
    ) -> None:
        self.camera_entity = camera_entity
        self.discovery_error: str | None = None
        self.detections: dict[str, Detection] = {}
        for kind, label, suffix in KINDS:
            override = ((overrides or {}).get(kind) or "").strip() or None
            self.detections[kind] = Detection(
                kind, label, suffix, entity_id=override, override=override is not None
            )
        self._entry_id: str | None = None
        self._snapshots: dict[str, tuple[datetime, bytes]] = {}
        self._clips: dict[str, tuple[tuple[datetime, datetime], Path]] = {}
        self._locks = {kind: asyncio.Lock() for kind, _, _ in KINDS}
        self._clip_dir = clip_dir or Path(tempfile.gettempdir()) / "gate_vision_clips"

    async def discover(self, client: ProtectClient) -> None:
        try:
            found = await client.device_entities(self.camera_entity)
        except Exception as exc:  # Keep the last good choice.
            if self.discovery_error is None:
                LOGGER.warning("Could not list the entities of %s: %s", self.camera_entity, exc)
            self.discovery_error = f"Could not list the camera's entities: {exc}"
            return
        self.discovery_error = None
        for detection in self.detections.values():
            if detection.override:
                continue
            matches = sorted(
                e for e in found if e.startswith("binary_sensor.") and e.endswith(detection.suffix)
            )
            entity = matches[0] if matches else None
            if entity != detection.entity_id:
                detection.entity_id, detection.state, detection.seeded = entity, None, False
                detection.last_on = detection.last_off = None

    async def poll(self, client: ProtectClient) -> None:
        for detection in self.detections.values():
            if detection.entity_id is None:
                detection.error = f"No binary_sensor ending in {detection.suffix} on the camera's device"
                continue
            try:
                if not detection.seeded:
                    start = datetime.now(UTC) - timedelta(days=HISTORY_DAYS)
                    detection.seed(await client.history_states(detection.entity_id, start))
                raw = await client.entity_raw(detection.entity_id)
            except Exception as exc:
                detection.error = f"Could not read {detection.entity_id}: {exc}"
                continue
            if raw is None:
                detection.error = f"{detection.entity_id} not found"
                continue
            detection.error = None
            detection.observe(str(raw.get("state")), _parse(raw.get("last_changed")))

    async def run(self, client: ProtectClient) -> None:
        loop = asyncio.get_running_loop()
        discovered_at: float | None = None
        while True:
            now = loop.time()
            if discovered_at is None or now - discovered_at >= DISCOVER_SECONDS:
                await self.discover(client)
                discovered_at = now
            await self.poll(client)
            await asyncio.sleep(POLL_SECONDS)

    def present(self) -> tuple[str, ...]:
        """The kinds detected right now, from the last good reading of each."""
        return tuple(
            d.kind
            for d in self.detections.values()
            if d.entity_id is not None and d.error is None and d.state == "on"
        )

    def payload(self) -> dict[str, Any]:
        return {
            "camera_entity": self.camera_entity,
            "error": self.discovery_error,
            "kinds": [d.payload() for d in self.detections.values()],
        }

    def _detection(self, kind: str) -> Detection:
        detection = self.detections.get(kind)
        if detection is None:
            raise KeyError(kind)
        if detection.last_on is None:
            raise DetectionUnavailable(f"No {detection.label.lower()} detection recorded yet")
        return detection

    async def _entry(self, client: ProtectClient) -> str:
        if self._entry_id is None:
            self._entry_id = await client.config_entry_id(self.camera_entity)
            if not self._entry_id:
                raise DetectionUnavailable(f"{self.camera_entity} has no UniFi Protect config entry")
        return self._entry_id

    async def snapshot(self, kind: str, client: ProtectClient) -> bytes:
        """Protect's recorded frame from just after the last detection began."""
        detection = self._detection(kind)
        assert detection.last_on is not None
        cached = self._snapshots.get(kind)
        if cached is not None and cached[0] == detection.last_on:
            return cached[1]
        async with self._locks[kind]:
            cached = self._snapshots.get(kind)
            if cached is not None and cached[0] == detection.last_on:
                return cached[1]
            image = await client.protect_snapshot(
                await self._entry(client), self.camera_entity, detection.last_on + SNAPSHOT_OFFSET
            )
            self._snapshots[kind] = (detection.last_on, image)
            return image

    async def clip(self, kind: str, client: ProtectClient) -> Path:
        """Protect's recording of the last detection, start to end, as an MP4 file."""
        detection = self._detection(kind)
        assert detection.last_on is not None
        if detection.last_off is None:
            raise DetectionUnavailable(f"{detection.label} is still detected; the clip is ready once it ends")
        start = detection.last_on - CLIP_PADDING
        end = min(detection.last_off + CLIP_PADDING, detection.last_on + CLIP_MAX)
        async with self._locks[kind]:
            cached = self._clips.get(kind)
            if cached is not None and cached[0] == (start, end) and cached[1].exists():
                return cached[1]
            self._clip_dir.mkdir(parents=True, exist_ok=True)
            dest = self._clip_dir / f"{kind}.mp4"
            partial = dest.with_suffix(".part")
            await client.protect_clip(await self._entry(client), self.camera_entity, start, end, partial)
            partial.replace(dest)
            self._clips[kind] = ((start, end), dest)
            return dest
