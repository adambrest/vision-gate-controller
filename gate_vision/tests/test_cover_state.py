"""Exact Home Assistant cover-state behaviour for `cover.main_gate`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from app.cover_state import (
    Availability,
    Obstruction,
    ObservedTravel,
    get_effective_cover_state,
    get_fault,
    get_vision_state,
)
from app.gate_controller import GateController
from app.main import Runtime
from app.models import (
    CoverState,
    GatePosition,
    GateTarget,
    Observation,
    OperationResult,
    VisionState,
)
from app.vision import RollingVision
from app.zone import ZoneReading


HA_COVER_STATES = {"open", "closed", "opening", "closing", "unknown"}


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class SlowRelay:
    """Relay whose pulse never resolves, so the operation stays active."""

    def __init__(self) -> None:
        self.released = asyncio.Event()

    async def pulse_gate(self):
        await self.released.wait()
        raise AssertionError("test never releases the pulse")


class Harness:
    """Rolling vision plus a controller, exposing only the effective state."""

    def __init__(self) -> None:
        self.vision = RollingVision(window=4, required=3)
        self.relay = SlowRelay()
        self.controller = GateController(
            self.relay,
            self.vision,
            travel_timeout_seconds=5,
        )
        self.last_endpoint = GatePosition.UNKNOWN
        self.confirmed = GatePosition.UNKNOWN
        self.confirmation_current = False
        self.latest = Observation(GatePosition.UNKNOWN, 0.0)
        self.base = datetime.now(UTC)
        self._frames = 0

    async def see(
        self,
        position: GatePosition,
        count: int = 1,
        *,
        confidence: float = 0.96,
        moving: bool = False,
    ) -> None:
        for _ in range(count):
            self._frames += 1
            observation = Observation(
                position,
                confidence,
                is_moving=moving,
                timestamp=self.base + timedelta(seconds=self._frames),
            )
            snapshot = await self.vision.add(observation)
            self.latest = observation
            self.confirmed = snapshot.confirmed
            self.confirmation_current = snapshot.confirmation_current
            if snapshot.confirmation_current and not observation.is_moving:
                self.last_endpoint = snapshot.confirmed

    def state(self) -> str:
        return get_effective_cover_state(
            active_target=self.controller.requested_target,
            confirmed=self.confirmed,
            confirmation_current=self.confirmation_current,
            last_endpoint=self.last_endpoint,
            is_moving=self.latest.is_moving,
        ).value

    def vision_state(self) -> VisionState:
        return get_vision_state(
            latest=self.latest,
            confirmed=self.confirmed,
            confirmation_current=self.confirmation_current,
        )

    async def request(self, target: GateTarget) -> asyncio.Task:
        """Start a request and return once its pulse is going out."""
        task = asyncio.create_task(self.controller.request_state(target, source="home_assistant"))
        while self.controller.requested_target is None:
            await asyncio.sleep(0)
        return task

    async def abandon(self, task: asyncio.Task) -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_only_home_assistant_cover_states_can_be_produced() -> None:
    assert {state.value for state in CoverState} == HA_COVER_STATES
    for state in ("partial", "moving", "fault", "stopped", "error"):
        assert state not in HA_COVER_STATES


@pytest.mark.asyncio
async def test_confirmed_closed_and_idle_reports_closed() -> None:
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    assert harness.controller.active is False
    assert harness.state() == "closed"


@pytest.mark.asyncio
async def test_accepted_open_request_reports_opening_before_any_frame() -> None:
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    task = await harness.request(GateTarget.OPEN)
    # No camera frame has arrived since the request was accepted.
    assert harness.latest.position is GatePosition.CLOSED
    assert harness.state() == "opening"
    await harness.abandon(task)


@pytest.mark.asyncio
async def test_rolling_confirmation_of_open_reports_open() -> None:
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    task = await harness.request(GateTarget.OPEN)
    await harness.see(GatePosition.PARTIALLY_OPEN, 2, moving=True)
    assert harness.state() == "opening"
    await harness.abandon(task)
    await harness.see(GatePosition.OPEN, 3)
    assert harness.state() == "open"


@pytest.mark.asyncio
async def test_accepted_close_request_reports_closing_before_any_frame() -> None:
    harness = Harness()
    await harness.see(GatePosition.OPEN, 3)
    task = await harness.request(GateTarget.CLOSED)
    assert harness.latest.position is GatePosition.OPEN
    assert harness.state() == "closing"
    await harness.abandon(task)


@pytest.mark.asyncio
async def test_rolling_confirmation_of_closed_reports_closed() -> None:
    harness = Harness()
    await harness.see(GatePosition.OPEN, 3)
    task = await harness.request(GateTarget.CLOSED)
    assert harness.state() == "closing"
    await harness.abandon(task)
    await harness.see(GatePosition.CLOSED, 3)
    assert harness.state() == "closed"


@pytest.mark.asyncio
async def test_idle_without_confident_confirmation_reports_unknown() -> None:
    harness = Harness()
    await harness.see(GatePosition.UNKNOWN, 4)
    assert harness.controller.active is False
    assert harness.state() == "unknown"


@pytest.mark.asyncio
async def test_last_completed_endpoint_is_held_until_another_is_confirmed() -> None:
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    assert harness.state() == "closed"
    # Hysteresis holds the confirmation through a brief wobble ...
    await harness.see(GatePosition.UNKNOWN, 2)
    assert harness.state() == "closed"
    # The external cover holds the last endpoint even after vision loses it.
    await harness.see(GatePosition.UNKNOWN, 2)
    assert harness.confirmed is GatePosition.CLOSED
    assert harness.state() == "closed"


@pytest.mark.asyncio
async def test_partial_reports_unknown_and_exposes_partial_diagnostics() -> None:
    harness = Harness()
    await harness.see(GatePosition.PARTIALLY_OPEN, 4, confidence=0.85)
    assert harness.state() == "unknown"
    assert harness.vision_state() is VisionState.PARTIAL
    assert (
        get_fault(
            available=True,
            availability_reason=None,
            controller_active=False,
            vision_state=harness.vision_state(),
            last_result=None,
        )
        == "gate_stopped_mid_travel"
    )


@pytest.mark.asyncio
async def test_moving_gate_is_a_diagnostic_not_a_cover_state() -> None:
    harness = Harness()
    await harness.see(GatePosition.OPEN, 3)
    await harness.see(GatePosition.PARTIALLY_OPEN, 2, moving=True)
    assert harness.vision_state() is VisionState.MOVING
    assert harness.state() in HA_COVER_STATES
    assert harness.state() == "open"


def test_sustained_camera_failure_makes_the_entity_unavailable() -> None:
    clock = Clock()
    availability = Availability(15.0, clock)
    assert availability.update(camera_online=True, monitoring_ready=True) is True

    # A single failed frame must not withdraw the entity.
    assert availability.update(camera_online=False, monitoring_ready=True) is True
    clock.now = 14.9
    assert availability.update(camera_online=False, monitoring_ready=True) is True
    clock.now = 15.0
    assert availability.update(camera_online=False, monitoring_ready=True) is False
    assert availability.reason == "camera_offline"


def test_camera_recovery_restores_availability() -> None:
    clock = Clock()
    availability = Availability(15.0, clock)
    availability.update(camera_online=False, monitoring_ready=True)
    clock.now = 20.0
    assert availability.update(camera_online=False, monitoring_ready=True) is False

    clock.now = 21.0
    assert availability.update(camera_online=True, monitoring_ready=True) is True
    assert availability.reason is None
    # The grace period restarts, so a later dropout is debounced again.
    assert availability.update(camera_online=False, monitoring_ready=True) is True


def test_lost_gate_state_monitoring_is_immediately_unavailable() -> None:
    availability = Availability(15.0, Clock())
    assert availability.update(camera_online=True, monitoring_ready=False) is False
    assert availability.reason == "gate_state_monitoring_unavailable"


def test_unavailable_entity_reports_its_reason_as_the_fault() -> None:
    assert (
        get_fault(
            available=False,
            availability_reason="camera_offline",
            controller_active=False,
            vision_state=VisionState.UNKNOWN,
            last_result=None,
        )
        == "camera_offline"
    )


def test_confident_endpoint_clears_a_spent_operation_fault() -> None:
    assert (
        get_fault(
            available=True,
            availability_reason=None,
            controller_active=False,
            vision_state=VisionState.UNKNOWN,
            last_result=OperationResult.FAILED_AFTER_3_ATTEMPTS,
        )
        == "target_not_reached_after_three_attempts"
    )
    assert (
        get_fault(
            available=True,
            availability_reason=None,
            controller_active=False,
            vision_state=VisionState.OPEN,
            last_result=OperationResult.FAILED_AFTER_3_ATTEMPTS,
        )
        is None
    )


class FakeCameraStatus:
    def __init__(self) -> None:
        self.online = True
        self.last_frame_at = None
        self.last_error = None


class FakeCamera:
    def __init__(self) -> None:
        self.status = FakeCameraStatus()


class FakeClassifier:
    ready = True
    count = 4
    reference_files = ()


def build_runtime(harness: Harness, clock: Clock) -> Runtime:
    from app.config import Settings
    from app.mqtt_cover import MqttCover

    runtime = Runtime(Settings(), FakeCamera(), FakeClassifier(), harness.vision)
    runtime.availability = Availability(15.0, clock)
    runtime.attach(harness.controller, MqttCover(lambda: {}))
    return runtime


def sync(runtime: Runtime, harness: Harness) -> dict:
    runtime.latest_observation = harness.latest
    # Tests give the obstruction zone's share on the observation.
    share = harness.latest.obstruction
    runtime.zone_reading = (
        None if share is None else ZoneReading(share, 0.0, 0, np.zeros(0, dtype=bool))
    )
    runtime.confirmed_state = harness.confirmed
    runtime.confirmation_current = harness.confirmation_current
    runtime.update_availability()
    runtime.track_travel()
    runtime.track_partial()
    runtime.track_obstruction()
    return runtime.status_payload()


@pytest.mark.asyncio
async def test_status_payload_only_ever_carries_valid_cover_states() -> None:
    harness = Harness()
    runtime = build_runtime(harness, Clock())

    await harness.see(GatePosition.CLOSED, 3)
    assert sync(runtime, harness)["cover_state"] == "closed"

    task = await harness.request(GateTarget.OPEN)
    payload = sync(runtime, harness)
    assert payload["cover_state"] == "opening"
    assert payload["target_state"] == "OPEN"

    await harness.see(GatePosition.PARTIALLY_OPEN, 2, moving=True)
    payload = sync(runtime, harness)
    assert payload["cover_state"] == "opening"
    assert payload["vision_state"] == "MOVING"

    await harness.abandon(task)
    await harness.see(GatePosition.OPEN, 3)
    payload = sync(runtime, harness)
    assert payload["cover_state"] == "open"
    assert payload["fault"] is False
    assert payload["available"] is True


@pytest.mark.asyncio
async def test_sustained_camera_failure_then_recovery_through_the_status_payload() -> None:
    harness = Harness()
    clock = Clock()
    runtime = build_runtime(harness, clock)
    await harness.see(GatePosition.CLOSED, 3)
    assert sync(runtime, harness)["available"] is True

    runtime.camera.status.online = False
    assert sync(runtime, harness)["available"] is True
    clock.now = 15.0
    payload = sync(runtime, harness)
    assert payload["available"] is False
    assert payload["availability_reason"] == "camera_offline"
    assert payload["fault_reason"] == "camera_offline"

    runtime.camera.status.online = True
    clock.now = 16.0
    await harness.see(GatePosition.CLOSED, 3)
    payload = sync(runtime, harness)
    assert payload["available"] is True
    assert payload["cover_state"] == "closed"
    assert payload["fault"] is False


@pytest.mark.asyncio
async def test_confirmation_survives_a_single_low_confidence_frame() -> None:
    """Using one threshold for both acquiring and holding makes the state flap."""
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    assert harness.state() == "closed"
    await harness.see(GatePosition.CLOSED, 1, confidence=0.72)
    assert harness.state() == "closed"


@pytest.mark.asyncio
async def test_motion_drops_the_confirmation_immediately() -> None:
    """A moving gate is changing position, which is not a confidence wobble."""
    harness = Harness()
    await harness.see(GatePosition.CLOSED, 3)
    assert harness.state() == "closed"
    await harness.see(GatePosition.CLOSED, 1, moving=True)
    assert harness.confirmation_current is False
    assert harness.state() == "closed"


def test_a_manual_pulse_is_not_a_fault() -> None:
    """The override is a deliberate action, not something that went wrong."""
    assert (
        get_fault(
            available=True,
            availability_reason=None,
            controller_active=False,
            vision_state=VisionState.UNKNOWN,
            last_result=OperationResult.MANUAL_PULSE_SENT,
        )
        is None
    )


async def feed(runtime: Runtime, harness: Harness, position, count=1, *, moving=False) -> str:
    """Frames one at a time, as the camera loop delivers them."""
    state = ""
    for _ in range(count):
        await harness.see(position, moving=moving)
        state = sync(runtime, harness)["cover_state"]
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,opposite,travelling", [
    (GatePosition.CLOSED, GatePosition.OPEN, "opening"),
    (GatePosition.OPEN, GatePosition.CLOSED, "closing"),
])
async def test_manual_travel_reports_motion_then_the_endpoint(endpoint, opposite, travelling):
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    assert await feed(runtime, harness, endpoint, 3) == endpoint.value.lower()
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 4, moving=True) == travelling
    # A still frame or two between moving ones does not end the travel.
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 2) == travelling
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 2, moving=True) == travelling
    assert await feed(runtime, harness, opposite, 2) == travelling
    assert await feed(runtime, harness, opposite, 1) == opposite.value.lower()


@pytest.mark.asyncio
async def test_manual_travel_that_stops_part_way_falls_back_after_five_seconds():
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await feed(runtime, harness, GatePosition.CLOSED, 3)
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 3, moving=True) == "opening"
    # Harness frames are one second apart: still since the first of these.
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 5) == "opening"
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 1) == "closed"
    # A partial reading is a fault only once it has held, still, for 10 seconds.
    assert sync(runtime, harness)["fault_reason"] is None
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 6) == "closed"
    payload = sync(runtime, harness)
    assert payload["fault_reason"] == "gate_stopped_mid_travel"
    # Standing still part way does not start it again.
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 10) == "closed"


@pytest.mark.asyncio
async def test_motion_in_front_of_a_resting_gate_is_not_travel():
    """A vehicle passing an open gate: frames move but still read OPEN."""
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await feed(runtime, harness, GatePosition.OPEN, 3)
    assert await feed(runtime, harness, GatePosition.OPEN, 6, moving=True) == "open"
    assert await feed(runtime, harness, GatePosition.OPEN, 3) == "open"


@pytest.mark.asyncio
async def test_motion_that_never_settles_stops_reporting_travel_at_the_timeout():
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await feed(runtime, harness, GatePosition.CLOSED, 3)
    # Travel starts on the second moving frame, so it times out on the 36th.
    assert await feed(runtime, harness, GatePosition.UNKNOWN, 36, moving=True) == "opening"
    assert await feed(runtime, harness, GatePosition.UNKNOWN, 1, moving=True) == "closed"
    assert await feed(runtime, harness, GatePosition.UNKNOWN, 20, moving=True) == "closed"


@pytest.mark.asyncio
async def test_travel_before_any_endpoint_is_known_reports_unknown():
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 4, moving=True) == "unknown"


@pytest.mark.asyncio
async def test_web_command_reports_the_travel_the_camera_sees():
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await feed(runtime, harness, GatePosition.CLOSED, 3)
    task = asyncio.create_task(harness.controller.request_state(GateTarget.OPEN, source="web_ui"))
    while not harness.controller.active:
        await asyncio.sleep(0)
    # Accepting a web command reports nothing; the gate moving does.
    assert sync(runtime, harness)["cover_state"] == "closed"
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 4, moving=True) == "opening"
    await harness.abandon(task)


@pytest.mark.asyncio
async def test_a_finished_cover_command_ends_the_travel_it_reported():
    """After OTHER_ENDPOINT the cover shows the camera's endpoint, not travel."""
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await feed(runtime, harness, GatePosition.CLOSED, 3)
    task = await harness.request(GateTarget.OPEN)
    assert await feed(runtime, harness, GatePosition.PARTIALLY_OPEN, 3, moving=True) == "opening"
    assert runtime.observed_travel.target is None
    await harness.abandon(task)


class InstantRelay:
    async def pulse_gate(self):
        from app.homeassistant import PulseResult

        return PulseResult(True, datetime.now(UTC))


@pytest.mark.asyncio
async def test_command_reports_closed_once_the_gate_settles_before_full_confirmation() -> None:
    """Two still frames at the hold bar end closing; the cover must not fall back."""
    harness = Harness()
    harness.controller.relay = InstantRelay()
    runtime = build_runtime(harness, Clock())
    await harness.see(GatePosition.OPEN, 3)
    assert sync(runtime, harness)["cover_state"] == "open"

    task = await harness.request(GateTarget.CLOSED)
    assert sync(runtime, harness)["cover_state"] == "closing"
    await harness.see(GatePosition.PARTIALLY_OPEN, 4, moving=True)
    # Stopped and read as CLOSED, but below the 0.80 bar that acquires a confirmation.
    await harness.see(GatePosition.CLOSED, 2, confidence=0.74)
    assert await task == OperationResult.SUCCESS
    assert harness.confirmation_current is False
    assert sync(runtime, harness)["cover_state"] == "closed"


@pytest.mark.asyncio
async def test_press_that_sends_no_pulse_never_reports_opening() -> None:
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    await harness.see(GatePosition.OPEN, 3)
    seen: list[str] = []
    harness.controller.on_change = lambda: seen.append(sync(runtime, harness)["cover_state"])

    result = await harness.controller.request_state(GateTarget.OPEN, source="home_assistant")

    assert result is OperationResult.ALREADY_AT_TARGET
    assert set(seen) == {"open"}


@pytest.mark.asyncio
async def test_cover_reports_the_camera_endpoint_when_a_command_is_contradicted() -> None:
    """Opening, but the camera shows the gate closed: stop saying opening."""
    harness = Harness()
    harness.controller.relay = InstantRelay()
    harness.controller.mismatch_seconds = 0.05
    runtime = build_runtime(harness, Clock())
    await harness.see(GatePosition.PARTIALLY_OPEN, 3)
    await harness.see(GatePosition.OPEN, 3)
    assert sync(runtime, harness)["cover_state"] == "open"
    await harness.see(GatePosition.PARTIALLY_OPEN, 3)

    task = await harness.request(GateTarget.OPEN)
    assert sync(runtime, harness)["cover_state"] == "opening"
    await harness.see(GatePosition.PARTIALLY_OPEN, 2, moving=True)
    # It ran the other way and stopped closed, below the 0.80 confirmation bar.
    await harness.see(GatePosition.CLOSED, 1, confidence=0.74)
    await asyncio.sleep(0.1)
    await harness.see(GatePosition.CLOSED, 1, confidence=0.74)
    assert await task == OperationResult.OTHER_ENDPOINT
    assert sync(runtime, harness)["cover_state"] == "closed"


def update(obstruction: Obstruction, observation: Observation, **kwargs) -> bool:
    """`Obstruction.update` with the zone share the test put on the observation."""
    kwargs.setdefault("share", observation.obstruction)
    return obstruction.update(observation, **kwargs)


def corridor(share: float | None, seconds: float, *, moving: bool = False) -> Observation:
    return Observation(
        GatePosition.OPEN,
        0.9,
        is_moving=moving,
        timestamp=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds),
        obstruction=share,
    )


def test_a_car_in_the_corridor_is_an_obstruction_after_three_seconds() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    assert not update(obstruction, corridor(0.0, 0), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.5, 1), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.5, 3), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.5, 4), cover_open=True, travelling=False)
    # It clears the same way once the corridor is empty again.
    assert update(obstruction, corridor(0.0, 5), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.0, 7), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.0, 8), cover_open=True, travelling=False)


def test_one_odd_frame_does_not_change_the_obstruction() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    update(obstruction, corridor(0.5, 0), cover_open=True, travelling=False)
    update(obstruction, corridor(0.0, 1), cover_open=True, travelling=False)
    update(obstruction, corridor(0.5, 2), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.5, 4), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.5, 5), cover_open=True, travelling=False)


def test_only_an_open_cover_is_judged() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    update(obstruction, corridor(0.9, 0), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.9, 3), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.9, 4), cover_open=False, travelling=False)
    for second in range(5, 12):
        assert not update(obstruction, corridor(0.9, second), cover_open=False, travelling=False)


def test_the_travelling_leaf_is_not_an_obstruction() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    for second in range(0, 20):
        assert not update(obstruction, 
            corridor(0.9, second, moving=True), cover_open=True, travelling=True
        )
    # Travel over and the corridor still covered: the leaf stopped part-way.
    assert not update(obstruction, corridor(0.9, 20), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.9, 23), cover_open=True, travelling=False)


def test_a_zero_threshold_disables_the_obstruction_check() -> None:
    obstruction = Obstruction(threshold=0.0)
    for second in range(0, 10):
        assert not update(obstruction, corridor(1.0, second), cover_open=True, travelling=False)


@pytest.mark.asyncio
async def test_status_payload_and_cover_attributes_carry_obstructed() -> None:
    from app.mqtt_cover import MqttCover

    harness = Harness()
    runtime = build_runtime(harness, Clock())
    for second in range(0, 5):
        harness.latest = corridor(0.6, second)
        harness.confirmed = GatePosition.OPEN
        harness.confirmation_current = True
        status = sync(runtime, harness)
    assert status["obstructed"] is True
    assert status["obstruction"] == 0.6
    assert status["corridor_clear_since"] is None
    attributes = MqttCover.attributes(status)
    assert attributes["obstructed"] is True
    # HomeKit shows the obstruction as the gate's error, with no fault.
    assert status["fault"] is False
    assert attributes["obstruction-detected"] is True


@pytest.mark.asyncio
async def test_a_closed_reading_clears_obstructed_while_the_last_endpoint_still_says_open() -> None:
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    for second in range(0, 5):
        harness.latest = corridor(0.6, second)
        harness.confirmed = GatePosition.OPEN
        harness.confirmation_current = True
        status = sync(runtime, harness)
    assert status["obstructed"] is True
    # The gate closes; confirmation has not caught up, so the last completed
    # endpoint is still OPEN, and the closed leaf fills the corridor.
    harness.confirmation_current = False
    for second, position in ((5, GatePosition.PARTIALLY_OPEN), (6, GatePosition.CLOSED)):
        harness.latest = Observation(
            position,
            0.9,
            timestamp=corridor(0.0, second).timestamp,
            obstruction=0.92,
            near=GatePosition.CLOSED if position is GatePosition.PARTIALLY_OPEN else None,
        )
        status = sync(runtime, harness)
        assert status["obstructed"] is False, position


@pytest.mark.asyncio
async def test_a_non_open_reading_never_makes_the_corridor_obstructed() -> None:
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    for second in range(0, 3):
        harness.latest = corridor(0.0, second)
        harness.confirmed = GatePosition.OPEN
        harness.confirmation_current = True
        sync(runtime, harness)
    # Part-open readings with a covered corridor are not judged at all.
    for second in range(3, 20):
        harness.latest = Observation(
            GatePosition.PARTIALLY_OPEN,
            0.8,
            timestamp=corridor(0.0, second).timestamp,
            obstruction=0.9,
        )
        assert sync(runtime, harness)["obstructed"] is False


def test_travel_clears_an_obstruction_at_once() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    for second in range(0, 5):
        update(obstruction, corridor(0.6, second), cover_open=True, travelling=False)
    assert obstruction.obstructed
    assert not update(obstruction, corridor(0.9, 5, moving=True), cover_open=True, travelling=True)


def test_clear_since_marks_when_the_open_corridor_became_clear_and_still() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    start = corridor(0.0, 0).timestamp
    update(obstruction, corridor(0.0, 0), cover_open=True, travelling=False)
    update(obstruction, corridor(0.0, 60), cover_open=True, travelling=False)
    assert obstruction.clear_since == start
    # A car driving straight through never obstructs, but it is activity.
    update(obstruction, corridor(0.5, 61, moving=True), cover_open=True, travelling=False)
    assert obstruction.clear_since is None
    update(obstruction, corridor(0.0, 62), cover_open=True, travelling=False)
    assert obstruction.clear_since == start + timedelta(seconds=62)
    # A parked car: unset once it counts as an obstruction, and only reset
    # once the corridor has been judged clear again.
    for second in range(63, 67):
        update(obstruction, corridor(0.6, second), cover_open=True, travelling=False)
    assert obstruction.obstructed and obstruction.clear_since is None
    for second in range(67, 71):
        update(obstruction, corridor(0.0, second), cover_open=True, travelling=False)
    assert not obstruction.obstructed
    assert obstruction.clear_since == start + timedelta(seconds=70)


def test_clear_since_is_unset_unless_the_cover_is_open_and_still() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    update(obstruction, corridor(0.0, 0), cover_open=False, travelling=False)
    assert obstruction.clear_since is None
    update(obstruction, corridor(0.0, 1), cover_open=True, travelling=True)
    assert obstruction.clear_since is None
    update(obstruction, corridor(0.0, 2), cover_open=True, travelling=False)
    assert obstruction.clear_since is not None
    update(obstruction, corridor(0.0, 3), cover_open=False, travelling=False)
    assert obstruction.clear_since is None


def test_a_press_refused_while_moving_is_not_a_fault() -> None:
    assert get_fault(
        available=True,
        availability_reason=None,
        controller_active=False,
        vision_state=VisionState.UNKNOWN,
        last_result=OperationResult.GATE_MOVING,
    ) is None


@pytest.mark.asyncio
async def test_a_failed_command_is_spent_once_an_endpoint_is_seen() -> None:
    """Later unsure or moving frames must not bring an old failure back."""
    harness = Harness()
    runtime = build_runtime(harness, Clock())
    harness.controller.operation.result = OperationResult.ABORTED_UNCERTAIN
    await harness.see(GatePosition.UNKNOWN, 2)
    assert sync(runtime, harness)["fault_reason"] == "camera_evidence_uncertain"
    await harness.see(GatePosition.CLOSED, 3)
    assert sync(runtime, harness)["fault"] is False
    await harness.see(GatePosition.UNKNOWN, 3)
    assert sync(runtime, harness)["fault"] is False
    await harness.see(GatePosition.CLOSED, 1, moving=True)
    assert sync(runtime, harness)["fault"] is False


def _travel_frame(seconds, position, *, moving):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    return Observation(position=position, confidence=1.0, is_moving=moving,
                       timestamp=base + timedelta(seconds=seconds))


def test_one_moving_frame_does_not_start_travel():
    travel = ObservedTravel()
    first = _travel_frame(0, GatePosition.PARTIALLY_OPEN, moving=True)
    assert travel.update(first, last_endpoint=GatePosition.OPEN, at_endpoint=False) is None
    still = _travel_frame(0.5, GatePosition.PARTIALLY_OPEN, moving=False)
    assert travel.update(still, last_endpoint=GatePosition.OPEN, at_endpoint=False) is None
    again = _travel_frame(1, GatePosition.PARTIALLY_OPEN, moving=True)
    assert travel.update(again, last_endpoint=GatePosition.OPEN, at_endpoint=False) is None


def test_a_start_endpoint_frame_just_after_travel_starts_does_not_flap():
    """09:08:44: closing, then open, then closing again inside 0.7 s."""
    travel = ObservedTravel()
    for t in (0, 0.3):
        frame = _travel_frame(t, GatePosition.PARTIALLY_OPEN, moving=True)
        target = travel.update(frame, last_endpoint=GatePosition.OPEN, at_endpoint=False)
    assert target is GateTarget.CLOSED
    back = _travel_frame(0.6, GatePosition.OPEN, moving=False)
    assert travel.update(back, last_endpoint=GatePosition.OPEN, at_endpoint=True) is GateTarget.CLOSED
    onward = _travel_frame(0.9, GatePosition.PARTIALLY_OPEN, moving=True)
    assert travel.update(onward, last_endpoint=GatePosition.OPEN, at_endpoint=False) is GateTarget.CLOSED


def test_holding_at_the_start_endpoint_ends_travel():
    travel = ObservedTravel()
    for t in (0, 0.3):
        frame = _travel_frame(t, GatePosition.PARTIALLY_OPEN, moving=True)
        travel.update(frame, last_endpoint=GatePosition.CLOSED, at_endpoint=False)
    for t in (1, 2):
        frame = _travel_frame(t, GatePosition.CLOSED, moving=False)
        assert travel.update(frame, last_endpoint=GatePosition.CLOSED, at_endpoint=True) is GateTarget.OPEN
    frame = _travel_frame(3, GatePosition.CLOSED, moving=False)
    assert travel.update(frame, last_endpoint=GatePosition.CLOSED, at_endpoint=True) is None


def test_arriving_at_the_other_endpoint_ends_travel_at_once():
    travel = ObservedTravel()
    for t in (0, 0.3):
        frame = _travel_frame(t, GatePosition.PARTIALLY_OPEN, moving=True)
        travel.update(frame, last_endpoint=GatePosition.CLOSED, at_endpoint=False)
    # Runtime records the new endpoint before calling update.
    arrived = _travel_frame(10, GatePosition.OPEN, moving=False)
    assert travel.update(arrived, last_endpoint=GatePosition.OPEN, at_endpoint=True) is None


def test_a_protect_detection_elsewhere_in_the_picture_does_not_obstruct() -> None:
    """Protect's sensors cover the whole camera: a person on the road is not in the zone."""
    obstruction = Obstruction(threshold=0.02, settle_seconds=3.0)
    for second in range(0, 10):
        assert not update(
            obstruction, corridor(0.0, second), cover_open=True, travelling=False, protect=("person",)
        )


def test_a_protect_detection_with_change_in_the_zone_obstructs_at_once() -> None:
    obstruction = Obstruction(threshold=0.02, settle_seconds=3.0)
    # Below the zone's own threshold, but Protect confirms an object.
    assert update(obstruction, corridor(0.012, 0), cover_open=True, travelling=False, protect=("person",))
    assert obstruction.cause == "person"
    # A car in the gateway can make the gate read part-open: still counted.
    assert update(
        obstruction, corridor(0.3, 1), cover_open=True, travelling=False, judge=False,
        protect=("person", "vehicle"),
    )
    assert obstruction.cause == "person, vehicle"
    # Detection over and the zone clear: clears after 3 seconds.
    assert update(obstruction, corridor(0.0, 2), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.0, 4), cover_open=True, travelling=False)
    assert not update(obstruction, corridor(0.0, 5), cover_open=True, travelling=False)
    assert obstruction.cause is None


def test_a_zone_change_without_protect_obstructs_after_settling() -> None:
    obstruction = Obstruction(threshold=0.02, settle_seconds=3.0)
    assert not update(obstruction, corridor(0.05, 0), cover_open=True, travelling=False)
    assert obstruction.clear_since is None  # unsettled change is activity
    assert not update(obstruction, corridor(0.05, 2), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.05, 3), cover_open=True, travelling=False)
    assert obstruction.cause == "zone"


def test_a_protect_detection_does_not_obstruct_a_closed_or_moving_gate() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    assert not update(obstruction, corridor(0.0, 0), cover_open=False, travelling=False, protect=("vehicle",))
    assert not update(obstruction, corridor(0.0, 1), cover_open=True, travelling=True, protect=("vehicle",))


def test_zone_cause_is_named() -> None:
    obstruction = Obstruction(threshold=0.20, settle_seconds=3.0)
    update(obstruction, corridor(0.5, 0), cover_open=True, travelling=False)
    assert update(obstruction, corridor(0.5, 4), cover_open=True, travelling=False)
    assert obstruction.cause == "zone"
