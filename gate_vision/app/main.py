from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from app.camera import Camera
from app.config import Settings
from app.cover_state import (
    Availability,
    ObservedTravel,
    Obstruction,
    get_effective_cover_state,
    get_fault,
    get_vision_state,
)
from app.gate_controller import MISMATCH_SECONDS, GateController, OperationInProgressError
from app.homeassistant import HomeAssistantClient
from app.journal import GateJournal
from app.models import (
    GatePosition,
    GateTarget,
    Observation,
    Operation,
    OperationResult,
    VisionState,
)
from app.mqtt_cover import MqttCover
from app.protect import ProtectDetections
from app.vision import IMAGE_EXTENSIONS, ReferenceClassifier, RollingVision, set_gate_polygon
from app.zone import LIGHTING_SHARE, ObstructionZone, ZoneReading, parse_zone


LOGGER = logging.getLogger(__name__)
# A still partial reading must hold this long before it is reported as a fault.
PARTIAL_FAULT_SECONDS = 10.0
# Learned empty pictures of the obstruction zone survive restarts here.
ZONE_STORE = Path("/data/obstruction_zone.npz")


class Runtime:
    def __init__(
        self,
        settings: Settings,
        camera: Camera,
        classifier: ReferenceClassifier,
        vision: RollingVision,
        journal: GateJournal | None = None,
    ) -> None:
        self.settings = settings
        self.camera = camera
        self.classifier = classifier
        self.vision = vision
        self.controller: GateController | None = None
        self.mqtt: MqttCover | None = None
        self.latest_observation = Observation(GatePosition.UNKNOWN, 0.0)
        self.confirmed_state = GatePosition.UNKNOWN
        self.confirmation_current = False
        self._last_cover_endpoint = GatePosition.UNKNOWN
        self._endpoint_operation: Operation | None = None
        self.observed_travel = ObservedTravel(
            settle_seconds=MISMATCH_SECONDS,
            timeout_seconds=settings.gate_travel_timeout_seconds,
        )
        self._partial_since: datetime | None = None
        self.obstruction = Obstruction(threshold=settings.obstruction_threshold)
        self.zone = ObstructionZone(
            parse_zone(settings.obstruction_zone),
            store=ZONE_STORE if ZONE_STORE.parent.is_dir() else None,
        )
        # The zone measured on the latest frame; None while the gate is not open.
        self.zone_reading: ZoneReading | None = None
        self._zone_was_clear = False
        self.detections = ProtectDetections(
            settings.camera_entity,
            {
                "person": settings.person_entity,
                "vehicle": settings.vehicle_entity,
                "animal": settings.animal_entity,
            },
            gate_open=lambda: self.effective_cover_state() == "open",
        )
        # The Home Assistant client the web UI fetches Protect media through.
        self.protect_client: Any = None
        # The finished operation whose result fault has been spent: the camera
        # has since confirmed the gate at an endpoint.
        self._spent_operation: Operation | None = None
        self.availability = Availability(settings.camera_unavailable_after_seconds)
        self.latest_frame: np.ndarray | None = None
        self.latest_region: np.ndarray | None = None
        self.active_poll_interval = settings.snapshot_interval_seconds
        self.measured_poll_hz = 0.0
        self._completed_frame_times: deque[float] = deque(maxlen=9)
        self._request_tasks: set[asyncio.Task[Any]] = set()
        self.journal = journal or GateJournal(
            slow_hz=1.0 / settings.snapshot_interval_seconds,
            travel_timeout_seconds=settings.gate_travel_timeout_seconds,
            relay_script=settings.gate_script,
        )

    def attach(self, controller: GateController, mqtt: MqttCover) -> None:
        self.controller = controller
        self.mqtt = mqtt

    def start_request(self, target: GateTarget, *, source: str, detail: str | None = None) -> None:
        assert self.controller is not None
        self._track(self.controller.request_state(target, source=source, detail=detail))

    def seed_zone(self, reference_root: Path) -> None:
        """Start the obstruction zone from the open references, plus what it learned."""
        frames = [
            frame
            for path in sorted((reference_root / "open").glob("*"))
            if path.suffix.lower() in IMAGE_EXTENSIONS
            and (frame := cv2.imread(str(path))) is not None
        ]
        self.zone.seed(frames)
        LOGGER.info(
            "Obstruction zone: %d blocks, %d reference and %d learned empty pictures",
            self.zone.block_count,
            len(frames),
            self.zone.learned_count(),
        )

    def learn_zone_now(self) -> str | None:
        """Take the zone as it looks now as empty. Returns why not, if refused."""
        if self.zone_reading is None:
            return "The zone is only watched while the gate is open and still"
        if self.latest_observation.is_moving:
            return "Something is moving; try again when it is still"
        self.zone.add(None, self.latest_observation.timestamp)
        LOGGER.info("Obstruction zone: current look learned as empty from the web UI")
        return None

    def start_manual_pulse(self, *, source: str, detail: str | None = None) -> None:
        assert self.controller is not None
        self._track(self.controller.manual_pulse(source=source, detail=detail))

    def _track(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._request_tasks.add(task)
        task.add_done_callback(self._request_done)

    def _request_done(self, task: asyncio.Task[Any]) -> None:
        self._request_tasks.discard(task)
        try:
            task.result()
        except OperationInProgressError:
            pass  # The controller logs the refusal.
        except Exception:
            LOGGER.exception("Gate command task failed")

    async def publish_status(self) -> None:
        if self.mqtt is not None:
            await self.mqtt.publish()

    def effective_cover_state(self) -> str:
        """The one place the Home Assistant cover state is decided."""
        controller = self.controller
        if controller is not None:
            operation = controller.operation
            if operation is not self._endpoint_operation and operation.endpoint in (
                GatePosition.OPEN,
                GatePosition.CLOSED,
            ):
                # The controller saw where the gate ended up: the target, or
                # the other endpoint when the camera contradicted the command.
                # That is a completed endpoint even before rolling
                # confirmation catches up.
                self._endpoint_operation = operation
                self._last_cover_endpoint = operation.endpoint
                # The controller has said where the gate is, so the travel is over.
                self.observed_travel.reset()
        if self._at_confirmed_endpoint():
            self._last_cover_endpoint = self.confirmed_state
        integration_target = (
            controller.requested_target
            if controller is not None and controller.operation.source == "home_assistant"
            else None
        )
        if integration_target is not None:
            # The command reports this travel, and its result ends it.
            self.observed_travel.reset()
        return get_effective_cover_state(
            active_target=integration_target,
            confirmed=self.confirmed_state,
            confirmation_current=self.confirmation_current,
            last_endpoint=self._last_cover_endpoint,
            is_moving=self.latest_observation.is_moving,
            observed_target=self.observed_travel.target,
        ).value

    def _at_confirmed_endpoint(self) -> bool:
        return (
            self.confirmation_current
            and not self.latest_observation.is_moving
            and self.confirmed_state in (GatePosition.OPEN, GatePosition.CLOSED)
        )

    def track_travel(self) -> None:
        """Once per camera frame: follow travel no cover command explains."""
        controller = self.controller
        if controller is not None and controller.requested_target is not None and (
            controller.operation.source == "home_assistant"
        ):
            self.observed_travel.reset()
            return
        at_endpoint = self._at_confirmed_endpoint()
        if at_endpoint:
            self._last_cover_endpoint = self.confirmed_state
        self.observed_travel.update(
            self.latest_observation,
            last_endpoint=self._last_cover_endpoint,
            at_endpoint=at_endpoint,
        )

    def track_partial(self) -> None:
        """Once per camera frame: when the current still partial reading began."""
        observation = self.latest_observation
        if observation.position is GatePosition.PARTIALLY_OPEN and not observation.is_moving:
            if self._partial_since is None:
                self._partial_since = observation.timestamp
        else:
            self._partial_since = None

    def partial_settled(self) -> bool:
        if self._partial_since is None:
            return False
        held = (self.latest_observation.timestamp - self._partial_since).total_seconds()
        return held >= PARTIAL_FAULT_SECONDS
    def track_obstruction(self) -> None:
        """Once per camera frame, after `track_travel`."""
        controller = self.controller
        latest = self.latest_observation
        # Any sign the gate is closed ends an obstruction at once: the last
        # completed endpoint can still say OPEN for a while after the gate
        # has closed, and a closed leaf fills the corridor.
        closed_seen = GatePosition.CLOSED in (latest.position, latest.near, self.confirmed_state)
        cover_open = self._last_cover_endpoint is GatePosition.OPEN and not closed_seen
        travelling = (
            controller is not None and controller.active
        ) or self.observed_travel.target is not None
        reading = self.zone_reading if cover_open and not travelling else None
        present = self.detections.present()
        self.obstruction.update(
            latest,
            cover_open=cover_open,
            travelling=travelling,
            share=reading.share if reading is not None else None,
            protect=present,
            judge=latest.position is GatePosition.OPEN,
        )
        self._learn_zone(reading, present)

    def _learn_zone(self, reading: ZoneReading | None, present: tuple[str, ...]) -> None:
        """Keep the zone's empty pictures current, only while nothing is around."""
        latest = self.latest_observation
        if reading is None or not self.zone.ready or latest.position is not GatePosition.OPEN:
            self._zone_was_clear = False
            return
        quiet = not present and not self.obstruction.obstructed
        if quiet and self._zone_was_clear and reading.lighting >= LIGHTING_SHARE:
            # The whole picture changed at once while the zone was clear: the
            # light, not an object. Its new look is the empty zone.
            LOGGER.info(
                "Obstruction zone: light changed across %.0f%% of the picture; new empty look learned",
                reading.lighting * 100,
            )
            self.zone.add(None, latest.timestamp)
            self._zone_was_clear = True
            return
        if quiet and not latest.is_moving and reading.share < self.obstruction.threshold / 2:
            self.zone.learn(reading, latest.timestamp)
        self._zone_was_clear = quiet and reading.share < self.obstruction.threshold

    def update_availability(self) -> bool:
        """Availability is tracked apart from gate position and only here."""
        return self.availability.update(
            camera_online=self.camera.status.online,
            monitoring_ready=self.classifier.ready,
        )

    def status_payload(self) -> dict[str, Any]:
        controller = self.controller
        camera_time = self.camera.status.last_frame_at
        operation = controller.operation.payload() if controller is not None else {}
        active = controller.active if controller is not None else False
        last_result = controller.operation.result if controller is not None else None
        vision_state = get_vision_state(
            latest=self.latest_observation,
            confirmed=self.confirmed_state,
            confirmation_current=self.confirmation_current,
        )
        if (
            controller is not None
            and not active
            and vision_state in (VisionState.OPEN, VisionState.CLOSED)
        ):
            # Seen settled at an endpoint after the command ended: its result
            # no longer says anything about the gate, even if later frames are
            # unsure or something moves in front of the camera.
            self._spent_operation = controller.operation
        result_spent = controller is not None and controller.operation is self._spent_operation
        fault_reason = get_fault(
            available=self.availability.available,
            availability_reason=self.availability.reason,
            controller_active=active,
            vision_state=vision_state,
            last_result=(
                None
                if result_spent or last_result is OperationResult.IN_PROGRESS
                else last_result
            ),
            partial_settled=self.partial_settled(),
        )
        snapshot_observations: list[dict[str, object]] = []
        # The camera loop stores this compact copy for synchronous MQTT/web access.
        if hasattr(self, "recent_observations"):
            snapshot_observations = [item.payload() for item in self.recent_observations[-6:]]
        return {
            # The Home Assistant cover state. Only open/closed/opening/closing/unknown.
            "cover_state": self.effective_cover_state(),
            "available": self.availability.available,
            "availability_reason": self.availability.reason,
            # Diagnostics below. These are never Home Assistant cover states.
            "vision_state": vision_state.value,
            "confirmed_state": self.confirmed_state.value,
            "confirmation_current": self.confirmation_current,
            "raw_state": self.latest_observation.position.value,
            "confidence": round(self.latest_observation.confidence, 4),
            "travel": (
                round(self.latest_observation.travel, 4)
                if self.latest_observation.travel is not None
                else None
            ),
            "clearance": (
                round(self.latest_observation.clearance, 4)
                if self.latest_observation.clearance is not None
                else None
            ),
            "obstructed": self.obstruction.obstructed,
            # What set `obstructed`: "zone", or "person"/"vehicle"/"animal"
            # (UniFi Protect, with change in the zone), or null.
            "obstruction_cause": self.obstruction.cause,
            "corridor_clear_since": (
                self.obstruction.clear_since.isoformat()
                if self.obstruction.clear_since is not None
                else None
            ),
            # Largest patch of the obstruction zone matching no empty picture.
            "obstruction": (
                round(self.zone_reading.share, 4) if self.zone_reading is not None else None
            ),
            "zone_learned": self.zone.learned_count(),
            # Raw UniFi Protect detection entities of the camera; web UI only.
            "detections": self.detections.payload(),
            "fault": fault_reason is not None,
            "fault_reason": fault_reason,
            "open_score": round(self.latest_observation.open_score, 4),
            "closed_score": round(self.latest_observation.closed_score, 4),
            "partial_score": round(self.latest_observation.partial_score, 4),
            "is_moving": self.latest_observation.is_moving,
            "frame_change": round(self.latest_observation.frame_change, 4),
            "last_camera_frame_time": camera_time.isoformat() if camera_time else None,
            "camera_online": self.camera.status.online,
            "reference_count": self.classifier.count,
            "reference_files": list(self.classifier.reference_files),
            "target_state": operation.get("target") if active else None,
            "current_requested_target": operation.get("target") if active else None,
            "controller_status": operation.get("status", "Idle"),
            "controller_state": operation.get("controller_state", "IDLE"),
            "controller_active": active,
            "current_attempt": operation.get("attempt", 0),
            "last_result": operation.get("result"),
            "last_relay_pulse": operation.get("last_relay_pulse"),
            "poll_interval_seconds": self.active_poll_interval,
            "target_poll_hz": round(1.0 / self.active_poll_interval, 2),
            "measured_poll_hz": round(self.measured_poll_hz, 2),
            "recent_observations": snapshot_observations,
            "events": list(controller.events)[-20:] if controller is not None else [],
        }

    async def camera_loop(self) -> None:
        loop = asyncio.get_running_loop()
        last_sample_at: float | None = None
        fast_until = 0.0
        while True:
            cycle_started = loop.time()
            sample_interval = (
                cycle_started - last_sample_at
                if last_sample_at is not None
                else self.settings.snapshot_interval_seconds
            )
            processed: Observation | None = None
            try:
                frame = await self.camera.frame()
                timestamp = self.camera.status.last_frame_at or datetime.now(UTC)
                observation, region = await asyncio.to_thread(
                    self.classifier.observe,
                    frame,
                    sample_interval_seconds=sample_interval,
                    timestamp=timestamp,
                )
                if self._last_cover_endpoint is GatePosition.OPEN and self.zone.ready:
                    self.zone_reading = await asyncio.to_thread(self.zone.measure, frame)
                else:
                    self.zone_reading = None
                    self.zone.pause()
                snapshot = await self.vision.add(observation)
                self.latest_frame = frame
                self.latest_region = region
                self.latest_observation = observation
                self.confirmed_state = snapshot.confirmed
                self.confirmation_current = snapshot.confirmation_current
                self.recent_observations = snapshot.observations
                self.track_travel()
                self.track_partial()
                self.track_obstruction()
                frame_completed_at = loop.time()
                last_sample_at = cycle_started
                self._completed_frame_times.append(frame_completed_at)
                if len(self._completed_frame_times) >= 2:
                    elapsed = self._completed_frame_times[-1] - self._completed_frame_times[0]
                    if elapsed > 0:
                        self.measured_poll_hz = (len(self._completed_frame_times) - 1) / elapsed
                processed = observation
            except Exception as exc:
                self.journal.camera_error(exc)

            self.update_availability()
            now = loop.time()
            if self.latest_observation.is_moving:
                fast_until = now + self.settings.moving_poll_hold_seconds
            if now < fast_until:
                interval = self.settings.moving_interval_seconds
            else:
                interval = self.settings.snapshot_interval_seconds
            self.active_poll_interval = interval
            if processed is not None:
                self._journal_frame(processed, fast=now < fast_until)
            await self.publish_status()
            await asyncio.sleep(max(0.0, interval - (loop.time() - cycle_started)))

    def _journal_frame(self, observation: Observation, *, fast: bool) -> None:
        controller = self.controller
        try:
            self.journal.observe(
                observation,
                confirmed=self.confirmed_state,
                confirmation_current=self.confirmation_current,
                fast=fast,
                fast_hz=1.0 / self.settings.moving_interval_seconds,
                operation=controller.operation if controller is not None else Operation(),
                controller_active=controller.active if controller is not None else False,
            )
        except Exception:  # Logging must never stop the camera loop.
            LOGGER.exception("Gate journal failed")

    async def shutdown(self) -> None:
        for task in tuple(self._request_tasks):
            task.cancel()
        if self._request_tasks:
            await asyncio.gather(*self._request_tasks, return_exceptions=True)


def web_server_task(runtime: Runtime) -> asyncio.Task[Any]:
    import uvicorn

    from app.web import create_web_app

    server = uvicorn.Server(
        uvicorn.Config(
            create_web_app(runtime),
            host="0.0.0.0",
            port=8080,
            log_level="warning",
            access_log=False,
        )
    )
    return asyncio.create_task(server.serve(), name="gate-vision-web")


async def run() -> None:
    settings = Settings.from_options()
    set_gate_polygon(settings.polygon_points())
    home_assistant = HomeAssistantClient(settings.camera_entity, settings.gate_script)
    camera = Camera(home_assistant)
    classifier = ReferenceClassifier(
        Path("/app/references"),
        endpoint_travel_tolerance=settings.endpoint_travel_tolerance,
        endpoint_travel_veto=settings.endpoint_travel_veto,
        endpoint_travel_corroboration=settings.endpoint_travel_corroboration,
        open_clearance_minimum=settings.open_clearance_minimum,
    )
    vision = RollingVision(settings.confirmation_window, settings.confirmation_required)
    journal = GateJournal(
        slow_hz=1.0 / settings.snapshot_interval_seconds,
        travel_timeout_seconds=settings.gate_travel_timeout_seconds,
        relay_script=settings.gate_script,
        script_probe=home_assistant.script_last_triggered,
    )
    runtime = Runtime(settings, camera, classifier, vision, journal)
    runtime.seed_zone(Path("/app/references"))
    runtime.protect_client = home_assistant
    mqtt = MqttCover(runtime.status_payload)
    controller = GateController(
        home_assistant,
        vision,
        travel_timeout_seconds=settings.gate_travel_timeout_seconds,
        on_change=runtime.publish_status,
        obstructed=lambda: runtime.obstruction.obstructed,
    )
    runtime.attach(controller, mqtt)
    mqtt.set_controller(controller)
    LOGGER.info(
        "Vision Gate Controller started | camera %s | relay %s | %.0f Hz still, %.0f Hz moving | "
        "travel timeout %.0f s",
        settings.camera_entity,
        settings.gate_script,
        1.0 / settings.snapshot_interval_seconds,
        1.0 / settings.moving_interval_seconds,
        settings.gate_travel_timeout_seconds,
    )
    await home_assistant.check_connection()
    await mqtt.start()
    await mqtt.publish()
    camera_task = asyncio.create_task(runtime.camera_loop(), name="gate-camera-worker")
    web_task = web_server_task(runtime)
    detections_task = asyncio.create_task(
        runtime.detections.run(home_assistant), name="gate-protect-detections"
    )
    tasks = [camera_task, web_task, detections_task]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.shutdown()
        await mqtt.stop()
        await home_assistant.close()


def configure_logging() -> None:
    """Local wall-clock time, level, message: the log is read by a person."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # httpx logs every camera request at INFO, which is several lines a second.
    for noisy in ("httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> None:
    # OpenCV defaults to one thread per core and thrashes on a four-core box for
    # frames this small. Two threads measurably lowers CPU at the same frame rate.
    cv2.setNumThreads(2)
    configure_logging()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception:
        LOGGER.exception("Vision Gate Controller stopped due to a fatal error")
        raise


if __name__ == "__main__":
    main()
