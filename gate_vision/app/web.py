from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.journal import describe_source
from app.models import GateTarget
from app.protect import DetectionUnavailable
from app import vision
from app.vision import REFERENCE_RESOLUTION


LOGGER = logging.getLogger(__name__)


def ingress_user(request: Request) -> str | None:
    """The Home Assistant user behind an Ingress request, as HA reports it."""
    return (
        request.headers.get("X-Remote-User-Display-Name")
        or request.headers.get("X-Remote-User-Name")
        or None
    )


def _refuse(what: str, user: str | None, reason: str) -> HTTPException:
    LOGGER.warning("REFUSED %s from %s: %s", what, describe_source("web_ui", user), reason)
    return HTTPException(status_code=409, detail=reason)


def create_web_app(runtime: Any) -> FastAPI:
    app = FastAPI(title="Vision Gate Controller")
    root = Path(__file__).resolve().parent
    app.mount("/static", StaticFiles(directory=root / "static"), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(root / "templates" / "index.html")

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        return runtime.status_payload()

    @app.get("/api/frame")
    async def frame() -> Response:
        return _jpeg(_with_polygon(runtime.latest_frame, runtime.zone.points))

    @app.get("/api/region")
    async def region() -> Response:
        return _jpeg(runtime.latest_region)

    @app.post("/api/request/{target}", status_code=202)
    async def request(target: GateTarget, http: Request) -> dict[str, bool]:
        user = ingress_user(http)
        what = f"{target.value} command"
        state = runtime.status_payload()
        if not state["available"]:
            raise _refuse(what, user, "Camera vision is unavailable")
        if state["is_moving"]:
            raise _refuse(what, user, "Gate is moving; controls are locked")
        if runtime.controller is not None and runtime.controller.active:
            raise _refuse(what, user, "A gate operation is already active")
        runtime.start_request(target, source="web_ui", detail=user)
        return {"accepted": True}

    @app.get("/api/detections/{kind}/snapshot")
    async def detection_snapshot(kind: str) -> Response:
        try:
            image = await runtime.detections.snapshot(kind, runtime.protect_client)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown detection {kind!r}")
        except DetectionUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            LOGGER.warning("UniFi Protect snapshot for %s failed: %s", kind, exc)
            raise HTTPException(status_code=502, detail=f"UniFi Protect snapshot failed: {exc}")
        return Response(image, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/detections/{kind}/clip")
    async def detection_clip(kind: str) -> FileResponse:
        try:
            path = await runtime.detections.clip(kind, runtime.protect_client)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown detection {kind!r}")
        except DetectionUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            LOGGER.warning("UniFi Protect clip for %s failed: %s", kind, exc)
            raise HTTPException(status_code=502, detail=f"UniFi Protect clip failed: {exc}")
        # FileResponse answers byte-range requests, which Safari needs to play MP4.
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})

    @app.post("/api/zone/learn")
    async def learn_zone(http: Request) -> dict[str, Any]:
        """The person looking at the camera says the obstruction zone is empty."""
        user = ingress_user(http)
        reason = runtime.learn_zone_now()
        if reason is not None:
            raise _refuse("Learn empty zone", user, reason)
        LOGGER.info("Obstruction zone learned as empty by %s", describe_source("web_ui", user))
        return {"learned": True, "zone_learned": runtime.zone.learned_count()}

    @app.post("/api/pulse", status_code=202)
    async def pulse(http: Request) -> dict[str, bool]:
        """Deliberate override: one relay pulse, no target, no verification."""
        user = ingress_user(http)
        state = runtime.status_payload()
        if state["is_moving"]:
            raise _refuse("Manual relay pulse", user, "Gate is moving; controls are locked")
        if runtime.controller is not None and runtime.controller.active:
            raise _refuse("Manual relay pulse", user, "A gate operation is already active")
        runtime.start_manual_pulse(source="web_ui", detail=user)
        return {"accepted": True}

    return app


def _jpeg(image: Any) -> Response:
    if image is None:
        raise HTTPException(status_code=503, detail="No camera frame is available")
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise HTTPException(status_code=500, detail="Image encoding failed")
    return Response(
        encoded.tobytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


def _with_polygon(image: Any, zone: list[tuple[float, float]] | None = None) -> Any:
    if image is None:
        return None
    annotated = image.copy()
    height, width = annotated.shape[:2]
    scale_x = width / REFERENCE_RESOLUTION[0]
    scale_y = height / REFERENCE_RESOLUTION[1]
    points = np.asarray(
        [[round(x * scale_x), round(y * scale_y)] for x, y in vision.GATE_POLYGON],
        dtype=np.int32,
    )
    cv2.fillPoly(annotated, [points], (34, 94, 76))
    cv2.addWeighted(annotated, 0.18, image, 0.82, 0, annotated)
    cv2.polylines(annotated, [points], True, (165, 235, 188), 3, cv2.LINE_AA)
    if zone:
        outline = np.asarray([[round(x * scale_x), round(y * scale_y)] for x, y in zone], dtype=np.int32)
        cv2.polylines(annotated, [outline], True, (255, 0, 255), 2, cv2.LINE_AA)
    return annotated
