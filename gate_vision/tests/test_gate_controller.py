from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.gate_controller import GateController, OperationInProgressError
from app.homeassistant import PulseResult
from app.models import GatePosition, GateTarget, Observation, OperationResult
from app.vision import RollingVision


class FakeRelay:
    def __init__(self) -> None:
        self.pulses: list[PulseResult] = []
        self.base = datetime.now(UTC)

    async def pulse_gate(self) -> PulseResult:
        sent_at = self.base + timedelta(seconds=len(self.pulses) * 20)
        result = PulseResult(True, sent_at)
        self.pulses.append(result)
        return result


async def add(
    vision: RollingVision,
    position: GatePosition,
    count: int = 1,
    *,
    moving: bool = False,
    start: datetime | None = None,
    step: float = 1.0,
) -> None:
    start = start or datetime.now(UTC)
    for index in range(count):
        await vision.add(
            Observation(
                position,
                0.96,
                is_moving=moving,
                timestamp=start + timedelta(seconds=index * step),
            )
        )


async def wait_for_pulses(relay: FakeRelay, count: int) -> None:
    async def waiting() -> None:
        while len(relay.pulses) < count:
            await asyncio.sleep(0)
    await asyncio.wait_for(waiting(), timeout=1)


def controller(
    relay: FakeRelay, vision: RollingVision, timeout: float = 0.2, grace: float = 0.0
) -> GateController:
    return GateController(
        relay,
        vision,
        travel_timeout_seconds=timeout,
        pulse_grace_seconds=grace,
    )


@pytest.mark.asyncio
async def test_closed_to_open_succeeds_with_one_pulse() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.OPEN, 3, start=relay.pulses[0].sent_at, step=1)
    assert await task == OperationResult.SUCCESS
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_open_to_closed_succeeds_with_one_pulse() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    gate = controller(relay, vision)
    task = asyncio.create_task(gate.request_state(GateTarget.CLOSED))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.CLOSED, 3, start=relay.pulses[0].sent_at, step=1)
    assert await task == OperationResult.SUCCESS
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_close_is_refused_while_the_corridor_is_obstructed() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    blocked = True
    gate = GateController(
        relay, vision, travel_timeout_seconds=0.2, pulse_grace_seconds=0.0,
        obstructed=lambda: blocked,
    )
    assert await gate.request_state(GateTarget.CLOSED) == OperationResult.OBSTRUCTED
    assert relay.pulses == []
    assert not gate.active
    # Once the corridor is clear the same command goes through.
    blocked = False
    task = asyncio.create_task(gate.request_state(GateTarget.CLOSED))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.CLOSED, 3, start=relay.pulses[0].sent_at, step=1)
    assert await task == OperationResult.SUCCESS


@pytest.mark.asyncio
async def test_obstruction_never_blocks_an_open_command_or_the_manual_override() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = GateController(
        relay, vision, travel_timeout_seconds=0.2, pulse_grace_seconds=0.0,
        obstructed=lambda: True,
    )
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.OPEN, 3, start=relay.pulses[0].sent_at, step=1)
    assert await task == OperationResult.SUCCESS
    assert await gate.manual_pulse() == OperationResult.MANUAL_PULSE_SENT
    assert len(relay.pulses) == 2


@pytest.mark.asyncio
async def test_already_at_target_uses_no_pulse() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    assert await controller(relay, vision).request_state(GateTarget.OPEN) == OperationResult.ALREADY_AT_TARGET
    assert not relay.pulses


@pytest.mark.asyncio
async def test_unknown_state_accepts_the_command() -> None:
    """Unsure is not a reason to refuse: the person can see the gate."""
    vision, relay = RollingVision(), FakeRelay()
    assert await controller(relay, vision).request_state(GateTarget.OPEN) == OperationResult.ABORTED_UNCERTAIN
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_low_confidence_partial_accepts_the_command() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await vision.add(Observation(GatePosition.PARTIALLY_OPEN, 0.40))
    await controller(relay, vision).request_state(GateTarget.OPEN)
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_stale_confirmed_endpoint_with_unknown_latest_accepts_the_command() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    await add(vision, GatePosition.UNKNOWN)
    await controller(relay, vision).request_state(GateTarget.OPEN)
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_press_while_the_gate_moves_without_a_command_is_refused() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.PARTIALLY_OPEN, 2, moving=True)
    assert await controller(relay, vision).request_state(GateTarget.OPEN) == OperationResult.GATE_MOVING
    assert not relay.pulses


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [GatePosition.CLOSED, GatePosition.PARTIALLY_OPEN])
async def test_stalled_or_wrong_endpoint_never_retries(position) -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=0.03)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, position, 10, start=relay.pulses[0].sent_at, step=10)
    assert await task == OperationResult.ABORTED_UNCERTAIN
    assert len(relay.pulses) == 1
    assert not gate.active


@pytest.mark.asyncio
async def test_no_retry_while_moving() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=0.03)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, moving=True, start=relay.pulses[0].sent_at)
    assert await task == OperationResult.ABORTED_UNCERTAIN
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_unknown_after_pulse_never_retries() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=0.03)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.UNKNOWN, 3, start=relay.pulses[0].sent_at)
    assert await task == OperationResult.ABORTED_UNCERTAIN
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_press_while_the_gate_is_moving_is_refused() -> None:
    """Another pulse would stop or reverse a moving gate on a toggle relay."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=5)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, 1, moving=True)
    for target in (GateTarget.OPEN, GateTarget.CLOSED):
        with pytest.raises(OperationInProgressError):
            await gate.request_state(target)
    assert len(relay.pulses) == 1
    await add(vision, GatePosition.OPEN, 3, start=relay.pulses[0].sent_at, step=1)
    assert await first == OperationResult.SUCCESS


@pytest.mark.asyncio
async def test_press_just_after_a_pulse_is_refused_before_the_camera_sees_motion() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=5, grace=3.0)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    with pytest.raises(OperationInProgressError):
        await gate.request_state(GateTarget.OPEN)
    assert len(relay.pulses) == 1
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_press_on_a_stalled_command_takes_it_over_and_pulses() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=5)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    # Stopped part-way and standing still.
    await add(vision, GatePosition.PARTIALLY_OPEN, 1)
    second = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 2)
    assert await first == OperationResult.SUPERSEDED
    assert gate.requested_target is GateTarget.OPEN
    await add(vision, GatePosition.OPEN, 3)
    assert await second == OperationResult.SUCCESS
    assert len(relay.pulses) == 2


@pytest.mark.asyncio
async def test_web_ui_cannot_interrupt_a_home_assistant_operation() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    with pytest.raises(OperationInProgressError):
        await gate.request_state(GateTarget.CLOSED, source="web_ui")
    assert len(relay.pulses) == 1
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_rapid_presses_are_each_judged_on_their_own() -> None:
    """No burst rule: presses landing while the first is sent are refused."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=5, grace=3.0)
    tasks = [asyncio.create_task(gate.request_state(GateTarget.OPEN)) for _ in range(3)]
    await wait_for_pulses(relay, 1)
    results = await asyncio.gather(tasks[1], tasks[2], return_exceptions=True)
    assert all(isinstance(r, OperationInProgressError) for r in results)
    await add(vision, GatePosition.OPEN, 3, start=relay.pulses[0].sent_at, step=1)
    assert await tasks[0] == OperationResult.SUCCESS
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_a_gate_almost_at_the_target_is_already_there() -> None:
    vision, relay = RollingVision(near_closed_frames=3), FakeRelay()
    for second in range(3):
        await vision.add(Observation(
            GatePosition.PARTIALLY_OPEN, 0.9, near=GatePosition.CLOSED,
            timestamp=datetime.now(UTC) + timedelta(seconds=second),
        ))
    gate = controller(relay, vision)
    assert await gate.request_state(GateTarget.CLOSED) == OperationResult.ALREADY_AT_TARGET
    assert not relay.pulses


@pytest.mark.asyncio
async def test_a_command_completes_when_the_gate_settles_almost_at_the_target() -> None:
    vision, relay = RollingVision(near_open_frames=3), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision, timeout=5)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    for second in range(3):
        await vision.add(Observation(
            GatePosition.PARTIALLY_OPEN, 0.9, near=GatePosition.OPEN,
            timestamp=relay.pulses[0].sent_at + timedelta(seconds=second),
        ))
    assert await task == OperationResult.SUCCESS


@pytest.mark.asyncio
async def test_press_after_a_no_pulse_result_runs_as_a_normal_command() -> None:
    """If the first press ends without pulsing, the queued one validates afresh."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    gate = controller(relay, vision)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    second = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    assert await first == OperationResult.ALREADY_AT_TARGET
    assert await second == OperationResult.ALREADY_AT_TARGET
    assert relay.pulses == []


@pytest.mark.asyncio
async def test_home_assistant_press_during_a_web_ui_operation_is_refused() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN, source="web_ui"))
    await wait_for_pulses(relay, 1)
    with pytest.raises(OperationInProgressError):
        await gate.request_state(GateTarget.CLOSED)
    assert len(relay.pulses) == 1
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


def test_restart_constructs_idle_controller() -> None:
    gate = controller(FakeRelay(), RollingVision())
    assert gate.active is False
    assert gate.operation.state.value == "IDLE"
    assert gate.operation.attempt == 0


@pytest.mark.asyncio
async def test_manual_pulse_works_when_the_gate_state_is_unknown() -> None:
    """Refusing every command on unknown state leaves no way to work the gate."""
    vision, relay = RollingVision(), FakeRelay()
    gate = controller(relay, vision)
    assert await gate.manual_pulse(source="web_ui") == OperationResult.MANUAL_PULSE_SENT
    assert len(relay.pulses) == 1
    assert gate.operation.target is None      # a bare toggle claims no target
    assert gate.active is False


@pytest.mark.asyncio
async def test_manual_pulse_still_refuses_while_the_gate_is_moving() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await vision.add(Observation(GatePosition.PARTIALLY_OPEN, 0.9, is_moving=True))
    gate = controller(relay, vision)
    assert await gate.manual_pulse() == OperationResult.GATE_MOVING
    assert not relay.pulses


@pytest.mark.asyncio
async def test_manual_pulse_is_rejected_while_another_operation_runs() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = controller(relay, vision)
    first = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    with pytest.raises(OperationInProgressError):
        await gate.manual_pulse()
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_two_still_frames_at_the_hold_bar_complete_the_command() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    gate = controller(relay, vision, timeout=5)
    task = asyncio.create_task(gate.request_state(GateTarget.CLOSED))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, 2, moving=True)
    for _ in range(2):
        await vision.add(Observation(GatePosition.CLOSED, 0.72))
    assert await asyncio.wait_for(task, timeout=1) == OperationResult.SUCCESS


@pytest.mark.asyncio
async def test_one_settled_frame_or_low_confidence_does_not_complete_the_command() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.OPEN, 3)
    gate = controller(relay, vision, timeout=0.3)
    task = asyncio.create_task(gate.request_state(GateTarget.CLOSED))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, 2, moving=True)
    await vision.add(Observation(GatePosition.CLOSED, 0.72))
    await vision.add(Observation(GatePosition.CLOSED, 0.60))
    assert await task == OperationResult.ABORTED_UNCERTAIN


async def feed(vision: RollingVision, position: GatePosition, seconds: float, **kwargs) -> None:
    """Camera frames arriving over real time, as the mismatch timer needs."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        await add(vision, position, **kwargs)
        await asyncio.sleep(0.01)


def mismatch_controller(relay: FakeRelay, vision: RollingVision) -> GateController:
    return GateController(relay, vision, travel_timeout_seconds=5, mismatch_seconds=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("start,target", [
    (GatePosition.CLOSED, GateTarget.OPEN),
    (GatePosition.OPEN, GateTarget.CLOSED),
])
async def test_gate_still_at_the_other_endpoint_drops_the_command(start, target) -> None:
    """Opening while the camera shows closed (or the reverse) ends on the camera's word."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, start, 3)
    gate = mismatch_controller(relay, vision)
    task = asyncio.create_task(gate.request_state(target))
    await wait_for_pulses(relay, 1)
    assert gate.requested_target is target
    await feed(vision, start, 0.3)
    assert await asyncio.wait_for(task, timeout=1) == OperationResult.OTHER_ENDPOINT
    assert gate.operation.endpoint is start
    assert gate.requested_target is None
    assert not gate.active
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_gate_stopped_part_way_drops_the_command() -> None:
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = mismatch_controller(relay, vision)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, 2, moving=True)
    await feed(vision, GatePosition.PARTIALLY_OPEN, 0.3)
    assert await asyncio.wait_for(task, timeout=1) == OperationResult.STOPPED_PART_WAY
    assert gate.operation.endpoint is None
    assert not gate.active
    assert len(relay.pulses) == 1


@pytest.mark.asyncio
async def test_a_gate_that_keeps_moving_is_not_a_mismatch() -> None:
    """Motion restarts the clock, and a slow start still ends in success."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.CLOSED, 3)
    gate = mismatch_controller(relay, vision)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await feed(vision, GatePosition.CLOSED, 0.05)
    await feed(vision, GatePosition.PARTIALLY_OPEN, 0.3, moving=True)
    assert not task.done()
    await add(vision, GatePosition.OPEN, 3)
    assert await asyncio.wait_for(task, timeout=1) == OperationResult.SUCCESS
    assert gate.operation.endpoint is GatePosition.OPEN


@pytest.mark.asyncio
async def test_press_from_part_way_ends_on_the_endpoint_the_camera_sees() -> None:
    """A toggle from a stopped gate may run either way; the camera decides the state."""
    vision, relay = RollingVision(), FakeRelay()
    await add(vision, GatePosition.PARTIALLY_OPEN, 3)
    gate = mismatch_controller(relay, vision)
    task = asyncio.create_task(gate.request_state(GateTarget.OPEN))
    await wait_for_pulses(relay, 1)
    await add(vision, GatePosition.PARTIALLY_OPEN, 2, moving=True)
    await feed(vision, GatePosition.CLOSED, 0.3)
    assert await asyncio.wait_for(task, timeout=1) == OperationResult.OTHER_ENDPOINT
    assert gate.operation.endpoint is GatePosition.CLOSED
    assert len(relay.pulses) == 1
