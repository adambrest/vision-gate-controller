from __future__ import annotations

import asyncio
import inspect
import logging
from collections import deque
from datetime import UTC, datetime
from typing import Awaitable, Callable, Protocol

from app.homeassistant import PulseResult
from app.journal import PROBLEM_RESULTS, describe_source, format_duration
from app.models import (
    ControllerState,
    GatePosition,
    GateTarget,
    Operation,
    OperationResult,
)
from app.vision import RollingVision, VisionSnapshot


LOGGER = logging.getLogger(__name__)
# How long a follow-on press waits for the earlier one to send its pulse. The
# relay request itself times out after 10 seconds.
FOLLOW_ON_WAIT_SECONDS = 15.0
# A Home Assistant or HomeKit press that is the third within this window is a
# repeated press that the gate has not answered. The human is taken to mean it:
# it is sent even while the gate is moving or its state is unclear.
BURST_PRESSES = 3
BURST_WINDOW_SECONDS = 10.0


class Relay(Protocol):
    async def pulse_gate(self) -> PulseResult: ...


class OperationInProgressError(RuntimeError):
    pass


ChangeCallback = Callable[[], Awaitable[None] | None]

# A commanded gate counts as arrived once this many consecutive still frames
# read the target at this confidence: the bar rolling confirmation uses to
# hold an endpoint. Waiting for the stricter bar to acquire one (three frames
# at 0.80) left Home Assistant showing opening/closing long after the gate
# had stopped, until the travel timeout.
ARRIVED_FRAMES = 2
ARRIVED_CONFIDENCE = 0.70
# How long the camera may contradict a command before the command is dropped:
# the gate standing still at the other endpoint, or stopped part way. Nothing
# is pulsed in response. The cover stops claiming opening/closing and reports
# what the camera shows, so a person can see the mismatch and sort it out.
MISMATCH_SECONDS = 5.0


def _reached(snapshot: VisionSnapshot, target: GatePosition) -> bool:
    if snapshot.latest.is_moving:
        return False
    if (
        snapshot.confirmation_current
        and snapshot.confirmed == target
        and snapshot.latest.position == target
        and snapshot.latest.confidence >= 0.80
    ):
        return True
    recent = snapshot.observations[-ARRIVED_FRAMES:]
    return len(recent) == ARRIVED_FRAMES and all(
        item.position == target
        and item.confidence >= ARRIVED_CONFIDENCE
        and not item.is_moving
        for item in recent
    )


class GateController:
    """One target-state path for HA, the web UI, and future automations."""

    def __init__(
        self,
        relay: Relay,
        vision: RollingVision,
        *,
        travel_timeout_seconds: float = 35.0,
        mismatch_seconds: float = MISMATCH_SECONDS,
        on_change: ChangeCallback | None = None,
    ) -> None:
        self.relay = relay
        self.vision = vision
        self.travel_timeout_seconds = travel_timeout_seconds
        self.mismatch_seconds = mismatch_seconds
        self.on_change = on_change
        self.operation = Operation()
        self.events: deque[dict[str, str]] = deque(maxlen=100)
        self._lock = asyncio.Lock()
        # The task running the current verified operation, and whether a new
        # command is taking the lock over from it.
        self._task: asyncio.Task[object] | None = None
        self._handoff = False
        # Set and replaced on every operation change, so a waiting follow-on
        # press wakes when the running operation moves on.
        self._changed = asyncio.Event()
        # Loop times of recent Home Assistant/HomeKit presses, for burst detection.
        self._presses: deque[float] = deque()

    @property
    def active(self) -> bool:
        """True while an accepted operation is still working towards its target."""
        return self._lock.locked() and self.operation.result is OperationResult.IN_PROGRESS

    @property
    def requested_target(self) -> GateTarget | None:
        """The target the cover reports travelling to: only once a pulse is going out."""
        if self.active and self.operation.state in (
            ControllerState.SENDING_COMMAND,
            ControllerState.WAITING_FOR_TARGET,
        ):
            return self.operation.target
        return None

    async def request_state(
        self,
        target: GateTarget,
        *,
        source: str = "home_assistant",
        detail: str | None = None,
    ) -> OperationResult:
        burst = self._is_burst(source)
        took_over = await self._acquire(target, source, detail, burst)
        # The cover turns opening/closing once the pulse is being sent, not on
        # acceptance: a press that ends without a pulse would otherwise flash
        # opening -> open within milliseconds. A take-over goes straight to
        # sending, so the cover never drops back to an endpoint in between.
        self.operation = Operation(
            target=target,
            source=source,
            source_detail=detail,
            state=(
                ControllerState.SENDING_COMMAND if took_over else ControllerState.VALIDATING_STATE
            ),
            result=OperationResult.IN_PROGRESS,
            status="Checking camera state",
            started_at=datetime.now(UTC),
        )
        self._event(
            f"COMMAND {target.value} from {describe_source(source, detail)}"
            + (" (pressed again while travelling; pulsing again)" if took_over else "")
            + (" (repeated press; sent without waiting for the gate)" if burst and not took_over else "")
        )
        task = asyncio.current_task()
        self._task = task
        handed_off = False
        try:
            await self._notify()
            if took_over:
                # A repeat press is the user's explicit decision about a gate
                # already in travel, so it skips the still-and-known checks.
                return await self._pulse_and_wait(target)
            return await self._run(target, burst=burst)
        except asyncio.CancelledError:
            if not self._handoff or task is None:
                raise
            # A newer command from the same integration has taken over. The
            # lock passes straight to it, so Home Assistant never sees the
            # cover fall back to an endpoint in between.
            task.uncancel()
            handed_off = True
            self._handoff = False
            self.operation.result = OperationResult.SUPERSEDED
            self.operation.state = ControllerState.ABORTED
            self.operation.status = "Superseded by a newer command"
            self.operation.completed_at = datetime.now(UTC)
            self._event(f"RESULT {target.value}: SUPERSEDED by a newer command")
            return OperationResult.SUPERSEDED
        finally:
            if self._task is task and not handed_off:
                self._task = None
            if not handed_off:
                self._lock.release()
                await self._notify()

    def _is_burst(self, source: str) -> bool:
        """True when this press is the third Home Assistant/HomeKit press in 10 s."""
        if source != "home_assistant":
            return False
        now = asyncio.get_running_loop().time()
        self._presses.append(now)
        while self._presses and now - self._presses[0] > BURST_WINDOW_SECONDS:
            self._presses.popleft()
        return len(self._presses) >= BURST_PRESSES

    async def _acquire(
        self,
        target: GateTarget,
        source: str,
        detail: str | None,
        burst: bool = False,
    ) -> bool:
        """Take the operation lock; True when it was handed over by a running press.

        A Home Assistant/HomeKit press that lands while an earlier operation is
        running waits for it to finish, then is checked against the gate as it
        is then. It does not pulse the gate while it moves, which would reverse
        it. A repeated press (`burst`) takes over an operation still waiting for
        its pulse to take effect, unless that operation is already travelling to
        the same target.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.travel_timeout_seconds + FOLLOW_ON_WAIT_SECONDS
        while self._lock.locked():
            if burst and self.operation.target is not target and await self._take_over(source):
                return True
            changed = self._changed
            remaining = deadline - loop.time()
            if not self._follow_on_can_wait(source) or remaining <= 0:
                self._refuse(f"{target.value} command", source, detail)
                raise OperationInProgressError("A gate operation is already in progress")
            try:
                await asyncio.wait_for(changed.wait(), remaining)
            except TimeoutError:
                pass
        await self._lock.acquire()
        return False

    def _follow_on_can_wait(self, source: str) -> bool:
        return source == "home_assistant" and self.operation.source == "home_assistant"

    async def _take_over(self, source: str) -> bool:
        """Let a repeat Home Assistant/HomeKit press interrupt its own operation.

        While the cover shows opening or closing, pressing it again must reach
        the gate: the user can see it travelling and wants the relay pulsed
        again. Only an operation that has already pulsed and is waiting for the
        camera is interrupted; a press that lands earlier waits in `_acquire`
        until it gets there. Web UI operations are never interrupted this way.
        """
        operation = self.operation
        old = self._task
        if (
            self._handoff
            or source != "home_assistant"
            or operation.source != "home_assistant"
            or operation.state is not ControllerState.WAITING_FOR_TARGET
            or operation.result is not OperationResult.IN_PROGRESS
            or old is None
            or old.done()
        ):
            return False
        self._handoff = True
        old.cancel()
        await asyncio.wait({old})
        # The interrupted task kept the lock for us; it is now ours.
        return True

    async def manual_pulse(
        self,
        *,
        source: str = "web_ui",
        detail: str | None = None,
    ) -> OperationResult:
        """Send one relay pulse without requiring a known gate state.

        Camera verification can leave the gate state unknown, and refusing every
        command in that case leaves no way to work the gate at all. This is the
        deliberate human override: it is a bare toggle, so it does not claim a
        target or verify one, and it still refuses to fire while the gate is
        moving.
        """
        if self._lock.locked():
            self._refuse("Manual relay pulse", source, detail)
            raise OperationInProgressError("A gate operation is already in progress")
        await self._lock.acquire()
        self.operation = Operation(
            source=source,
            source_detail=detail,
            state=ControllerState.SENDING_COMMAND,
            result=OperationResult.IN_PROGRESS,
            max_attempts=1,
            status="Sending manual relay pulse",
            started_at=datetime.now(UTC),
        )
        self._event(f"COMMAND manual relay pulse from {describe_source(source, detail)}")
        try:
            await self._notify()
            snapshot = await self.vision.snapshot()
            if snapshot.latest.is_moving:
                return await self._finish(
                    OperationResult.GATE_MOVING,
                    ControllerState.ABORTED,
                    "Gate is moving; no pulse sent",
                )
            pulse = await self.relay.pulse_gate()
            self.operation.attempt = 1
            self.operation.last_relay_pulse = pulse.sent_at
            if pulse.success:
                self._event("Relay pulse sent")
            if not pulse.success:
                return await self._finish(
                    OperationResult.RELAY_FAILED,
                    ControllerState.FAILED,
                    pulse.detail or "Home Assistant relay script failed",
                )
            return await self._finish(
                OperationResult.MANUAL_PULSE_SENT,
                ControllerState.SUCCESS,
                "Manual pulse sent; gate state is not verified",
            )
        finally:
            self._lock.release()
            await self._notify()

    async def _run(self, target: GateTarget, *, burst: bool = False) -> OperationResult:
        snapshot = await self.vision.snapshot()
        if snapshot.latest.is_moving and not burst:
            # Wait for the gate to stop, then judge it as it is then.
            self.operation.status = "Waiting for the gate to stop"
            await self._notify()
            settled = await self._wait_for_still()
            if settled is None:
                return await self._finish(
                    OperationResult.GATE_MOVING,
                    ControllerState.ABORTED,
                    "Gate did not stop moving; no command sent",
                )
            snapshot = settled
        target_position = GatePosition(target.value)
        clear_endpoint = (
            snapshot.confirmed in (GatePosition.OPEN, GatePosition.CLOSED)
            and snapshot.latest.position == snapshot.confirmed
            and snapshot.latest.confidence >= 0.80
            and not snapshot.latest.is_moving
        )
        clear_partial = (
            snapshot.latest.position == GatePosition.PARTIALLY_OPEN
            and snapshot.latest.confidence >= 0.70
        )
        if snapshot.confirmed == target_position and clear_endpoint:
            return await self._finish(
                OperationResult.ALREADY_AT_TARGET,
                ControllerState.SUCCESS,
                f"Gate is already {target.value}",
            )
        if not burst and not clear_endpoint and not clear_partial:
            return await self._finish(
                OperationResult.STATE_UNKNOWN,
                ControllerState.ABORTED,
                "Camera state is unknown; no command sent",
            )
        if not burst:
            latest = await self.vision.snapshot()
            if latest.latest.is_moving:
                return await self._finish(
                    OperationResult.GATE_MOVING,
                    ControllerState.ABORTED,
                    "Gate started moving before the command; no pulse sent",
                )
        return await self._pulse_and_wait(target)

    async def _wait_for_still(self) -> VisionSnapshot | None:
        """The snapshot once the gate has stopped moving, or None at the travel timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.travel_timeout_seconds
        snapshot = await self.vision.snapshot()
        while snapshot.latest.is_moving:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                snapshot = await self.vision.wait_for_update(snapshot.version, remaining)
            except TimeoutError:
                return None
        return snapshot

    async def _pulse_and_wait(self, target: GateTarget) -> OperationResult:
        """Send the operation's single pulse and verify the target, no retry."""
        target_position = GatePosition(target.value)
        self.operation.attempt = 1
        self.operation.state = ControllerState.SENDING_COMMAND
        self.operation.status = "Sending relay pulse"
        await self._notify()
        pulse = await self.relay.pulse_gate()
        self.operation.last_relay_pulse = pulse.sent_at
        if not pulse.success:
            return await self._finish(
                OperationResult.RELAY_FAILED,
                ControllerState.FAILED,
                pulse.detail or "Home Assistant relay script failed",
            )
        self._event("Relay pulse sent")
        self.operation.state = ControllerState.WAITING_FOR_TARGET
        self.operation.status = f"Waiting for confirmed {target.value}"
        await self._notify()

        seen = await self._wait_after_pulse(target_position)
        if seen is target_position:
            self.operation.endpoint = target_position
            return await self._finish(
                OperationResult.SUCCESS,
                ControllerState.SUCCESS,
                f"Gate confirmed {target.value}",
            )
        held = format_duration(self.mismatch_seconds)
        if seen is GatePosition.PARTIALLY_OPEN:
            return await self._finish(
                OperationResult.STOPPED_PART_WAY,
                ControllerState.ABORTED,
                f"Gate stopped part way for {held}; command dropped, no further pulse sent",
            )
        if seen is not None:
            # The camera, not the command, says where the gate is.
            self.operation.endpoint = seen
            return await self._finish(
                OperationResult.OTHER_ENDPOINT,
                ControllerState.ABORTED,
                f"Camera showed the gate {seen.value} for {held} after a {target.value} "
                "command; command dropped, no further pulse sent",
            )
        return await self._finish(
            OperationResult.ABORTED_UNCERTAIN,
            ControllerState.ABORTED,
            "Target not confirmed before timeout; no further pulse sent",
        )

    async def _wait_after_pulse(self, target: GatePosition) -> GatePosition | None:
        """Where the camera says the pulse left the gate, or None on timeout.

        The target as soon as the gate has settled there. The other endpoint,
        or PARTIALLY_OPEN, once the gate has stood still there for
        `mismatch_seconds`: the camera contradicts the command, so the command
        is dropped rather than left showing opening/closing.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.travel_timeout_seconds
        other = GatePosition.CLOSED if target is GatePosition.OPEN else GatePosition.OPEN
        held: GatePosition | None = None
        held_since = 0.0
        snapshot = await self.vision.snapshot()
        while True:
            if _reached(snapshot, target):
                return target
            latest = snapshot.latest
            now = loop.time()
            if (
                latest.position in (other, GatePosition.PARTIALLY_OPEN)
                and not latest.is_moving
                and latest.confidence >= ARRIVED_CONFIDENCE
            ):
                if latest.position is not held:
                    held, held_since = latest.position, now
                elif now - held_since >= self.mismatch_seconds:
                    return held
            else:
                held = None
            remaining = deadline - now
            if remaining <= 0:
                return None
            try:
                snapshot = await self.vision.wait_for_update(snapshot.version, remaining)
            except TimeoutError:
                return None

    async def _finish(
        self,
        result: OperationResult,
        state: ControllerState,
        status: str,
    ) -> OperationResult:
        self.operation.result = result
        self.operation.state = state
        self.operation.status = status
        self.operation.completed_at = datetime.now(UTC)
        operation = self.operation
        what = operation.target.value if operation.target is not None else "Manual relay pulse"
        elapsed = (
            (operation.completed_at - operation.started_at).total_seconds()
            if operation.started_at is not None
            else 0.0
        )
        self._event(
            f"RESULT {what} from {describe_source(operation.source, operation.source_detail)}: "
            f"{result.value} after {format_duration(elapsed)} ({status})",
            level=logging.WARNING if result in PROBLEM_RESULTS else logging.INFO,
        )
        await self._notify()
        return result

    def _refuse(self, what: str, source: str, detail: str | None) -> None:
        LOGGER.warning(
            "REFUSED %s from %s: another operation is still running (%s)",
            what,
            describe_source(source, detail),
            self.operation.status,
        )

    def _event(self, message: str, *, level: int = logging.INFO) -> None:
        LOGGER.log(level, message)
        self.events.append({"timestamp": datetime.now(UTC).isoformat(), "message": message})

    async def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        if self.on_change is None:
            return
        result = self.on_change()
        if inspect.isawaitable(result):
            await result
