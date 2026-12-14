from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
import numpy as np

from app.vision import decode_frame


CORE_API = "http://supervisor/core/api"


@dataclass(frozen=True, slots=True)
class PulseResult:
    success: bool
    sent_at: datetime
    detail: str = ""


class HomeAssistantClient:
    """Internal-only Home Assistant camera and script client."""

    def __init__(
        self,
        camera_entity: str,
        gate_script: str,
        *,
        token: str | None = None,
        base_url: str = CORE_API,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        supervisor_token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        if not supervisor_token:
            raise RuntimeError("SUPERVISOR_TOKEN is unavailable")
        self.camera_entity = camera_entity
        self.gate_script = gate_script
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {supervisor_token}"}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=10.0)

    async def camera_frame(self) -> np.ndarray:
        entity = quote(self.camera_entity.strip(), safe=".")
        response = await self._client.get(
            f"{self._base_url}/camera_proxy/{entity}",
            headers=self._headers,
        )
        response.raise_for_status()
        encoded = np.frombuffer(response.content, dtype=np.uint8)
        frame = decode_frame(encoded)
        if frame is None or frame.size == 0:
            raise ValueError("Home Assistant camera response is not a valid image")
        return frame

    async def pulse_gate(self) -> PulseResult:
        sent_at = datetime.now(UTC)
        try:
            response = await self._client.post(
                f"{self._base_url}/services/script/turn_on",
                headers={**self._headers, "Content-Type": "application/json"},
                json={"entity_id": self.gate_script},
            )
            response.raise_for_status()
            return PulseResult(True, sent_at)
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            detail = f"Home Assistant script request failed{f' ({status})' if status else ''}"
            return PulseResult(False, sent_at, detail)

    async def script_last_triggered(self) -> datetime | None:
        """When Home Assistant last ran the relay script, by anyone."""
        entity = quote(self.gate_script.strip(), safe=".")
        response = await self._client.get(
            f"{self._base_url}/states/{entity}",
            headers=self._headers,
        )
        response.raise_for_status()
        value = response.json().get("attributes", {}).get("last_triggered")
        return datetime.fromisoformat(value) if value else None

    async def entity_raw(self, entity_id: str) -> dict[str, Any] | None:
        """The entity's state object exactly as Home Assistant returns it; None if missing."""
        entity = quote(entity_id.strip(), safe=".")
        response = await self._client.get(
            f"{self._base_url}/states/{entity}",
            headers=self._headers,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def device_entities(self, entity_id: str) -> list[str]:
        """Every entity on the same Home Assistant device as `entity_id`."""
        template = (
            "{{ device_entities(device_id(%s)) | list | to_json }}" % json.dumps(entity_id.strip())
        )
        response = await self._client.post(
            f"{self._base_url}/template",
            headers={**self._headers, "Content-Type": "application/json"},
            json={"template": template},
        )
        response.raise_for_status()
        return [str(item) for item in json.loads(response.text or "[]")]

    async def history_states(self, entity_id: str, start: datetime) -> list[dict[str, Any]]:
        """The entity's state changes since `start`, oldest first (state and last_changed)."""
        response = await self._client.get(
            f"{self._base_url}/history/period/{quote(start.isoformat(), safe='')}",
            headers=self._headers,
            params={
                "filter_entity_id": entity_id.strip(),
                "minimal_response": "",
                "no_attributes": "",
            },
        )
        response.raise_for_status()
        data = response.json()
        return list(data[0]) if data else []

    async def config_entry_id(self, entity_id: str) -> str | None:
        """The config entry that provides `entity_id`."""
        template = "{{ config_entry_id(%s) }}" % json.dumps(entity_id.strip())
        response = await self._client.post(
            f"{self._base_url}/template",
            headers={**self._headers, "Content-Type": "application/json"},
            json={"template": template},
        )
        response.raise_for_status()
        value = (response.text or "").strip()
        return value if value and value != "None" else None

    async def protect_snapshot(self, entry_id: str, camera: str, at: datetime) -> bytes:
        """A frame from UniFi Protect's recording at `at`, via its Home Assistant integration."""
        response = await self._client.get(
            f"{self._base_url}/unifiprotect/snapshot/{quote(entry_id, safe='')}/"
            f"{quote(camera.strip(), safe='.')}/{quote(at.isoformat(), safe='')}",
            headers=self._headers,
            params={"width": "1280"},
        )
        response.raise_for_status()
        return response.content

    async def protect_clip(
        self, entry_id: str, camera: str, start: datetime, end: datetime, dest: Any
    ) -> None:
        """UniFi Protect's recording from `start` to `end`, written to `dest` as MP4."""
        url = (
            f"{self._base_url}/unifiprotect/video/{quote(entry_id, safe='')}/"
            f"{quote(camera.strip(), safe='.')}/{quote(start.isoformat(), safe='')}/"
            f"{quote(end.isoformat(), safe='')}"
        )
        async with self._client.stream(
            "GET", url, headers=self._headers, timeout=httpx.Timeout(120.0, connect=10.0)
        ) as response:
            response.raise_for_status()
            with open(dest, "wb") as handle:
                async for chunk in response.aiter_bytes():
                    handle.write(chunk)

    async def check_connection(self) -> None:
        response = await self._client.get(f"{self._base_url}/config", headers=self._headers)
        response.raise_for_status()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

